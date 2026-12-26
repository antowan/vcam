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
class Begun:
    """What a step did: how to undo it, if there is something to undo, and what failed."""

    undo: Callable[[], str | None] | None = None
    """Gives back what failed, or None."""
    error: str | None = None
    at: float | None = None
    """When the engine began to act, on the monotonic clock; None if it never did."""


Begin = Callable[[Step, PlannedStep], Begun]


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
    undo: Callable[[], str | None] | None = field(default=None, repr=False)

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
        begin: Begin,
        serving: Callable[[], bool],
        notify: Callable[[dict[str, Any]], None],
    ) -> None:
        self.id = uuid.uuid4().hex
        self.scenario, self.checked = scenario, checked
        self._begin, self._serving, self._notify = begin, serving, notify
        self.status = "running"
        """``running``, then ``completed``, ``stopped`` or ``interrupted`` (the engine stopped)."""
        self.started_at = time.time()
        self.finished_at: float | None = None
        self._elapsed: float | None = None
        self.firings = sorted(
            (
                Firing(index, start, end)
                for index, step in enumerate(checked.steps)
                for start, end in step.firings
            ),
            key=lambda firing: (firing.at, firing.step),
        )
        self._origin = time.monotonic()
        self._stop = threading.Event()
        self._lock = threading.Lock()
        self._thread = threading.Thread(target=self._play, name="vcam-scenario", daemon=True)

    # -- what the API calls ---------------------------------------------------

    def start(self) -> None:
        self._origin, self.started_at = time.monotonic(), time.time()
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

    def to_dict(self) -> dict[str, Any]:
        with self._lock:
            return {
                "id": self.id,
                "scenario": self.scenario.scenario,
                "status": self.status,
                "duration": self.scenario.duration,
                "started_at": self.started_at,
                "finished_at": self.finished_at,
                "elapsed": round(self._now() if self._elapsed is None else self._elapsed, 3),
                "steps": [step.to_dict() for step in self.checked.steps],
                "firings": [firing.to_dict() for firing in self.firings],
            }

    # -- the thread -----------------------------------------------------------

    def _now(self) -> float:
        return time.monotonic() - self._origin

    def _play(self) -> None:
        status = "interrupted"
        try:
            status = self._steps()
        except Exception:  # the streams must come back whatever went wrong
            logger.exception("scenario %s: the run failed", self.scenario.scenario)
        try:
            for firing in self.firings:
                self._end(firing)
        finally:
            with self._lock:
                self._elapsed = self._now()
                self.status, self.finished_at = status, time.time()
        logger.info("scenario %s: %s", self.scenario.scenario, status)
        self._notify({"id": self.id, "scenario": self.scenario.scenario, "status": status})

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
        error = None
        for attempt in range(UNDO_TRIES):
            if attempt:
                time.sleep(LOOK_SECONDS)
            try:
                error = firing.undo()
            except Exception as exc:  # the other streams must come back too
                logger.exception("scenario %s: cannot undo a step", self.scenario.scenario)
                error = str(exc) or type(exc).__name__
            if not self._serving():
                error = None  # Nothing is served, and the next start serves every stream.
            if error is None:
                break
        with self._lock:
            firing.undo, firing.ended_at = None, round(self._now(), 3)
            firing.end_error = error
        self._tell(firing, "ended")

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
