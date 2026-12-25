"""Relay a live RTSP stream through the engine's own RTSP server.

A faulted copy of a stream that MediaMTX serves (ADR 0008) is a *relay*: the
server reads the clean stream once, on loopback, and hands its packets to every
reader of the copy, each through its own network faults. The bytes stay the
publisher's; only the SDP's control URLs and origin are the server's own.

The upstream is read on demand: from the first reader of the copy until a
moment after the last one leaves, so an unread copy costs nothing and is not
counted as a reader by MediaMTX. When the upstream session ends (its publisher
restarted, the camera is being reconfigured), the readers of the copy are
disconnected, as MediaMTX disconnects the readers of a path whose publisher
leaves, and the relay keeps trying to read it again for the next reader.
"""

from __future__ import annotations

import logging
import threading
import time
from collections import deque
from dataclasses import dataclass, field
from urllib.parse import urlsplit

from . import sdp
from .netfaults import OutageMode
from .rtsp_client import RtspClient, RtspClientError, Session
from .rtsp_replay import (
    Connection,
    Reader,
    ReaderLink,
    Route,
    Served,
    ServedTrack,
    route_outage,
)

logger = logging.getLogger("vcam")

#: How long a reader's first DESCRIBE waits for the upstream session.
CONNECT_WAIT = 3.0
#: How long the upstream stays open after its last reader left.
LINGER = 10.0
#: Upstream retries back off from the first value to the second.
RETRY_DELAYS = (0.25, 2.0)
#: Upstream keep-alive interval, well inside MediaMTX's session timeout.
KEEPALIVE_INTERVAL = 15.0
#: Packets queued for one reader; past it the oldest is dropped, so a slow
#: reader never holds back the upstream or the other readers. About 4 s of a
#: 4 Mbit/s stream.
QUEUE_LIMIT = 2048


@dataclass(frozen=True)
class Upstream:
    """Where a relay reads its stream."""

    url: str
    username: str | None = None
    password: str | None = None


@dataclass(eq=False)
class Subscription:
    """One reader's queue of upstream packets: ``(track index, packet, is RTCP)``."""

    tracks: frozenset[int]
    limit: int
    dropped: int = 0
    """Packets dropped because this reader fell behind by ``limit``."""
    closed: bool = False
    _queue: deque[tuple[int, bytes, bool]] = field(default_factory=deque, repr=False)
    _ready: threading.Condition = field(default_factory=threading.Condition, repr=False)

    def put(self, track_index: int, packet: bytes, rtcp: bool = False) -> None:
        if track_index not in self.tracks:
            return
        with self._ready:
            if len(self._queue) >= self.limit:
                self._queue.popleft()
                self.dropped += 1
            self._queue.append((track_index, packet, rtcp))
            self._ready.notify()

    def get(self, timeout: float) -> tuple[int, bytes, bool] | None:
        """The next packet, or None after ``timeout`` or once closed and empty."""
        with self._ready:
            if not self._queue and not self.closed:
                self._ready.wait(timeout)
            return self._queue.popleft() if self._queue else None

    def close(self) -> None:
        with self._ready:
            self.closed = True
            self._ready.notify_all()


class RelayFeed:
    """One upstream session, read while someone needs it, shared by every reader."""

    def __init__(
        self,
        upstream: Upstream,
        *,
        name: str = "relay",
        linger: float = LINGER,
        timeout: float = 3.0,
    ) -> None:
        parts = urlsplit(upstream.url)
        if parts.scheme != "rtsp" or not parts.hostname:
            raise ValueError(f"relay {name}: not an rtsp:// URL: {upstream.url!r}")
        self.upstream = upstream
        self.name = name
        self.linger = linger
        self.timeout = timeout
        self._lock = threading.Condition()
        self._session: Session | None = None
        self._subscribers: set[Subscription] = set()
        self._wanted_until = 0.0
        self._closed = False
        self._error: str | None = None
        self._thread: threading.Thread | None = None
        self.sessions = 0
        """Upstream sessions opened so far."""

    # -- for the server ------------------------------------------------------

    def description(self, wait: float | None = None) -> sdp.SessionDescription | None:
        """The upstream's description, reading it if needed; None if it cannot be read now.

        Waits up to ``wait`` (:data:`CONNECT_WAIT` by default) for the session.
        """
        deadline = time.monotonic() + (CONNECT_WAIT if wait is None else wait)
        with self._lock:
            self._want()
            while self._session is None and not self._closed:
                remaining = deadline - time.monotonic()
                if remaining <= 0:
                    return None
                self._lock.wait(remaining)
            return self._session.description if self._session is not None else None

    def subscribe(self, tracks: set[int]) -> Subscription | None:
        """A queue of the upstream's packets on ``tracks``; None without a session."""
        with self._lock:
            if self._session is None or self._closed:
                return None
            subscription = Subscription(frozenset(tracks), QUEUE_LIMIT)
            self._subscribers.add(subscription)
            return subscription

    def unsubscribe(self, subscription: Subscription) -> None:
        subscription.close()
        with self._lock:
            self._subscribers.discard(subscription)
            self._want()

    @property
    def readers(self) -> int:
        with self._lock:
            return len(self._subscribers)

    @property
    def state(self) -> dict[str, object]:
        """``upstream`` (``reading``, ``connecting`` or ``idle``) and the last error."""
        with self._lock:
            if self._session is not None:
                upstream = "reading"
            elif self._thread is not None and self._thread.is_alive():
                upstream = "connecting"
            else:
                upstream = "idle"
            report: dict[str, object] = {"upstream": upstream, "sessions": self.sessions}
            if self._error is not None:
                report["error"] = self._error
            return report

    def close(self) -> None:
        with self._lock:
            self._closed = True
            subscribers = list(self._subscribers)
            self._subscribers.clear()
            self._lock.notify_all()
        for subscription in subscribers:
            subscription.close()
        thread = self._thread
        if thread is not None and thread is not threading.current_thread():
            thread.join(timeout=self.timeout + 1)

    # -- the upstream thread -------------------------------------------------

    def _want(self) -> None:
        """Someone needs the upstream: keep it open for ``linger`` more, starting it if needed.

        Called with the lock held.
        """
        self._wanted_until = time.monotonic() + self.linger
        if self._closed:
            return
        if self._thread is None or not self._thread.is_alive():
            self._thread = threading.Thread(
                target=self._run, name=f"vcam-relay-{self.name}", daemon=True
            )
            self._thread.start()
        self._lock.notify_all()

    def _needed(self) -> bool:
        """Called with the lock held."""
        return not self._closed and (
            bool(self._subscribers) or time.monotonic() < self._wanted_until
        )

    def _carry_on(self) -> bool:
        """Whether to keep reading; if not, the thread is gone as far as :meth:`_want` sees.

        Decided under the lock that :meth:`_want` takes, so a reader that comes
        as the last one's linger runs out either keeps this thread or starts a
        new one, never waits on a thread on its way out.
        """
        with self._lock:
            if self._needed():
                return True
            if self._thread is threading.current_thread():
                self._thread = None
            return False

    def _run(self) -> None:
        delay = RETRY_DELAYS[0]
        while self._carry_on():
            client = RtspClient(
                self.upstream.url,
                self.upstream.username,
                self.upstream.password,
                timeout=self.timeout,
            )
            try:
                session = client.open()
            except (RtspClientError, OSError) as exc:
                client.close()
                self._failed(str(exc))
                with self._lock:
                    self._lock.wait(delay)
                delay = min(delay * 2, RETRY_DELAYS[1])
                continue
            delay = RETRY_DELAYS[0]
            with self._lock:
                self._session = session
                self._error = None
                self.sessions += 1
                self._lock.notify_all()
            logger.info("relay %s: reading %s", self.name, self.upstream.url)
            try:
                self._read(client, session)
            except (RtspClientError, OSError) as exc:
                self._failed(str(exc))
            finally:
                client.close()
                self._end_session()

    def _read(self, client: RtspClient, session: Session) -> None:
        """Hand every upstream packet to the readers until nobody needs it any more."""
        tracks = {
            channel + offset: (index, offset == 1)
            for index, channel in session.channels.items()
            for offset in (0, 1)
        }
        keepalive = time.monotonic() + KEEPALIVE_INTERVAL
        checked = time.monotonic()
        for frame in client.frames():
            track = tracks.get(frame.channel)
            if track is not None:
                with self._lock:
                    subscribers = list(self._subscribers)
                for subscription in subscribers:
                    subscription.put(track[0], frame.payload, track[1])
            now = time.monotonic()
            if now >= keepalive:
                client.keepalive()
                keepalive = now + KEEPALIVE_INTERVAL
            if now - checked >= 0.5:
                checked = now
                with self._lock:
                    needed = self._needed()
                if not needed:
                    logger.info("relay %s: no reader left, closing the upstream", self.name)
                    return

    def _failed(self, error: str) -> None:
        with self._lock:
            first = self._error != error
            self._error = error
        if first:
            logger.warning("relay %s: %s", self.name, error)

    def _end_session(self) -> None:
        """The upstream session is over: so is every reader's, as behind MediaMTX."""
        with self._lock:
            self._session = None
            subscribers = list(self._subscribers)
            self._subscribers.clear()
        for subscription in subscribers:
            subscription.close()


def _clock_rate(media: sdp.MediaDescription) -> int:
    types = media.payload_types
    return media.clock_rate(types[0]) if types else sdp.DEFAULT_CLOCK_RATE


@dataclass(eq=False)
class RelayProgram:
    """A live stream relayed at the server's routes; see :class:`vcam.rtsp_replay.Served`."""

    feed: RelayFeed
    name: str = "relay"
    routes: tuple[Route, ...] = ()
    late_packets: int = field(default=0, init=False)
    """Always 0: a relay sends each packet as it arrives."""
    started_ns: int = field(default_factory=time.monotonic_ns, init=False)

    def outage(self, route: Route | None) -> OutageMode | None:
        return route_outage(route, self.started_ns)

    def same_playback(self, other: Served) -> bool:
        return isinstance(other, RelayProgram) and other.feed is self.feed

    def tracks(self, route: Route) -> list[ServedTrack]:
        description = self.feed.description()
        if description is None:
            return []
        indexes = range(len(description.media))
        if route.track is not None:
            indexes = range(0)
            for index, media in enumerate(description.media):
                if route.track in (index, media.media_type):
                    indexes = range(index, index + 1)
                    break
        return [
            ServedTrack(index, f"trackID={index}", _clock_rate(description.media[index]))
            for index in indexes
        ]

    def sdp(self, route: Route) -> str:
        description = self.feed.description() or sdp.SessionDescription()
        served = self.tracks(route)
        only = served[0].index if route.track is not None and served else None
        return sdp.render(description, session_name="vcam relay", only=only)

    def play(self, connection: Connection) -> tuple[Reader, dict[str, bytes]]:
        # No RTP-Info: a live stream's next packet is not known in advance.
        return _RelayPlayer(connection, self), {}

    def close(self) -> None:
        self.feed.close()


class _RelayPlayer(Reader):
    """Sends the upstream's packets to one reader as they arrive, through its faults."""

    def __init__(self, connection: Connection, program: RelayProgram) -> None:
        super().__init__(name="vcam-relay-player", daemon=True)
        self._connection = connection
        self._program = program
        self._link = ReaderLink(connection, program)
        self._stop = threading.Event()
        self._subscription: Subscription | None = None

    @property
    def slow_drops(self) -> int:
        subscription = self._subscription
        return subscription.dropped if subscription is not None else 0

    def stop(self) -> None:
        self._stop.set()
        subscription = self._subscription
        if subscription is not None:
            subscription.close()

    def run(self) -> None:
        feed = self._program.feed
        subscription = feed.subscribe(set(self._connection.transports))
        if subscription is None:
            self._connection.end_of_stream()
            return
        self._subscription = subscription
        if self._stop.is_set():
            subscription.close()
        ended = False
        try:
            ended = self._relay(subscription)
        finally:
            feed.unsubscribe(subscription)
        if ended and not self._stop.is_set():
            # The upstream session ended: hang up, as the clean stream's
            # server does when its publisher leaves.
            self._connection.end_of_stream()

    def _relay(self, subscription: Subscription) -> bool:
        """Relay until stopped; True when the upstream ended the session."""
        link, connection = self._link, self._connection
        while not self._stop.is_set():
            due = link.next_due()
            item = subscription.get(0.5 if due is None else max(0.0, due - time.perf_counter()))
            now = time.perf_counter()
            # Checked even when nothing arrives: an outage resets a reader that
            # sends no request, and a stall throws away what was queued.
            if link.up():
                link.flush(now)
            elif connection.aborted:
                return False
            if item is None:
                if subscription.closed:
                    return not self._stop.is_set()
                continue
            track_index, packet, rtcp = item
            if not link.send(track_index, packet, now, rtcp=rtcp):
                return False
        return False


__all__ = ["RelayFeed", "RelayProgram", "Subscription", "Upstream"]
