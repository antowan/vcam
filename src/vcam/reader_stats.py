"""What each reader of the engine's own RTSP port got, and what it says it got.

The server counts the packets it sends to a reader (:class:`ReaderStats`) and
reads the RTCP receiver reports the reader sends back: the packets it missed
and the jitter it saw. :class:`ReaderHistory` remembers who left and came back,
which no single connection can tell.
"""

from __future__ import annotations

import threading
import time
from collections import OrderedDict
from dataclasses import asdict, dataclass, field
from typing import Any

from .rtp import RTP_VERSION
from .sdp import DEFAULT_CLOCK_RATE

_SENDER_REPORT = 200
_RECEIVER_REPORT = 201
#: Where the report blocks start in each kind of report: after the sender's
#: SSRC, and after the sender's own counters in a sender report.
_BLOCKS_AT = {_SENDER_REPORT: 28, _RECEIVER_REPORT: 8}
_BLOCK_LENGTH = 24

#: How many (path, address) pairs a history keeps, those that left longest ago
#: forgotten first.
HISTORY_LIMIT = 1000


@dataclass(frozen=True, slots=True)
class ReceiverReport:
    """What a reader reported for one track, the worst of its sources."""

    lost: int
    """Packets missing since it started, 0 when duplicates outnumber them."""
    loss: float
    """Percentage missing since its report before this one."""
    jitter: int
    """Interarrival jitter, in units of the track's RTP clock."""


def parse_receiver_report(data: bytes) -> ReceiverReport | None:
    """The reception report in a compound RTCP packet, or None when it holds none."""
    lost, fraction, jitter, found = 0, 0, 0, False
    while len(data) >= 4 and data[0] >> 6 == RTP_VERSION:
        length = 4 * (int.from_bytes(data[2:4], "big") + 1)
        if length > len(data):
            break  # Cut short: nothing after this can be trusted.
        packet, data = data[:length], data[length:]
        start = _BLOCKS_AT.get(packet[1])
        if start is None:
            continue
        for index in range(packet[0] & 0x1F):
            block = packet[start + index * _BLOCK_LENGTH :][:_BLOCK_LENGTH]
            if len(block) < _BLOCK_LENGTH:
                break
            found = True
            fraction = max(fraction, block[4])
            # Signed: a reader that got duplicates can report fewer than none lost.
            lost += max(0, int.from_bytes(block[5:8], "big", signed=True))
            jitter = max(jitter, int.from_bytes(block[12:16], "big"))
    return ReceiverReport(lost, fraction * 100 / 256, jitter) if found else None


@dataclass
class _TrackReport:
    clock_rate: int
    report: ReceiverReport | None = None
    at: float = 0.0


@dataclass
class ReaderStats:
    """One reader's counters.

    The reader's player thread counts, its connection's thread takes the
    reports, and any thread may read.
    """

    transport: str | None = None
    """``tcp`` (interleaved in the RTSP connection) or ``udp``, once it set up a track."""
    connected_at: float = field(default_factory=time.time)
    packets: int = 0
    """RTP packets sent, without RTCP."""
    octets: int = 0
    """Their size, RTP headers included."""
    _tracks: dict[int, _TrackReport] = field(default_factory=dict, repr=False)

    def set_up(self, track_index: int, transport: str, clock_rate: int) -> None:
        self.transport = transport
        # An SDP can say 0 (or nothing sensible): never divide by it.
        rate = clock_rate if clock_rate > 0 else DEFAULT_CLOCK_RATE
        self._tracks[track_index] = _TrackReport(rate)

    def reported(self, track_index: int, data: bytes) -> None:
        """Take RTCP the reader sent for a track; anything but a report is ignored."""
        track = self._tracks.get(track_index)
        report = parse_receiver_report(data)
        if track is not None and report is not None:
            track.report, track.at = report, time.time()

    def _report(self) -> dict[str, Any] | None:
        """The last reports, over the reader's tracks; None when it never sent one."""
        tracks = [(t, t.report) for t in list(self._tracks.values()) if t.report is not None]
        if not tracks:
            return None
        return {
            "at": max(track.at for track, _ in tracks),
            "lost": sum(report.lost for _, report in tracks),
            "loss": round(max(report.loss for _, report in tracks), 2),
            "jitter_ms": round(max(r.jitter * 1000 / t.clock_rate for t, r in tracks), 3),
        }

    def as_dict(self) -> dict[str, Any]:
        return {
            "transport": self.transport,
            "connected_at": self.connected_at,
            "packets": self.packets,
            "bytes": self.octets,
            "report": self._report(),
        }


@dataclass
class _Client:
    connected: int = 0
    seen: int = 0
    """Connections so far, which numbers them."""
    last_seen: float = 0.0
    """When the latest one came, on the monotonic clock."""
    disconnections: int = 0
    reconnections: int = 0
    last_disconnected_at: float | None = None


class ReaderHistory:
    """Who read each path, by address: how often they left, and came back.

    A reader comes back on a new port, so only its address tells it is the same
    one. A connection counts as a reconnection when it makes up for an earlier
    disconnection: two readers side by side on one host are not one that
    reconnected. A reader that vanished can be back before its old connection is
    known to be lost: it is then counted when that one ends.
    """

    def __init__(self, limit: int = HISTORY_LIMIT) -> None:
        self._limit = limit
        self._lock = threading.Lock()
        self._clients: OrderedDict[tuple[str, str], _Client] = OrderedDict()

    def connected(self, path: str, address: str) -> int:
        """Count a connection; returns its number, for :meth:`disconnected`."""
        with self._lock:
            client = self._clients.setdefault((path, address), _Client())
            client.connected += 1
            client.seen += 1
            client.last_seen = time.monotonic()
            if client.reconnections < client.disconnections:
                client.reconnections += 1
            self._forget()
            return client.seen

    def disconnected(self, path: str, address: str, number: int, *, unnoticed: float = 0) -> None:
        """Count the end of connection ``number``.

        ``unnoticed`` is for a reader that vanished: how many seconds it can have
        been gone. A connection made since then is taken as its return.
        """
        with self._lock:
            client = self._clients.get((path, address))
            if client is None:
                return
            client.connected -= 1
            client.disconnections += 1
            back = client.seen > number and time.monotonic() - client.last_seen < unnoticed
            if back and client.reconnections < client.disconnections:
                client.reconnections += 1
            client.last_disconnected_at = time.time()
            self._clients.move_to_end((path, address))

    def _forget(self) -> None:
        """Drop the clients that left longest ago, never one that is connected."""
        excess = len(self._clients) - self._limit
        if excess > 0:
            gone = [key for key, client in self._clients.items() if client.connected <= 0]
            for key in gone[:excess]:
                del self._clients[key]

    def clients(self) -> dict[str, list[dict[str, Any]]]:
        """Every client by path, a path nothing is served at now included."""
        with self._lock:
            known = sorted((key, asdict(client)) for key, client in self._clients.items())
        paths: dict[str, list[dict[str, Any]]] = {}
        for (path, address), client in known:
            del client["seen"], client["last_seen"]
            paths.setdefault(path, []).append({"address": address, **client})
        return paths


__all__ = ["ReaderHistory", "ReaderStats", "ReceiverReport", "parse_receiver_report"]
