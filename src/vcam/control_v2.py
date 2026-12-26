"""Views, events and write helpers for ``/api/v2`` (camera model v2).

The engine serves the publisher stack produced by :func:`vcam.model_v2.to_v1`.
These helpers present it through the v2 model: the declared v2 document when the
file is ``version: 2``, otherwise the v1 stack migrated in memory. Each v2
stream maps to the publisher at the same port and path.

Writes edit the YAML document in place (:func:`replace_node` keeps comments on
the nodes it keeps) and report their footprint with :func:`impact`.
"""

from __future__ import annotations

import copy
import stat
from collections.abc import Iterator
from pathlib import Path
from typing import Any
from urllib.parse import quote, urlsplit

import yaml
from pydantic import BaseModel, ValidationError
from ruamel.yaml.comments import CommentedMap, CommentedSeq

from . import devices, encoders
from .assets import modified_time
from .config import text_version
from .model_v2 import (
    CameraV2,
    InputSpec,
    ReplayV2,
    SceneSpec,
    SensorSpec,
    StackV2,
    StreamSpec,
    migrate_v1,
    network_copies,
)
from .models import AuthSpec, CameraSpec, CameraStack, SimulationSpec, StreamMode, VideoSettings
from .reconcile import CameraKey, ChangePlan, Rejection, capture_memory
from .sources import (
    display_source,
    is_capture_source,
    is_device_source,
    is_live_source,
    redact_text,
    resolved_path,
)
from .stream_monitor import Target

API_VERSIONS = [1, 2]
CAPABILITIES = [
    "asset-depth",
    "asset-roots",
    "assets",
    "camera-credentials",
    "camera-rejoin",
    "cameras",
    "camera-previews",
    "capture-cameras",
    "config-plan",
    "diagnostics",
    "encoders",
    "file-inputs",
    "ingest-feeds",
    "input-previews",
    "media-paths",
    "metric-samples",
    "network-faults",
    "network-inputs",
    "onvif-discovery",
    "onvif-host-match",
    "reader-metrics",
    "replay-scenes",
    "scenario-runs",
    "scenarios",
    "scene-actions",
    "scenes",
    "scoped-apply",
    "shared-pipeline",
    "sse",
    "stream-metrics",
    "sync-transcode",
    "v2-writes",
]

#: Listed only when the engine's ffmpeg can open the host's devices.
DEVICE_CAPABILITY = "device-cameras"

STREAM_STATUSES = frozenset(
    {
        "starting",
        "running",
        "restarting",
        "stopped",
        "suspended",
        "waiting-for-source",
        "failed",
        "unknown",
    }
)
_NORMALISED = {
    "waiting": "starting",
    "publishing": "running",
    "recovering": "restarting",
    "pending": "starting",
}


def declared_v2(text: str | None, target: CameraStack) -> StackV2:
    """The v2 view of the configuration the engine converges to."""
    if text is not None and text_version(text) == 2:
        return StackV2.model_validate(yaml.safe_load(text))
    return migrate_v1(target)


def stream_status(state: str | None) -> str:
    status = _NORMALISED.get(state or "", state or "unknown")
    return status if status in STREAM_STATUSES else "unknown"


def camera_status(enabled: bool, streams: list[str]) -> str:
    """Derive a camera status from its streams; first match wins."""
    if not enabled:
        return "disabled"
    if streams and all(s == "running" for s in streams):
        return "running"
    if any(s == "running" for s in streams):
        return "degraded"
    if any(s == "failed" for s in streams):
        return "failed"
    if any(s in {"starting", "restarting", "waiting-for-source"} for s in streams):
        return "starting"
    if streams and all(s in {"stopped", "suspended"} for s in streams):
        return "stopped"
    return "unknown"


class V2Views:
    """Builds v2 resources from one declared document and one runtime snapshot."""

    def __init__(
        self,
        stack: StackV2,
        target: CameraStack,
        snapshot: dict[str, Any],
        host: str | None = None,
        base_dir: Path | None = None,
    ) -> None:
        self.stack, self.target, self.snapshot = stack, target, snapshot
        self.host = host or target.display_host()
        #: Exact streams are on the capture server, which may listen elsewhere.
        self.capture_host = host or target.display_host(stack.captures.host)
        #: Where relative file paths are read: beside the configuration.
        self.base_dir = base_dir or Path.cwd()
        self._file_users: dict[Path, list[dict[str, str]]] | None = None
        self.engine_running = snapshot.get("engine") == "running"
        self.live = {(c["port"], c["name"]): c for c in snapshot.get("cameras", [])}
        self.live_replays = {(r["port"], r["name"]): r for r in snapshot.get("replays", [])}
        self.metrics = snapshot.get("streams") or {}
        self.live_copies: dict[str, dict[str, Any]] = snapshot.get("network_copies") or {}
        self.v1_cameras = {(target.effective_port(c), c.name): c for c in target.cameras}

    # -- helpers ------------------------------------------------------------------

    def port(self, camera: CameraV2) -> int:
        """Where ``camera`` is served; the server's port may come from the command line."""
        return camera.port or self.target.server.rtsp_port

    def stream_port(self, camera: CameraV2, stream: StreamSpec) -> int:
        """Where ``stream`` is served: exact streams on the capture port."""
        return self.stack.captures.port if camera.is_exact(stream) else self.port(camera)

    def url(self, port: int, path: str, *, exact: bool = False) -> str:
        return f"rtsp://{self.capture_host if exact else self.host}:{port}/{path}"

    def v1_camera(self, camera: CameraV2, stream: StreamSpec) -> CameraSpec | None:
        return self.v1_cameras.get((self.port(camera), camera.stream_path(stream)))

    def local_url(self, camera: CameraV2, stream: StreamSpec) -> str:
        """Where the engine itself reads ``stream`` as a client would, with its credentials."""
        return self._local_url(camera, stream, self._reader_auth(camera))

    def _reader_auth(self, camera: CameraV2) -> AuthSpec | None:
        """What the server asks ``camera``'s readers for: the camera's own, else the server's."""
        return camera.auth or self.target.server.auth

    def _local_url(self, camera: CameraV2, stream: StreamSpec, auth: AuthSpec | None) -> str:
        """``stream`` on the address its server listens on.

        Loopback when it listens on every interface, never the caller's host, on
        the camera port or, for an exact stream, the capture port.
        """
        port, path = self.stream_port(camera, stream), camera.stream_path(stream)
        # The capture server always listens on loopback as well.
        host = "127.0.0.1" if camera.is_exact(stream) else self.target.display_host()
        if ":" in host:
            host = f"[{host}]"
        credentials = ""
        if auth is not None:
            credentials = f"{quote(auth.username, safe='')}:{quote(auth.password, safe='')}@"
        return f"rtsp://{credentials}{host}:{port}/{path}"

    def stream_targets(self) -> dict[tuple[int, str], Target]:
        """Every stream of the enabled cameras, for the engine to read back and measure."""
        targets = {}
        for camera in self.stack.cameras:
            if not camera.enabled:
                continue
            auth = self._reader_auth(camera)
            for stream in camera.streams:
                state = self._stream_state(camera, stream)
                key = (self.stream_port(camera, stream), camera.stream_path(stream))
                targets[key] = Target(
                    self._local_url(camera, stream, None),
                    auth.username if auth is not None else None,
                    auth.password if auth is not None else None,
                    generation=state["generation"],
                    published=state["status"] == "running",
                )
        return targets

    def stream_states(self) -> Iterator[tuple[str, str, dict[str, Any]]]:
        """The camera, the name and the state of every stream."""
        for camera in self.stack.cameras:
            for stream in camera.streams:
                yield camera.id, stream.name, self.stream_state(camera, stream)

    def capture_key(self, camera: CameraV2, sensor: str) -> CameraKey:
        """The capture-server program that plays ``camera``'s capture ``sensor``."""
        return (self.stack.captures.port, f"{camera.id}/{sensor}")

    def network_state(self, camera: CameraV2, stream: StreamSpec) -> dict[str, Any] | None:
        """The faulted copy of ``stream``, as its capture server reports it.

        ``readers`` counts the copy's readers, which the stream's own count
        leaves out; ``connections`` gives, per reader, its measures
        (:mod:`vcam.reader_stats`) and what its faults did:
        packets ``sent`` and ``dropped`` (``lost``, ``queue_drops``,
        ``outage_drops``, ``slow_drops``), ``duplicated``, ``reordered``, the
        ``queued`` depth, and its ``outage`` (``up``, ``stalled`` or ``reset``).
        """
        if stream.network is None:
            return None
        live = self.live_copies.get(f"{camera.id}/{stream.name}@network")
        if not camera.enabled:
            status = "stopped"
        elif live is not None:
            status = stream_status(live.get("state"))
        else:
            status = "starting" if self.engine_running else "stopped"
        return {
            "status": status,
            "url": self.url(
                self.stack.captures.port, self.stack.network_path(camera, stream), exact=True
            ),
            "readers": live.get("readers", 0) if live else 0,
            "connections": live.get("connections", []) if live else [],
            "clients": live.get("clients", []) if live else [],
            # A relay's read of the stream itself: reading, connecting or idle.
            "upstream": live.get("upstream") if live else None,
            "last_error": (live.get("last_error") or live.get("upstream_error")) if live else None,
        }

    def stream_state(self, camera: CameraV2, stream: StreamSpec) -> dict[str, Any]:
        state = self._stream_state(camera, stream)
        state["metrics"] = self.metrics.get(
            (self.stream_port(camera, stream), camera.stream_path(stream))
        )
        state["network"] = self.network_state(camera, stream)
        return state

    def _stream_state(self, camera: CameraV2, stream: StreamSpec) -> dict[str, Any]:
        port, path = self.stream_port(camera, stream), camera.stream_path(stream)
        if camera.is_exact(stream):
            return self._exact_state(camera, stream, port, path)
        live = self.live.get((port, path))
        if not camera.enabled:
            status = "stopped"
        elif live is not None:
            status = stream_status(live.get("state"))
        else:
            status = "starting" if self.engine_running else "stopped"
        measures = live.get("measures") if live else None
        connections = (measures or {}).get("connections", [])
        return {
            "name": stream.name,
            "status": status,
            "effective_mode": live.get("mode") if live else None,
            # The encoder a transcoded stream runs, with `auto` resolved.
            "encoder": live.get("encoder") if live else None,
            "url": self.url(port, path),
            "generation": live.get("generation") if live else None,
            "restarts": live.get("restarts", 0) if live else 0,
            "last_error": live.get("last_error") if live else None,
            # Why a stream waits for its source, such as device_unavailable.
            "reason": live.get("reason") if live else None,
            # Null until MediaMTX said who reads it.
            "readers": len(connections) if measures is not None else None,
            "connections": connections,
            "clients": (measures or {}).get("clients", []),
        }

    def _exact_state(
        self, camera: CameraV2, stream: StreamSpec, port: int, path: str
    ) -> dict[str, Any]:
        """An exact stream's state, as the capture server reports its program."""
        live = self.live_replays.get(self.capture_key(camera, stream.sensor))
        if not camera.enabled:
            status = "stopped"
        elif live is not None:
            status = stream_status(live.get("state"))
        else:
            status = "starting" if self.engine_running else "stopped"
        return {
            "name": stream.name,
            "status": status,
            "effective_mode": "exact",
            "encoder": None,
            "url": self.url(port, path, exact=True),
            "generation": None,
            "restarts": live.get("restarts", 0) if live else 0,
            "last_error": live.get("last_error") if live else None,
            "reason": None,
            "readers": live.get("readers") if live else None,
            "connections": live.get("connections", []) if live else [],
            "clients": live.get("clients", []) if live else [],
            "late_packets": live.get("late_packets") if live else None,
            "loops": live.get("loops") if live else None,
        }

    # -- resources ----------------------------------------------------------------

    def camera(self, camera: CameraV2) -> dict[str, Any]:
        scene = self.stack.scene_of(camera.id)
        streams = [self.stream_state(camera, s) for s in camera.streams]
        return {
            "id": camera.id,
            "name": camera.display_name,
            "enabled": camera.enabled,
            "port": self.port(camera),
            "auth": {"username": camera.auth.username} if camera.auth else None,
            "sync_sensors": camera.sync_sensors,
            "scene": scene.id if scene is not None else None,
            "clock": self.stack.clock_of(camera),
            "sensors": [_sensor(self.stack, s) for s in camera.sensors],
            "streams": [_stream(camera, s, self.stream_port(camera, s)) for s in camera.streams],
            "state": {
                "status": camera_status(camera.enabled, [s["status"] for s in streams]),
                "streams": streams,
            },
        }

    def cameras(self) -> list[dict[str, Any]]:
        return [self.camera(camera) for camera in self.stack.cameras]

    def input(self, spec: InputSpec) -> dict[str, Any]:
        """A saved input, without its password, and the sensors that read it.

        A file or a capture is read by its path, so its users are the sensors
        that play that file; it also says whether the file is there now.
        """
        view = {
            "id": spec.id,
            "name": spec.display_name,
            "kind": spec.kind,
            "url": spec.url,
            "path": str(spec.path) if spec.path is not None else None,
            "auth": {"username": spec.auth.username} if spec.auth else None,
            "renditions": [{"name": item.name, "url": item.url} for item in spec.renditions],
            "onvif": spec.onvif.model_dump(mode="json") if spec.onvif else None,
        }
        if spec.path is None:
            return {**view, "in_use_by": self.stack.input_users(spec.id)}
        if self._file_users is None:
            self._file_users = self.stack.file_users(self.base_dir)
        file = resolved_path(spec.path, self.base_dir)
        return {**view, "in_use_by": self._file_users.get(file, []), **file_state(file)}

    def inputs(self) -> list[dict[str, Any]]:
        return [self.input(spec) for spec in self.stack.inputs]

    def scene(self, scene: SceneSpec) -> dict[str, Any]:
        cameras = {c.id: c for c in self.stack.cameras}
        replays = {r.id: r for r in self.stack.replays}
        members: list[dict[str, Any]] = []
        groups: set[str] = set()
        for camera_id in scene.cameras:
            camera = cameras[camera_id]
            for stream in camera.streams:
                state = self.stream_state(camera, stream)
                members.append(
                    {
                        "camera": camera.id,
                        "sensor": stream.sensor,
                        "stream": stream.name,
                        "status": state["status"],
                    }
                )
                v1 = self.v1_camera(camera, stream)
                if v1 is not None and v1.sync_group is not None:
                    groups.add(v1.sync_group)
            if camera.kind == "capture":
                # Capture programs play on the clock named after their scene.
                groups.add(scene.id)
        for replay_id in scene.replays:
            members.append(
                {"replay": replay_id, "status": self.replay(replays[replay_id])["state"]["status"]}
            )
            # Scene replays play on the clock named after their scene.
            groups.add(scene.id)
        # A dormant scene runs no clock; its members may still run their own.
        group = next(
            (g for g in self.snapshot.get("sync_groups", []) if g.get("name") in groups),
            None,
        )
        if not self.stack.is_active(scene):
            group = None
        epoch = group.get("epoch_ns") if group else None
        if group is None and self.stack.is_active(scene):
            # No file camera: the scene's captures and replays share an epoch.
            epoch = self.snapshot.get("scene_epochs", {}).get(scene.id)
        statuses = [m["status"] for m in members]
        if not self.stack.is_active(scene):
            status = "dormant"
        elif any(s == "failed" for s in statuses):
            status = "failed"
        elif statuses and all(s in {"stopped", "suspended"} for s in statuses):
            status = "stopped"
        elif not epoch:
            status = "forming"
        elif all(s in {"running", "stopped"} for s in statuses):
            # Members stopped on request leave the rest of the scene running.
            status = "running"
        else:
            status = "rejoining"
        return {
            "id": scene.id,
            "cameras": list(scene.cameras),
            "replays": list(scene.replays),
            "state": {
                "status": status,
                "epoch_ns": epoch,
                "fps": group.get("fps") if group else None,
                "frame_count": group.get("frame_count") if group else None,
                "lead_frames": group.get("lead_frames") if group else None,
                "members": members,
            },
        }

    def scenes(self) -> list[dict[str, Any]]:
        return [self.scene(scene) for scene in self.stack.scenes]

    def replay(self, replay: ReplayV2) -> dict[str, Any]:
        live = self.live_replays.get((replay.port, replay.effective_path))
        if not replay.enabled:
            status = "stopped"
        elif live is not None:
            status = stream_status(live.get("state"))
        else:
            status = "starting" if self.engine_running else "stopped"
        return {
            "id": replay.id,
            "path": replay.effective_path,
            "port": replay.port,
            "enabled": replay.enabled,
            "source": str(replay.source),
            "loop": replay.loop,
            "speed": replay.speed,
            "scene": (scene.id if (scene := self.stack.scene_of(replay.id)) else None),
            "url": self.url(replay.port, replay.effective_path),
            "state": {"status": status, "restarts": live.get("restarts", 0) if live else 0},
        }

    def replays(self) -> list[dict[str, Any]]:
        return [self.replay(replay) for replay in self.stack.replays]

    def urls(self, include_disabled: bool) -> list[dict[str, Any]]:
        links: list[dict[str, Any]] = []
        for camera in self.stack.cameras:
            if camera.enabled or include_disabled:
                links += [
                    {
                        "camera": camera.id,
                        "stream": stream.name,
                        "kind": "camera",
                        "url": self.url(
                            self.stream_port(camera, stream),
                            camera.stream_path(stream),
                            exact=camera.is_exact(stream),
                        ),
                    }
                    for stream in camera.streams
                ]
                links += [
                    {
                        "camera": camera.id,
                        "stream": stream.name,
                        "kind": "network",
                        "url": self.url(
                            self.stack.captures.port,
                            self.stack.network_path(camera, stream),
                            exact=True,
                        ),
                    }
                    for stream in camera.streams
                    if stream.network is not None
                ]
        links += [
            {
                "replay": replay.id,
                "kind": "replay",
                "url": self.url(replay.port, replay.effective_path),
            }
            for replay in self.stack.replays
            if replay.enabled or include_disabled
        ]
        return links


def file_state(file: Path) -> dict[str, Any]:
    """Whether a saved file is there now, with its size and modification time."""
    try:
        info = file.stat()
    except OSError:
        info = None
    if info is None or not stat.S_ISREG(info.st_mode):
        return {"available": False, "size": None, "modified": None}
    return {"available": True, "size": info.st_size, "modified": modified_time(info.st_mtime)}


def _kind(source: Path | str) -> str:
    if is_capture_source(source):
        return "capture"
    if is_device_source(source):
        return "device"
    if not is_live_source(source):
        return "file"
    return "rtsp" if str(source).startswith("rtsp://") else "udp"


def _credentials(source: Path | str) -> bool:
    return is_live_source(source) and bool(urlsplit(str(source)).username)


def _sensor(stack: StackV2, sensor: SensorSpec) -> dict[str, Any]:
    saved = stack.input_of(sensor.source)
    return {
        "id": sensor.id,
        # A saved input is the kind of its URL; the source stays the reference.
        "kind": _kind((saved.url if saved is not None else None) or sensor.source),
        "source": display_source(sensor.source),
        "credentials": saved.auth is not None if saved else _credentials(sensor.source),
        # Sensors that read a saved input only, so other sensors read exactly as before.
        **({"input": saved.id} if saved is not None else {}),
        "loop": sensor.loop,
        "realtime": sensor.realtime,
        "start_offset": sensor.start_offset,
        "source_timeout": sensor.source_timeout,
        "simulation": sensor.simulation.model_dump(mode="json"),
        # Capture sensors only, so other sensors read exactly as before.
        **(
            {
                "sdp": str(sensor.sdp) if sensor.sdp else None,
                "speed": sensor.speed,
                "track": sensor.track,
            }
            if sensor.kind == "capture"
            else {}
        ),
        # Device sensors only, likewise.
        **(
            {
                "format": (
                    sensor.format.model_dump(mode="json", exclude_none=True)
                    if sensor.format
                    else None
                ),
                "device": device_state(str(sensor.source)),
            }
            if sensor.kind == "device"
            else {}
        ),
    }


def device_state(source: str) -> dict[str, Any]:
    """``{name, present}`` of the device a sensor reads, from a recent listing."""
    try:
        found = devices.current().find(source)
    except devices.DeviceError:
        found = None
    return {"name": found.name if found else None, "present": found is not None}


def devices_document(stack: StackV2, host: devices.Devices) -> dict[str, Any]:
    """``GET /devices``: the host's cameras, and the configured ones that are not attached.

    Nothing is listed while ``devices.enabled`` is off.
    """
    if not stack.devices.enabled:
        return {"enabled": False, "backend": host.backend_name, "devices": []}
    users = stack.device_users()
    listed = host.list_devices(fresh=True)
    entries: list[dict[str, Any]] = []
    claimed: set[str] = set()
    for device in listed:
        used: list[dict[str, str]] = []
        for source, readers in users.items():
            try:
                match = host.find(source)
            except devices.DeviceError:
                continue
            if match is not None and match.id == device.id:
                used += readers
                claimed.add(source)
        entries.append(
            {
                "id": device.id,
                "name": device.name,
                "source": device.source,
                "present": True,
                "in_use_by": used,
            }
        )
    for source, readers in users.items():
        if source not in claimed:
            missing = source.removeprefix(devices.DEVICE_SCHEME)
            entries.append(
                {
                    "id": missing,
                    "name": None,
                    "source": source,
                    "present": False,
                    "in_use_by": readers,
                }
            )
    return {"enabled": True, "backend": host.backend_name, "devices": entries}


def device_warnings(stack: StackV2) -> list[dict[str, Any]]:
    """Plan warnings for enabled device sensors whose device is not attached."""
    warnings: list[dict[str, Any]] = []
    for camera in stack.cameras:
        if not camera.enabled:
            continue
        for sensor in camera.sensors:
            if sensor.kind != "device":
                continue
            ref = {"camera": camera.id, "sensor": sensor.id}
            try:
                found = devices.current().find(str(sensor.source))
            except devices.DeviceError as exc:
                warnings.append({**ref, "code": exc.code, "message": exc.message})
                continue
            if found is None:
                warnings.append(
                    {
                        **ref,
                        "code": "device_not_attached",
                        "message": f"{sensor.source} is not attached; its streams wait for it",
                    }
                )
    return warnings


def _stream(camera: CameraV2, stream: StreamSpec, port: int) -> dict[str, Any]:
    return {
        "name": stream.name,
        "sensor": stream.sensor,
        "path": camera.stream_path(stream),
        "port": port,
        "exact": camera.is_exact(stream),
        "source": display_source(stream.source) if stream.source is not None else None,
        "mode": stream.mode.value,
        "video": stream.video.model_dump(mode="json") if stream.video else None,
        "audio": stream.audio,
        "transport": stream.transport.value,
        "network": (
            stream.network.model_dump(mode="json", exclude_defaults=True)
            if stream.network is not None
            else None
        ),
    }


# ---------------------------------------------------------------------------
# Writes
# ---------------------------------------------------------------------------

#: Response fields a client may send back unchanged; they are never stored.
READ_ONLY = {
    "camera": {"scene", "clock", "state"},
    "sensor": {"kind", "credentials", "input", "device"},
    "input": {"in_use_by", "kind", "available", "size", "modified"},
    "stream": {"port", "exact"},
}


def validation_errors(exc: ValidationError) -> list[dict[str, str]]:
    """``details.errors`` entries; messages are redacted like logs."""
    return [
        {
            "path": ".".join(str(part) for part in error["loc"]),
            "code": error["type"],
            "message": redact_text(error["msg"]),
        }
        for error in exc.errors()
    ]


def merge_patch(target: Any, patch: Any) -> Any:
    """RFC 7396 on plain JSON values: objects merge, ``null`` deletes, arrays replace."""
    if not isinstance(patch, dict):
        return copy.deepcopy(patch)
    result = dict(target) if isinstance(target, dict) else {}
    for key, value in patch.items():
        if value is None:
            result.pop(key, None)
        else:
            result[key] = merge_patch(result.get(key), value)
    return result


def plain(node: Any) -> Any:
    """A YAML node as plain JSON-like values."""
    if isinstance(node, dict):
        return {str(key): plain(value) for key, value in node.items()}
    if isinstance(node, list):
        return [plain(value) for value in node]
    return node


def _defaults(model: type[BaseModel]) -> dict[str, Any]:
    values: dict[str, Any] = {}
    for name, field in model.model_fields.items():
        if not field.is_required():
            default = field.get_default(call_default_factory=True)
            values[name] = (
                default.model_dump(mode="json")
                if isinstance(default, BaseModel)
                else (default.value if hasattr(default, "value") else default)
            )
    return values


def _prune(values: dict[str, Any], model: type[BaseModel], stored: dict[str, Any] | None) -> None:
    """Drop ``None`` and default-valued fields the stored node did not spell out."""
    defaults = _defaults(model)
    for key in list(values):
        value = values[key]
        if value is None or (
            key in defaults and value == defaults[key] and key not in (stored or {})
        ):
            del values[key]


def _compact(values: dict[str, Any]) -> dict[str, Any]:
    return {key: value for key, value in values.items() if value is not None}


def _match(items: Any, key: str) -> dict[Any, dict[str, Any]]:
    if not isinstance(items, list):
        return {}
    return {item.get(key): item for item in items if isinstance(item, dict)}


def camera_document(
    values: dict[str, Any],
    camera_id: str,
    stored: dict[str, Any] | None,
    default_port: int | None = None,
) -> dict[str, Any]:
    """The camera mapping to store for a submitted (or merged) representation.

    Read-only response fields are dropped, so a client can send back what it
    read. A sensor or stream that omits ``source`` keeps its stored source
    (credentials and query options are never returned to clients), and an
    ``auth`` without ``password`` keeps the stored password. The reported
    ``port`` and stream ``path`` stay implicit when they are defaults.
    """
    camera = {key: value for key, value in values.items() if key not in READ_ONLY["camera"]}
    camera.pop("id", None)
    camera = {"id": camera_id, **camera}
    if camera.get("name") == camera_id:
        camera.pop("name")
    if camera.get("port") == default_port and not (stored or {}).get("port"):
        camera.pop("port")
    _prune(camera, CameraV2, stored)
    auth, kept = camera.get("auth"), (stored or {}).get("auth")
    if isinstance(auth, dict) and "password" not in auth and isinstance(kept, dict) and kept:
        camera["auth"] = {**auth, "password": kept.get("password")}
    stored_sensors = _match((stored or {}).get("sensors"), "id")
    stored_streams = _match((stored or {}).get("streams"), "name")
    if isinstance(camera.get("sensors"), list):
        sensors = []
        for item in camera["sensors"]:
            if not isinstance(item, dict):
                sensors.append(item)
                continue
            sensor = {k: v for k, v in item.items() if k not in READ_ONLY["sensor"]}
            kept = stored_sensors.get(sensor.get("id"))
            if "source" not in sensor and kept is not None and "source" in kept:
                sensor["source"] = kept["source"]
            if isinstance(sensor.get("simulation"), dict):
                sensor["simulation"] = _compact(sensor["simulation"])
            if sensor.get("simulation") == _compact(SimulationSpec().model_dump(mode="json")):
                sensor.pop("simulation")
            _prune(sensor, SensorSpec, kept)
            sensors.append(sensor)
        camera["sensors"] = sensors
    if isinstance(camera.get("streams"), list):
        streams = []
        for item in camera["streams"]:
            if not isinstance(item, dict):
                streams.append(item)
                continue
            stream = {k: v for k, v in item.items() if k not in READ_ONLY["stream"]}
            if isinstance(stream.get("video"), dict):
                stream["video"] = _compact(stream["video"])
                if stream["video"] == _compact(VideoSettings().model_dump(mode="json")):
                    stream["video"] = None
            if isinstance(stream.get("network"), dict):
                stream["network"] = _compact(stream["network"])
            kept = stored_streams.get(stream.get("name"))
            if "source" not in stream and kept is not None and kept.get("source") is not None:
                stream["source"] = kept["source"]
            if stream.get("path") == f"{camera_id}/{stream.get('name')}" and not (
                kept and kept.get("path")
            ):
                stream.pop("path")
            _prune(stream, StreamSpec, kept)
            streams.append(stream)
        camera["streams"] = streams
    return camera


def input_document(
    values: dict[str, Any], input_id: str, stored: dict[str, Any] | None
) -> dict[str, Any]:
    """The input mapping to store for a submitted (or merged) representation.

    As for cameras: read-only fields are dropped, a ``name`` equal to the ID
    stays implicit, and an ``auth`` without ``password`` keeps the stored one.
    """
    saved = {key: value for key, value in values.items() if key not in READ_ONLY["input"]}
    saved.pop("id", None)
    saved = {"id": input_id, **saved}
    if saved.get("name") == input_id:
        saved.pop("name")
    _prune(saved, InputSpec, stored)
    auth, kept = saved.get("auth"), (stored or {}).get("auth")
    if isinstance(auth, dict) and "password" not in auth and isinstance(kept, dict) and kept:
        saved["auth"] = {**auth, "password": kept.get("password")}
    if isinstance(saved.get("onvif"), dict):
        saved["onvif"] = _compact(saved["onvif"])
    return saved


def moved_streams(
    before: StackV2, after: StackV2, ports: tuple[int, int]
) -> dict[CameraKey, set[CameraKey]]:
    """Where each stream of ``before`` is served in ``after``, by where it was.

    A stream is known by its camera's ID and its name, a capture program by
    its camera and its sensor. The keys are the runtime's: the port and path
    of a stream, the capture port and ``camera/sensor`` of a program, which is
    also what plays the sensor's exact stream. A program can so lead to two
    keys, when its exact stream becomes a re-encoded one beside it. ``ports``
    are the default RTSP ports before and after.
    """

    def places(stack: StackV2, port: int) -> dict[tuple[str, str, str], CameraKey]:
        found: dict[tuple[str, str, str], CameraKey] = {}
        for camera in stack.cameras:
            for stream in camera.streams:
                program = (stack.captures.port, f"{camera.id}/{stream.sensor}")
                if camera.kind == "capture":
                    found["sensor", camera.id, stream.sensor] = program
                found["stream", camera.id, stream.name] = (
                    program
                    if camera.is_exact(stream)
                    else (camera.port or port, camera.stream_path(stream))
                )
        return found

    old, new = places(before, ports[0]), places(after, ports[1])
    moved: dict[CameraKey, set[CameraKey]] = {}
    for identity in old.keys() & new.keys():
        moved.setdefault(old[identity], set()).add(new[identity])
    return moved


def changed_inputs(before: StackV2, after: StackV2) -> dict[str, str]:
    """Inputs that differ between two documents: ``added``, ``changed`` or ``removed``."""
    old = {item.id: item for item in before.inputs}
    new = {item.id: item for item in after.inputs}
    changes = {input_id: "removed" for input_id in old if input_id not in new}
    for input_id, item in new.items():
        if input_id not in old:
            changes[input_id] = "added"
        elif item != old[input_id]:
            changes[input_id] = "changed"
    return changes


def _identity(items: list[Any]) -> str | None:
    for key in ("id", "name"):
        if items and all(isinstance(item, dict) and key in item for item in items):
            return key
    return None


def replace_node(target: CommentedMap, values: dict[str, Any]) -> None:
    """Make ``target`` equal ``values``, reusing nodes (and their comments) it keeps.

    Lists of mappings are matched by ``id`` or ``name``, so editing one sensor
    keeps the comments on the others.
    """
    for key in [key for key in target if key not in values]:
        del target[key]
    for key, value in values.items():
        current = target.get(key)
        if isinstance(value, dict) and isinstance(current, CommentedMap):
            replace_node(current, value)
        elif (
            isinstance(value, list)
            and isinstance(current, CommentedSeq)
            and (identity := _identity(value)) is not None
        ):
            nodes = {node.get(identity): node for node in current if isinstance(node, CommentedMap)}
            items: list[Any] = []
            for item in value:
                node = nodes.pop(item[identity], None)
                if node is None:
                    items.append(item)
                else:
                    replace_node(node, item)
                    items.append(node)
            if items != list(current):
                current[:] = items
        elif key not in target:
            # Place a new key after the keys that precede it, e.g. `name` after `id`.
            before = set(list(values)[: list(values).index(key)])
            target.insert(sum(1 for existing in target if existing in before), key, value)
        elif plain(current) != value:
            target[key] = value


def impact(
    before: StackV2,
    after: StackV2,
    plan: ChangePlan,
    *,
    ports: tuple[int, int],
    plan_id: str | None = None,
    base_revision: str | None = None,
    target: CameraStack | None = None,
) -> dict[str, Any]:
    """The v2 footprint of ``plan``: what each camera, scene, server and replay does.

    ``target``, the stack the engine would serve, adds the capture server's
    memory estimate (``captures``) when the plan keeps capture cameras.

    Changes are scoped (capability ``scoped-apply``): a changed camera restarts
    alone, a clock with a changed member re-forms, and only server or ingest
    changes restart the whole engine. The plan is disruptive when it restarts
    anything other than the cameras and replays it creates, edits or removes.
    """
    touched = {*plan.added, *plan.removed, *plan.updated, *plan.restarted}
    # A capture camera's programs restart with it: they are its exact streams.
    touched |= {
        *plan.replays_added,
        *plan.replays_removed,
        *plan.replays_updated,
        *plan.replays_restarted,
    }
    everything = plan.full

    def keys(camera: CameraV2, default_port: int) -> set[CameraKey]:
        port = camera.port or default_port
        found = {(port, camera.stream_path(stream)) for stream in camera.streams}
        if camera.kind == "capture":
            capture_port = (before if default_port == ports[0] else after).captures.port
            found |= {(capture_port, f"{camera.id}/{sensor.id}") for sensor in camera.sensors}
        return found

    old = {camera.id: camera for camera in before.cameras}
    new = {camera.id: camera for camera in after.cameras}
    effects: dict[str, str] = {}
    for camera_id in [*old, *(i for i in new if i not in old)]:
        was, now = old.get(camera_id), new.get(camera_id)
        if was is None:
            effects[camera_id] = "add"
        elif now is None:
            effects[camera_id] = "remove"
        elif (keys(was, ports[0]) | keys(now, ports[1])) & touched or (
            everything and (was.enabled or now.enabled)
        ):
            effects[camera_id] = "restart"
        elif was.model_dump() != now.model_dump():
            effects[camera_id] = "update"
        else:
            effects[camera_id] = "none"

    old_scenes = {scene.id: scene for scene in before.scenes}
    new_scenes = {scene.id: scene for scene in after.scenes}
    reformed = set(plan.reformed)
    scenes: list[dict[str, Any]] = []
    regrouped: dict[str, str] = {}
    verbs = {"form": "forms", "dissolve": "dissolves", "reform": "re-forms"}
    for scene_id in [*old_scenes, *(i for i in new_scenes if i not in old_scenes)]:
        was_scene, now_scene = old_scenes.get(scene_id), new_scenes.get(scene_id)
        active_before = was_scene is not None and before.is_active(was_scene)
        active_after = now_scene is not None and after.is_active(now_scene)
        # Camera and replay IDs share one namespace, so one map serves both.
        members = {
            member
            for scene in (was_scene, now_scene)
            if scene is not None
            for member in (*scene.cameras, *scene.replays)
        }
        if active_after and not active_before:
            effect = "form"
        elif active_before and not active_after:
            effect = "dissolve"
        elif active_before and (everything or scene_id in reformed):
            effect = "reform"
        else:
            effect = "none"
        scenes.append({"id": scene_id, "effect": effect})
        if effect != "none":
            for member in members:
                regrouped.setdefault(member, f"scene {scene_id} {verbs[effect]}")

    # A camera that reads a changed input restarts without being edited itself.
    rewired: dict[str, str] = {}
    for input_id, change in changed_inputs(before, after).items():
        if change == "changed":
            for user in after.input_users(input_id):
                rewired.setdefault(user["camera"], f"input {input_id} changes")

    engine = "the engine restarts: " + "; ".join(plan.engine_reasons)
    cameras: list[dict[str, Any]] = []
    reasons: list[str] = list(plan.engine_reasons)
    for camera_id, effect in effects.items():
        entry: dict[str, Any] = {"id": camera_id, "effect": effect}
        was, now = old.get(camera_id), new.get(camera_id)
        if effect == "restart" and was is not None and now is not None and was == now:
            if everything:
                entry["reason"] = engine
            elif camera_id in rewired:
                entry["reason"] = rewired[camera_id]
                if entry["reason"] not in reasons:
                    reasons.append(entry["reason"])
            elif camera_id in regrouped:
                entry["reason"] = regrouped[camera_id]
                if entry["reason"] not in reasons:
                    reasons.append(entry["reason"])
            elif now.kind == "capture" and (
                before.captures.port,
                before.captures.host,
                before.captures.udp_ports,
            ) != (after.captures.port, after.captures.host, after.captures.udp_ports):
                # A new captures.port, host or udp_ports restarts every program.
                entry["reason"] = "the capture server's settings change"
                if entry["reason"] not in reasons:
                    reasons.append(entry["reason"])
            else:
                # Restarted with a clock that no scene names, e.g. a scene
                # dissolving around it; still a camera the change did not edit.
                entry["reason"] = "its clock re-forms"
                if entry["reason"] not in reasons:
                    reasons.append(entry["reason"])
        cameras.append(entry)

    server_ports = sorted(
        {camera.port or ports[0] for camera in before.cameras if camera.enabled}
        | {camera.port or ports[1] for camera in after.cameras if camera.enabled}
    )
    # Replays are matched by v2 ID, like cameras: the runtime keys them by
    # URL, which a new replay can take over from a removed one.
    old_replays = {replay.id: replay for replay in before.replays}
    new_replays = {replay.id: replay for replay in after.replays}
    # Moving, enabling or disabling a replay adds or removes it at runtime, and
    # a scene that re-forms restarts its replays on the new epoch.
    replays_restarting = {
        *plan.replays_added,
        *plan.replays_removed,
        *plan.replays_updated,
        *plan.replays_restarted,
    }
    replays: list[dict[str, Any]] = []
    for replay_id in [*old_replays, *(i for i in new_replays if i not in old_replays)]:
        was_replay, now_replay = old_replays.get(replay_id), new_replays.get(replay_id)
        if was_replay is None or now_replay is None:
            replays.append({"id": replay_id, "effect": "add" if was_replay is None else "remove"})
            continue
        runtime = {
            (was_replay.port, was_replay.effective_path),
            (now_replay.port, now_replay.effective_path),
        }
        if not (everything or runtime & replays_restarting):
            replays.append({"id": replay_id, "effect": "none"})
            continue
        entry = {"id": replay_id, "effect": "restart"}
        # Like a camera, a replay the change does not edit restarts because of
        # something else: the engine, or its scene forming, re-forming or
        # dissolving. One that joins or leaves a running scene restarts alone
        # without re-forming it, so it has no reason.
        if was_replay == now_replay:
            if everything:
                entry["reason"] = engine
            elif replay_id in regrouped:
                entry["reason"] = regrouped[replay_id]
                if entry["reason"] not in reasons:
                    reasons.append(entry["reason"])
        replays.append(entry)

    notes = encoder_notes(after)
    notes["warnings"] += device_warnings(after)
    return {
        "plan_id": plan_id,
        "base_revision": base_revision,
        "disruptive": everything or any("reason" in item for item in [*cameras, *replays]),
        "reasons": reasons,
        "cameras": cameras,
        "scenes": scenes,
        "servers": [
            {"port": port, "effect": "restart" if everything else "none"} for port in server_ports
        ],
        "replays": replays,
        "network": network_effects(before, after),
        "restart_required": list(plan.restart_required),
        "media_paths": [
            {
                "camera": camera.id,
                "stream": stream.name,
                "media_path": after.media_path(camera, stream),
            }
            for camera in after.cameras
            if camera.enabled
            for stream in camera.streams
        ],
        **notes,
        **(capture_notes(after, target) if target is not None else {}),
    }


def _copies_by_stream(stack: StackV2, camera: CameraV2) -> list[tuple[StreamSpec, Any]]:
    streams = [stream for stream in camera.streams if stream.network is not None]
    return list(zip(streams, network_copies(stack, camera), strict=True))


def network_effects(before: StackV2, after: StackV2) -> list[dict[str, Any]]:
    """What happens to each stream's faulted copy: ``add``, ``update`` or ``remove``.

    Each applies in place: the stream itself never restarts for it, and the
    readers of a copy whose faults change stay connected. A copy is compared
    as the engine serves it, so a new camera port or credentials, which the
    copy reads its stream with, is an ``update`` too.
    """

    def copies(stack: StackV2) -> dict[tuple[str, str], Any]:
        return {
            (camera.id, stream.name): (
                copy.model_dump(mode="json"),
                # Of a relay, which reads its stream there.
                (stack.server.host, stack.effective_port(camera)) if copy.upstream else None,
            )
            for camera in stack.cameras
            if camera.enabled
            for stream, copy in _copies_by_stream(stack, camera)
        }

    old, new = copies(before), copies(after)
    effects: list[dict[str, Any]] = []
    for key in [*old, *(k for k in new if k not in old)]:
        if key not in new:
            effect = "remove"
        elif key not in old:
            effect = "add"
        elif old[key] != new[key]:
            effect = "update"
        else:
            continue
        effects.append({"camera": key[0], "stream": key[1], "effect": effect})
    return effects


def capture_notes(stack: StackV2, target: CameraStack) -> dict[str, dict[str, Any]]:
    """The memory the capture server would hold for the captures of ``target``.

    Each capture program holds its parsed capture, about six times the file's
    size; ``captures.max_memory`` caps the total (admission refuses more).
    """
    estimates = capture_memory(target)
    if not estimates:
        return {}
    programs = []
    for (_, name), memory in estimates.items():
        camera, sensor = name.split("/", 1)
        programs.append({"camera": camera, "sensor": sensor, "memory": memory})
    return {
        "captures": {
            "port": stack.captures.port,
            "memory": sum(estimates.values()),
            "max_memory": int(stack.captures.max_memory),
            "programs": programs,
        }
    }


def encoder_notes(stack: StackV2) -> dict[str, list[dict[str, Any]]]:
    """What ``encoder: auto`` resolves to per stream, and encoders a stream cannot use.

    Named encoders are only checked once detection has run; a plan never runs
    it for them. A stream with no encoder is listed only when ffmpeg lacks the
    software encoder, so it resolves as ``auto``. A stream that copies its
    source encodes nothing either way.
    """
    resolved: list[dict[str, Any]] = []
    warnings: list[dict[str, Any]] = []
    for camera in stack.cameras:
        on_clock = stack.clock_of(camera) != "none"
        for stream in camera.streams:
            video = stream.video
            sensor = camera.sensor(stream.sensor)
            if sensor.kind == "device" and (video is None or not video.encoder):
                # Device streams default to `auto`.
                video = (video or VideoSettings()).model_copy(update={"encoder": encoders.AUTO})
            if video is None and (
                stream.mode is StreamMode.TRANSCODE or sensor.simulation != SimulationSpec()
            ):
                # It encodes with no `video` block: the defaults, as the runtime builds it.
                video = VideoSettings()
            if video is None or (video.encoder is None and encoders.unset_is_software(video)):
                continue
            ref = {"camera": camera.id, "stream": stream.name}
            if video.encoder in (None, encoders.AUTO):
                try:
                    resolved.append({**ref, "encoder": encoders.resolve(video, on_clock=on_clock)})
                except encoders.NoUsableEncoder as exc:
                    warnings.append({**ref, "code": "encoder_unavailable", "message": str(exc)})
            elif encoders.unusable(video):
                warnings.append(
                    {
                        **ref,
                        "code": "encoder_unusable",
                        "message": f"encoder {video.encoder} failed its test on this engine",
                    }
                )
    return {"encoders": resolved, "warnings": warnings}


def admission_reasons(
    rejections: tuple[Rejection, ...], stack: StackV2, default_port: int
) -> list[dict[str, Any]]:
    """``details.reasons`` for ``422 admission_failed``, naming v2 IDs."""
    streams: dict[CameraKey, tuple[CameraV2, StreamSpec]] = {
        (camera.port or default_port, camera.stream_path(stream)): (camera, stream)
        for camera in stack.cameras
        for stream in camera.streams
    }
    replays = {(replay.port, replay.effective_path): replay.id for replay in stack.replays}
    captures: dict[CameraKey, dict[str, Any]] = {}
    for camera in stack.cameras:
        if camera.kind != "capture":
            continue
        for sensor in camera.sensors:
            exact = next(
                (s for s in camera.streams if s.sensor == sensor.id and camera.is_exact(s)), None
            )
            captures[(stack.captures.port, f"{camera.id}/{sensor.id}")] = {
                "camera": camera.id,
                "sensor": sensor.id,
                **({"stream": exact.name} if exact is not None else {}),
            }
    reasons: list[dict[str, Any]] = []
    for rejection in rejections:
        entry: dict[str, Any] = {"code": rejection.code, "message": rejection.reason}
        if rejection.camera is not None and rejection.camera in streams:
            camera, stream = streams[rejection.camera]
            entry = {
                "camera": camera.id,
                "sensor": stream.sensor,
                "stream": stream.name,
                **entry,
            }
        elif rejection.replay is not None and rejection.replay in captures:
            where = captures[rejection.replay]
            if rejection.code == "capture_no_video":
                # About the sensor's derived streams, not its exact one.
                where = {k: v for k, v in where.items() if k != "stream"}
            entry = {**where, **entry}
        elif rejection.replay is not None and rejection.replay in replays:
            entry = {"replay": replays[rejection.replay], **entry}
        reasons.append(entry)
    return reasons
