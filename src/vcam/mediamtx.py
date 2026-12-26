"""MediaMTX configuration rendering and server instance planning."""

from __future__ import annotations

import json
import os
import socket
import tempfile
from collections.abc import Collection, Iterable
from dataclasses import dataclass, field
from http.client import HTTPException
from pathlib import Path
from typing import Any
from urllib.error import HTTPError, URLError
from urllib.parse import quote
from urllib.request import ProxyHandler, Request, build_opener

import yaml

from .models import CameraSpec, CameraStack, ServerSpec
from .rtp_sender import parse_port_range

LOCALHOST_IPS = ["127.0.0.1", "::1"]

#: The address MediaMTX's HTTP API binds. The port preflight has to probe this
#: same address, or it will hand out a port the API cannot actually open.
API_HOST = "127.0.0.1"


#: Number of consecutive UDP ports MediaMTX reserves for RTP/RTCP/SRTP/multicast.
UDP_BLOCK_SIZE = 8

#: The API is loopback-only, so never route it through an environment proxy.
_API_OPENER = build_opener(ProxyHandler({}))


@dataclass
class ServerInstance:
    """One MediaMTX process serving a group of cameras on a single RTSP port."""

    rtsp_port: int
    api_port: int
    rtp_port: int = 8000
    cameras: list[CameraSpec] = field(default_factory=list)
    config_path: Path | None = None
    ingest: bool = False
    users: list[dict[str, Any]] | None = None
    """The ``authInternalUsers`` the server was last given."""

    @property
    def label(self) -> str:
        return f"mediamtx:{self.rtsp_port}"

    @property
    def api_url(self) -> str:
        return f"http://{API_HOST}:{self.api_port}"


def needs_server(stack: CameraStack) -> bool:
    """Whether `plan_instances` will plan at least one MediaMTX process."""
    return bool(stack.enabled_cameras) or stack.ingest is not None


def plan_instances(
    stack: CameraStack, existing: list[ServerInstance] | None = None
) -> list[ServerInstance]:
    """Group enabled cameras by effective RTSP port, one instance per port.

    Every instance needs its own HTTP API port; those are allocated from
    ``server.api_port`` upwards, skipping ports already in use.

    ``existing`` are instances already running: a port they serve keeps its API
    and UDP allocation, and new instances never reuse their ports. Instances
    for those ports are omitted from the result.
    """
    existing = existing or []
    running = {instance.rtsp_port for instance in existing}
    groups: dict[int, list[CameraSpec]] = {}
    for camera in stack.enabled_cameras:
        groups.setdefault(stack.effective_port(camera), []).append(camera)

    instances: list[ServerInstance] = []
    taken: set[int] = set(groups) | {replay.port for replay in stack.enabled_replays}
    for replay in stack.enabled_replays:
        if replay.udp_ports is not None:
            # The capture server's UDP readers: never part of a MediaMTX block.
            low, high = parse_port_range(replay.udp_ports)
            taken.update(range(low, high + 1))
    if stack.ingest is not None:
        taken.add(stack.ingest.rtsp_port)
    for instance in existing:
        taken |= {instance.rtsp_port, instance.api_port}
        taken.update(range(instance.rtp_port, instance.rtp_port + UDP_BLOCK_SIZE))
    next_api = stack.server.api_port
    next_rtp = stack.server.rtp_port
    ports = sorted(groups)
    if stack.ingest is not None:
        ports.append(stack.ingest.rtsp_port)
    for rtsp_port in ports:
        if rtsp_port in running:
            continue
        # The API always listens on loopback (see `apiAddress` below), so the
        # port has to be probed there rather than on the wildcard address.
        api_port = _next_free_port(next_api, taken, host=API_HOST)
        taken.add(api_port)
        next_api = api_port + 1

        # Each instance needs its own RTP/RTCP/SRTP/multicast UDP block, otherwise
        # a second MediaMTX fails with "address already in use" on :8000.
        rtp_port = _next_free_udp_block(next_rtp, taken)
        taken.update(range(rtp_port, rtp_port + UDP_BLOCK_SIZE))
        next_rtp = rtp_port + UDP_BLOCK_SIZE

        instances.append(
            ServerInstance(
                rtsp_port=rtsp_port,
                api_port=api_port,
                rtp_port=rtp_port,
                cameras=groups.get(rtsp_port, []),
                ingest=stack.ingest is not None and rtsp_port == stack.ingest.rtsp_port,
            )
        )
    return instances


def _next_free_port(start: int, taken: set[int], host: str = "") -> int:
    port = start
    while port < 65535:
        if port not in taken and _port_is_free(port, host=host):
            return port
        port += 1
    raise RuntimeError(f"no free TCP port available from {start}")


def _port_is_free(port: int, kind: int = socket.SOCK_STREAM, host: str = "") -> bool:
    """Is ``port`` free *on the address the server will actually bind*?

    ``host`` matters more than it looks. Probing the wildcard address while the
    server binds ``127.0.0.1`` (as ``apiAddress`` does) reports a held port as
    free on BSD and macOS, because ``SO_REUSEADDR`` permits binding
    ``0.0.0.0:p`` while another socket holds ``127.0.0.1:p``. MediaMTX then
    fails with "address already in use" for a port we just called available.
    """
    with socket.socket(socket.AF_INET6 if ":" in host else socket.AF_INET, kind) as sock:
        if kind == socket.SOCK_STREAM:
            sock.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
        try:
            sock.bind((host, port))
        except OSError:
            return False
    return True


def _next_free_udp_block(start: int, taken: set[int]) -> int:
    """Find a base port whose UDP block is entirely free."""
    base = start
    while base + UDP_BLOCK_SIZE < 65535:
        ports = range(base, base + UDP_BLOCK_SIZE)
        if not any(port in taken for port in ports) and all(
            _port_is_free(port, socket.SOCK_DGRAM) for port in ports
        ):
            return base
        base += UDP_BLOCK_SIZE
    raise RuntimeError(f"no free UDP port block available from {start}")


def _listen_address(host: str, port: int) -> str:
    if host in ("0.0.0.0", "::", ""):
        return f":{port}"
    if ":" in host:
        return f"[{host}]:{port}"
    return f"{host}:{port}"


def build_auth_users(
    server: ServerSpec, cameras: Iterable[CameraSpec] = (), closed: Collection[str] = ()
) -> list[dict[str, Any]]:
    """Return the ``authInternalUsers`` entries for the requested auth mode.

    Without credentials everything is anonymous. With credentials, readers must
    authenticate while anonymous publishing stays allowed from loopback only, so
    the locally spawned ffmpeg publishers never need to carry a password.

    A camera with its own ``auth`` (``cameras`` are the ones this server
    serves) is read with those credentials instead of the server's. Read
    permissions are then scoped to paths: the server's credentials, or
    anonymous readers without them, reach only the other cameras, and
    publishing is allowed from loopback only.

    Nobody may start to read the cameras named in ``closed``: MediaMTX answers
    401 to all, and keeps the readers it has.
    """
    admin_user: dict[str, Any] = {
        "user": "any",
        "pass": "",
        "ips": list(LOCALHOST_IPS),
        "permissions": [{"action": "api"}, {"action": "metrics"}, {"action": "pprof"}],
    }
    local_publisher: dict[str, Any] = {
        "user": "any",
        "pass": "",
        "ips": list(LOCALHOST_IPS),
        "permissions": [{"action": "publish"}],
    }
    open_paths: list[str] = []
    protected: dict[tuple[str, str], list[str]] = {}
    shut = False
    for camera in cameras:
        if camera.name in closed:
            shut = True
        elif camera.auth is None:
            open_paths.append(camera.path_suffix())
        else:
            key = (camera.auth.username, camera.auth.password)
            protected.setdefault(key, []).append(camera.path_suffix())

    if protected or shut:

        def on(actions: tuple[str, ...], paths: list[str]) -> list[dict[str, str]]:
            return [{"action": a, "path": p} for p in sorted(set(paths)) for a in actions]

        users = [local_publisher]
        if open_paths:
            users.append(
                {
                    "user": server.auth.username if server.auth else "any",
                    "pass": server.auth.password if server.auth else "",
                    "ips": [],
                    "permissions": on(
                        ("publish", "read", "playback") if server.auth else ("read", "playback"),
                        open_paths,
                    ),
                }
            )
        users += [
            {
                "user": user,
                "pass": password,
                "ips": [],
                "permissions": on(("read", "playback"), paths),
            }
            for (user, password), paths in sorted(protected.items())
        ]
        return [*users, admin_user]

    if server.auth is None:
        anonymous: dict[str, Any] = {
            "user": "any",
            "pass": "",
            "ips": [],
            "permissions": [
                {"action": "publish"},
                {"action": "read"},
                {"action": "playback"},
            ],
        }
        return [anonymous, admin_user]

    reader: dict[str, Any] = {
        "user": server.auth.username,
        "pass": server.auth.password,
        "ips": [],
        "permissions": [
            {"action": "publish"},
            {"action": "read"},
            {"action": "playback"},
        ],
    }
    return [local_publisher, reader, admin_user]


def render_server_config(
    instance: ServerInstance,
    server: ServerSpec,
    stack: CameraStack | None = None,
    closed: Collection[str] = (),
) -> dict[str, Any]:
    """Build the MediaMTX configuration mapping for one server instance."""
    config = {
        "logLevel": server.log_level,
        "logDestinations": ["stdout"],
        "readTimeout": server.read_timeout,
        "writeTimeout": server.write_timeout,
        "api": True,
        "apiAddress": f"{API_HOST}:{instance.api_port}",
        "metrics": False,
        "pprof": False,
        "playback": False,
        "rtsp": True,
        "rtspTransports": ["udp", "multicast", "tcp"],
        "rtspEncryption": "no",
        "rtspAddress": _listen_address(server.host, instance.rtsp_port),
        "rtpAddress": f":{instance.rtp_port}",
        "rtcpAddress": f":{instance.rtp_port + 1}",
        "multicastRTPPort": instance.rtp_port + 2,
        "multicastRTCPPort": instance.rtp_port + 3,
        "srtpAddress": f":{instance.rtp_port + 4}",
        "srtcpAddress": f":{instance.rtp_port + 5}",
        "multicastSRTPPort": instance.rtp_port + 6,
        "multicastSRTCPPort": instance.rtp_port + 7,
        "rtmp": False,
        "hls": False,
        "webrtc": False,
        "srt": False,
        "moq": False,
        "authMethod": "internal",
        "authInternalUsers": build_auth_users(server, instance.cameras, closed),
        "paths": {camera.path_suffix(): {} for camera in instance.cameras},
    }
    if instance.ingest:
        assert stack is not None and stack.ingest is not None
        ingest = stack.ingest
        local = ingest.host in {"127.0.0.1", "::1", "localhost"}
        config.update(
            rtspAddress=_listen_address(ingest.host, instance.rtsp_port),
            rtspTransports=["tcp"],
            authInternalUsers=[
                {
                    "user": "sim",
                    "pass": ingest.password,
                    "ips": list(LOCALHOST_IPS) if local else [],
                    "permissions": [{"action": "publish", "path": "~^sim/.+$"}],
                },
                {
                    "user": "any",
                    "pass": "",
                    "ips": list(LOCALHOST_IPS),
                    "permissions": [
                        {"action": "read", "path": "~^sim/.+$"},
                        {"action": "api"},
                    ],
                },
            ],
            paths={"~^sim/.+$": {}},
        )
    return config


def render_server_config_yaml(
    instance: ServerInstance, server: ServerSpec, stack: CameraStack | None = None
) -> str:
    return yaml.safe_dump(
        render_server_config(instance, server, stack), sort_keys=False, default_flow_style=False
    )


def write_server_config(
    instance: ServerInstance,
    server: ServerSpec,
    directory: Path,
    stack: CameraStack | None = None,
    closed: Collection[str] = (),
) -> Path:
    """Write the generated config for *instance* and record its path."""
    directory.mkdir(parents=True, exist_ok=True)
    path = directory / f"mediamtx-{instance.rtsp_port}.yml"
    config = render_server_config(instance, server, stack, closed)
    # Replaced atomically: MediaMTX watches this file and would otherwise be
    # able to reload a half-written config while serving.
    fd, temporary = tempfile.mkstemp(dir=directory, prefix=f".{path.name}.")
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as stream:
            os.fchmod(stream.fileno(), 0o600)
            stream.write(yaml.safe_dump(config, sort_keys=False, default_flow_style=False))
        os.replace(temporary, path)
    except BaseException:
        Path(temporary).unlink(missing_ok=True)
        raise
    instance.config_path = path
    instance.users = config["authInternalUsers"]
    return path


class MediaMTXAPIError(RuntimeError):
    """A MediaMTX control API call failed."""


class MediaMTXClient:
    """The few MediaMTX API operations vcam needs; deliberately not a proxy.

    The API listens on loopback only and is never reachable through the vcam
    control API: callers get these narrowly scoped methods and nothing else.
    """

    def __init__(self, api_url: str, timeout: float = 3.0) -> None:
        self.api_url = api_url
        self.timeout = timeout

    def _call(self, method: str, route: str, body: Any = None) -> tuple[int, Any]:
        data = json.dumps(body).encode() if body is not None else None
        request = Request(
            f"{self.api_url}{route}",
            data=data,
            method=method,
            headers={"Content-Type": "application/json"} if data is not None else {},
        )
        try:
            with _API_OPENER.open(request, timeout=self.timeout) as response:
                status, raw = response.status, response.read()
        except HTTPError as exc:
            status, raw = exc.code, exc.read()
        except (URLError, TimeoutError, OSError, HTTPException) as exc:
            # HTTPException: it stopped in the middle of its answer.
            raise MediaMTXAPIError(f"MediaMTX API unreachable: {exc}") from exc
        try:
            payload = json.loads(raw.decode("utf-8", errors="replace")) if raw else None
        except json.JSONDecodeError:
            payload = None
        return status, payload

    def list_paths(self) -> dict[str, dict[str, Any]]:
        """Active paths by name, including their ``ready`` flag and readers."""
        status, payload = self._call("GET", "/v3/paths/list?itemsPerPage=10000")
        if (
            status != 200
            or not isinstance(payload, dict)
            or not isinstance(payload.get("items"), list)
        ):
            raise MediaMTXAPIError(f"listing paths failed (HTTP {status})")
        return {
            item["name"]: item
            for item in payload.get("items", [])
            if isinstance(item, dict) and isinstance(item.get("name"), str)
        }

    def add_path(self, name: str) -> None:
        """Declare a path; idempotent."""
        status, payload = self._call("POST", f"/v3/config/paths/add/{quote(name, safe='')}", {})
        if status == 200 or (status == 400 and "already exists" in _api_error(payload)):
            return
        raise MediaMTXAPIError(f"adding path {name!r} failed (HTTP {status})")

    def set_users(self, users: list[dict[str, Any]]) -> None:
        """Replace ``authInternalUsers``; sessions already open stay connected."""
        status, _ = self._call("PATCH", "/v3/config/global/patch", {"authInternalUsers": users})
        if status != 200:
            raise MediaMTXAPIError(f"updating reader credentials failed (HTTP {status})")

    def list_sessions(self) -> list[dict[str, Any]]:
        """The RTSP sessions, publishers and readers, with their counters."""
        status, payload = self._call("GET", "/v3/rtspsessions/list?itemsPerPage=10000")
        if (
            status != 200
            or not isinstance(payload, dict)
            or not isinstance(payload.get("items"), list)
        ):
            raise MediaMTXAPIError(f"listing RTSP sessions failed (HTTP {status})")
        return [item for item in payload["items"] if isinstance(item, dict)]

    def kick_readers(self, paths: set[str]) -> int:
        """Disconnect the RTSP sessions reading ``paths``; returns how many."""
        kicked = 0
        for item in self.list_sessions():
            if item.get("path") not in paths:
                continue
            if item.get("state") != "read" or not isinstance(item.get("id"), str):
                continue
            status, _ = self._call("POST", f"/v3/rtspsessions/kick/{quote(item['id'], safe='')}")
            if status not in (200, 404):
                raise MediaMTXAPIError(f"disconnecting a reader failed (HTTP {status})")
            kicked += status == 200
        return kicked

    def delete_path(self, name: str) -> None:
        """Remove a path and disconnect its clients; idempotent."""
        status, _ = self._call("DELETE", f"/v3/config/paths/delete/{quote(name, safe='')}")
        if status not in (200, 404):
            raise MediaMTXAPIError(f"deleting path {name!r} failed (HTTP {status})")


def _api_error(payload: Any) -> str:
    return str(payload.get("error", "")) if isinstance(payload, dict) else ""
