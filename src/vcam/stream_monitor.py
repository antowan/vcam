"""Reads every published stream back on this machine, to measure what it sends.

One thread follows them all: every 20 ms it empties each connection into one
buffer and hands the bytes to the stream's :class:`~vcam.stream_meter.StreamMeter`.
Reading back sees what a reader sees, the same way whatever serves the stream.
"""

from __future__ import annotations

import contextlib
import logging
import math
import socket
import threading
import time
from concurrent.futures import Future, ThreadPoolExecutor
from dataclasses import dataclass, field
from typing import Any

from .annexb import parameter_sets
from .errors import RtspFramingError
from .parameter_sets import describe
from .rtsp_client import RtspClient, RtspClientError
from .rtsp_messages import ENGINE_USER_AGENT, build_interleaved
from .sdp import DEFAULT_CLOCK_RATE, MediaDescription
from .stream_meter import Format, StreamMeter, Track

logger = logging.getLogger(__name__)

#: Seconds between two reads of a connection: long enough to find many packets
#: at once, short enough for the sockets' buffers.
READ_INTERVAL = 0.02
SAMPLE_INTERVAL = 1.0
RETRY_DELAY = 1.0
#: MediaMTX closes a connection that sent it nothing for a minute, however well it
#: reads. An empty RTCP receiver report is enough, and gets no reply.
KEEPALIVE_INTERVAL = 15.0
_EMPTY_REPORT = b"\x80\xc9\x00\x01" + bytes(4)
#: Seconds before a thread that failed is started again.
RESTART_DELAY = 10.0
_BUFFER = 1 << 20
#: Reads of one connection in a row, so that a fast one cannot hold the others up.
_READS = 4

#: A stream's port and path.
Key = tuple[int, str]


@dataclass(frozen=True, slots=True)
class Target:
    """A stream to follow, and where to read it."""

    url: str = field(repr=False)
    username: str | None = None
    password: str | None = field(default=None, repr=False)
    generation: int | None = None
    """Its publisher's: another one is another connection."""
    published: bool = True
    """Whether there is something to read now. If not, its counters wait."""


Opened = tuple[socket.socket, bytes, Track]


def _open(target: Target) -> Opened:
    client = RtspClient(target.url, target.username, target.password, user_agent=ENGINE_USER_AGENT)
    try:
        session = client.open(video_only=True)
        ((index, channel),) = session.channels.items()
        media = session.description.media[index]
        formats = {kind: _format(media, kind) for kind in media.payload_types or [96]}
        track = Track(channel, formats)
        sock, rest = client.detach()
    finally:
        client.close()
    sock.setblocking(False)
    return sock, rest, track


def _format(media: MediaDescription, payload_type: int) -> Format:
    encoding = media.encoding(payload_type)
    return Format(
        encoding,
        media.clock_rate(payload_type) or DEFAULT_CLOCK_RATE,
        describe(encoding or "", parameter_sets(media, payload_type)),
    )


class _Reading:
    """One stream's connection, when it has one, and its meter."""

    def __init__(self, key: Key, target: Target) -> None:
        self.key, self.target = key, target
        self.meter = StreamMeter()
        self.opening: Future[Opened] | None = None
        self.retry_at = 0.0
        self._socket: socket.socket | None = None
        self._rest = b""
        """The start of a packet, whose end has not come yet."""
        self._keepalive = b""
        self._keepalive_at = 0.0

    @property
    def connected(self) -> bool:
        return self._socket is not None

    def aim(self, target: Target) -> None:
        """Follow the stream where ``target`` says it is now."""
        if target != self.target:
            self.target = target
            self.close()
            self.retry_at = 0.0

    def close(self) -> None:
        sock, self._socket, self._rest = self._socket, None, b""
        if sock is not None:
            sock.close()
        if self.opening is not None:
            opening, self.opening = self.opening, None
            if not opening.cancel():
                opening.add_done_callback(_discard)

    def settle(self, now: float) -> None:
        """Take the connection being opened, once it is."""
        if self.opening is None or not self.opening.done():
            return
        opening, self.opening = self.opening, None
        try:
            self._socket, self._rest, track = opening.result()
        except (RtspClientError, OSError, ValueError) as exc:
            logger.debug("measuring %s:%s: %s", *self.key, exc)
            self.retry_at = now + RETRY_DELAY
            return
        self._keepalive = build_interleaved(track.channel + 1, _EMPTY_REPORT)
        self._keepalive_at = now + KEEPALIVE_INTERVAL
        self.meter.connected(track, now, time.time())

    def drain(self, buffer: bytearray, now: float) -> None:
        """Measure what came since the last time."""
        if self._socket is None:
            return
        view = memoryview(buffer)
        for _ in range(_READS):
            kept = len(self._rest)
            view[:kept] = self._rest
            try:
                count = self._socket.recv_into(view[kept:])
            except BlockingIOError:
                return
            except OSError as exc:
                self._lost(now, exc)
                return
            if not count:
                self._lost(now, "ended")
                return
            end = kept + count
            try:
                used = self.meter.scan(buffer, end, now)
            except RtspFramingError as exc:
                self._lost(now, exc)
                return
            self._rest = bytes(view[used:end])

    def keep_alive(self, now: float) -> None:
        if self._socket is None or now < self._keepalive_at:
            return
        self._keepalive_at = now + KEEPALIVE_INTERVAL
        try:
            # A dozen bytes that do not fit: the server has long stopped reading.
            sent = self._socket.send(self._keepalive)
        except OSError as exc:
            self._lost(now, exc)
            return
        if sent < len(self._keepalive):
            self._lost(now, "the server reads nothing")

    def follow_up(self, buffer: bytearray, now: float) -> None:
        """Take what happened since the last time. A surprise costs this stream alone."""
        try:
            self.settle(now)
            self.drain(buffer, now)
            self.keep_alive(now)
        except Exception:
            logger.exception("%s:%s is no longer measured", *self.key)
            self.close()
            self.retry_at = math.inf

    def _lost(self, now: float, why: object) -> None:
        logger.debug("measuring %s:%s: %s", *self.key, why)
        self.close()
        self.retry_at = now + RETRY_DELAY


def _discard(opening: Future[Opened]) -> None:
    with contextlib.suppress(Exception):
        opening.result()[0].close()


class StreamMonitor:
    """Measures the streams it is told to follow, on a thread of its own.

    What goes wrong here is only a stream that is not measured: it is tried
    again, and the stream itself is left alone.
    """

    def __init__(self) -> None:
        self._targets: dict[Key, Target] = {}
        self._measures: dict[Key, dict[str, Any] | None] = {}
        self._stop = threading.Event()
        self._thread: threading.Thread | None = None

    def follow(self, targets: dict[Key, Target]) -> None:
        """Measure ``targets`` from now on, and forget the other streams."""
        self._targets = targets
        to_read = any(target.published for target in targets.values())
        running = self._thread is not None and self._thread.is_alive()
        if to_read and not running and not self._stop.is_set():
            self._thread = threading.Thread(target=self._run, name="vcam-streams", daemon=True)
            self._thread.start()

    def measures(self) -> dict[Key, dict[str, Any] | None]:
        """The last sample of each stream; None for one that was never read."""
        return self._measures

    def close(self) -> None:
        self._stop.set()
        if self._thread is not None:
            self._thread.join(timeout=5)

    def _run(self) -> None:
        readings: dict[Key, _Reading] = {}
        buffer, failed = bytearray(_BUFFER), False
        sample_at = time.monotonic() + SAMPLE_INTERVAL
        openers = ThreadPoolExecutor(max_workers=4, thread_name_prefix="vcam-streams-open")
        try:
            while not self._stop.wait(READ_INTERVAL):
                now = time.monotonic()
                self._aim(readings, openers, now)
                for reading in readings.values():
                    reading.follow_up(buffer, now)
                if now >= sample_at:
                    sample_at = max(sample_at + SAMPLE_INTERVAL, now)
                    self._measures = {
                        key: reading.meter.sample(now, reading=reading.connected)
                        for key, reading in readings.items()
                    }
        except Exception:
            logger.exception("the streams are not measured for %g s", RESTART_DELAY)
            self._measures = {}
            failed = True
        finally:
            for reading in readings.values():
                reading.close()
            openers.shutdown(wait=False, cancel_futures=True)
        if failed:
            self._stop.wait(RESTART_DELAY)  # follow() then starts another thread.

    def _aim(self, readings: dict[Key, _Reading], openers: ThreadPoolExecutor, now: float) -> None:
        targets = self._targets
        for key in readings.keys() - targets.keys():
            readings.pop(key).close()
        for key, target in targets.items():
            reading = readings.get(key)
            if reading is None:
                reading = readings[key] = _Reading(key, target)
            reading.aim(target)
            if (
                target.published
                and not reading.connected
                and reading.opening is None
                and now >= reading.retry_at
            ):
                reading.opening = openers.submit(_open, target)
