"""Configuration models for virtual RTSP cameras."""

from __future__ import annotations

import ipaddress
import re
from enum import Enum
from pathlib import Path, PurePosixPath
from urllib.parse import quote, urlsplit

from pydantic import (
    BaseModel,
    ConfigDict,
    Field,
    StrictInt,
    StrictStr,
    field_validator,
    model_validator,
)

from .netfaults import NetworkFaults
from .rtp_sender import parse_port_range
from .sources import LIVE_READ_TIMEOUT, is_device_source, is_live_source, parse_source

CAMERA_NAME_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9_.-]*$")
#: One or more name segments joined by ``/``: an RTSP path a camera publishes at.
PATH_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9_.-]*(/[A-Za-z0-9][A-Za-z0-9_.-]*)*$")
RESOLUTION_RE = re.compile(r"^(\d+)x(\d+)$")
BITRATE_RE = re.compile(r"^\d+(\.\d+)?[kKmM]?$")
#: MediaMTX only accepts this character set in plain credentials.
CREDENTIAL_RE = re.compile(r"^[a-zA-Z0-9!$()*+.;<=>\[\]^_\-{}@#&]+$")
CREDENTIAL_CHARS = "a-z A-Z 0-9 ! $ ( ) * + . ; < = > [ ] ^ _ - { } @ # &"


class StreamMode(str, Enum):
    """How the source video is turned into an RTSP stream."""

    AUTO = "auto"
    COPY = "copy"
    TRANSCODE = "transcode"


class Transport(str, Enum):
    TCP = "tcp"
    UDP = "udp"


class VideoCodec(str, Enum):
    H264 = "h264"
    H265 = "h265"


class SimulationMode(str, Enum):
    """Camera fault to simulate on top of the normal feed.

    ``normal`` leaves the feed untouched. Every other mode but ``flaky`` is
    expressed inside the publisher's ffmpeg filter graph; ``flaky`` is the one
    fault that needs the stream itself to go away, so the supervisor drives it.
    """

    NORMAL = "normal"
    NOISE = "noise"
    DEGRADED = "degraded"
    FROZEN = "frozen"
    BLACKOUT = "blackout"
    FLAKY = "flaky"
    STUTTER = "stutter"


#: Modes whose behaviour varies over time, driven by `interval` and `duration`.
TEMPORAL_SIMULATION_MODES = frozenset({SimulationMode.FLAKY, SimulationMode.STUTTER})


#: Effects that change timing rather than pixels, which a clock cannot render.
TIMING_EFFECTS = frozenset({SimulationMode.FROZEN, SimulationMode.STUTTER, SimulationMode.FLAKY})


ENCODER_BY_CODEC = {
    VideoCodec.H264: "libx264",
    VideoCodec.H265: "libx265",
}

#: Source codecs that can be re-published without re-encoding.
RTSP_PASSTHROUGH_CODECS = frozenset({"h264", "hevc", "h265"})


class VideoSettings(BaseModel):
    """Encoding parameters, only used when a camera actually transcodes."""

    model_config = ConfigDict(extra="forbid")

    codec: VideoCodec = VideoCodec.H264
    encoder: str | None = Field(
        default=None,
        description=(
            "Explicit ffmpeg encoder, e.g. h264_nvenc, overriding `codec`; or `auto`, "
            "the usable hardware encoder for `codec`, else the software one."
        ),
    )
    resolution: str | None = Field(default=None, description="WIDTHxHEIGHT, e.g. 1280x720")
    fps: float | None = Field(default=None, gt=0, le=240)
    bitrate: str | None = Field(default=None, description="e.g. 2M or 800k")
    gop: int | None = Field(default=None, gt=0, description="Keyframe interval in frames")
    preset: str = "veryfast"

    @field_validator("resolution")
    @classmethod
    def _check_resolution(cls, value: str | None) -> str | None:
        if value is None:
            return None
        if not RESOLUTION_RE.match(value):
            raise ValueError(f"resolution must look like 1280x720, got {value!r}")
        return value

    @field_validator("bitrate")
    @classmethod
    def _check_bitrate(cls, value: str | None) -> str | None:
        if value is None:
            return None
        if not BITRATE_RE.match(value):
            raise ValueError(f"bitrate must look like 2M or 800k, got {value!r}")
        return value

    @property
    def ffmpeg_encoder(self) -> str:
        """The encoder named by these settings; ``auto`` is resolved by :mod:`vcam.encoders`."""
        return self.encoder or ENCODER_BY_CODEC[self.codec]

    def scale_size(self) -> tuple[int, int] | None:
        if self.resolution is None:
            return None
        match = RESOLUTION_RE.match(self.resolution)
        assert match is not None  # guaranteed by the validator
        return int(match.group(1)), int(match.group(2))


class SensorFormat(BaseModel):
    """The format a device sensor asks of its camera; each field is optional."""

    model_config = ConfigDict(extra="forbid")

    resolution: str | None = Field(default=None, description="WIDTHxHEIGHT, e.g. 1280x720")
    fps: float | None = Field(default=None, gt=0, le=240)
    pixel_format: str | None = Field(
        default=None, pattern=r"^[a-z0-9_]{1,32}$", description="e.g. nv12, yuyv422 or mjpeg"
    )

    @field_validator("resolution")
    @classmethod
    def _check_resolution(cls, value: str | None) -> str | None:
        if value is not None and not RESOLUTION_RE.match(value):
            raise ValueError(f"resolution must look like 1280x720, got {value!r}")
        return value

    def size(self) -> tuple[int, int] | None:
        match = RESOLUTION_RE.match(self.resolution or "")
        return (int(match.group(1)), int(match.group(2))) if match else None


class SimulationSpec(BaseModel):
    """Fault profile applied to one camera.

    Defaults to a clean feed. The temporal modes (``flaky``, ``stutter``)
    repeat an event every ``interval`` seconds, each lasting ``duration``
    seconds.
    """

    model_config = ConfigDict(extra="forbid")

    mode: SimulationMode = SimulationMode.NORMAL
    noise_level: int = Field(
        default=30, ge=1, le=100, description="Noise amplitude for the `noise` mode"
    )
    interval: float = Field(default=30.0, gt=0, description="Seconds between flaky/stutter events")
    duration: float = Field(
        default=5.0, gt=0, description="How long each flaky/stutter event lasts"
    )
    filters: str | None = Field(
        default=None,
        description="Extra ffmpeg filters appended to the chain, e.g. 'gblur=sigma=2'",
    )

    @field_validator("filters")
    @classmethod
    def _check_filters(cls, value: str | None) -> str | None:
        if value is None:
            return None
        # Filters are passed to ffmpeg via exec argv (never a shell), so the
        # goal is to reject clearly unintended input rather than to sandbox.
        # Legitimate chains need : (params), ' (quoting), and = (key/value).
        import re

        if not re.match(r"^[a-zA-Z0-9\[\]{}(),=;:_\-.' ]+$", value):
            raise ValueError(
                f"ffmpeg filter contains unsupported characters: {value!r}. "
                f"Allowed: alphanumeric, spaces, and []{{}},=;:_-.'"
            )
        return value

    @property
    def is_temporal(self) -> bool:
        return self.mode in TEMPORAL_SIMULATION_MODES


def render_problems(video: VideoSettings, simulation: SimulationSpec) -> list[str]:
    """Video settings and effects that a stream on a clock cannot render.

    A clock renders a transcoded stream or effects once and plays the render
    frame-locked, so the render must keep the source's frame rate and frame
    count and be H.264.
    """
    problems = []
    if video.fps is not None:
        problems.append("video fps (a stream on a clock keeps its sensor's frame rate)")
    # `auto` takes an encoder of the stream's codec on a clock.
    named = video.encoder not in (None, "auto")
    if not named and video.codec is not VideoCodec.H264:
        problems.append(f"codec {video.codec.value} (clocks publish H.264)")
    if named and video.encoder is not None and "264" not in video.encoder:
        problems.append(f"encoder {video.encoder} (clocks publish H.264)")
    if simulation.mode in TIMING_EFFECTS:
        problems.append(f"simulation {simulation.mode.value} (it changes timing)")
    return problems


class AuthSpec(BaseModel):
    """Credentials required from RTSP readers."""

    model_config = ConfigDict(extra="forbid")

    username: str = Field(min_length=1)
    password: str = Field(min_length=1)

    @field_validator("username", "password")
    @classmethod
    def _check_credential(cls, value: str) -> str:
        if not CREDENTIAL_RE.match(value):
            raise ValueError(
                "credentials may only contain the characters accepted by MediaMTX: "
                f"{CREDENTIAL_CHARS}"
            )
        return value


class CameraSpec(BaseModel):
    """A single virtual camera fed by a video file or live RTSP/UDP source."""

    model_config = ConfigDict(extra="forbid")

    name: str
    source: Path | str
    source_timeout: float = Field(default=LIVE_READ_TIMEOUT, gt=0, le=60)
    enabled: bool = True
    loop: bool = True
    realtime: bool = Field(default=True, description="Pace the file at native frame rate (-re)")
    mode: StreamMode = StreamMode.AUTO
    start_offset: float = Field(default=0.0, ge=0, description="Seek into the file, in seconds")
    transport: Transport = Transport.TCP
    audio: bool = False
    port: int | None = Field(
        default=None,
        gt=0,
        le=65535,
        description="Override the RTSP port for this camera (spawns a dedicated server)",
    )
    video: VideoSettings = Field(default_factory=VideoSettings)
    simulation: SimulationSpec = Field(default_factory=SimulationSpec)
    sync_group: str | None = Field(
        default=None, description="Opt-in shared scene clock for compatible H.264 copy cameras."
    )
    sensor: str | None = Field(
        default=None,
        description=(
            "Cameras naming the same sensor share one ffmpeg reading their source once. "
            "Set by version 2 configurations; version 1 files cannot use it."
        ),
    )
    auth: AuthSpec | None = Field(
        default=None,
        description=(
            "Credentials readers of this camera need, in place of the server's. "
            "Set by version 2 configurations; version 1 files cannot use it."
        ),
    )
    device_format: SensorFormat | None = Field(
        default=None,
        description=(
            "The format a device:// source is opened with. "
            "Set by version 2 configurations; version 1 files cannot use it."
        ),
    )

    @model_validator(mode="after")
    def _check_sync_settings(self) -> CameraSpec:
        if self.device_format is not None and not self.is_device:
            raise ValueError("device_format is for device:// sources only")
        if self.is_live and self.start_offset:
            raise ValueError("start_offset is only supported for file sources")
        if self.sensor is not None:
            if not PATH_RE.fullmatch(self.sensor):
                raise ValueError("sensor must be ID segments joined by '/'")
            if self.sync_group is not None:
                raise ValueError("a camera on a clock (sync_group) cannot share a sensor")
        if self.sync_group is None:
            return self
        if self.is_live:
            raise ValueError("sync_group is file-replay only; live sources cannot join it")
        if not CAMERA_NAME_RE.fullmatch(self.sync_group):
            raise ValueError("sync_group must be a valid nonempty group name")
        if (
            not self.loop
            or not self.realtime
            or self.start_offset != 0
            or self.transport is not Transport.TCP
            or self.audio
        ):
            raise ValueError(
                "synchronized cameras require looping realtime video over TCP, "
                "zero start_offset and no audio"
            )
        problems = render_problems(self.video, self.simulation)
        if problems:
            raise ValueError(
                "a synchronized camera renders its video settings and effects once and "
                f"cannot use: {'; '.join(problems)}"
            )
        return self

    @field_validator("name")
    @classmethod
    def _check_name(cls, value: str) -> str:
        # A version 1 file allows one segment (see config.parse_stack_text); the
        # runtime also serves version 2 streams, whose paths can have several.
        if not PATH_RE.fullmatch(value):
            raise ValueError(
                f"camera name {value!r} is not a valid RTSP path "
                "(use letters, digits, '_', '-', '.', and '/' between segments)"
            )
        return value

    @field_validator("source", mode="before")
    @classmethod
    def _expand_source(cls, value: Path | str) -> Path | str:
        return parse_source(value)

    @property
    def is_live(self) -> bool:
        """A live URL or a device: no file, no timeline."""
        return is_live_source(self.source) or self.is_device

    @property
    def is_device(self) -> bool:
        return is_device_source(self.source)

    def path_suffix(self) -> str:
        return self.name


class ReplaySpec(BaseModel):
    """A capture file replayed over its own RTSP listener.

    Replay does not go through MediaMTX — a media server re-packetises RTP,
    which would erase exactly the wire-level detail a capture exists to
    preserve — so each replay owns a dedicated port rather than sharing the
    camera server's.
    """

    model_config = ConfigDict(extra="forbid")

    name: str
    source: Path = Field(description="Path to a .pcap or .pcapng capture")
    port: int = Field(gt=0, le=65535, description="RTSP port for this replay's own listener")
    enabled: bool = True
    loop: bool = True
    speed: float = Field(default=1.0, gt=0, le=100, description="Playback speed multiplier")
    rewrite_on_loop: bool = Field(
        default=True,
        description=(
            "Keep RTP sequence numbers and timestamps monotonic across loops. "
            "Disable only to reproduce what a raw rewind looks like to a decoder."
        ),
    )
    sdp: Path | None = Field(
        default=None,
        description="Override the session description when the capture has no DESCRIBE",
    )
    sync_group: str | None = Field(
        default=None,
        description=(
            "Play on the shared timeline of this scene clock, with the synchronized "
            "cameras or replays naming it."
        ),
    )
    capture: bool = Field(
        default=False,
        description=(
            "A capture camera's sensor: one program of the shared capture server on "
            "`port`, named `<camera>/<sensor>`. Set by version 2 configurations."
        ),
    )
    path: str | None = Field(
        default=None, description="Where a capture program serves its exact stream, if it has one"
    )
    internal: bool = Field(
        default=False,
        description="Also serve the capture at its loopback-only path for derived streams",
    )
    auth: AuthSpec | None = Field(
        default=None,
        description="Credentials readers of a capture program need, in place of the server's",
    )
    host: str | None = Field(
        default=None,
        description=(
            "Address the capture server listens on, `server.host` when unset; it also "
            "listens on loopback for derived streams. Set by version 2 configurations."
        ),
    )
    track: StrictInt | StrictStr | None = Field(
        default=None,
        description=(
            "The track the loopback path serves to derived streams, by index or recorded "
            "control; the first video track when unset. Set by version 2 configurations."
        ),
    )
    udp_ports: str | None = Field(
        default=None,
        description=(
            "UDP ports the capture server gives its readers over UDP, FIRST-LAST; any "
            "free port when unset. Set by version 2 configurations."
        ),
    )

    @model_validator(mode="after")
    def _check_capture(self) -> ReplaySpec:
        if not self.capture:
            if "/" in self.name:
                raise ValueError(
                    f"replay name {self.name!r} is not a valid RTSP path segment "
                    "(use letters, digits, '_', '-', '.')"
                )
            routed = self.path is not None or self.internal or self.auth or self.host
            if routed or self.track is not None or self.udp_ports is not None:
                raise ValueError(
                    "path, internal, auth, host, track and udp_ports are for capture programs only"
                )
            return self
        if self.udp_ports is not None:
            parse_port_range(self.udp_ports)
        if self.track is not None and not self.internal:
            raise ValueError("track picks what derived streams decode; set internal")
        if self.path is not None and not PATH_RE.fullmatch(self.path):
            raise ValueError(f"capture path {self.path!r} must be ID segments joined by '/'")
        if self.path is None and not self.internal:
            raise ValueError(f"capture {self.name!r} serves neither an exact nor a derived stream")
        if not (self.loop and self.rewrite_on_loop):
            raise ValueError("a capture program loops with rewrite_on_loop")
        return self

    @model_validator(mode="after")
    def _check_sync_group(self) -> ReplaySpec:
        if self.sync_group is None:
            return self
        if not CAMERA_NAME_RE.fullmatch(self.sync_group):
            raise ValueError("sync_group must be a valid nonempty group name")
        if not (self.loop and self.speed == 1 and self.rewrite_on_loop):
            raise ValueError(
                "a replay on a scene clock (sync_group) needs loop: true, speed: 1 "
                "and rewrite_on_loop: true"
            )
        return self

    @field_validator("name")
    @classmethod
    def _check_name(cls, value: str) -> str:
        # A capture program is named `<camera>/<sensor>`; _check_capture keeps
        # every other replay to one segment.
        if not PATH_RE.fullmatch(value):
            raise ValueError(
                f"replay name {value!r} is not a valid RTSP path segment "
                "(use letters, digits, '_', '-', '.')"
            )
        return value

    @field_validator("source", "sdp")
    @classmethod
    def _expand(cls, value: Path | None) -> Path | None:
        return Path(value).expanduser() if value is not None else None

    @property
    def internal_path(self) -> str:
        """Where derived streams read a capture program, from loopback only."""
        return f"_vcam/{self.name}"

    def path_suffix(self) -> str:
        if self.capture:
            return self.path if self.path is not None else self.internal_path
        return self.name


class NetworkCopySpec(BaseModel):
    """A stream's faulted copy, on the capture server's port. Set by version 2 configurations.

    A copy of a capture camera's exact stream is one more route of the
    capture program that plays it (``program``); a copy of any other stream
    is a relay program that reads the stream (``upstream``) from MediaMTX, at
    :meth:`CameraStack.copy_upstream`. Either way its readers get their packets through their
    own fault stage (``faults``), and the stream itself is left untouched.
    """

    model_config = ConfigDict(extra="forbid")

    name: str = Field(description="`<camera>/<stream>@network`, the copy's program name")
    port: int = Field(gt=0, le=65535, description="The capture server's port")
    path: str = Field(description="Where the copy is served on `port`")
    faults: NetworkFaults
    enabled: bool = True
    auth: AuthSpec | None = Field(
        default=None, description="Credentials readers of the copy need, in place of the server's"
    )
    host: str | None = Field(default=None, description="The capture server's address")
    udp_ports: str | None = Field(default=None, description="The capture server's UDP range")
    program: str | None = Field(
        default=None, description="The capture program that serves the copy in-process"
    )
    upstream: str | None = Field(
        default=None, description="The path of the stream, which a relay program reads"
    )
    upstream_port: int | None = Field(
        default=None, gt=0, le=65535, description="Its camera's port, when not the server's"
    )

    @model_validator(mode="after")
    def _check_source(self) -> NetworkCopySpec:
        if (self.program is None) == (self.upstream is None):
            raise ValueError(f"network copy {self.name!r} needs one of program and upstream")
        if not PATH_RE.fullmatch(self.path):
            raise ValueError(f"network copy path {self.path!r} must be ID segments joined by '/'")
        return self


class ServerSpec(BaseModel):
    """MediaMTX server settings shared by all cameras."""

    model_config = ConfigDict(extra="forbid")

    host: str = Field(default="0.0.0.0", description="Bind address for the RTSP listener")
    rtsp_port: int = Field(default=8554, gt=0, le=65535)
    api_port: int = Field(default=9997, gt=0, le=65535)
    rtp_port: int = Field(
        default=8000,
        gt=0,
        le=65500,
        description="Base of the UDP RTP/RTCP port block (8 ports per server instance)",
    )
    log_level: str = "warn"
    read_timeout: str = "10s"
    write_timeout: str = "10s"
    auth: AuthSpec | None = None
    ntp_server: str | None = Field(
        default=None,
        description=(
            "Adjust the visible system clock from this NTP server before starting. "
            "Requires a container with cap_add: [SYS_TIME]; safe only in an isolated VM "
            "unless changing the native Linux host clock is explicitly intended."
        ),
    )

    @field_validator("log_level")
    @classmethod
    def _check_log_level(cls, value: str) -> str:
        allowed = {"error", "warn", "info", "debug"}
        if value not in allowed:
            raise ValueError(f"log_level must be one of {sorted(allowed)}, got {value!r}")
        return value


class IngestSpec(BaseModel):
    """Optional, separately supervised simulator RTSP/TCP ingest."""

    model_config = ConfigDict(extra="forbid")

    host: str = "127.0.0.1"
    rtsp_port: int = Field(default=8654, gt=0, le=65535)
    password: str = ""

    @field_validator("password")
    @classmethod
    def _check_password(cls, value: str) -> str:
        return AuthSpec._check_credential(value) if value else value

    @model_validator(mode="after")
    def _require_password_for_remote_host(self) -> IngestSpec:
        if self.host not in {"127.0.0.1", "::1", "localhost"} and not self.password:
            raise ValueError("ingest.password is required when ingest.host is not loopback")
        return self


LOOPBACK_HOSTS = frozenset({"127.0.0.1", "::1", "localhost"})


class ControlSpec(BaseModel):
    """Opt-in authenticated HTTP control API for a running `vcam run`."""

    model_config = ConfigDict(extra="forbid")

    enabled: bool = False
    host: str = Field(default="127.0.0.1", description="Bind address for the control API")
    port: int = Field(default=8765, ge=0, le=65535, description="0 picks a free port")
    allow_remote: bool = Field(
        default=False, description="Required, with TLS, to bind a non-loopback address"
    )
    tls_cert: Path | None = None
    tls_key: Path | None = None
    token_file: Path | None = Field(
        default=None, description="Existing owner-only bearer token file"
    )
    allowed_hosts: list[str] = Field(default_factory=list, description="Additional HTTP hostnames")
    allowed_origins: list[str] = Field(
        default_factory=list, description="Exact browser origins allowed to use the control API"
    )
    media_roots: list[str] = Field(
        default_factory=list,
        description=(
            "Directories whose media files /api/v2/assets lists and probes; "
            "relative roots resolve next to the config file"
        ),
    )
    stream_metrics: bool = Field(
        default=True,
        description=(
            "Read every published stream back on this machine to measure its frame rate, "
            "bitrate, keyframes and timestamps"
        ),
    )

    @field_validator("media_roots")
    @classmethod
    def _check_media_roots(cls, values: list[str]) -> list[str]:
        roots: list[str] = []
        for value in values:
            if not value.strip() or "\0" in value or "\\" in value:
                raise ValueError("media_roots must contain directory paths")
            root = str(PurePosixPath(value))
            if root in roots:
                raise ValueError(f"media root {root!r} is listed twice")
            roots.append(root)
        return roots

    @field_validator("allowed_hosts")
    @classmethod
    def _check_hosts(cls, values: list[str]) -> list[str]:
        for host in values:
            try:
                ipaddress.ip_address(host)
            except ValueError:
                if not re.fullmatch(r"[a-zA-Z0-9.-]+", host):
                    raise ValueError(
                        "allowed_hosts must contain exact hosts without ports"
                    ) from None
        return [host.lower() for host in values]

    @field_validator("allowed_origins")
    @classmethod
    def _check_origins(cls, values: list[str]) -> list[str]:
        for origin in values:
            parts = urlsplit(origin)
            if (
                parts.scheme not in {"http", "https"}
                or not parts.hostname
                or parts.port == 0
                or parts.username is not None
                or origin != f"{parts.scheme}://{parts.netloc}"
                or any(c.isspace() or c in "*\\," for c in origin)
            ):
                raise ValueError("allowed_origins must contain exact HTTP(S) origins")
        return values

    @field_validator("tls_cert", "tls_key", "token_file")
    @classmethod
    def _expand(cls, value: Path | None) -> Path | None:
        return value.expanduser() if value is not None else None

    @model_validator(mode="after")
    def _check_exposure(self) -> ControlSpec:
        if (self.tls_cert is None) != (self.tls_key is None):
            raise ValueError("control.tls_cert and control.tls_key must be set together")
        if self.host not in LOOPBACK_HOSTS:
            if not self.allow_remote:
                raise ValueError(
                    "control.host is not loopback: set control.allow_remote to expose it"
                )
            if self.tls_cert is None:
                raise ValueError("a non-loopback control API requires tls_cert and tls_key")
        return self

    @property
    def scheme(self) -> str:
        return "https" if self.tls_cert is not None else "http"


#: What the cameras of one sensor share: one ffmpeg reads the source once for all.
SENSOR_FIELDS = (
    "source",
    "source_timeout",
    "loop",
    "realtime",
    "start_offset",
    "simulation",
    "device_format",
)


class CameraStack(BaseModel):
    """Top-level configuration: one server definition, its cameras and replays."""

    model_config = ConfigDict(extra="forbid")

    server: ServerSpec = Field(default_factory=ServerSpec)
    ingest: IngestSpec | None = None
    control: ControlSpec = Field(default_factory=ControlSpec)
    cameras: list[CameraSpec] = Field(default_factory=list)
    replays: list[ReplaySpec] = Field(default_factory=list)
    network_copies: list[NetworkCopySpec] = Field(
        default_factory=list,
        description="Faulted copies of streams. Set by version 2 configurations (`network`).",
    )
    capture_max_memory: int | None = Field(
        default=None,
        gt=0,
        description=(
            "Bytes the capture server may hold for its parsed captures, None for no cap. "
            "Set by version 2 configurations (`captures.max_memory`)."
        ),
    )

    @model_validator(mode="after")
    def _check_unique_paths(self) -> CameraStack:
        groups: dict[str, list[CameraSpec]] = {}
        for camera in self.enabled_cameras:
            if camera.sync_group is not None:
                groups.setdefault(camera.sync_group, []).append(camera)
        replay_groups: dict[str, int] = {}
        for replay in self.enabled_replays:
            if replay.sync_group is not None:
                replay_groups[replay.sync_group] = replay_groups.get(replay.sync_group, 0) + 1
        for name in {*groups, *replay_groups}:
            if len(groups.get(name, [])) + replay_groups.get(name, 0) < 2:
                raise ValueError(
                    f"sync_group {name!r} requires at least two enabled cameras or replays"
                )
        for members in groups.values():
            for member in members:
                if sum(camera.name == member.name for camera in self.enabled_cameras) != 1:
                    raise ValueError("synchronized camera names must be unique across all ports")
        sensors: dict[str, list[CameraSpec]] = {}
        for camera in self.enabled_cameras:
            if camera.sensor is not None:
                sensors.setdefault(camera.sensor, []).append(camera)
        for name, members in sensors.items():
            first = members[0]
            for member in members[1:]:
                if self.effective_port(member) != self.effective_port(first) or any(
                    getattr(member, field) != getattr(first, field) for field in SENSOR_FIELDS
                ):
                    raise ValueError(
                        f"cameras sharing sensor {name!r} must agree on port, "
                        + ", ".join(SENSOR_FIELDS)
                    )
        seen: set[tuple[int, str]] = set()
        for camera in self.cameras:
            key = (camera.port or self.server.rtsp_port, camera.name)
            if key in seen:
                raise ValueError(
                    f"duplicate camera path: rtsp://...:{key[0]}/{key[1]} is declared twice"
                )
            seen.add(key)

        # A replay runs its own listener, so it cannot share a port with the
        # MediaMTX instance serving the cameras — not even on a different path.
        # Capture programs share the capture server's port, told apart by path.
        camera_ports = {camera.port or self.server.rtsp_port for camera in self.cameras}
        replay_ports: set[int] = set()
        capture_ports: set[int] = set()
        capture_paths: set[tuple[int, str]] = set()
        for replay in self.replays:
            if replay.port in camera_ports:
                raise ValueError(
                    f"replay {replay.name!r} uses port {replay.port}, which is already "
                    "served by MediaMTX; give the replay its own port"
                )
            if replay.capture:
                if replay.port in replay_ports:
                    raise ValueError(f"port {replay.port} is claimed by a replay and captures")
                capture_ports.add(replay.port)
                for path in (replay.path, replay.internal_path):
                    if path is not None and (replay.port, path) in capture_paths:
                        raise ValueError(f"duplicate capture path: rtsp://...:{replay.port}/{path}")
                    if path is not None:
                        capture_paths.add((replay.port, path))
                continue
            if replay.port in replay_ports | capture_ports:
                raise ValueError(f"port {replay.port} is claimed by two replays")
            replay_ports.add(replay.port)
        replay_ports |= capture_ports
        programs = {(r.port, r.name) for r in self.replays if r.capture}
        for copy in self.network_copies:
            if copy.program is not None and (copy.port, copy.program) not in programs:
                raise ValueError(
                    f"network copy {copy.name!r} names capture program {copy.program!r}, "
                    f"which is not on port {copy.port}"
                )
            if copy.port in camera_ports or copy.port in replay_ports - capture_ports:
                raise ValueError(
                    f"network copy {copy.name!r} uses port {copy.port}, which is not the "
                    "capture server's"
                )
            if (copy.port, copy.path) in capture_paths:
                raise ValueError(f"duplicate capture path: rtsp://...:{copy.port}/{copy.path}")
            capture_paths.add((copy.port, copy.path))
        replay_ports |= {copy.port for copy in self.network_copies}
        if self.ingest is not None and self.ingest.rtsp_port in camera_ports | replay_ports:
            raise ValueError("ingest RTSP port must not overlap camera or replay ports")
        return self

    @property
    def enabled_cameras(self) -> list[CameraSpec]:
        return [camera for camera in self.cameras if camera.enabled]

    @property
    def enabled_replays(self) -> list[ReplaySpec]:
        return [replay for replay in self.replays if replay.enabled]

    @property
    def enabled_copies(self) -> list[NetworkCopySpec]:
        return [copy for copy in self.network_copies if copy.enabled]

    def copy_auth(self, copy: NetworkCopySpec) -> AuthSpec | None:
        """Credentials a reader of ``copy`` needs: its camera's own, else the server's."""
        return copy.auth or self.server.auth

    def copy_url(
        self, copy: NetworkCopySpec, host: str | None = None, *, with_credentials: bool = True
    ) -> str:
        """Public URL of a stream's faulted copy, on the capture server."""
        display_host = host or self.display_host(copy.host)
        credentials = ""
        auth = self.copy_auth(copy)
        if with_credentials and auth is not None:
            credentials = f"{quote(auth.username, safe='')}:{quote(auth.password, safe='')}@"
        return f"rtsp://{credentials}{display_host}:{copy.port}/{copy.path}"

    def copy_upstream(self, copy: NetworkCopySpec) -> str:
        """Where a relayed ``copy`` reads its stream: on the address its server listens on.

        Worked out from the stack served, whose host and port may come from the
        command line. Loopback when the server listens on every interface.
        """
        host = self.display_host()
        if ":" in host:
            host = f"[{host}]"
        return f"rtsp://{host}:{copy.upstream_port or self.server.rtsp_port}/{copy.upstream}"

    def effective_port(self, camera: CameraSpec) -> int:
        """RTSP port actually used by a camera (its override or the server's default)."""
        return camera.port or self.server.rtsp_port

    def publish_url(self, camera: CameraSpec) -> str:
        """Internal URL the local ffmpeg publisher pushes to (loopback, no authentication).

        This is used only for local inter-process communication between ffmpeg and
        MediaMTX; external clients should use read_url.
        """
        return f"rtsp://127.0.0.1:{self.effective_port(camera)}/{camera.path_suffix()}"

    def replay_url(
        self,
        replay: ReplaySpec,
        host: str | None = None,
        *,
        with_credentials: bool = True,
    ) -> str:
        """Public URL for reading a replayed capture from a client.

        The replay runs its own RTSP server on its own port (not the shared
        MediaMTX instance).
        """
        display_host = host or self.display_host(replay.host)
        credentials = ""
        auth = self.replay_auth(replay)
        if with_credentials and auth is not None:
            credentials = f"{quote(auth.username, safe='')}:{quote(auth.password, safe='')}@"
        return f"rtsp://{credentials}{display_host}:{replay.port}/{replay.path_suffix()}"

    def replay_auth(self, replay: ReplaySpec) -> AuthSpec | None:
        """Credentials a reader of ``replay`` needs: a capture camera's own, else the server's."""
        return replay.auth or self.server.auth

    def read_url(
        self,
        camera: CameraSpec,
        host: str | None = None,
        *,
        with_credentials: bool = True,
    ) -> str:
        """Public URL a client uses to read a camera's RTSP stream.

        The camera is served from the shared MediaMTX server instance on either
        its configured port or the server's default port.
        """
        display_host = host or self.display_host()
        credentials = ""
        auth = self.reader_auth(camera)
        if with_credentials and auth is not None:
            credentials = f"{quote(auth.username, safe='')}:{quote(auth.password, safe='')}@"
        port = self.effective_port(camera)
        return f"rtsp://{credentials}{display_host}:{port}/{camera.path_suffix()}"

    def reader_auth(self, camera: CameraSpec) -> AuthSpec | None:
        """Credentials a reader of ``camera`` needs: its own, else the server's."""
        return camera.auth or self.server.auth

    def display_host(self, bind: str | None = None) -> str:
        """Hostname to use in URLs (127.0.0.1 if the server is bound to all interfaces).

        ``bind`` is a listener's own address, such as the capture server's, in
        place of ``server.host``.
        """
        host = bind or self.server.host
        return "127.0.0.1" if host in ("0.0.0.0", "::", "") else host
