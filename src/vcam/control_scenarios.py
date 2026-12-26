"""Scenarios on a running engine, for the control API v2 (capability ``scenarios``)."""

from __future__ import annotations

import concurrent.futures
import functools
import logging
import queue
import threading
import time
from collections.abc import Callable, Iterable, Iterator
from typing import Any

from pydantic import ValidationError

from . import __version__
from .capture_host import LinkFault
from .commands import (
    LinkCommand,
    PictureCommand,
    ReadyCommand,
    StepResult,
    StreamsCommand,
)
from .control import ControlError, Controller, Operation, redact, runs_dir
from .control_v2 import validation_errors
from .model_v2 import CameraV2, StackV2, StreamSpec
from .netfaults import OutageMode
from .picture import PictureEffect
from .reconcile import CameraKey
from .refusals import RefuseCommand, doors
from .run_record import RunRecorder, RunRecordError, RunStore
from .scenario import (
    NETWORK_ACTIONS,
    PICTURE_ACTIONS,
    READER_ACTIONS,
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

Command = StreamsCommand | LinkCommand | RefuseCommand | ReadyCommand | PictureCommand
#: Makes the command of an action, and says which streams it had to leave out.
MakeCommand = Callable[[], tuple[Command, list[str]]]

logger = logging.getLogger("vcam")

#: How many notes a run takes.
MAX_NOTES = 1000
#: How long an engine that stops waits for the record of its run.
CLOSE_SECONDS = 5.0
#: How long the engine gets to take the command of a step.
COMMAND_SECONDS = 60.0
#: How long before a command that the engine did not take is sent again.
RETRY_SECONDS = 1.0
#: How long between two looks at whether the streams publish.
POLL_SECONDS = 0.1
#: How long a request to stop waits for the streams to be back.
STOP_SECONDS = 20.0
#: How long after the files start again the time of a run does: their readers come back meanwhile.
START_SECONDS = 5.0
#: How long the streams get to publish again before a run fails.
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
        "rewinds": found.rewind_names,
        "steps": [step.to_dict() for step in found.steps],
    }


class _NotTaken(Exception):
    """The engine did not take a command, and never will: nothing was done."""


class ScenarioRuns:
    """The runs of one engine, one at a time (capability ``scenario-runs``).

    A run is played in memory and recorded on disk; once its record is complete,
    it is read from there, as the runs of the engines before this one are.
    """

    def __init__(self, controller: Controller) -> None:
        self.controller = controller
        self._store = RunStore(runs_dir(controller))
        self._live: dict[str, tuple[ScenarioRun, RunRecorder]] = {}
        self._lock = threading.RLock()
        controller.on_operation = self._note_operation
        controller.on_samples = self._note_samples

    def start(self, text: str) -> dict[str, Any]:
        """Check the scenario and run it; refuses one that could not run, or a second run."""
        scenario = _parse(text)
        with self._lock:
            if active := next((run for run, _ in self._live.values() if run.active), None):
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
                functools.partial(self._begin, scenario, found),
                self._serving,
                functools.partial(self.controller.events_v2.publish, "run"),
            )
            about = {
                "vcam_version": __version__,
                "text": text,
                # What the engine plays, which the file on the disk may not be.
                "configuration": redact(
                    self.controller.v2_views()[0].stack.model_dump(mode="json")
                ),
            }
            try:
                recorder = RunRecorder(self._store, run.id, run.to_dict, about)
            except RunRecordError as exc:
                # Better now than after a night.
                raise ControlError(507, "record_failed", str(exc)) from exc
            self._forget_closed()
            self._live[run.id] = run, recorder
            run.start()
            recorder.start()
        return _shown(recorder.document())

    def latest(self) -> list[dict[str, Any]]:
        """The runs that are kept, without their steps and firings: the active one, then
        the latest first.
        """
        with self._lock:
            ids = {*self._store.ids(), *self._live}
            documents = [document for run_id in ids if (document := self._document(run_id))]
        hidden = {"steps", "firings"}
        runs = [
            {key: value for key, value in document["run"].items() if key not in hidden}
            for document in documents
        ]
        # The clock of the host may have been set back since the others.
        return sorted(
            runs, key=lambda run: (run["finished_at"] is None, run["started_at"]), reverse=True
        )

    def get(self, run_id: str) -> dict[str, Any]:
        """A run, with what was done by hand and noted meanwhile."""
        return _shown(self.record(run_id))

    def record(self, run_id: str) -> dict[str, Any]:
        """All that is kept of a run but its samples."""
        with self._lock:
            document = self._document(run_id)
        if document is None:
            raise ControlError(404, "run_not_found", f"no run {run_id!r}")
        return document

    def samples(self, run_id: str) -> Iterator[bytes]:
        """The measures taken during a run, a line of JSON each."""
        self.record(run_id)
        return self._store.samples(run_id)

    def stop(self, run_id: str) -> dict[str, Any]:
        """End a run; it answers once every stream is back, or after ``STOP_SECONDS``."""
        with self._lock:
            self._refuse_foreign(run_id)
            live = self._live.get(run_id)
        if live is not None:
            live[0].stop()
            live[0].wait(STOP_SECONDS)
        return self.get(run_id)

    def add_note(self, run_id: str, text: str, at: float | None) -> dict[str, Any]:
        """Keep what the tester saw, ``at`` seconds into the run, or now."""
        with self._lock:
            document = self._refuse_foreign(run_id)
            if len(document["notes"]) >= MAX_NOTES:
                raise ControlError(409, "too_many_notes", f"a run takes {MAX_NOTES} notes")
            run = document["run"]
            if at is None and run["finished_at"] is not None:
                raise ControlError(422, "note_time_needed", "the run is over: say when, with `at`")
            note = {"at": run["elapsed"] if at is None else at, "text": text}
            live = self._live.get(run_id)
            if live is None or not live[1].add_note(note):
                document = self.record(run_id)  # complete now, if it was not above
                try:
                    self._store.save(run_id, {**document, "notes": [*document["notes"], note]})
                except OSError as exc:
                    raise ControlError(507, "record_failed", f"cannot write: {exc}") from exc
        return note

    def delete(self, run_id: str) -> None:
        with self._lock:
            if self._refuse_foreign(run_id)["run"]["finished_at"] is None:
                raise ControlError(409, "run_active", "stop the run before deleting it")
            live = self._live.get(run_id)
            if live is not None:
                live[1].discard()
            try:
                self._store.delete(run_id)
            except RunRecordError as exc:
                raise ControlError(500, "record_failed", str(exc)) from exc
            self._live.pop(run_id, None)

    def close(self) -> None:
        """Let the run that the end of the engine interrupts complete its record."""
        with self._lock:
            live = list(self._live.values())
        deadline = time.monotonic() + CLOSE_SECONDS
        for _, recorder in live:
            recorder.wait(max(0.0, deadline - time.monotonic()))

    def _document(self, run_id: str) -> dict[str, Any] | None:
        live = self._live.get(run_id)
        if live is not None and not live[1].closed:
            return live[1].document()
        return self._store.load(run_id)

    def _refuse_foreign(self, run_id: str) -> dict[str, Any]:
        """The record of a run, unless another engine is playing it."""
        document = self.record(run_id)
        if document["run"]["finished_at"] is None and run_id not in self._live:
            raise ControlError(409, "run_elsewhere", "another engine is playing this run")
        return document

    def _forget_closed(self) -> None:
        self._live = {key: live for key, live in self._live.items() if not live[1].closed}

    def _note_operation(self, operation: Operation, asked: Any) -> None:
        """Record what a client changes during a run."""
        for run, recorder in tuple(self._live.values()):
            if run.active:
                recorder.add_action(
                    functools.partial(_action_document, operation, asked, run.elapsed)
                )

    def _note_samples(self, rows: list[dict[str, Any]]) -> None:
        for run, recorder in tuple(self._live.values()):
            if run.active:
                recorder.add_samples(rows)

    # -- what a step does -----------------------------------------------------

    def _serving(self) -> bool:
        supervisor = self.controller.supervisor
        return not supervisor.stopping and supervisor.engine_state == "running"

    def _prepare(self, found: Checked, stopped: Callable[[], bool]) -> Begun:
        """Make the streams ready for the run, before its time starts.

        They get its picture effects, and those that play a file start from its
        beginning.
        """
        if not found.effects and not found.rewinds:
            return Begun()

        try:
            began, error = self._run(lambda: self._start_command(found))
        except _NotTaken as exc:
            return Begun(error=str(exc))
        try:
            if error is None and began is not None and found.rewinds:
                # The same time for each run, so that the files are at the same place.
                self._sleep_until(began + START_SECONDS, stopped)
            if error is None and (late := self._wait_ready(stopped)):
                names = [f"{name} ({why})" if why else name for name, why in late.items()]
                error = f"not publishing after {READY_SECONDS:g} s: {', '.join(names)}"
        except Exception as exc:  # whatever it is, the streams have to be given back
            logger.exception("scenario: cannot tell whether the streams are ready")
            error = redact_text(str(exc)) or type(exc).__name__
        # It gives the pictures back, and tries again what did not come back.
        needed = found.effects or error is not None
        undo = (lambda: self._undo(lambda: (ReadyCommand({}), []))) if needed else None
        return Begun(undo, error, began)

    def _sleep_until(self, at: float, stopped: Callable[[], bool]) -> None:
        while (left := at - time.monotonic()) > 0 and not stopped() and self._serving():
            time.sleep(min(left, POLL_SECONDS))

    def _start_command(self, found: Checked) -> tuple[ReadyCommand, list[str]]:
        """What starts the run: its picture effects, and its files from their beginning."""
        ready, gone = self._ready_command(found)
        stack = self.controller.v2_views()[0].stack
        streams, _, missing = self._streams(found.rewinds)
        cameras = {camera.id: camera for camera in stack.cameras}
        # A re-encoded stream is where its capture is.
        captures = {
            (stack.captures.port, f"{camera.id}/{stream.sensor}"): None
            for camera_id, name in found.rewinds
            if (camera := cameras.get(camera_id)) is not None and camera.kind == "capture"
            for stream in camera.streams
            if stream.name == name
        }
        return ReadyCommand(ready.effects, streams, tuple(captures)), [*gone, *missing]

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
        """Wait for the streams of the run to publish; those that do not, and why."""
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

    def _begin(self, scenario: Scenario, found: Checked, step: Step, planned: PlannedStep) -> Begun:
        def fault(action: str) -> tuple[LinkCommand, list[str]]:
            down = {Action.STALL: OutageMode.STALL, Action.RESET: OutageMode.RESET}
            links: dict[str, LinkFault | None] = {}
            for target in planned.target_names:
                link = LinkFault(scenario.faults(step, target), down.get(step.action))
                links[f"{target}@network"] = link if action == "stop" else None
            return LinkCommand(links), []

        def act(action: str) -> tuple[StreamsCommand, list[str]]:
            streams, captures, gone = self._streams(planned.targets)
            if action != "start" and not streams and not captures:
                raise _NotTaken("; ".join(gone))
            # Nothing holds a stream that is gone: there is nothing to give back.
            return StreamsCommand(action, streams, captures), [] if action == "start" else gone

        held: set[CameraKey] = set()

        def readers(action: str) -> tuple[RefuseCommand, list[str]]:
            refusal, on = READER_ACTIONS[step.action], action == "stop"
            stack = self.controller.v2_views()[0].stack
            port = self.controller.target_stack.server.rtsp_port
            found: list[CameraKey] = []
            gone: list[str] = []
            for target, camera, stream in _find(stack, planned.targets):
                if camera is None or stream is None:
                    gone.append(_gone(target))
                else:
                    found += doors(stack, camera, stream, refusal, port)
            if on and not found:
                raise _NotTaken("; ".join(gone) or "no reader of these streams can be refused")
            if on:
                held.update(found)
            # A stream that has a new path since is given back at both.
            command = RefuseCommand("run", tuple({*found, *held}), refusal, on)
            return command, gone if on else []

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
        elif step.action in READER_ACTIONS:
            command = readers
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


def _shown(document: dict[str, Any]) -> dict[str, Any]:
    """A run as a client that follows it needs it."""
    kept = ("vcam_version", "actions", "notes", "record_error")
    return {**document["run"], **{key: document[key] for key in kept}}


def _action_document(operation: Operation, asked: Any, at: float) -> dict[str, Any]:
    """What a client changed, ``at`` seconds into a run, and how it went.

    Not what it sent: a camera or an input can hold a password.
    """
    request = asked.get("request", asked) if isinstance(asked, dict) else {}
    named = request if isinstance(request, dict) else {}
    done = operation.to_dict()
    made = done["status"] == "succeeded" or done["config_persisted"]
    return {
        "at": at,
        "kind": operation.kind.removeprefix("v2."),
        "target": named.get("id") or named.get("name"),
        "status": done["status"],
        "error": done["error"]["message"] if done["error"] else None,
        # The engine knows it before it makes it.
        "revision": (done["result"] or {}).get("revision") if made else None,
    }


def _find(
    stack: StackV2, targets: Iterable[Target]
) -> Iterator[tuple[Target, CameraV2 | None, StreamSpec | None]]:
    """The camera and the stream of each target, None for one that is gone."""
    cameras = {camera.id: camera for camera in stack.cameras}
    for target in targets:
        camera = cameras.get(target[0])
        stream = next((s for s in camera.streams if s.name == target[1]), None) if camera else None
        yield target, camera, stream


def _gone(target: Target) -> str:
    return f"{'/'.join(target)} is not in the configuration any more"


def _publishers(
    stack: StackV2, targets: Iterable[Target], rtsp_port: int
) -> tuple[tuple[CameraKey, ...], tuple[CameraKey, ...], list[str]]:
    """``targets`` as the engine names them, its capture programs, and what is gone."""
    streams: list[CameraKey] = []
    captures: list[CameraKey] = []
    gone: list[str] = []
    for target, camera, stream in _find(stack, targets):
        if camera is None or stream is None:
            gone.append(_gone(target))
        elif camera.is_exact(stream):
            captures.append((stack.captures.port, f"{camera.id}/{stream.sensor}"))
        else:
            streams.append((camera.port or rtsp_port, camera.stream_path(stream)))
    return tuple(streams), tuple(dict.fromkeys(captures)), gone
