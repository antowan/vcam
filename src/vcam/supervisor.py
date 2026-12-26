"""Run and supervise the MediaMTX servers and their ffmpeg publishers."""

from __future__ import annotations

import contextlib
import dataclasses
import json
import logging
import os
import queue
import signal
import socket
import threading
import time
import uuid
from collections.abc import Callable
from concurrent.futures import Future
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

from . import devices, encoders
from .capture_host import (
    CaptureHost,
    CaptureProgram,
    LinkFault,
    program_routes,
    served_copies,
)
from .commands import (
    CameraCommand,
    ClockCommand,
    ControlCommand,
    EngineCommand,
    LinkCommand,
    PictureCommand,
    ReadyCommand,
    StepResult,
    StreamsCommand,
)
from .errors import SupervisorError, VcamError
from .ffmpeg import effective_mode, encoded_for
from .mediamtx import (
    UDP_BLOCK_SIZE,
    MediaMTXAPIError,
    MediaMTXClient,
    ServerInstance,
    build_auth_users,
    plan_instances,
    write_server_config,
)
from .models import (
    CameraSpec,
    CameraStack,
    NetworkCopySpec,
    ReplaySpec,
    SimulationMode,
    StreamMode,
)
from .picture import PictureSwitch, StreamEffects
from .probe import MediaInfo, try_probe
from .processes import DevicePublisher, FilePublisher, LivePublisher, ManagedProcess, Publisher
from .reconcile import (
    CameraKey,
    MediaAdmission,
    Places,
    camera_key,
    capture_memory_rejections,
    enabled_by_key,
    file_stamp,
    moved_holds,
    plan_changes,
    publishing,
    scope,
)
from .refusals import Refusals, RefuseCommand
from .render import clock_input, needs_render
from .service import running_vcam_command
from .simulation import SimulationScheduler
from .sources import display_source
from .synchronized import CopySource, SyncGroup, SyncMember, admit_source, start_together

logger = logging.getLogger("vcam")

#: Environment variable carrying the reader password to a spawned `vcam replay`.
REPLAY_PASSWORD_ENV = "VCAM_REPLAY_PASSWORD"

#: Bound on queued control commands; submitters get queue.Full beyond it.
COMMAND_QUEUE_SIZE = 32
#: How long the capture servers get to apply new faults; the monitor loop waits for them.
LINK_SECONDS = 2.0
#: How long before a server that did not change which readers it takes is asked again:
#: twice as long each time, up to a maximum.
REFUSALS_RETRY_BASE = 0.5
REFUSALS_RETRY_MAX = 10.0


@dataclass
class CameraRuntime:
    camera: CameraSpec
    instance: ServerInstance
    mode: StreamMode
    info: MediaInfo | None
    read_url: str
    """Credential-free URL, safe for logs and the health file."""
    read_url_with_credentials: str
    """URL a reader can use directly; carries credentials when auth is enabled."""
    process: ManagedProcess | SyncMember
    scheduler: SimulationScheduler | None = None
    """Drives the dropout cycle of a flaky camera, None otherwise."""
    generation: str = field(default_factory=lambda: uuid.uuid4().hex)

    @property
    def encoder(self) -> str | None:
        """The encoder a transcoded stream runs, with `auto` resolved; None for a copy."""
        if self.mode is not StreamMode.TRANSCODE:
            return None
        on_clock = self.camera.sync_group is not None
        return encoders.resolve_known(self._encoded().video, on_clock=on_clock)

    def _encoded(self) -> CameraSpec:
        """The camera as its ffmpeg publishes it, with the picture effects made ready."""
        picture = self.process.picture if isinstance(self.process, ManagedProcess) else None
        ready = picture.ready_on(self.camera.name) if picture is not None else ()
        return encoded_for(self.camera, self.info, ready)

    def refresh_mode(self) -> None:
        """Say how the publisher serves the stream, once it or its source changed."""
        self.mode = effective_mode(self._encoded(), self.info)


@dataclass
class ReplayRuntime:
    replay: ReplaySpec
    read_url: str
    """Credential-free URL, safe for logs and the health file."""
    read_url_with_credentials: str
    process: ManagedProcess


def build_replay_command(
    replay: ReplaySpec,
    stack: CameraStack,
    *,
    host: str,
    verbose: bool = False,
    timeline: tuple[int, float] | None = None,
) -> list[str]:
    """The `vcam replay` invocation the supervisor spawns for one capture.

    ``timeline`` is a scene's ``(epoch_ns, loop_period)``: the replay plays
    that shared timeline instead of one copy per reader.
    """
    command = [
        *running_vcam_command(),
        "replay",
        str(replay.source),
        "--path",
        replay.name,
        "--host",
        host,
        "--port",
        str(replay.port),
        "--speed",
        str(replay.speed),
    ]
    command.append("--loop" if replay.loop else "--no-loop")
    if not replay.rewrite_on_loop:
        command.append("--no-rewrite-on-loop")
    if replay.sdp is not None:
        command += ["--sdp", str(replay.sdp)]
    if timeline is not None:
        command += ["--epoch-ns", str(timeline[0]), "--loop-period", repr(timeline[1])]
    if stack.server.auth is not None:
        # The password goes through the environment instead: see
        # build_replay_env.
        command += ["--username", stack.server.auth.username]
    if verbose:
        command.append("--verbose")
    return command


def build_replay_env(stack: CameraStack) -> dict[str, str]:
    """Extra environment for a spawned `vcam replay`.

    The reader password is passed here rather than on the command line because
    argv is readable by every user on the box via /proc/<pid>/cmdline — the
    same reason the camera credentials go into a MediaMTX config file.
    """
    if stack.server.auth is None:
        return {}
    return {REPLAY_PASSWORD_ENV: stack.server.auth.password}


class ApplyError(SupervisorError):
    """Some changes of a granular apply failed; the others took effect."""

    def __init__(self, failures: dict[str, str]) -> None:
        self.failures = failures
        super().__init__("; ".join(f"{name}: {error}" for name, error in failures.items()))


def _held(process: object) -> bool:
    """Whether a publisher is stopped on purpose: by itself or with its clock."""
    if isinstance(process, SyncMember):
        return process.held or process.group.held
    return bool(getattr(process, "held", False))


class Supervisor:
    """Owns the whole lifecycle: servers, publishers, health and shutdown.

    The thread running :meth:`run` is the only one that mutates runtime state.
    Other threads (the control API) interact through :meth:`submit`, whose
    commands the monitor loop executes, and through the ``on_tick`` hook,
    which also runs on that thread.
    """

    def __init__(
        self,
        stack: CameraStack,
        mediamtx_binary: Path | None,
        *,
        work_dir: Path,
        ffmpeg: str = "ffmpeg",
        ffprobe: str = "ffprobe",
        ffmpeg_log_level: str = "warning",
        health_file: Path | None = None,
        verify: bool = True,
        max_restarts: int | None = None,
        on_ready: Callable[[list[CameraRuntime]], None] | None = None,
        allow_empty: bool = False,
        on_tick: Callable[[Supervisor], None] | None = None,
    ) -> None:
        self.stack = stack
        self.mediamtx_binary = mediamtx_binary
        self.work_dir = work_dir
        self.ffmpeg = ffmpeg
        # `encoder: auto` resolves against what this ffmpeg can really use.
        encoders.configure(ffmpeg)
        # Device sources are listed and opened with the same ffmpeg.
        devices.configure(ffmpeg)
        self.ffprobe = ffprobe
        self.ffmpeg_log_level = ffmpeg_log_level
        self.health_file = health_file
        self.verify = verify
        self.max_restarts = max_restarts
        self.on_ready = on_ready
        self.allow_empty = allow_empty
        self.held_keys: set[CameraKey] = set()
        # Where the served stack has each stream, so that a stop follows it.
        self.places: Places = {}
        # Clocks stopped on request; like held cameras, they stay stopped
        # across engine restarts until started again.
        self.held_groups: set[str] = set()
        # Faults set on copies for a while, apart from the configuration.
        self.link_faults: dict[str, LinkFault] = {}
        # Streams that turn new readers away for a while.
        self.refusals = Refusals()
        self._refusals_retry: float | None = None
        """When to apply them again: a server did not, or a change ended some."""
        self._refusals_failed = 0
        """How many times in a row a server did not."""
        # Picture effects that streams can get for a while, apart from it too.
        self.effects: dict[CameraKey, StreamEffects] = {}
        self._not_back: set[CameraKey] = set()
        self._clocks_not_back: set[str] = set()
        self._ready_for = ReadyCommand({})
        """The last one carried out."""
        """Streams whose publisher did not start again as their effects changed."""
        # Epochs of scenes whose members are all replays, chosen on first use.
        self.scene_epochs: dict[str, int] = {}
        self._capture_periods: dict[tuple[Path, Path | None, tuple[int, ...]], float] = {}
        """Cameras stopped through the control API; survives engine stop/start."""
        """Controlled mode: an empty stack is valid, cameras come later."""
        self.on_tick = on_tick

        self.engine_state = "stopped"
        self.commands: queue.Queue[ControlCommand] = queue.Queue(maxsize=COMMAND_QUEUE_SIZE)
        self._admission_lock = threading.Lock()
        self._wake = threading.Event()
        self.instances: list[ServerInstance] = []
        self.servers: list[ManagedProcess] = []
        self.runtimes: list[CameraRuntime] = []
        self.replays: list[ReplayRuntime] = []
        self.capture_hosts: dict[int, CaptureHost] = {}
        self.sync_groups: list[SyncGroup] = []
        self._stop = threading.Event()

    @property
    def stopping(self) -> bool:
        """True once the daemon is exiting (not merely the engine stopped)."""
        return self._stop.is_set()

    # -- lifecycle -----------------------------------------------------------

    def _install_signal_handlers(self) -> None:
        def handler(signum: int, _frame: Any) -> None:
            logger.info("received signal %s, shutting down", signal.Signals(signum).name)
            self._stop.set()
            self._wake.set()

        for sig in (signal.SIGINT, signal.SIGTERM):
            # Not on the main thread (e.g. under a test runner); skip.
            with contextlib.suppress(ValueError):
                signal.signal(sig, handler)

    def prepare(self, admission: MediaAdmission | None = None) -> None:
        """Validate sources, plan instances and render server configs."""
        # Library callers and CLI overrides can mutate models after validation.
        self.stack = CameraStack.model_validate(self.stack.model_dump())
        self.instances, self.servers, self.runtimes = [], [], []
        self.replays, self.sync_groups = [], []
        cameras = self.stack.enabled_cameras
        replays = self.stack.enabled_replays
        if not cameras and not replays and not self.allow_empty:
            raise SupervisorError("no enabled cameras or replays to serve")

        missing = [
            camera
            for camera in cameras
            if isinstance(camera.source, Path) and not camera.source.is_file()
        ]
        missing_captures = [replay for replay in replays if not replay.source.is_file()]
        if missing or missing_captures:
            unresolved: list[CameraSpec | ReplaySpec] = [*missing, *missing_captures]
            details = "\n".join(f"  - {item.name}: {item.source}" for item in unresolved)
            raise SupervisorError(f"source file(s) not found:\n{details}")
        if over := capture_memory_rejections(self.stack, set()):
            raise SupervisorError(over[0].reason)

        self.work_dir.mkdir(parents=True, exist_ok=True)
        self.instances = plan_instances(self.stack)
        if self.instances and self.mediamtx_binary is None:
            raise SupervisorError("a MediaMTX binary is required to serve cameras or ingest")

        for instance in self.instances:
            self.servers.append(self._server_process(instance))

        grouped: dict[str, list[CameraSpec]] = {}
        for camera in cameras:
            if camera.sync_group is not None:
                grouped.setdefault(camera.sync_group, []).append(camera)
        sync_members = {}
        for name, members in grouped.items():
            group = self._build_group(name, members, admission)
            self.sync_groups.append(group)
            sync_members.update({member.name: member for member in group.members})

        shared: dict[str, ManagedProcess] = {}
        for instance in self.instances:
            for camera in instance.cameras:
                self.runtimes.append(
                    self._build_runtime(camera, instance, sync_members, admission, shared)
                )

        self.replays = [self._build_replay(replay) for replay in replays]

    def _capture_host(self, port: int, bind: str, udp_ports: str | None = None) -> CaptureHost:
        host = self.capture_hosts.get(port)
        if host is not None and (host.bind, host.udp_ports) == (bind, udp_ports):
            return host
        if host is not None:
            # captures.host or captures.udp_ports changed: every program on the port
            # changed with it and was dropped, so the server restarts empty.
            host.process.stop()
            del self.capture_hosts[port]
        programs_file = self.work_dir / f"capture-{port}.json"
        status_file = self.work_dir / f"capture-{port}.status.json"
        command = [
            *running_vcam_command(),
            "capture-server",
            "--programs",
            str(programs_file),
            "--status",
            str(status_file),
            "--host",
            bind,
            "--port",
            str(port),
        ]
        if udp_ports is not None:
            command += ["--udp-ports", udp_ports]
        if logger.isEnabledFor(logging.DEBUG):
            command.append("--verbose")
        host = CaptureHost(
            port=port,
            process=ManagedProcess(name=f"capture server :{port}", kind="server", command=command),
            programs_file=programs_file,
            status_file=status_file,
            bind=bind,
            udp_ports=udp_ports,
            refusing=self.refusals.at(port),
        )
        host.process.before_start = host.write
        self.capture_hosts[port] = host
        return host

    def _host_of(self, replay: ReplaySpec) -> CaptureHost:
        """The capture server that plays ``replay``, a capture program."""
        bind = replay.host or self.stack.server.host
        return self._capture_host(replay.port, bind, replay.udp_ports)

    def _sync_copies(self, stack: CameraStack | None) -> None:
        """Serve the faulted copies ``stack`` declares (none for ``None``), in place.

        Each capture server gets its new copies in one rewrite of its programs
        file: a copy added, changed or removed restarts nothing, its stream
        included, and the readers of a copy whose faults change stay connected.
        """
        wanted = served_copies(stack, self.link_faults) if stack is not None else {}
        for copy in stack.enabled_copies if stack is not None else []:
            self._capture_host(copy.port, copy.host or self.stack.server.host, copy.udp_ports)
        for port, host in self.capture_hosts.items():
            host.set_copies(wanted.get(port, {}))

    def copy_report(self, copy: NetworkCopySpec) -> dict[str, Any]:
        """The observed state of a faulted copy, as its capture server reports it."""
        host = self.capture_hosts.get(copy.port)
        if host is None:
            return {"state": "stopped"}
        return host.copy_report(copy.name)

    def _prune_capture_hosts(self) -> None:
        """Stop capture servers left with nothing to serve, freeing their ports."""
        for port, host in list(self.capture_hosts.items()):
            if not host.serves:
                host.process.stop()
                del self.capture_hosts[port]

    def _capture_program(self, replay: ReplaySpec) -> ReplayRuntime:
        stack = self.stack
        group = replay.sync_group

        def spec() -> dict[str, Any]:
            timeline = self._scene_timeline(group) if group is not None else None
            return {
                "name": replay.name,
                "source": str(replay.source),
                "sdp": str(replay.sdp) if replay.sdp is not None else None,
                "speed": replay.speed,
                "epoch_ns": timeline[0] if timeline is not None else None,
                "loop_period": timeline[1] if timeline is not None else None,
                "routes": program_routes(replay, stack.replay_auth(replay)),
            }

        process = CaptureProgram(
            name=replay.name,
            kind="capture",
            command=[],
            host=self._host_of(replay),
            spec=spec,
            path=replay.path,
        )
        return ReplayRuntime(
            replay=replay,
            read_url=stack.replay_url(replay, with_credentials=False),
            read_url_with_credentials=stack.replay_url(replay),
            process=process,
        )

    def _build_replay(self, replay: ReplaySpec) -> ReplayRuntime:
        if replay.capture:
            return self._capture_program(replay)
        stack = self.stack
        verbose = logger.isEnabledFor(logging.DEBUG)

        def command(timeline: tuple[int, float] | None) -> list[str]:
            return build_replay_command(
                replay, stack, host=stack.server.host, verbose=verbose, timeline=timeline
            )

        process = ManagedProcess(
            name=replay.name,
            kind="replay",
            command=command(None),
            env=build_replay_env(stack) or None,
        )
        if replay.sync_group is not None:
            group = replay.sync_group

            def refresh() -> None:
                # Every spawn, monitor restarts included, plays the scene's
                # current timeline.
                timeline = self._scene_timeline(group)
                if timeline is not None:
                    process.command = command(timeline)

            process.before_start = refresh
        return ReplayRuntime(
            replay=replay,
            read_url=stack.replay_url(replay, with_credentials=False),
            read_url_with_credentials=stack.replay_url(replay),
            process=process,
        )

    def _capture_period(self, replay: ReplaySpec) -> float | None:
        """A capture's own loop length, cached while the files are unchanged.

        While a file cannot be read, the last length read, which the rest of the
        scene plays: the capture server serves the capture once it is back.
        """
        from .replay_source import load
        from .replay_timeline import scene_loop_length

        try:
            stamps = tuple(file_stamp(replay.source))
            if replay.sdp is not None:
                stamps += file_stamp(replay.sdp)
            key = (replay.source, replay.sdp, stamps)
            if key not in self._capture_periods:
                source = load(replay.source, sdp_override=replay.sdp)
                self._capture_periods[key] = scene_loop_length(source)
        except (VcamError, OSError, ValueError) as exc:
            logger.warning("%s: cannot read the capture: %s", replay.name, exc)
            files = (replay.source, replay.sdp)
            known = [p for key, p in self._capture_periods.items() if key[:2] == files]
            return known[-1] if known and known[-1] > 0 else None
        # The last one read stays last: it is the one the scene plays.
        period = self._capture_periods[key] = self._capture_periods.pop(key)
        return period if period > 0 else None

    def _scene_timeline(self, name: str) -> tuple[int, float] | None:
        """``(epoch_ns, loop_period)`` that replays on scene ``name`` play.

        A scene with cameras uses their clock: loop 0 starts with frame 0 of
        the running epoch, and a loop lasts ``frames / rate``. None while that
        clock is stopped or failed. A scene of replays alone keeps one epoch
        from its first use until the engine stops, and loops at the length of
        its first replay's capture.
        """
        group = next((g for g in self.sync_groups if g.name == name), None)
        if group is not None:
            if group.held or not group.epoch_ns:
                return None
            source = group.members[0].source
            lead_ns = round(group.lead * 1_000_000_000 / source.rate)
            return group.epoch_ns + lead_ns, float(source.frames / source.rate)
        members = [r for r in self.stack.enabled_replays if r.sync_group == name]
        if not members:
            return None
        period = self._capture_period(members[0])
        if period is None:
            return None
        epoch = self.scene_epochs.setdefault(name, time.monotonic_ns())
        return epoch, period

    def _start_replay(self, replay: ReplayRuntime) -> bool:
        """Start a replay; a scene replay waits, held, while its clock is not running."""
        if replay.replay.capture and (replay.replay.port, replay.replay.name) in self.held_keys:
            replay.process.held = True  # Its camera was stopped through the API.
            return True
        group = replay.replay.sync_group
        if group is not None and self._scene_timeline(group) is None:
            replay.process.held = True
            return True
        if isinstance(replay.process, CaptureProgram):
            # A change made while it was stopped removed its server if nothing else
            # was on it: a start needs one that the engine watches and stops.
            replay.process.host = self._host_of(replay.replay)
        replay.process.held = False
        return replay.process.start()

    def _restart_scene_replays(self, name: str) -> None:
        """Move the replays of scene ``name`` onto its current timeline."""
        for replay in self.replays:
            if replay.replay.sync_group == name:
                replay.process.stop()
                self._start_replay(replay)

    def _build_group(
        self, name: str, members: list[CameraSpec], admission: MediaAdmission | None
    ) -> SyncGroup:
        def source(camera: CameraSpec) -> CopySource:
            # A transcoded stream or effects play from a render, made here
            # unless admission made it already.
            path = clock_input(camera, self.ffmpeg)
            if admission is not None and path in admission.synchronized:
                return admission.synchronized[path]
            return admit_source(path)

        group = SyncGroup(
            name,
            [(c.name, source(c), self.stack.publish_url(c)) for c in members],
            self.max_restarts,
        )
        for camera, member in zip(members, group.members, strict=True):
            member.held = camera_key(self.stack, camera) in self.held_keys
        return group

    def _server_process(self, instance: ServerInstance) -> ManagedProcess:
        def write_config() -> None:
            # MediaMTX watches its config file, so it is only (re)generated
            # while the server is down; a running server learns of granular
            # path changes through its API instead.
            closed = self.refusals.at(instance.rtsp_port)
            write_server_config(instance, self.stack.server, self.work_dir, self.stack, closed)

        write_config()
        assert instance.config_path is not None
        return ManagedProcess(
            name=instance.label,
            kind="server",
            command=[str(self.mediamtx_binary), str(instance.config_path)],
            before_start=write_config,
        )

    def _build_runtime(
        self,
        camera: CameraSpec,
        instance: ServerInstance,
        sync_members: dict[str, SyncMember],
        admission: MediaAdmission | None = None,
        shared: dict[str, ManagedProcess] | None = None,
    ) -> CameraRuntime:
        """Build one camera's runtime.

        The cameras of a shared sensor reuse the publisher ``shared`` holds for
        it, which is built for all of the sensor's enabled cameras on first use.
        """
        info = None
        if not camera.is_live:
            info = admission.media.get(Path(camera.source)) if admission else None
            if info is None:
                info = try_probe(camera.source, ffprobe=self.ffprobe)
        reused = False
        if camera.sync_group is not None:
            # A rendered stream was transcoded once, before its clock started.
            mode = StreamMode.TRANSCODE if needs_render(camera) else StreamMode.COPY
            publisher: ManagedProcess | SyncMember = sync_members[camera.name]
        else:
            mode = effective_mode(camera, info)
            cache = shared if shared is not None else {}
            if camera.sensor is not None and camera.sensor in cache:
                publisher, reused = cache[camera.sensor], True
            else:
                members = [camera]
                if camera.sensor is not None:
                    members = [c for c in self.stack.enabled_cameras if c.sensor == camera.sensor]
                    cache[camera.sensor] = publisher = self._publisher(members, info, instance)
                else:
                    publisher = self._publisher(members, info, instance)
        runtime = CameraRuntime(
            camera=camera,
            instance=instance,
            mode=mode,
            info=info,
            read_url=self.stack.read_url(camera, with_credentials=False),
            read_url_with_credentials=self.stack.read_url(camera),
            process=publisher,
        )
        if isinstance(publisher, ManagedProcess):
            runtime.refresh_mode()
        if camera.simulation.mode is SimulationMode.FLAKY and not reused:
            runtime.scheduler = SimulationScheduler(runtime, camera.simulation, time.monotonic())
        return runtime

    def _publisher(
        self, cameras: list[CameraSpec], info: MediaInfo | None, instance: ServerInstance
    ) -> Publisher:
        """One ffmpeg publishing ``cameras``: one camera, or every stream of a sensor."""
        outputs = [(camera, self.stack.publish_url(camera)) for camera in cameras]
        first = cameras[0]
        name = first.name if len(cameras) == 1 else f"sensor {first.sensor}"
        if first.is_device:
            publisher: Publisher = DevicePublisher(
                first,
                outputs[0][1],
                devices=devices.configure(self.ffmpeg),
                delivering=lambda: first.path_suffix() in _ready_paths(instance.api_url),
                ffmpeg=self.ffmpeg,
                log_level=self.ffmpeg_log_level,
                max_restarts=self.max_restarts,
                outputs=outputs,
                name=name,
            )
        elif first.is_live:
            publisher = LivePublisher(
                first,
                outputs[0][1],
                ffmpeg=self.ffmpeg,
                ffprobe=self.ffprobe,
                log_level=self.ffmpeg_log_level,
                max_restarts=self.max_restarts,
                outputs=outputs,
                name=name,
            )
        else:
            publisher = FilePublisher(
                outputs,
                info=info,
                ffmpeg=self.ffmpeg,
                log_level=self.ffmpeg_log_level,
                name=name,
            )
        publisher.picture = self._picture_switch(cameras)
        return publisher

    def _picture_switch(self, cameras: list[CameraSpec]) -> PictureSwitch | None:
        """The switch of one ffmpeg publishing ``cameras``; None when none can get an effect."""
        keys = {camera.name: camera_key(self.stack, camera) for camera in cameras}
        streams = {name: self.effects[key] for name, key in keys.items() if key in self.effects}
        if not streams:
            return None
        return PictureSwitch(list(keys), streams, cameras[0].start_offset)

    def run(self) -> int:
        """Start everything and block until interrupted. Returns an exit code."""
        self._install_signal_handlers()
        try:
            self.prepare()
            return self._serve()
        finally:
            self.shutdown()

    def _serve(self) -> int:
        if not self._start_engine():
            return 0
        return self._monitor()

    def _start_engine(self, *, strict: bool = False) -> bool:
        """Start the prepared processes; False if a stop request cut it short."""
        self.engine_state = "starting"
        for server in self.servers:
            if not server.start():
                raise SupervisorError(f"could not start {server.name}")

        for instance in self.instances:
            host = (
                self.stack.ingest.host
                if instance.ingest and self.stack.ingest is not None
                else "127.0.0.1"
            )
            if host in {"0.0.0.0", "::", ""}:
                host = "127.0.0.1" if host != "::" else "::1"
            if not _wait_for_port(host, instance.rtsp_port, timeout=15.0, stop=self._stop):
                if self._stop.is_set():
                    return False
                # The RTSP port is the one being waited on, but MediaMTX exits
                # if *any* of its listeners collide, so naming only the RTSP
                # port sends people looking at the wrong thing.
                raise SupervisorError(
                    f"MediaMTX did not open RTSP port {instance.rtsp_port} in time "
                    f"(it also needs API port {instance.api_port} and UDP "
                    f"{instance.rtp_port}-{instance.rtp_port + UDP_BLOCK_SIZE - 1}; "
                    "check the MediaMTX log above for 'address already in use')"
                )

        if self._stop.is_set():
            return False
        # Capture programs first: the derived streams of a capture camera read them.
        early = [r for r in self.replays if r.replay.capture and r.replay.sync_group is None]
        for replay in early:
            self._start_replay(replay)
        self._wait_for_captures()
        for process, runtimes in self._publishers():
            if any(camera_key(self.stack, r.camera) in self.held_keys for r in runtimes):
                process.held = True
                continue
            if not process.start() and strict:
                raise SupervisorError(f"could not start camera {runtimes[0].camera.name}")
        for group in self.sync_groups:
            if group.name in self.held_groups:
                group.held = True
                continue
            group.start(service=self._tick_sync_groups)

        for replay in self.replays:
            if replay in early:
                continue
            if not self._start_replay(replay) and strict:
                raise SupervisorError(f"could not start replay {replay.replay.name}")
        self._sync_copies(self.stack)

        if self.verify:
            self._verify_streams()
            self._verify_replays()

        if self._stop.is_set():
            return False
        self.engine_state = "running"
        if self.on_ready is not None:
            self.on_ready(self.runtimes)
        return True

    def _monitor(self) -> int:
        health_interval = 5.0
        last_health = 0.0
        last_tick = 0.0

        while not self._stop.is_set():
            handled = self._drain_commands(limit=1)
            if self._stop.is_set():
                break
            now = time.monotonic()
            self._tick_sync_groups()
            self._end_refusals(now)

            for process in self._all_processes():
                if isinstance(process, LivePublisher):
                    process.tick(now)
                    continue
                if process.held:
                    if process.process is not None and not process.running:
                        process.note_exit(process.process.poll(), planned=True)
                    continue
                if process.running:
                    continue
                if process.process is not None:
                    code = process.process.poll()
                    if process.suspended:
                        logger.info("%s: stopped (simulation)", process.name)
                        process.note_exit(code, planned=True)
                    else:
                        level = logger.info if self._stop.is_set() else logger.warning
                        level("%s: exited with code %s", process.name, code)
                        process.note_exit(code)
                    continue
                if process.suspended:
                    # The simulation scheduler owns this stop/start cycle.
                    continue
                if now < process.retry_at:
                    continue
                if (
                    self.max_restarts is not None
                    and process.restarts - process.restart_budget_origin >= self.max_restarts
                ):
                    if not process.gave_up:
                        process.gave_up = True
                        logger.error(
                            "%s: giving up after %s restarts (--max-restarts)",
                            process.name,
                            process.restarts,
                        )
                    continue
                process.restarts += 1
                logger.info("%s: restart #%s", process.name, process.restarts)
                process.start()

            for runtime in self.runtimes:
                if isinstance(runtime.process, LivePublisher):
                    runtime.info = runtime.process.info
                    runtime.refresh_mode()
                if runtime.scheduler is not None:
                    runtime.scheduler.tick(now)

            if self.health_file is not None and now - last_health >= health_interval:
                self._write_health()
                last_health = now

            if handled:
                last_tick = now
            elif self.on_tick is not None and now - last_tick >= 1.0:
                self.on_tick(self)
                last_tick = now

            if not self.commands.empty():
                continue
            longest = 0.1 if self.sync_groups else 1.0
            self._wake.wait(self.refusals.wait(time.monotonic(), longest))
            self._wake.clear()

        self.shutdown()
        return 0

    def _all_processes(self) -> list[ManagedProcess]:
        return [
            *self.servers,
            *(host.process for host in self.capture_hosts.values()),
            *(process for process, _ in self._publishers()),
            *(replay.process for replay in self.replays),
        ]

    def _wait_for_captures(self, names: set[str] | None = None, timeout: float = 15.0) -> None:
        """Wait until capture servers serve ``names`` (default: every program)."""
        for host in self.capture_hosts.values():
            if host.process.running:
                wanted = set(host.programs) if names is None else names & set(host.programs)
                host.wait_applied(wanted, timeout, self._stop)

    def _publishers(self) -> list[tuple[Publisher, list[CameraRuntime]]]:
        """Each ffmpeg publisher once, with the runtimes it publishes (several for a sensor)."""
        publishers: dict[int, tuple[Publisher, list[CameraRuntime]]] = {}
        for runtime in self.runtimes:
            if isinstance(runtime.process, Publisher):
                entry = publishers.setdefault(id(runtime.process), (runtime.process, []))
                entry[1].append(runtime)
        return list(publishers.values())

    def shutdown(self) -> None:
        """Stop every owned child for good: the daemon is exiting."""
        with self._admission_lock:
            self._stop.set()
        self._cancel_pending()
        self._wake.set()
        self._stop_all()
        self.engine_state = "stopped"
        if self.health_file is not None:
            self._write_health()

    def _stop_all(self) -> None:
        actions = [
            *(replay.process.stop for replay in self.replays),
            *(process.stop for process, _ in self._publishers()),
            *(group.stop for group in self.sync_groups),
            *(server.stop for server in self.servers),
            lambda: self._sync_copies(None),
            self._prune_capture_hosts,
        ]
        errors = []
        for action in actions:
            try:
                action()
            except (OSError, SupervisorError) as exc:
                logger.error("resource cleanup failed: %s", exc)
                errors.append(str(exc))
        if errors:
            raise SupervisorError("shutdown failed: " + "; ".join(errors))

    # -- control commands (executed on the monitor thread) --------------------

    def submit(self, command: ControlCommand) -> Future:
        """Queue a command for the monitor loop; raises ``queue.Full`` when busy."""
        with self._admission_lock:
            if self._stop.is_set():
                raise SupervisorError("vcam is shutting down")
            self.commands.put_nowait(command)
        self._wake.set()
        return command.future

    def _drain_commands(self, limit: int = COMMAND_QUEUE_SIZE) -> bool:
        handled = False
        for _ in range(limit):
            if self._stop.is_set():
                break
            try:
                command = self.commands.get_nowait()
            except queue.Empty:
                break
            handled = True
            if not command.future.set_running_or_notify_cancel():
                continue
            try:
                try:
                    result = self._execute(command)
                finally:
                    # A client polling a terminal operation must already see the
                    # resulting topology, including a partially applied failure.
                    if self.on_tick is not None:
                        self.on_tick(self)
            except Exception as exc:  # reported through the future
                command.future.set_exception(exc)
            else:
                command.future.set_result(result)
        if self._stop.is_set():
            self._cancel_pending()
        return handled

    def _cancel_pending(self) -> None:
        while True:
            try:
                command = self.commands.get_nowait()
            except queue.Empty:
                return
            command.future.cancel()

    def _execute(self, command: ControlCommand) -> dict[str, Any] | StepResult:
        if isinstance(command, EngineCommand):
            return self._engine_action(command.action)
        if isinstance(command, CameraCommand):
            return self._camera_action(command.key, command.action)
        if isinstance(command, ClockCommand):
            clocks = [self._clock_action(name, command.action) for name in command.groups]
            captures = [self._capture_action(key, command.action) for key in command.captures]
            streams: list[dict[str, Any]] = []
            acted: set[int] = set()
            for key in command.streams:
                runtime = self.runtime_for(key)
                if runtime is not None and id(runtime.process) in acted:
                    # The stream's shared sensor was already acted on, with it.
                    state = self._camera_state(runtime)
                    streams.append({"camera": {"port": key[0], "name": key[1]}, "state": state})
                    continue
                streams.append(self._camera_action(key, command.action))
                if (runtime := self.runtime_for(key)) is not None:
                    acted.add(id(runtime.process))
            result: dict[str, Any] = {"clocks": clocks, "streams": streams}
            if captures:
                result["captures"] = captures
            return result
        if isinstance(command, StreamsCommand):
            return self._act_on_each(command)
        if isinstance(command, LinkCommand):
            return self._fault_links(command.links)
        if isinstance(command, RefuseCommand):
            return self._refuse(command)
        if isinstance(command, ReadyCommand):
            return self._make_ready(command)
        if isinstance(command, PictureCommand):
            return self._switch_picture(command)
        if command.before_apply is not None:
            command.before_apply()
        if command.renamed and command.renamed[0] in self.held_keys:
            self.held_keys.add(command.renamed[1])
        return self._apply(
            command.stack, full=command.full, places=command.places, admission=command.admission
        )

    def _engine_stop(self) -> None:
        """Stop serving but keep the loop (and the control API) alive."""
        self.engine_state = "stopping"
        try:
            self._stop_all()
        finally:
            self.instances, self.servers, self.runtimes = [], [], []
            self.replays, self.sync_groups = [], []
            self.scene_epochs = {}
            self.engine_state = "stopped"

    def _engine_start(self, admission: MediaAdmission | None = None) -> None:
        try:
            self.prepare(admission)
            if not self._start_engine(strict=True):
                raise SupervisorError("start interrupted by shutdown")
        except Exception:
            self._engine_stop()
            self.engine_state = "failed"
            raise

    def _engine_action(self, action: str) -> dict[str, Any]:
        if action not in {"start", "stop", "restart"}:
            raise ValueError(f"unknown engine action {action!r}")
        if action in {"stop", "restart"} and self.engine_state != "stopped":
            self._engine_stop()
        if action in {"start", "restart"} and self.engine_state != "running":
            self._engine_start()
        return {"engine": self.engine_state}

    def runtime_for(self, key: CameraKey) -> CameraRuntime | None:
        return next(
            (r for r in self.runtimes if camera_key(self.stack, r.camera) == key),
            None,
        )

    def _camera_action(self, key: CameraKey, action: str) -> dict[str, Any]:
        if action not in {"start", "stop", "restart"}:
            raise ValueError(f"unknown camera action {action!r}")
        runtime = self.runtime_for(key)
        if runtime is None and action != "stop" and self.engine_state == "running":
            camera = enabled_by_key(self.stack).get(key)
            if camera is not None and camera.sync_group is None:
                # Declared but not served (an earlier start failed): retry it.
                self.held_keys.discard(key)
                new_instance = self._instance_for(key[0]) is None
                if new_instance:
                    planned = plan_instances(self.stack, existing=self.instances)
                    self._start_instance(next(i for i in planned if i.rtsp_port == key[0]))
                if camera.sensor is None:
                    self._add_camera(camera, key, declare_path=not new_instance)
                else:
                    self._add_sensor(camera.sensor, declare=lambda _: not new_instance)
                runtime = self.runtime_for(key)
        if runtime is None:
            if action == "start":
                self.held_keys.discard(key)  # It starts with the engine again.
            raise LookupError(f"camera {key[1]!r} on port {key[0]} is not being served")
        process = runtime.process
        if isinstance(process, SyncMember):
            return self._member_action(key, runtime, process, action)
        # A shared sensor's streams come from one ffmpeg: they stop and start together.
        keys = {
            (r.instance.rtsp_port, r.camera.name) for r in self.runtimes if r.process is process
        }
        if action in {"stop", "restart"}:
            process.held = True
            self.held_keys |= keys
            process.stop()
        if action in {"start", "restart"}:
            process.held = False
            self.held_keys -= keys
            process.gave_up = False
            process.restart_budget_origin = process.restarts
            if action == "restart":
                process.manual_restarts += 1
            process.consecutive_failures = 0
            process.retry_at = 0.0
            if isinstance(process, LivePublisher):
                process.failed_restarts = 0
                process.state = "waiting-for-source"
            if not process.start():
                raise SupervisorError(f"camera {key[1]!r} on port {key[0]} failed to start")
        return {"camera": {"port": key[0], "name": key[1]}, "state": self._camera_state(runtime)}

    def _act_on_each(self, command: StreamsCommand) -> StepResult:
        """Act on each capture and stream of ``command``, whatever happens to the others."""
        result = StepResult(time.monotonic(), [])
        for key in command.captures:
            try:
                report = self._capture_action(key, command.action)
            except (LookupError, OSError, VcamError) as exc:
                result.errors.append(str(exc))
                continue
            if command.action != "stop" and report["state"] in ("failed", "starting"):
                why = report.get("last_error") or "not served yet"
                result.errors.append(f"capture {key[1]!r} on port {key[0]}: {why}")
        acted: set[int] = set()
        for key in command.streams:
            runtime = self.runtime_for(key)
            if runtime is not None:
                if id(runtime.process) in acted:
                    continue  # Published with a stream that was already acted on.
                acted.add(id(runtime.process))
            try:
                self._camera_action(key, command.action)
            except (LookupError, OSError, VcamError) as exc:
                result.errors.append(str(exc))
        return result

    def _fault_links(self, links: dict[str, LinkFault | None]) -> StepResult:
        result = StepResult(time.monotonic(), [])
        served = {copy.name for copy in self.stack.enabled_copies}
        if missing := sorted(name for name, link in links.items() if link and name not in served):
            result.errors.append(f"no such faulted copy: {', '.join(missing)}")
        for name, link in links.items():
            if link is None:
                self.link_faults.pop(name, None)
            elif name in served:
                self.link_faults[name] = link
        if self.engine_state == "running":
            self._sync_copies(self.stack)
            if late := self._wait_for_links(set(links)):
                result.errors.append(f"the capture server did not apply it to {', '.join(late)}")
        return result

    def _refuse(self, command: RefuseCommand) -> StepResult:
        """Turn new readers away, or take them again; nothing restarts.

        One that lasts a given time and fails at a door is taken back at all of
        them: whoever asked is told that it failed.
        """
        result = StepResult(time.monotonic(), [])
        before, self.refusals = self.refusals, self.refusals.updated(command, result.began)
        if self.engine_state == "running":
            failed = self._apply_refusals()
            ports = {port for port, _ in command.doors}
            # What another server still has to do is not a failure of this command.
            result.errors.extend(error for port, error in failed.items() if port in ports)
            if late := self._wait_for_links({name for _, name in command.doors}):
                result.errors.append(f"the capture server did not apply it to {', '.join(late)}")
            if result.errors and command.seconds is not None:
                self.refusals = before
                self._apply_refusals()
        return result

    def _end_refusals(self, now: float) -> None:
        """End those that are over, and try again what a server did not apply."""
        over = self.refusals.over(now)
        if over:
            self.refusals = self.refusals.left(now)
        elif self._refusals_retry is None or now < self._refusals_retry:
            return
        level = logging.DEBUG if self._refusals_failed else logging.WARNING
        for error in self._apply_refusals().values():
            logger.log(level, "cannot change yet which readers are taken: %s", error)
        # Until then, its programs are not those the capture server reports on.
        self._wait_for_links({name for _, name in over})

    def _apply_refusals(self) -> dict[int, str]:
        """Have every server do what ``refusals`` says; what failed, by port.

        The monitor tries again, less and less often: a server that hangs holds
        this thread each time.
        """
        errors: dict[int, str] = {}
        for port, host in self.capture_hosts.items():
            try:
                host.refuse(self.refusals.at(port))
            except OSError as exc:
                errors[port] = f"capture server :{port}: {exc}"
        running = {server.name for server in self.servers if server.running}
        for instance in self.instances:
            # One that is down reads its users again as it starts.
            if not instance.ingest and instance.label in running:
                try:
                    self._set_users(instance)
                except MediaMTXAPIError as exc:
                    errors[instance.rtsp_port] = f"{instance.label}: {exc}"
        self._refusals_retry = None
        if errors:
            delay = REFUSALS_RETRY_BASE * 2 ** min(self._refusals_failed, 9)
            self._refusals_retry = time.monotonic() + min(delay, REFUSALS_RETRY_MAX)
        self._refusals_failed = self._refusals_failed + 1 if errors else 0
        return errors

    def _set_users(self, instance: ServerInstance) -> None:
        """Tell a running server who may read its cameras now, if that changed."""
        port = instance.rtsp_port
        cameras = [c for key, c in enabled_by_key(self.stack).items() if key[0] == port]
        users = build_auth_users(self.stack.server, cameras, self.refusals.at(port))
        if users != instance.users:
            # Unknown if it fails: an answer that is lost does not say.
            instance.users = None
            MediaMTXClient(instance.api_url).set_users(users)
            instance.users = users

    def _make_ready(self, command: ReadyCommand) -> StepResult:
        """Give the publishers their effects, and start again those that change or rewind."""
        wanted = command.effects
        before = {key: stream.ready for key, stream in self.effects.items()}
        changed = {key for key in {*before, *wanted} if before.get(key) != wanted.get(key)}
        retried, self._not_back = self._not_back, set()
        self.effects = {
            key: StreamEffects(ready) if key in changed else self.effects[key]
            for key, ready in wanted.items()
        }
        self._ready_for = command
        rewound = set(command.streams)
        again: list[tuple[Publisher, list[CameraRuntime]]] = []
        for process, runtimes in self._publishers():
            keys = {camera_key(self.stack, runtime.camera) for runtime in runtimes}
            if changed & keys or (not process.running and retried & keys):
                process.picture = self._picture_switch([camera for camera, _ in process.outputs])
                for runtime in runtimes:
                    runtime.refresh_mode()
                changes = not process.suspended
            else:
                changes = False
            if not process.held and (changes or rewound & keys):
                again.append((process, runtimes))  # Any other takes them as it starts.
        # All stop, then all start, so that they start together.
        for process, _ in again:
            process.stop()
        epoch_ns, errors = self._rewind_timelines(command)
        began = epoch_ns / 1e9 if command.streams or command.captures else time.monotonic()
        # Those that read a capture come last, once it is served.
        again.sort(key=lambda item: not isinstance(item[0], FilePublisher))
        waited = not command.captures
        for process, runtimes in again:
            if not waited and not isinstance(process, FilePublisher):
                self._wait_for_captures({name for _, name in command.captures})
                waited = True
            keys = {camera_key(self.stack, runtime.camera) for runtime in runtimes}
            for runtime in runtimes:
                if runtime.scheduler is not None and rewound & keys:
                    runtime.scheduler.restart(began)
            try:
                self._camera_action(camera_key(self.stack, runtimes[0].camera), "restart")
            except (LookupError, OSError, VcamError) as exc:
                self._not_back |= keys
                errors.append(str(exc))
        return StepResult(began, errors)

    def _rewind_timelines(self, command: ReadyCommand) -> tuple[int, list[str]]:
        """Start the clocks and captures of ``command`` from their beginning, on one epoch."""
        members = [
            runtime.process
            for runtime in self.runtimes
            if isinstance(runtime.process, SyncMember)
            and camera_key(self.stack, runtime.camera) in command.streams
        ]
        names = {member.group.name for member in members} | self._clocks_not_back
        groups = [group for group in self.sync_groups if group.name in names and not group.held]
        errors = []
        for group in groups:
            try:
                group.stop()
            except SupervisorError as exc:
                errors.append(str(exc))
        epoch_ns, failed = start_together(groups, self._tick_sync_groups)
        self._clocks_not_back = set(failed)
        scenes = {group.name for group in groups}
        for replay in self.replays:
            scene = replay.replay.sync_group
            if (
                replay.process.held
                or scene in scenes
                or (replay.replay.port, replay.replay.name) not in command.captures
            ):
                continue
            if scene is None:
                assert isinstance(replay.process, CaptureProgram)
                replay.process.stop()
                replay.process.renew(epoch_ns)
                self._start_replay(replay)
            elif not any(group.name == scene for group in self.sync_groups):
                self.scene_epochs[scene] = epoch_ns  # A scene of captures alone.
                scenes.add(scene)
        for name in scenes:
            self._restart_scene_replays(name)
        return epoch_ns, errors + list(failed.values())

    def _switch_picture(self, command: PictureCommand) -> StepResult:
        errors: list[str] = []
        if not command.ready.keys() <= self.effects.keys():
            others = {key: stream.ready for key, stream in self.effects.items()}
            errors = self._make_ready(ReadyCommand({**others, **command.ready})).errors
        result = StepResult(time.monotonic(), errors)
        times = []
        for key in command.streams:
            runtime = self.runtime_for(key)
            process = runtime.process if runtime is not None else None
            if (
                not isinstance(process, Publisher)
                or (picture := process.picture) is None
                or command.effect not in picture.ready_on(key[1])
            ):
                if command.on:
                    result.errors.append(f"{key[1]!r} on port {key[0]} cannot get this effect now")
                elif key in self.effects:
                    # Its next publisher must not start with it.
                    self.effects[key].on.discard(command.effect)
                continue
            at = picture.switch(key[1], command.effect, command.on)
            if at is not None:
                times.append(at)
            elif command.on and not process.returning:
                result.errors.append(f"{key[1]!r} on port {key[0]} is not publishing now")
        return dataclasses.replace(result, began=min(times, default=result.began))

    def not_ready(self) -> dict[str, str]:
        """The streams of the last :class:`ReadyCommand` that are not back, and what they said."""
        late: dict[str, str] = {}
        urls = {i.api_url for i in self.instances} if self._ready_for.streams else set()
        ready = {url: _ready_paths(url) for url in urls}
        for runtime in self.runtimes:
            process = runtime.process
            if _held(process) or getattr(process, "suspended", False):
                continue
            picture = process.picture if isinstance(process, Publisher) else None
            if picture is not None:
                back = process.running and picture.publishing
            elif camera_key(self.stack, runtime.camera) in self._ready_for.streams:
                paths = ready.get(runtime.instance.api_url, set())
                back = process.running and runtime.camera.name in paths
            else:
                continue
            if not back:
                late[runtime.camera.name] = process.said()
        for replay in self.replays:
            key = (replay.replay.port, replay.replay.name)
            if key in self._ready_for.captures and isinstance(replay.process, CaptureProgram):
                report = replay.process.report()
                if report["state"] not in ("running", "stopped"):
                    late[key[1]] = report.get("last_error") or ""
        return late

    def _wait_for_links(self, names: set[str]) -> list[str]:
        """Give the capture servers a moment to serve these as asked; those they do not."""
        deadline = time.monotonic() + LINK_SECONDS
        while True:
            late = [(host, host.unapplied(names)) for host in self.capture_hosts.values()]
            # A server that is down is this thread's to restart: do not wait for it.
            waiting = any(copies and host.process.running for host, copies in late)
            if not waiting or time.monotonic() >= deadline or self._stop.is_set():
                return sorted(name for _, copies in late for name in copies)
            self._tick_sync_groups()
            self._stop.wait(0.05)

    def _capture_action(self, key: CameraKey, action: str) -> dict[str, Any]:
        """Stop, start or restart one capture program: its camera's exact stream."""
        if action not in {"start", "stop", "restart"}:
            raise ValueError(f"unknown capture action {action!r}")
        replay = next(
            (r for r in self.replays if r.replay.capture and (r.replay.port, r.replay.name) == key),
            None,
        )
        if replay is None:
            if action == "start":
                self.held_keys.discard(key)
            raise LookupError(f"capture {key[1]!r} on port {key[0]} is not being served")
        assert isinstance(replay.process, CaptureProgram)
        # Starting a capture that is served leaves its readers alone.
        renew = action == "restart" or replay.process.report()["state"] in ("stopped", "failed")
        if action in {"stop", "restart"}:
            self.held_keys.add(key)
            replay.process.held = True
            replay.process.stop()
        if action in {"start", "restart"}:
            self.held_keys.discard(key)
            replay.process.held = False
            if renew:
                replay.process.renew()
            self._start_replay(replay)
            self._wait_for_captures({key[1]})
        return {"capture": {"port": key[0], "name": key[1]}, **replay.process.report()}

    def _member_action(
        self, key: CameraKey, runtime: CameraRuntime, member: SyncMember, action: str
    ) -> dict[str, Any]:
        """Stop one member of a running clock, or rejoin it on the clock's epoch.

        The rest of the clock keeps playing. A member started while its clock
        is stopped starts with the clock.
        """
        if action in {"stop", "restart"}:
            member.held = True
            self.held_keys.add(key)
            member.stop()
        if action in {"start", "restart"}:
            member.held = False
            self.held_keys.discard(key)
            group = member.group
            if group.epoch_ns and not group.held and not member.running:
                member.rejoin()
        return {"camera": {"port": key[0], "name": key[1]}, "state": self._camera_state(runtime)}

    def _clock_action(self, name: str, action: str) -> dict[str, Any]:
        """Stop, start or restart one clock; nothing else the engine serves moves."""
        if action not in {"start", "stop", "restart"}:
            raise ValueError(f"unknown clock action {action!r}")
        group = next((g for g in self.sync_groups if g.name == name), None)
        if group is None:
            raise LookupError(f"clock {name!r} is not being served")
        if action in {"stop", "restart"}:
            self.held_groups.add(name)
            group.held = True
            group.stop()
        if action in {"start", "restart"}:
            self.held_groups.discard(name)
            group.held = False
            if not group.epoch_ns:
                # Blocks the command queue for the start barrier, as an engine start does.
                group.start(service=self._tick_sync_groups)
        # Scene replays stop with the clock and start again on its new epoch.
        self._restart_scene_replays(name)
        state = "stopped" if group.held else "running" if group.epoch_ns else "failed"
        return {"clock": name, "state": state, "epoch_ns": group.epoch_ns or None}

    def _apply(
        self,
        stack: CameraStack,
        *,
        full: bool,
        places: Places | None = None,
        admission: MediaAdmission | None = None,
    ) -> dict[str, Any]:
        stack = CameraStack.model_validate(stack.model_dump())

        def update_holds() -> None:
            # Only once the change is accepted: a refused apply keeps every hold.
            self.held_keys = moved_holds(self.held_keys, self.places, places or {}) & (
                {camera_key(stack, c) for c in stack.enabled_cameras}
                | {(r.port, r.name) for r in stack.enabled_replays if r.capture}
            )
            self.places = places or {}
            self.held_groups &= {c.sync_group for c in stack.enabled_cameras if c.sync_group}
            # A stream that is removed, or has a new path, takes new readers again.
            before = _served_paths(self.stack)
            paths = _served_paths(stack)
            left = self.refusals.among({door for door in paths if before.get(door) == paths[door]})
            if left.to_list() != self.refusals.to_list():
                self._refusals_retry = time.monotonic()
            self.refusals = left

        if self.engine_state == "failed":
            update_holds()
            self.stack = stack
            self._engine_start(admission)
            return {"mode": "recovered", "engine": self.engine_state}
        if self.engine_state != "running":
            # Nothing is serving: the next engine start picks the stack up.
            update_holds()
            self.stack = stack
            return {"mode": "stored", "engine": self.engine_state}
        plan = plan_changes(self.stack, stack)
        # Retry what an earlier partial apply left out: declared cameras with
        # no runtime are (re)added even when the YAML itself did not change.
        desired = enabled_by_key(stack)
        missing = tuple(
            key
            for key in enabled_by_key(self.stack)
            if key in desired and key not in plan.added and self.runtime_for(key) is None
        )
        if missing:
            plan = dataclasses.replace(
                plan,
                added=(*plan.added, *missing),
                updated=tuple(key for key in plan.updated if key not in missing),
            )
        # A private API failure can also leave an old (held) publisher to remove
        # or replace. A second apply must reconcile reality, not just diff YAML.
        for runtime in self.runtimes:
            key = (runtime.instance.rtsp_port, runtime.camera.name)
            if key not in desired and key not in plan.removed:
                plan = dataclasses.replace(plan, removed=(*plan.removed, key))
            elif (
                key in desired
                and publishing(runtime.camera) != publishing(desired[key])
                and key not in plan.updated
            ):
                plan = dataclasses.replace(plan, updated=(*plan.updated, key))
        if plan.full:
            if not full:
                raise SupervisorError(
                    "change needs a full apply: " + "; ".join(plan.engine_reasons)
                )
            update_holds()
            self._engine_stop()
            self.stack = stack
            self._engine_start(admission)
            return {"mode": "full", "plan": plan.to_dict(), "engine": self.engine_state}
        plan = scope(plan, self.stack, stack)
        if plan.disruptive and not full:
            raise SupervisorError(
                "change needs a confirmed apply: " + "; ".join(plan.disruptive_reasons)
            )
        update_holds()
        failures: dict[str, str] = {}
        current = {camera_key(stack, c): c for c in stack.enabled_cameras}
        reformed = set(plan.reformed)
        # Paths that stay declared while their publisher is replaced.
        kept = set(plan.updated)
        for group in [g for g in self.sync_groups if g.name in reformed]:
            try:
                if not group.held:  # a held clock is already stopped
                    group.stop()
            except SupervisorError as exc:
                failures[f"sync_group {group.name}"] = str(exc)
            self.sync_groups.remove(group)
            for runtime in [
                r
                for r in self.runtimes
                if isinstance(r.process, SyncMember) and r.process.group is group
            ]:
                key = (runtime.instance.rtsp_port, runtime.camera.name)
                if key in desired:
                    kept.add(key)
                try:
                    self._remove_camera(key, keep_path=key in desired)
                except (MediaMTXAPIError, OSError, SupervisorError) as exc:
                    failures[f"{key[1]}@{key[0]}"] = str(exc)
        # Streams restarting with their shared sensor keep their paths.
        siblings = tuple(key for key in plan.restarted if current[key].sync_group is None)
        kept.update(siblings)
        for key in (*plan.removed, *plan.updated, *siblings):
            try:
                self._remove_camera(key, keep_path=key in kept)
            except (MediaMTXAPIError, OSError, SupervisorError) as exc:
                failures[f"{key[1]}@{key[0]}"] = str(exc)
        replaced = {*plan.replays_removed, *plan.replays_updated}
        for replay in [r for r in self.replays if (r.replay.port, r.replay.name) in replaced]:
            replay.process.stop()
            self.replays.remove(replay)
        before = self.stack
        self.stack = stack
        # Capture programs first: derived streams added below read them.
        started: set[CameraKey] = set()
        for key in (*plan.replays_updated, *plan.replays_added):
            spec = next(r for r in stack.enabled_replays if (r.port, r.name) == key)
            if spec.capture and spec.sync_group is None:
                self.replays.append(self._build_replay(spec))
                self._start_replay(self.replays[-1])
                started.add(key)
        if started:
            self._wait_for_captures({key[1] for key in started})
        # A scene of replays keeps its epoch while it has replays to play it.
        scenes = {r.sync_group for r in stack.enabled_replays if r.sync_group}
        self.scene_epochs = {k: v for k, v in self.scene_epochs.items() if k in scenes}
        new_ports = {key[0] for key in (*plan.added, *plan.restarted)} - {
            i.rtsp_port for i in self.instances
        }
        for instance in plan_instances(stack, existing=self.instances):
            if instance.rtsp_port not in new_ports:
                continue
            try:
                self._start_instance(instance)
            except (OSError, SupervisorError) as exc:
                for camera in instance.cameras:
                    failures[f"{camera.name}@{instance.rtsp_port}"] = str(exc)

        # Readers' credentials change before any new path is declared, so a
        # protected camera is never readable with the old list: a server
        # that refuses the new list gets no new publishers until it takes it.
        for port, error in self._update_credentials(before, new_ports).items():
            failures[f"server {port}"] = error
            for key in (*plan.added, *plan.updated, *plan.restarted):
                if key[0] == port:
                    failures.setdefault(f"{key[1]}@{key[0]}", error)

        def declare(key: CameraKey) -> bool:
            # Retained paths and paths of a freshly started server (written
            # into its config) already exist; only new paths on a running
            # server are declared through the API.
            return key not in kept and key[0] not in new_ports

        sensors: set[str] = set()
        for key in (*plan.updated, *plan.added, *siblings):
            label = f"{key[1]}@{key[0]}"
            if label in failures or current[key].sync_group is not None:
                continue  # A synchronized camera joins with its clock below.
            if (sensor := current[key].sensor) is not None:
                sensors.add(sensor)
                continue  # A shared sensor starts once, with all its streams, below.
            try:
                self._add_camera(current[key], key, declare_path=declare(key), admission=admission)
            except (MediaMTXAPIError, OSError, SupervisorError) as exc:
                failures[label] = str(exc)
        for sensor in sorted(sensors):
            labels = [
                f"{c.name}@{stack.effective_port(c)}"
                for c in stack.enabled_cameras
                if c.sensor == sensor
            ]
            if any(label in failures for label in labels):
                continue
            try:
                self._add_sensor(sensor, declare=declare, admission=admission)
            except (MediaMTXAPIError, OSError, SupervisorError) as exc:
                for label in labels:
                    failures[label] = str(exc)
        for name in plan.reformed:
            members = [c for c in stack.enabled_cameras if c.sync_group == name]
            labels = [f"{c.name}@{stack.effective_port(c)}" for c in members]
            if not members or any(label in failures for label in labels):
                continue
            try:
                self._add_group(name, members, kept, new_ports, admission)
            except (MediaMTXAPIError, OSError, SupervisorError) as exc:
                for label in labels:
                    failures[label] = str(exc)
        for name in plan.reformed:
            # Unchanged replays on a re-formed scene follow its new epoch.
            self._restart_scene_replays(name)
        for key in (*plan.replays_updated, *plan.replays_added):
            if key in started:
                continue
            spec = next(r for r in stack.enabled_replays if (r.port, r.name) == key)
            replay = self._build_replay(spec)
            self.replays.append(replay)
            if not self._start_replay(replay):
                failures[f"replay {key[1]}@{key[0]}"] = "replay failed to start"
        self._sync_copies(stack)
        self._prune_capture_hosts()
        if failures:
            raise ApplyError(failures)
        return {"mode": "granular", "plan": plan.to_dict(), "engine": self.engine_state}

    def _add_group(
        self,
        name: str,
        members: list[CameraSpec],
        kept: set[CameraKey],
        new_ports: set[int],
        admission: MediaAdmission | None,
    ) -> None:
        """Serve a re-formed clock and start it on a new epoch, unless it is held.

        A clock that fails its start barrier stays registered as failed, so a
        clock action can start it again. A clock whose members cannot all be
        served is not registered: the members already added are removed again,
        so no runtime is left on an unregistered clock and the next apply adds
        the whole clock back.
        """
        group = self._build_group(name, members, admission)
        by_name = {member.name: member for member in group.members}
        added: list[tuple[CameraKey, bool]] = []
        try:
            for camera in members:
                key = camera_key(self.stack, camera)
                declare = key not in kept and key[0] not in new_ports
                self._add_camera(
                    camera, key, declare_path=declare, admission=admission, sync_members=by_name
                )
                added.append((key, declare))
        except BaseException:
            for key, declared in reversed(added):
                try:
                    self._remove_camera(key, keep_path=not declared)
                except (MediaMTXAPIError, OSError, SupervisorError) as exc:
                    logger.warning("sync_group %s: cannot remove %s: %s", name, key[1], exc)
            raise
        self.sync_groups.append(group)
        if name in self.held_groups:
            group.held = True
            return
        # Blocks the command queue for the start barrier, as a clock action does.
        group.start(service=self._tick_sync_groups)

    def _update_credentials(self, before: CameraStack, new_ports: set[int]) -> dict[int, str]:
        """Give each running server the readers ``self.stack`` allows, in place.

        Streams keep publishing. Served cameras pick up their new credentials,
        and readers of a camera whose credentials were set or changed are
        disconnected, so they read on only with the new ones. Returns errors
        by server port; a failed server is retried on the next apply.
        """
        old = enabled_by_key(before)
        new = enabled_by_key(self.stack)
        changed = {
            key for key in new if key in old and old[key].auth != new[key].auth and new[key].auth
        }
        for runtime in self.runtimes:
            key = (runtime.instance.rtsp_port, runtime.camera.name)
            camera = new.get(key)
            if camera is None or camera.auth == runtime.camera.auth:
                continue
            if publishing(camera) == publishing(runtime.camera):
                runtime.camera = camera
                runtime.read_url_with_credentials = self.stack.read_url(camera)
                runtime.instance.cameras = [
                    camera if c.name == camera.name else c for c in runtime.instance.cameras
                ]
        failures: dict[int, str] = {}
        for instance in self.instances:
            port = instance.rtsp_port
            if instance.ingest or port in new_ports:
                continue
            paths = {new[key].path_suffix() for key in changed if key[0] == port}
            try:
                self._set_users(instance)
                if paths:
                    MediaMTXClient(instance.api_url).kick_readers(paths)
            except MediaMTXAPIError as exc:
                failures[port] = str(exc)
        return failures

    def _instance_for(self, port: int) -> ServerInstance | None:
        return next((i for i in self.instances if i.rtsp_port == port), None)

    def _start_instance(self, instance: ServerInstance) -> None:
        if self.mediamtx_binary is None:
            raise SupervisorError("a MediaMTX binary is required to serve cameras")
        server = self._server_process(instance)
        self.instances.append(instance)
        self.servers.append(server)
        if not server.start() or not _wait_for_port(
            "127.0.0.1", instance.rtsp_port, timeout=15.0, stop=self._stop
        ):
            self._stop_instance(instance)
            raise SupervisorError(f"MediaMTX did not open RTSP port {instance.rtsp_port}")
        instance.cameras = []  # cameras join one by one through _add_camera

    def _stop_instance(self, instance: ServerInstance) -> None:
        for server in [s for s in self.servers if s.name == instance.label]:
            server.stop()
            self.servers.remove(server)
        if instance in self.instances:
            self.instances.remove(instance)
        if instance.config_path is not None:
            instance.config_path.unlink(missing_ok=True)

    def _add_camera(
        self,
        camera: CameraSpec,
        key: CameraKey,
        *,
        declare_path: bool,
        admission: MediaAdmission | None = None,
        sync_members: dict[str, SyncMember] | None = None,
    ) -> None:
        instance = self._instance_for(key[0])
        if instance is None:
            raise SupervisorError(f"no MediaMTX instance serves port {key[0]}")
        runtime = self._build_runtime(camera, instance, sync_members or {}, admission)
        if declare_path:
            MediaMTXClient(instance.api_url).add_path(camera.path_suffix())
        process = runtime.process
        if isinstance(process, ManagedProcess):
            if key in self.held_keys:
                process.held = True
            elif not process.start():
                process.stop()
                if (
                    not instance.cameras
                    and not instance.ingest
                    and not any(
                        c != camera and self.stack.effective_port(c) == key[0]
                        for c in self.stack.enabled_cameras
                    )
                ):
                    self._stop_instance(instance)
                else:
                    MediaMTXClient(instance.api_url).delete_path(camera.path_suffix())
                raise SupervisorError(f"camera {key[1]!r} on port {key[0]} failed to start")
        instance.cameras.append(camera)
        self.runtimes.append(runtime)

    def _add_sensor(
        self,
        sensor: str,
        *,
        declare: Callable[[CameraKey], bool],
        admission: MediaAdmission | None = None,
    ) -> None:
        """Serve every enabled stream of a shared sensor from one new ffmpeg.

        ``declare`` says which paths are new on a running server. Streams of
        the sensor still served by an older ffmpeg move to the new one.
        """
        cameras = [c for c in self.stack.enabled_cameras if c.sensor == sensor]
        keys = [camera_key(self.stack, c) for c in cameras]
        port = keys[0][0]
        instance = self._instance_for(port)
        if instance is None:
            raise SupervisorError(f"no MediaMTX instance serves port {port}")
        moved = {key for key in keys if self.runtime_for(key) is not None}
        for key in moved:
            self._remove_camera(key, keep_path=True)
        shared: dict[str, ManagedProcess] = {}
        runtimes = [self._build_runtime(c, instance, {}, admission, shared) for c in cameras]
        client = MediaMTXClient(instance.api_url)
        for camera, key in zip(cameras, keys, strict=True):
            if key not in moved and declare(key):
                client.add_path(camera.path_suffix())
        process = runtimes[0].process
        assert isinstance(process, ManagedProcess)
        if any(key in self.held_keys for key in keys):
            self.held_keys.update(keys)
            process.held = True
        elif not process.start():
            process.stop()
            if (
                not instance.cameras
                and not instance.ingest
                and not any(
                    c.sensor != sensor and self.stack.effective_port(c) == port
                    for c in self.stack.enabled_cameras
                )
            ):
                self._stop_instance(instance)
            else:
                for camera in cameras:
                    client.delete_path(camera.path_suffix())
            raise SupervisorError(f"sensor {sensor!r} on port {port} failed to start")
        instance.cameras.extend(cameras)
        self.runtimes.extend(runtimes)

    def _remove_camera(self, key: CameraKey, *, keep_path: bool) -> None:
        runtime = self.runtime_for(key)
        if runtime is None:
            return
        if isinstance(runtime.process, ManagedProcess):
            runtime.process.held = True
            runtime.process.stop()
        instance = runtime.instance
        remaining = [c for c in instance.cameras if c.name != key[1]]
        if not keep_path:
            if not remaining and not instance.ingest:
                self._stop_instance(instance)
            else:
                MediaMTXClient(instance.api_url).delete_path(runtime.camera.path_suffix())
        instance.cameras = remaining
        self.runtimes.remove(runtime)

    # -- verification & health ----------------------------------------------

    def _tick_sync_groups(self) -> None:
        for group in self.sync_groups:
            if group.epoch_ns and not group.held:
                group.tick(time.monotonic())

    def _verify_streams(self, timeout: float = 20.0) -> None:
        deadline = time.monotonic() + timeout
        pending = {
            runtime.camera.name: runtime for runtime in self.runtimes if not _held(runtime.process)
        }

        while pending and time.monotonic() < deadline and not self._stop.is_set():
            self._tick_sync_groups()
            for runtime in self.runtimes:
                if isinstance(runtime.process, LivePublisher):
                    runtime.process.tick(time.monotonic())
            for instance in self.instances:
                ready = _ready_paths(instance.api_url)
                for name in list(pending):
                    if pending[name].instance is instance and name in ready:
                        logger.info("%s: ready at %s", name, pending[name].read_url)
                        del pending[name]
            if pending:
                self._stop.wait(0.1 if self.sync_groups else 0.5)

        if self._stop.is_set():
            return
        for name in pending:
            logger.warning("%s: not publishing yet (check the ffmpeg log above)", name)

    def _verify_replays(self, timeout: float = 15.0) -> None:
        for replay in self.replays:
            if replay.process.held:
                continue  # Waits for its scene clock.
            if _wait_for_port(
                "127.0.0.1",
                replay.replay.port,
                timeout=timeout,
                service=self._tick_sync_groups,
                stop=self._stop,
            ):
                if isinstance(replay.process, CaptureProgram):
                    # The port is the capture server's: it opens whether or
                    # not this program could be served.
                    self._verify_capture(replay, replay.process, timeout)
                else:
                    logger.info("%s: ready at %s", replay.replay.name, replay.read_url)
            elif self._stop.is_set():
                return
            else:
                logger.warning(
                    "%s: replay did not open RTSP port %s", replay.replay.name, replay.replay.port
                )

    def _verify_capture(
        self, replay: ReplayRuntime, program: CaptureProgram, timeout: float
    ) -> None:
        """Log a capture program as its server reports it: ready, failed, or not yet."""
        if program.host is not None:
            program.host.wait_applied({program.name}, timeout, self._stop)
        if self._stop.is_set():
            return
        report = program.report()
        if report["state"] == "running":
            logger.info("%s: ready at %s", replay.replay.name, replay.read_url)
        elif report["state"] == "failed":
            logger.error(
                "%s: capture failed: %s",
                replay.replay.name,
                report.get("last_error") or "see the capture server log above",
            )
        else:
            logger.warning(
                "%s: the capture server has not reported this capture yet", replay.replay.name
            )

    def _camera_state(self, runtime: CameraRuntime) -> str:
        process = runtime.process
        if self._stop.is_set():
            return "stopped"
        if isinstance(process, ManagedProcess) and process.held:
            return "stopped"
        if isinstance(process, SyncMember) and (process.held or process.group.held):
            return "stopped"
        if isinstance(process, ManagedProcess) and process.suspended:
            return "suspended"
        if isinstance(process, LivePublisher):
            if process.running:
                return (
                    "running"
                    if runtime.camera.name in _ready_paths(runtime.instance.api_url)
                    else "starting"
                )
            return process.state
        return "running" if process.running else "failed"

    def health_snapshot(self) -> dict[str, Any]:
        return {
            "timestamp": time.time(),
            "servers": [
                {
                    "name": server.name,
                    "running": server.running,
                    "pid": server.pid,
                    "restarts": server.restarts,
                    "last_exit_code": server.last_exit_code,
                }
                for server in self.servers
            ],
            "cameras": [
                {
                    "name": runtime.camera.name,
                    "url": runtime.read_url,
                    "mode": runtime.mode.value,
                    "encoder": runtime.encoder,
                    "source": display_source(runtime.camera.source),
                    "state": self._camera_state(runtime),
                    "running": runtime.process.running,
                    "pid": runtime.process.pid,
                    "restarts": runtime.process.restarts,
                    "last_exit_code": runtime.process.last_exit_code,
                    "simulation": runtime.camera.simulation.mode.value,
                    **(runtime.process.health() if isinstance(runtime.process, SyncMember) else {}),
                    **(
                        {"simulation_state": runtime.scheduler.state_label}
                        if runtime.scheduler is not None
                        else {}
                    ),
                }
                for runtime in self.runtimes
            ],
            "replays": [
                {
                    "name": replay.replay.name,
                    "url": replay.read_url,
                    "source": str(replay.replay.source),
                    "running": replay.process.running,
                    "pid": replay.process.pid,
                    "restarts": replay.process.restarts,
                    "last_exit_code": replay.process.last_exit_code,
                    "sync_group": replay.replay.sync_group,
                    "held": replay.process.held,
                }
                for replay in self.replays
            ],
            "network_copies": [
                {"name": copy.name, "url": self.stack.copy_url(copy, with_credentials=False)}
                | self.copy_report(copy)
                for copy in self.stack.enabled_copies
            ],
            **(
                {
                    "sync_groups": [
                        {
                            "name": group.name,
                            "epoch_ns": group.epoch_ns or None,
                            "rate": str(group.members[0].source.rate),
                            "frames": group.members[0].source.frames,
                            "lead_frames": group.lead,
                        }
                        for group in self.sync_groups
                    ]
                }
                if self.sync_groups
                else {}
            ),
        }

    def _write_health(self) -> None:
        if self.health_file is None:
            return
        try:
            self.health_file.parent.mkdir(parents=True, exist_ok=True)
            tmp = self.health_file.with_suffix(self.health_file.suffix + ".tmp")
            tmp.write_text(json.dumps(self.health_snapshot(), indent=2), encoding="utf-8")
            os.replace(tmp, self.health_file)
        except OSError as exc:
            logger.error("could not write health file: %s", exc)


def _served_paths(stack: CameraStack) -> dict[CameraKey, str]:
    """The path of every door of ``stack`` (see :mod:`vcam.refusals`), by its port and name."""
    return (
        {camera_key(stack, c): c.path_suffix() for c in stack.enabled_cameras}
        | {(r.port, r.name): r.path for r in stack.enabled_replays if r.path is not None}
        | {(c.port, c.name): c.path for c in stack.enabled_copies}
    )


def _wait_for_port(
    host: str,
    port: int,
    timeout: float = 10.0,
    service: Callable[[], None] | None = None,
    stop: threading.Event | None = None,
) -> bool:
    """Wait until ``host:port`` accepts connections; give up early once ``stop`` is set."""
    stop = stop or threading.Event()
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline and not stop.is_set():
        if service is not None:
            service()
        try:
            with socket.create_connection((host, port), timeout=1.0):
                return True
        except OSError:
            stop.wait(0.1 if service is not None else 0.2)
    return False


def _ready_paths(api_url: str) -> set[str]:
    """Names of paths currently receiving data, via the MediaMTX HTTP API."""
    try:
        paths = MediaMTXClient(api_url).list_paths()
    except MediaMTXAPIError:
        return set()
    return {name for name, item in paths.items() if item.get("ready")}
