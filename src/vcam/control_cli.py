"""CLI commands that drive a running ``vcam run --control`` instance.

Every command here talks to the control API. Discovery finds the instance
that owns a config file through its private descriptor and proves it is the
same process (instance id and config path) before sending anything. An
explicit ``--endpoint`` (or ``VCAM_ENDPOINT``) never falls back to editing YAML
offline or running a diagnostic locally, and is never combined with a local
config file.

Against an engine that serves control API v2 and owns a ``version: 2`` config,
camera, scene and config commands go through ``/api/v2``
(:mod:`vcam.control_client_v2`): cameras are addressed by ID, and changes can be
previewed (``--dry-run``) and must acknowledge restarts of anything else
(``--allow-disruption``). Otherwise they use v1, as before.
"""

from __future__ import annotations

import json
import os
import ssl
import time
import uuid
from collections.abc import Iterator
from contextlib import contextmanager
from pathlib import Path
from typing import Annotated, Any, cast
from urllib.parse import quote

import typer
import yaml
from rich.console import Console
from rich.markup import escape
from rich.table import Table

from .config import find_default_config
from .control_cli_plan import print_plan
from .control_client import ControlClient, ControlClientError
from .control_client_v2 import Action, ControlClientV2, served_versions
from .errors import SupervisorError
from .sources import display_source, is_input_ref, parse_input_ref, parse_source

console = Console()
error_console = Console(stderr=True)

# The control API major used to verify an engine (`api_version` in GET /status).
# Engines that also serve v2 say so in `api_versions` there; see Remote.v2.
SUPPORTED_API_VERSION = 1
TOKEN_FILE_ENV = "VCAM_CONTROL_TOKEN_FILE"
# The first of these that is set and non-empty names an explicit endpoint.
ENDPOINT_ENVS = ("VCAM_ENDPOINT", "VCAM_CONTROL_ENDPOINT")


def _fail(message: str, code: int = 1) -> typer.Exit:
    # Server messages and error codes contain brackets that Rich would eat as markup.
    error_console.print(f"[bold red]error:[/] {escape(message)}")
    return typer.Exit(code)


ConfigOption = Annotated[
    Path | None,
    typer.Option("--config", "-c", help="YAML config the running instance owns."),
]
# Host diagnostics describe a machine, so a config only selects an engine when given explicitly.
BackendConfigOption = Annotated[
    Path | None,
    typer.Option(
        "--config",
        "-c",
        help=(
            "Run on the engine that owns this YAML config (a running `vcam run --control`) "
            "instead of on this machine; it never falls back to this machine."
        ),
    ),
]
EndpointOption = Annotated[
    str | None,
    typer.Option(
        "--endpoint",
        help=(
            "Control API URL of a remote engine (default: $VCAM_ENDPOINT or "
            "$VCAM_CONTROL_ENDPOINT). Skips discovery, never falls back to local files, "
            "and needs --token-file."
        ),
    ),
]
TokenFileOption = Annotated[
    Path | None,
    typer.Option(
        "--token-file",
        envvar=TOKEN_FILE_ENV,
        help="Private file holding the bearer token (never pass the token itself).",
    ),
]
CaFileOption = Annotated[
    Path | None,
    typer.Option("--ca-file", help="CA bundle that signs an HTTPS control endpoint."),
]
JsonOption = Annotated[bool, typer.Option("--json", help="Print raw JSON.")]
WaitOption = Annotated[
    bool,
    typer.Option("--wait/--no-wait", help="Wait for the operation to finish (default: wait)."),
]
PortOption = Annotated[
    int | None,
    typer.Option("--port", "-p", help="RTSP port of the camera (needed if the name repeats)."),
]
DisruptionOption = Annotated[
    bool,
    typer.Option(
        "--allow-disruption",
        "--yes",
        help="Acknowledge that every stream restarts or stops.",
    ),
]
ChangeDisruptionOption = Annotated[
    bool,
    typer.Option(
        "--allow-disruption",
        "--yes",
        help="Acknowledge restarting other cameras, replays, scenes or servers (v2 config).",
    ),
]
DryRunOption = Annotated[
    bool,
    typer.Option("--dry-run", help="Show what would change and restart; change nothing (v2)."),
]


# ---------------------------------------------------------------------------
# Connection
# ---------------------------------------------------------------------------


class Remote:
    """A verified connection to one controlled vcam instance."""

    def __init__(
        self,
        client: ControlClient,
        status: dict[str, Any],
        *,
        explicit: bool = False,
        v2: ControlClientV2 | None = None,
    ) -> None:
        self.client = client
        self.status = status
        # The caller named this endpoint, so it may be another host: local paths
        # and files mean nothing there and must reach it exactly as typed.
        self.explicit = explicit
        # Set when the same, verified instance also serves /api/v2.
        self.v2 = v2
        self._v2_config: bool | None = None

    @property
    def v2_config(self) -> bool:
        """Change this engine through /api/v2: it accepts v2 writes and owns a v2 config.

        On a v1 config the v2 write endpoints answer ``409 config_version_mismatch``
        and the v1 ones keep working, so v1 stays the route there.
        """
        if self._v2_config is None:
            self._v2_config = False
            if self.v2 is not None and "v2-writes" in self.v2.capabilities:
                try:
                    self._v2_config = self.v2.config().get("version") == 2
                except ControlClientError as exc:
                    # A config file broken on disk must not take down the
                    # commands needed to look around while fixing it. v1 is
                    # safe here: its writes refuse a version 2 file.
                    error_console.print(
                        f"warning: cannot read the config through v2 ({exc} [{exc.code}]); using v1"
                    )
        return self._v2_config

    def require_v2(self, what: str) -> ControlClientV2:
        """The v2 client, or a clear failure for a command that only exists in v2."""
        if self.v2 is None:
            raise _fail(f"{what} needs an engine that serves control API v2; upgrade vcam there", 2)
        if not self.v2_config:
            raise _fail(
                f"{what} needs a version 2 config; migrate it with `vcam config migrate`", 2
            )
        return self.v2

    @property
    def ephemeral(self) -> bool:
        """An instance started without a config file: every change is runtime-only."""
        config = self.status.get("config")
        return isinstance(config, dict) and config.get("path") is None

    def get(self, path: str) -> Any:
        return self.client.request("GET", path)

    def write(
        self,
        method: str,
        path: str,
        payload: Any = None,
        *,
        revision: str | None = None,
        wait: bool = True,
        timeout: float = 120,
    ) -> dict[str, Any]:
        """Submit a write and (by default) wait for its definitive outcome."""
        op = self.client.request(
            method, path, payload, revision=revision, idempotency_key=uuid.uuid4().hex
        )
        if not wait or not isinstance(op, dict) or "id" not in op:
            return op
        return self.client.wait(op["id"], timeout=timeout)


def _ssl_context(ca_file: Path | str | None) -> ssl.SSLContext | None:
    if ca_file is None:
        return None
    try:
        return ssl.create_default_context(cafile=str(ca_file))
    except (OSError, ssl.SSLError) as exc:
        raise _fail(f"cannot load CA file {ca_file}: {exc}") from exc


def _read_token(path: Path) -> str:
    from .control import read_token_file

    try:
        return read_token_file(path)
    except SupervisorError as exc:
        raise _fail(f"{exc} ({path})") from exc


def _verified_status(status: Any, where: str) -> dict[str, Any]:
    """Accept only a status from a control API this client can safely drive.

    Anything uncertain (wrong shape, no version, another major, no identity) is
    an error: a command must never reach a server we cannot identify.
    """
    if not isinstance(status, dict):
        raise _fail(f"{where} did not answer like a vcam control API; refusing to send commands")
    version = status.get("api_version")
    if type(version) is not int:
        raise _fail(f"{where} did not report a control API version; refusing to send commands")
    if version != SUPPORTED_API_VERSION:
        raise _fail(
            f"{where} speaks control API v{version}; this vcam supports "
            f"v{SUPPORTED_API_VERSION}. Use a matching vcam.",
            2,
        )
    instance = status.get("instance_id")
    if not isinstance(instance, str) or not instance:
        raise _fail(f"{where} did not identify its instance; refusing to send commands")
    return status


def _same_path(reported: Any, expected: Path) -> bool:
    if not isinstance(reported, str) or not reported:
        return False
    try:
        return Path(reported).resolve() == expected
    except (OSError, RuntimeError, ValueError):
        return False


def discover(config: Path | None, *, required: bool) -> Remote | None:
    """Connect to the instance that controls ``config``.

    Returns None (when not ``required``) only if no live instance claims the
    config: then offline YAML edits are safe. A claimed but unreachable or
    mismatched instance is always an error, never an offline fallback.
    """
    from .control import pid_alive, read_descriptor

    path = config or find_default_config()
    if path is None:
        if required:
            raise _fail("no config file found. Pass --config or --endpoint.")
        return None
    path = path.resolve()
    try:
        descriptor = read_descriptor(path)
    except SupervisorError as exc:
        raise _fail(str(exc)) from exc
    if descriptor is None or not pid_alive(descriptor.get("pid")):
        if required:
            raise _fail(f"no running `vcam run --control` instance owns {path}")
        return None

    token = _read_token(Path(descriptor["token_file"]))
    client = _client(descriptor["endpoint"], token, descriptor.get("ca_file"))
    where = f"the endpoint advertised for {path}"
    status = _verified_status(_call(lambda: client.request("GET", "status")), where)
    config_status = status.get("config")
    if status["instance_id"] != descriptor["instance_id"] or not _same_path(
        config_status.get("path") if isinstance(config_status, dict) else None, path
    ):
        raise _fail(f"{where} is not the instance that owns it; refusing to send commands")
    return Remote(client, status, v2=_attach_v2(client, status, where))


def _attach_v2(client: ControlClient, status: dict[str, Any], where: str) -> ControlClientV2 | None:
    """The v2 client for a verified v1 instance that also serves v2, else None.

    Its v2 status must name the same instance: a command must never reach an
    engine other than the one that was verified.
    """
    if 2 not in served_versions(status):
        return None
    v2 = ControlClientV2.from_client(client)
    answer = _call(v2.status)
    if answer.get("instance_id") != status["instance_id"]:
        raise _fail(f"{where} answered as another instance on /api/v2; refusing to send commands")
    return v2


def _client(endpoint: str, token: str, ca_file: Path | str | None) -> ControlClient:
    try:
        return ControlClient(endpoint, token=token, ssl_context=_ssl_context(ca_file))
    except ValueError as exc:
        raise _fail(str(exc)) from exc


def _explicit_endpoint(endpoint: str | None) -> tuple[str, str] | None:
    """The endpoint the caller named and where it came from, or None to use discovery.

    ``--endpoint`` wins over the environment. An empty variable names nothing,
    like an unset one, but an empty ``--endpoint ""`` is an explicit (invalid)
    choice. This is resolved here rather than by the option parser so the origin
    is known exactly and no parser internals are needed.
    """
    if endpoint is not None:
        return endpoint, "--endpoint"
    for name in ENDPOINT_ENVS:
        value = os.environ.get(name)
        if value:
            return value, f"${name}"
    return None


def _reject_local_selectors(config: Path | None, offline: bool, origin: str) -> None:
    """An explicit endpoint names its own engine, so local files and modes cannot apply."""
    remedy = f"unset {origin[1:]}" if origin.startswith("$") else "drop --endpoint"
    for given, option in ((offline, "--offline"), (config is not None, "--config")):
        if given:
            raise _fail(
                f"{option} cannot be combined with an explicit endpoint ({origin}), which never "
                f"uses local files; drop {option} or {remedy}",
                2,
            )


def _connect_endpoint(endpoint: str, token_file: Path | None, ca_file: Path | None) -> Remote:
    if not endpoint.strip():
        raise _fail("the control endpoint is empty", 2)
    if token_file is None:
        raise _fail(f"an explicit endpoint needs --token-file (or ${TOKEN_FILE_ENV})", 2)
    client = _client(endpoint, _read_token(token_file), ca_file)
    where = f"the endpoint {client.base_url}"
    status = _verified_status(_call(lambda: client.request("GET", "status")), where)
    return Remote(client, status, explicit=True, v2=_attach_v2(client, status, where))


def target(
    config: Path | None,
    endpoint: str | None,
    token_file: Path | None,
    ca_file: Path | None,
    *,
    offline: bool = False,
) -> Remote | None:
    """Choose the engine a command that can also work offline should talk to.

    An explicit endpoint always wins and never falls back to anything local.
    None means no live owner holds the local config (or ``--offline``), so the
    caller may act on the YAML file.
    """
    named = _explicit_endpoint(endpoint)
    if named is not None:
        url, origin = named
        _reject_local_selectors(config, offline, origin)
        return _connect_endpoint(url, token_file, ca_file)
    if offline:
        return None
    return discover(config, required=False)


def connect(
    config: Path | None,
    endpoint: str | None,
    token_file: Path | None,
    ca_file: Path | None,
) -> Remote:
    """Connect for a command that has no offline form: failing to find an engine is an error."""
    named = _explicit_endpoint(endpoint)
    if named is not None:
        url, origin = named
        _reject_local_selectors(config, False, origin)
        return _connect_endpoint(url, token_file, ca_file)
    remote = discover(config, required=True)
    assert remote is not None
    return remote


def backend(
    config: Path | None,
    endpoint: str | None,
    token_file: Path | None,
    ca_file: Path | None,
) -> Remote | None:
    """Where a host diagnostic (`probe`, `doctor`) runs: None means on this machine.

    A diagnostic describes the machine it runs on, so it stays local even when an
    engine owns the default config. Only an explicit selector (``--endpoint``,
    the environment, or ``--config``) moves it to an engine, and then it never
    falls back to running locally.
    """
    if config is None and _explicit_endpoint(endpoint) is None:
        return None
    return connect(config, endpoint, token_file, ca_file)


def _call(fn: Any) -> Any:
    try:
        return fn()
    except ControlClientError as exc:
        raise _client_failure(exc) from exc


def _client_failure(exc: ControlClientError) -> typer.Exit:
    if exc.code == "disruption_required":
        plan = exc.details.get("plan")
        if isinstance(plan, dict):
            print_plan(plan, error_console)
        # The engine's message speaks to API callers (allow_disruption=true);
        # say it in the CLI's own terms.
        return _fail(
            "this change restarts more than it edits (plan above); "
            "preview with --dry-run, then rerun with --allow-disruption",
            2,
        )
    if any(error.get("code") == "devices_disabled" for error in _rows(exc.details.get("errors"))):
        from .control_cli_media import ENABLE_DEVICES

        return _fail(f"{exc}; {ENABLE_DEVICES}", 2)
    if exc.code == "config_version_mismatch":
        return _fail(f"{exc}; migrate the config with `vcam config migrate`", 2)
    if exc.code == "revision_mismatch":
        return _fail(f"{exc}; the config changed while this command ran; run it again", 2)
    if exc.code in {"disruption_not_acknowledged", "full_apply_required"}:
        hint = (
            "rerun with --allow-disruption"
            if exc.code == "disruption_not_acknowledged"
            else "preview it with `vcam config plan FILE`, then `vcam config apply FILE`"
        )
        return _fail(f"{exc}; {hint}", 2)
    message = f"{exc} [{exc.code}]"
    details = exc.details
    if details.get("config_persisted") and not details.get("applied"):
        message += (
            "\nthe change was saved to the config file but is NOT running; "
            "fix the cause, then retry with `vcam config reload --apply` "
            "(or `vcam camera start NAME` for one camera)"
        )
    extra = {k: v for k, v in details.items() if k not in {"config_persisted", "applied"}}
    if extra:
        message += "\n" + json.dumps(extra, indent=2, default=str)
    return _fail(message)


@contextmanager
def _handled() -> Iterator[None]:
    try:
        yield
    except ControlClientError as exc:
        raise _client_failure(exc) from exc


def _emit(data: Any) -> None:
    print(json.dumps(data, indent=2, default=str))


# ---------------------------------------------------------------------------
# Rendering
# ---------------------------------------------------------------------------


def _cell(value: Any) -> str:
    # Table cells are Rich markup; URLs, sources and names can contain brackets.
    return escape("" if value is None else str(value))


def print_cameras(cameras: list[dict[str, Any]], title: str = "Cameras") -> None:
    table = Table(title=title, title_justify="left")
    for column in ("port", "camera", "enabled", "state", "url", "source"):
        table.add_column(column, overflow="fold")
    for camera in cameras:
        table.add_row(
            _cell(camera.get("port")),
            _cell(camera.get("name")),
            "yes" if camera.get("enabled") else "no",
            _cell(camera.get("state")),
            _cell(camera.get("url")),
            _cell(camera.get("source")),
        )
    console.print(table)


def print_replays(replays: list[dict[str, Any]], title: str = "Capture replays") -> None:
    table = Table(title=title, title_justify="left")
    for column in ("port", "replay", "enabled", "state", "url"):
        table.add_column(column, overflow="fold")
    for replay in replays:
        table.add_row(
            _cell(replay.get("port")),
            _cell(replay.get("name")),
            "yes" if replay.get("enabled") else "no",
            _cell(replay.get("state")),
            _cell(replay.get("url")),
        )
    console.print(table)


def _print_operation(remote: Remote, op: dict[str, Any], verb: str) -> None:
    status = op.get("status")
    if status == "succeeded":
        result = op.get("result") or {}
        mode = result.get("mode")
        suffix = f" ({escape(str(mode))})" if mode else ""
        if remote.ephemeral:
            suffix += " (runtime only: this instance has no config file, nothing was saved)"
        console.print(f"[green]{escape(verb)}[/]{suffix}")
    else:
        console.print(
            f"{escape(verb)}: operation {escape(str(op.get('id')))} is {escape(str(status))}"
        )


def print_added(name: str, op: dict[str, Any]) -> None:
    """Say what an online add did, from the operation's own truthful flags."""
    label = f"[bold]{escape(name)}[/]"
    status = op.get("status")
    if status != "succeeded":
        console.print(
            f"adding {label}: operation {escape(str(op.get('id')))} is {escape(str(status))}"
        )
    elif op.get("config_persisted"):
        console.print(f"added {label} to the running instance and its config")
    else:
        console.print(
            f"added {label} to the running instance (runtime only: no config file was changed)"
        )


def _mapping(value: Any) -> dict[str, Any]:
    return value if isinstance(value, dict) else {}


def _rows(value: Any) -> list[Any]:
    return value if isinstance(value, list) else []


def _stream_urls(camera: dict[str, Any]) -> str:
    state = _mapping(camera.get("state"))
    streams = _rows(state.get("streams"))
    return " ".join(str(s["url"]) for s in streams if isinstance(s, dict) and s.get("url"))


def print_cameras_v2(cameras: list[dict[str, Any]]) -> None:
    table = Table(title="Cameras", title_justify="left")
    for column in ("id", "name", "enabled", "status", "scene", "streams", "urls"):
        table.add_column(column, overflow="fold")
    for camera in cameras:
        state = _mapping(camera.get("state"))
        streams = _rows(camera.get("streams"))
        table.add_row(
            _cell(camera.get("id")),
            _cell(camera.get("name")),
            "yes" if camera.get("enabled", True) else "no",
            _cell(state.get("status")),
            _cell(camera.get("scene")),
            _cell(", ".join(str(s.get("name")) for s in streams if isinstance(s, dict))),
            _cell(_stream_urls(camera)),
        )
    console.print(table)


def print_scenes(scenes: list[dict[str, Any]]) -> None:
    table = Table(title="Scenes", title_justify="left")
    for column in ("scene", "status", "cameras", "replays", "fps"):
        table.add_column(column, overflow="fold")
    for scene in scenes:
        state = _mapping(scene.get("state"))
        table.add_row(
            _cell(scene.get("id")),
            _cell(state.get("status")),
            _cell(", ".join(str(c) for c in scene.get("cameras") or [])),
            _cell(", ".join(str(r) for r in scene.get("replays") or [])),
            _cell(state.get("fps")),
        )
    console.print(table)


# ---------------------------------------------------------------------------
# Top-level commands against a running engine: list, urls, show, probe, doctor
# ---------------------------------------------------------------------------


def _items(data: Any, key: str) -> list[dict[str, Any]]:
    """The list of objects under ``key``, or a clear failure if the engine answered oddly."""
    items = data.get(key) if isinstance(data, dict) else None
    if not isinstance(items, list) or not all(isinstance(item, dict) for item in items):
        raise _fail(f"the engine returned an unexpected {key} response")
    return items


def _urls_path(host: str | None, include_disabled: bool) -> str:
    query = []
    if host:
        query.append(f"host={quote(host, safe='')}")
    if include_disabled:
        query.append("include_disabled=true")
    return "urls" + ("?" + "&".join(query) if query else "")


def _readdress(cameras: list[dict[str, Any]], replays: list[dict[str, Any]], links: Any) -> None:
    """Show the listed streams under the host the caller asked for.

    The engine validates the host and builds the URLs; the client only swaps
    them in, matching streams by kind, port and name.
    """
    streams = links.get("streams") if isinstance(links, dict) else None
    if not isinstance(streams, list):
        raise _fail("the engine returned an unexpected urls response")
    addressed = {
        (stream.get("kind"), stream.get("port"), stream.get("name")): stream.get("url")
        for stream in streams
        if isinstance(stream, dict)
    }
    for kind, rows in (("camera", cameras), ("replay", replays)):
        for row in rows:
            url = addressed.get((kind, row.get("port"), row.get("name")))
            if isinstance(url, str):
                row["url"] = url


def network_rows(cameras: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """The faulted copy of each stream that has one, from the v2 cameras' state."""
    rows: list[dict[str, Any]] = []
    for camera in cameras:
        for stream in _rows(_mapping(camera.get("state")).get("streams")):
            network = stream.get("network") if isinstance(stream, dict) else None
            if isinstance(network, dict):
                rows.append({"camera": camera.get("id"), "stream": stream.get("name"), **network})
    return rows


def print_network_copies(rows: list[dict[str, Any]]) -> None:
    table = Table(title="Network copies", title_justify="left")
    for column in ("camera", "stream", "status", "readers", "sent", "dropped", "url"):
        table.add_column(column, overflow="fold")
    for row in rows:
        links = [link for link in row.get("connections") or [] if isinstance(link, dict)]
        table.add_row(
            _cell(row.get("camera")),
            _cell(row.get("stream")),
            _cell(row.get("status")),
            _cell(row.get("readers")),
            _cell(sum(int(link.get("sent") or 0) for link in links)),
            _cell(sum(int(link.get("dropped") or 0) for link in links)),
            _cell(row.get("url")),
        )
    console.print(table)


def list_online(remote: Remote, host: str | None, as_json: bool) -> None:
    """`vcam list` against a running engine: live state, not only the file."""
    with _handled():
        cameras = remote.get("cameras")
        replays = remote.get("replays")
        links = remote.get(_urls_path(host, True)) if host else None
        copies = network_rows(remote.v2.cameras()) if remote.v2_config and remote.v2 else []
    camera_rows = _items(cameras, "cameras")
    replay_rows = _items(replays, "replays")
    if links is not None:
        _readdress(camera_rows, replay_rows, links)
    if as_json:
        _emit(
            {
                "revision": cameras.get("revision"),
                "cameras": camera_rows,
                "replays": replay_rows,
                **({"network": copies} if copies else {}),
            }
        )
        return
    print_cameras(camera_rows)
    if replay_rows:
        print_replays(replay_rows)
    if copies:
        print_network_copies(copies)


def urls_online(remote: Remote, host: str | None, all_cameras: bool, as_json: bool) -> None:
    """`vcam urls` against a running engine. These URLs never carry credentials."""
    with _handled():
        data = remote.get(_urls_path(host, all_cameras))
    urls = data.get("urls") if isinstance(data, dict) else None
    if not isinstance(urls, list) or not all(isinstance(url, str) for url in urls):
        raise _fail("the engine returned an unexpected urls response")
    if as_json:
        _emit(data)
        return
    for url in urls:
        print(url)


def show_online(remote: Remote, as_json: bool) -> None:
    """`vcam show` against a running engine (redacted: raw YAML is never served)."""
    with _handled():
        data = remote.get("config")
    if not isinstance(data, dict) or not isinstance(data.get("effective"), dict):
        raise _fail("the engine returned an unexpected config response")
    if as_json:
        _emit(data)
    else:
        print_config(data)


def _number(value: Any) -> float | None:
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        return None
    return float(value) or None


def print_probe(title: str, info: dict[str, Any]) -> None:
    """Render media properties in the diagnostics API's shape (local and remote probes)."""
    width, height = info.get("width"), info.get("height")
    fps, duration, bitrate = (_number(info.get(key)) for key in ("fps", "duration", "bitrate"))
    table = Table(title=escape(title), title_justify="left")
    table.add_column("property", style="bold")
    table.add_column("value")
    table.add_row("codec", _cell(info.get("codec") or "-"))
    table.add_row("resolution", f"{width}x{height}" if width and height else "-")
    table.add_row("fps", f"{fps:.3f}" if fps else "-")
    table.add_row("duration", f"{duration:.2f}s" if duration else "-")
    table.add_row("bitrate", f"{int(bitrate) // 1000} kbit/s" if bitrate else "-")
    table.add_row("pixel format", _cell(info.get("pix_fmt") or "-"))
    table.add_row("audio track", "yes" if info.get("has_audio") else "no")
    table.add_row("auto mode", _cell(info.get("auto_mode") or "-"))
    console.print(table)


def probe_remote(remote: Remote, source: str, as_json: bool) -> None:
    """Probe ``source`` on the engine. It is resolved there, never against this machine."""
    if not source.strip():
        raise _fail("the source is empty", 2)
    with _handled():
        info = remote.client.request("POST", "diagnostics/probe", {"source": source})
    if not isinstance(info, dict):
        raise _fail("the engine returned an unexpected probe response")
    if as_json:
        _emit(info)
        return
    try:
        title = display_source(source)
    except ValueError:
        title = "source"
    print_probe(title, info)


def doctor_remote(remote: Remote, as_json: bool) -> None:
    """Check the engine's own tools. Exits 1 when the engine reports a problem."""
    with _handled():
        report = remote.client.request("POST", "diagnostics/doctor", {})
    tools = report.get("tools") if isinstance(report, dict) else None
    if not isinstance(tools, dict) or not isinstance(report.get("ok"), bool):
        raise _fail("the engine returned an unexpected doctor response")
    if as_json:
        _emit(report)
    else:
        console.print(f"[dim]checked on the engine at {escape(remote.client.base_url)}[/]")
        for tool in ("ffmpeg", "ffprobe", "mediamtx"):
            if tools.get(tool) is True:
                console.print(f"[green]OK[/]   {tool}: found on the engine")
            else:
                console.print(f"[red]MISS[/] {tool}: not found on the engine")
        pcap = report.get("pcap_backend")
        if pcap:
            console.print(f"[green]OK[/]   pcap backend: {escape(str(pcap))}")
        else:
            console.print("[yellow]WARN[/] pcap backend: not available on the engine")
        from .control_cli_media import print_encoders  # it imports this module

        print_encoders(report.get("encoders"))
    if not report["ok"]:
        raise typer.Exit(1)


# ---------------------------------------------------------------------------
# Camera lookup
# ---------------------------------------------------------------------------


def _find_camera(remote: Remote, name: str, port: int | None) -> tuple[dict[str, Any], str]:
    with _handled():
        listing = remote.get("cameras")
    matches = [
        c for c in listing["cameras"] if c["name"] == name and (port is None or c["port"] == port)
    ]
    if not matches:
        where = f" on port {port}" if port is not None else ""
        raise _fail(f"no camera named {name!r}{where}")
    if len(matches) > 1:
        ports = ", ".join(str(c["port"]) for c in matches)
        raise _fail(f"{name!r} exists on several ports ({ports}); pass --port")
    return matches[0], listing["revision"]


def _camera_path(camera: dict[str, Any], suffix: str = "") -> str:
    from urllib.parse import quote

    return f"cameras/{camera['port']}/{quote(camera['name'], safe='')}{suffix}"


def _parse_assignment(value: str) -> tuple[list[str], Any]:
    key, sep, raw = value.partition("=")
    if not sep or not key:
        raise _fail(f"expected KEY=VALUE, got {value!r}")
    try:
        parsed = yaml.safe_load(raw) if raw else ""
    except yaml.YAMLError as exc:
        raise _fail(f"invalid value for {key}: {exc}") from exc
    return key.split("."), parsed


def build_patch(sets: list[str], unsets: list[str]) -> dict[str, Any]:
    """Turn ``a.b=value`` assignments into an RFC 7396 merge patch."""
    patch: dict[str, Any] = {}
    items = [_parse_assignment(v) for v in sets] + [(k.split("."), None) for k in unsets]
    for path, value in items:
        node = patch
        for part in path[:-1]:
            child = node.setdefault(part, {})
            if not isinstance(child, dict):
                raise _fail(f"conflicting assignments for {'.'.join(path)}")
            node = child
        node[path[-1]] = value
    return patch


def _merge(base: dict[str, Any], patch: dict[str, Any]) -> dict[str, Any]:
    for key, value in patch.items():
        if isinstance(value, dict) and isinstance(base.get(key), dict):
            _merge(base[key], value)
        else:
            base[key] = value
    return base


def _find_camera_v2(remote: Remote, ref: str, port: int | None) -> dict[str, Any]:
    """A v2 camera by ID, or by display name when exactly one camera has it."""
    assert remote.v2 is not None
    with _handled():
        cameras = remote.v2.cameras()
    if port is not None:
        cameras = [c for c in cameras if c.get("port") == port]
    for camera in cameras:
        if camera.get("id") == ref:
            return camera
    named = [c for c in cameras if c.get("name") == ref]
    if len(named) == 1:
        return named[0]
    if named:
        ids = ", ".join(str(c.get("id")) for c in named)
        raise _fail(f"several cameras are named {ref!r} ({ids}); pass the camera ID")
    where = f" on port {port}" if port is not None else ""
    raise _fail(f"no camera with ID or name {ref!r}{where}")


def _report_change(
    remote: Remote, result: dict[str, Any], verb: str, *, dry_run: bool, as_json: bool
) -> None:
    """Print a v2 change: its plan for a dry run, else its operation."""
    if as_json:
        _emit(result)
    elif dry_run:
        print_plan(result, console)
        console.print(
            f"[dim]dry run: nothing changed (plan {escape(str(result.get('plan_id')))})[/]"
        )
    else:
        _print_operation(remote, result, verb)


def _no_dry_run_in_v1(dry_run: bool) -> None:
    if dry_run:
        raise _fail("--dry-run needs a version 2 config on an engine that serves control API v2", 2)


# ---------------------------------------------------------------------------
# status
# ---------------------------------------------------------------------------


def status(
    config: ConfigOption = None,
    endpoint: EndpointOption = None,
    token_file: TokenFileOption = None,
    ca_file: CaFileOption = None,
    as_json: JsonOption = False,
) -> None:
    """Show the state of a running controlled instance."""
    remote = connect(config, endpoint, token_file, ca_file)
    data = remote.status
    if as_json:
        _emit(data)
        return
    cfg = data.get("config") or {}
    counts = data.get("counts") or {}
    console.print(f"instance  {data.get('instance_id')} (pid {data.get('pid')})")
    console.print(f"engine    {(data.get('engine') or {}).get('state')}")
    console.print(f"config    {cfg.get('path') or '(none: ephemeral, changes are runtime-only)'}")
    console.print(f"revision  {str(cfg.get('revision'))[:12]}")
    if cfg.get("pending_reload"):
        console.print("[yellow]the config file changed on disk; run `vcam config reload`[/]")
    v2_cameras = _v2_cameras_or_none(remote)
    if v2_cameras is None:
        console.print(
            f"cameras   {counts.get('running', 0)} running of {counts.get('enabled', 0)} enabled "
            f"({counts.get('cameras', 0)} declared), "
            f"{counts.get('replays', 0)} replays"
        )
    else:
        # The engine counts what it publishes (one entry per stream); on a
        # version 2 config a camera can publish several streams.
        enabled = [c for c in v2_cameras if c.get("enabled", True)]
        running = [c for c in enabled if _mapping(c.get("state")).get("status") == "running"]
        # Counted from the cameras, so the exact streams of capture cameras,
        # which the capture server serves, count too.
        streams = [
            stream
            for camera in enabled
            for stream in _mapping(camera.get("state")).get("streams") or []
            if _mapping(stream).get("status") == "running"
        ]
        console.print(
            f"cameras   {len(running)} running of {len(enabled)} enabled "
            f"({len(v2_cameras)} declared), "
            f"{len(streams)} streams running, "
            f"{counts.get('replays', 0)} replays"
        )
    for server in data.get("servers") or []:
        state = "running" if server.get("running") else "down"
        console.print(f"server    :{server.get('port')} {state}")
    versions = ", ".join(f"v{v}" for v in served_versions(data)) or "v1"
    route = " (this CLI changes it through v2)" if remote.v2_config else ""
    console.print(f"api       {versions}{route}")


def _v2_cameras_or_none(remote: Remote) -> list[dict[str, Any]] | None:
    if not remote.v2_config or remote.v2 is None:
        return None
    try:
        return remote.v2.cameras()
    except ControlClientError:
        return None


# ---------------------------------------------------------------------------
# camera
# ---------------------------------------------------------------------------

camera_app = typer.Typer(
    no_args_is_help=True, help="Manage cameras on a running controlled instance."
)


@camera_app.command("list")
def camera_list(
    config: ConfigOption = None,
    endpoint: EndpointOption = None,
    token_file: TokenFileOption = None,
    ca_file: CaFileOption = None,
    as_json: JsonOption = False,
) -> None:
    """List cameras with their live state."""
    remote = connect(config, endpoint, token_file, ca_file)
    if remote.v2_config:
        assert remote.v2 is not None
        with _handled():
            cameras = remote.v2.cameras()
        _emit({"cameras": cameras}) if as_json else print_cameras_v2(cameras)
        return
    with _handled():
        data = remote.get("cameras")
    if as_json:
        _emit(data)
    else:
        print_cameras(data["cameras"])


@camera_app.command("get")
def camera_get(
    name: Annotated[str, typer.Argument(help="Camera name (v2: camera ID or name).")],
    port: PortOption = None,
    config: ConfigOption = None,
    endpoint: EndpointOption = None,
    token_file: TokenFileOption = None,
    ca_file: CaFileOption = None,
) -> None:
    """Print one camera as JSON (spec and runtime)."""
    remote = connect(config, endpoint, token_file, ca_file)
    if remote.v2_config:
        _emit(_find_camera_v2(remote, name, port))
        return
    camera, _ = _find_camera(remote, name, port)
    with _handled():
        _emit(remote.get(_camera_path(camera)))


@camera_app.command("add")
def camera_add(
    source: Annotated[str, typer.Argument(help="Video file, live URL, or input://ID.")],
    name: Annotated[str, typer.Option("--name", "-n", help="Camera name (v2: the camera ID).")],
    port: Annotated[int | None, typer.Option("--port", "-p", help="Dedicated RTSP port.")] = None,
    sets: Annotated[
        list[str] | None,
        typer.Option(
            "--set",
            help=(
                "Extra field as KEY=VALUE, e.g. video.fps=10 (repeatable). On a v2 config "
                "the keys are camera fields, e.g. name=Gate or sync_sensors=false."
            ),
        ),
    ] = None,
    disabled: Annotated[bool, typer.Option("--disabled", help="Add without starting.")] = False,
    dry_run: DryRunOption = False,
    allow_disruption: ChangeDisruptionOption = False,
    config: ConfigOption = None,
    endpoint: EndpointOption = None,
    token_file: TokenFileOption = None,
    ca_file: CaFileOption = None,
    wait: WaitOption = True,
    as_json: JsonOption = False,
) -> None:
    """Add a camera to the YAML and start it without touching other streams.

    On a v2 config the camera gets one sensor (`cam`) reading SOURCE and one
    stream (`main`) at rtsp://HOST:PORT/ID/main. A saved input, written
    `input://ID`, also gets one stream per rendition of the input.
    """
    remote = connect(config, endpoint, token_file, ca_file)
    if remote.v2_config:
        assert remote.v2 is not None
        if is_input_ref(source):
            camera: dict[str, Any] = _input_camera(remote.v2, name, source)
        else:
            camera = {
                "id": name,
                "sensors": [{"id": "cam", "source": engine_source(remote, source)}],
                "streams": [{"name": "main", "sensor": "cam"}],
            }
        if port is not None:
            camera["port"] = port
        if disabled:
            camera["enabled"] = False
        _merge(camera, build_patch(sets or [], []))
        with _handled():
            result = remote.v2.create_camera(
                camera,
                revision=remote.v2.seen_revision,
                dry_run=dry_run,
                allow_disruption=allow_disruption,
                wait=wait,
            )
        if as_json or dry_run:
            _report_change(remote, result, f"added {name}", dry_run=dry_run, as_json=as_json)
        else:
            print_added(name, result)
        return
    _no_dry_run_in_v1(dry_run)
    body = build_patch(sets or [], [])
    body.update({"name": name, "source": engine_source(remote, source)})
    if port is not None:
        body["port"] = port
    if disabled:
        body["enabled"] = False
    with _handled():
        revision = remote.get("cameras")["revision"]
        op = remote.write("POST", "cameras", body, revision=revision, wait=wait)
    _emit(op) if as_json else print_added(name, op)


def _input_camera(v2: ControlClientV2, camera_id: str, source: str) -> dict[str, Any]:
    """A camera that relays a saved input: `main`, and one stream per rendition."""
    try:
        input_id, rendition = parse_input_ref(source)
    except ValueError as exc:
        raise _fail(str(exc), 2) from exc
    if rendition is not None:
        raise _fail("name the input as input://ID; its renditions become streams", 2)
    with _handled():
        v2.require("network-inputs")
        saved = v2.input(input_id)
    if saved.get("path"):
        raise _fail(f"input {input_id} is a file; add it by its path: {saved['path']}", 2)
    streams: list[dict[str, Any]] = [{"name": "main", "sensor": "cam"}]
    for item in _rows(saved.get("renditions")):
        if item.get("name") == "main":
            raise _fail("rendition `main` clashes with the main stream; write the camera in YAML")
        streams.append(
            {"name": item.get("name"), "sensor": "cam", "source": f"{source}/{item.get('name')}"}
        )
    return {"id": camera_id, "sensors": [{"id": "cam", "source": source}], "streams": streams}


def absolute_source(source: str) -> str:
    """Store file sources absolute: the daemon's cwd is not the caller's."""
    try:
        parsed = parse_source(source)
    except ValueError as exc:
        raise _fail(str(exc), 2) from exc
    return str(parsed.resolve()) if isinstance(parsed, Path) else source


def engine_source(remote: Remote, source: str) -> str:
    """The source as the engine must read it.

    A same-host owner shares the caller's filesystem, so a file is made absolute
    (the daemon's cwd differs). An explicit endpoint may be another machine:
    local paths mean nothing there, so the text is sent untouched and the
    engine resolves it against its own config directory.
    """
    if not remote.explicit:
        return absolute_source(source)
    if not source.strip():
        raise _fail("the source is empty", 2)
    return source


@camera_app.command("edit")
def camera_edit(
    name: Annotated[str, typer.Argument(help="Camera name (v2: camera ID or name).")],
    sets: Annotated[
        list[str] | None,
        typer.Option("--set", help="Field to change as KEY=VALUE (repeatable)."),
    ] = None,
    unsets: Annotated[
        list[str] | None, typer.Option("--unset", help="Field to reset to its default.")
    ] = None,
    port: PortOption = None,
    dry_run: DryRunOption = False,
    allow_disruption: ChangeDisruptionOption = False,
    config: ConfigOption = None,
    endpoint: EndpointOption = None,
    token_file: TokenFileOption = None,
    ca_file: CaFileOption = None,
    wait: WaitOption = True,
    as_json: JsonOption = False,
) -> None:
    """Change camera fields; only that camera restarts.

    On a v2 config this is a merge patch of the camera: `sensors` and `streams`
    are lists, replaced whole (pass them as YAML, e.g. --set 'streams=[...]').
    """
    patch = build_patch(sets or [], unsets or [])
    if not patch:
        raise _fail("nothing to change; pass --set or --unset")
    remote = connect(config, endpoint, token_file, ca_file)
    if remote.v2_config:
        assert remote.v2 is not None
        camera_id = str(_find_camera_v2(remote, name, port)["id"])
        with _handled():
            result = remote.v2.patch_camera(
                camera_id,
                patch,
                revision=remote.v2.seen_revision,
                dry_run=dry_run,
                allow_disruption=allow_disruption,
                wait=wait,
            )
        _report_change(remote, result, f"updated {camera_id}", dry_run=dry_run, as_json=as_json)
        return
    _no_dry_run_in_v1(dry_run)
    camera, revision = _find_camera(remote, name, port)
    with _handled():
        op = remote.write("PATCH", _camera_path(camera), patch, revision=revision, wait=wait)
    _emit(op) if as_json else _print_operation(remote, op, f"updated {name}")


@camera_app.command("remove")
def camera_remove(
    name: Annotated[str, typer.Argument(help="Camera name (v2: camera ID or name).")],
    port: PortOption = None,
    dry_run: DryRunOption = False,
    allow_disruption: ChangeDisruptionOption = False,
    config: ConfigOption = None,
    endpoint: EndpointOption = None,
    token_file: TokenFileOption = None,
    ca_file: CaFileOption = None,
    wait: WaitOption = True,
    as_json: JsonOption = False,
) -> None:
    """Remove a camera from the YAML and stop only its stream (v2: and its scene)."""
    remote = connect(config, endpoint, token_file, ca_file)
    if remote.v2_config:
        assert remote.v2 is not None
        camera_id = str(_find_camera_v2(remote, name, port)["id"])
        with _handled():
            result = remote.v2.delete_camera(
                camera_id,
                revision=remote.v2.seen_revision,
                dry_run=dry_run,
                allow_disruption=allow_disruption,
                wait=wait,
            )
        _report_change(remote, result, f"removed {camera_id}", dry_run=dry_run, as_json=as_json)
        return
    _no_dry_run_in_v1(dry_run)
    camera, revision = _find_camera(remote, name, port)
    with _handled():
        op = remote.write("DELETE", _camera_path(camera), revision=revision, wait=wait)
    _emit(op) if as_json else _print_operation(remote, op, f"removed {name}")


def _camera_action_command(action: str, summary: str) -> None:
    toggle = action in {"enable", "disable"}

    def command(
        name: Annotated[str, typer.Argument(help="Camera name (v2: camera ID or name).")],
        port: PortOption = None,
        dry_run: DryRunOption = False,
        allow_disruption: ChangeDisruptionOption = False,
        config: ConfigOption = None,
        endpoint: EndpointOption = None,
        token_file: TokenFileOption = None,
        ca_file: CaFileOption = None,
        wait: WaitOption = True,
        as_json: JsonOption = False,
    ) -> None:
        remote = connect(config, endpoint, token_file, ca_file)
        if remote.v2_config:
            assert remote.v2 is not None
            camera_id = str(_find_camera_v2(remote, name, port)["id"])
            with _handled():
                if toggle:
                    result = remote.v2.patch_camera(
                        camera_id,
                        {"enabled": action == "enable"},
                        revision=remote.v2.seen_revision,
                        dry_run=dry_run,
                        allow_disruption=allow_disruption,
                        wait=wait,
                    )
                else:
                    if dry_run:
                        raise _fail("actions have no dry run; they affect only this camera", 2)
                    result = remote.v2.camera_action(camera_id, cast(Action, action), wait=wait)
            verb = f"{action} {camera_id}"
            _report_change(remote, result, verb, dry_run=dry_run, as_json=as_json)
            return
        _no_dry_run_in_v1(dry_run)
        camera, revision = _find_camera(remote, name, port)
        with _handled():
            if toggle:
                op = remote.write(
                    "PATCH",
                    _camera_path(camera),
                    {"enabled": action == "enable"},
                    revision=revision,
                    wait=wait,
                )
            else:
                op = remote.write(
                    "POST", _camera_path(camera, "/actions"), {"action": action}, wait=wait
                )
        _emit(op) if as_json else _print_operation(remote, op, f"{action} {name}")

    command.__doc__ = summary
    camera_app.command(action)(command)


_camera_action_command("enable", "Enable a camera in the YAML and start it.")
_camera_action_command("disable", "Disable a camera in the YAML and stop it.")
_camera_action_command("start", "Start a stopped camera (runtime only; YAML unchanged).")
_camera_action_command("stop", "Stop a camera until started again (runtime only).")
_camera_action_command("restart", "Restart one camera's publisher.")


# ---------------------------------------------------------------------------
# scene (control API v2)
# ---------------------------------------------------------------------------

scene_app = typer.Typer(
    no_args_is_help=True,
    help=(
        "Manage scenes on a running instance with a version 2 config: cameras and "
        "replays that publish on one shared clock."
    ),
)
SceneArgument = Annotated[str, typer.Argument(help="Scene ID.")]


@scene_app.command("list")
def scene_list(
    config: ConfigOption = None,
    endpoint: EndpointOption = None,
    token_file: TokenFileOption = None,
    ca_file: CaFileOption = None,
    as_json: JsonOption = False,
) -> None:
    """List scenes with their members and clock state."""
    v2 = connect(config, endpoint, token_file, ca_file).require_v2("scenes")
    with _handled():
        scenes = v2.scenes()
    _emit({"scenes": scenes}) if as_json else print_scenes(scenes)


@scene_app.command("get")
def scene_get(
    scene_id: SceneArgument,
    config: ConfigOption = None,
    endpoint: EndpointOption = None,
    token_file: TokenFileOption = None,
    ca_file: CaFileOption = None,
) -> None:
    """Print one scene as JSON (membership and clock state)."""
    v2 = connect(config, endpoint, token_file, ca_file).require_v2("scenes")
    with _handled():
        _emit(v2.scene(scene_id))


@scene_app.command("set")
def scene_set(
    scene_id: SceneArgument,
    cameras: Annotated[
        list[str] | None, typer.Option("--camera", help="Member camera ID (repeatable).")
    ] = None,
    replays: Annotated[
        list[str] | None, typer.Option("--replay", help="Member capture replay ID (repeatable).")
    ] = None,
    dry_run: DryRunOption = False,
    allow_disruption: ChangeDisruptionOption = False,
    config: ConfigOption = None,
    endpoint: EndpointOption = None,
    token_file: TokenFileOption = None,
    ca_file: CaFileOption = None,
    wait: WaitOption = True,
    as_json: JsonOption = False,
) -> None:
    """Create a scene or replace its members.

    Members restart together on one clock, so forming or changing a running
    scene usually needs --allow-disruption; preview it with --dry-run.
    """
    if not cameras and not replays:
        raise _fail("a scene needs members; pass --camera or --replay", 2)
    remote = connect(config, endpoint, token_file, ca_file)
    v2 = remote.require_v2("scenes")
    body: dict[str, Any] = {"cameras": list(cameras or [])}
    if replays:
        if "replay-scenes" not in v2.capabilities:
            raise _fail(
                "replays in scenes need an engine with capability replay-scenes; "
                "this engine does not offer it",
                2,
            )
        body["replays"] = list(replays)
    with _handled():
        result = v2.put_scene(
            scene_id,
            body,
            revision=v2.seen_revision,
            dry_run=dry_run,
            allow_disruption=allow_disruption,
            wait=wait,
        )
    _report_change(remote, result, f"set scene {scene_id}", dry_run=dry_run, as_json=as_json)


@scene_app.command("remove")
def scene_remove(
    scene_id: SceneArgument,
    dry_run: DryRunOption = False,
    allow_disruption: ChangeDisruptionOption = False,
    config: ConfigOption = None,
    endpoint: EndpointOption = None,
    token_file: TokenFileOption = None,
    ca_file: CaFileOption = None,
    wait: WaitOption = True,
    as_json: JsonOption = False,
) -> None:
    """Dissolve a scene; its cameras stay, each on its own clock."""
    remote = connect(config, endpoint, token_file, ca_file)
    v2 = remote.require_v2("scenes")
    with _handled():
        result = v2.delete_scene(
            scene_id,
            revision=v2.seen_revision,
            dry_run=dry_run,
            allow_disruption=allow_disruption,
            wait=wait,
        )
    _report_change(remote, result, f"removed scene {scene_id}", dry_run=dry_run, as_json=as_json)


def _scene_action_command(action: str, summary: str) -> None:
    def command(
        scene_id: SceneArgument,
        config: ConfigOption = None,
        endpoint: EndpointOption = None,
        token_file: TokenFileOption = None,
        ca_file: CaFileOption = None,
        wait: WaitOption = True,
        as_json: JsonOption = False,
    ) -> None:
        remote = connect(config, endpoint, token_file, ca_file)
        v2 = remote.require_v2("scene actions")
        with _handled():
            v2.require("scene-actions")
            op = v2.scene_action(scene_id, cast(Action, action), wait=wait)
        _emit(op) if as_json else _print_operation(remote, op, f"{action} scene {scene_id}")

    command.__doc__ = summary
    scene_app.command(action)(command)


_scene_action_command("start", "Start every member of a scene together (runtime only).")
_scene_action_command("stop", "Stop every member of a scene (runtime only).")
_scene_action_command("restart", "Restart a scene's members on a new shared clock.")


# ---------------------------------------------------------------------------
# engine
# ---------------------------------------------------------------------------

engine_app = typer.Typer(
    no_args_is_help=True,
    help="Stop or start all streaming while the control API stays up.",
)


def _engine_command(action: str, summary: str, disruptive: bool) -> None:
    def command(
        allow_disruption: DisruptionOption = False,
        config: ConfigOption = None,
        endpoint: EndpointOption = None,
        token_file: TokenFileOption = None,
        ca_file: CaFileOption = None,
        wait: WaitOption = True,
        as_json: JsonOption = False,
    ) -> None:
        remote = connect(config, endpoint, token_file, ca_file)
        with _handled():
            op = remote.write(
                "POST",
                "engine/actions",
                {"action": action, "allow_disruption": allow_disruption},
                wait=wait,
            )
        _emit(op) if as_json else _print_operation(remote, op, f"engine {action}")

    command.__doc__ = summary + (" Needs --allow-disruption." if disruptive else "")
    engine_app.command(action)(command)


_engine_command("start", "Start every enabled camera and server.", False)
_engine_command("stop", "Stop every stream; the control API keeps running.", True)
_engine_command("restart", "Stop and start every stream.", True)


# ---------------------------------------------------------------------------
# config
# ---------------------------------------------------------------------------

config_app = typer.Typer(
    no_args_is_help=True, help="Inspect, preview and apply the running instance's YAML."
)


@config_app.command("show")
def config_show(
    declared: Annotated[
        bool, typer.Option("--declared", help="Show the YAML as written, without CLI overrides.")
    ] = False,
    config: ConfigOption = None,
    endpoint: EndpointOption = None,
    token_file: TokenFileOption = None,
    ca_file: CaFileOption = None,
    as_json: JsonOption = False,
) -> None:
    """Print the effective configuration (secrets redacted)."""
    remote = connect(config, endpoint, token_file, ca_file)
    if remote.v2_config:
        assert remote.v2 is not None
        with _handled():
            data = remote.v2.config()
        if as_json:
            _emit(data)
            return
        console.print(yaml.safe_dump(data["declared"], sort_keys=False).rstrip(), markup=False)
        if data.get("pending_reload"):
            error_console.print("[yellow]the file changed on disk; run `vcam config reload`[/]")
        return
    with _handled():
        data = remote.get("config")
    if as_json:
        _emit(data)
        return
    print_config(data, declared=declared)


def print_config(data: dict[str, Any], *, declared: bool = False) -> None:
    stack = data["declared" if declared else "effective"]
    console.print(yaml.safe_dump(stack, sort_keys=False).rstrip(), markup=False)
    overridden = (data.get("provenance") or {}).get("overridden") or []
    if overridden and not declared:
        error_console.print(f"[dim]overridden by `vcam run` options: {', '.join(overridden)}[/]")
    if data.get("pending_reload"):
        error_console.print("[yellow]the file changed on disk; run `vcam config reload`[/]")


@config_app.command("plan")
def config_plan(
    file: Annotated[
        Path | None,
        typer.Argument(help="Proposed YAML. Omit to preview the file on disk."),
    ] = None,
    config: ConfigOption = None,
    endpoint: EndpointOption = None,
    token_file: TokenFileOption = None,
    ca_file: CaFileOption = None,
    as_json: JsonOption = False,
) -> None:
    """Preview what applying a config would change; nothing is modified."""
    remote = connect(config, endpoint, token_file, ca_file)
    plan = _make_plan(remote, file)
    if as_json:
        _emit(plan)
        return
    print_plan(plan, console)
    console.print(f"plan {plan['plan_id']} (base revision {plan['base_revision']})")


def _make_plan(remote: Remote, file: Path | None) -> dict[str, Any]:
    text = None
    if file is not None:
        try:
            text = file.read_text(encoding="utf-8")
        except OSError as exc:
            raise _fail(f"cannot read {file}: {exc.strerror or exc}") from exc
    with _handled():
        # A v2 document, or any plan against a v2 config, is planned through /api/v2.
        if remote.v2 is not None and (remote.v2_config or _declares_v2(text)):
            return remote.v2.plan(text)
        if text is None:
            return remote.client.request("POST", "config/plan", {})
        revision = remote.get("config")["revision"]
        return remote.client.request("POST", "config/plan", {"text": text}, revision=revision)


def _disruption_summary(plan: dict[str, Any]) -> str:
    if isinstance(plan.get("cameras"), list):  # a v2 plan
        return "this change restarts more than it edits"
    return "this change restarts every stream"


def _declares_v2(text: str | None) -> bool:
    if text is None:
        return False
    from .config import text_version

    return text_version(text) == 2


def _apply_plan(
    remote: Remote, plan: dict[str, Any], allow_disruption: bool, wait: bool
) -> dict[str, Any]:
    with _handled():
        if remote.v2 is not None and isinstance(plan.get("cameras"), list):
            return remote.v2.apply(plan, allow_disruption=allow_disruption, wait=wait)
        return remote.write(
            "POST",
            "config/apply",
            {"plan_id": plan["plan_id"], "allow_disruption": allow_disruption},
            revision=plan["base_revision"],
            wait=wait,
        )


@config_app.command("apply")
def config_apply(
    file: Annotated[
        Path | None,
        typer.Argument(help="Proposed YAML to write and apply. Omit to apply the file on disk."),
    ] = None,
    allow_disruption: DisruptionOption = False,
    config: ConfigOption = None,
    endpoint: EndpointOption = None,
    token_file: TokenFileOption = None,
    ca_file: CaFileOption = None,
    wait: WaitOption = True,
    as_json: JsonOption = False,
) -> None:
    """Preview, then apply a full config (sync/replay changes need this)."""
    remote = connect(config, endpoint, token_file, ca_file)
    plan = _make_plan(remote, file)
    if not as_json:
        print_plan(plan, console)
    if (plan.get("plan") or plan).get("disruptive") and not allow_disruption:
        raise _fail(f"{_disruption_summary(plan)}; rerun with --allow-disruption", 2)
    op = _apply_plan(remote, plan, allow_disruption, wait)
    _emit(op) if as_json else _print_operation(remote, op, "applied")


@config_app.command("reload")
def config_reload(
    apply: Annotated[bool, typer.Option("--apply", help="Apply the previewed changes.")] = False,
    allow_disruption: DisruptionOption = False,
    config: ConfigOption = None,
    endpoint: EndpointOption = None,
    token_file: TokenFileOption = None,
    ca_file: CaFileOption = None,
    wait: WaitOption = True,
    as_json: JsonOption = False,
) -> None:
    """Preview converging to the YAML on disk; --apply makes it so."""
    remote = connect(config, endpoint, token_file, ca_file)
    with _handled():
        if remote.v2_config:
            assert remote.v2 is not None
            plan = remote.v2.reload_plan()
        else:
            plan = remote.client.request("POST", "config/reload", {"preview": True})
    if not apply:
        _emit(plan) if as_json else print_plan(plan, console)
        return
    if not as_json:
        print_plan(plan, console)
    if (plan.get("plan") or plan).get("disruptive") and not allow_disruption:
        raise _fail(f"{_disruption_summary(plan)}; rerun with --allow-disruption", 2)
    op = _apply_plan(remote, plan, allow_disruption, wait)
    _emit(op) if as_json else _print_operation(remote, op, "reloaded")


# ---------------------------------------------------------------------------
# events / logs
# ---------------------------------------------------------------------------


def events(
    last_event_id: Annotated[
        str | None, typer.Option("--since", help="Resume after this event id.")
    ] = None,
    config: ConfigOption = None,
    endpoint: EndpointOption = None,
    token_file: TokenFileOption = None,
    ca_file: CaFileOption = None,
    as_json: JsonOption = False,
) -> None:
    """Follow engine and camera events until interrupted."""
    remote = connect(config, endpoint, token_file, ca_file)
    try:
        for event in remote.client.events(last_event_id):
            if as_json:
                print(
                    json.dumps({"id": event.id, "event": event.event, "data": event.data}),
                    flush=True,
                )
            else:
                console.print(f"{event.id} [bold]{event.event}[/] {json.dumps(event.data)}")
    except ControlClientError as exc:
        raise _client_failure(exc) from exc
    except KeyboardInterrupt:
        pass


def logs(
    limit: Annotated[int, typer.Option("--limit", "-n", min=1, max=2000)] = 200,
    config: ConfigOption = None,
    endpoint: EndpointOption = None,
    token_file: TokenFileOption = None,
    ca_file: CaFileOption = None,
    as_json: JsonOption = False,
) -> None:
    """Print recent log records from the running instance."""
    remote = connect(config, endpoint, token_file, ca_file)
    with _handled():
        records = remote.get(f"logs?limit={limit}")["records"]
    if as_json:
        _emit(records)
        return
    for record in records:
        stamp = time.strftime("%H:%M:%S", time.localtime(float(record.get("time") or 0)))
        print(
            f"{stamp} {record.get('level', ''):<7} "
            f"{record.get('logger', '')}: {record.get('message', '')}"
        )


def print_ingest(ingest: dict[str, Any]) -> None:
    if not ingest.get("enabled"):
        console.print("The ingest is off. Add `ingest: {}` to the configuration to turn it on.")
        return
    password = " with the ingest password" if ingest.get("password_set") else ""
    console.print(f"The simulator publishes to {ingest.get('publish_url')}{password}")
    feeds = _rows(ingest.get("feeds"))
    if not feeds:
        console.print("No feed is publishing.")
        return
    table = Table(title="Simulator feeds", title_justify="left")
    for column in ("feed", "publishing", "tracks", "source", "used by"):
        table.add_column(column, overflow="fold")
    for feed in feeds:
        users = [f"{u.get('camera')}/{u.get('sensor')}" for u in _rows(feed.get("in_use_by"))]
        table.add_row(
            _cell(feed.get("id")),
            "yes" if feed.get("ready") else "no",
            _cell(", ".join(str(track) for track in _rows(feed.get("tracks")))),
            _cell(feed.get("source")),
            _cell(", ".join(users)),
        )
    console.print(table)


def ingest(
    host: Annotated[
        str | None,
        typer.Option(
            "--host",
            help="Address the simulator reaches the engine at, for the publish address "
            "of an ingest that listens on every interface.",
        ),
    ] = None,
    config: ConfigOption = None,
    endpoint: EndpointOption = None,
    token_file: TokenFileOption = None,
    ca_file: CaFileOption = None,
    as_json: JsonOption = False,
) -> None:
    """List the simulator feeds publishing to the running engine's ingest."""
    remote = connect(config, endpoint, token_file, ca_file)
    if remote.v2 is None:
        raise _fail(
            "`vcam ingest` needs an engine that serves control API v2; upgrade vcam there", 2
        )
    with _handled():
        remote.v2.require("ingest-feeds")
        data = remote.v2.ingest(host)
    _emit(data) if as_json else print_ingest(data)


# ---------------------------------------------------------------------------
# vcam inputs: network cameras, video files and captures the engine knows by name
# ---------------------------------------------------------------------------

inputs_app = typer.Typer(
    no_args_is_help=True,
    help=(
        "Manage saved inputs on a running instance with a version 2 config: network "
        "cameras a sensor reads as input://ID, and video files and captures a sensor "
        "plays by their path."
    ),
)
INPUT_PASSWORD_ENV = "VCAM_INPUT_PASSWORD"


def print_inputs(inputs: list[dict[str, Any]]) -> None:
    if not inputs:
        console.print(
            "No input is saved. Save one with `vcam inputs add ID URL` or "
            "`vcam inputs add ID --path FILE`."
        )
        return
    table = Table(title="Saved inputs", title_justify="left")
    for column in ("input", "name", "kind", "url or path", "user", "renditions", "used by"):
        table.add_column(column, overflow="fold")
    for saved in inputs:
        users = [f"{u.get('camera')}/{u.get('sensor')}" for u in _rows(saved.get("in_use_by"))]
        # An engine without `file-inputs` reports no kind: its inputs are network cameras.
        kind = str(saved.get("kind") or "network")
        if saved.get("available") is False:
            kind += " (missing)"
        table.add_row(
            _cell(saved.get("id")),
            _cell(saved.get("name")),
            kind,
            _cell(saved.get("path") or saved.get("url")),
            _cell(_mapping(saved.get("auth")).get("username")),
            _cell(", ".join(str(r.get("name")) for r in _rows(saved.get("renditions")))),
            _cell(", ".join(users)),
        )
    console.print(table)


@inputs_app.command("list")
def inputs_list(
    config: ConfigOption = None,
    endpoint: EndpointOption = None,
    token_file: TokenFileOption = None,
    ca_file: CaFileOption = None,
    as_json: JsonOption = False,
) -> None:
    """List the saved inputs and the cameras that read each."""
    v2 = connect(config, endpoint, token_file, ca_file).require_v2("`vcam inputs`")
    with _handled():
        v2.require("network-inputs")
        inputs = v2.inputs()
    _emit({"inputs": inputs}) if as_json else print_inputs(inputs)


@inputs_app.command("add")
def inputs_add(
    input_id: Annotated[str, typer.Argument(metavar="ID", help="ID of the input.")],
    url: Annotated[
        str | None,
        typer.Argument(metavar="[URL]", help="rtsp:// or udp:// URL, without credentials."),
    ] = None,
    path: Annotated[
        str | None,
        typer.Option(
            "--path",
            "-p",
            help="A video file or a capture (.pcap, .pcapng) on the engine's host, "
            "in place of the URL.",
        ),
    ] = None,
    name: Annotated[str | None, typer.Option("--name", "-n", help="Display name.")] = None,
    username: Annotated[
        str | None,
        typer.Option(
            "--username",
            "-u",
            help=(
                "User the camera asks for. The password is read from "
                f"{INPUT_PASSWORD_ENV}, or asked for."
            ),
        ),
    ] = None,
    renditions: Annotated[
        list[str] | None,
        typer.Option(
            "--rendition",
            help="Another stream of the device as NAME=URL, e.g. sub=rtsp://HOST/stream2 "
            "(repeatable).",
        ),
    ] = None,
    dry_run: DryRunOption = False,
    config: ConfigOption = None,
    endpoint: EndpointOption = None,
    token_file: TokenFileOption = None,
    ca_file: CaFileOption = None,
    wait: WaitOption = True,
    as_json: JsonOption = False,
) -> None:
    """Save a network camera by its URL, or a video file or capture with --path.

    Cameras read a network camera as input://ID, and play a file by its path.
    A password is stored in the configuration and never shown again.
    """
    if (url is None) == (path is None):
        raise _fail("give a URL, or a file with --path", 2)
    if path is not None and (username or renditions):
        raise _fail("--username and --rendition are for a network camera, not a file", 2)
    remote = connect(config, endpoint, token_file, ca_file)
    v2 = remote.require_v2("`vcam inputs`")
    saved: dict[str, Any] = {"id": input_id}
    if path is not None:
        saved["path"] = engine_source(remote, path)
    else:
        saved["url"] = url
    if name:
        saved["name"] = name
    if username:
        password = os.environ.get(INPUT_PASSWORD_ENV) or typer.prompt(
            f"Password of {username}", hide_input=True
        )
        saved["auth"] = {"username": username, "password": password}
    for item in renditions or []:
        rendition, separator, rendition_url = item.partition("=")
        if not separator or not rendition or not rendition_url:
            raise _fail(f"write --rendition as NAME=URL, not {item!r}", 2)
        saved.setdefault("renditions", []).append({"name": rendition, "url": rendition_url})
    with _handled():
        v2.require("file-inputs" if path is not None else "network-inputs")
        result = v2.create_input(saved, revision=v2.seen_revision, dry_run=dry_run, wait=wait)
    _report_change(remote, result, f"saved input {input_id}", dry_run=dry_run, as_json=as_json)


@inputs_app.command("remove")
def inputs_remove(
    input_id: Annotated[str, typer.Argument(metavar="ID", help="ID of the input.")],
    dry_run: DryRunOption = False,
    config: ConfigOption = None,
    endpoint: EndpointOption = None,
    token_file: TokenFileOption = None,
    ca_file: CaFileOption = None,
    wait: WaitOption = True,
    as_json: JsonOption = False,
) -> None:
    """Remove a saved input that no camera reads."""
    remote = connect(config, endpoint, token_file, ca_file)
    v2 = remote.require_v2("`vcam inputs`")
    with _handled():
        v2.require("network-inputs")
        result = v2.delete_input(input_id, revision=v2.seen_revision, dry_run=dry_run, wait=wait)
    _report_change(remote, result, f"removed input {input_id}", dry_run=dry_run, as_json=as_json)


def print_devices(devices: list[dict[str, Any]]) -> None:
    if not devices:
        console.print(
            "No ONVIF device answered. Cameras on another network, or behind a Docker "
            "bridge, are found with --address HOST."
        )
        return
    table = Table(title="ONVIF devices", title_justify="left")
    for column in ("name", "hardware", "address", "service", "saved as"):
        table.add_column(column, overflow="fold")
    for device in devices:
        table.add_row(
            _cell(device.get("name")),
            _cell(device.get("hardware")),
            _cell(device.get("address")),
            _cell(device.get("service")),
            _cell(_saved_as(device)),
        )
    console.print(table)


def _saved_as(device: dict[str, Any]) -> str:
    """The saved input a scanned device is, and the others that may be it."""
    named = device.get("input")
    others = [i for i in device.get("inputs") or [] if i != named]
    if not others:
        return named or ""
    if named:
        return f"{named} (also {', '.join(others)})"
    return f"(at this address: {', '.join(others)})"


def print_description(found: dict[str, Any]) -> None:
    device = _mapping(found.get("device"))
    identity = " ".join(str(device[k]) for k in ("manufacturer", "model") if device.get(k))
    serial = f" (serial {device['serial']})" if device.get("serial") else ""
    console.print(f"{identity or 'Unknown device'}{serial}")
    table = Table(title="Profiles", title_justify="left")
    for column in ("profile", "codec", "resolution", "fps", "url"):
        table.add_column(column, overflow="fold")
    for profile in _rows(found.get("profiles")):
        table.add_row(
            _cell(profile.get("name") or profile.get("token")),
            _cell(profile.get("codec")),
            _cell(profile.get("resolution")),
            _cell(profile.get("fps")),
            _cell(profile.get("url")),
        )
    console.print(table)


@inputs_app.command("scan")
def inputs_scan(
    timeout: Annotated[
        float, typer.Option("--timeout", "-t", min=1, max=10, help="Seconds to wait for answers.")
    ] = 3,
    address: Annotated[
        str | None,
        typer.Option(
            "--address",
            "-a",
            help="Probe this host only, for a camera that multicast does not reach.",
        ),
    ] = None,
    config: ConfigOption = None,
    endpoint: EndpointOption = None,
    token_file: TokenFileOption = None,
    ca_file: CaFileOption = None,
    as_json: JsonOption = False,
) -> None:
    """Find ONVIF cameras on the engine's network with a WS-Discovery probe."""
    v2 = connect(config, endpoint, token_file, ca_file).require_v2("`vcam inputs`")
    with _handled():
        v2.require("onvif-discovery")
        devices = v2.scan_inputs(timeout=timeout, address=address)
    _emit({"devices": devices}) if as_json else print_devices(devices)


@inputs_app.command("describe")
def inputs_describe(
    service: Annotated[
        str | None,
        typer.Argument(
            metavar="[SERVICE]", help="Device service URL, as `vcam inputs scan` shows it."
        ),
    ] = None,
    input_id: Annotated[
        str | None,
        typer.Option("--input", "-i", help="Describe a saved input with its stored password."),
    ] = None,
    username: Annotated[
        str | None,
        typer.Option(
            "--username",
            "-u",
            help=(
                f"User of the device. The password is read from {INPUT_PASSWORD_ENV}, or asked for."
            ),
        ),
    ] = None,
    save: Annotated[
        str | None,
        typer.Option(
            "--save",
            metavar="ID",
            help="Save the device as an input with this ID: the largest profile as its URL, "
            "the others as renditions, and these credentials.",
        ),
    ] = None,
    dry_run: DryRunOption = False,
    config: ConfigOption = None,
    endpoint: EndpointOption = None,
    token_file: TokenFileOption = None,
    ca_file: CaFileOption = None,
    wait: WaitOption = True,
    as_json: JsonOption = False,
) -> None:
    """Read a device's stream URLs over ONVIF, and optionally save it as an input."""
    if (service is None) == (input_id is None):
        raise _fail("give a SERVICE URL or --input ID", 2)
    if input_id is not None and (username or save):
        raise _fail("--input uses the stored credentials and is already saved", 2)
    remote = connect(config, endpoint, token_file, ca_file)
    v2 = remote.require_v2("`vcam inputs`")
    password = None
    if username:
        password = os.environ.get(INPUT_PASSWORD_ENV) or typer.prompt(
            f"Password of {username}", hide_input=True
        )
    with _handled():
        v2.require("onvif-discovery")
        found = v2.describe_input(service, username=username, password=password, input_id=input_id)
    if save is None:
        _emit(found) if as_json else print_description(found)
        return
    draft = found.get("input")
    if not isinstance(draft, dict):
        raise _fail("the device has no RTSP profile to save")
    saved = {"id": save, **{k: v for k, v in draft.items() if v not in (None, [])}}
    if username:
        saved["auth"] = {"username": username, "password": password}
    if not as_json:
        print_description(found)
    with _handled():
        v2.require("network-inputs")
        result = v2.create_input(saved, revision=v2.seen_revision, dry_run=dry_run, wait=wait)
    _report_change(remote, result, f"saved input {save}", dry_run=dry_run, as_json=as_json)


def register(app: typer.Typer) -> None:
    from .control_cli_media import devices

    app.command("status")(status)
    app.command("devices")(devices)
    app.command("events")(events)
    app.command("logs")(logs)
    app.command("ingest")(ingest)
    app.add_typer(camera_app, name="camera")
    app.add_typer(inputs_app, name="inputs")
    app.add_typer(scene_app, name="scene")
    app.add_typer(engine_app, name="engine")
    app.add_typer(config_app, name="config")
