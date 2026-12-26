"""Scenarios on a running engine, for the control API v2 (capability ``scenarios``)."""

from __future__ import annotations

import collections
import concurrent.futures
import functools
import logging
import queue
import threading
import time
from collections.abc import Callable, Iterable
from typing import Any

from pydantic import ValidationError

from .capture_host import LinkFault
from .commands import (
    LinkCommand,
    PictureCommand,
    ReadyCommand,
    StepResult,
    StreamsCommand,
)
from .control import ControlError, Controller
from .control_v2 import validation_errors
from .model_v2 import CameraV2, StackV2, StreamSpec
from .netfaults import OutageMode
from .picture import PictureEffect
from .reconcile import CameraKey
from .scenario import (
    NETWORK_ACTIONS,
    PICTURE_ACTIONS,
    Action,
    Checked,
    PlannedStep,
    Scenario,
    ScenarioSyntaxError,
    Step,
    Target,
    check,
    parse_scenario,
)
from .scenario_run import Begun, ScenarioRun, Undone
from .sources import redact_text

Command = StreamsCommand | LinkCommand | ReadyCommand | PictureCommand
#: Makes the command of an action, and says which streams it had to leave out.
MakeCommand = Callable[[], tuple[Command, list[str]]]

logger = logging.getLogger("vcam")

#: How many runs are kept, in memory.
MAX_RUNS = 20
#: How long the engine gets to take the command of a step.
COMMAND_SECONDS = 60.0
#: How long before a command that the engine did not take is sent again.
RETRY_SECONDS = 1.0
#: How long between two looks at whether the streams publish.
POLL_SECONDS = 0.1
#: How long a request to stop waits for the streams to be back.
STOP_SECONDS = 20.0
#: How long the streams get to publish again once they are ready for picture effects.
READY_SECONDS = 30.0


def _parse(text: str) -> Scenario:
    try:
        return parse_scenario(text)
    except ValidationError as exc:
        errors = validation_errors(exc)
    except ScenarioSyntaxError as exc:
        errors = [{"path": "", "code": "yaml", "message": str(exc)}]
    raise ControlError(422, "validation_failed", "the scenario is invalid", {"errors": errors})


def _check(controller: Controller, scenario: Scenario) -> Checked:
    """``scenario`` against the engine's cameras as they are now."""
    views = controller.v2_views()[0]

    def status(camera: CameraV2, stream: StreamSpec, copy: bool) -> str:
        state = views.stream_state(camera, stream)
        # A copy goes on running while its stream is down, with nothing to send.
        if copy and state["status"] == "running":
            return str(state["network"]["status"])
        return str(state["status"])

    return check(scenario, views.stack, status)


def check_scenario(controller: Controller, text: str) -> dict[str, Any]:
    """What the scenario would do on the engine's cameras as they are now."""
    scenario = _parse(text)
    return check_document(scenario, _check(controller, scenario))


def check_document(scenario: Scenario, found: Checked) -> dict[str, Any]:
    return {
        "scenario": scenario.scenario,
        "duration": scenario.duration,
        "ok": not found.problems,
        "problems": [problem.as_dict() for problem in found.problems],
        "restarts": found.restarts,
        "steps": [step.to_dict() for step in found.steps],
    }


class _NotTaken(Exception):
    """The engine did not take a command, and never will: nothing was done."""


class ScenarioRuns:
    """The runs of one engine, one at a time (capability ``scenario-runs``)."""

    def __init__(self, controller: Controller) -> None:
        self.controller = controller
        self._runs: collections.OrderedDict[str, ScenarioRun] = collections.OrderedDict()
        self._lock = threading.Lock()

    def start(self, text: str) -> dict[str, Any]:
        """Check the scenario and run it; refuses one that could not run, or a second run."""
        scenario = _parse(text)
        with self._lock:
            if active := next((run for run in self._runs.values() if run.active), None):
                raise ControlError(
                    409,
                    "run_active",
                    f"scenario {active.scenario.scenario!r} is running; one runs at a time",
                    {"id": active.id},
                )
            found = _check(self.controller, scenario)
            if found.problems:
                raise ControlError(
                    409,
                    "scenario_refused",
                    "the scenario cannot run on this engine",
                    {"problems": [problem.as_dict() for problem in found.problems]},
                )
            run = ScenarioRun(
                scenario,
                found,
                functools.partial(self._prepare, found),
                functools.partial(self._begin, found),
                self._serving,
                functools.partial(self.controller.events_v2.publish, "run"),
            )
            self._runs[run.id] = run
            while len(self._runs) > MAX_RUNS:
                self._runs.popitem(last=False)
            run.start()
        return run.to_dict()

    def latest(self) -> list[dict[str, Any]]:
        """The runs since the engine started, the latest first, without their firings."""
        with self._lock:
            runs = list(self._runs.values())
        hidden = {"steps", "firings"}
        return [
            {key: value for key, value in run.to_dict().items() if key not in hidden}
            for run in reversed(runs)
        ]

    def get(self, run_id: str) -> ScenarioRun:
        with self._lock:
            run = self._runs.get(run_id)
        if run is None:
            raise ControlError(404, "run_not_found", f"no run {run_id!r}")
        return run

    def stop(self, run_id: str) -> dict[str, Any]:
        """End a run; it answers once every stream is back, or after ``STOP_SECONDS``."""
        run = self.get(run_id)
        run.stop()
        run.wait(STOP_SECONDS)
        return run.to_dict()

    # -- what a step does -----------------------------------------------------

    def _serving(self) -> bool:
        supervisor = self.controller.supervisor
        return not supervisor.stopping and supervisor.engine_state == "running"

    def _prepare(self, found: Checked, stopped: Callable[[], bool]) -> Begun:
        """Make the streams ready for the picture effects of the run, before its time starts."""
        if not found.effects:
            return Begun()

        try:
            began, error = self._run(lambda: self._ready_command(found))
        except _NotTaken as exc:
            return Begun(error=str(exc))
        try:
            if error is None and (late := self._wait_ready(stopped)):
                names = [f"{name} ({why})" if why else name for name, why in late.items()]
                error = f"not publishing after {READY_SECONDS:g} s: {', '.join(names)}"
        except Exception as exc:  # whatever it is, the streams have to be given back
            logger.exception("scenario: cannot tell whether the streams are ready")
            error = redact_text(str(exc)) or type(exc).__name__
        return Begun(lambda: self._undo(lambda: (ReadyCommand({}), [])), error, began)

    def _ready_command(self, found: Checked) -> tuple[ReadyCommand, list[str]]:
        """What makes the streams ready for the picture effects of the run."""
        effects: dict[CameraKey, frozenset[PictureEffect]] = {}
        gone: list[str] = []
        for target, wanted in found.effects.items():
            streams, _, missing = self._streams([target])
            effects |= dict.fromkeys(streams, wanted)
            gone += missing
        return ReadyCommand(effects), gone

    def _wait_ready(self, stopped: Callable[[], bool]) -> dict[str, str]:
        """Wait for the streams with picture effects to publish; those that do not, and why."""
        deadline = time.monotonic() + READY_SECONDS
        while True:
            late = self.controller.supervisor.not_ready()
            over = time.monotonic() >= deadline or stopped() or not self._serving()
            if not late or over:
                return late
            time.sleep(POLL_SECONDS)

    def _streams(
        self, targets: Iterable[Target]
    ) -> tuple[tuple[CameraKey, ...], tuple[CameraKey, ...], list[str]]:
        """``targets`` as the cameras are now: a path or a port can change during a run."""
        return _publishers(
            self.controller.v2_views()[0].stack,
            targets,
            # The port served may come from the command line, not the file.
            self.controller.target_stack.server.rtsp_port,
        )

    def _begin(self, found: Checked, step: Step, planned: PlannedStep) -> Begun:
        def fault(action: str) -> tuple[LinkCommand, list[str]]:
            down = {Action.STALL: OutageMode.STALL, Action.RESET: OutageMode.RESET}
            link = LinkFault(faults=step.faults, down=down.get(step.action))
            names = [f"{target}@network" for target in planned.target_names]
            return LinkCommand(dict.fromkeys(names, link if action == "stop" else None)), []

        def act(action: str) -> tuple[StreamsCommand, list[str]]:
            streams, captures, gone = self._streams(planned.targets)
            if action != "start" and not streams and not captures:
                raise _NotTaken("; ".join(gone))
            # Nothing holds a stream that is gone: there is nothing to give back.
            return StreamsCommand(action, streams, captures), [] if action == "start" else gone

        def picture(action: str) -> tuple[PictureCommand, list[str]]:
            on = action == "stop"
            streams, _, gone = self._streams(planned.targets)
            if on and not streams:
                raise _NotTaken("; ".join(gone))
            wanted = self._ready_command(found)[0].effects if on else {}
            ready = {key: effects for key, effects in wanted.items() if key in streams}
            command = PictureCommand(streams, PICTURE_ACTIONS[step.action], on, ready)
            return command, gone if on else []

        command: Callable[[str], tuple[Command, list[str]]] = act
        if step.action in NETWORK_ACTIONS:
            command = fault
        elif step.action in PICTURE_ACTIONS:
            command = picture
        restart = step.action is Action.RESTART
        try:
            began, error = self._run(lambda: command("restart" if restart else "stop"))
        except _NotTaken as exc:
            return Begun(error=str(exc))
        undo = None if restart else lambda: self._undo(lambda: command("start"))
        return Begun(undo, error, began)

    def _run(self, make: MakeCommand) -> tuple[float | None, str | None]:
        """Run a command on the engine; when it began to act, and what failed.

        One that the engine did not take in time is withdrawn: it never acts late.
        """
        try:
            command, gone = make()
            future = self.controller.supervisor.submit(command)
            try:
                result: StepResult = future.result(COMMAND_SECONDS)
            except TimeoutError:
                if future.cancel():
                    raise _NotTaken(f"the engine was busy for {COMMAND_SECONDS:g} s") from None
                result = future.result()  # It has begun: wait for its end.
        except queue.Full:
            raise _NotTaken("the engine has too many commands to run") from None
        except concurrent.futures.CancelledError:
            raise _NotTaken("the engine is shutting down") from None
        except _NotTaken:
            raise
        except Exception as exc:  # whatever stopped one stream, the run goes on
            return None, redact_text(str(exc))
        return result.began, redact_text("; ".join([*gone, *result.errors])) or None

    def _undo(self, make: MakeCommand) -> Undone:
        """Undo a step; back only once the engine has tried, however busy it is.

        What a step holds outlives an engine restart: a command that never ran
        would leave a stream stopped for good.
        """
        while True:
            try:
                began, error = self._run(make)
                # Only a picture comes back at a time known in advance.
                return Undone(error, began if began and began > time.monotonic() else None)
            except _NotTaken as exc:
                if self.controller.supervisor.stopping:
                    return Undone(str(exc))
                logger.warning("scenario: cannot undo a step yet: %s", exc)
            time.sleep(RETRY_SECONDS)


def _publishers(
    stack: StackV2, targets: Iterable[Target], rtsp_port: int
) -> tuple[tuple[CameraKey, ...], tuple[CameraKey, ...], list[str]]:
    """``targets`` as the engine names them, its capture programs, and what is gone."""
    cameras = {camera.id: camera for camera in stack.cameras}
    streams: list[CameraKey] = []
    captures: list[CameraKey] = []
    gone: list[str] = []
    for camera_id, name in targets:
        camera = cameras.get(camera_id)
        stream = next((s for s in camera.streams if s.name == name), None) if camera else None
        if camera is None or stream is None:
            gone.append(f"{camera_id}/{name} is not in the configuration any more")
        elif camera.is_exact(stream):
            captures.append((stack.captures.port, f"{camera.id}/{stream.sensor}"))
        else:
            streams.append((camera.port or rtsp_port, camera.stream_path(stream)))
    return tuple(streams), tuple(dict.fromkeys(captures)), gone
