"""Supervised child processes: restart with backoff, and publishers of live sources.

The :class:`~vcam.supervisor.Supervisor`'s monitor thread owns every process
here: it starts them, ticks the live ones and restarts the ones that exit.
"""

from __future__ import annotations

import contextlib
import logging
import os
import shutil
import subprocess
import threading
import time
from collections import deque
from collections.abc import Callable
from dataclasses import dataclass, field

from .devices import DeviceError, Devices, Opened, stream_video
from .errors import ProbeError
from .ffmpeg import NOISE_BITRATE, build_sensor_command
from .models import CameraSpec, VideoSettings
from .picture import PictureEffect, PictureSwitch
from .probe import MediaInfo, probe
from .sources import display_source, redact_text

logger = logging.getLogger("vcam")

BACKOFF_BASE = 1.0
BACKOFF_MAX = 30.0
STABLE_RUNTIME = 20.0  # a publisher alive this long resets its backoff
#: Lines of a child's output kept to explain its exit.
TAIL_LINES = 8


@dataclass
class ManagedProcess:
    """A supervised child process with exponential backoff restart strategy.

    Monitors a child process and automatically restarts it on failure with
    exponential backoff (1s, 2s, 4s, ..., max 30s). Successful runtimes >= 20s
    reset the backoff counter, allowing new failures to restart quickly.

    Lifecycle:
        - start() launches the child and increments consecutive_failures on error.
        - If a process runs >= STABLE_RUNTIME (20s), consecutive_failures resets.
        - If consecutive_failures exceeds a threshold (configured elsewhere),
          gave_up is set and restart is abandoned.
        - The monitor thread checks retry_at deadlines and calls start() again.
        - When suspended=True (for simulation-driven stops), the monitor leaves
          the process alone; the simulation scheduler owns its stop/start cycle.

    Attributes:
        name: Human-readable process name for logging.
        command: Command argv to execute.
        kind: "server" or "publisher" (for logging).
        env: Optional extra environment variables (merged over os.environ).
        process: The running subprocess.Popen, or None if not running.
        restarts: Total number of restart attempts.
        consecutive_failures: Failures since the last successful run.
        started_at: Wall-clock time when the process started.
        last_exit_code: Exit code from the last run.
        retry_at: Wall-clock time to attempt the next restart.
        gave_up: If True, restart has been abandoned.
        suspended: If True, this process is paused by a simulation scheduler.
    """

    name: str
    command: list[str]
    kind: str  # "server" or "publisher"
    env: dict[str, str] | None = None
    """Extra environment for the child, merged over the supervisor's own.

    Used for secrets: argv is world-readable through /proc/<pid>/cmdline.
    """
    process: subprocess.Popen | None = None
    restarts: int = 0
    restart_budget_origin: int = 0
    manual_restarts: int = 0
    consecutive_failures: int = 0
    started_at: float | None = None
    last_exit_code: int | None = None
    retry_at: float = 0.0
    gave_up: bool = False
    suspended: bool = False
    """When set, the monitor leaves this process alone: a simulation scheduler
    owns its stop/start cycle, so stops are planned rather than failures."""
    held: bool = False
    """Stopped on request through the control API; not restarted until started
    again. Transient: never persisted; the supervisor re-applies it across
    engine stop/start by camera key."""
    before_start: Callable[[], object] | None = field(default=None, repr=False)
    """Runs before every spawn (including monitor restarts), while the child is down."""
    tail: deque[str] = field(default_factory=lambda: deque(maxlen=TAIL_LINES), repr=False)
    """The child's last lines of output, credentials redacted."""
    picture: PictureSwitch | None = field(default=None, repr=False)
    """Switches the picture effects ready in ``command``, if there are any."""
    _reader: threading.Thread | None = field(default=None, repr=False)

    @property
    def running(self) -> bool:
        process = self.process  # Read once: another thread may ask as this one sees it exit.
        return process is not None and process.poll() is None

    @property
    def pid(self) -> int | None:
        return self.process.pid if self.process is not None else None

    def start(self) -> bool:
        if self.running:
            return True  # already up (e.g. the monitor restarted it first)
        logger.debug("%s: %s", self.name, " ".join(display_source(arg) for arg in self.command))
        try:
            if self.before_start is not None:
                self.before_start()
            # Children stay in vcam's process group so that, if vcam itself is
            # killed, a service manager (launchd, systemd) reaps them with it
            # instead of leaving orphans holding the RTSP/API ports.
            self.process = subprocess.Popen(
                self.command,
                stdout=subprocess.PIPE,
                stderr=subprocess.STDOUT,
                stdin=subprocess.DEVNULL if self.picture is None else subprocess.PIPE,
                env={**os.environ, **self.env} if self.env else None,
            )
        except OSError as exc:
            logger.error("%s: failed to start: %s", self.name, exc)
            self.process = None
            self.consecutive_failures += 1
            self.retry_at = time.monotonic() + self.backoff()
            return False

        self.started_at = time.monotonic()
        self.tail.clear()
        taken = self.picture.attach(self.process.stdin) if self.picture is not None else None
        self._reader = threading.Thread(
            target=self._pump_output, args=(self.process, taken), daemon=True
        )
        self._reader.start()
        logger.info("%s: started (pid %s)", self.name, self.process.pid)
        return True

    def _pump_output(
        self, process: subprocess.Popen, taken: Callable[[str], bool] | None = None
    ) -> None:
        """Log what the child says, but for the lines that ``taken`` takes."""
        stream = process.stdout
        if stream is None:
            return
        for raw in stream:
            line = raw.decode("utf-8", errors="replace").rstrip()
            if taken is not None and taken(line):
                continue
            for arg in self.command:
                if display_source(arg) != arg:
                    line = line.replace(arg, display_source(arg))
            if line:
                self.tail.append(line)
                logger.info("[%s] %s", self.name, line)
        stream.close()

    def backoff(self) -> float:
        return min(BACKOFF_BASE * (2 ** max(self.consecutive_failures - 1, 0)), BACKOFF_MAX)

    def note_exit(self, code: int | None, *, planned: bool = False) -> None:
        uptime = time.monotonic() - self.started_at if self.started_at else 0.0
        self.last_exit_code = code
        self.process = None
        if planned:
            # A scheduled simulation stop is not a failure: it must not feed the
            # restart backoff, nor burn part of the --max-restarts budget.
            self.consecutive_failures = 0
            return
        if uptime >= STABLE_RUNTIME:
            self.consecutive_failures = 1
        else:
            self.consecutive_failures += 1
        self.retry_at = time.monotonic() + self.backoff()

    def stop(self, timeout: float = 5.0) -> None:
        if self.process is None:
            return
        if self.process.poll() is None:
            logger.info("%s: stopping", self.name)
            try:
                self.process.terminate()
                self.process.wait(timeout=timeout)
            except subprocess.TimeoutExpired:
                logger.warning("%s: did not exit, killing", self.name)
                self.process.kill()
                self.process.wait()
            except OSError:
                pass
        if self.process.stdin is not None:
            with contextlib.suppress(OSError):
                self.process.stdin.close()
        self.process = None


class Publisher(ManagedProcess):
    """An ffmpeg that publishes ``outputs``: one stream, or every stream of a sensor."""

    def __init__(self, name: str, outputs: list[tuple[CameraSpec, str]]) -> None:
        super().__init__(name=name, command=[], kind="publisher")
        self.outputs = outputs

    @property
    def effects(self) -> dict[int, frozenset[PictureEffect]]:
        """The picture effects that the command must have, by output."""
        return self.picture.ready if self.picture is not None else {}

    @property
    def returning(self) -> bool:
        """Whether it was started and nothing has gone wrong since."""
        return self.running

    def said(self) -> str:
        """Why it does not publish, as far as it says: its last lines, credentials redacted."""
        return "; ".join(list(self.tail)[-3:])


class FilePublisher(Publisher):
    """Publishes a file. Its command is built at every start, with the effects of the moment."""

    def __init__(
        self,
        outputs: list[tuple[CameraSpec, str]],
        *,
        info: MediaInfo | None,
        ffmpeg: str,
        log_level: str,
        name: str,
    ) -> None:
        super().__init__(name, outputs)
        self.info = info
        self.ffmpeg = ffmpeg
        self.log_level = log_level
        self.command = self._command()

    def start(self) -> bool:
        if not self.running:
            self.command = self._command()
        return super().start()

    def _command(self) -> list[str]:
        return build_sensor_command(
            self.outputs,
            info=self.info,
            ffmpeg=self.ffmpeg,
            log_level=self.log_level,
            effects=self.effects,
        )


class LivePublisher(Publisher):
    """Probe asynchronously before connecting; outages do not spend the restart budget."""

    def __init__(
        self,
        camera: CameraSpec,
        target_url: str,
        *,
        ffmpeg: str,
        ffprobe: str,
        log_level: str,
        max_restarts: int | None,
        outputs: list[tuple[CameraSpec, str]] | None = None,
        name: str | None = None,
    ) -> None:
        # Every stream this upstream session publishes; one unless a sensor is shared.
        super().__init__(name or camera.name, outputs or [(camera, target_url)])
        self.camera = camera
        self.target_url = target_url
        self.ffmpeg = ffmpeg
        self.ffprobe = ffprobe
        self.log_level = log_level
        self.max_restarts = max_restarts
        self.info: MediaInfo | None = None
        self.state = "waiting-for-source"
        self.source_failures = 0
        self.launches = 0
        self.failed_restarts = 0
        self._planned_restart = False
        self._source_thread: threading.Thread | None = None
        self._source_done = threading.Event()
        self._source_error: str | None = None

    def start(self) -> bool:
        if self.running or self._source_thread is not None or self.suspended or self.held:
            return True
        if shutil.which(self.ffprobe) is None:
            logger.error("%s: %s not found on PATH", self.name, self.ffprobe)
            self.gave_up = True
            self.state = "failed"
            return False
        self._source_done.clear()
        self._source_thread = threading.Thread(
            target=self._open_source, name=f"vcam-source-{self.name}", daemon=True
        )
        self._source_thread.start()
        return True

    def _open_source(self) -> None:
        """Check the source before ffmpeg connects; runs on the ``vcam-source`` thread."""
        try:
            self.info = probe(
                self.camera.source, ffprobe=self.ffprobe, timeout=self.camera.source_timeout
            )
            self._source_error = None if self.info.codec else "source has no video stream"
        except ProbeError as exc:
            self.info = None
            self._source_error = str(exc)
        finally:
            self._source_done.set()

    @property
    def returning(self) -> bool:
        looking = self._source_thread is not None and not self.source_failures
        return self.running or looking

    def said(self) -> str:
        return redact_text(self._source_error or "") or super().said()

    def tick(self, now: float) -> None:
        if self.held:
            if self.process is not None and not self.running:
                self.note_exit(self.process.poll(), planned=True)
            self.state = "stopped"
            return
        if self.running:
            self.state = "running"
            return
        if self.suspended or self.gave_up:
            return
        if self.process is not None:
            code = self.process.poll()
            logger.warning("%s: exited with code %s", self.name, code)
            self.note_exit(code)
            self.state = "failed"
            return
        if self._source_thread is not None:
            if not self._source_done.is_set():
                return
            self._source_thread.join()
            self._source_thread = None
            if self._source_error is not None:
                self._wait_for_source(now, self._source_error)
                return
            outage = self.source_failures > 0
            self.source_failures = 0
            planned = self._planned_restart
            self._planned_restart = False
            if self.launches:
                if (
                    not outage
                    and not planned
                    and self.max_restarts is not None
                    and self.failed_restarts >= self.max_restarts
                ):
                    self.gave_up = True
                    self.state = "failed"
                    logger.error("%s: giving up (--max-restarts)", self.name)
                    return
                if not planned:
                    self.restarts += 1
                if not outage and not planned:
                    self.failed_restarts += 1
            self.command = self._command()
            self.launches += 1
            self.state = "starting" if super().start() else "failed"
            return
        if now >= self.retry_at:
            self.start()

    def _command(self) -> list[str]:
        return build_sensor_command(
            self.outputs,
            info=self.info,
            ffmpeg=self.ffmpeg,
            log_level=self.log_level,
            effects=self.effects,
        )

    def _wait_for_source(self, now: float, error: str) -> None:
        """Retry later with the outage backoff, which spends no restart budget."""
        self.state = "waiting-for-source"
        self.source_failures += 1
        delay = min(BACKOFF_BASE * 2 ** min(self.source_failures - 1, 5), BACKOFF_MAX)
        self.retry_at = now + delay
        logger.warning("%s: waiting-for-source (%s); retry in %gs", self.name, error, delay)

    def stop(self, timeout: float = 5.0) -> None:
        if self.suspended or self.held:
            self._planned_restart = True
        if self._source_thread is not None:
            self._source_thread.join(timeout=self.camera.source_timeout + 1)
            self._source_thread = None
        super().stop(timeout)


class DevicePublisher(LivePublisher):
    """Publishes a camera of the host: resolve and open the device, then watch for its first frame.

    The device is resolved to its current index or path at every start, so
    a replugged camera is found again. A device that never delivers a frame
    (on macOS, an app that cannot get camera access leaves ffmpeg waiting
    forever) is killed after ``source_timeout`` with ``SIGKILL``, which a
    waiting ffmpeg needs. Either way, and when ffmpeg exits before its first
    frame (as on a refused access), the streams go back to
    ``waiting-for-source`` with the reason ``device_unavailable`` and
    ffmpeg's last lines, without matching their text. Like a live outage,
    that spends no restart budget.
    """

    def __init__(
        self,
        camera: CameraSpec,
        target_url: str,
        *,
        devices: Devices,
        delivering: Callable[[], bool],
        ffmpeg: str,
        log_level: str,
        max_restarts: int | None,
        outputs: list[tuple[CameraSpec, str]] | None = None,
        name: str | None = None,
    ) -> None:
        super().__init__(
            camera,
            target_url,
            ffmpeg=ffmpeg,
            ffprobe="",
            log_level=log_level,
            max_restarts=max_restarts,
            outputs=outputs,
            name=name,
        )
        self.devices = devices
        #: Whether the first stream is ready on its server, which takes a decoded frame.
        self.delivering = delivering
        self.deadline = camera.source_timeout
        self.opened: Opened | None = None
        self.reason: str | None = None
        self.last_error: str | None = None
        self._delivered = False

    def start(self) -> bool:
        if self.running or self._source_thread is not None or self.suspended or self.held:
            return True
        # Each attempt has its own event and result: an attempt that outlives a
        # stop (a listing or a probe can take seconds) cannot answer the next one.
        done = self._source_done = threading.Event()
        self._source_thread = threading.Thread(
            target=self._open_attempt, args=(done,), name=f"vcam-source-{self.name}", daemon=True
        )
        self._source_thread.start()
        return True

    def _open_attempt(self, done: threading.Event) -> None:
        opened: Opened | None = None
        error: str | None = None
        try:
            opened = self.devices.open(str(self.camera.source), self.camera.device_format)
        except DeviceError as exc:
            error = exc.message
        except Exception as exc:  # a backend failure must not kill the thread silently
            error = f"cannot open the device: {exc}"
        if done is self._source_done:
            self.opened, self._source_error = opened, error
        done.set()

    def _videos(self) -> list[VideoSettings]:
        """The settings of each stream; its bitrate must not smooth the noise of a run."""
        return [
            camera.video.model_copy(update={"bitrate": NOISE_BITRATE})
            if camera.video.bitrate is None and PictureEffect.NOISE in self.effects.get(output, ())
            else camera.video
            for output, (camera, _) in enumerate(self.outputs)
        ]

    def _command(self) -> list[str]:
        assert self.opened is not None
        fmt = self.opened.format
        outputs = [
            (camera.model_copy(update={"video": stream_video(video, fmt)}), url)
            for (camera, url), video in zip(self.outputs, self._videos(), strict=True)
        ]
        self._delivered = False
        return build_sensor_command(
            outputs,
            ffmpeg=self.ffmpeg,
            log_level=self.log_level,
            input_args=self.opened.input_args,
            effects=self.effects,
        )

    def tick(self, now: float) -> None:
        if self.held or self.suspended or self.gave_up:
            super().tick(now)
            return
        if self._source_thread is not None and self._source_done.is_set() and self._source_error:
            self._unavailable(now, self._source_error, from_open=True)
            return
        if self.running and not self._delivered:
            if self.delivering():
                self._delivered = True
                self.reason = self.last_error = None
            elif self._started_for() >= self.deadline:
                self._kill()
                self._unavailable(
                    now,
                    f"the device delivered no frame within {self.deadline:g} s; "
                    "on macOS, check that the app running the engine has camera access",
                )
                return
        elif self.process is not None and not self.running and not self._delivered:
            code = self.process.poll()
            self.note_exit(code, planned=True)
            self._unavailable(now, self._last_lines() or f"ffmpeg exited with code {code}")
            return
        super().tick(now)
        if self.running and not self._delivered:
            self.state = "starting"  # alive, but no frame yet

    def _started_for(self) -> float:
        return time.monotonic() - self.started_at if self.started_at is not None else 0.0

    def _unavailable(self, now: float, message: str, *, from_open: bool = False) -> None:
        if from_open:
            assert self._source_thread is not None
            self._source_thread.join()
            self._source_thread = None
        self.reason = "device_unavailable"
        self.last_error = redact_text(message)
        self._wait_for_source(now, self.last_error)

    def _kill(self) -> None:
        """``SIGKILL``: an ffmpeg waiting for camera access ignores ``SIGTERM``."""
        process = self.process
        if process is not None and process.poll() is None:
            logger.warning("%s: no frame from the device; killing ffmpeg", self.name)
            with contextlib.suppress(OSError):
                process.kill()
            process.wait()
        self.note_exit(process.poll() if process is not None else None, planned=True)

    def _last_lines(self) -> str:
        if self._reader is not None:
            self._reader.join(timeout=1.0)
        return Publisher.said(self)

    def stop(self, timeout: float = 5.0) -> None:
        if self.running and not self._delivered:
            self._kill()
        super().stop(timeout)
