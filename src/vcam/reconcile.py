"""Classify the difference between the running stack and a desired one.

A camera is identified by its effective RTSP port and name, so the same name
on two ports is two cameras, and moving a camera to another port is a removal
plus an addition.
"""

from __future__ import annotations

from collections.abc import Callable, Collection, Mapping
from dataclasses import dataclass, field, replace
from pathlib import Path
from typing import TYPE_CHECKING, Any

from pydantic import ByteSize

from .errors import CaptureTooLarge, ProbeError, SupervisorError, VcamError
from .mediamtx import _port_is_free
from .models import CameraSpec, CameraStack, ReplaySpec
from .probe import MediaInfo, probe
from .synchronized import CopySource

if TYPE_CHECKING:
    from .replay_source import ReplayTrack

CameraKey = tuple[int, str]
#: Where each stream or capture program is served, by what it is in a version 2
#: configuration: ``("stream", camera, name)`` or ``("program", camera, sensor)``.
Places = Mapping[tuple[str, str, str], CameraKey]


def camera_key(stack: CameraStack, camera: CameraSpec) -> CameraKey:
    return (stack.effective_port(camera), camera.name)


def enabled_by_key(stack: CameraStack) -> dict[CameraKey, CameraSpec]:
    return {camera_key(stack, camera): camera for camera in stack.enabled_cameras}


def moved_holds(held: Collection[CameraKey], before: Places, after: Places) -> set[CameraKey]:
    """What is stopped once streams move from ``before`` to ``after``: a stop follows its stream.

    A place that a stream moves to is that stream's from now on: the stop of
    whatever was there before does not apply to it. One place can lead to two,
    when the exact stream of a capture program becomes a re-encoded one beside
    the program. A stop of something that is not in both stays where it is.
    """
    moved: dict[CameraKey, set[CameraKey]] = {}
    for identity in before.keys() & after.keys():
        moved.setdefault(before[identity], set()).add(after[identity])
    taken = {key for keys in moved.values() for key in keys}
    kept = {key for key in held if key not in moved and key not in taken}
    return kept.union(*(moved[key] for key in held if key in moved))


@dataclass(frozen=True)
class ChangePlan:
    """What applying a desired stack does to the running one.

    Changes are scoped: ``added``/``removed``/``updated`` cameras and replays
    restart alone, and a clock (``sync_group``) with a changed member re-forms
    on a new epoch, restarting its unchanged members (``restarted``) with it.
    A shared sensor restarts its unchanged streams (``restarted``) too: one
    ffmpeg publishes them all. Replays on a re-formed scene restart on its new
    epoch (``replays_restarted``); a replay joins, leaves or changes on a
    running scene without re-forming it. Everything else keeps playing.
    ``engine_reasons`` lists changes only a full engine restart applies;
    ``disruptive_reasons`` lists every reason a change restarts more than it
    edits; ``restart_required`` lists settings only a new ``vcam run`` picks up.
    ``credentials_changed`` cameras keep publishing: the server's reader list
    changes in place, and their current readers are disconnected unless the
    camera dropped its credentials. ``copies_*`` name the faulted copies of
    streams (``network``) the change adds, removes or edits: each applies in
    place, without restarting its stream or disconnecting its own readers.
    """

    added: tuple[CameraKey, ...] = ()
    removed: tuple[CameraKey, ...] = ()
    updated: tuple[CameraKey, ...] = ()
    disruptive_reasons: tuple[str, ...] = ()
    restart_required: tuple[str, ...] = ()
    engine_reasons: tuple[str, ...] = ()
    reformed: tuple[str, ...] = ()
    restarted: tuple[CameraKey, ...] = ()
    replays_added: tuple[CameraKey, ...] = ()
    replays_removed: tuple[CameraKey, ...] = ()
    replays_updated: tuple[CameraKey, ...] = ()
    replays_restarted: tuple[CameraKey, ...] = ()
    credentials_changed: tuple[CameraKey, ...] = ()
    copies_added: tuple[str, ...] = ()
    copies_removed: tuple[str, ...] = ()
    copies_updated: tuple[str, ...] = ()

    @property
    def disruptive(self) -> bool:
        return bool(self.disruptive_reasons)

    @property
    def full(self) -> bool:
        """True when only an engine restart applies the change."""
        return bool(self.engine_reasons)

    @property
    def empty(self) -> bool:
        return not (
            self.added
            or self.removed
            or self.updated
            or self.disruptive_reasons
            or self.replays_added
            or self.replays_removed
            or self.replays_updated
            or self.credentials_changed
            or self.copies_added
            or self.copies_removed
            or self.copies_updated
        )

    def to_dict(self) -> dict[str, Any]:
        def refs(keys: tuple[CameraKey, ...]) -> list[dict[str, Any]]:
            return [{"port": port, "name": name} for port, name in keys]

        return {
            "added": refs(self.added),
            "removed": refs(self.removed),
            "updated": refs(self.updated),
            "disruptive": self.disruptive,
            "disruptive_reasons": list(self.disruptive_reasons),
            "restart_required": list(self.restart_required),
            "engine_restart": self.full,
            "reformed_sync_groups": list(self.reformed),
            "restarted": refs(self.restarted),
            "credentials_changed": refs(self.credentials_changed),
            "replays": {
                "added": refs(self.replays_added),
                "removed": refs(self.replays_removed),
                "updated": refs(self.replays_updated),
                "restarted": refs(self.replays_restarted),
            },
            "network": {
                "added": list(self.copies_added),
                "removed": list(self.copies_removed),
                "updated": list(self.copies_updated),
            },
        }


def file_stamp(path: Path) -> tuple[int, int, int, int]:
    if not path.is_file():
        raise SupervisorError("media source must be a readable regular file")
    info = path.stat()
    return info.st_dev, info.st_ino, info.st_size, info.st_mtime_ns


def check_listeners(target: CameraStack, owned: set[int], control_port: int | None) -> None:
    ports = {target.effective_port(c): target.server.host for c in target.enabled_cameras}
    ports.update({r.port: r.host or target.server.host for r in target.enabled_replays})
    if target.ingest:
        ports[target.ingest.rtsp_port] = target.ingest.host
    capture = {r.port for r in target.enabled_replays if r.capture}
    for bind in {r.host for r in target.enabled_replays if r.capture and r.host}:
        if not _port_is_free(0, host=bind):  # Binding port 0 fails for a foreign address.
            raise SupervisorError(f"captures.host {bind} is not an address of this machine")
    for port, host in ports.items():
        # On BSD, probing a wildcard alone can miss an existing loopback bind.
        # Our local publishers must also be able to reach this listener on loopback.
        wildcard = host in {"", "0.0.0.0"}
        # The capture server also listens on loopback, for derived streams.
        hosts: tuple[str, ...] = (host, "127.0.0.1") if wildcard or port in capture else (host,)
        if host == "::":
            hosts = (host, "::1", "127.0.0.1")
        if port == control_port or (
            port not in owned and not all(_port_is_free(port, host=h) for h in hosts)
        ):
            raise SupervisorError(f"RTSP listener port {port} is unavailable")


@dataclass
class MediaAdmission:
    stamps: dict[Path, tuple[int, int, int, int]] = field(default_factory=dict)
    media: dict[Path, MediaInfo] = field(default_factory=dict)
    synchronized: dict[Path, CopySource] = field(default_factory=dict)
    loops: dict[tuple[Path, Path | None], tuple[float, float | None]] = field(default_factory=dict)
    """Per capture and SDP override: loop length and frame interval in seconds."""
    tracks: dict[tuple[Path, Path | None], list[ReplayTrack]] = field(default_factory=dict)
    """Per capture and SDP override: its tracks, each with its first packet at most."""


#: Frame interval assumed for a scene of replays whose video timing is unknown.
DEFAULT_FRAME_INTERVAL = 0.04


@dataclass(frozen=True)
class Rejection:
    """Why admission refused one publisher (``camera``) or one replay.

    ``reason`` is safe to show API clients: it names no path or credential.
    """

    code: str
    reason: str
    camera: CameraKey | None = None
    replay: CameraKey | None = None


class AdmissionFailed(SupervisorError):
    def __init__(self, rejections: list[Rejection]) -> None:
        self.rejections = tuple(rejections)
        super().__init__("; ".join(r.reason for r in rejections))


def preflight(
    target: CameraStack, plan: ChangePlan, ffprobe: str, ffmpeg: str = "ffmpeg"
) -> MediaAdmission:
    """Admit changed media before committing or interrupting a running publisher.

    Every source is checked; :class:`AdmissionFailed` lists all rejections.
    A stream on a clock that transcodes or has effects is rendered here, so a
    render that fails is rejected before anything restarts.
    """
    from .render import clock_input, needs_render
    from .replay_source import ReplayTrack, load
    from .replay_timeline import frame_interval, scene_loop_length
    from .synchronized import SourceRejected, admit_source, compatible_sources

    def loop_of(replay: ReplaySpec) -> tuple[float, float | None]:
        key = (replay.source, replay.sdp)
        if key not in admission.loops:
            source = load(replay.source, sdp_override=replay.sdp)
            admission.loops[key] = (scene_loop_length(source), frame_interval(source))
            admission.tracks[key] = [
                ReplayTrack(t.index, t.media, t.packets[:1]) for t in source.tracks
            ]
        return admission.loops[key]

    changed = set(plan.added + plan.updated + plan.restarted)
    groups: dict[str, list[tuple[CameraKey, CopySource]]] = {}
    admission = MediaAdmission()
    rejections: list[Rejection] = _device_rejections(target, plan, changed, ffmpeg)
    refused: dict[Path, Rejection] = {}
    for camera in target.enabled_cameras:
        key = camera_key(target, camera)
        if not plan.full and key not in changed:
            continue
        if not isinstance(camera.source, Path):
            continue  # An offline live source can be admitted and retried later.
        path = camera.source
        try:
            if path in refused:
                raise SourceRejected(refused[path].code, refused[path].reason)
            if path not in admission.stamps:
                try:
                    stamp = file_stamp(path)
                    info = probe(path, ffprobe=ffprobe, timeout=20)
                except (SupervisorError, ProbeError, OSError) as exc:
                    raise SourceRejected("unreadable_source", "cannot read the source") from exc
                if not info.codec:
                    raise SourceRejected("video_track_count", "the source has no video track")
                admission.stamps[path] = stamp
                admission.media[path] = info
            if camera.sync_group:
                clip = clock_input(camera, ffmpeg)
                if clip not in admission.synchronized:
                    admission.synchronized[clip] = admit_source(clip)
                groups.setdefault(camera.sync_group, []).append((key, admission.synchronized[clip]))
        except SourceRejected as exc:
            rejection = Rejection(exc.code, exc.reason, camera=key)
            if not (camera.sync_group and needs_render(camera)):
                # A render failure belongs to its settings, not to the source.
                refused.setdefault(path, rejection)
            rejections.append(rejection)
    for members in groups.values():
        try:
            compatible_sources([source for _, source in members])
        except SourceRejected as exc:
            first = members[0][1]
            attribute = {"fps_mismatch": "rate", "frame_count_mismatch": "frames"}.get(exc.code)
            rejections += [
                Rejection(exc.code, exc.reason, camera=key)
                for key, source in members
                if attribute is None or getattr(source, attribute) != getattr(first, attribute)
            ]
    replays = set(plan.replays_added + plan.replays_updated)
    for replay in target.enabled_replays:
        if plan.full or (replay.port, replay.name) in replays:
            try:
                if replay.source not in admission.stamps:
                    admission.stamps[replay.source] = file_stamp(replay.source)
                if replay.sdp and replay.sdp not in admission.stamps:
                    admission.stamps[replay.sdp] = file_stamp(replay.sdp)
                loop_of(replay)
                reason = _no_video(replay, admission.tracks[(replay.source, replay.sdp)])
                if reason is not None:
                    rejections.append(
                        Rejection("capture_no_video", reason, replay=(replay.port, replay.name))
                    )
            except CaptureTooLarge as exc:
                rejections.append(_too_large(replay, exc))
            except (VcamError, OSError, ValueError):
                rejections.append(
                    Rejection(
                        "unreadable_source",
                        "cannot read the capture",
                        replay=(replay.port, replay.name),
                    )
                )
    rejections += _scene_loops(
        target, plan, admission, changed, replays, rejections, loop_of, ffmpeg
    )
    refused_programs = {r.replay for r in rejections if r.replay is not None}
    rejections += capture_memory_rejections(target, replays, refused_programs)
    if rejections:
        raise AdmissionFailed(rejections)
    return admission


def _device_rejections(
    target: CameraStack, plan: ChangePlan, changed: set[CameraKey], ffmpeg: str
) -> list[Rejection]:
    """Changed device streams: a device the ID names once, one sensor per device, a known format.

    A device that is not attached is admitted: its streams wait for it.
    """
    from . import devices

    host = devices.configure(ffmpeg)  # the engine's ffmpeg, as its publishers use
    found: list[Rejection] = []
    resolved: list[tuple[CameraSpec, CameraKey, devices.Device]] = []
    for camera in target.enabled_cameras:
        if not camera.is_device:
            continue
        key = camera_key(target, camera)
        mine = key in changed or plan.full
        if not host.available():
            if mine:
                reason = "this engine's ffmpeg cannot open the host's devices"
                found.append(Rejection("capability_unavailable", reason, camera=key))
            continue
        try:
            device = host.find(str(camera.source))
        except devices.DeviceError as exc:
            if mine:
                found.append(Rejection(exc.code, exc.message, camera=key))
            continue
        if device is not None:
            resolved.append((camera, key, device))
    # The sensor (or the stream, when it has its own) reading each device.
    readers: dict[str, set[str]] = {}
    for camera, _, device in resolved:
        readers.setdefault(device.id, set()).add(camera.sensor or camera.name)
    for camera, key, device in resolved:
        if not (plan.full or key in changed):
            continue
        if len(readers[device.id]) > 1:
            found.append(
                Rejection(
                    "device_in_use",
                    f"{device.name} is already read by another sensor; a device has one sensor",
                    camera=key,
                )
            )
            continue
        if camera.device_format is None:
            continue
        problem = devices.format_problem(host.formats(device), camera.device_format)
        if problem is not None:
            found.append(Rejection("device_format_unsupported", problem, camera=key))
    return found


def capture_memory(stack: CameraStack) -> dict[CameraKey, int]:
    """Estimated bytes each enabled capture program holds in its capture server."""
    from .replay_source import estimated_memory

    return {
        (replay.port, replay.name): estimated_memory(replay.source)
        for replay in stack.enabled_replays
        if replay.capture
    }


def _no_video(replay: ReplaySpec, tracks: list[ReplayTrack]) -> str | None:
    """Why the track a capture's derived streams decode is missing or not video, if it is."""
    from .replay_source import find_track

    if not replay.internal:
        return None
    track = find_track(tracks, replay.track)
    if replay.track is None:
        return None if track else "derived streams need a video track, and the capture has none"
    if track is None:
        return f"the capture has no track {replay.track!r} (see vcam replay --list-tracks)"
    if track.media_type != "video":
        return f"track {replay.track!r} is {track.media_type}; derived streams decode video"
    if not track.packets:
        return f"track {replay.track!r} has no packets in the capture"
    return None


def _too_large(replay: ReplaySpec, exc: CaptureTooLarge) -> Rejection:
    """``capture_too_large`` for a capture program; replays keep the code they always had."""
    key = (replay.port, replay.name)
    if not replay.capture:
        return Rejection("unreadable_source", "cannot read the capture", replay=key)
    size, limit = (ByteSize(n).human_readable() for n in exc.sizes)
    reason = f"the capture is {size}, over the {limit} limit (VCAM_MAX_CAPTURE_BYTES)"
    return Rejection("capture_too_large", reason, replay=key)


def capture_memory_rejections(
    target: CameraStack, changed: set[CameraKey], refused: Collection[CameraKey] = ()
) -> list[Rejection]:
    """Refuse a stack whose capture server would hold more than ``capture_max_memory``.

    The programs the change adds or edits carry the rejection, or every program
    on the port when none does (the cap itself was lowered, or a file grew).
    Programs already ``refused`` for another reason will not load: they do not count.
    """
    cap = target.capture_max_memory
    if cap is None:
        return []
    by_port: dict[int, dict[CameraKey, int]] = {}
    for key, estimate in capture_memory(target).items():
        if key not in refused:
            by_port.setdefault(key[0], {})[key] = estimate
    rejections: list[Rejection] = []
    for programs in by_port.values():
        total = sum(programs.values())
        if total <= cap:
            continue
        size, limit = (ByteSize(n).human_readable(decimal=True) for n in (total, cap))
        reason = (
            f"the capture server would hold about {size} of parsed captures, "
            f"over captures.max_memory ({limit})"
        )
        blamed = [key for key in programs if key in changed] or list(programs)
        rejections += [Rejection("capture_memory_exceeded", reason, replay=key) for key in blamed]
    return rejections


def _scene_loops(
    target: CameraStack,
    plan: ChangePlan,
    admission: MediaAdmission,
    changed: set[CameraKey],
    replays: set[CameraKey],
    rejections: list[Rejection],
    loop_of: Callable[[ReplaySpec], tuple[float, float | None]],
    ffmpeg: str = "ffmpeg",
) -> list[Rejection]:
    """Every member of a changed scene with replays loops at one length, within a frame."""
    from .render import clock_input
    from .synchronized import SourceRejected, admit_source

    refused_cameras = {r.camera for r in rejections if r.camera is not None}
    refused_replays = {r.replay for r in rejections if r.replay is not None}
    scenes = {
        c.sync_group
        for c in target.enabled_cameras
        if c.sync_group and (plan.full or camera_key(target, c) in changed)
    } | {
        r.sync_group
        for r in target.enabled_replays
        if r.sync_group and (plan.full or (r.port, r.name) in replays)
    }
    found: list[Rejection] = []
    for name in sorted(scenes):
        members = [r for r in target.enabled_replays if r.sync_group == name]
        cameras = [c for c in target.enabled_cameras if c.sync_group == name]
        if not members or any(camera_key(target, c) in refused_cameras for c in cameras):
            continue
        reference: tuple[float, float | None] | None = None
        if cameras and isinstance(cameras[0].source, Path):
            try:
                path = clock_input(cameras[0], ffmpeg)
                if path not in admission.synchronized:
                    admission.synchronized[path] = admit_source(path)
            except SourceRejected:
                continue  # Rejected with its camera when that camera changes.
            clip = admission.synchronized[path]
            reference = (float(clip.frames / clip.rate), float(1 / clip.rate))
        for replay in members:
            key = (replay.port, replay.name)
            if key in refused_replays:
                continue
            try:
                period, interval = loop_of(replay)
            except CaptureTooLarge as exc:
                found.append(_too_large(replay, exc))
                continue
            except (VcamError, OSError, ValueError):
                found.append(Rejection("unreadable_source", "cannot read the capture", replay=key))
                continue
            if period <= 0:
                found.append(
                    Rejection(
                        "loop_too_short",
                        "a scene replay needs a capture with at least two packets",
                        replay=key,
                    )
                )
                continue
            if reference is None:
                reference = (period, interval)
                continue
            tolerance = reference[1] or interval or DEFAULT_FRAME_INTERVAL
            if abs(period - reference[0]) > tolerance + 1e-9:
                found.append(
                    Rejection(
                        "loop_period_mismatch",
                        "scene members need the same loop length, within one frame; "
                        "trim captures recorded together to the same time window",
                        replay=key,
                    )
                )
    return found


def _dump(model: Any) -> Any:
    return model.model_dump(mode="json") if model is not None else None


def publishing(camera: CameraSpec) -> Any:
    """What a camera publishes: everything but who may read it."""
    return camera.model_dump(mode="json", exclude={"auth"})


def plan_changes(current: CameraStack, target: CameraStack) -> ChangePlan:
    engine: list[str] = []
    restart: list[str] = []
    if _dump(current.server) != _dump(target.server):
        engine.append("server settings changed")
    if current.server.ntp_server != target.server.ntp_server:
        restart.append("clock configuration takes effect on the next `vcam run`")
    if _dump(current.ingest) != _dump(target.ingest):
        engine.append("ingest settings changed")
    # Media roots are read on each /assets request; they need no restart.
    if current.control.model_dump(mode="json", exclude={"media_roots"}) != (
        target.control.model_dump(mode="json", exclude={"media_roots"})
    ):
        restart.append("control settings take effect on the next `vcam run`")

    before = enabled_by_key(current)
    after = enabled_by_key(target)
    old_replays = {(r.port, r.name): r for r in current.enabled_replays}
    new_replays = {(r.port, r.name): r for r in target.enabled_replays}
    old_copies = {copy.name: _dump(copy) for copy in current.enabled_copies}
    new_copies = {copy.name: _dump(copy) for copy in target.enabled_copies}
    return scope(
        ChangePlan(
            added=tuple(key for key in after if key not in before),
            removed=tuple(key for key in before if key not in after),
            updated=tuple(
                key
                for key in after
                if key in before and publishing(before[key]) != publishing(after[key])
            ),
            credentials_changed=tuple(
                key for key in after if key in before and before[key].auth != after[key].auth
            ),
            restart_required=tuple(restart),
            engine_reasons=tuple(engine),
            replays_added=tuple(key for key in new_replays if key not in old_replays),
            replays_removed=tuple(key for key in old_replays if key not in new_replays),
            replays_updated=tuple(
                key
                for key in new_replays
                if key in old_replays and _dump(old_replays[key]) != _dump(new_replays[key])
            ),
            copies_added=tuple(name for name in new_copies if name not in old_copies),
            copies_removed=tuple(name for name in old_copies if name not in new_copies),
            copies_updated=tuple(
                name
                for name, copy in new_copies.items()
                if name in old_copies and old_copies[name] != copy
            ),
        ),
        current,
        target,
    )


def scope(plan: ChangePlan, current: CameraStack, target: CameraStack) -> ChangePlan:
    """Fill in the clocks ``plan`` re-forms and the unchanged cameras restarting with them.

    A clock re-forms when a camera joins, leaves or changes on it: every
    member restarts behind one barrier on a new epoch. A shared sensor whose
    streams change restarts all of its streams, which belong to one v2 camera
    the change edits, so they are not a disruptive reason.
    """
    before = enabled_by_key(current)
    after = enabled_by_key(target)
    changed = {*plan.added, *plan.removed, *plan.updated}
    touched = [
        camera
        for key in changed
        for camera in (before.get(key), after.get(key))
        if camera is not None
    ]
    reformed = sorted({c.sync_group for c in touched if c.sync_group is not None})
    sensors = {c.sensor for c in touched if c.sensor is not None}
    # A capture program that restarts takes its derived streams' upstream with it.
    upstreams = {
        f"rtsp://127.0.0.1:{replay.port}/{replay.internal_path}"
        for replay in target.enabled_replays
        if replay.internal and (replay.port, replay.name) in plan.replays_updated
    }
    restarted = tuple(
        key
        for key, camera in after.items()
        if key not in changed
        and (
            camera.sync_group in reformed or camera.sensor in sensors or camera.source in upstreams
        )
    )
    replays_changed = {*plan.replays_added, *plan.replays_updated}
    replays_restarted = tuple(
        (replay.port, replay.name)
        for replay in target.enabled_replays
        if replay.sync_group in reformed and (replay.port, replay.name) not in replays_changed
    )
    bystanders = sorted(
        {g for key in restarted if (g := after[key].sync_group) is not None}
        | {
            replay.sync_group
            for replay in target.enabled_replays
            if (replay.port, replay.name) in replays_restarted and replay.sync_group
        },
        key=str,
    )
    reasons = (*plan.engine_reasons, *(f"sync_group {group} re-forms" for group in bystanders))
    return replace(
        plan,
        reformed=tuple(reformed),
        restarted=restarted,
        replays_restarted=replays_restarted,
        disruptive_reasons=tuple(reasons),
    )
