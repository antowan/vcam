"""Client for control API v2 (cameras with sensors and streams, scenes).

The contract is in ``docs/camera-model.md#control-api-v2``. Like
:class:`~vcam.control_client.ControlClient`, this needs no server
dependencies, never follows redirects and never sends its token through a
proxy.

Reads return the engine's JSON. Every configuration change (cameras and
scenes) takes the same two flags as the API:

- ``dry_run=True`` returns the plan; nothing changes.
- ``allow_disruption=True`` acknowledges a plan that restarts anything other
  than the resource being changed. Without it such a change fails with
  :class:`ControlClientError` code ``disruption_required``, whose
  ``details["plan"]`` says what would restart. (:meth:`ControlClientV2.apply`
  of a disruptive plan fails with ``disruption_not_acknowledged`` instead: you
  already hold the plan.)
- ``idempotency_key`` names the change, so resending it after a lost answer
  (``outcome_unknown``) cannot apply it twice. Each call makes a fresh one
  unless you pass your own.

A change is made against a config revision (``If-Match``). Pass the revision
you read (reads that report one also leave it in :attr:`ControlClientV2.seen_revision`)
to fail with ``revision_mismatch`` if someone changed the config in between.
A change that succeeds (waited for) leaves its new revision there too, so you
can chain changes. Without a revision, the client reads the current one just
before writing, so the change wins over any edit made since you last looked:
last writer wins. A client is not meant to be shared across threads.

An operation that the engine accepted but could not complete raises
:class:`~vcam.control_client.OperationFailed`.

Example::

    client = ControlClientV2.connect("http://127.0.0.1:8080", token=token)
    client.create_camera(
        {
            "id": "door",
            "sensors": [{"id": "cam", "source": "/media/door.mp4"}],
            "streams": [{"name": "main", "sensor": "cam"}],
        }
    )
    client.put_scene("entrance", {"cameras": ["gate", "door"]}, allow_disruption=True)
"""

from __future__ import annotations

import ssl
import uuid
from collections.abc import Iterator
from typing import Any, Literal
from urllib.parse import quote, urlencode

from .control_client import ControlClient, ControlClientError, ControlEvent, OperationFailed

__all__ = [
    "Action",
    "ControlClientError",
    "ControlClientV2",
    "ControlEvent",
    "OperationFailed",
    "served_versions",
]

API_VERSION = 2
Action = Literal["start", "stop", "restart"]


def _id(value: str) -> str:
    if not isinstance(value, str) or not value:
        raise ValueError("expected a non-empty ID")
    return quote(value, safe="")


def _object(value: Any, what: str) -> dict[str, Any]:
    if not isinstance(value, dict):
        raise ControlClientError(f"unexpected {what} response", code="invalid_response")
    return value


def _list(value: Any, key: str) -> list[dict[str, Any]]:
    items = value.get(key) if isinstance(value, dict) else None
    if not isinstance(items, list) or not all(isinstance(item, dict) for item in items):
        raise ControlClientError(f"unexpected {key} response", code="invalid_response")
    return items


def _path(path: str, **query: Any) -> str:
    # `v not in (None, False)` would also drop 0, since 0 == False.
    flags = {
        k: ("true" if v is True else v)
        for k, v in query.items()
        if v is not None and v is not False
    }
    return f"{path}?{urlencode(flags)}" if flags else path


def served_versions(status: Any) -> list[int]:
    """The API majors an engine serves, from its ``GET /api/v1/status``.

    An engine without ``api_versions`` predates v2 and serves v1 only.
    """
    if not isinstance(status, dict):
        return []
    versions = status.get("api_versions")
    if versions is None:
        return [1] if status.get("api_version") == 1 else []
    if not isinstance(versions, list):
        return []
    return [v for v in versions if type(v) is int]


class ControlClientV2:
    """Access to ``/api/v2`` of one engine; responses are the engine's JSON."""

    def __init__(
        self,
        endpoint: str,
        *,
        token: str,
        ssl_context: ssl.SSLContext | None = None,
        timeout: float = 5,
    ) -> None:
        self._bind(
            ControlClient(
                endpoint,
                token=token,
                ssl_context=ssl_context,
                timeout=timeout,
                api_version=API_VERSION,
            )
        )

    def _bind(self, http: ControlClient) -> None:
        self.http = http
        self._status: dict[str, Any] | None = None
        #: The config revision last read (:meth:`config`, :meth:`cameras`,
        #: :meth:`camera`, :meth:`revision`) or produced by a change this client
        #: waited for. Pass it as ``revision=`` to change exactly what you know.
        self.seen_revision: str | None = None

    @classmethod
    def from_client(cls, client: ControlClient) -> ControlClientV2:
        """Reuse the endpoint and credentials of an existing (v1) client."""
        self = cls.__new__(cls)
        self._bind(client.for_version(API_VERSION))
        return self

    @classmethod
    def connect(
        cls,
        endpoint: str,
        *,
        token: str,
        ssl_context: ssl.SSLContext | None = None,
        timeout: float = 5,
    ) -> ControlClientV2:
        """Connect only if the engine serves v2, as its v1 status reports.

        Raises :class:`ControlClientError` code ``unsupported_api`` for an
        engine that serves v1 only.
        """
        v1 = ControlClient(endpoint, token=token, ssl_context=ssl_context, timeout=timeout)
        if API_VERSION not in served_versions(v1.request("GET", "status")):
            raise ControlClientError(
                "this engine does not serve control API v2; upgrade vcam on the engine",
                code="unsupported_api",
            )
        client = cls.from_client(v1)
        client.status()
        return client

    @property
    def base_url(self) -> str:
        return self.http.base_url

    # -- status ---------------------------------------------------------------------

    def status(self) -> dict[str, Any]:
        """``GET /status``; refreshes :attr:`capabilities`."""
        status = _object(self.http.request("GET", "status"), "status")
        if status.get("api_version") != API_VERSION:
            raise ControlClientError(
                "the endpoint did not answer as control API v2", code="invalid_response"
            )
        self._status = status
        return status

    @property
    def capabilities(self) -> frozenset[str]:
        status = self._status if self._status is not None else self.status()
        found = status.get("capabilities")
        return (
            frozenset(c for c in found if isinstance(c, str))
            if isinstance(found, list)
            else (frozenset())
        )

    def require(self, capability: str) -> None:
        """Fail early, as the API would with ``501``, when the engine lacks a feature."""
        if capability not in self.capabilities:
            raise ControlClientError(
                f"this engine does not offer {capability!r}; upgrade vcam on the engine",
                code="capability_unavailable",
            )

    def health(self) -> dict[str, Any]:
        return _object(self.http.request("GET", "health"), "health")

    def config(self) -> dict[str, Any]:
        """The declared document in the v2 shape (secrets redacted), with ``version``."""
        return self._seen(_object(self.http.request("GET", "config"), "config"))

    def revision(self) -> str:
        """The config revision to send as ``If-Match``."""
        revision = self.config().get("revision")
        if not isinstance(revision, str) or not revision:
            raise ControlClientError(
                "the engine did not report a config revision", code="invalid_response"
            )
        return revision

    # -- cameras --------------------------------------------------------------------

    def cameras(self) -> list[dict[str, Any]]:
        data = self._seen(_object(self.http.request("GET", "cameras"), "cameras"))
        return _list(data, "cameras")

    def camera(self, camera_id: str) -> dict[str, Any]:
        data = _object(self.http.request("GET", f"cameras/{_id(camera_id)}"), "camera")
        return _object(self._seen(data).get("camera"), "camera")

    def create_camera(
        self,
        camera: dict[str, Any],
        *,
        revision: str | None = None,
        dry_run: bool = False,
        allow_disruption: bool = False,
        wait: bool = True,
        timeout: float = 120,
        idempotency_key: str | None = None,
    ) -> dict[str, Any]:
        return self._change(
            "POST",
            "cameras",
            camera,
            revision,
            dry_run,
            allow_disruption,
            wait,
            timeout,
            idempotency_key,
        )

    def replace_camera(
        self,
        camera_id: str,
        camera: dict[str, Any],
        *,
        revision: str | None = None,
        dry_run: bool = False,
        allow_disruption: bool = False,
        wait: bool = True,
        timeout: float = 120,
        idempotency_key: str | None = None,
    ) -> dict[str, Any]:
        path = f"cameras/{_id(camera_id)}"
        return self._change(
            "PUT", path, camera, revision, dry_run, allow_disruption, wait, timeout, idempotency_key
        )

    def patch_camera(
        self,
        camera_id: str,
        patch: dict[str, Any],
        *,
        revision: str | None = None,
        dry_run: bool = False,
        allow_disruption: bool = False,
        wait: bool = True,
        timeout: float = 120,
        idempotency_key: str | None = None,
    ) -> dict[str, Any]:
        """RFC 7396 merge patch: ``None`` resets a field; arrays replace whole."""
        path = f"cameras/{_id(camera_id)}"
        return self._change(
            "PATCH",
            path,
            patch,
            revision,
            dry_run,
            allow_disruption,
            wait,
            timeout,
            idempotency_key,
        )

    def delete_camera(
        self,
        camera_id: str,
        *,
        revision: str | None = None,
        dry_run: bool = False,
        allow_disruption: bool = False,
        wait: bool = True,
        timeout: float = 120,
        idempotency_key: str | None = None,
    ) -> dict[str, Any]:
        """Remove a camera; it also leaves its scene."""
        path = f"cameras/{_id(camera_id)}"
        return self._change(
            "DELETE",
            path,
            None,
            revision,
            dry_run,
            allow_disruption,
            wait,
            timeout,
            idempotency_key,
        )

    def camera_action(
        self,
        camera_id: str,
        action: Action,
        *,
        wait: bool = True,
        timeout: float = 120,
        idempotency_key: str | None = None,
    ) -> dict[str, Any]:
        """Start, stop or restart one camera until the next change (transient)."""
        path = f"cameras/{_id(camera_id)}/actions"
        return self._act(path, {"action": action}, wait, timeout, idempotency_key)

    def turn_readers_away(
        self,
        camera_id: str,
        how: Literal["refuse", "fail-auth"],
        seconds: float,
        *,
        stream: str | None = None,
        wait: bool = True,
        timeout: float = 120,
        idempotency_key: str | None = None,
    ) -> dict[str, Any]:
        """Turn new readers away for a while; those connected go on (``reader-faults``).

        ``refuse`` answers 503, and only the engine's own RTSP server can: the
        faulted copy of a stream, or an exact stream. ``fail-auth`` answers 401.
        Without ``stream``, on every stream of the camera. The operation is done
        once the readers are turned away, not once they are taken again.
        """
        self.require("reader-faults")
        body = {"action": how, "for": seconds} | ({"stream": stream} if stream else {})
        path = f"cameras/{_id(camera_id)}/actions"
        return self._act(path, body, wait, timeout, idempotency_key)

    def accept_readers(
        self,
        camera_id: str,
        *,
        stream: str | None = None,
        wait: bool = True,
        timeout: float = 120,
        idempotency_key: str | None = None,
    ) -> dict[str, Any]:
        """End :meth:`turn_readers_away` before its time."""
        self.require("reader-faults")
        body = {"action": "accept"} | ({"stream": stream} if stream else {})
        path = f"cameras/{_id(camera_id)}/actions"
        return self._act(path, body, wait, timeout, idempotency_key)

    # -- scenes ---------------------------------------------------------------------

    def scenes(self) -> list[dict[str, Any]]:
        return _list(self.http.request("GET", "scenes"), "scenes")

    def scene(self, scene_id: str) -> dict[str, Any]:
        data = _object(self.http.request("GET", f"scenes/{_id(scene_id)}"), "scene")
        return _object(data.get("scene"), "scene")

    def put_scene(
        self,
        scene_id: str,
        scene: dict[str, Any],
        *,
        revision: str | None = None,
        dry_run: bool = False,
        allow_disruption: bool = False,
        wait: bool = True,
        timeout: float = 120,
        idempotency_key: str | None = None,
    ) -> dict[str, Any]:
        """Create a scene or replace its membership (``cameras``, ``replays``)."""
        path = f"scenes/{_id(scene_id)}"
        return self._change(
            "PUT", path, scene, revision, dry_run, allow_disruption, wait, timeout, idempotency_key
        )

    def delete_scene(
        self,
        scene_id: str,
        *,
        revision: str | None = None,
        dry_run: bool = False,
        allow_disruption: bool = False,
        wait: bool = True,
        timeout: float = 120,
        idempotency_key: str | None = None,
    ) -> dict[str, Any]:
        """Dissolve a scene; its cameras keep running on their own clocks."""
        path = f"scenes/{_id(scene_id)}"
        return self._change(
            "DELETE",
            path,
            None,
            revision,
            dry_run,
            allow_disruption,
            wait,
            timeout,
            idempotency_key,
        )

    def scene_action(
        self,
        scene_id: str,
        action: Action,
        *,
        wait: bool = True,
        timeout: float = 120,
        idempotency_key: str | None = None,
    ) -> dict[str, Any]:
        """Start, stop or restart every member of a scene together."""
        path = f"scenes/{_id(scene_id)}/actions"
        return self._act(path, {"action": action}, wait, timeout, idempotency_key)

    # -- replays, URLs --------------------------------------------------------------

    def replays(self) -> list[dict[str, Any]]:
        return _list(self.http.request("GET", "replays"), "replays")

    def replay(self, replay_id: str) -> dict[str, Any]:
        data = _object(self.http.request("GET", f"replays/{_id(replay_id)}"), "replay")
        return _object(data.get("replay"), "replay")

    def urls(
        self, host: str | None = None, *, include_disabled: bool = False
    ) -> list[dict[str, Any]]:
        """``[{camera, stream, kind, url}]`` and ``[{replay, kind, url}]``; never credentials."""
        path = _path("urls", host=host, include_disabled=include_disabled)
        return _list(self.http.request("GET", path), "urls")

    # -- assets ---------------------------------------------------------------------

    def assets(
        self, root: str | None = None, path: str = "", *, depth: int | Literal["all"] = 0
    ) -> dict[str, Any]:
        """The media roots, or with ``root`` the entries of one directory under it.

        ``depth`` also lists that many levels below it, or ``"all"`` of them
        (capability ``asset-depth``).
        """
        if isinstance(depth, bool) or (depth != "all" and not 0 <= depth <= 99):
            raise ValueError("depth is a number from 0 to 99, or 'all'")
        if root is None:
            if depth != 0:
                raise ValueError("depth lists below a directory: give its root")
            return _object(self.http.request("GET", "assets"), "assets")
        query: dict[str, str] = {"root": root, "path": path}
        if depth != 0:
            query["depth"] = str(depth)
        return _object(self.http.request("GET", f"assets?{urlencode(query)}"), "assets")

    def put_asset_roots(
        self,
        roots: list[str],
        *,
        revision: str | None = None,
        dry_run: bool = False,
        wait: bool = True,
        timeout: float = 120,
        idempotency_key: str | None = None,
    ) -> dict[str, Any]:
        """Replace the media roots (capability ``asset-roots``); restarts nothing."""
        return self._change(
            "PUT",
            "assets/roots",
            {"roots": list(roots)},
            revision,
            dry_run,
            False,
            wait,
            timeout,
            idempotency_key,
        )

    # -- simulator ingest -------------------------------------------------------------

    def ingest(self, host: str | None = None) -> dict[str, Any]:
        """The ingest and the simulator feeds publishing to it (capability ``ingest-feeds``).

        ``host`` is the address the simulator reaches the engine at; it is shown
        in ``publish_url`` when the ingest listens on every interface.
        """
        return _object(self.http.request("GET", _path("ingest", host=host)), "ingest")

    def ingest_manifest(self, data: dict[str, Any]) -> list[dict[str, Any]]:
        """The cameras a simulator manifest (``sim-streams.json``) describes; creates nothing."""
        return _list(self.http.request("POST", "ingest/manifest", data), "cameras")

    def put_ingest(
        self,
        *,
        host: str | None = None,
        rtsp_port: int | None = None,
        password: str | None = None,
        revision: str | None = None,
        dry_run: bool = False,
        allow_disruption: bool = False,
        wait: bool = True,
        timeout: float = 120,
        idempotency_key: str | None = None,
    ) -> dict[str, Any]:
        """Turn the ingest on or change it; a setting left out keeps its value.

        The engine restarts to apply it: pass ``dry_run`` for the plan, then
        ``allow_disruption``.
        """
        settings = {"host": host, "rtsp_port": rtsp_port, "password": password}
        return self._change(
            "PUT",
            "ingest",
            {key: value for key, value in settings.items() if value is not None},
            revision,
            dry_run,
            allow_disruption,
            wait,
            timeout,
            idempotency_key,
        )

    def delete_ingest(
        self,
        *,
        revision: str | None = None,
        dry_run: bool = False,
        allow_disruption: bool = False,
        wait: bool = True,
        timeout: float = 120,
        idempotency_key: str | None = None,
    ) -> dict[str, Any]:
        """Turn the ingest off; cameras that read its feeds wait for their source."""
        return self._change(
            "DELETE",
            "ingest",
            None,
            revision,
            dry_run,
            allow_disruption,
            wait,
            timeout,
            idempotency_key,
        )

    # -- engine and whole-config changes --------------------------------------------

    def inputs(self) -> list[dict[str, Any]]:
        """The saved inputs, each with its ``kind`` and ``in_use_by``.

        Network cameras (capability ``network-inputs``) have a ``url``; video
        files and captures (capability ``file-inputs``) have a ``path``.
        """
        return _list(self._seen(self.http.request("GET", "inputs")), "inputs")

    def input(self, input_id: str) -> dict[str, Any]:
        data = _object(self.http.request("GET", f"inputs/{_id(input_id)}"), "input")
        return _object(self._seen(data).get("input"), "input")

    def create_input(
        self,
        saved: dict[str, Any],
        *,
        revision: str | None = None,
        dry_run: bool = False,
        allow_disruption: bool = False,
        wait: bool = True,
        timeout: float = 120,
        idempotency_key: str | None = None,
    ) -> dict[str, Any]:
        """Save an input: ``{"id", "url"}`` for a network camera, ``{"id", "path"}`` for a file.

        A sensor reads a network camera as ``input://<id>``, and plays a video
        file or a capture by its path (capability ``file-inputs``).
        """
        return self._change(
            "POST",
            "inputs",
            saved,
            revision,
            dry_run,
            allow_disruption,
            wait,
            timeout,
            idempotency_key,
        )

    def replace_input(
        self,
        input_id: str,
        saved: dict[str, Any],
        *,
        revision: str | None = None,
        dry_run: bool = False,
        allow_disruption: bool = False,
        wait: bool = True,
        timeout: float = 120,
        idempotency_key: str | None = None,
    ) -> dict[str, Any]:
        """Replace an input. An ``auth`` without ``password`` keeps the stored one.

        An input keeps its kind: it cannot change between ``url`` and ``path``.
        """
        return self._change(
            "PUT",
            f"inputs/{_id(input_id)}",
            saved,
            revision,
            dry_run,
            allow_disruption,
            wait,
            timeout,
            idempotency_key,
        )

    def patch_input(
        self,
        input_id: str,
        patch: dict[str, Any],
        *,
        revision: str | None = None,
        dry_run: bool = False,
        allow_disruption: bool = False,
        wait: bool = True,
        timeout: float = 120,
        idempotency_key: str | None = None,
    ) -> dict[str, Any]:
        """RFC 7396 merge patch. A new URL or new credentials restart the cameras that read it.

        A new ``name`` or, for a file input, a new ``path`` restarts nothing.
        """
        return self._change(
            "PATCH",
            f"inputs/{_id(input_id)}",
            patch,
            revision,
            dry_run,
            allow_disruption,
            wait,
            timeout,
            idempotency_key,
        )

    def scan_inputs(
        self, *, timeout: float = 3, address: str | None = None
    ) -> list[dict[str, Any]]:
        """ONVIF devices that answer a probe (capability ``onvif-discovery``).

        On the engine's network, or at one ``address``. Each device has
        ``uuid``, ``name``, ``hardware``, ``address``, ``service``, the
        saved ``input`` that is this device, if any, and ``inputs``, every
        saved input that is (capability ``onvif-host-match``: by UUID, then by
        host).
        """
        body: dict[str, Any] = {"timeout": timeout}
        if address is not None:
            body["address"] = address
        answer = self.http.request("POST", "inputs/scan", body, timeout=timeout + 10)
        return _list(answer, "devices")

    def describe_input(
        self,
        service: str | None = None,
        *,
        username: str | None = None,
        password: str | None = None,
        uuid: str | None = None,
        input_id: str | None = None,
    ) -> dict[str, Any]:
        """A device's identity, profiles and stream URLs, and a draft input to save.

        Pass a device ``service`` URL with its credentials, or the ``input_id``
        of a saved input, which is looked up with its stored credentials.
        """
        if (service is None) == (input_id is None):
            raise ValueError("pass either a service or an input_id")
        body: dict[str, Any] = {}
        if input_id is not None:
            body["input"] = input_id
        else:
            body["service"] = service
            for key, value in (("username", username), ("password", password), ("uuid", uuid)):
                if value is not None:
                    body[key] = value
        return _object(self.http.request("POST", "inputs/describe", body, timeout=30), "describe")

    def delete_input(
        self,
        input_id: str,
        *,
        revision: str | None = None,
        dry_run: bool = False,
        allow_disruption: bool = False,
        wait: bool = True,
        timeout: float = 120,
        idempotency_key: str | None = None,
    ) -> dict[str, Any]:
        """Remove an input no camera reads or plays (``409 input_in_use`` otherwise)."""
        return self._change(
            "DELETE",
            f"inputs/{_id(input_id)}",
            None,
            revision,
            dry_run,
            allow_disruption,
            wait,
            timeout,
            idempotency_key,
        )

    # -- thumbnails and clips -------------------------------------------------------

    def _media(self, resource: str, refresh: bool, timeout: float, **query: str) -> bytes:
        if refresh:
            query["refresh"] = "true"
        named = f"{resource}?{urlencode(query)}" if query else resource
        return self.http.read_bytes(named, timeout=timeout)

    def input_thumbnail(
        self, input_id: str, *, refresh: bool = False, timeout: float = 30
    ) -> bytes:
        """One JPEG frame of a saved input, at most 480 pixels wide (``input-previews``).

        The engine keeps it for a while; ``refresh=True`` takes it again.
        """
        return self._media(f"inputs/{_id(input_id)}/thumbnail", refresh, timeout)

    def input_preview(self, input_id: str, *, refresh: bool = False, timeout: float = 45) -> bytes:
        """A few seconds of a saved input as an MP4 file: H.264, no audio."""
        return self._media(f"inputs/{_id(input_id)}/preview", refresh, timeout)

    def asset_thumbnail(
        self, root: str, path: str, *, refresh: bool = False, timeout: float = 30
    ) -> bytes:
        """One JPEG frame of a media file, named by its root and its path, as in :meth:`assets`."""
        return self._media("assets/thumbnail", refresh, timeout, root=root, path=path)

    def asset_preview(
        self, root: str, path: str, *, refresh: bool = False, timeout: float = 45
    ) -> bytes:
        """A few seconds of a media file as an MP4 file: H.264, no audio."""
        return self._media("assets/preview", refresh, timeout, root=root, path=path)

    def ingest_thumbnail(self, feed: str, *, refresh: bool = False, timeout: float = 30) -> bytes:
        """One JPEG frame of an ingest feed, named by its ``id`` in :meth:`ingest`."""
        return self._media("ingest/thumbnail", refresh, timeout, feed=feed)

    def ingest_preview(self, feed: str, *, refresh: bool = False, timeout: float = 45) -> bytes:
        """A few seconds of an ingest feed as an MP4 file: H.264, no audio."""
        return self._media("ingest/preview", refresh, timeout, feed=feed)

    def camera_thumbnail(
        self, camera_id: str, stream: str, *, refresh: bool = False, timeout: float = 30
    ) -> bytes:
        """One JPEG frame of what a camera's stream publishes now (``camera-previews``).

        The engine reads the stream as a client receives it, effects included;
        ``409 stream_not_publishing`` when it does not publish now.
        """
        return self._media(
            f"cameras/{_id(camera_id)}/streams/{_id(stream)}/thumbnail", refresh, timeout
        )

    def camera_preview(
        self, camera_id: str, stream: str, *, refresh: bool = False, timeout: float = 45
    ) -> bytes:
        """A few seconds of what a camera's stream publishes, as an MP4 file: H.264, no audio."""
        return self._media(
            f"cameras/{_id(camera_id)}/streams/{_id(stream)}/preview", refresh, timeout
        )

    def stream_samples(self, camera_id: str, stream: str, *, since: float = 0) -> dict[str, Any]:
        """The last hour of a stream's measures and of its readers' (``metric-samples``).

        One list per measure. Pass the last ``time`` you have as ``since`` for the
        rest: what came later, or what did not fit when ``more`` is true.
        """
        path = _path(f"cameras/{_id(camera_id)}/streams/{_id(stream)}/samples", since=since or None)
        return _object(self.http.request("GET", path), "samples")

    def check_scenario(self, text: str) -> dict[str, Any]:
        """What a scenario file would do on the engine's cameras (``scenarios``).

        ``ok`` says whether it could run now, ``problems`` why not. A file that
        is not a scenario raises ``validation_failed``, with ``details.errors``.
        """
        return _object(self.http.request("POST", "scenarios/check", {"text": text}), "check")

    def start_run(self, text: str) -> dict[str, Any]:
        """Run a scenario file (``scenario-runs``); the engine goes on without this client.

        ``409 scenario_refused`` gives why it cannot run, in ``details.problems``;
        ``409 run_active`` means that another one is running.
        """
        return _object(self.http.request("POST", "runs", {"text": text}), "run")

    def runs(self) -> list[dict[str, Any]]:
        """The runs that are kept, the latest first."""
        return _list(self.http.request("GET", "runs"), "runs")

    def run(self, run_id: str) -> dict[str, Any]:
        """One run: its steps as planned and as they fired, manual actions and notes."""
        return _object(self.http.request("GET", f"runs/{_id(run_id)}"), "run")

    def stop_run(self, run_id: str, *, timeout: float = 30) -> dict[str, Any]:
        """End a run; every stream it acted on comes back."""
        return _object(
            self.http.request("POST", f"runs/{_id(run_id)}/stop", timeout=timeout), "run"
        )

    def run_record(self, run_id: str) -> dict[str, Any]:
        """All that is kept of a run but its samples (``run-records``)."""
        return _object(self.http.request("GET", f"runs/{_id(run_id)}/record"), "record")

    def run_samples(self, run_id: str) -> Iterator[dict[str, Any]]:
        """The measures taken during a run, as ``sample`` events have them."""
        return self.http.read_lines(f"runs/{_id(run_id)}/samples")

    def add_note(self, run_id: str, text: str, *, at: float | None = None) -> dict[str, Any]:
        """Note something in a run, ``at`` seconds from its start, or now."""
        body = {"text": text, "at": at}
        return _object(self.http.request("POST", f"runs/{_id(run_id)}/notes", body), "note")

    def delete_run(self, run_id: str) -> None:
        """Delete a run that is over, and all that is kept of it."""
        self.http.request("DELETE", f"runs/{_id(run_id)}")

    def engine_action(
        self,
        action: Action,
        *,
        allow_disruption: bool = False,
        wait: bool = True,
        timeout: float = 120,
        idempotency_key: str | None = None,
    ) -> dict[str, Any]:
        body = {"action": action, "allow_disruption": allow_disruption}
        return self._act("engine/actions", body, wait, timeout, idempotency_key)

    def plan(self, text: str | None = None, *, revision: str | None = None) -> dict[str, Any]:
        """Preview a whole v2 document (or, without text, the file on disk)."""
        if text is None:
            if revision is not None:
                raise ValueError("a revision applies only to a proposed document")
            return _object(self.http.request("POST", "config/plan", {}), "plan")
        revision = revision or self.revision()
        payload = self.http.request("POST", "config/plan", {"text": text}, revision=revision)
        return _object(payload, "plan")

    def reload_plan(self) -> dict[str, Any]:
        """Preview converging to the file on disk."""
        return _object(self.http.request("POST", "config/reload", {"preview": True}), "plan")

    def apply(
        self,
        plan: dict[str, Any],
        *,
        allow_disruption: bool = False,
        wait: bool = True,
        timeout: float = 120,
        idempotency_key: str | None = None,
    ) -> dict[str, Any]:
        """Apply a plan from :meth:`plan`, :meth:`reload_plan`, a dry run or a refusal.

        A disruptive plan needs ``allow_disruption=True``; without it this fails
        with ``disruption_not_acknowledged``.
        """
        plan_id = plan.get("plan_id") if isinstance(plan, dict) else None
        base = plan.get("base_revision") if isinstance(plan, dict) else None
        if not isinstance(plan_id, str) or not isinstance(base, str):
            raise ValueError("expected a plan with a plan_id and a base_revision")
        op = self.http.request(
            "POST",
            "config/apply",
            {"plan_id": plan_id, "allow_disruption": allow_disruption},
            revision=base,
            idempotency_key=idempotency_key or uuid.uuid4().hex,
        )
        return self._settle(op, wait, timeout)

    # -- operations, logs, events, diagnostics --------------------------------------

    def operation(self, operation_id: str) -> dict[str, Any]:
        return _object(self.http.request("GET", f"operations/{_id(operation_id)}"), "operation")

    def wait(self, operation_id: str, *, timeout: float = 120) -> dict[str, Any]:
        """Wait for a definitive result; expiry does not cancel the operation.

        Raises :class:`OperationFailed` if it failed or was cancelled, and
        ``wait_timeout`` if it is still running at the deadline.
        """
        return self._recorded(self.http.wait(operation_id, timeout=timeout))

    def logs(
        self,
        *,
        limit: int = 200,
        since: int = 0,
        level: str | None = None,
        resource: str | None = None,
    ) -> dict[str, Any]:
        """``{records, cursor}``; pass ``cursor`` back as ``since`` for the next page."""
        path = _path("logs", limit=limit, since=since or None, level=level, resource=resource)
        return _object(self.http.request("GET", path), "logs")

    def events(
        self, last_event_id: str | None = None, *, samples: bool = False
    ) -> Iterator[ControlEvent]:
        """v2 events: engine, config, camera, stream, scene, ingest, input and resync.

        ``samples`` adds a ``sample`` event a second for each stream (``metric-samples``).
        They carry the ID to resume the other events from.
        """
        return self.http.events(last_event_id, _path("events", samples=samples or None))

    def doctor(self) -> dict[str, Any]:
        """The engine's tools, and its encoders tested again (``encoders`` when listed)."""
        return _object(self.http.request("POST", "diagnostics/doctor", {}), "doctor")

    def encoders(self) -> dict[str, Any]:
        """The tested encoders and what ``encoder: auto`` picks (capability ``encoders``)."""
        return _object(self.http.request("GET", "encoders"), "encoders")

    def devices(self) -> dict[str, Any]:
        """The host's cameras (capability ``device-cameras``): ``{enabled, backend, devices}``."""
        return _object(self.http.request("GET", "devices"), "devices")

    def set_devices(
        self,
        enabled: bool,
        *,
        revision: str | None = None,
        dry_run: bool = False,
        allow_disruption: bool = False,
        wait: bool = True,
        timeout: float = 120,
        idempotency_key: str | None = None,
    ) -> dict[str, Any]:
        """Turn devices on or off; off is refused while a camera reads a device."""
        return self._change(
            "PUT",
            "devices",
            {"enabled": enabled},
            revision,
            dry_run,
            allow_disruption,
            wait,
            timeout,
            idempotency_key,
        )

    def probe_device(self, source: str) -> dict[str, Any]:
        """The formats a device offers; probing turns no camera on."""
        return _object(
            self.http.request("POST", "devices/probe", {"source": source}), "device formats"
        )

    def probe(
        self,
        source: str | None = None,
        *,
        camera: str | None = None,
        sensor: str | None = None,
    ) -> dict[str, Any]:
        """Probe a source as the engine sees it, or one sensor of a camera by ID."""
        by_id = camera is not None or sensor is not None
        if (source is None) == (camera is None or sensor is None) or (source and by_id):
            raise ValueError("pass either a source, or both a camera and a sensor")
        body = {"source": source} if source is not None else {"camera": camera, "sensor": sensor}
        return _object(self.http.request("POST", "diagnostics/probe", body), "probe")

    # -- internals ------------------------------------------------------------------

    def _seen(self, data: dict[str, Any]) -> dict[str, Any]:
        revision = data.get("revision")
        if isinstance(revision, str) and revision:
            self.seen_revision = revision
        return data

    def _recorded(self, op: dict[str, Any]) -> dict[str, Any]:
        result = op.get("result")
        if op.get("status") == "succeeded" and isinstance(result, dict):
            self._seen(result)
        return op

    def _current_revision(self) -> str:
        """The revision now, without recording it: the caller did not read anything."""
        revision = _object(self.http.request("GET", "config"), "config").get("revision")
        if not isinstance(revision, str) or not revision:
            raise ControlClientError(
                "the engine did not report a config revision", code="invalid_response"
            )
        return revision

    def _change(
        self,
        method: str,
        path: str,
        body: dict[str, Any] | None,
        revision: str | None,
        dry_run: bool,
        allow_disruption: bool,
        wait: bool,
        timeout: float,
        idempotency_key: str | None,
    ) -> dict[str, Any]:
        """A camera or scene change: the plan for a dry run, else the operation."""
        payload = self.http.request(
            method,
            _path(path, dry_run=dry_run, allow_disruption=allow_disruption),
            body,
            revision=revision or self._current_revision(),
            idempotency_key=None if dry_run else idempotency_key or uuid.uuid4().hex,
        )
        if dry_run:
            return _object(payload, "plan")
        return self._settle(payload, wait, timeout)

    def _act(
        self,
        path: str,
        body: dict[str, Any],
        wait: bool,
        timeout: float,
        idempotency_key: str | None,
    ) -> dict[str, Any]:
        key = idempotency_key or uuid.uuid4().hex
        op = self.http.request("POST", path, body, idempotency_key=key)
        return self._settle(op, wait, timeout)

    def _settle(self, op: Any, wait: bool, timeout: float) -> dict[str, Any]:
        op = _object(op, "operation")
        if not wait or "id" not in op:
            return self._recorded(op)
        return self.wait(op["id"], timeout=timeout)
