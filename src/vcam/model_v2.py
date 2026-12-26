"""Camera model v2: cameras with sensors and streams, scenes and replays.

See ``docs/camera-model.md``. The engine serves a :class:`CameraStack` whose
entries are publishers: :func:`to_v1` turns every v2 stream into one publisher at
the stream's path, and every camera clock or active scene into one sync group.
"""

from __future__ import annotations

import re
from pathlib import Path
from typing import Literal
from urllib.parse import urlsplit

import yaml
from pydantic import (
    BaseModel,
    ByteSize,
    ConfigDict,
    Field,
    StrictInt,
    StrictStr,
    field_validator,
    model_validator,
)
from pydantic_core import PydanticCustomError

from .errors import ConfigError
from .models import (
    CAMERA_NAME_RE,
    PATH_RE,
    AuthSpec,
    CameraSpec,
    CameraStack,
    ControlSpec,
    IngestSpec,
    NetworkCopySpec,
    ReplaySpec,
    SensorFormat,
    ServerSpec,
    SimulationMode,
    SimulationSpec,
    StreamMode,
    Transport,
    VideoSettings,
    render_problems,
)
from .netfaults import NetworkFaults
from .rtp_sender import parse_port_range
from .sources import (
    CAPTURE_SUFFIXES,
    LIVE_READ_TIMEOUT,
    VIDEO_SUFFIXES,
    is_capture_source,
    is_device_source,
    is_input_ref,
    is_live_source,
    parse_input_ref,
    parse_source,
    resolved_path,
    with_credentials,
)

SensorKind = Literal["file", "live", "capture", "device"]
InputKind = Literal["network", "file", "capture"]
# Which part of the engine serves a stream (spec: "Media paths"): ffmpeg into
# MediaMTX, the synchronized publishers of a clock, or the capture server.
MediaPath = Literal["ffmpeg", "clock", "capture"]
MEDIA_PATHS_DOC = "Media paths in docs/camera-model.md"

#: Default port of the capture server, which serves the exact stream of every
#: capture camera (see docs/capture-cameras.md).
DEFAULT_CAPTURE_PORT = 8600
#: ``captures.udp_ports`` when unset: apart from MediaMTX's blocks from 8000.
DEFAULT_CAPTURE_UDP_PORTS = "8700-8799"
#: ``captures.max_memory`` when unset: 2 GB (decimal), as the docs give it.
DEFAULT_CAPTURE_MEMORY = 2_000_000_000
#: An IPv4 address or a host name: the capture server listens on IPv4.
HOST_RE = re.compile(
    r"[A-Za-z0-9]([A-Za-z0-9-]{0,62}[A-Za-z0-9])?(\.[A-Za-z0-9]([A-Za-z0-9-]{0,62}[A-Za-z0-9])?)*"
)


def _check_id(value: str, what: str) -> str:
    if not CAMERA_NAME_RE.fullmatch(value):
        raise ValueError(f"{what} {value!r} must match [A-Za-z0-9][A-Za-z0-9_.-]*")
    return value


def _is_live(source: Path | str) -> bool:
    """A live URL, a saved input, which always names one, or a device of the host."""
    return is_live_source(source) or is_input_ref(source) or is_device_source(source)


def _parse_v2_source(value: Path | str, *, rendition: bool) -> Path | str:
    """A file path, a live URL or an ``input://`` reference.

    A sensor names an input, a stream names one of its renditions.
    """
    if rendition and is_device_source(value):
        raise ValueError("a stream reads a device through its sensor, not as its source")
    if not is_input_ref(value):
        return parse_source(value)
    named = parse_input_ref(str(value))[1] is not None
    if named and not rendition:
        raise ValueError("a sensor names an input as input://<id>; a rendition is a stream source")
    if rendition and not named:
        raise ValueError("a stream names a rendition as input://<id>/<rendition>")
    return value


class SensorSpec(BaseModel):
    """One video input of a camera, with its timeline and image effects."""

    model_config = ConfigDict(extra="forbid")

    id: str
    source: Path | str
    loop: bool = True
    realtime: bool = True
    start_offset: float = Field(default=0.0, ge=0)
    source_timeout: float = Field(default=LIVE_READ_TIMEOUT, gt=0, le=60)
    simulation: SimulationSpec = Field(default_factory=SimulationSpec)
    sdp: Path | None = None
    """Capture sensors: the SDP of a capture recorded without its DESCRIBE."""
    speed: float = Field(default=1.0, gt=0, le=100)
    """Capture sensors: playback rate."""
    track: StrictInt | StrictStr | None = None
    """Capture sensors: the track derived streams decode, by index or recorded control."""
    format: SensorFormat | None = None
    """Device sensors: the format the device is opened with; the engine picks one if unset."""

    @field_validator("id")
    @classmethod
    def _check_id(cls, value: str) -> str:
        return _check_id(value, "sensor id")

    @field_validator("source", mode="before")
    @classmethod
    def _parse_source(cls, value: Path | str) -> Path | str:
        return _parse_v2_source(value, rendition=False)

    @field_validator("sdp")
    @classmethod
    def _expand_sdp(cls, value: Path | None) -> Path | None:
        return Path(value).expanduser() if value is not None else None

    @field_validator("track")
    @classmethod
    def _check_track(cls, value: int | str | None) -> int | str | None:
        if isinstance(value, int) and value < 0:
            raise ValueError("track is an index from 0, or a control such as trackID=1")
        if isinstance(value, str) and (not value or value != value.strip()):
            raise ValueError("track control must be nonempty, without surrounding spaces")
        return value

    @model_validator(mode="after")
    def _check_kind_fields(self) -> SensorSpec:
        if self.format is not None and self.kind != "device":
            raise ValueError(f"sensor {self.id!r}: format is for device:// sources only")
        if self.kind == "device":
            self._check_timeline("a device is live and")
        if self.kind != "capture":
            if self.sdp is not None or self.speed != 1 or self.track is not None:
                raise ValueError(
                    f"sensor {self.id!r}: sdp, speed and track are for capture sources only"
                )
            return self
        self._check_timeline(
            "a capture always loops in real time and",
            # Defaults are accepted, so a client can send back what it read.
            ("source_timeout", self.source_timeout == LIVE_READ_TIMEOUT),
        )
        return self

    def _check_timeline(self, why: str, *extra: tuple[str, bool]) -> None:
        """Refuse timeline fields set away from their defaults."""
        refused = [
            name
            for name, ok in (
                ("loop: false", self.loop),
                ("realtime: false", self.realtime),
                ("start_offset", not self.start_offset),
                *extra,
            )
            if not ok
        ]
        if refused:
            raise ValueError(f"sensor {self.id!r}: {why} cannot set " + ", ".join(refused))

    @property
    def is_live(self) -> bool:
        return _is_live(self.source)

    @property
    def kind(self) -> SensorKind:
        if is_device_source(self.source):
            return "device"
        if _is_live(self.source):
            return "live"
        return "capture" if is_capture_source(self.source) else "file"

    @property
    def has_effects(self) -> bool:
        return (
            self.simulation.mode is not SimulationMode.NORMAL or self.simulation.filters is not None
        )


class StreamNetwork(NetworkFaults):
    """A stream's faulted copy: the faults of its link, and where it is served.

    The copy is served by the engine's own RTSP port (``captures.port``),
    beside the stream, which stays untouched. ``network: {}`` serves a copy
    with no fault yet (docs/camera-model.md, "Network faults").
    """

    path: str | None = Field(
        default=None,
        description=(
            "Where the copy is served on the capture port: the stream's own path when "
            "unset, `<path>-net` for a capture camera's exact stream"
        ),
    )

    @field_validator("path")
    @classmethod
    def _check_path(cls, value: str | None) -> str | None:
        if value is not None and not PATH_RE.fullmatch(value):
            raise ValueError(f"network path {value!r} must be ID segments joined by '/'")
        return value

    @property
    def faults(self) -> NetworkFaults:
        """The faults alone, without where the copy is served."""
        return NetworkFaults.model_validate(self.model_dump(exclude={"path"}))


class StreamSpec(BaseModel):
    """One published rendition of one sensor at one RTSP path."""

    model_config = ConfigDict(extra="forbid")

    name: str
    sensor: str
    path: str | None = None
    source: Path | str | None = None
    mode: StreamMode = StreamMode.AUTO
    video: VideoSettings | None = None
    audio: bool = False
    transport: Transport = Transport.TCP
    network: StreamNetwork | None = Field(
        default=None,
        description="A faulted copy of the stream, on the engine's own RTSP port",
    )

    @field_validator("name")
    @classmethod
    def _check_name(cls, value: str) -> str:
        return _check_id(value, "stream name")

    @field_validator("path")
    @classmethod
    def _check_path(cls, value: str | None) -> str | None:
        if value is not None and not PATH_RE.fullmatch(value):
            raise ValueError(f"stream path {value!r} must be ID segments joined by '/'")
        return value

    @field_validator("source", mode="before")
    @classmethod
    def _parse_source(cls, value: Path | str | None) -> Path | str | None:
        return None if value is None else _parse_v2_source(value, rendition=True)


class CameraV2(BaseModel):
    """A virtual device: identity, RTSP port, sensors and streams."""

    model_config = ConfigDict(extra="forbid")

    id: str
    name: str | None = None
    enabled: bool = True
    port: int | None = Field(default=None, gt=0, le=65535)
    auth: AuthSpec | None = None
    sync_sensors: bool = True
    sensors: list[SensorSpec] = Field(min_length=1)
    streams: list[StreamSpec] = Field(min_length=1)

    @field_validator("id")
    @classmethod
    def _check_id(cls, value: str) -> str:
        return _check_id(value, "camera id")

    @model_validator(mode="after")
    def _check_parts(self) -> CameraV2:
        sensors = [sensor.id for sensor in self.sensors]
        if len(set(sensors)) != len(sensors):
            raise ValueError(f"camera {self.id!r}: sensor ids must be unique")
        names = [stream.name for stream in self.streams]
        if len(set(names)) != len(names):
            raise ValueError(f"camera {self.id!r}: stream names must be unique")
        for stream in self.streams:
            if stream.sensor not in sensors:
                raise ValueError(
                    f"camera {self.id!r}: stream {stream.name!r} uses unknown sensor "
                    f"{stream.sensor!r}"
                )
        paths = [self.stream_path(stream) for stream in self.streams]
        if len(set(paths)) != len(paths):
            raise ValueError(f"camera {self.id!r}: stream paths must be unique")
        # Devices and live URLs are both live: a camera can mix them.
        kinds = {"live" if sensor.kind == "device" else sensor.kind for sensor in self.sensors}
        if len(kinds) > 1:
            if "capture" in kinds:
                raise ValueError(
                    f"camera {self.id!r}: a capture camera's sensors must all be captures"
                )
            raise ValueError(f"camera {self.id!r}: sensors must be all files or all live")
        if self.kind == "capture":
            self._check_capture_streams()
            return self
        for stream in self.streams:
            if self.sensor(stream.sensor).kind == "device":
                self._check_device_stream(stream)
            if stream.source is None:
                continue
            if _is_live(stream.source) != self.is_live:
                kind = "an upstream URL" if self.is_live else "a file"
                raise ValueError(
                    f"camera {self.id!r}: stream {stream.name!r} source must be {kind}, "
                    "like its sensors"
                )
            if not self.is_live and not self.sync_sensors:
                raise ValueError(
                    f"camera {self.id!r}: stream {stream.name!r} is a pre-encoded rendition, "
                    "which needs the camera clock; remove sync_sensors: false"
                )
        if self.is_live:
            for sensor in self.sensors:
                if sensor.start_offset:
                    raise ValueError(
                        f"camera {self.id!r}: start_offset is only supported for file sources"
                    )
        return self

    def _check_device_stream(self, stream: StreamSpec) -> None:
        """A device delivers raw frames: every stream encodes, video only, from the device."""
        refused = [
            name
            for name, used in (
                ("mode: copy", stream.mode is StreamMode.COPY),
                ("source", stream.source is not None),
                ("audio", stream.audio),
            )
            if used
        ]
        if refused:
            raise ValueError(
                f"camera {self.id!r}: stream {stream.name!r} reads device sensor "
                f"{stream.sensor!r}, which is always encoded and video only, and cannot set "
                + ", ".join(refused)
            )

    def _check_capture_streams(self) -> None:
        """A capture sensor has at most one exact stream; the rest are re-encoded."""
        exact: set[str] = set()
        for stream in self.streams:
            where = f"camera {self.id!r}: stream {stream.name!r}"
            sensor = self.sensor(stream.sensor)
            if stream.source is not None:
                raise ValueError(f"{where}: a capture camera's streams cannot set source")
            if stream.mode is StreamMode.COPY and (stream.video is not None or sensor.has_effects):
                raise ValueError(
                    f"{where}: copy is the exact capture, which cannot have video settings "
                    "or effects; use mode transcode"
                )
            if not self.is_exact(stream):
                if sensor.speed != 1:
                    # A derived stream re-encodes in real time from the replay.
                    raise ValueError(
                        f"{where}: re-encoded streams of a capture need speed: 1 on "
                        f"sensor {sensor.id!r}"
                    )
                continue
            if stream.sensor in exact:
                raise ValueError(
                    f"camera {self.id!r}: sensor {stream.sensor!r} has more than one exact "
                    "stream; give the others video settings or mode transcode"
                )
            exact.add(stream.sensor)
            if stream.audio or stream.transport is not Transport.TCP:
                raise ValueError(
                    f"{where}: the exact stream serves the capture's own tracks and "
                    "cannot set audio or transport"
                )
        decoded = {stream.sensor for stream in self.streams if not self.is_exact(stream)}
        for sensor in self.sensors:
            if sensor.track is not None and sensor.id not in decoded:
                raise ValueError(
                    f"camera {self.id!r}: sensor {sensor.id!r} sets track, which picks what "
                    "re-encoded streams decode, and has none; the exact stream serves every track"
                )

    @property
    def display_name(self) -> str:
        return self.name or self.id

    @property
    def kind(self) -> SensorKind:
        return self.sensors[0].kind

    @property
    def is_live(self) -> bool:
        return self.sensors[0].is_live

    def is_exact(self, stream: StreamSpec) -> bool:
        """Whether ``stream`` is its capture sensor's exact replay, not a re-encoding."""
        sensor = self.sensor(stream.sensor)
        return (
            sensor.kind == "capture"
            and stream.mode is not StreamMode.TRANSCODE
            and stream.video is None
            and not sensor.has_effects
        )

    def derived_streams(self) -> list[StreamSpec]:
        """A capture camera's re-encoded streams, published through MediaMTX."""
        if self.kind != "capture":
            return []
        return [stream for stream in self.streams if not self.is_exact(stream)]

    def stream_path(self, stream: StreamSpec) -> str:
        return stream.path or f"{self.id}/{stream.name}"

    def sensor(self, sensor_id: str) -> SensorSpec:
        return next(sensor for sensor in self.sensors if sensor.id == sensor_id)

    @property
    def file_sources(self) -> int:
        """Published file sources: sensors with a copy of their own, plus renditions."""
        if self.kind != "file":
            return 0
        renditions = sum(1 for stream in self.streams if stream.source is not None)
        sensors = {stream.sensor for stream in self.streams if stream.source is None}
        return renditions + len(sensors)

    @property
    def has_own_clock(self) -> bool:
        """Whether the camera aligns its own sources (spec: "Synchronization")."""
        return self.sync_sensors and self.file_sources > 1


class SceneSpec(BaseModel):
    """A shared looping timeline across file cameras and capture replays."""

    model_config = ConfigDict(extra="forbid")

    id: str
    cameras: list[str] = Field(default_factory=list)
    replays: list[str] = Field(default_factory=list)

    @field_validator("id")
    @classmethod
    def _check_id(cls, value: str) -> str:
        return _check_id(value, "scene id")


class ReplayV2(BaseModel):
    """A capture replayed byte for byte on its own listener."""

    model_config = ConfigDict(extra="forbid")

    id: str
    path: str | None = None
    source: Path
    port: int = Field(gt=0, le=65535)
    enabled: bool = True
    loop: bool = True
    speed: float = Field(default=1.0, gt=0, le=100)
    rewrite_on_loop: bool = True
    sdp: Path | None = None

    @field_validator("id")
    @classmethod
    def _check_id(cls, value: str) -> str:
        return _check_id(value, "replay id")

    @field_validator("path")
    @classmethod
    def _check_path(cls, value: str | None) -> str | None:
        if value is not None and not PATH_RE.fullmatch(value):
            raise ValueError(f"replay path {value!r} must be ID segments joined by '/'")
        return value

    @property
    def effective_path(self) -> str:
        return self.path or self.id


def _input_url(value: str) -> str:
    """A live URL of a saved input: its credentials are stored apart, in ``auth``."""
    if not is_live_source(parse_source(value)):
        raise ValueError("an input URL must start with rtsp:// or udp://")
    parsed = urlsplit(value)
    if parsed.username is not None or parsed.password is not None:
        raise ValueError("write the username and password in auth, not in the URL")
    return value


def _input_path(value: object) -> Path:
    """The file of a saved input: any path a sensor source accepts, told by its extension."""
    if not isinstance(value, (Path, str)) or "://" in str(value):
        raise ValueError("an input path names a file; write a network camera as url")
    path = parse_source(value)
    if not isinstance(path, Path) or path.suffix.lower() not in VIDEO_SUFFIXES | CAPTURE_SUFFIXES:
        raise ValueError(
            "an input path must name a video file or a capture, by its extension "
            f"({', '.join(sorted(VIDEO_SUFFIXES | CAPTURE_SUFFIXES))})"
        )
    return path


_NO_CONTROL = r"^[^\x00-\x1f\x7f]+$"


class InputAuth(BaseModel):
    """What a network camera asks of its readers. Never returned by the API."""

    model_config = ConfigDict(extra="forbid")

    username: str = Field(min_length=1, max_length=128, pattern=_NO_CONTROL)
    password: str = Field(min_length=1, max_length=256, pattern=_NO_CONTROL)


class RenditionSpec(BaseModel):
    """Another stream of the same device, such as its sub stream."""

    model_config = ConfigDict(extra="forbid")

    name: str
    url: str

    @field_validator("name")
    @classmethod
    def _check_name(cls, value: str) -> str:
        return _check_id(value, "rendition name")

    @field_validator("url")
    @classmethod
    def _check_url(cls, value: str) -> str:
        return _input_url(value)


class OnvifRef(BaseModel):
    """Where the device was found, kept for display and for a later lookup."""

    model_config = ConfigDict(extra="forbid")

    service: str = Field(max_length=2048, pattern=r"^https?://[^\s]+$")
    uuid: str | None = Field(default=None, max_length=128, pattern=r"^[A-Za-z0-9:._-]+$")


class InputSpec(BaseModel):
    """An input the engine knows by name (docs/input-catalog.md).

    A network camera has a ``url``: a sensor reads it as ``input://<id>``, and
    a stream reads one of its renditions as ``input://<id>/<name>``. A video
    file or a capture has a ``path`` instead, and a sensor plays it by that
    path, as it plays any file.
    """

    model_config = ConfigDict(extra="forbid")

    id: str
    name: str | None = Field(default=None, min_length=1, max_length=128)
    url: str | None = None
    path: Path | None = None
    auth: InputAuth | None = None
    renditions: list[RenditionSpec] = Field(default_factory=list, max_length=16)
    onvif: OnvifRef | None = None

    @field_validator("id")
    @classmethod
    def _check_id(cls, value: str) -> str:
        return _check_id(value, "input id")

    @field_validator("url")
    @classmethod
    def _check_url(cls, value: str | None) -> str | None:
        return None if value is None else _input_url(value)

    @field_validator("path", mode="before")
    @classmethod
    def _check_path(cls, value: object) -> Path | None:
        return None if value is None else _input_path(value)

    @model_validator(mode="after")
    def _check_parts(self) -> InputSpec:
        if (self.url is None) == (self.path is None):
            raise ValueError(
                f"input {self.id!r}: give either url, for a network camera, or path, for a file"
            )
        if self.url is None:
            refused = [
                name
                for name, value in (
                    ("auth", self.auth),
                    ("renditions", self.renditions),
                    ("onvif", self.onvif),
                )
                if value
            ]
            if refused:
                raise ValueError(f"input {self.id!r}: a file input cannot set {', '.join(refused)}")
            return self
        names = [rendition.name for rendition in self.renditions]
        if len(set(names)) != len(names):
            raise ValueError(f"input {self.id!r}: rendition names must be unique")
        if self.auth is not None and not self.url.startswith("rtsp://"):
            raise ValueError(f"input {self.id!r}: auth is for an rtsp:// URL")
        return self

    @property
    def display_name(self) -> str:
        return self.name or self.id

    @property
    def kind(self) -> InputKind:
        """``network`` for a URL; for a path, ``capture`` or ``file`` by its extension."""
        if self.path is None:
            return "network"
        return "capture" if is_capture_source(self.path) else "file"

    def url_of(self, rendition: str | None) -> str | None:
        """The URL of the input, or of one of its renditions; ``None`` when unknown."""
        if rendition is None:
            return self.url
        return next((item.url for item in self.renditions if item.name == rendition), None)

    def play_url(self, rendition: str | None) -> str | None:
        """As :meth:`url_of`, with the credentials FFmpeg needs to read it."""
        url = self.url_of(rendition)
        if url is None or self.auth is None or not url.startswith("rtsp://"):
            return url
        return with_credentials(url, self.auth.username, self.auth.password)


class DevicesSpec(BaseModel):
    """Cameras attached to the engine's host (docs/device-cameras.md)."""

    model_config = ConfigDict(extra="forbid")

    enabled: bool = False
    """Off by default: a device camera puts what a room's camera sees on the network."""


class CapturesSpec(BaseModel):
    """The capture server, which serves every capture camera's exact stream."""

    model_config = ConfigDict(extra="forbid")

    port: int = Field(default=DEFAULT_CAPTURE_PORT, gt=0, le=65535)
    host: str | None = Field(
        default=None,
        description="Listen address, `server.host` when unset; loopback is always served too",
    )

    @field_validator("host")
    @classmethod
    def _check_host(cls, value: str | None) -> str | None:
        if value is not None and (":" in value or not HOST_RE.fullmatch(value)):
            raise ValueError("captures.host must be an IPv4 address or a host name")
        return value

    max_memory: ByteSize = Field(
        default=ByteSize(DEFAULT_CAPTURE_MEMORY),
        gt=0,
        description="Cap on the parsed captures the capture server holds, such as 2GB or 512MiB",
    )
    udp_ports: str = Field(
        default=DEFAULT_CAPTURE_UDP_PORTS,
        description=(
            "UDP ports the capture server gives readers that ask for UDP, FIRST-LAST, "
            "so a container or a firewall can open them; two per track and reader"
        ),
    )

    @field_validator("udp_ports")
    @classmethod
    def _check_udp_ports(cls, value: str) -> str:
        low, high = parse_port_range(value)
        return f"{low}-{high}"


class StackV2(BaseModel):
    """A ``version: 2`` configuration document."""

    model_config = ConfigDict(extra="forbid")

    version: Literal[2]
    server: ServerSpec = Field(default_factory=ServerSpec)
    ingest: IngestSpec | None = None
    control: ControlSpec = Field(default_factory=ControlSpec)
    captures: CapturesSpec = Field(default_factory=CapturesSpec)
    devices: DevicesSpec = Field(default_factory=DevicesSpec)
    inputs: list[InputSpec] = Field(default_factory=list)
    cameras: list[CameraV2] = Field(default_factory=list)
    scenes: list[SceneSpec] = Field(default_factory=list)
    replays: list[ReplayV2] = Field(default_factory=list)

    @model_validator(mode="after")
    def _check_references(self) -> StackV2:
        ids = [
            *(camera.id for camera in self.cameras),
            *(scene.id for scene in self.scenes),
            *(replay.id for replay in self.replays),
        ]
        duplicates = sorted({value for value in ids if ids.count(value) > 1})
        if duplicates:
            raise ValueError(f"camera, scene and replay ids must be unique: {duplicates}")

        self._check_inputs()
        self._check_devices()

        seen: set[tuple[int, str]] = set()
        for camera in self.cameras:
            for stream in camera.streams:
                key = (self.stream_port(camera, stream), camera.stream_path(stream))
                if key in seen:
                    raise ValueError(f"duplicate stream path: rtsp://...:{key[0]}/{key[1]}")
                seen.add(key)
        for camera in self.cameras:
            for stream in camera.streams:
                if stream.network is None:
                    continue
                key = (self.captures.port, self.network_path(camera, stream))
                if key in seen:
                    raise ValueError(
                        f"camera {camera.id!r}: stream {stream.name!r}: the path of its network "
                        f"copy, rtsp://...:{key[0]}/{key[1]}, is already used; set network.path"
                    )
                seen.add(key)
        self._check_capture_port()

        cameras = {camera.id: camera for camera in self.cameras}
        replays = {replay.id: replay for replay in self.replays}
        member_of: dict[str, str] = {}
        for scene in self.scenes:
            for member in [*scene.cameras, *scene.replays]:
                if member in member_of:
                    raise ValueError(
                        f"{member!r} is in scenes {member_of[member]!r} and {scene.id!r}; "
                        "a camera or replay belongs to at most one scene"
                    )
                member_of[member] = scene.id
            for camera_id in scene.cameras:
                member_camera = cameras.get(camera_id)
                if member_camera is None:
                    raise ValueError(f"scene {scene.id!r}: unknown camera {camera_id!r}")
                if member_camera.is_live:
                    raise ValueError(
                        f"scene {scene.id!r}: live camera {camera_id!r} cannot join a scene"
                    )
                if member_camera.derived_streams():
                    raise ValueError(
                        f"scene {scene.id!r}: capture camera {camera_id!r} has re-encoded "
                        "streams, which cannot join a scene yet; keep only its exact stream"
                    )
                if any(sensor.speed != 1 for sensor in member_camera.sensors):
                    raise ValueError(
                        f"scene {scene.id!r}: capture camera {camera_id!r} must keep speed: 1"
                    )
                if not member_camera.sync_sensors:
                    raise ValueError(
                        f"scene {scene.id!r}: camera {camera_id!r} sets sync_sensors: false"
                    )
            for replay_id in scene.replays:
                replay = replays.get(replay_id)
                if replay is None:
                    raise ValueError(f"scene {scene.id!r}: unknown replay {replay_id!r}")
                if not (replay.loop and replay.speed == 1 and replay.rewrite_on_loop):
                    raise ValueError(
                        f"scene {scene.id!r}: replay {replay_id!r} must keep loop: true, "
                        "speed: 1 and rewrite_on_loop: true"
                    )

        clocked: dict[str, str] = {}
        for camera in self.cameras:
            if not self.follows_clock_rules(camera):
                continue
            for stream in camera.streams:
                problems = _clock_problems(camera, stream)
                if problems:
                    where = (
                        f"is in scene {member_of[camera.id]!r}, whose clock"
                        if camera.id in member_of
                        else "is on a clock, which"
                    )
                    raise ValueError(
                        f"camera {camera.id!r}: stream {stream.name!r} {where} "
                        f"cannot use {'; '.join(problems)}"
                        + (
                            ""
                            if camera.id in member_of
                            else "; set sync_sensors: false to run its sensors without a clock"
                        )
                        + f" (see {MEDIA_PATHS_DOC})"
                    )
                # The engine keys synchronized publishers by path across ports.
                path = camera.stream_path(stream)
                if clocked.get(path, camera.id) != camera.id:
                    raise ValueError(
                        f"stream path {path!r} is used by cameras {clocked[path]!r} and "
                        f"{camera.id!r}; streams on a clock need paths unique across ports"
                    )
                clocked[path] = camera.id
        return self

    def _check_inputs(self) -> None:
        ids = [item.id for item in self.inputs]
        duplicates = sorted({value for value in ids if ids.count(value) > 1})
        if duplicates:
            raise ValueError(f"input ids must be unique: {duplicates}")
        paths = [item.path for item in self.inputs if item.path is not None]
        repeated = sorted({str(path) for path in paths if paths.count(path) > 1})
        if repeated:
            raise ValueError(f"input paths must be unique: {repeated}")
        for camera in self.cameras:
            sources: list[tuple[str, Path | str | None]] = [
                (f"sensor {s.id!r}", s.source) for s in camera.sensors
            ]
            sources += [(f"stream {s.name!r}", s.source) for s in camera.streams]
            for where, source in sources:
                if not is_input_ref(source):
                    continue
                input_id, rendition = parse_input_ref(str(source))
                found = self.input(input_id)
                if found is None:
                    raise PydanticCustomError(
                        "input_not_found",
                        "camera {camera}: {where} names unknown input {input}",
                        {"camera": repr(camera.id), "where": where, "input": repr(input_id)},
                    )
                if found.path is not None:
                    raise PydanticCustomError(
                        "input_is_file",
                        "camera {camera}: {where} names input {input}, which is a file; "
                        "a file input is played by its path, as source: {path}",
                        {
                            "camera": repr(camera.id),
                            "where": where,
                            "input": repr(input_id),
                            "path": str(found.path),
                        },
                    )
                if found.url_of(rendition) is None:
                    raise PydanticCustomError(
                        "input_not_found",
                        "camera {camera}: {where} names unknown rendition {rendition} "
                        "of input {input}",
                        {
                            "camera": repr(camera.id),
                            "where": where,
                            "input": repr(input_id),
                            "rendition": repr(rendition),
                        },
                    )

    def _check_devices(self) -> None:
        """Devices are off unless turned on, and one sensor reads a device."""
        used: dict[str, str] = {}
        for camera in self.cameras:
            for sensor in camera.sensors:
                if sensor.kind != "device":
                    continue
                where = f"camera {camera.id!r}: sensor {sensor.id!r}"
                if not self.devices.enabled:
                    raise PydanticCustomError(
                        "devices_disabled",
                        "{where} reads a device of the engine's host, and devices are off; "
                        "turn them on with devices.enabled: true",
                        {"where": where},
                    )
                source = str(sensor.source)
                if source in used:
                    raise PydanticCustomError(
                        "device_in_use",
                        "{where} reads {source}, which {other} already reads; "
                        "a device has one sensor",
                        {"where": where, "source": source, "other": used[source]},
                    )
                used[source] = where

    def device_users(self) -> dict[str, list[dict[str, str]]]:
        """The sensors that read each ``device://`` source, as written."""
        users: dict[str, list[dict[str, str]]] = {}
        for camera in self.cameras:
            for sensor in camera.sensors:
                if sensor.kind == "device":
                    users.setdefault(str(sensor.source), []).append(
                        {"camera": camera.id, "sensor": sensor.id}
                    )
        return users

    def input(self, input_id: str) -> InputSpec | None:
        return next((item for item in self.inputs if item.id == input_id), None)

    def input_of(self, source: Path | str | None) -> InputSpec | None:
        """The saved input a source references, if it references one."""
        if source is None or not is_input_ref(source):
            return None
        return self.input(parse_input_ref(str(source))[0])

    def resolve(self, source: Path | str) -> Path | str:
        """What the engine reads for ``source``: a reference becomes its URL, with credentials."""
        found = self.input_of(source)
        if found is None:
            return source
        return found.play_url(parse_input_ref(str(source))[1]) or source

    def input_users(self, input_id: str) -> list[dict[str, str]]:
        """The sensors that read an input, directly or through a rendition of a stream."""
        users: list[dict[str, str]] = []
        for camera in self.cameras:
            sources: list[tuple[str, Path | str | None]] = [
                (s.id, s.source) for s in camera.sensors
            ]
            sources += [(s.sensor, s.source) for s in camera.streams]
            for sensor_id, source in sources:
                found = self.input_of(source)
                user = {"camera": camera.id, "sensor": sensor_id}
                if found is not None and found.id == input_id and user not in users:
                    users.append(user)
        return users

    def file_users(self, base_dir: Path) -> dict[Path, list[dict[str, str]]]:
        """The sensors that play each file, as their source or as a stream's rendition.

        Keyed by the file as :func:`~vcam.sources.resolved_path` names it,
        which is how a file input is matched to the cameras that play it.
        """
        users: dict[Path, list[dict[str, str]]] = {}
        for camera in self.cameras:
            sources: list[tuple[str, Path | str | None]] = [
                (s.id, s.source) for s in camera.sensors
            ]
            sources += [(s.sensor, s.source) for s in camera.streams]
            for sensor_id, source in sources:
                if not isinstance(source, Path):
                    continue
                found = users.setdefault(resolved_path(source, base_dir), [])
                user = {"camera": camera.id, "sensor": sensor_id}
                if user not in found:
                    found.append(user)
        return users

    def effective_port(self, camera: CameraV2) -> int:
        return camera.port or self.server.rtsp_port

    def stream_port(self, camera: CameraV2, stream: StreamSpec) -> int:
        """Where ``stream`` is served: exact streams on the capture port."""
        return self.captures.port if camera.is_exact(stream) else self.effective_port(camera)

    @property
    def has_network(self) -> bool:
        """Whether any stream has a faulted copy, which the capture server serves."""
        return any(
            stream.network is not None for camera in self.cameras for stream in camera.streams
        )

    def network_path(self, camera: CameraV2, stream: StreamSpec) -> str:
        """Where ``stream``'s faulted copy is served on the capture port.

        Its own path, which is free there, unless it is an exact stream,
        which is already served on that port: then ``<path>-net``.
        """
        if stream.network is not None and stream.network.path is not None:
            return stream.network.path
        path = camera.stream_path(stream)
        return f"{path}-net" if camera.is_exact(stream) else path

    def ports_in_use(self) -> dict[int, str]:
        """The RTSP and API ports the document takes, other than the capture port, by owner."""
        taken = {
            self.server.rtsp_port: "server.rtsp_port",
            self.server.api_port: "server.api_port",
            **{self.effective_port(c): f"camera {c.id!r}" for c in self.cameras},
            **{r.port: f"replay {r.id!r}" for r in self.replays},
        }
        if self.ingest is not None:
            taken[self.ingest.rtsp_port] = "ingest.rtsp_port"
        return taken

    def _check_capture_port(self) -> None:
        if not any(camera.kind == "capture" for camera in self.cameras) and not self.has_network:
            return
        port = self.captures.port
        taken = self.ports_in_use()
        if port in taken:
            raise ValueError(
                f"captures.port {port} is already used by {taken[port]}; "
                "give the capture server another port"
            )

    def scene_of(self, member: str) -> SceneSpec | None:
        return next(
            (scene for scene in self.scenes if member in (*scene.cameras, *scene.replays)),
            None,
        )

    def enabled_members(self, scene: SceneSpec) -> int:
        enabled = {camera.id for camera in self.cameras if camera.enabled}
        enabled |= {replay.id for replay in self.replays if replay.enabled}
        return len(enabled.intersection([*scene.cameras, *scene.replays]))

    def is_active(self, scene: SceneSpec) -> bool:
        """A scene runs its clock with two or more enabled members; else it is dormant."""
        return self.enabled_members(scene) >= 2

    def clock_of(self, camera: CameraV2) -> Literal["scene", "camera", "none"]:
        scene = self.scene_of(camera.id)
        if scene is not None and self.is_active(scene):
            return "scene"
        return "camera" if camera.has_own_clock else "none"

    def follows_clock_rules(self, camera: CameraV2) -> bool:
        """Whether admission holds ``camera`` to the rules of a clock.

        A camera with its own clock, and every member of a scene, dormant or
        not: a dormant member joins the clock as soon as the scene has two
        enabled members. It may still be served by ffmpeg meanwhile, which
        :meth:`media_path` reports.
        """
        return camera.has_own_clock or self.scene_of(camera.id) is not None

    def media_path(self, camera: CameraV2, stream: StreamSpec) -> MediaPath:
        """The media path that serves ``stream``, which decides what it supports.

        A capture camera's exact stream is the capture server's; any other
        stream is published into MediaMTX, by the clock's synchronized
        publishers when its camera has a clock and by ffmpeg otherwise.
        """
        if camera.is_exact(stream):
            return "capture"
        return "ffmpeg" if self.clock_of(camera) == "none" else "clock"

    def published_with(self, camera: CameraV2, stream: StreamSpec) -> list[StreamSpec]:
        """The streams that stop when ``stream`` does, itself included (see :func:`to_v1`).

        A capture's re-encoded streams read its exact one. Otherwise each
        stream has a publisher of its own on a clock, or with a source of its
        own, and the streams of one sensor share one.
        """
        siblings = [other for other in camera.streams if other.sensor == stream.sensor]
        if camera.kind == "capture":
            if camera.is_exact(stream):
                return siblings
            return [other for other in siblings if not camera.is_exact(other)]
        if stream.source is not None or self.clock_of(camera) != "none":
            return [stream]
        return [other for other in siblings if other.source is None]


def _clock_problems(camera: CameraV2, stream: StreamSpec) -> list[str]:
    """Settings a stream on a clock cannot use (spec: admission rules)."""
    sensor = camera.sensor(stream.sensor)
    problems = []
    problems += render_problems(stream.video or VideoSettings(), sensor.simulation)
    if stream.audio:
        problems.append("audio")
    if stream.transport is not Transport.TCP:
        problems.append(f"transport {stream.transport.value}")
    if not sensor.loop:
        problems.append(f"sensor {sensor.id!r} loop: false")
    if not sensor.realtime:
        problems.append(f"sensor {sensor.id!r} realtime: false")
    if sensor.start_offset:
        problems.append(f"sensor {sensor.id!r} start_offset")
    return problems


# ---------------------------------------------------------------------------
# v1 -> v2
# ---------------------------------------------------------------------------


def _allocate(preferred: str, fallback: str, taken: set[str]) -> str:
    """Return ``preferred`` if free, else ``fallback``, else ``fallback-2``, ``-3``…"""
    for candidate in (preferred, fallback):
        if candidate not in taken:
            taken.add(candidate)
            return candidate
    index = 2
    while f"{fallback}-{index}" in taken:
        index += 1
    taken.add(f"{fallback}-{index}")
    return f"{fallback}-{index}"


def migrate_v1(stack: CameraStack) -> StackV2:
    """Convert a v1 stack losslessly, keeping every RTSP URL.

    IDs are allocated over scenes first, then cameras in file order, then
    replays. A scene keeps its group's name, which the served stack uses;
    cameras and replays keep their URLs through explicit paths, so they are
    the ones that move to a fallback ID on a clash.
    """
    taken: set[str] = set()
    group_names = [
        *(c.sync_group for c in stack.cameras if c.sync_group is not None),
        *(r.sync_group for r in stack.replays if r.sync_group is not None),
    ]
    scene_ids = {
        name: _allocate(name, f"{name}-scene", taken) for name in dict.fromkeys(group_names)
    }
    cameras: list[CameraV2] = []
    camera_ids: list[str] = []
    for camera in stack.cameras:
        port = stack.effective_port(camera)
        camera_id = _allocate(camera.name, f"{camera.name}-{port}", taken)
        camera_ids.append(camera_id)
        cameras.append(
            CameraV2(
                id=camera_id,
                enabled=camera.enabled,
                port=camera.port,
                sensors=[
                    SensorSpec(
                        id="main",
                        source=camera.source,
                        loop=camera.loop,
                        realtime=camera.realtime,
                        start_offset=camera.start_offset,
                        source_timeout=camera.source_timeout,
                        simulation=camera.simulation,
                    )
                ],
                streams=[
                    StreamSpec(
                        name="main",
                        sensor="main",
                        path=camera.name,
                        mode=camera.mode,
                        video=None if camera.video == VideoSettings() else camera.video,
                        audio=camera.audio,
                        transport=camera.transport,
                    )
                ],
            )
        )

    replays = [
        ReplayV2(
            id=_allocate(replay.name, f"{replay.name}-{replay.port}", taken),
            path=replay.name,
            source=replay.source,
            port=replay.port,
            enabled=replay.enabled,
            loop=replay.loop,
            speed=replay.speed,
            rewrite_on_loop=replay.rewrite_on_loop,
            sdp=replay.sdp,
        )
        for replay in stack.replays
    ]

    groups: dict[str, tuple[list[str], list[str]]] = {}
    for camera, camera_id in zip(stack.cameras, camera_ids, strict=True):
        if camera.sync_group is not None:
            groups.setdefault(camera.sync_group, ([], []))[0].append(camera_id)
    for spec, replay in zip(stack.replays, replays, strict=True):
        if spec.sync_group is not None:
            groups.setdefault(spec.sync_group, ([], []))[1].append(replay.id)
    scenes = [
        SceneSpec(
            id=scene_ids[name],
            cameras=member_cameras,
            replays=member_replays,
        )
        for name, (member_cameras, member_replays) in groups.items()
    ]

    return StackV2(
        version=2,
        server=stack.server,
        ingest=stack.ingest,
        control=stack.control,
        cameras=cameras,
        scenes=scenes,
        replays=replays,
    )


# ---------------------------------------------------------------------------
# v2 -> runtime stack
# ---------------------------------------------------------------------------


class NotServableError(ConfigError):
    """A valid v2 document uses features this engine does not offer yet."""


def _unservable(stack: StackV2) -> list[str]:
    problems: list[str] = []
    for replay in stack.replays:
        if not CAMERA_NAME_RE.fullmatch(replay.effective_path):
            problems.append(f"replay {replay.id!r}: multi-segment path {replay.effective_path!r}")
    return problems


def _scene_group(stack: StackV2, member: str) -> str | None:
    """The scene clock ``member`` plays on, or ``None`` when it plays alone.

    v1 rejects a group with exactly one enabled member; v2 keeps that scene
    dormant. A group with no enabled member is valid in v1 and kept, so
    migration round-trips.
    """
    scene = stack.scene_of(member)
    if scene is not None and stack.enabled_members(scene) != 1:
        return scene.id
    return None


def _sync_group(stack: StackV2, camera: CameraV2) -> str | None:
    group = _scene_group(stack, camera.id)
    if group is not None:
        return group
    return camera.id if camera.has_own_clock else None


def to_v1(stack: StackV2) -> CameraStack:
    """Build the stack the engine serves: one entry per stream.

    Each stream publishes at its path; a camera clock or an active scene is one
    sync group, named after the camera or scene. Outside a clock, the streams
    of one sensor name it as ``sensor`` (``camera/sensor``) and share one ffmpeg
    that reads the source once. The result is a valid v1 document only for
    single-stream cameras with one-segment paths.
    """
    problems = _unservable(stack)
    if problems:
        raise NotServableError(
            "this engine cannot serve yet:\n" + "\n".join(f"  - {p}" for p in problems)
        )
    cameras: list[CameraSpec] = []
    captures: list[ReplaySpec] = []
    copies = [copy for camera in stack.cameras for copy in network_copies(stack, camera)]
    for camera in stack.cameras:
        if camera.kind == "capture":
            programs, derived = _capture_camera(stack, camera)
            captures += programs
            cameras += derived
            continue
        group = _sync_group(stack, camera)
        readers: dict[str, int] = {}
        for stream in camera.streams:
            if stream.source is None:
                readers[stream.sensor] = readers.get(stream.sensor, 0) + 1
        for stream in camera.streams:
            sensor = camera.sensor(stream.sensor)
            shared = group is None and stream.source is None and readers[stream.sensor] > 1
            device = sensor.kind == "device"
            cameras.append(
                CameraSpec(
                    name=camera.stream_path(stream),
                    source=stack.resolve(
                        stream.source if stream.source is not None else sensor.source
                    ),
                    source_timeout=sensor.source_timeout,
                    enabled=camera.enabled,
                    loop=sensor.loop,
                    realtime=sensor.realtime,
                    mode=_runtime_mode(stream, device=device, clocked=group is not None),
                    start_offset=sensor.start_offset,
                    transport=stream.transport,
                    audio=stream.audio,
                    port=camera.port,
                    video=(
                        _device_video(stream.video) if device else stream.video or VideoSettings()
                    ),
                    simulation=sensor.simulation,
                    sync_group=group,
                    sensor=f"{camera.id}/{sensor.id}" if shared else None,
                    auth=camera.auth,
                    device_format=sensor.format if device else None,
                )
            )
    replays = [
        ReplaySpec(
            name=replay.effective_path,
            source=replay.source,
            port=replay.port,
            enabled=replay.enabled,
            loop=replay.loop,
            speed=replay.speed,
            rewrite_on_loop=replay.rewrite_on_loop,
            sdp=replay.sdp,
            sync_group=_scene_group(stack, replay.id),
        )
        for replay in stack.replays
    ]
    return CameraStack(
        server=stack.server,
        ingest=stack.ingest,
        control=stack.control,
        cameras=cameras,
        replays=[*replays, *captures],
        network_copies=copies,
        capture_max_memory=int(stack.captures.max_memory) if captures else None,
    )


def network_copies(stack: StackV2, camera: CameraV2) -> list[NetworkCopySpec]:
    """The faulted copy of each of ``camera``'s streams with a ``network`` block.

    An exact stream's copy is a route of the capture program that plays it;
    any other stream's is a relay of its MediaMTX path, read where MediaMTX
    listens (loopback when it listens on every interface) with the
    credentials its readers need.
    """
    host = stack.server.host
    host = "127.0.0.1" if host in ("0.0.0.0", "::", "") else host
    if ":" in host:
        host = f"[{host}]"
    copies: list[NetworkCopySpec] = []
    for stream in camera.streams:
        if stream.network is None:
            continue
        exact = camera.is_exact(stream)
        path = camera.stream_path(stream)
        copies.append(
            NetworkCopySpec(
                name=f"{camera.id}/{stream.name}@network",
                port=stack.captures.port,
                path=stack.network_path(camera, stream),
                faults=stream.network.faults,
                enabled=camera.enabled,
                auth=camera.auth,
                host=stack.captures.host,
                udp_ports=stack.captures.udp_ports,
                program=f"{camera.id}/{stream.sensor}" if exact else None,
                upstream=None if exact else f"rtsp://{host}:{stack.effective_port(camera)}/{path}",
            )
        )
    return copies


def _runtime_mode(stream: StreamSpec, *, device: bool, clocked: bool) -> StreamMode:
    """The mode a stream runs with: ``video`` settings ask for a re-encode.

    A device delivers raw frames, so its streams always encode. Without a
    clock, ``auto`` with ``video`` settings transcodes, as on the other media
    paths, instead of copying the source and dropping the settings. A clock
    already renders any stream with ``video`` settings, so its mode stays.
    """
    if device:
        return StreamMode.TRANSCODE
    asks = stream.video is not None and stream.video != VideoSettings()
    if not clocked and stream.mode is StreamMode.AUTO and asks:
        return StreamMode.TRANSCODE
    return stream.mode


def _device_video(video: VideoSettings | None) -> VideoSettings:
    """A device stream's settings: ``encoder: auto`` unless it names one.

    The bitrate and keyframe defaults depend on the format the device opens
    with, which is known only when the sensor starts (:func:`vcam.devices.stream_video`).
    """
    video = video or VideoSettings()
    return video if video.encoder is not None else video.model_copy(update={"encoder": "auto"})


def _capture_camera(stack: StackV2, camera: CameraV2) -> tuple[list[ReplaySpec], list[CameraSpec]]:
    """One capture-server program per sensor, and one relay per derived stream.

    A program serves its sensor's exact stream, if it has one, and a loopback
    path its derived streams read; those publish through MediaMTX like any
    relay, the streams of one sensor from one ffmpeg.
    """
    port = stack.captures.port
    programs: list[ReplaySpec] = []
    relays: list[CameraSpec] = []
    for sensor in camera.sensors:
        streams = [stream for stream in camera.streams if stream.sensor == sensor.id]
        if not streams:
            continue
        exact = next((stream for stream in streams if camera.is_exact(stream)), None)
        derived = [stream for stream in streams if stream is not exact]
        program = ReplaySpec(
            name=f"{camera.id}/{sensor.id}",
            capture=True,
            source=Path(sensor.source),
            sdp=sensor.sdp,
            port=port,
            enabled=camera.enabled,
            speed=sensor.speed,
            path=camera.stream_path(exact) if exact is not None else None,
            internal=bool(derived),
            track=sensor.track if derived else None,
            auth=camera.auth,
            host=stack.captures.host,
            udp_ports=stack.captures.udp_ports,
            sync_group=_scene_group(stack, camera.id),
        )
        programs.append(program)
        upstream = f"rtsp://127.0.0.1:{port}/{program.internal_path}"
        for stream in derived:
            relays.append(
                CameraSpec(
                    name=camera.stream_path(stream),
                    source=upstream,
                    enabled=camera.enabled,
                    mode=StreamMode.TRANSCODE,
                    port=camera.port,
                    video=stream.video or VideoSettings(),
                    simulation=sensor.simulation,
                    sensor=f"{camera.id}/{sensor.id}" if len(derived) > 1 else None,
                    auth=camera.auth,
                )
            )
    return programs, relays


def dump_v2(stack: StackV2) -> str:
    """Serialise a v2 stack to YAML, omitting defaults for readability."""
    payload = stack.model_dump(mode="json", exclude_defaults=True, exclude_none=True)
    payload = {"version": 2, **payload}
    for key in ("server", "control", "captures", "devices", "inputs", "scenes", "replays"):
        if not payload.get(key):
            payload.pop(key, None)
    payload.setdefault("cameras", [])
    return yaml.safe_dump(payload, sort_keys=False, default_flow_style=False)
