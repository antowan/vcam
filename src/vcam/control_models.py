"""Versioned control wire types. Importing them does not require the server extra."""

from __future__ import annotations

from typing import Any, Literal

from pydantic import BaseModel, ConfigDict, Field, StrictBool, model_validator, with_config
from typing_extensions import TypedDict

from .models import (
    CAMERA_NAME_RE,
    PATH_RE,
    SimulationMode,
    StreamMode,
    Transport,
    VideoCodec,
)


class RequestBody(BaseModel):
    model_config = ConfigDict(extra="forbid")


class CameraRef(RequestBody):
    port: int = Field(ge=1, le=65535)
    name: str = Field(pattern=CAMERA_NAME_RE.pattern)


@with_config(ConfigDict(extra="forbid"))
class VideoPatch(TypedDict, total=False):
    codec: VideoCodec | None
    encoder: str | None
    resolution: str | None
    fps: float | None
    bitrate: str | None
    gop: int | None
    preset: str | None


@with_config(ConfigDict(extra="forbid"))
class SimulationPatch(TypedDict, total=False):
    mode: SimulationMode | None
    noise_level: int | None
    interval: float | None
    duration: float | None
    filters: str | None


@with_config(ConfigDict(extra="forbid"))
class CameraPatch(TypedDict, total=False):
    """RFC 7396 merge patch: ``null`` resets a field to its default.

    Only supplied keys are merged; the resulting CameraSpec is validated whole.
    """

    name: str
    source: str
    source_timeout: float | None
    enabled: bool | None
    loop: bool | None
    realtime: bool | None
    mode: StreamMode | None
    start_offset: float | None
    transport: Transport | None
    audio: bool | None
    port: int | None
    video: VideoPatch | None
    simulation: SimulationPatch | None
    sync_group: str | None


class Action(RequestBody):
    action: Literal["start", "stop", "restart"]


class CameraAction(RequestBody):
    """An action on a camera of version 2; two of them last ``for`` so many seconds."""

    action: Literal["start", "stop", "restart", "refuse", "fail-auth", "accept"]
    stream: str | None = None
    seconds: float | None = Field(default=None, alias="for", ge=1, le=604_800)

    @model_validator(mode="after")
    def _check_action(self) -> CameraAction:
        timed = self.action in ("refuse", "fail-auth")
        if timed and self.seconds is None:
            raise ValueError(f"{self.action} needs `for`, in seconds")
        if not timed and self.seconds is not None:
            raise ValueError("`for` goes with refuse and fail-auth")
        if self.stream is not None and not timed and self.action != "accept":
            raise ValueError("`stream` goes with refuse, fail-auth and accept")
        return self


class Confirmation(RequestBody):
    allow_disruption: StrictBool = False


class EngineAction(Action, Confirmation):
    pass


class PlanRequest(RequestBody):
    text: str | None = None


class ScenarioRequest(RequestBody):
    """A scenario file, as its YAML text."""

    text: str


class NoteRequest(RequestBody):
    """What a tester saw during a run."""

    text: str = Field(min_length=1, max_length=2000)
    at: float | None = Field(default=None, ge=0, allow_inf_nan=False)
    """Seconds from the start of the run; now if left out."""


class ApplyRequest(Confirmation):
    plan_id: str = Field(min_length=1, max_length=64)


class ReloadRequest(RequestBody):
    preview: StrictBool = True


class ProbeSource(RequestBody):
    source: str = Field(min_length=1)


class DevicesSwitch(RequestBody):
    enabled: StrictBool


class ProbeCamera(RequestBody):
    camera: CameraRef


class ProbeSensor(RequestBody):
    """``/api/v2/diagnostics/probe``: one sensor of one camera, by ID."""

    camera: str = Field(pattern=r"^[A-Za-z0-9][A-Za-z0-9_.-]*$")
    sensor: str = Field(pattern=r"^[A-Za-z0-9][A-Za-z0-9_.-]*$")


class AssetRef(RequestBody):
    """``/api/v2/assets/probe``: one file under one media root."""

    root: str = Field(min_length=1, max_length=1024)
    path: str = Field(min_length=1, max_length=1024)


class ScanRequest(RequestBody):
    """``/api/v2/inputs/scan``: ONVIF devices on the network, or at one address."""

    timeout: float = Field(default=3.0, ge=1, le=10)
    address: str | None = Field(
        default=None, min_length=1, max_length=253, pattern=r"^[A-Za-z0-9_%:][A-Za-z0-9.:_%-]*$"
    )


class DescribeRequest(RequestBody):
    """``/api/v2/inputs/describe``: a device by its service URL, or a saved input's device."""

    service: str | None = Field(default=None, max_length=2048, pattern=r"^https?://[^\s]+$")
    username: str | None = Field(default=None, min_length=1, max_length=128)
    password: str | None = Field(default=None, max_length=256)
    uuid: str | None = Field(default=None, max_length=128, pattern=r"^[A-Za-z0-9:._-]+$")
    input: str | None = Field(default=None, pattern=CAMERA_NAME_RE.pattern)


class ErrorDetails(BaseModel):
    code: str
    message: str
    details: dict[str, Any] = Field(default_factory=dict)


class RequestError(ErrorDetails):
    request_id: str


class ErrorEnvelope(BaseModel):
    error: RequestError


EnginePhase = Literal["starting", "running", "stopping", "stopped", "failed"]


class EngineState(BaseModel):
    state: EnginePhase


class ReadyView(BaseModel):
    ready: bool
    engine: EnginePhase


class ConfigRevision(BaseModel):
    path: str | None
    persistence: Literal["file", "read-only", "ephemeral"]
    disk_revision: str | None
    revision: str | None
    expected_revision: str
    applied_revision: str | None
    pending_reload: bool


class ConfigStatus(ConfigRevision):
    converged: bool


class ConfigProvenance(BaseModel):
    declared: Literal["file", "inline"]
    overridden: list[str]


class ConfigView(ConfigRevision):
    declared: dict[str, Any]
    effective: dict[str, Any]
    provenance: ConfigProvenance


class StreamCounts(BaseModel):
    cameras: int
    enabled: int
    running: int
    replays: int


class MediaServerStatus(BaseModel):
    port: int
    running: bool
    pid: int | None
    restarts: int


class EngineStatus(BaseModel):
    instance_id: str
    api_version: Literal[1]
    api_versions: list[int]
    version: str
    pid: int
    started_at: float
    engine: EngineState
    config: ConfigStatus
    counts: StreamCounts
    servers: list[MediaServerStatus]
    updated_at: float | None
    capabilities: list[str]


class OperationResult(BaseModel):
    id: str
    instance_id: str
    kind: str
    status: Literal["queued", "running", "succeeded", "failed", "cancelled"]
    created_at: float
    finished_at: float | None = None
    result: dict[str, Any] | None = None
    error: ErrorDetails | None = None
    config_persisted: bool
    applied: bool


class CameraView(CameraRef):
    enabled: bool
    state: str
    url: str
    source: str
    live: bool
    sync_group: str | None
    simulation: str
    spec: dict[str, Any]
    runtime: dict[str, Any] | None = None


class CameraList(BaseModel):
    revision: str | None
    cameras: list[CameraView]


class CameraDetail(BaseModel):
    revision: str | None
    camera: CameraView


class PlanResult(BaseModel):
    model_config = ConfigDict(extra="allow")
    plan_id: str
    base_revision: str
    proposed: bool
    added: list[CameraRef]
    removed: list[CameraRef]
    updated: list[CameraRef]
    disruptive: bool
    disruptive_reasons: list[str]
    restart_required: list[str]


class StreamLink(CameraRef):
    # On a v2 file, v1 lists every stream as a camera named by its path
    # (``gate/main``), so a link's name may have several segments.
    name: str = Field(pattern=PATH_RE.pattern)
    protocol: Literal["rtsp"] = "rtsp"
    kind: Literal["camera", "replay"]
    url: str


class StreamLinks(BaseModel):
    urls: list[str]
    streams: list[StreamLink]
