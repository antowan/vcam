"""Load and save camera stack configuration files."""

from __future__ import annotations

from dataclasses import dataclass
from pathlib import Path
from typing import Any

import yaml
from pydantic import ValidationError
from ruamel.yaml.comments import CommentedMap, CommentedSeq

from .config_store import ConfigDocument, ConfigMigrationRequired, ConfigStore, camera_nodes
from .errors import ConfigError
from .model_v2 import NotServableError, StackV2, dump_v2, migrate_v1, to_v1
from .models import CameraSpec, CameraStack, StreamMode, VideoSettings
from .sources import is_capture_source

DEFAULT_CONFIG_NAMES = ("cameras.yaml", "cameras.yml", "vcam.yaml", "vcam.yml")


def find_default_config(start: Path | None = None) -> Path | None:
    """Return the first well-known config file found in *start* (default: cwd)."""
    directory = start or Path.cwd()
    for name in DEFAULT_CONFIG_NAMES:
        candidate = directory / name
        if candidate.is_file():
            return candidate
    return None


def _normalise_legacy(data: dict[str, Any]) -> dict[str, Any]:
    """Map the legacy ``streams:`` manifest onto the ``cameras:`` schema."""
    if "cameras" in data or "streams" not in data:
        return data

    converted: list[dict[str, Any]] = []
    for entry in data.get("streams") or []:
        if not isinstance(entry, dict):
            continue
        camera = {key: value for key, value in entry.items() if key != "offset_seconds"}
        if "offset_seconds" in entry:
            camera["start_offset"] = entry["offset_seconds"]
        converted.append(camera)

    normalised = {key: value for key, value in data.items() if key != "streams"}
    normalised["cameras"] = converted
    return normalised


def config_version(data: object) -> object:
    """The declared ``version`` of a parsed config mapping (1 when absent)."""
    return data.get("version", 1) if isinstance(data, dict) else 1


def text_version(text: str) -> object:
    """The declared ``version`` of config text; unparsable text counts as v1."""
    try:
        return config_version(yaml.safe_load(text))
    except yaml.YAMLError:
        return 1


V2_READ_ONLY = (
    "the configuration file is version 2; v1 camera changes cannot edit it yet. "
    "Edit the file and reload, or plan a version 2 document"
)


def _reject_auto_video(stack: CameraStack, path: Path | None) -> None:
    """Refuse cameras whose ``video`` settings mean something else in version 2.

    Version 1 applies a camera's ``video`` settings with ``mode: auto`` only
    when its source must be transcoded; version 2 always applies them without
    a clock. No version 2 stream says "maybe", so the user picks.
    """
    names = [
        camera.name
        for camera in stack.cameras
        if camera.mode is StreamMode.AUTO
        and camera.video != VideoSettings()
        and camera.sync_group is None
    ]
    if names:
        raise ConfigError(
            f"{path}: cameras {names} set video settings with mode: auto, which version 1 "
            "applies only when the source must be transcoded and version 2 always applies; "
            "set mode: transcode to keep them (also when the source is transcoded anyway), "
            "or remove them to keep copying, then migrate"
        )


def migrate_text(text: str, path: Path | None) -> str:
    """Convert v1 config text to an equivalent v2 document.

    Source paths stay as written (relative paths remain relative), and the
    result is checked to serve exactly the same stack before it is returned.
    YAML comments are not carried over.
    """
    try:
        raw = yaml.safe_load(text) or {}
    except yaml.YAMLError as exc:
        raise ConfigError(f"invalid YAML in {path}: {exc}") from exc
    if not isinstance(raw, dict):
        raise ConfigError(f"{path}: top level must be a mapping, got {type(raw).__name__}")
    version = config_version(raw)
    if version == 2:
        raise ConfigError(f"{path} is already version 2")
    if version != 1:
        raise ConfigError(f"{path}: unsupported config version {version!r} (use 1 or 2)")
    try:
        original = CameraStack.model_validate(
            _normalise_legacy({key: value for key, value in raw.items() if key != "version"})
        )
        _reject_sensors(original, path)
        _reject_auto_video(original, path)
        migrated = dump_v2(migrate_v1(original))
        roundtrip = to_v1(StackV2.model_validate(yaml.safe_load(migrated)))
    except ValidationError as exc:
        raise ConfigError(f"{path} is invalid:\n{format_validation_error(exc)}") from exc
    if roundtrip.model_dump() != original.model_dump():
        raise ConfigError(f"{path}: migration would change the served cameras; not written")
    return migrated


@dataclass(frozen=True)
class ReaderChange:
    """What the readers of one stream see change when replays become capture cameras."""

    subject: str
    before: str
    after: str
    notes: tuple[str, ...] = ()


@dataclass(frozen=True)
class ReplayConversion:
    """A version 2 document whose ``replays:`` entries are now capture cameras."""

    text: str
    cameras: tuple[str, ...]
    """The IDs of the new capture cameras, one per replay, in file order."""
    changes: tuple[ReaderChange, ...]


class CapturePortTaken(ConfigError):
    """The capture port is used by something that the conversion keeps."""

    def __init__(self, port: int, holder: str) -> None:
        self.port = port
        self.holder = holder
        super().__init__(f"the capture port {port} is already used by {holder}")


#: The sensor and exact stream of a converted replay, as `vcam camera add` writes them.
CAPTURE_SENSOR = "cam"
EXACT_STREAM = "main"


def replays_to_cameras(
    text: str, path: Path | None, *, capture_port: int | None = None
) -> ReplayConversion:
    """Rewrite every ``replays:`` entry of a v2 document as a capture camera.

    Each replay becomes a camera with the replay's ID, one capture sensor and
    one exact ``main`` stream, served on the capture port at ``<id>/main``.
    Its readers then share one timeline. A replay in a scene joins the scene
    as a camera. ``capture_port`` sets ``captures.port``.

    The rest of the document is edited in place and keeps its comments;
    comments inside the removed entries are not carried over. The result is
    validated before it is returned, and lists what changes for readers.
    """
    where = str(path) if path is not None else "the configuration"
    try:
        document = ConfigDocument.parse(text)
    except ConfigError as exc:
        raise ConfigError(f"{where}: {exc}") from exc
    version = config_version(document.data)
    if version == 1:
        raise ConfigError(
            f"{where} is version 1; migrate it with `vcam config migrate` first, "
            "then convert its replays"
        )
    if version != 2:
        raise ConfigError(f"{where}: unsupported config version {version!r} (use 1 or 2)")
    try:
        original = StackV2.model_validate(yaml.safe_load(text))
    except ValidationError as exc:
        raise ConfigError(f"{where} is invalid:\n{format_validation_error(exc)}") from exc
    if not original.replays:
        return ReplayConversion(text, (), ())

    unreadable = [replay.id for replay in original.replays if not is_capture_source(replay.source)]
    if unreadable:
        raise ConfigError(
            f"{where}: replays {unreadable} do not read a .pcap or .pcapng file, "
            "which a capture camera needs"
        )
    port = capture_port or original.captures.port
    # The replays' own ports are freed: a replay that held the capture port stops blocking it.
    kept = original.model_copy(update={"replays": []}).ports_in_use()
    if port in kept:
        raise CapturePortTaken(port, kept[port])

    _convert_nodes(document.data, original, capture_port)
    try:
        rendered = ConfigStore.preview(document)
    except ConfigMigrationRequired as exc:
        raise ConfigError(
            f"{where} uses YAML aliases; expand them before converting its replays"
        ) from exc
    try:
        converted = StackV2.model_validate(yaml.safe_load(rendered))
        served = to_v1(converted)
    except ValidationError as exc:
        raise ConfigError(
            f"{where}: the converted document would be invalid:\n{format_validation_error(exc)}"
        ) from exc
    except NotServableError as exc:
        raise ConfigError(f"{where}: {exc}") from exc
    from .reconcile import capture_memory_rejections

    base = path.parent if path is not None else Path.cwd()
    if over := capture_memory_rejections(_resolve_sources(served.model_copy(), base), set()):
        raise ConfigError(
            f"{where}: {over[0].reason}; raise captures.max_memory before converting its replays"
        )

    host = served.display_host()
    changes: list[ReaderChange] = []
    for replay in original.replays:
        camera = next(camera for camera in converted.cameras if camera.id == replay.id)
        stream = camera.streams[0]
        port_after = converted.stream_port(camera, stream)
        after = f"rtsp://{host}:{port_after}/{camera.stream_path(stream)}"
        notes: list[str] = []
        scene = original.scene_of(replay.id)
        if scene is not None and original.is_active(scene):
            notes.append(f"stays on the timeline of scene {scene.id!r}")
        else:
            notes.append("readers share one timeline: a late reader joins mid-playback")
        if not replay.loop:
            notes.append("now loops (loop: false is dropped)")
        if not replay.rewrite_on_loop:
            notes.append(
                "sequence numbers and timestamps now keep increasing across loops "
                "(rewrite_on_loop: false is dropped)"
            )
        changes.append(
            ReaderChange(
                f"replay {replay.id!r}",
                f"rtsp://{host}:{replay.port}/{replay.effective_path}",
                after,
                tuple(notes),
            )
        )
    if port != original.captures.port:
        for camera in original.cameras:
            for stream in camera.streams:
                if camera.is_exact(stream):
                    path_ = camera.stream_path(stream)
                    changes.append(
                        ReaderChange(
                            f"camera {camera.id!r}",
                            f"rtsp://{host}:{original.captures.port}/{path_}",
                            f"rtsp://{host}:{port}/{path_}",
                            ("the capture port changes",),
                        )
                    )
    return ReplayConversion(
        rendered, tuple(replay.id for replay in original.replays), tuple(changes)
    )


def _flow(node: CommentedMap | CommentedSeq) -> CommentedMap | CommentedSeq:
    node.fa.set_flow_style()
    return node


def _convert_nodes(data: CommentedMap, original: StackV2, capture_port: int | None) -> None:
    """Edit the round-trip document: replays out, capture cameras and scene members in."""
    replay_nodes = data["replays"]
    if "cameras" not in data:
        data.insert(list(data).index("replays"), "cameras", CommentedSeq())
    cameras = camera_nodes(data)
    if not cameras and cameras.fa.flow_style():
        cameras.fa.set_block_style()  # `cameras: []` would otherwise hold every new camera inline
    for replay, node in zip(original.replays, replay_nodes, strict=True):
        # Write the values as the file spells them: relative paths stay relative.
        sensor = CommentedMap([("id", CAPTURE_SENSOR), ("source", node["source"])])
        if replay.sdp is not None:
            sensor["sdp"] = node["sdp"]
        if replay.speed != 1:
            sensor["speed"] = node["speed"]
        camera = CommentedMap([("id", node["id"])])
        if not replay.enabled:
            camera["enabled"] = False
        camera["sensors"] = _flow(CommentedSeq([_flow(sensor)]))
        stream = CommentedMap([("name", EXACT_STREAM), ("sensor", CAPTURE_SENSOR)])
        camera["streams"] = _flow(CommentedSeq([_flow(stream)]))
        cameras.append(camera)

    for scene in data.get("scenes") or []:
        if "replays" not in scene:
            continue
        members = scene["replays"]
        if "cameras" in scene:
            scene["cameras"].extend(members)
        else:
            scene.insert(list(scene).index("replays"), "cameras", members)
        del scene["replays"]
    del data["replays"]

    if capture_port is not None and capture_port != original.captures.port:
        if "captures" in data:
            data["captures"]["port"] = capture_port
        else:
            data.insert(list(data).index("cameras"), "captures", CommentedMap(port=capture_port))


def _reject_network(raw: dict[str, Any], path: Path | None) -> None:
    """Refuse network faults in a version 1 file, which gets no new features."""
    cameras = raw.get("cameras")
    listed = cameras if isinstance(cameras, list) else []
    faulted = [
        str(camera.get("name"))
        for camera in listed
        if isinstance(camera, dict) and "network" in camera
    ]
    if faulted or raw.get("network_copies"):
        raise ConfigError(
            f"{path}: network faults need a version 2 file"
            + (f" (cameras {faulted} set network)" if faulted else "")
            + "; migrate it with `vcam config migrate`, then set network on a stream"
        )


def _reject_sensors(stack: CameraStack, path: Path | None) -> None:
    """Refuse camera settings only version 2 files can carry."""
    shared = [camera.name for camera in stack.cameras if camera.sensor is not None]
    if shared:
        raise ConfigError(
            f"{path}: sensor is not a version 1 camera setting: {shared}; "
            "use a version 2 file to publish several streams from one sensor"
        )
    if stack.capture_max_memory is not None or any(r.host for r in stack.replays):
        raise ConfigError(f"{path}: capture server settings need a version 2 file (captures:)")
    if any(replay.track is not None for replay in stack.replays):
        raise ConfigError(f"{path}: track is a capture sensor field; use a version 2 file")
    protected = [camera.name for camera in stack.cameras if camera.auth is not None]
    if protected:
        raise ConfigError(
            f"{path}: auth is not a version 1 camera setting: {protected}; "
            "use a version 2 file for per-camera credentials, or server.auth for all cameras"
        )
    devices = [camera.name for camera in stack.cameras if camera.is_device]
    if devices:
        raise ConfigError(
            f"{path}: device:// is not a version 1 source: {devices}; "
            "use a version 2 file to publish a camera of the engine's host"
        )


def load_stack(path: Path, *, allow_empty: bool = False) -> CameraStack:
    """Parse a YAML config file into a validated :class:`CameraStack`.

    ``allow_empty`` accepts a stack with no cameras or replays; only the
    control API runtime does that, since it can add cameras later.
    """
    if not path.is_file():
        raise ConfigError(f"config file not found: {path}")
    return parse_stack_text(path.read_text(encoding="utf-8"), path, allow_empty=allow_empty)


def parse_stack_text(text: str, path: Path | None, *, allow_empty: bool = False) -> CameraStack:
    """Resolve sources beside the config, or in the launch directory for an inline stack."""
    try:
        raw = yaml.safe_load(text)
    except yaml.YAMLError as exc:
        raise ConfigError(f"invalid YAML in {path}: {exc}") from exc

    if raw is None:
        raw = {}
    if not isinstance(raw, dict):
        raise ConfigError(f"{path}: top level must be a mapping, got {type(raw).__name__}")

    version = raw.get("version", 1)
    try:
        if version == 2:
            stack = to_v1(StackV2.model_validate(raw))
        elif version == 1:
            _reject_network(raw, path)
            stack = CameraStack.model_validate(
                _normalise_legacy({key: value for key, value in raw.items() if key != "version"})
            )
            _reject_sensors(stack, path)
            nested = [camera.name for camera in stack.cameras if "/" in camera.name]
            if nested:
                raise ConfigError(
                    f"{path}: camera names must be one path segment in a version 1 file: "
                    f"{nested}; use a version 2 file for multi-segment paths"
                )
        else:
            raise ConfigError(f"{path}: unsupported config version {version!r} (use 1 or 2)")
    except ValidationError as exc:
        raise ConfigError(f"{path} is invalid:\n{format_validation_error(exc)}") from exc
    except NotServableError as exc:
        raise ConfigError(f"{path}: {exc}") from exc

    if not allow_empty and not stack.cameras and not stack.replays:
        raise ConfigError(f"{path} declares no cameras or replays")

    return _resolve_sources(stack, path.parent if path is not None else Path.cwd())


def _resolve_sources(stack: CameraStack, base_dir: Path) -> CameraStack:
    """Resolve relative source paths against the config file's directory."""
    for setting in ("tls_cert", "tls_key", "token_file"):
        value = getattr(stack.control, setting)
        if value is not None and not value.is_absolute():
            setattr(stack.control, setting, base_dir.absolute() / value)
    for camera in stack.cameras:
        if isinstance(camera.source, Path) and not camera.source.is_absolute():
            camera.source = (base_dir / camera.source).resolve()
    for replay in stack.replays:
        if not replay.source.is_absolute():
            replay.source = (base_dir / replay.source).resolve()
        if replay.sdp is not None and not replay.sdp.is_absolute():
            replay.sdp = (base_dir / replay.sdp).resolve()
    return stack


def format_validation_error(exc: ValidationError) -> str:
    lines = []
    for error in exc.errors():
        location = ".".join(str(part) for part in error["loc"]) or "<root>"
        message = error["msg"].removeprefix("Value error, ")
        lines.append(f"  - {location}: {message}")
    return "\n".join(lines)


def dump_stack(stack: CameraStack) -> str:
    """Serialise a stack back to YAML, omitting defaults for readability."""
    payload = stack.model_dump(mode="json", exclude_defaults=True, exclude_none=True)
    payload.setdefault("server", {})
    if not payload.get("control"):
        payload.pop("control", None)
    payload["cameras"] = [
        camera.model_dump(mode="json", exclude_defaults=True, exclude_none=True)
        | {"name": camera.name, "source": str(camera.source)}
        for camera in stack.cameras
    ]
    if stack.replays:
        payload["replays"] = [
            replay.model_dump(mode="json", exclude_defaults=True, exclude_none=True)
            | {"name": replay.name, "source": str(replay.source), "port": replay.port}
            for replay in stack.replays
        ]
    else:
        payload.pop("replays", None)
    return yaml.safe_dump(payload, sort_keys=False, default_flow_style=False)


def save_stack(stack: CameraStack, path: Path) -> None:
    """Atomically replace ``path`` with ``stack``, failing if it changed meanwhile."""
    from .config_store import ConfigStore

    store = ConfigStore(path)
    expected = store.read().revision if store.path.exists() else None
    store.commit(dump_stack(stack), expected_revision=expected)


def example_stack(sources: list[Path] | None = None) -> CameraStack:
    """Build a documented starter configuration."""
    if sources:
        cameras = [
            CameraSpec(name=_slugify(source.stem) or f"cam{index + 1}", source=source)
            for index, source in enumerate(sources)
        ]
    else:
        cameras = [
            CameraSpec(name="cam1", source=Path("videos/cam1.mp4")),
            CameraSpec(
                name="cam2",
                source=Path("videos/cam2.mp4"),
                start_offset=12,
                mode="transcode",  # type: ignore[arg-type]
                video={"resolution": "1280x720", "fps": 15, "bitrate": "2M"},  # type: ignore[arg-type]
            ),
        ]
    return CameraStack(cameras=cameras)


def _slugify(value: str) -> str:
    cleaned = "".join(char if char.isalnum() or char in "_-." else "-" for char in value)
    return cleaned.strip("-.") or ""
