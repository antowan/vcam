"""One execution of a scenario: its steps, fired on time and undone.

:class:`ScenarioRun` keeps the time on a thread of its own and records what
really happened. It does not know how a stream is stopped: it calls ``begin``,
which acts and gives back what undoes it.
"""

from __future__ import annotations

import logging
import threading
import time
import uuid
from collections.abc import Callable
from dataclasses import dataclass, field
from typing import Any

from .scenario import Checked, PlannedStep, Scenario, Step

logger = logging.getLogger("vcam")

#: How long between two looks at whether the engine still serves.
LOOK_SECONDS = 1.0
#: How often what undoes a step is tried before the run gives up on it.
UNDO_TRIES = 3


@dataclass
class Undone:
    """What became of undoing a step."""

    error: str | None = None
    at: float | None = None
    """When the streams were back, on the monotonic clock, if it is not now."""


Undo = Callable[[], Undone]


@dataclass
class Begun:
    """What a step did: how to undo it, if there is something to undo, and what failed."""

    undo: Undo | None = None
    error: str | None = None
    at: float | None = None
    """When the engine began to act, on the monotonic clock; None if it never did."""


Begin = Callable[[Step, PlannedStep], Begun]
#: Makes the streams ready for a run; it gives up once what it is given says so.
Prepare = Callable[[Callable[[], bool]], Begun]


@dataclass
class Firing:
    """One firing of a step, planned and as it happened, in seconds from the start of the run."""

    step: int
    at: float
    until: float
    started_at: float | None = None
    ended_at: float | None = None
    error: str | None = None
    end_error: str | None = None
    undo: Undo | None = field(default=None, repr=False)

    def to_dict(self) -> dict[str, Any]:
        return {
            "step": self.step,
            "at": self.at,
            "until": self.until,
            "started_at": self.started_at,
            "ended_at": self.ended_at,
            "error": self.error,
            "end_error": self.end_error,
        }


class ScenarioRun:
    """Plays ``scenario`` once, on a thread that no client holds."""

    def __init__(
        self,
        scenario: Scenario,
        checked: Checked,
        prepare: Prepare,
        begin: Begin,
        serving: Callable[[], bool],
        notify: Callable[[dict[str, Any]], None],
    ) -> None:
        self.id = uuid.uuid4().hex
        self.scenario, self.checked = scenario, checked
        self._prepare, self._begin = prepare, begin
        self._serving, self._notify = serving, notify
        self.status = "preparing"
        """``preparing`` and ``running``, then ``completed``, ``stopped``, ``interrupted``
        (the engine stopped) or ``failed`` (the streams could not be made ready)."""
        self.error: str | None = None
        """What failed as the streams were made ready, or given back at the end."""
        self.started_at = time.time()
        self.finished_at: float | None = None
        self._elapsed: float | None = 0.0
        self.firings = sorted(
            (
                Firing(index, start, end)
                for index, step in enumerate(checked.steps)
                for start, end in step.firings
            ),
            key=lambda firing: (firing.at, firing.step),
        )
        self._origin = time.monotonic()
        self._back_at = 0.0
        """When the last step undone is really over, on the monotonic clock."""
        self._stop = threading.Event()
        self._lock = threading.Lock()
        self._thread = threading.Thread(target=self._play, name="vcam-scenario", daemon=True)

    # -- what the API calls ---------------------------------------------------

    def start(self) -> None:
        self._thread.start()

    def stop(self) -> None:
        """End the run now; every step that is on is undone first (see :meth:`wait`)."""
        self._stop.set()

    def wait(self, timeout: float | None = None) -> bool:
        """Whether the run is over within ``timeout`` seconds."""
        self._thread.join(timeout)
        return not self._thread.is_alive()

    @property
    def active(self) -> bool:
        return self.finished_at is None

    @property
    def elapsed(self) -> float:
        """Seconds of the run so far, 0 until its streams are ready."""
        elapsed = self._elapsed  # once: the run may start meanwhile
        return round(self._now() if elapsed is None else elapsed, 3)

    def to_dict(self) -> dict[str, Any]:
        with self._lock:
            return {
                "id": self.id,
                "scenario": self.scenario.scenario,
                "status": self.status,
                "error": self.error,
                "duration": self.scenario.duration,
                "started_at": self.started_at,
                "finished_at": self.finished_at,
                "elapsed": self.elapsed,
                "restarts": self.checked.restarts,
                "rewinds": self.checked.rewind_names,
                "steps": [step.to_dict() for step in self.checked.steps],
                "firings": [firing.to_dict() for firing in self.firings],
            }

    # -- the thread -----------------------------------------------------------

    def _now(self) -> float:
        return time.monotonic() - self._origin

    def _play(self) -> None:
        status, prepared = "interrupted", Begun()
        try:
            prepared = self._prepare(self._stop.is_set)
            status = self._steps() if self._ready(prepared) else "failed"
        except Exception:  # the streams must come back whatever went wrong
            logger.exception("scenario %s: the run failed", self.scenario.scenario)
        try:
            for firing in self.firings:
                self._end(firing)
            if prepared.undo is not None:
                # A picture comes back a moment after it is told to: let it.
                while (left := self._back_at - time.monotonic()) > 0 and self._serving():
                    time.sleep(min(left, LOOK_SECONDS))
                self.error = self._undo(prepared.undo).error or self.error
        finally:
            with self._lock:
                if self._elapsed is None:
                    self._elapsed = self._now()
                self.status, self.finished_at = status, time.time()
        log = logger.warning if self.error else logger.info
        why = f": {self.error}" if self.error else ""
        log("scenario %s: %s%s", self.scenario.scenario, status, why)
        self._notify({"id": self.id, "scenario": self.scenario.scenario, "status": status})

    def _ready(self, prepared: Begun) -> bool:
        """Start the time of the run, unless the streams are not ready for it."""
        if prepared.error is not None and not self._stop.is_set() and self._serving():
            self.error = prepared.error
            return False
        with self._lock:
            self._origin, self.started_at = time.monotonic(), time.time()
            self.status, self._elapsed = "running", None
        return True

    def _steps(self) -> str:
        """Fire each step in time; how the run ended."""
        # At one time, what ends comes before what starts: steps may touch.
        moments = sorted(
            [
                *((firing.at, 1, number) for number, firing in enumerate(self.firings)),
                *(
                    (firing.until, 0, number)
                    for number, firing in enumerate(self.firings)
                    if firing.until > firing.at
                ),
            ]
        )
        for at, starts, number in moments:
            if (ended := self._sleep_until(at)) is not None:
                return ended
            (self._start if starts else self._end)(self.firings[number])
        return self._sleep_until(self.scenario.duration) or "completed"

    def _sleep_until(self, at: float) -> str | None:
        """Wait for ``at``; why the run ends before it, if it does."""
        while True:
            left = at - self._now()
            if self._stop.wait(max(0.0, min(left, LOOK_SECONDS))):
                return "stopped"
            if not self._serving():
                return "interrupted"
            if left <= LOOK_SECONDS:
                return None

    def _start(self, firing: Firing) -> None:
        planned = self.checked.steps[firing.step]
        sent = self._now()
        begun = self._begin(self.scenario.steps[firing.step], planned)
        with self._lock:
            firing.undo, firing.error = begun.undo, begun.error
            fired = begun.at is not None or begun.undo is not None
            if fired:
                at = sent if begun.at is None else begun.at - self._origin
                firing.started_at = round(at, 3)
                if begun.undo is None:
                    firing.ended_at = round(self._now(), 3)
        self._tell(firing, "started" if fired else "failed")

    def _end(self, firing: Firing) -> None:
        if firing.undo is None:
            return
        undone = self._undo(firing.undo)
        if undone.at is not None:
            self._back_at = max(self._back_at, undone.at)
        at = self._now() if undone.at is None else undone.at - self._origin
        with self._lock:
            firing.undo, firing.ended_at = None, round(at, 3)
            firing.end_error = undone.error
        self._tell(firing, "ended")

    def _undo(self, undo: Undo) -> Undone:
        undone = Undone()
        for attempt in range(UNDO_TRIES):
            if attempt:
                time.sleep(LOOK_SECONDS)
            try:
                undone = undo()
            except Exception as exc:  # the other streams must come back too
                logger.exception("scenario %s: cannot undo a step", self.scenario.scenario)
                undone = Undone(str(exc) or type(exc).__name__)
            if not self._serving():
                return Undone()  # Nothing is served, and the next start serves every stream.
            if undone.error is None:
                break
        return undone

    def _tell(self, firing: Firing, phase: str) -> None:
        step = self.checked.steps[firing.step]
        error = firing.end_error if phase == "ended" else firing.error
        log = logger.warning if error else logger.info
        log(
            "scenario %s: step %d (%s) %s%s",
            self.scenario.scenario,
            firing.step + 1,
            step.action.value,
            phase,
            f": {error}" if error else "",
        )
        self._notify(
            {
                "id": self.id,
                "scenario": self.scenario.scenario,
                "status": self.status,
                "phase": phase,
                "action": step.action.value,
                "targets": step.target_names,
                **firing.to_dict(),
            }
        )
