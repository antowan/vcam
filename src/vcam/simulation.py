"""The `flaky` simulation mode: a publisher taken down and brought back on a cycle."""

from __future__ import annotations

import logging
from typing import TYPE_CHECKING

from .errors import SupervisorError
from .models import SimulationSpec
from .synchronized import SyncMember

if TYPE_CHECKING:
    from .supervisor import CameraRuntime

logger = logging.getLogger("vcam")


class SimulationScheduler:
    """Takes a `flaky` camera's publisher down and back up on a cycle.

    The publisher is flagged ``suspended`` for the duration, which keeps the
    monitor's crash-restart logic out of the scheduled cycle: a planned stop
    counts neither against the restart backoff nor the restart budget.

    Only ``flaky`` needs this. The other modes, ``stutter`` included, are
    expressed inside a single ffmpeg filter graph — swapping publishers mid-run
    tears the path's stream down and leaves attached readers stalled for good.
    """

    def __init__(self, runtime: CameraRuntime, spec: SimulationSpec, now: float) -> None:
        self.runtime = runtime
        if isinstance(runtime.process, SyncMember):
            raise SupervisorError("simulations are not supported on synchronized publishers")
        self.process = runtime.process
        self.spec = spec
        self.state = "up"  # "up" | "event"
        self._next_event = now + spec.interval

    def restart(self, now: float) -> None:
        """Begin the cycle again at ``now``, up; whoever asks starts the publisher."""
        self.process.suspended = False
        self.state = "up"
        self._next_event = now + self.spec.interval

    @property
    def state_label(self) -> str:
        return "up" if self.state == "up" else "down"

    def tick(self, now: float) -> None:
        if now < self._next_event:
            return
        if self.state == "up":
            self._begin(now)
        else:
            self._end(now)

    def _begin(self, now: float) -> None:
        logger.info(
            "%s: [simulation] dropping the stream for %gs",
            self.runtime.camera.name,
            self.spec.duration,
        )
        self.process.suspended = True
        self.process.stop()
        self.state = "event"
        self._next_event = now + self.spec.duration

    def _end(self, now: float) -> None:
        logger.info("%s: [simulation] stream restored", self.runtime.camera.name)
        self.process.suspended = False
        if not getattr(self.process, "held", False):
            self.process.start()
        self.state = "up"
        self._next_event = now + self.spec.interval
