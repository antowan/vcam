"""FastAPI application and Uvicorn thread for the optional control API.

Imported only when control mode is enabled: ``fastapi`` and ``uvicorn`` come
from the ``control`` extra. Handlers stay thin and call ``Controller``, which
submits typed commands to the supervisor's owner thread.
"""

from __future__ import annotations

import asyncio
import ipaddress
import json
import logging
import re
import socket
import ssl
import threading
import time
import uuid
from collections.abc import Callable
from pathlib import Path as FilePath
from typing import Any
from urllib.parse import urlsplit

import uvicorn
from fastapi import APIRouter, Body, FastAPI, Header, Path, Query, Request
from fastapi.encoders import jsonable_encoder
from fastapi.exceptions import RequestValidationError
from fastapi.openapi.utils import get_openapi
from fastapi.responses import JSONResponse, Response, StreamingResponse
from pydantic import ValidationError
from ruamel.yaml.comments import CommentedMap
from starlette.exceptions import HTTPException as StarletteHTTPException
from starlette.middleware.cors import CORSMiddleware
from starlette.types import Message, Receive, Scope, Send

from . import (
    __version__,
    assets,
    devices,
    diagnostics,
    discovery,
    encoders,
    onvif_client,
    previews,
)
from .config_store import ConfigMigrationRequired
from .control import ControlError, Controller, EventLog
from .control_models import (
    Action,
    ApplyRequest,
    AssetRef,
    CameraAction,
    CameraDetail,
    CameraList,
    CameraPatch,
    ConfigView,
    Confirmation,
    DescribeRequest,
    DevicesSwitch,
    EngineAction,
    EngineStatus,
    ErrorEnvelope,
    NoteRequest,
    OperationResult,
    PlanRequest,
    PlanResult,
    ProbeCamera,
    ProbeSensor,
    ProbeSource,
    ReadyView,
    ReloadRequest,
    ScanRequest,
    ScenarioRequest,
    StreamLink,
    StreamLinks,
)
from .control_scenarios import ScenarioRuns, check_scenario
from .control_v2 import API_VERSIONS, CAPABILITIES, DEVICE_CAPABILITY, devices_document
from .errors import ProbeError
from .model_v2 import StackV2
from .models import LOOPBACK_HOSTS, CameraSpec, CameraStack
from .samples import SampleHistory

logger = logging.getLogger("vcam")

API_PREFIX = "/api/v1"
API_V2_PREFIX = "/api/v2"
MAX_BODY = 1024 * 1024
MAX_SSE_CLIENTS = 16
KEEPALIVE_SECONDS = 15.0
NAME = Path(pattern=r"^[A-Za-z0-9][A-Za-z0-9_.-]*$")
ID_PATTERN = r"^[A-Za-z0-9][A-Za-z0-9_.-]*$"
PORT = Path(ge=1, le=65535)
REQUIRED_BODY = Body(...)
OPTIONAL_BODY = Body(default=None)


def _envelope(
    status: int,
    code: str,
    message: str,
    request_id: str,
    details: Any = None,
    headers: dict[str, str] | None = None,
) -> JSONResponse:
    return JSONResponse(
        {
            "error": {
                "code": code,
                "message": message,
                "request_id": request_id,
                "details": details or {},
            }
        },
        status_code=status,
        headers={**(headers or {}), "X-Request-ID": request_id},
    )


class _Guard:
    """Pure-ASGI gate: auth, Host/Origin checks and the body size limit.

    Running before routing means unauthenticated callers learn nothing about
    which routes exist, and nothing is buffered beyond ``MAX_BODY``.
    """

    def __init__(self, app: FastAPI, controller: Controller, check_host: bool) -> None:
        self.app = app
        self.controller = controller
        self.check_host = check_host
        self.hosts = LOOPBACK_HOSTS.union(
            {controller.spec.host.lower()}, controller.spec.allowed_hosts
        ) - {"0.0.0.0", "::"}

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        if scope["type"] != "http":
            await self.app(scope, receive, send)
            return
        request_id = uuid.uuid4().hex
        scope.setdefault("state", {})["request_id"] = request_id
        headers = {k.decode("latin-1").lower(): v.decode("latin-1") for k, v in scope["headers"]}
        failure = self._reject(headers, scope["method"])
        if failure is not None:
            status, code, reason = failure
            await _envelope(status, code, reason, request_id)(scope, receive, send)
            return
        length = headers.get("content-length")
        if length is not None and (
            not length.isascii()
            or not length.isdigit()
            or len(length) > 10
            or int(length) > MAX_BODY
        ):
            await _envelope(413, "body_too_large", "request body too large", request_id)(
                scope, receive, send
            )
            return
        incoming = receive
        if scope["method"] in {"POST", "PUT", "PATCH", "DELETE"}:
            body = bytearray()
            while True:
                message = await receive()
                if message["type"] == "http.disconnect":
                    return
                chunk = message.get("body", b"")
                if len(body) + len(chunk) > MAX_BODY:
                    await _envelope(413, "body_too_large", "request body too large", request_id)(
                        scope, receive, send
                    )
                    return
                body.extend(chunk)
                if not message.get("more_body", False):
                    break
            if body and headers.get("content-type", "").split(";")[0].strip().lower() not in {
                "application/json",
                "application/merge-patch+json",
            }:
                await _envelope(415, "unsupported_media_type", "send a JSON body", request_id)(
                    scope, receive, send
                )
                return

            async def buffered() -> Message:
                return {"type": "http.request", "body": bytes(body), "more_body": False}

            incoming = buffered

        async def tagged(message: Message) -> None:
            if message["type"] == "http.response.start":
                message.setdefault("headers", [])
                message["headers"] = list(message["headers"])
                # Nothing is kept by a client, but what a route says it may keep.
                if not any(k == b"cache-control" for k, _ in message["headers"]):
                    message["headers"].append((b"cache-control", b"no-store"))
                if not any(k == b"x-request-id" for k, _ in message["headers"]):
                    message["headers"].append((b"x-request-id", request_id.encode()))
            await send(message)

        await self.app(scope, incoming, tagged)

    def _reject(self, headers: dict[str, str], method: str) -> tuple[int, str, str] | None:
        if self.check_host:
            try:
                host = urlsplit("//" + headers.get("host", ""))
                host_ok = (
                    host.hostname in self.hosts
                    and host.username is None
                    and host.port != 0
                    and not (host.query or host.path or host.fragment)
                )
            except ValueError:
                host_ok = False
            if not host_ok:
                return 403, "host_forbidden", "unexpected Host header"
        if "origin" in headers:
            if headers["origin"] not in self.controller.spec.allowed_origins:
                return 403, "origin_forbidden", "origin is not allowed"
            if method == "OPTIONS" and "access-control-request-method" in headers:
                return None  # Exact-origin preflight is handled by CORSMiddleware, not a route.
        scheme, _, token = headers.get("authorization", "").partition(" ")
        if scheme.lower() != "bearer" or not token or not self.controller.check_token(token):
            return 401, "unauthorized", "missing or invalid bearer token"
        return None


def create_app(controller: Controller, *, check_host: bool = True) -> _Guard:
    """Build the authenticated control API around ``controller``."""
    app = FastAPI(
        title="vcam control API",
        version=__version__,
        docs_url=None,
        redoc_url=None,
        openapi_url=None,
    )
    app.state.closing = threading.Event()
    app.state.sse_clients = 0
    if controller.spec.allowed_origins:
        app.add_middleware(
            CORSMiddleware,
            allow_origins=controller.spec.allowed_origins,
            allow_methods=["GET", "POST", "PUT", "PATCH", "DELETE"],
            allow_headers=[
                "Authorization",
                "Content-Type",
                "If-Match",
                "If-None-Match",
                "Idempotency-Key",
                "Last-Event-ID",
            ],
            expose_headers=["ETag", "Location", "Retry-After", "X-Request-ID"],
        )

    def request_id(request: Request) -> str:
        return str(request.scope.get("state", {}).get("request_id", ""))

    @app.exception_handler(ControlError)
    async def _control_error(request: Request, exc: ControlError) -> JSONResponse:
        # Parser and model exception messages can quote entire secret-bearing lines.
        message = {
            "invalid_config": "invalid configuration",
            "invalid_camera": "invalid camera definition",
        }.get(exc.code, exc.message)
        return _envelope(
            exc.status, exc.code, message, request_id(request), exc.details, exc.headers
        )

    @app.exception_handler(RequestValidationError)
    async def _validation(request: Request, exc: RequestValidationError) -> JSONResponse:
        errors = [{"loc": list(e["loc"]), "code": e["type"]} for e in exc.errors()]
        malformed = any(e["code"] == "json_invalid" for e in errors)
        return _envelope(
            400 if malformed else 422,
            "invalid_request",
            "invalid request",
            request_id(request),
            {"errors": errors},
        )

    @app.exception_handler(StarletteHTTPException)
    async def _http(request: Request, exc: StarletteHTTPException) -> JSONResponse:
        code = {404: "not_found", 405: "method_not_allowed"}.get(exc.status_code, "http_error")
        return _envelope(exc.status_code, code, str(exc.detail), request_id(request))

    @app.exception_handler(Exception)
    async def _unexpected(request: Request, exc: Exception) -> JSONResponse:
        logger.error("control API request %s failed (%s)", request_id(request), type(exc).__name__)
        return _envelope(500, "internal_error", "internal error", request_id(request))

    reject_redacted = _reject_redacted

    def accepted(operation: dict[str, Any]) -> JSONResponse:
        return JSONResponse(
            operation,
            status_code=202,
            headers={"Location": f"{API_PREFIX}/operations/{operation['id']}"},
        )

    def tagged(payload: dict[str, Any], revision: str | None) -> JSONResponse:
        headers = {"ETag": f'"{revision}"'} if revision else {}
        return JSONResponse(payload, headers=headers)

    api = APIRouter(responses={"default": {"model": ErrorEnvelope}})

    @api.get("/openapi.json", include_in_schema=False)
    def openapi() -> dict[str, Any]:
        if app.openapi_schema is None:
            schema = get_openapi(title=app.title, version=app.version, routes=app.routes)
            schema.setdefault("components", {})["securitySchemes"] = {
                "ControlToken": {"type": "http", "scheme": "bearer"}
            }
            schema["security"] = [{"ControlToken": []}]
            app.openapi_schema = schema
        return app.openapi_schema

    @api.get("/status", response_model=EngineStatus)
    def status() -> dict[str, Any]:
        return {
            **controller.status(),
            "api_version": 1,
            "api_versions": API_VERSIONS,
            "capabilities": ["camera-actions", "camera-crud", "config-plan", "diagnostics", "sse"],
        }

    @api.get("/health")
    def health() -> dict[str, Any]:
        _, observed = controller.health()
        return {**observed, "servers": controller.snapshot().get("servers", [])}

    @api.get("/ready", response_model=ReadyView, responses={503: {"model": ReadyView}})
    def ready() -> JSONResponse:
        ok, payload = controller.ready()
        ok = ok and not app.state.closing.is_set()
        return JSONResponse({**payload, "ready": ok}, status_code=200 if ok else 503)

    @api.get("/schema/config")
    def config_schema() -> dict[str, Any]:
        return CameraStack.model_json_schema()

    @api.get("/cameras", response_model=CameraList)
    def list_cameras() -> JSONResponse:
        cameras, revision = controller.cameras()
        return tagged(
            {
                "revision": revision,
                "cameras": sorted(cameras, key=lambda camera: (camera["port"], camera["name"])),
            },
            revision,
        )

    @api.post("/cameras", status_code=202, response_model=OperationResult)
    def create_camera(
        body: CameraSpec,
        if_match: str | None = Header(default=None),
        idempotency_key: str | None = Header(default=None),
    ) -> JSONResponse:
        values = body.model_dump(mode="json", exclude_unset=True)
        reject_redacted(values)
        return accepted(
            controller.create_camera(
                values,
                if_match=if_match,
                idempotency_key=idempotency_key,
            )
        )

    @api.get("/cameras/{port}/{name}", response_model=CameraDetail)
    def get_camera(port: int = PORT, name: str = NAME) -> JSONResponse:
        camera, revision = controller.camera(port, name)
        return tagged({"revision": revision, "camera": camera}, revision)

    @api.patch("/cameras/{port}/{name}", status_code=202, response_model=OperationResult)
    def update_camera(
        port: int = PORT,
        name: str = NAME,
        patch: CameraPatch = REQUIRED_BODY,
        if_match: str | None = Header(default=None),
        idempotency_key: str | None = Header(default=None),
    ) -> JSONResponse:
        values = jsonable_encoder(patch, exclude_unset=True)
        reject_redacted(values)
        return accepted(
            controller.update_camera(
                port,
                name,
                values,
                if_match=if_match,
                idempotency_key=idempotency_key,
            )
        )

    @api.delete("/cameras/{port}/{name}", status_code=202, response_model=OperationResult)
    def delete_camera(
        port: int = PORT,
        name: str = NAME,
        if_match: str | None = Header(default=None),
        idempotency_key: str | None = Header(default=None),
    ) -> JSONResponse:
        return accepted(
            controller.delete_camera(port, name, if_match=if_match, idempotency_key=idempotency_key)
        )

    @api.post("/cameras/{port}/{name}/actions", status_code=202, response_model=OperationResult)
    def camera_actions(
        body: Action,
        port: int = PORT,
        name: str = NAME,
        idempotency_key: str | None = Header(default=None),
    ) -> JSONResponse:
        return accepted(
            controller.camera_action(port, name, body.action, idempotency_key=idempotency_key)
        )

    @api.post("/cameras/{port}/{name}/{action}", status_code=202, response_model=OperationResult)
    def camera_action(
        port: int = PORT,
        name: str = NAME,
        action: str = Path(pattern="^(start|stop|restart|enable|disable)$"),
        if_match: str | None = Header(default=None),
        idempotency_key: str | None = Header(default=None),
    ) -> JSONResponse:
        if action in {"enable", "disable"}:
            return accepted(
                controller.update_camera(
                    port,
                    name,
                    {"enabled": action == "enable"},
                    if_match=if_match,
                    idempotency_key=idempotency_key,
                )
            )
        return accepted(
            controller.camera_action(port, name, action, idempotency_key=idempotency_key)
        )

    @api.post("/engine/actions", status_code=202, response_model=OperationResult)
    def engine_actions(
        body: EngineAction, idempotency_key: str | None = Header(default=None)
    ) -> JSONResponse:
        return accepted(
            controller.engine_action(
                body.action, allow_disruption=body.allow_disruption, idempotency_key=idempotency_key
            )
        )

    @api.post("/engine/{action}", status_code=202, response_model=OperationResult)
    def engine_action(
        action: str = Path(pattern="^(start|stop|restart)$"),
        body: Confirmation | None = None,
        idempotency_key: str | None = Header(default=None),
    ) -> JSONResponse:
        allow = body.allow_disruption if body else False
        return accepted(
            controller.engine_action(
                action, allow_disruption=allow, idempotency_key=idempotency_key
            )
        )

    @api.get("/replays")
    def replays() -> dict[str, Any]:
        return {"replays": controller.replays()}

    @api.get("/replays/{port}/{name}")
    def replay_detail(port: int = PORT, name: str = NAME) -> dict[str, Any]:
        for replay in controller.replays():
            if (replay["port"], replay["name"]) == (port, name):
                return {"replay": replay}
        raise ControlError(404, "replay_not_found", "no replay at this port and name")

    @api.get("/sync-groups")
    def sync_groups() -> dict[str, Any]:
        return {"sync_groups": controller.sync_groups()}

    @api.get("/sync-groups/{name}")
    def sync_detail(name: str = NAME) -> dict[str, Any]:
        for group in controller.sync_groups():
            if group["name"] == name:
                return {"sync_group": group}
        raise ControlError(404, "sync_group_not_found", "no such sync group")

    @api.get("/urls")
    def urls(
        host: str | None = Query(default=None, max_length=253), include_disabled: bool = False
    ) -> StreamLinks:
        stack = controller.target_stack
        display = _display_host(stack, host)
        streams = [
            StreamLink(
                name=c.name,
                port=stack.effective_port(c),
                kind="camera",
                url=stack.read_url(c, display, with_credentials=False),
            )
            for c in (stack.cameras if include_disabled else stack.enabled_cameras)
        ] + [
            StreamLink(
                name=r.name,
                port=r.port,
                kind="replay",
                url=stack.replay_url(r, display, with_credentials=False),
            )
            for r in (stack.replays if include_disabled else stack.enabled_replays)
        ]
        return StreamLinks(urls=[s.url for s in streams], streams=streams)

    @api.get("/config", response_model=ConfigView)
    def config() -> JSONResponse:
        payload = controller.config()
        return tagged(payload, payload["revision"])

    @api.post("/config/plan", response_model=PlanResult)
    def plan(
        body: PlanRequest | None = None,
        if_match: str | None = Header(default=None),
    ) -> dict[str, Any]:
        if body:
            reject_redacted(body.text)
        return controller.plan(body.text if body else None, if_match=if_match)

    @api.post("/config/apply", status_code=202, response_model=OperationResult)
    def apply(
        body: ApplyRequest,
        if_match: str | None = Header(default=None),
        idempotency_key: str | None = Header(default=None),
    ) -> JSONResponse:
        return accepted(
            controller.apply(
                body.plan_id,
                if_match=if_match,
                allow_disruption=body.allow_disruption,
                idempotency_key=idempotency_key,
            )
        )

    @api.post("/config/reload", response_model=PlanResult)
    def reload(body: ReloadRequest | None = None) -> dict[str, Any]:
        if body and not body.preview:
            raise ControlError(409, "preview_required", "preview the file, then apply the plan")
        return controller.reload()

    @api.get("/operations/{operation_id}", response_model=OperationResult)
    def operation(operation_id: str = Path(max_length=64)) -> dict[str, Any]:
        return controller.operation(operation_id)

    @api.post("/diagnostics/doctor")
    def doctor() -> dict[str, Any]:
        runtime = controller.supervisor
        return diagnostics.doctor(runtime.ffmpeg, runtime.ffprobe, runtime.mediamtx_binary)

    @api.post("/diagnostics/probe")
    def probe(body: ProbeCamera | ProbeSource) -> dict[str, Any]:
        def target() -> CameraSpec:
            if isinstance(body, ProbeSource):
                return CameraSpec(name="probe", source=body.source)
            stack = controller.target_stack
            for camera in stack.cameras:
                if (stack.effective_port(camera), camera.name) == (
                    body.camera.port,
                    body.camera.name,
                ):
                    return camera
            raise ControlError(404, "camera_not_found", "no camera at this port and name")

        return _probe(controller, target)

    @api.get("/logs")
    def logs(
        limit: int = Query(default=200, ge=1, le=2000),
        since: int = Query(default=0, ge=0),
        level: str | None = Query(default=None, pattern=r"^(DEBUG|INFO|WARNING|ERROR|CRITICAL)$"),
        resource: str | None = Query(default=None, min_length=1, max_length=128),
    ) -> dict[str, Any]:
        return controller.logs.page(limit, since, level, resource)

    @api.get(
        "/events",
        response_class=StreamingResponse,
        responses={200: {"content": {"text/event-stream": {"schema": {"type": "string"}}}}},
    )
    async def events(
        request: Request, last_event_id: str | None = Header(default=None)
    ) -> StreamingResponse:
        return _event_stream(app, controller.events, request, last_event_id)

    app.include_router(api, prefix=API_PREFIX)
    app.state.runs = ScenarioRuns(controller)
    app.include_router(_v2_router(controller, app.state.runs), prefix=API_V2_PREFIX)
    return _Guard(app, controller, check_host=check_host)


def _reject_redacted(value: Any) -> None:
    if isinstance(value, dict):
        for item in value.values():
            _reject_redacted(item)
    elif isinstance(value, list):
        for item in value:
            _reject_redacted(item)
    elif isinstance(value, str) and "[REDACTED]" in value:
        raise ControlError(422, "redacted_input", "supply the actual value or omit this field")


def _probe(controller: Controller, target: Callable[[], CameraSpec]) -> dict[str, Any]:
    if not controller.media_slots.acquire(blocking=False):
        raise ControlError(429, "diagnostics_busy", "all probe workers are busy")
    try:
        camera = target()
        base = controller.config_path.parent if controller.config_path else FilePath.cwd()
        return diagnostics.media_probe(camera, base, controller.supervisor.ffprobe)
    except (ProbeError, ValidationError):
        raise ControlError(422, "probe_failed", "cannot probe this media source") from None
    finally:
        controller.media_slots.release()


#: Top-level keys that come before ``devices`` in a v2 document.
_BEFORE_DEVICES = ("version", "server", "control", "ingest", "captures")


def _switch_devices(enabled: bool) -> Callable[[CommentedMap, StackV2], None]:
    """The edit of ``PUT /devices``: set ``devices.enabled``, keeping the rest of the file."""

    def edit(data: CommentedMap, current: StackV2) -> None:
        readers = [c.id for c in current.cameras if any(s.kind == "device" for s in c.sensors)]
        if not enabled and readers:
            raise ControlError(
                409,
                "device_in_use",
                f"{'cameras' if len(readers) > 1 else 'camera'} {', '.join(readers)} "
                f"{'read' if len(readers) > 1 else 'reads'} a device of the engine's host; "
                "delete them before turning devices off",
                {"cameras": readers},
            )
        node = data.get("devices")
        if node is None:
            if not enabled:
                return  # Off is the default: no section to write.
            node = CommentedMap()
            keys = list(data)
            at = max((keys.index(k) + 1 for k in _BEFORE_DEVICES if k in data), default=0)
            data.insert(at, "devices", node)
        if not isinstance(node, CommentedMap):
            raise ConfigMigrationRequired("write devices as a mapping before editing")
        node["enabled"] = enabled

    return edit


def _display_host(stack: CameraStack, host: str | None) -> str:
    """Validate a caller-chosen URL host; default to the stack's display host."""
    display = host if host is not None else stack.display_host()
    try:
        address = ipaddress.ip_address(display.strip("[]") if ":" in display else display)
    except ValueError:
        if not re.fullmatch(r"[a-zA-Z0-9.-]+", display):
            raise ControlError(422, "invalid_display_host", "expected a hostname or IP") from None
        return display
    return f"[{address}]" if address.version == 6 else str(address)


def _event_stream(
    app: FastAPI,
    log: EventLog,
    request: Request,
    last_event_id: str | None,
    samples: SampleHistory | None = None,
) -> StreamingResponse:
    """Server-sent events from ``log``, resuming after ``Last-Event-ID``.

    ``samples`` adds the measures as they are taken. They have no ID: the log
    does not keep them, so they never push an event out of it.
    """
    seq = log.parse_cursor(last_event_id)
    if app.state.sse_clients >= MAX_SSE_CLIENTS:
        raise ControlError(429, "too_many_subscribers", "too many event subscribers")
    app.state.sse_clients += 1

    async def stream():
        nonlocal seq
        sampled = 0
        try:
            last_sent = time.monotonic()
            if samples is not None:
                # What to resume from, when samples come before any event.
                yield f"id: {log.instance_id}:{seq}\n\n"
            while not app.state.closing.is_set():
                pending = log.since(seq)
                if pending and pending[0]["seq"] > seq + 1:
                    # Fell behind the ring buffer: tell the client to resync.
                    yield "event: resync\ndata: {}\n\n"
                    return
                for event in pending:
                    seq = event["seq"]
                    payload = {"time": event["time"], **event["data"]}
                    yield (
                        f"id: {event['id']}\nevent: {event['event']}\n"
                        f"data: {json.dumps(payload, separators=(',', ':'))}\n\n"
                    )
                    last_sent = time.monotonic()
                number, rows = samples.latest() if samples is not None else (0, [])
                if number != sampled:
                    sampled = number
                    for row in rows:
                        last_sent = time.monotonic()
                        yield (f"event: sample\ndata: {json.dumps(row, separators=(',', ':'))}\n\n")
                if time.monotonic() - last_sent >= KEEPALIVE_SECONDS:
                    yield ": keepalive\n\n"
                    last_sent = time.monotonic()
                if await request.is_disconnected():
                    return
                await asyncio.sleep(0.25)
        finally:
            app.state.sse_clients -= 1

    return StreamingResponse(
        stream(),
        media_type="text/event-stream",
        headers={"X-Accel-Buffering": "no"},
    )


_ONVIF_STATUS = {"onvif_unreachable": 502, "onvif_unauthorized": 422, "onvif_unsupported": 422}


def _onvif_error(exc: onvif_client.OnvifError) -> ControlError:
    return ControlError(_ONVIF_STATUS.get(exc.code, 502), exc.code, exc.message)


def _v2_router(controller: Controller, runs: ScenarioRuns) -> APIRouter:
    """Camera model v2 resources, changes and events; see docs/camera-model.md."""
    v2 = APIRouter(responses={"default": {"model": ErrorEnvelope}})

    def tagged(payload: dict[str, Any], revision: str | None) -> JSONResponse:
        return JSONResponse(payload, headers={"ETag": f'"{revision}"'} if revision else {})

    def accepted(operation: dict[str, Any]) -> JSONResponse:
        return JSONResponse(
            operation,
            status_code=202,
            headers={"Location": f"{API_V2_PREFIX}/operations/{operation['id']}"},
        )

    def change(
        run: Callable[..., dict[str, Any]],
        *args: Any,
        dry_run: bool,
        allow_disruption: bool,
        if_match: str | None,
        idempotency_key: str | None,
    ) -> JSONResponse:
        """A configuration change: ``200`` with the plan for a dry run, else ``202``."""
        result = run(
            *args,
            dry_run=dry_run,
            allow_disruption=allow_disruption,
            if_match=if_match,
            idempotency_key=idempotency_key,
        )
        return JSONResponse(result) if dry_run else accepted(result)

    @v2.get("/status")
    def status() -> dict[str, Any]:
        return {
            **controller.status(),
            "api_version": 2,
            "api_versions": API_VERSIONS,
            "capabilities": sorted(
                [*CAPABILITIES, DEVICE_CAPABILITY] if host_devices().available() else CAPABILITIES
            ),
        }

    @v2.get("/health")
    def health() -> dict[str, Any]:
        _, observed = controller.health()
        return {**observed, "servers": controller.snapshot().get("servers", [])}

    @v2.get("/ready", response_model=ReadyView, responses={503: {"model": ReadyView}})
    def ready(request: Request) -> JSONResponse:
        ok, payload = controller.ready()
        ok = ok and not request.app.state.closing.is_set()
        return JSONResponse({**payload, "ready": ok}, status_code=200 if ok else 503)

    @v2.get("/schema/config")
    def config_schema() -> dict[str, Any]:
        return StackV2.model_json_schema()

    @v2.post("/engine/actions", status_code=202, response_model=OperationResult)
    def engine_actions(
        body: EngineAction, idempotency_key: str | None = Header(default=None)
    ) -> JSONResponse:
        return accepted(
            controller.engine_action(
                body.action, allow_disruption=body.allow_disruption, idempotency_key=idempotency_key
            )
        )

    @v2.get("/cameras")
    def cameras() -> JSONResponse:
        views, revision = controller.v2_views()
        return tagged({"revision": revision, "cameras": views.cameras()}, revision)

    @v2.post("/cameras", status_code=202, response_model=OperationResult)
    def create_camera(
        body: dict[str, Any] = REQUIRED_BODY,
        dry_run: bool = False,
        allow_disruption: bool = False,
        if_match: str | None = Header(default=None),
        idempotency_key: str | None = Header(default=None),
    ) -> JSONResponse:
        _reject_redacted(body)
        return change(
            controller.create_camera_v2,
            body,
            dry_run=dry_run,
            allow_disruption=allow_disruption,
            if_match=if_match,
            idempotency_key=idempotency_key,
        )

    @v2.get("/cameras/{camera_id}")
    def camera(camera_id: str = Path(pattern=ID_PATTERN)) -> JSONResponse:
        views, revision = controller.v2_views()
        for spec in views.stack.cameras:
            if spec.id == camera_id:
                return tagged({"revision": revision, "camera": views.camera(spec)}, revision)
        raise ControlError(404, "camera_not_found", f"no camera {camera_id!r}")

    @v2.put("/cameras/{camera_id}", status_code=202, response_model=OperationResult)
    def replace_camera(
        camera_id: str = Path(pattern=ID_PATTERN),
        body: dict[str, Any] = REQUIRED_BODY,
        dry_run: bool = False,
        allow_disruption: bool = False,
        if_match: str | None = Header(default=None),
        idempotency_key: str | None = Header(default=None),
    ) -> JSONResponse:
        _reject_redacted(body)
        return change(
            controller.replace_camera_v2,
            camera_id,
            body,
            dry_run=dry_run,
            allow_disruption=allow_disruption,
            if_match=if_match,
            idempotency_key=idempotency_key,
        )

    @v2.patch("/cameras/{camera_id}", status_code=202, response_model=OperationResult)
    def patch_camera(
        camera_id: str = Path(pattern=ID_PATTERN),
        body: dict[str, Any] = REQUIRED_BODY,
        dry_run: bool = False,
        allow_disruption: bool = False,
        if_match: str | None = Header(default=None),
        idempotency_key: str | None = Header(default=None),
    ) -> JSONResponse:
        _reject_redacted(body)
        return change(
            controller.patch_camera_v2,
            camera_id,
            body,
            dry_run=dry_run,
            allow_disruption=allow_disruption,
            if_match=if_match,
            idempotency_key=idempotency_key,
        )

    @v2.delete("/cameras/{camera_id}", status_code=202, response_model=OperationResult)
    def delete_camera(
        camera_id: str = Path(pattern=ID_PATTERN),
        dry_run: bool = False,
        allow_disruption: bool = False,
        if_match: str | None = Header(default=None),
        idempotency_key: str | None = Header(default=None),
    ) -> JSONResponse:
        return change(
            controller.delete_camera_v2,
            camera_id,
            dry_run=dry_run,
            allow_disruption=allow_disruption,
            if_match=if_match,
            idempotency_key=idempotency_key,
        )

    @v2.post("/cameras/{camera_id}/actions", status_code=202, response_model=OperationResult)
    def camera_actions(
        body: CameraAction,
        camera_id: str = Path(pattern=ID_PATTERN),
        idempotency_key: str | None = Header(default=None),
    ) -> JSONResponse:
        return accepted(
            controller.camera_action_v2(
                camera_id,
                body.action,
                stream=body.stream,
                seconds=body.seconds,
                idempotency_key=idempotency_key,
            )
        )

    @v2.get("/scenes")
    def scenes() -> dict[str, Any]:
        return {"scenes": controller.v2_views()[0].scenes()}

    @v2.get("/scenes/{scene_id}")
    def scene(scene_id: str = Path(pattern=ID_PATTERN)) -> dict[str, Any]:
        views = controller.v2_views()[0]
        for spec in views.stack.scenes:
            if spec.id == scene_id:
                return {"scene": views.scene(spec)}
        raise ControlError(404, "scene_not_found", f"no scene {scene_id!r}")

    @v2.put("/scenes/{scene_id}", status_code=202, response_model=OperationResult)
    def put_scene(
        scene_id: str = Path(pattern=ID_PATTERN),
        body: dict[str, Any] = REQUIRED_BODY,
        dry_run: bool = False,
        allow_disruption: bool = False,
        if_match: str | None = Header(default=None),
        idempotency_key: str | None = Header(default=None),
    ) -> JSONResponse:
        return change(
            controller.put_scene_v2,
            scene_id,
            body,
            dry_run=dry_run,
            allow_disruption=allow_disruption,
            if_match=if_match,
            idempotency_key=idempotency_key,
        )

    @v2.delete("/scenes/{scene_id}", status_code=202, response_model=OperationResult)
    def delete_scene(
        scene_id: str = Path(pattern=ID_PATTERN),
        dry_run: bool = False,
        allow_disruption: bool = False,
        if_match: str | None = Header(default=None),
        idempotency_key: str | None = Header(default=None),
    ) -> JSONResponse:
        return change(
            controller.delete_scene_v2,
            scene_id,
            dry_run=dry_run,
            allow_disruption=allow_disruption,
            if_match=if_match,
            idempotency_key=idempotency_key,
        )

    @v2.post("/scenes/{scene_id}/actions", status_code=202, response_model=OperationResult)
    def scene_actions(
        body: Action,
        scene_id: str = Path(pattern=ID_PATTERN),
        idempotency_key: str | None = Header(default=None),
    ) -> JSONResponse:
        return accepted(
            controller.scene_action_v2(scene_id, body.action, idempotency_key=idempotency_key)
        )

    @v2.get("/replays")
    def replays() -> dict[str, Any]:
        return {"replays": controller.v2_views()[0].replays()}

    @v2.get("/replays/{replay_id}")
    def replay(replay_id: str = Path(pattern=ID_PATTERN)) -> dict[str, Any]:
        views = controller.v2_views()[0]
        for spec in views.stack.replays:
            if spec.id == replay_id:
                return {"replay": views.replay(spec)}
        raise ControlError(404, "replay_not_found", f"no replay {replay_id!r}")

    @v2.get("/urls")
    def urls(
        host: str | None = Query(default=None, max_length=253), include_disabled: bool = False
    ) -> dict[str, Any]:
        # Without a caller's host, each URL names the address its own server listens on.
        chosen = _display_host(controller.target_stack, host) if host is not None else None
        views = controller.v2_views(chosen)[0]
        return {"urls": views.urls(include_disabled)}

    @v2.get("/config")
    def config() -> JSONResponse:
        payload = controller.config_v2()
        return tagged(payload, payload["revision"])

    @v2.post("/config/plan")
    def plan(
        body: PlanRequest | None = None, if_match: str | None = Header(default=None)
    ) -> dict[str, Any]:
        if body:
            _reject_redacted(body.text)
        return controller.plan_v2(body.text if body else None, if_match=if_match)

    @v2.post("/config/apply", status_code=202, response_model=OperationResult)
    def apply(
        body: ApplyRequest,
        if_match: str | None = Header(default=None),
        idempotency_key: str | None = Header(default=None),
    ) -> JSONResponse:
        return accepted(
            controller.apply(
                body.plan_id,
                if_match=if_match,
                allow_disruption=body.allow_disruption,
                idempotency_key=idempotency_key,
                v2=True,
            )
        )

    @v2.post("/config/reload")
    def reload(body: ReloadRequest | None = None) -> dict[str, Any]:
        if body and not body.preview:
            raise ControlError(409, "preview_required", "preview the file, then apply the plan")
        return controller.reload_v2()

    @v2.get("/operations/{operation_id}", response_model=OperationResult)
    def operation(operation_id: str = Path(max_length=64)) -> dict[str, Any]:
        return controller.operation(operation_id)

    @v2.get("/logs")
    def logs(
        limit: int = Query(default=200, ge=1, le=2000),
        since: int = Query(default=0, ge=0),
        level: str | None = Query(default=None, pattern=r"^(DEBUG|INFO|WARNING|ERROR|CRITICAL)$"),
        resource: str | None = Query(default=None, min_length=1, max_length=128),
    ) -> dict[str, Any]:
        return controller.logs.page(limit, since, level, resource)

    @v2.get(
        "/events",
        response_class=StreamingResponse,
        responses={200: {"content": {"text/event-stream": {"schema": {"type": "string"}}}}},
    )
    async def events(
        request: Request,
        samples: bool = False,
        last_event_id: str | None = Header(default=None),
    ) -> StreamingResponse:
        return _event_stream(
            request.app,
            controller.events_v2,
            request,
            last_event_id,
            controller.samples if samples else None,
        )

    @v2.post("/diagnostics/doctor")
    def doctor() -> dict[str, Any]:
        runtime = controller.supervisor
        return diagnostics.doctor(runtime.ffmpeg, runtime.ffprobe, runtime.mediamtx_binary)

    @v2.post("/diagnostics/probe")
    def probe(body: ProbeSensor | ProbeSource) -> dict[str, Any]:
        def target() -> CameraSpec:
            # A saved input is probed at its URL, with its stored credentials.
            if isinstance(body, ProbeSource):
                return CameraSpec(name="probe", source=controller.resolve_source_v2(body.source))
            stack = controller.v2_views()[0].stack
            camera = next((c for c in stack.cameras if c.id == body.camera), None)
            if camera is None:
                raise ControlError(404, "camera_not_found", f"no camera {body.camera!r}")
            sensor = next((s for s in camera.sensors if s.id == body.sensor), None)
            if sensor is None:
                raise ControlError(404, "sensor_not_found", f"no sensor {body.sensor!r}")
            return CameraSpec(name="probe", source=stack.resolve(sensor.source))

        return _probe(controller, target)

    @v2.get("/encoders")
    def list_encoders() -> dict[str, Any]:
        # Detected on first use, then kept; the doctor runs detection again.
        return encoders.configure(controller.supervisor.ffmpeg).detection().to_dict()

    def host_devices() -> devices.Devices:
        return devices.configure(controller.supervisor.ffmpeg)

    def devices_stack() -> StackV2:
        if not host_devices().available():
            raise ControlError(
                501, "capability_unavailable", "this engine's ffmpeg cannot open the host's devices"
            )
        return controller.v2_views()[0].stack

    @v2.get("/devices")
    def list_devices() -> dict[str, Any]:
        # Listing turns no camera on; nothing is listed while devices are off.
        return devices_document(devices_stack(), host_devices())

    @v2.put("/devices", status_code=202, response_model=OperationResult)
    def put_devices(
        body: DevicesSwitch,
        dry_run: bool = False,
        allow_disruption: bool = False,
        if_match: str | None = Header(default=None),
        idempotency_key: str | None = Header(default=None),
    ) -> JSONResponse:
        if body.enabled and not host_devices().available():
            # Turning off stays possible, for a file left with devices on.
            raise ControlError(
                501, "capability_unavailable", "this engine's ffmpeg cannot open the host's devices"
            )
        return change(
            controller.edit_v2,
            "v2.devices.put",
            {"enabled": body.enabled},
            _switch_devices(body.enabled),
            dry_run=dry_run,
            allow_disruption=allow_disruption,
            if_match=if_match,
            idempotency_key=idempotency_key,
        )

    @v2.post("/devices/probe")
    def probe_device(body: ProbeSource) -> dict[str, Any]:
        if not devices_stack().devices.enabled:
            raise ControlError(
                409, "devices_disabled", "devices are off; turn them on with devices.enabled: true"
            )
        try:
            found = host_devices().find(body.source, fresh=True)
        except devices.DeviceError as exc:
            raise ControlError(404, exc.code, exc.message) from None
        if found is None:
            raise ControlError(404, "device_not_found", f"{body.source} is not attached")
        formats = host_devices().formats(found)
        return {
            "source": found.source,
            "name": found.name,
            "formats": [item.to_dict() for item in formats],
        }

    refusals = assets.Refusals()

    def media_roots() -> list[assets.MediaRoot]:
        # Read per request: applying new roots needs no restart.
        base = controller.config_path.parent if controller.config_path else FilePath.cwd()
        return assets.media_roots(controller.target_stack.control.media_roots, base, refusals)

    @v2.get("/assets")
    def list_assets(
        root: str | None = Query(default=None, min_length=1, max_length=1024),
        path: str = Query(default="", max_length=1024),
        depth: str = Query(
            default="0",
            pattern=r"^(all|[0-9]{1,2})$",
            description="Levels below `path` to list as well: a number, or `all`.",
        ),
    ) -> dict[str, Any]:
        if root is None:
            if depth != "0":
                raise ControlError(
                    422, "invalid_request", "depth lists below a directory: give root"
                )
            return assets.list_roots(media_roots())
        levels = None if depth == "all" else int(depth)
        try:
            return assets.list_directory(media_roots(), root, path, levels)
        except assets.AssetError as exc:
            raise ControlError(exc.status, exc.code, exc.message) from None

    @v2.post("/assets/probe")
    def probe_asset(body: AssetRef) -> dict[str, Any]:
        if not controller.media_slots.acquire(blocking=False):
            raise ControlError(429, "diagnostics_busy", "all probe workers are busy")
        try:
            return assets.probe_asset(
                media_roots(), body.root, body.path, controller.supervisor.ffprobe
            )
        except assets.AssetError as exc:
            raise ControlError(exc.status, exc.code, exc.message) from None
        finally:
            controller.media_slots.release()

    @v2.put("/assets/roots", status_code=202, response_model=OperationResult)
    def put_asset_roots(
        body: dict[str, Any] = REQUIRED_BODY,
        dry_run: bool = False,
        allow_disruption: bool = False,
        if_match: str | None = Header(default=None),
        idempotency_key: str | None = Header(default=None),
    ) -> JSONResponse:
        return change(
            controller.put_asset_roots_v2,
            body,
            dry_run=dry_run,
            allow_disruption=allow_disruption,
            if_match=if_match,
            idempotency_key=idempotency_key,
        )

    @v2.get("/ingest")
    def ingest(host: str | None = Query(default=None, max_length=253)) -> dict[str, Any]:
        return controller.ingest_v2(
            None if host is None else _display_host(controller.target_stack, host)
        )

    @v2.post("/ingest/manifest")
    def ingest_manifest(body: dict[str, Any] = REQUIRED_BODY) -> dict[str, Any]:
        return controller.ingest_manifest_v2(body)

    @v2.put("/ingest", status_code=202, response_model=OperationResult)
    def put_ingest(
        body: dict[str, Any] = REQUIRED_BODY,
        dry_run: bool = False,
        allow_disruption: bool = False,
        if_match: str | None = Header(default=None),
        idempotency_key: str | None = Header(default=None),
    ) -> JSONResponse:
        _reject_redacted(body)
        return change(
            controller.put_ingest_v2,
            body,
            dry_run=dry_run,
            allow_disruption=allow_disruption,
            if_match=if_match,
            idempotency_key=idempotency_key,
        )

    @v2.delete("/ingest", status_code=202, response_model=OperationResult)
    def delete_ingest(
        dry_run: bool = False,
        allow_disruption: bool = False,
        if_match: str | None = Header(default=None),
        idempotency_key: str | None = Header(default=None),
    ) -> JSONResponse:
        return change(
            controller.delete_ingest_v2,
            dry_run=dry_run,
            allow_disruption=allow_disruption,
            if_match=if_match,
            idempotency_key=idempotency_key,
        )

    @v2.get("/inputs")
    def inputs() -> JSONResponse:
        found, revision = controller.inputs_v2()
        return tagged({"revision": revision, "inputs": found}, revision)

    @v2.post("/inputs", status_code=202, response_model=OperationResult)
    def create_input(
        body: dict[str, Any] = REQUIRED_BODY,
        dry_run: bool = False,
        allow_disruption: bool = False,
        if_match: str | None = Header(default=None),
        idempotency_key: str | None = Header(default=None),
    ) -> JSONResponse:
        _reject_redacted(body)
        return change(
            controller.create_input_v2,
            body,
            dry_run=dry_run,
            allow_disruption=allow_disruption,
            if_match=if_match,
            idempotency_key=idempotency_key,
        )

    @v2.get("/inputs/{input_id}")
    def saved_input(input_id: str = Path(pattern=ID_PATTERN)) -> JSONResponse:
        found, revision = controller.input_v2(input_id)
        return tagged({"revision": revision, "input": found}, revision)

    @v2.put("/inputs/{input_id}", status_code=202, response_model=OperationResult)
    def replace_input(
        input_id: str = Path(pattern=ID_PATTERN),
        body: dict[str, Any] = REQUIRED_BODY,
        dry_run: bool = False,
        allow_disruption: bool = False,
        if_match: str | None = Header(default=None),
        idempotency_key: str | None = Header(default=None),
    ) -> JSONResponse:
        _reject_redacted(body)
        return change(
            controller.replace_input_v2,
            input_id,
            body,
            dry_run=dry_run,
            allow_disruption=allow_disruption,
            if_match=if_match,
            idempotency_key=idempotency_key,
        )

    @v2.patch("/inputs/{input_id}", status_code=202, response_model=OperationResult)
    def patch_input(
        input_id: str = Path(pattern=ID_PATTERN),
        body: dict[str, Any] = REQUIRED_BODY,
        dry_run: bool = False,
        allow_disruption: bool = False,
        if_match: str | None = Header(default=None),
        idempotency_key: str | None = Header(default=None),
    ) -> JSONResponse:
        _reject_redacted(body)
        return change(
            controller.patch_input_v2,
            input_id,
            body,
            dry_run=dry_run,
            allow_disruption=allow_disruption,
            if_match=if_match,
            idempotency_key=idempotency_key,
        )

    scanning = threading.Lock()

    @v2.post("/inputs/scan")
    def scan_inputs(body: ScanRequest | None = None) -> dict[str, Any]:
        """ONVIF devices that answer a WS-Discovery probe, on request only."""
        request = body or ScanRequest()
        if not scanning.acquire(blocking=False):
            raise ControlError(429, "scan_busy", "a scan is already running")
        try:
            found = discovery.scan(request.timeout, request.address)
        except discovery.ScanBlocked as exc:
            raise ControlError(503, "scan_blocked", str(exc)) from None
        except onvif_client.OnvifError as exc:
            raise _onvif_error(exc) from None
        except ValueError as exc:
            raise ControlError(422, "invalid_request", str(exc)) from None
        finally:
            scanning.release()
        inputs = controller.v2_views()[0].stack.inputs
        return {"devices": discovery.with_saved_inputs(found, inputs)}

    @v2.post("/inputs/describe")
    def describe_input(body: DescribeRequest) -> dict[str, Any]:
        """A device's identity, its stream URLs, and a draft of the input to save."""
        service, uuid_, username, password = body.service, body.uuid, body.username, body.password
        if (body.input is None) == (service is None):
            raise ControlError(422, "invalid_request", "give either service or input")
        if body.input is not None:
            if username is not None or password is not None or uuid_ is not None:
                raise ControlError(
                    422, "invalid_request", "an input is described with its stored credentials"
                )
            spec = controller.v2_views()[0].stack.input(body.input)
            if spec is None:
                raise ControlError(404, "input_not_found", f"no input {body.input!r}")
            if spec.onvif is None:
                raise ControlError(
                    422, "onvif_unsupported", f"input {body.input!r} has no ONVIF service"
                )
            service, uuid_ = spec.onvif.service, spec.onvif.uuid
            if spec.auth is not None:
                username, password = spec.auth.username, spec.auth.password
        elif password is not None and username is None:
            raise ControlError(422, "invalid_request", "a password needs a username")
        assert service is not None
        try:
            found = onvif_client.describe(service, username, password, uuid=uuid_)
        except onvif_client.OnvifError as exc:
            raise _onvif_error(exc) from None
        if body.input is not None and found["input"] is not None:
            # The draft refreshes this input: PATCH it to keep the stored password.
            found["input"] = {"id": body.input, **found["input"]}
        return found

    @v2.delete("/inputs/{input_id}", status_code=202, response_model=OperationResult)
    def delete_input(
        input_id: str = Path(pattern=ID_PATTERN),
        dry_run: bool = False,
        allow_disruption: bool = False,
        if_match: str | None = Header(default=None),
        idempotency_key: str | None = Header(default=None),
    ) -> JSONResponse:
        return change(
            controller.delete_input_v2,
            input_id,
            dry_run=dry_run,
            allow_disruption=allow_disruption,
            if_match=if_match,
            idempotency_key=idempotency_key,
        )

    def media(
        variant: previews.Variant,
        subject: Callable[[], previews.Subject],
        refresh: bool,
        if_none_match: str | None,
    ) -> Response:
        """A thumbnail or a clip, or ``304`` when the caller's copy is current."""
        runtime = controller.supervisor
        try:
            found = controller.previews.fetch(
                variant,
                subject(),
                ffmpeg=runtime.ffmpeg,
                ffprobe=runtime.ffprobe,
                refresh=refresh,
                known=if_none_match,
            )
        except assets.AssetError as exc:
            raise ControlError(exc.status, exc.code, exc.message) from None
        except previews.PreviewError as exc:
            headers = {"Retry-After": str(exc.retry_after)} if exc.retry_after else None
            raise ControlError(exc.status, exc.code, exc.message, headers=headers) from None
        headers = {"ETag": found.etag, "Cache-Control": f"private, max-age={found.max_age}"}
        if found.body is None:
            return Response(status_code=304, headers=headers)
        return Response(found.body, media_type=found.media_type, headers=headers)

    def asset_subject(root: str, path: str) -> previews.Subject:
        found, kind = assets.media_file(media_roots(), root, path)
        return previews.Subject("capture" if kind == "capture" else "file", found)

    def media_routes(variant: previews.Variant) -> None:
        """The thumbnail or the clip of an input, a media file, an ingest feed and a stream."""
        binary = {"type": "string", "format": "binary"}
        described: dict[str, Any] = {
            "response_class": Response,
            "responses": {
                200: {"content": {previews.MEDIA_TYPES[variant]: {"schema": binary}}},
                304: {"description": "The copy named by If-None-Match is current."},
            },
        }

        @v2.get(f"/inputs/{{input_id}}/{variant}", name=f"input_{variant}", **described)
        def of_input(
            input_id: str = Path(pattern=ID_PATTERN),
            refresh: bool = False,
            if_none_match: str | None = Header(default=None),
        ) -> Response:
            return media(
                variant, lambda: controller.input_subject_v2(input_id), refresh, if_none_match
            )

        @v2.get(f"/assets/{variant}", name=f"asset_{variant}", **described)
        def of_asset(
            root: str = Query(min_length=1, max_length=1024),
            path: str = Query(min_length=1, max_length=1024),
            refresh: bool = False,
            if_none_match: str | None = Header(default=None),
        ) -> Response:
            return media(variant, lambda: asset_subject(root, path), refresh, if_none_match)

        @v2.get(f"/ingest/{variant}", name=f"ingest_{variant}", **described)
        def of_feed(
            feed: str = Query(min_length=1, max_length=256),
            refresh: bool = False,
            if_none_match: str | None = Header(default=None),
        ) -> Response:
            return media(variant, lambda: controller.feed_subject_v2(feed), refresh, if_none_match)

        @v2.get(
            f"/cameras/{{camera_id}}/streams/{{stream}}/{variant}",
            name=f"stream_{variant}",
            **described,
        )
        def of_stream(
            camera_id: str = Path(pattern=ID_PATTERN),
            stream: str = Path(pattern=ID_PATTERN),
            refresh: bool = False,
            if_none_match: str | None = Header(default=None),
        ) -> Response:
            # What a client of the stream receives, read by the engine over loopback.
            return media(
                variant,
                lambda: controller.stream_subject_v2(camera_id, stream),
                refresh,
                if_none_match,
            )

    media_routes("thumbnail")
    media_routes("preview")

    @v2.get("/cameras/{camera_id}/streams/{stream}/samples")
    def stream_samples(
        camera_id: str = Path(pattern=ID_PATTERN),
        stream: str = Path(pattern=ID_PATTERN),
        since: float = Query(default=0, ge=0, allow_inf_nan=False),
    ) -> dict[str, Any]:
        return controller.stream_samples_v2(camera_id, stream, since)

    @v2.post("/scenarios/check")
    def scenario_check(body: ScenarioRequest) -> dict[str, Any]:
        return check_scenario(controller, body.text)

    @v2.get("/runs")
    def run_list() -> dict[str, Any]:
        return {"runs": runs.latest()}

    @v2.post("/runs", status_code=201)
    def run_start(body: ScenarioRequest) -> dict[str, Any]:
        return runs.start(body.text)

    @v2.get("/runs/{run_id}")
    def run_state(run_id: str = Path(pattern=ID_PATTERN)) -> dict[str, Any]:
        return runs.get(run_id)

    @v2.delete("/runs/{run_id}")
    def run_delete(run_id: str = Path(pattern=ID_PATTERN)) -> dict[str, Any]:
        runs.delete(run_id)
        return {"id": run_id}

    @v2.get("/runs/{run_id}/record")
    def run_record(run_id: str = Path(pattern=ID_PATTERN)) -> dict[str, Any]:
        return runs.record(run_id)

    @v2.get("/runs/{run_id}/samples", response_class=StreamingResponse)
    def run_samples(run_id: str = Path(pattern=ID_PATTERN)) -> StreamingResponse:
        return StreamingResponse(runs.samples(run_id), media_type="application/x-ndjson")

    @v2.post("/runs/{run_id}/notes", status_code=201)
    def run_note(body: NoteRequest, run_id: str = Path(pattern=ID_PATTERN)) -> dict[str, Any]:
        return runs.add_note(run_id, body.text, body.at)

    @v2.post("/runs/{run_id}/stop")
    def run_stop(run_id: str = Path(pattern=ID_PATTERN)) -> dict[str, Any]:
        return runs.stop(run_id)

    return v2


class ControlServer:
    """Serves the control API from a daemon thread named ``vcam-control-api``."""

    def __init__(self, controller: Controller) -> None:
        spec = controller.spec
        self.controller = controller
        self.app = create_app(controller)
        family = socket.AF_INET6 if ":" in spec.host else socket.AF_INET
        self.socket = socket.socket(family, socket.SOCK_STREAM)
        self.socket.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
        try:
            self.socket.bind((spec.host, spec.port))
            self.socket.listen(64)
        except OSError:
            self.socket.close()
            raise
        self.port = self.socket.getsockname()[1]
        local = {"0.0.0.0": "127.0.0.1", "::": "::1"}.get(spec.host, spec.host)
        host = f"[{local}]" if ":" in local else local
        self.endpoint = f"{spec.scheme}://{host}:{self.port}"
        ssl_kwargs: dict[str, Any] = {}
        if spec.tls_cert is not None and spec.tls_key is not None:
            ssl_kwargs = {
                "ssl_certfile": str(spec.tls_cert),
                "ssl_keyfile": str(spec.tls_key),
                "ssl_version": ssl.PROTOCOL_TLS_SERVER,
            }
        self.server = uvicorn.Server(
            uvicorn.Config(
                self.app,
                http="h11",
                loop="asyncio",
                ws="none",
                interface="asgi3",
                workers=1,
                proxy_headers=False,
                log_config=None,
                access_log=False,
                lifespan="off",
                timeout_graceful_shutdown=2,
                server_header=False,
                **ssl_kwargs,
            )
        )
        self.thread = threading.Thread(
            target=self.server.run,
            kwargs={"sockets": [self.socket]},
            name="vcam-control-api",
            daemon=True,
        )

    def start(self, timeout: float = 10.0) -> None:
        self.thread.start()
        deadline = time.monotonic() + timeout
        while not self.server.started:
            if not self.thread.is_alive() or time.monotonic() > deadline:
                raise RuntimeError("control API failed to start")
            time.sleep(0.02)

    def stop(self) -> None:
        self.app.app.state.closing.set()
        self.server.should_exit = True
        if self.thread.ident is not None:
            self.thread.join(timeout=5)
        self.app.app.state.runs.close()
        self.socket.close()
        if self.thread.is_alive():
            raise RuntimeError("control API did not stop")
