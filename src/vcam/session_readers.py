"""What each reader of a MediaMTX stream got, from MediaMTX's own session list.

MediaMTX serves these readers, so the engine only sees what its API tells when
asked: once a second, on a worker (:class:`SessionPoll`). Between two looks,
:class:`SessionReaders` works out who came, who left and who came back, with the
same meaning of a client as on the engine's own port
(:class:`~vcam.reader_stats.ReaderHistory`).
"""

from __future__ import annotations

import math
import time
from concurrent.futures import Future, ThreadPoolExecutor
from dataclasses import dataclass
from datetime import datetime
from typing import Any

from .mediamtx import MediaMTXAPIError, MediaMTXClient
from .reader_stats import ReaderHistory
from .rtsp_client import USER_AGENT as RELAY_USER_AGENT
from .rtsp_messages import ENGINE_USER_AGENT, is_loopback, peer_host

#: Seconds between two looks at one server.
POLL_INTERVAL = 1.0

#: MediaMTX counts a session's RTCP packets without saying what they held, and
#: ffmpeg opens its UDP port with an empty one: a report is one of the next.
_FIRST_REPORT = 2

_ENGINE_AGENTS = frozenset({ENGINE_USER_AGENT, RELAY_USER_AGENT})


@dataclass(slots=True)
class _Session:
    """One reader's session, from the first look that saw it."""

    path: str
    address: str
    number: int
    reports: int = 0
    """RTCP packets it had sent at the last look."""
    reported_at: float | None = None


class SessionReaders:
    """The readers of one MediaMTX server, look after look."""

    def __init__(self) -> None:
        self.history = ReaderHistory()
        self._sessions: dict[str, _Session] = {}
        self._connections: dict[str, list[dict[str, Any]]] = {}

    def observe(self, items: list[dict[str, Any]], now: float, host: str = "") -> None:
        """Take one session list, read at ``now`` (seconds since the epoch).

        ``host`` is the address the server listens on. The engine reads its
        streams there, so its own sessions come from it when it is not loopback.
        """
        reading = {item["id"]: item for item in items if _is_reader(item, host)}
        # Who left first: one that came back between two looks is a reconnection.
        for gone in self._sessions.keys() - reading.keys():
            session = self._sessions.pop(gone)
            self.history.disconnected(session.path, session.address, session.number)
        connections: dict[str, list[dict[str, Any]]] = {}
        for key, item in sorted(reading.items(), key=lambda entry: str(entry[1].get("created"))):
            session = self._sessions.get(key) or self._opened(key, item)
            reports = _count(item, "inboundRTCPPackets")
            if reports > session.reports and reports >= _FIRST_REPORT:
                session.reports, session.reported_at = reports, now
            connections.setdefault(session.path, []).append(_connection(item, session, now))
        self._connections = connections

    def _opened(self, key: str, item: dict[str, Any]) -> _Session:
        path, address = item["path"], peer_host(item["remoteAddr"])
        session = _Session(path, address, self.history.connected(path, address))
        self._sessions[key] = session
        return session

    def paths(self) -> dict[str, dict[str, Any]]:
        """``connections`` and ``clients`` of every path that has or had a reader."""
        clients = self.history.clients()
        return {
            path: {
                "connections": self._connections.get(path, []),
                "clients": clients.get(path, []),
            }
            for path in self._connections.keys() | clients.keys()
        }


def _is_reader(item: dict[str, Any], host: str) -> bool:
    """Whether ``item`` is a client's session: not a publisher, nor the engine's own read."""
    if item.get("state") != "read" or not all(
        isinstance(item.get(field), str) for field in ("id", "path", "remoteAddr")
    ):
        return False
    peer = item["remoteAddr"]
    local = is_loopback(peer) or peer_host(peer).strip("[]") == host
    return not (local and item.get("userAgent") in _ENGINE_AGENTS)


def _connection(item: dict[str, Any], session: _Session, now: float) -> dict[str, Any]:
    # MediaMTX counts the packets it dropped for a slow reader among those sent.
    dropped = _count(item, "outboundRTPPacketsDiscarded")
    return {
        "peer": item["remoteAddr"],
        "transport": str(item.get("transport") or "").lower() or None,
        "connected_at": _timestamp(item.get("created"), now),
        "packets": max(0, _count(item, "outboundRTPPackets") - dropped),
        "bytes": _count(item, "outboundBytes"),
        "slow_drops": dropped,
        "report": None
        if session.reported_at is None
        else {
            "at": session.reported_at,
            "lost": _signed_loss(_count(item, "outboundRTPPacketsReportedLost")),
            # MediaMTX keeps neither of these from the report.
            "loss": None,
            "jitter_ms": None,
        },
    }


def _signed_loss(lost: int) -> int:
    """The packets missing, over all the tracks of a session.

    RTCP carries a track's loss as a signed 24-bit number, which MediaMTX reads
    as unsigned before it adds the tracks up. Below zero, duplicates outnumber
    the packets lost: none is missing.
    """
    lost %= 1 << 24
    return 0 if lost >= 1 << 23 else lost


def _count(item: dict[str, Any], field: str) -> int:
    value = item.get(field)
    return value if isinstance(value, int) else 0


def _timestamp(created: Any, now: float) -> float:
    try:
        return datetime.fromisoformat(created).timestamp()
    except (TypeError, ValueError):
        return now


#: A running MediaMTX: its API and its process.
Server = tuple[str, int | None]


class SessionPoll:
    """The readers of every MediaMTX port, looked at off the monitor thread.

    A look that fails keeps what the last one found. A server that stopped or
    was replaced has no sessions left: its readers are counted as gone.
    """

    def __init__(self) -> None:
        self._pool = ThreadPoolExecutor(max_workers=2, thread_name_prefix="vcam-readers")
        self._readers: dict[int, SessionReaders] = {}
        self._servers: dict[int, Server] = {}
        self._pending: dict[int, tuple[Server, Future[list[dict[str, Any]] | None]]] = {}
        self._asked: dict[int, float] = {}

    @staticmethod
    def _read(url: str) -> list[dict[str, Any]] | None:
        try:
            return MediaMTXClient(url, timeout=1.0).list_sessions()
        except MediaMTXAPIError:
            return None

    def sample(
        self, servers: dict[int, Server], host: str = ""
    ) -> dict[int, dict[str, dict[str, Any]]]:
        """The readers of each port, by path.

        ``servers`` are those that run now, and ``host`` the address they listen on.
        """
        now = time.monotonic()
        for port in self._servers.keys() | servers.keys():
            if self._servers.get(port) != servers.get(port) and port in self._readers:
                self._readers[port].observe([], time.time())
        self._servers = dict(servers)
        for port, (server, future) in list(self._pending.items()):
            if not future.done():
                continue
            del self._pending[port]
            found = future.result()
            if found is not None and servers.get(port) == server:
                self._readers.setdefault(port, SessionReaders()).observe(found, time.time(), host)
        for port, server in servers.items():
            due = now - self._asked.get(port, -math.inf) >= POLL_INTERVAL
            if due and port not in self._pending:
                self._asked[port] = now
                self._pending[port] = (server, self._pool.submit(self._read, server[0]))
        return {port: readers.paths() for port, readers in self._readers.items()}

    def close(self) -> None:
        self._pool.shutdown(wait=True, cancel_futures=True)
