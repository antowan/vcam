"""A minimal RTSP reader: one session, its tracks over TCP-interleaved.

The engine reads its own streams on loopback with it. The relay
(:mod:`vcam.rtsp_relay`) takes the interleaved frames as they arrive, so the
bytes on the wire stay the publisher's; the stream monitor
(:mod:`vcam.stream_monitor`) opens the session, then takes the connection over.
"""

from __future__ import annotations

import base64
import contextlib
import socket
from collections import deque
from collections.abc import Iterator
from dataclasses import dataclass
from urllib.parse import urljoin, urlsplit

from .errors import RtspFramingError, VcamError
from .rtsp_messages import (
    InterleavedFrame,
    RtspMessage,
    RtspStreamParser,
    build_interleaved,
    parse_transport,
)
from .sdp import SessionDescription, parse

USER_AGENT = "vcam-relay"
DEFAULT_PORT = 554


class RtspClientError(VcamError):
    """The upstream refused the session, answered nonsense or went away."""

    def __init__(self, message: str, status: int | None = None) -> None:
        super().__init__(message)
        self.status = status


@dataclass(frozen=True)
class Session:
    """What DESCRIBE and SETUP agreed on."""

    description: SessionDescription
    channels: dict[int, int]
    """Interleaved RTP channel of each media block set up, by its index."""


class RtspClient:
    """Read one RTSP URL: DESCRIBE, SETUP, PLAY, then frames."""

    def __init__(
        self,
        url: str,
        username: str | None = None,
        password: str | None = None,
        *,
        timeout: float = 3.0,
        user_agent: str = USER_AGENT,
    ) -> None:
        parts = urlsplit(url)
        if parts.scheme != "rtsp" or not parts.hostname:
            raise ValueError(f"not an rtsp:// URL: {url!r}")
        self.url = url
        self._address = (parts.hostname, parts.port or DEFAULT_PORT)
        self._username, self._password = username, password
        self._timeout = timeout
        self._user_agent = user_agent
        self._socket: socket.socket | None = None
        self._parser = RtspStreamParser()
        self._pending: deque[InterleavedFrame] = deque()
        """Frames that arrived while a reply was awaited."""
        self._replies: list[RtspMessage] = []
        self._cseq = 0
        self._session: str | None = None
        self._challenged = False
        """The upstream asked for credentials: every later request carries them."""

    # -- session -------------------------------------------------------------

    def open(self, *, video_only: bool = False) -> Session:
        """Connect and start playing; the frames follow through :meth:`frames`.

        Every media block is set up, or with ``video_only`` the first video one.
        """
        self._socket = socket.create_connection(self._address, timeout=self._timeout)
        self._socket.setsockopt(socket.IPPROTO_TCP, socket.TCP_NODELAY, 1)
        reply = self.request("DESCRIBE", self.url, {"Accept": "application/sdp"})
        base = reply.headers.get("content-base") or reply.headers.get("content-location")
        base = base or self.url
        description = parse(reply.body.decode("utf-8", errors="replace"))
        if not description.media:
            raise RtspClientError(f"{self.url} describes no media")
        wanted = list(enumerate(description.media))
        if video_only:
            wanted = [entry for entry in wanted if entry[1].media_type == "video"][:1]
            if not wanted:
                raise RtspClientError(f"{self.url} has no video")
        channels: dict[int, int] = {}
        for index, media in wanted:
            channel = index * 2
            reply = self.request(
                "SETUP",
                _control_url(base, media.control),
                {"Transport": f"RTP/AVP/TCP;unicast;interleaved={channel}-{channel + 1}"},
            )
            agreed = parse_transport(reply.headers.get("transport", "")).get("interleaved", "")
            first = agreed.partition("-")[0]
            channels[index] = int(first) if first.isdigit() else channel
            session = reply.headers.get("session")
            if session and self._session is None:
                self._session = session.split(";", 1)[0].strip()
        self.request("PLAY", _aggregate_url(base, description), {"Range": "npt=0.000-"})
        return Session(description, channels)

    def frames(self) -> Iterator[InterleavedFrame]:
        """Every interleaved frame until the upstream ends the session.

        Raises :class:`RtspClientError` when it does, or when nothing arrives
        within the timeout: a live stream is never silent that long.
        """
        sock = self._require_socket()
        while True:
            if self._pending:
                yield self._pending.popleft()
                continue
            try:
                chunk = sock.recv(262144)
            except TimeoutError:
                raise RtspClientError(f"{self.url} sent nothing for {self._timeout:g} s") from None
            except OSError as exc:
                raise RtspClientError(f"{self.url}: {exc}") from exc
            if not chunk:
                raise RtspClientError(f"{self.url} ended the session")
            self._sort(chunk)
            self._replies.clear()  # Replies to keep-alives need no handling.

    def keepalive(self) -> None:
        """Ask for nothing, so the upstream keeps the session; the reply is skipped."""
        self._send("GET_PARAMETER", self.url, {})

    def detach(self) -> tuple[socket.socket, bytes]:
        """Hand over the playing connection, and what was read of it but not taken."""
        sock, self._socket = self._require_socket(), None
        frames = b"".join(build_interleaved(f.channel, f.payload) for f in self._pending)
        self._pending.clear()
        return sock, frames + self._parser.take()

    def close(self) -> None:
        sock, self._socket = self._socket, None
        if sock is None:
            return
        with contextlib.suppress(OSError):
            sock.sendall(self._render("TEARDOWN", self.url, {}))
        with contextlib.suppress(OSError):
            sock.close()

    # -- requests ------------------------------------------------------------

    def request(self, method: str, uri: str, headers: dict[str, str]) -> RtspMessage:
        """Send a request and wait for its reply, answering one authentication challenge."""
        reply = self._exchange(method, uri, headers)
        if reply.status == 401 and self._username is not None and not self._challenged:
            self._challenged = True
            reply = self._exchange(method, uri, headers)
        if reply.status != 200:
            raise RtspClientError(
                f"{method} {self.url}: {reply.start_line.partition(' ')[2]}", reply.status
            )
        return reply

    def _exchange(self, method: str, uri: str, headers: dict[str, str]) -> RtspMessage:
        cseq = self._send(method, uri, headers)
        sock = self._require_socket()
        while True:
            for position, reply in enumerate(self._replies):
                if reply.cseq == cseq:
                    return self._replies.pop(position)
            try:
                chunk = sock.recv(65536)
            except OSError as exc:
                raise RtspClientError(f"{method} {self.url}: {exc}") from exc
            if not chunk:
                raise RtspClientError(f"{method} {self.url}: the upstream hung up")
            self._sort(chunk)

    def _sort(self, chunk: bytes) -> None:
        """Parse ``chunk``: frames wait for :meth:`frames`, replies for their request."""
        try:
            items = list(self._parser.feed(chunk))
        except RtspFramingError as exc:
            raise RtspClientError(f"{self.url}: {exc}") from exc
        for item in items:
            if isinstance(item, InterleavedFrame):
                self._pending.append(item)
            elif not item.is_request:
                self._replies.append(item)

    def _send(self, method: str, uri: str, headers: dict[str, str]) -> int:
        data = self._render(method, uri, headers)
        try:
            self._require_socket().sendall(data)
        except OSError as exc:
            raise RtspClientError(f"{method} {self.url}: {exc}") from exc
        return self._cseq

    def _render(self, method: str, uri: str, headers: dict[str, str]) -> bytes:
        self._cseq += 1
        lines = [f"{method} {uri} RTSP/1.0", f"CSeq: {self._cseq}"]
        lines.append(f"User-Agent: {self._user_agent}")
        if self._session is not None:
            lines.append(f"Session: {self._session}")
        authorization = self._authorize()
        if authorization is not None:
            lines.append(f"Authorization: {authorization}")
        lines.extend(f"{name}: {value}" for name, value in headers.items())
        return ("\r\n".join(lines) + "\r\n\r\n").encode("utf-8")

    def _authorize(self) -> str | None:
        """Basic credentials, once the upstream asked for them.

        Only Basic: the upstream is the engine's own MediaMTX, which offers it.
        """
        if not self._challenged or self._username is None or self._password is None:
            return None
        token = base64.b64encode(f"{self._username}:{self._password}".encode()).decode("ascii")
        return f"Basic {token}"

    def _require_socket(self) -> socket.socket:
        if self._socket is None:
            raise RtspClientError(f"{self.url}: not connected")
        return self._socket


def _control_url(base: str, control: str | None) -> str:
    if not control or control == "*":
        return base
    if "://" in control:
        return control
    return urljoin(base if base.endswith("/") else f"{base}/", control)


def _aggregate_url(base: str, description: SessionDescription) -> str:
    for line in description.session_lines:
        if line.startswith("a=control:"):
            return _control_url(base, line[len("a=control:") :].strip())
    return base.rstrip("/")


__all__ = ["RtspClient", "RtspClientError", "Session"]
