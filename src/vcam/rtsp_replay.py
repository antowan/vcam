"""A minimal RTSP server that replays captured RTP packets verbatim.

Everything a general-purpose media server does — depacketising, transcoding,
re-packetising — is exactly what would destroy the value of a capture, so this
server does none of it. It negotiates a session, then hands the reader the
recorded packets unchanged, at the intervals they were recorded with.

By default every reader gets its own copy of the capture from packet 0. With
an epoch, readers share one timeline instead (see :mod:`vcam.replay_timeline`).

One listener serves one capture (``vcam replay``) or several *programs*, each
at its own paths (the capture server of ``vcam run``, see
:mod:`vcam.capture_server`). A program is anything :class:`Served` describes:
a capture (:class:`Program`), or a live stream relayed from another server
(:mod:`vcam.rtsp_relay`).
"""

from __future__ import annotations

import base64
import contextlib
import copy
import errno
import logging
import secrets
import socket
import socketserver
import struct
import threading
import time
from dataclasses import dataclass, field
from typing import Protocol
from urllib.parse import urlsplit

from . import rtp
from .netfaults import FaultStage, NetworkFaults, OutageMode, Refusal, outage_down
from .reader_stats import ReaderHistory, ReaderStats
from .replay_source import ReplaySource, ReplayTrack, TimelineEntry, find_track
from .replay_timeline import Join, SharedTimeline
from .rtp_sender import Pacer, PortRange, RtpSender, bind_rtp_pair
from .rtsp_messages import (
    ENGINE_USER_AGENT,
    InterleavedFrame,
    RtspFramingError,
    RtspMessage,
    RtspStreamParser,
    build_interleaved,
    build_response,
    is_loopback,
    parse_port_pair,
    parse_transport,
    peer_host,
)

logger = logging.getLogger("vcam")

SERVER_NAME = "vcam-replay"
SESSION_TIMEOUT = 60
#: Give the reader a moment to finish PLAY bookkeeping before the first packet.
START_DELAY = 0.05
#: How long a reader's socket blocks in ``recv`` before the handler re-checks
#: whether the server is stopping. This is what makes shutdown prompt.
READ_TIMEOUT = 0.5
#: How long a reader over TCP may take nothing before it is disconnected. The
#: default of ``server.write_timeout``, which sets MediaMTX's and not this one.
WRITE_TIMEOUT = 10.0
#: Seconds of silence before a reader's connection is probed, then between
#: probes, and how many unanswered ones end it: a minute in all.
KEEPALIVE_IDLE, KEEPALIVE_INTERVAL, KEEPALIVE_PROBES = 30, 10, 3
#: How long stopping a reader waits for its player thread to unwind. The pacer
#: checks for a stop between packets, so this only has to cover one send.
PLAYER_JOIN_TIMEOUT = 2.0

#: Seconds a vanished reader can have been gone when its connection ends: the
#: probes above, and a margin.
VANISHED_WITHIN = KEEPALIVE_IDLE + KEEPALIVE_INTERVAL * KEEPALIVE_PROBES + 5.0

#: Errors of a connection whose other end cannot be reached any more.
_LINK_LOST = frozenset({errno.ETIMEDOUT, errno.EHOSTUNREACH, errno.ENETUNREACH, errno.EHOSTDOWN})

PUBLIC_METHODS = "OPTIONS, DESCRIBE, SETUP, PLAY, TEARDOWN, GET_PARAMETER, SET_PARAMETER"

_REASONS = {
    200: "OK",
    400: "Bad Request",
    401: "Unauthorized",
    404: "Not Found",
    454: "Session Not Found",
    455: "Method Not Valid In This State",
    461: "Unsupported Transport",
    500: "Internal Server Error",
    501: "Not Implemented",
    503: "Service Unavailable",
}


class _Transport:
    """Where one track's packets go for one reader, and where its RTCP comes from."""

    def send_rtp(self, data: bytes) -> None:  # pragma: no cover - interface
        raise NotImplementedError

    def send_rtcp(self, data: bytes) -> None:  # pragma: no cover - interface
        raise NotImplementedError

    def receive_rtcp(self) -> list[bytes]:
        """What the reader sent on a port of its own since the last call."""
        return []

    def close(self) -> None:
        pass


class _InterleavedTransport(_Transport):
    def __init__(self, connection: Connection, channel: int) -> None:
        self._connection = connection
        self.channel = channel

    def send_rtp(self, data: bytes) -> None:
        self._connection.send_raw(build_interleaved(self.channel, data))

    def send_rtcp(self, data: bytes) -> None:
        self._connection.send_raw(build_interleaved(self.channel + 1, data))


class _UdpTransport(_Transport):
    """Sends one track over UDP, holding both halves of an RTP/RTCP port pair.

    A capture's packets all go from *sender*: they are replayed as recorded.
    *rtcp* sends a relayed stream's RTCP, and is held in any case: RFC 3550
    pairs each even RTP port with the odd port above it, and clients derive the
    RTCP port that way rather than being told it: their receiver reports arrive
    there.
    """

    def __init__(
        self,
        sender: RtpSender,
        rtcp: RtpSender,
        address: tuple[str, int],
        rtcp_address: tuple[str, int] | None = None,
    ) -> None:
        self._sender = sender
        self._rtcp = rtcp
        self.address = address
        self.rtcp_address = rtcp_address or (address[0], address[1] + 1)

    @property
    def server_port(self) -> int:
        return self._sender.port

    def send_rtp(self, data: bytes) -> None:
        self._sender.send_to(data, self.address)

    def send_rtcp(self, data: bytes) -> None:
        self._rtcp.send_to(data, self.rtcp_address)

    def receive_rtcp(self) -> list[bytes]:
        return self._rtcp.receive_from(self.address[0])

    def close(self) -> None:
        self._sender.close()
        self._rtcp.close()


@dataclass(frozen=True)
class Route:
    """One path a program is served at, and who may read it there."""

    path: str
    credentials: str | None = None
    """Base64 of ``username:password`` for Basic authentication, or None."""
    loopback_only: bool = False
    """Only readers on this host may use it (derived streams read it)."""
    track: int | str | None = None
    """Serve this track alone (see :func:`find_track`); None serves every track."""
    faults: NetworkFaults | None = field(default=None, compare=False)
    """Network faults between the server and each reader of this route.

    Left out of equality on purpose: new values reach the readers already
    connected instead of disconnecting them (see :meth:`ReplayServer.add_program`).
    """
    down: OutageMode | None = field(default=None, compare=False)
    """The link is down for as long as this is set, whatever ``faults`` says.

    Left out of equality for the same reason.
    """
    refusing: Refusal | None = field(default=None, compare=False)
    """What a new reader gets for as long as this is set; those that play go on."""

    @classmethod
    def build(
        cls,
        path: str,
        username: str | None = None,
        password: str | None = None,
        *,
        loopback_only: bool = False,
        track: int | str | None = None,
        faults: NetworkFaults | None = None,
        down: OutageMode | None = None,
        refusing: Refusal | None = None,
    ) -> Route:
        if (username is None) != (password is None):
            raise ValueError("username and password must be given together")
        if username is not None and not password:
            # An empty password would disable authentication entirely, which is
            # the opposite of what asking for it means.
            raise ValueError("password must not be empty when a username is set")
        credentials = (
            base64.b64encode(f"{username}:{password}".encode()).decode("ascii")
            if username is not None
            else None
        )
        path = path.strip("/")
        return cls(path, credentials, loopback_only, track, faults, down, refusing)

    def tracks(self, source: ReplaySource) -> list[ReplayTrack]:
        """The tracks served here: every one, or the one ``track`` names if the capture has it."""
        if self.track is None:
            return list(source.tracks)
        found = find_track(source.tracks, self.track)
        return [found] if found is not None else []


@dataclass(frozen=True)
class ServedTrack:
    """A track as a reader sets it up: its index, and the control after the route's path."""

    index: int
    control: str
    clock_rate: int
    """Units of its RTP timestamps per second, which its readers' jitter is in."""


class Reader(threading.Thread):
    """Sends a program to one reader, until stopped or the program ends."""

    @property
    def slow_drops(self) -> int:
        """Packets the reader never got because it reads too slowly.

        Read from other threads while this one may be blocked on that reader's
        socket. 0 for a program that waits for its reader instead.
        """
        return 0

    def stop(self) -> None:  # pragma: no cover - interface
        raise NotImplementedError


class Served(Protocol):
    """What the server needs of a program: a capture (:class:`Program`) or a relay."""

    name: str
    routes: tuple[Route, ...]
    started_ns: int
    """Where the program's outages count from (see :func:`route_outage`)."""
    late_packets: int

    def outage(self, route: Route | None) -> OutageMode | None: ...

    def same_playback(self, other: Served) -> bool:
        """Whether ``other`` sends exactly what this sends, routes aside."""
        ...

    def tracks(self, route: Route) -> list[ServedTrack]:
        """The tracks ``route`` serves now; none answers its readers 404."""
        ...

    def sdp(self, route: Route) -> str: ...

    def play(self, connection: Connection) -> tuple[Reader, dict[str, bytes]]:
        """A reader for ``connection``, not started, and the first packet of each track.

        The packets, by track control, fill the RTP-Info of the PLAY reply.
        """
        ...

    def close(self) -> None:
        """Release what the program holds once the server stops serving it."""
        ...


def route_outage(route: Route | None, start_ns: int) -> OutageMode | None:
    """The outage ``route`` is in now, its schedule counted from ``start_ns``.

    Every reader of the route meets the same outage at the same time, as they
    would behind one failed link.
    """
    if route is not None and route.down is not None:
        return route.down
    if route is None or route.faults is None or route.faults.outage is None:
        return None
    elapsed = (time.monotonic_ns() - start_ns) / 1e9
    outage = route.faults.outage
    return outage.mode if outage_down(outage, elapsed) else None


@dataclass(eq=False)
class Program:
    """One capture, its timeline and the paths it is served at."""

    source: ReplaySource
    name: str = "replay"
    routes: tuple[Route, ...] = ()
    loop: bool = True
    speed: float = 1.0
    rewrite_on_loop: bool = True
    epoch_ns: int | None = None
    """Shared timeline start on ``time.monotonic_ns``; None gives each reader its own."""
    loop_period: float | None = None
    """Replaces the capture's own loop length on a shared timeline (scenes)."""
    loop_steps: list[tuple[int, int]] = field(init=False, repr=False)
    shared: SharedTimeline | None = field(init=False, repr=False)
    late_packets: int = field(default=0, init=False)
    """Packets sent after their deadline, over every reader so far."""
    started_ns: int = field(default_factory=time.monotonic_ns, init=False)
    """When the program was made: where its outages count from without an epoch."""

    def __post_init__(self) -> None:
        source, loop = self.source, self.loop
        if self.speed <= 0:
            raise ValueError("speed must be greater than zero")
        if self.epoch_ns is not None and not (loop and self.rewrite_on_loop):
            raise ValueError("a shared timeline needs loop and rewrite_on_loop")
        if self.epoch_ns is not None and source.loop_period() <= 0:
            raise ValueError("a shared timeline needs a capture with at least two packets")
        if self.loop_period is not None and (self.epoch_ns is None or self.loop_period <= 0):
            raise ValueError("loop_period needs a shared timeline and must be positive")
        self.loop_steps = self._plan_loop_steps()
        self.shared = (
            SharedTimeline.build(source, self.epoch_ns, self.speed, self.loop_period)
            if self.epoch_ns is not None
            else None
        )

    def with_routes(self, routes: tuple[Route, ...]) -> Program:
        """This playback at other routes; the capture is not walked again."""
        program = copy.copy(self)
        program.routes = routes
        return program

    def _plan_loop_steps(self) -> list[tuple[int, int]]:
        """Per-packet sequence and timestamp increments for each extra loop.

        Precomputed because it depends only on the capture: at playback time a
        packet's Nth-loop header is ``original + N * step``, which keeps both
        counters monotonic without touching the payload.

        Empty when no rewriting will happen, so a one-shot or deliberately raw
        replay does not walk the whole timeline at startup.
        """
        if not self.loop or not self.rewrite_on_loop:
            return []

        source = self.source
        tracks = {track.index: track for track in source.tracks}
        override = self.loop_period
        loop_period = override if override is not None else source.loop_period()
        steps: list[tuple[int, int]] = []

        for entry in source.timeline:
            track = tracks.get(entry.track_index)
            header = rtp.parse(entry.data)
            if track is None or header is None:
                steps.append((0, 0))
                continue
            span = track.ssrc_spans.get(header.ssrc)
            sequence_step = span.span if span is not None else 0
            if override is not None:
                # A scene sets the loop length: the RTP clock follows it, so
                # it never drifts from the wall clock, and only has to clear
                # the last timestamp of the loop before.
                timestamp_step = max(
                    round(loop_period * track.clock_rate),
                    span.timestamp_span + 1 if span is not None else 0,
                )
            else:
                # Wall clock and RTP clock rarely agree exactly; take whichever
                # advances further so the next loop can never start behind this one.
                timestamp_step = max(
                    round(loop_period * track.clock_rate),
                    span.timestamp_step() if span is not None else 0,
                )
            steps.append((sequence_step, timestamp_step))

        return steps

    def outage(self, route: Route | None) -> OutageMode | None:
        """The outage ``route`` is in now, counted from the program's timeline."""
        start = self.epoch_ns if self.epoch_ns is not None else self.started_ns
        return route_outage(route, start)

    def same_playback(self, other: Served) -> bool:
        return (
            isinstance(other, Program)
            and self.source is other.source
            and (self.loop, self.speed, self.rewrite_on_loop)
            == (other.loop, other.speed, other.rewrite_on_loop)
            and (self.epoch_ns, self.loop_period) == (other.epoch_ns, other.loop_period)
        )

    def tracks(self, route: Route) -> list[ServedTrack]:
        return [
            ServedTrack(track.index, track.control, track.clock_rate)
            for track in route.tracks(self.source)
        ]

    def sdp(self, route: Route) -> str:
        served = route.tracks(self.source)
        only = served[0].index if route.track is not None and served else None
        return self.source.sdp_text(only=only)

    def play(self, connection: Connection) -> tuple[Reader, dict[str, bytes]]:
        join = None
        if self.shared is not None:
            join = self.shared.join(time.monotonic_ns() + round(START_DELAY * 1e9))
        first: dict[str, bytes] = {}
        for track in self.source.tracks:
            if track.index in connection.transports:
                packet = self._first_packet(track, join)
                if packet is not None:
                    first[track.control] = packet
        return _Player(connection, join), first

    def close(self) -> None:
        """Nothing to release: the capture is shared data."""

    def _first_packet(self, track: ReplayTrack, join: Join | None) -> bytes | None:
        """The first packet ``track`` sends to a reader starting at ``join``."""
        if self.shared is None or join is None:
            return track.packets[0].data if track.packets else None
        found = self.shared.first_packets(join).get(track.index)
        if found is None:
            return None
        position, iteration = found
        entry = self.source.timeline[position]
        return _Player._packet(entry, position, iteration, self.loop_steps)


class ReaderLink:
    """One reader's end of the wire: its network faults, then its transports.

    Every reader thread sends through one, so faults behave the same whatever
    the program plays.
    """

    def __init__(self, connection: Connection, program: Served) -> None:
        self.connection = connection
        self.program = program

    def up(self) -> bool:
        """Whether the reader's link is up; act on its outage when it is not.

        A reset aborts the connection; a stall throws away what was queued.
        """
        outage = self.program.outage(self.connection.route)
        if outage is OutageMode.RESET:
            self.connection.abort()
            return False
        if outage is OutageMode.STALL:
            stage = self.connection.stage
            if stage is not None:
                stage.clear()
            return False
        return True

    def send(self, track_index: int, packet: bytes, at: float, *, rtcp: bool = False) -> bool:
        """Send ``packet``, or hand it to the reader's faults; False once the reader is gone.

        ``rtcp`` sends it on the track's RTCP channel or port, where a relay's
        upstream sent it; a capture sends everything where it was recorded.
        """
        connection = self.connection
        stage = connection.stage
        if stage is None:
            self._deliver(track_index, packet, rtcp)
            return True
        if connection.transport_for(track_index) is None:
            return True
        if not self.up():
            if connection.aborted:
                return False
            stage.drop()
            return True
        stage.push((track_index, packet, rtcp), len(packet), at, faulted=not rtp.is_rtcp(packet))
        self.flush(at)
        return True

    def next_due(self) -> float | None:
        stage = self.connection.stage
        return stage.next_due() if stage is not None else None

    def flush(self, now: float) -> None:
        """Send what the reader's faults release by ``now``."""
        stage = self.connection.stage
        if stage is None:
            return
        for track_index, packet, rtcp in stage.pop_due(now):
            self._deliver(track_index, packet, rtcp)

    def _deliver(self, track_index: int, packet: bytes, rtcp: bool) -> None:
        transport = self.connection.transport_for(track_index)
        if transport is None:
            return
        if rtcp:
            transport.send_rtcp(packet)
            return
        transport.send_rtp(packet)
        if not rtp.is_rtcp(packet):  # A capture may have recorded some among its RTP.
            stats = self.connection.stats
            stats.packets += 1
            stats.octets += len(packet)


class _Player(Reader):
    """Streams the capture timeline to one reader's transports."""

    def __init__(self, connection: Connection, join: Join | None = None) -> None:
        super().__init__(name="vcam-replay-player", daemon=True)
        self._connection = connection
        program = connection.program
        assert isinstance(program, Program), "a reader plays only once it is bound to a capture"
        self._program = program
        self._link = ReaderLink(connection, program)
        self._join = join
        self._pacer = Pacer()

    def stop(self) -> None:
        self._pacer.stop()

    def run(self) -> None:
        try:
            self._play()
        finally:
            # Reported on every exit, including a reader that hung up mid-pass:
            # a stream that could not be paced is exactly the case an operator
            # needs to hear about, and it is most often cut short.
            self._report_pacing()

    def _play(self) -> None:
        program = self._program
        source = program.source
        timeline = source.timeline
        if not timeline:
            return
        if program.shared is not None and self._join is not None:
            self._play_shared(program.shared, self._join)
            return

        steps = program.loop_steps
        loop_period = source.loop_period() or 0.0
        speed = program.speed
        iteration = 0
        base = time.perf_counter() + START_DELAY

        while not self._pacer.stopped:
            for position, entry in enumerate(timeline):
                deadline = base + entry.offset / speed
                if not self._wait(deadline):
                    return
                packet = self._packet(entry, position, iteration, steps)
                if not self._link.send(entry.track_index, packet, deadline):
                    return

            if not program.loop or loop_period <= 0:
                break
            iteration += 1
            base += loop_period / speed

        if not self._drain():
            return
        logger.debug("replay: playback finished for %s", self._connection.peer)
        if not self._pacer.stopped:
            # The capture is exhausted and we are not looping, so nothing will
            # ever arrive on this connection again. Hang up: a reader parked in
            # recv has no other way to learn the stream ended, and ffmpeg will
            # wait indefinitely rather than finish the file it is writing.
            self._connection.end_of_stream()

    def _play_shared(self, shared: SharedTimeline, join: Join) -> None:
        """Send from ``join`` on, with every deadline on the shared timeline.

        A shared timeline always loops, so this only returns when stopped.
        """
        timeline = shared.source.timeline
        steps = self._program.loop_steps
        speed = shared.speed
        # The epoch is on time.monotonic_ns; the pacer waits on perf_counter.
        epoch = shared.epoch_ns / 1e9 + (time.perf_counter() - time.monotonic_ns() / 1e9)
        iteration, start = join.iteration, join.position
        while not self._pacer.stopped:
            base = epoch + iteration * shared.period
            for position in range(start, len(timeline)):
                entry = timeline[position]
                deadline = base + entry.offset / speed
                if not self._wait(deadline):
                    return
                packet = self._packet(entry, position, iteration, steps)
                if not self._link.send(entry.track_index, packet, deadline):
                    return
            iteration, start = iteration + 1, 0

    # -- through the reader's network faults -----------------------------------

    def _wait(self, deadline: float) -> bool:
        """Wait for ``deadline``, sending what the reader's faults release meanwhile."""
        link = self._link
        while (due := link.next_due()) is not None and due < deadline:
            if due > time.perf_counter() and not self._pacer.wait_until(due):
                return False
            if not link.up():
                if self._connection.aborted:
                    return False
                break  # Stalled: the queue is gone, wait for the next packet.
            link.flush(max(due, time.perf_counter()))
        return self._pacer.wait_until(deadline)

    def _drain(self) -> bool:
        """Send what the reader's faults still hold once the timeline is over."""
        stage = self._connection.stage
        if stage is None:
            return True
        stage.release_held()
        link = self._link
        while (due := link.next_due()) is not None:
            if not self._pacer.wait_until(due):
                return False
            if not link.up():
                return not self._connection.aborted
            link.flush(max(due, time.perf_counter()))
        return True

    def _report_pacing(self) -> None:
        """Tell the operator if this machine could not keep up with the capture.

        The pacer counts packets it reached after their deadline had already
        passed. Absolute deadlines mean those do not push the rest of the
        stream late, so the replay stays in sync and the symptom is invisible
        from the outside -- but the reader still received a burst instead of
        the original spacing, which is worth knowing before blaming the camera.
        """
        late = self._pacer.late_packets
        route = self._connection.route
        # The engine's own reads are no readers, but what feeds a derived stream is.
        own_read = self._connection.internal and not (route is not None and route.loopback_only)
        if not late or own_read:
            return
        self._program.late_packets += late
        logger.warning(
            "replay: %d packet(s) were sent late to %s; this machine could not "
            "keep pace with the capture",
            late,
            self._connection.peer,
        )

    @staticmethod
    def _packet(
        entry: TimelineEntry,
        position: int,
        iteration: int,
        steps: list[tuple[int, int]],
    ) -> bytes:
        """Return the packet to send, rewritten only when looping."""
        if iteration == 0 or not steps:
            return entry.data
        sequence_step, timestamp_step = steps[position]
        header = rtp.parse(entry.data)
        if header is None:
            return entry.data
        return rtp.rewrite(
            entry.data,
            sequence=header.sequence + iteration * sequence_step,
            timestamp=header.timestamp + iteration * timestamp_step,
        )


class Connection:
    """Per-reader session state for one accepted TCP connection.

    Public for the programs that play to it (:class:`Served`); only the server makes one.
    """

    def __init__(self, sock: socket.socket, server: ReplayServer, peer: str) -> None:
        self.socket = sock
        self.server = server
        self.peer = peer
        self.session_id: str | None = None
        """Handed out at SETUP and echoed back, but never checked on later requests.

        That is a consequence of the design rather than a missing check: every
        piece of session state lives on this connection object, so a request
        can only ever reach the session belonging to the socket it arrived on.
        There is no lookup table to address, and so nothing another client
        could name. Enforcing the header would reject clients that send a
        stale or absent Session line without protecting anything.
        """
        self.transports: dict[int, _Transport] = {}
        self.player: Reader | None = None
        self.program: Served | None = server.default_program
        """What this reader plays: bound by its first DESCRIBE or SETUP."""
        self.route: Route | None = None
        self.stage: FaultStage[tuple[int, bytes, bool]] | None = None
        """This reader's network faults, made when it starts playing a route that has some."""
        self.stats = ReaderStats()
        self.played_path: str | None = None
        """The path this reader played first."""
        self.internal = False
        """The engine reading its own stream, for a thumbnail or a derived stream: no client."""
        self.client_number = 0
        """Its number in the server's history, once it played."""
        self.vanished = False
        """It ended without the reader closing it: a lost link, not a goodbye."""
        self.aborted = False
        """Reset by an outage: the handler closes the socket at once, without a FIN."""
        self._closing = False
        """Being closed: a send waiting for the reader gives up."""
        self._write_lock = threading.Lock()
        self._close_lock = threading.Lock()

    def send_raw(self, data: bytes) -> None:
        """Send all of ``data``, waiting for a reader that is slow to take it.

        A reader that takes nothing for :data:`WRITE_TIMEOUT` is disconnected:
        what it got ends in the middle of a frame, so nothing can follow.
        """
        with self._write_lock:
            try:
                taken = self._send_all(data)
            except OSError as exc:
                self.vanished = self.vanished or exc.errno in _LINK_LOST
                self.stop_player()
                return
        if not taken:
            if not self._closing:
                self.vanished = True
                logger.warning(
                    "replay: disconnecting reader %s: it took nothing for %g s",
                    self.peer,
                    WRITE_TIMEOUT,
                )
            self.disconnect()

    def _send_all(self, data: bytes) -> bool:
        """Send ``data``; False when the reader stopped taking it, or is being closed.

        Not ``sendall``: the socket's timeout is the handler's, for ``recv``, and
        ``sendall`` gives up after it without saying how much it sent.
        """
        left = memoryview(data)
        blocked_since: float | None = None
        while left:
            try:
                left = left[self.socket.send(left) :]
                blocked_since = None
            except TimeoutError:
                now = time.monotonic()
                if blocked_since is None:
                    blocked_since = now
                if self._closing or now - blocked_since >= WRITE_TIMEOUT:
                    return False
        return True

    @property
    def address(self) -> str:
        """The reader's host, without its port."""
        return peer_host(self.peer)

    def transport_for(self, track_index: int) -> _Transport | None:
        return self.transports.get(track_index)

    def set_up(self, track: ServedTrack, transport: _Transport, protocol: str) -> None:
        self.transports[track.index] = transport
        self.stats.set_up(track.index, protocol, track.clock_rate)

    def read_reports(self, frame: InterleavedFrame | None = None) -> None:
        """Take the reader's RTCP: ``frame`` over TCP, else what waits on its UDP ports."""
        with self._close_lock:
            transports = list(self.transports.items())
        for index, transport in transports:
            if frame is None:
                for data in transport.receive_rtcp():
                    self.stats.reported(index, data)
            elif (
                isinstance(transport, _InterleavedTransport)
                and frame.channel == transport.channel + 1
            ):
                self.stats.reported(index, frame.payload)

    def lost_link(self, error: OSError) -> None:
        """Note whether ``error``, met while waiting for the reader, says it vanished.

        A reset does over UDP, from a host that came back without the
        connection. Over TCP, closing with packets unread resets it as well.
        """
        reset = error.errno == errno.ECONNRESET and self.stats.transport == "udp"
        self.vanished = self.vanished or reset or error.errno in _LINK_LOST

    def start_player(self, player: Reader) -> None:
        self.stop_player()
        if self.played_path is None and self.route is not None:
            self.played_path = self.route.path
            self.internal = self.internal or self.route.loopback_only
            if not self.internal:
                self.client_number = self.server.history.connected(self.played_path, self.address)
        faults = self.route.faults if self.route is not None else None
        self.stage = FaultStage.build(faults) if faults is not None else None
        self.player = player
        player.start()

    def follow(self, route: Route) -> None:
        """Keep playing under ``route``, the same path with new faults (or none)."""
        self.route = route
        stage = self.stage
        if route.faults is None:
            if stage is not None:
                stage.update(NetworkFaults())
        elif stage is not None:
            stage.update(route.faults)
        elif self.player is not None:
            # Assigned once, read by the player on its next packet.
            self.stage = FaultStage.build(route.faults)

    def stop_player(self) -> None:
        # Deliberately *not* cleared before the join. close() is reached from
        # the handler's cleanup and from shutdown() at the same time; when this
        # claimed the player up front, the first caller joined it and the second
        # saw None and returned at once, so shutdown() could hand back control
        # while the player was still unwinding. Both callers must wait.
        player = self.player
        if player is None:
            return
        player.stop()
        # The player reaches us through send_raw() on a dead socket by way of
        # end_of_stream(), and a thread cannot join itself. It is on its way out
        # regardless, so leave self.player for whoever is not the player.
        if player is threading.current_thread():
            return
        # Signalling the pacer only asks the player to stop; joining is what
        # makes "the server has stopped streaming" true by the time we return.
        player.join(timeout=PLAYER_JOIN_TIMEOUT)
        if self.player is player:
            self.player = None

    def close(self) -> None:
        self._closing = True
        self.stop_player()
        # close() races with itself: the handler's cleanup, shutdown() and now
        # end_of_stream() can all reach it at once. Take the transports out of
        # the dict before closing them, or one caller iterates while another
        # clears ("dictionary changed size during iteration").
        with self._close_lock:
            transports = list(self.transports.values())
            self.transports.clear()
        for transport in transports:
            transport.close()

    def disconnect(self) -> None:
        """Release everything *and* unblock the handler thread.

        Closing the transports is not enough: the handler is parked in ``recv``
        on this socket, and until that returns it never runs its cleanup or
        re-checks whether the server is stopping.

        The socket is shut down *before* the transports so a player blocked in
        a send on a full buffer fails fast instead of holding up the join.
        """
        with contextlib.suppress(OSError):
            self.socket.shutdown(socket.SHUT_RDWR)
        self.close()

    def abort(self) -> None:
        """Reset the connection (a TCP RST, not a FIN), as a failing link does.

        Safe from the player thread. Only the handler thread closes the socket,
        in its cleanup: closing it here could free the descriptor while the
        handler still waits on it, for another reader's socket to reuse. A
        linger of zero makes that close a reset, and shutting down the reading
        half wakes the handler without sending anything.
        """
        self.aborted = True
        with contextlib.suppress(OSError):
            self.socket.setsockopt(socket.SOL_SOCKET, socket.SO_LINGER, struct.pack("ii", 1, 0))
        self.close()
        with contextlib.suppress(OSError):
            self.socket.shutdown(socket.SHUT_RD)

    def end_of_stream(self) -> None:
        """Hang up once the capture has been played out in full.

        This runs on the player thread itself, so ``stop_player``'s self-join
        guard is what keeps it from deadlocking.

        Unregistering last, as in the handler's cleanup, keeps the connection
        visible to ``shutdown`` for as long as this thread is still alive.
        """
        try:
            self.disconnect()
        finally:
            self.server.unregister(self)


def _keep_alive(sock: socket.socket) -> None:
    """Have the system end the connection of a reader that vanished, within a minute.

    A reader over UDP that loses power or its network closes nothing, and
    nothing sent to it over UDP ever fails: only its silent RTSP connection can
    tell. A live reader's system answers the probes, however idle it is.
    """
    # macOS names the idle time TCP_KEEPALIVE, Linux TCP_KEEPIDLE.
    idle = getattr(socket, "TCP_KEEPIDLE", None) or getattr(socket, "TCP_KEEPALIVE", None)
    sock.setsockopt(socket.SOL_SOCKET, socket.SO_KEEPALIVE, 1)
    if idle is not None:
        sock.setsockopt(socket.IPPROTO_TCP, idle, KEEPALIVE_IDLE)
    sock.setsockopt(socket.IPPROTO_TCP, socket.TCP_KEEPINTVL, KEEPALIVE_INTERVAL)
    sock.setsockopt(socket.IPPROTO_TCP, socket.TCP_KEEPCNT, KEEPALIVE_PROBES)


class _RtspHandler(socketserver.BaseRequestHandler):
    server: _ThreadedRtspServer

    def handle(self) -> None:
        server: ReplayServer = self.server.replay
        peer = f"{self.client_address[0]}:{self.client_address[1]}"
        connection = Connection(self.request, server, peer)
        parser = RtspStreamParser()
        logger.info("replay: reader connected from %s", peer)

        # Without a timeout `recv` blocks forever and the loop condition below
        # is only tested when the reader happens to speak.
        self.request.settimeout(READ_TIMEOUT)
        # Each packet is a small write. Buffered (Nagle), the last ones of a frame
        # would wait for the reader's delayed ACK, 40 ms on Linux.
        self.request.setsockopt(socket.IPPROTO_TCP, socket.TCP_NODELAY, 1)
        _keep_alive(self.request)
        server.register(connection)
        try:
            while not server.stopping:
                connection.read_reports()
                try:
                    chunk = self.request.recv(4096)
                except OSError as exc:
                    # Python's own timeout has no errno; the system's (ETIMEDOUT)
                    # is a TimeoutError too, and means nobody answers any more.
                    if isinstance(exc, TimeoutError) and exc.errno is None:
                        if connection.aborted:
                            break
                        continue
                    connection.lost_link(exc)
                    break
                if not chunk:
                    break
                try:
                    items = list(parser.feed(chunk))
                except RtspFramingError as exc:
                    logger.warning("replay: dropping reader %s: %s", peer, exc)
                    return
                for item in items:
                    if not isinstance(item, RtspMessage):
                        connection.read_reports(item)
                        continue
                    response, keep_open = server.handle_message(connection, item)
                    if response:
                        connection.send_raw(response)
                    if not keep_open:
                        return
        finally:
            # Close *before* unregistering. The other way round leaves a window
            # where the connection is invisible to shutdown() while its player
            # is still winding down, so shutdown() snapshots an empty set and
            # returns with RTP in flight.
            try:
                connection.close()
            finally:
                server.unregister(connection)
            if connection.aborted:
                # Before socketserver's own shutdown(SHUT_WR), which would send a FIN.
                with contextlib.suppress(OSError):
                    self.request.close()
            logger.info("replay: reader disconnected from %s", peer)


class _ThreadedRtspServer(socketserver.ThreadingTCPServer):
    allow_reuse_address = True
    daemon_threads = True

    #: Set by the owning server so handlers can reach it. Declared here rather
    #: than smuggled on at runtime, which cost two `type: ignore`s.
    replay: ReplayServer


class ReplayServer:
    """Serve captures over RTSP: one :class:`ReplaySource`, or several programs.

    Given a ``source``, the server plays it at ``path`` (``vcam replay``),
    matching any URL that ends with that path. Without one it starts empty,
    and :meth:`add_program` adds captures, each matched by its exact paths.
    """

    def __init__(
        self,
        source: ReplaySource | None = None,
        *,
        host: str = "0.0.0.0",
        port: int = 8554,
        path: str = "replay",
        username: str | None = None,
        password: str | None = None,
        loop: bool = True,
        speed: float = 1.0,
        rewrite_on_loop: bool = True,
        epoch_ns: int | None = None,
        loop_period: float | None = None,
        loopback: bool = False,
        udp_ports: PortRange | None = None,
    ) -> None:
        """``epoch_ns`` (on ``time.monotonic_ns``) makes readers share one timeline.

        ``loopback`` also listens on ``127.0.0.1`` at the same port when ``host``
        is one address that is not loopback, so local readers (a capture's
        derived streams) still reach the server.

        ``loop_period`` replaces the capture's own loop length on that timeline,
        so a scene replay loops with the rest of its scene instead of drifting
        by the difference every loop.

        ``udp_ports`` is where readers over UDP get their server ports, a range
        a container can publish; any free port otherwise.
        """
        self.udp_ports = udp_ports
        self.default_program: Program | None = None
        self._programs: dict[str, Served] = {}
        self._programs_lock = threading.Lock()
        if source is not None:
            route = Route.build(path, username, password)
            self.default_program = Program(
                source,
                name=route.path,
                routes=(route,),
                loop=loop,
                speed=speed,
                rewrite_on_loop=rewrite_on_loop,
                epoch_ns=epoch_ns,
                loop_period=loop_period,
            )
            self._programs[route.path] = self.default_program

        self.host = host
        self.path = path.strip("/") if source is not None else ""
        self._stopping = threading.Event()
        self._connections: set[Connection] = set()
        self._connections_lock = threading.Lock()
        self.history = ReaderHistory()
        """Who read each path, kept while the server runs, whatever it stops serving."""
        self._server = _ThreadedRtspServer((host, port), _RtspHandler)
        self._server.replay = self
        self._listeners = [self._server]
        if loopback and not _listens_on_loopback(host):
            try:
                local = _ThreadedRtspServer(("127.0.0.1", self.port), _RtspHandler)
            except OSError:
                self._server.server_close()
                raise
            local.replay = self
            self._listeners.append(local)
        self._threads: list[threading.Thread] = []
        self._thread: threading.Thread | None = None
        self._serving = False

    # -- the single program of ``vcam replay`` ---------------------------------

    def _single(self) -> Program:
        if self.default_program is None:
            raise AttributeError("a server of several programs has no single source")
        return self.default_program

    @property
    def source(self) -> ReplaySource:
        return self._single().source

    @property
    def loop(self) -> bool:
        return self._single().loop

    @property
    def speed(self) -> float:
        return self._single().speed

    @property
    def rewrite_on_loop(self) -> bool:
        return self._single().rewrite_on_loop

    @property
    def loop_steps(self) -> list[tuple[int, int]]:
        return self._single().loop_steps

    @property
    def shared(self) -> SharedTimeline | None:
        return self._single().shared

    # -- programs ------------------------------------------------------------

    @property
    def programs(self) -> dict[str, Served]:
        with self._programs_lock:
            return dict(self._programs)

    def add_program(self, program: Served) -> None:
        """Serve ``program``, replacing any program of the same name.

        A replaced program's readers are disconnected, unless only its routes
        changed: then only readers of a route whose credentials changed or that
        went away are, as when a camera's credentials change.
        """
        if self.default_program is not None:
            raise ValueError("a single-capture server cannot take more programs")
        paths = {route.path for route in program.routes}
        with self._programs_lock:
            for other in self._programs.values():
                if other.name != program.name and paths & {r.path for r in other.routes}:
                    raise ValueError(f"program {program.name!r} reuses a path of {other.name!r}")
            old = self._programs.get(program.name)
            self._programs[program.name] = program
        if old is None:
            return
        if old.same_playback(program):
            program.started_ns = old.started_ns  # outages keep their phase
            # Routes compare without their faults, so a reader of a route whose
            # faults alone changed stays, and follows the new values.
            kept = {route: route for route in program.routes}
            for connection in self._connections_of(old):
                if connection.route is not None and connection.route not in kept:
                    connection.disconnect()
                    continue
                connection.program = program
                if connection.route is not None:
                    connection.follow(kept[connection.route])
            return
        for connection in self._connections_of(old):
            connection.disconnect()
        old.close()

    def remove_program(self, name: str) -> None:
        """Stop serving program ``name`` and disconnect its readers."""
        with self._programs_lock:
            program = self._programs.pop(name, None)
        if program is not None:
            for connection in self._connections_of(program):
                connection.disconnect()
            program.close()

    def _connections_of(self, program: Served) -> list[Connection]:
        with self._connections_lock:
            return [c for c in self._connections if c.program is program]

    def _readers_of(self, program: Served) -> list[Connection]:
        """The connections to ``program``, without the engine's own reads."""
        return [c for c in self._connections_of(program) if not c.internal]

    def readers(self, name: str) -> int:
        """How many readers program ``name`` has."""
        program = self.programs.get(name)
        return len(self._readers_of(program)) if program is not None else 0

    def readers_by_path(self, name: str) -> dict[str, int]:
        """How many readers program ``name`` has on each of its paths."""
        program = self.programs.get(name)
        counts: dict[str, int] = {}
        for connection in self._readers_of(program) if program is not None else []:
            if connection.route is not None:
                counts[connection.route.path] = counts.get(connection.route.path, 0) + 1
        return counts

    def clean_readers(self, name: str) -> list[dict[str, object]]:
        """What each reader playing program ``name`` without network faults was sent."""
        program = self.programs.get(name)
        report: list[dict[str, object]] = []
        for connection in self._readers_of(program) if program is not None else []:
            route = connection.route
            if connection.played_path is None or route is None or route.faults is not None:
                continue
            report.append(
                {"path": route.path, "peer": connection.peer, **connection.stats.as_dict()}
            )
        return sorted(report, key=lambda item: (str(item["path"]), str(item["peer"])))

    def faulted_readers(self, name: str) -> list[dict[str, object]]:
        """What each reader of program ``name`` with network faults was sent, and they did to it."""
        program = self.programs.get(name)
        if program is None:
            return []
        report: list[dict[str, object]] = []
        for connection in self._connections_of(program):
            stage, route = connection.stage, connection.route
            if stage is None or route is None or route.faults is None:
                continue
            outage = program.outage(route)
            player = connection.player
            report.append(
                {
                    "path": route.path,
                    "peer": connection.peer,
                    **connection.stats.as_dict(),
                    "queued": stage.queued,
                    "outage": outage.value if outage is not None else "up",
                    "slow_drops": player.slow_drops if player is not None else 0,
                    **stage.counters.as_dict(),
                }
            )
        return sorted(report, key=lambda item: (str(item["path"]), str(item["peer"])))

    # -- lifecycle -----------------------------------------------------------

    @property
    def stopping(self) -> bool:
        return self._stopping.is_set()

    def register(self, connection: Connection) -> None:
        with self._connections_lock:
            self._connections.add(connection)

    def unregister(self, connection: Connection) -> None:
        with self._connections_lock:
            known = connection in self._connections
            self._connections.discard(connection)
        # Reached twice by a reader hung up on at the end of its stream.
        if known and connection.played_path is not None and not connection.internal:
            self.history.disconnected(
                connection.played_path,
                connection.address,
                connection.client_number,
                unnoticed=VANISHED_WITHIN if connection.vanished else 0,
            )

    @property
    def port(self) -> int:
        return int(self._server.server_address[1])

    def _display_host(self) -> str:
        return "127.0.0.1" if self.host in ("0.0.0.0", "::", "") else self.host

    def rtsp_url(self, host: str | None = None, path: str | None = None) -> str:
        display = host or self._display_host()
        return f"rtsp://{display}:{self.port}/{self.path if path is None else path}"

    @property
    def listening(self) -> list[tuple[str, int]]:
        """Every address the server accepts readers on."""
        return [(str(s.server_address[0]), int(s.server_address[1])) for s in self._listeners]

    def _serve_extra(self) -> None:
        for listener in self._listeners[1:]:
            thread = threading.Thread(
                target=listener.serve_forever,
                kwargs={"poll_interval": 0.2},
                name="vcam-replay-server-loopback",
                daemon=True,
            )
            thread.start()
            self._threads.append(thread)

    def start(self) -> None:
        """Serve in a background thread."""
        if self._thread is not None:
            return
        self._thread = threading.Thread(
            target=self._server.serve_forever,
            kwargs={"poll_interval": 0.2},
            name="vcam-replay-server",
            daemon=True,
        )
        self._thread.start()
        self._serve_extra()

    def serve_forever(self) -> None:
        self._serving = True
        self._serve_extra()
        self._server.serve_forever(poll_interval=0.2)

    def shutdown(self) -> None:
        """Stop serving and drop every reader before returning.

        ``server_close`` only closes the listening socket, so without the
        explicit disconnect below an attached reader would keep receiving RTP
        from its player thread long after this method returned.
        """
        self._stopping.set()
        if self._thread is not None or self._serving:
            # socketserver's shutdown waits for serve_forever: never, if it never ran.
            self._server.shutdown()
        for listener in self._listeners[1:]:
            if self._threads:
                listener.shutdown()
            listener.server_close()
        for thread in self._threads:
            thread.join(timeout=5)
        self._threads = []
        self._server.server_close()
        with self._connections_lock:
            connections = list(self._connections)
        for connection in connections:
            connection.disconnect()
        for program in self.programs.values():
            program.close()
        if self._thread is not None:
            self._thread.join(timeout=5)
            self._thread = None

    def __enter__(self) -> ReplayServer:
        self.start()
        return self

    def __exit__(self, _exc_type, _exc, _tb) -> None:
        self.shutdown()

    # -- request routing -----------------------------------------------------

    def _resolve(self, uri: str | None) -> tuple[Served, Route, str] | None:
        """The program and route ``uri`` names, and what follows the route's path.

        The remainder is ``""`` for the aggregate URL, else a track control.
        """
        if not uri:
            return None
        if self.default_program is not None:
            return self._resolve_single(uri, self.default_program)
        target = urlsplit(uri).path.strip("/") if "://" in uri else uri.strip("/")
        best: tuple[Served, Route, str] | None = None
        for program in self.programs.values():
            for route in program.routes:
                if target == route.path:
                    remainder = ""
                elif target.startswith(f"{route.path}/"):
                    remainder = target[len(route.path) + 1 :]
                else:
                    continue
                if best is None or len(route.path) > len(best[1].path):
                    best = (program, route, remainder)
        return best

    @staticmethod
    def _resolve_single(uri: str, program: Program) -> tuple[Served, Route, str] | None:
        """``vcam replay`` matches any URL ending with its path, as it always has."""
        route = program.routes[0]
        target = uri.split("?", 1)[0].split("#", 1)[0].rstrip("/")
        if not route.path or target.endswith(f"/{route.path}"):
            last = target.rpartition("/")[2]
            controls = {track.control for track in program.source.tracks}
            return program, route, last if not route.path and last in controls else ""
        parent, separator, last = target.rpartition("/")
        if separator and parent.endswith(f"/{route.path}"):
            return program, route, last
        return None

    # -- request handling ----------------------------------------------------

    def handle_message(self, connection: Connection, message: RtspMessage) -> tuple[bytes, bool]:
        """Return ``(response_bytes, keep_connection_open)``."""
        if not message.is_request:
            return b"", True

        cseq = message.headers.get("cseq", "0")
        method = message.method or ""
        if connection.played_path is None:  # Settled once it plays.
            connection.internal = message.headers.get(
                "user-agent"
            ) == ENGINE_USER_AGENT and is_loopback(connection.peer)
        if method == "OPTIONS":
            # A reader already on a route meets its outage here too: OPTIONS is
            # a common keep-alive. A newcomer meets it on its first DESCRIBE.
            program = connection.program
            outage = program.outage(connection.route) if program is not None else None
            if outage is not None:
                return self._outage(connection, outage)
            return self._options(connection, message, cseq)

        resolved = self._resolve(message.uri)
        route = resolved[1] if resolved is not None else connection.route
        if route is None and self.default_program is not None:
            route = self.default_program.routes[0]
        if route is None or (route.loopback_only and not is_loopback(connection.peer)):
            return self._error(404, cseq), True

        program = resolved[0] if resolved is not None else connection.program
        outage = program.outage(route) if program is not None else None
        # A link that is down answers nothing else. The engine's own reads go on.
        newcomer = connection.played_path is None and not connection.internal
        refusing = route.refusing if newcomer and outage is None else None
        if refusing is Refusal.FAIL_AUTH or not self._authorised(route, message):
            return (
                build_response(
                    401,
                    _REASONS[401],
                    {
                        "CSeq": cseq,
                        "Server": SERVER_NAME,
                        "WWW-Authenticate": 'Basic realm="vcam"',
                    },
                ),
                True,
            )

        # Only once the reader may see the route: neither must tell a stranger
        # that a path exists.
        if outage is not None:
            return self._outage(connection, outage)
        if refusing is not None:
            return self._error(503, cseq), True

        handlers = {
            "DESCRIBE": self._describe,
            "SETUP": self._setup,
            "PLAY": self._play,
            # Answered explicitly rather than by falling through to the unknown
            # method branch, so the refusal is a decision and not an omission.
            "PAUSE": self._pause,
            "TEARDOWN": self._teardown,
            "GET_PARAMETER": self._keepalive,
            "SET_PARAMETER": self._keepalive,
        }
        handler = handlers.get(method)
        if handler is None:
            return self._error(501, cseq), True
        return handler(connection, message, cseq)

    @staticmethod
    def _outage(connection: Connection, outage: OutageMode) -> tuple[bytes, bool]:
        if outage is OutageMode.STALL:
            return b"", True  # A stalled link answers nothing, keep-alives included.
        connection.abort()
        return b"", False

    @staticmethod
    def _authorised(route: Route, message: RtspMessage) -> bool:
        if route.credentials is None:
            return True
        header = message.headers.get("authorization", "")
        scheme, _, value = header.partition(" ")
        if scheme.lower() != "basic":
            return False
        return secrets.compare_digest(value.strip(), route.credentials)

    def _error(self, status: int, cseq: str) -> bytes:
        return build_response(
            status, _REASONS.get(status, "Error"), {"CSeq": cseq, "Server": SERVER_NAME}
        )

    def _base_headers(self, connection: Connection, cseq: str) -> dict[str, str]:
        headers = {"CSeq": cseq, "Server": SERVER_NAME}
        if connection.session_id:
            headers["Session"] = f"{connection.session_id};timeout={SESSION_TIMEOUT}"
        return headers

    def _bind(self, connection: Connection, program: Served, route: Route) -> bool:
        """Tie ``connection`` to ``program``; False once it set up another one."""
        if connection.program is not program and connection.transports:
            return False
        connection.program, connection.route = program, route
        return True

    def _route_url(self, connection: Connection) -> str:
        if self.default_program is not None or connection.route is None:
            return self.rtsp_url()
        return self.rtsp_url(path=connection.route.path)

    # -- methods -------------------------------------------------------------

    def _options(
        self, connection: Connection, message: RtspMessage, cseq: str
    ) -> tuple[bytes, bool]:
        del message
        headers = self._base_headers(connection, cseq) | {"Public": PUBLIC_METHODS}
        return build_response(200, _REASONS[200], headers), True

    def _describe(
        self, connection: Connection, message: RtspMessage, cseq: str
    ) -> tuple[bytes, bool]:
        resolved = self._resolve(message.uri)
        if resolved is None or resolved[2]:
            return self._error(404, cseq), True
        program, route, _ = resolved
        if not program.tracks(route):
            return self._error(404, cseq), True
        if not self._bind(connection, program, route):
            return self._error(455, cseq), True
        body = program.sdp(route).encode("utf-8")
        headers = self._base_headers(connection, cseq) | {
            "Content-Type": "application/sdp",
            "Content-Base": f"{self._route_url(connection)}/",
        }
        return build_response(200, _REASONS[200], headers, body), True

    @staticmethod
    def _track_for(program: Served, route: Route, remainder: str) -> ServedTrack | None:
        tracks = program.tracks(route)
        if not remainder:
            # A reader that sets up the aggregate URL gets the first track.
            return tracks[0] if tracks else None
        return next((track for track in tracks if remainder.endswith(track.control)), None)

    def _setup(self, connection: Connection, message: RtspMessage, cseq: str) -> tuple[bytes, bool]:
        if connection.player is not None:
            return self._error(455, cseq), True

        resolved = self._resolve(message.uri)
        if resolved is None:
            return self._error(404, cseq), True
        program, route, remainder = resolved
        track = self._track_for(program, route, remainder)
        if track is None:
            return self._error(404, cseq), True
        if not self._bind(connection, program, route):
            return self._error(455, cseq), True

        transport = parse_transport(message.headers.get("transport", ""))
        specifier = transport.get("spec", "RTP/AVP")
        interleaved = parse_port_pair(transport.get("interleaved", ""))

        if "TCP" in specifier or interleaved is not None or "interleaved" in transport:
            channels = interleaved or (track.index * 2, track.index * 2 + 1)
            connection.set_up(track, _InterleavedTransport(connection, channels[0]), "tcp")
            reply = f"RTP/AVP/TCP;unicast;interleaved={channels[0]}-{channels[1]}"
        else:
            client_ports = parse_port_pair(transport.get("client_port", ""))
            if client_ports is None:
                return self._error(461, cseq), True
            try:
                rtp_sender, rtcp_sender = bind_rtp_pair(self.host, ports=self.udp_ports)
            except OSError:
                return self._error(500, cseq), True
            address = connection.address
            udp = _UdpTransport(
                rtp_sender, rtcp_sender, (address, client_ports[0]), (address, client_ports[1])
            )
            connection.set_up(track, udp, "udp")
            reply = (
                f"RTP/AVP;unicast;client_port={client_ports[0]}-{client_ports[1]};"
                f"server_port={udp.server_port}-{udp.server_port + 1}"
            )

        if connection.session_id is None:
            connection.session_id = secrets.token_hex(4).upper()

        headers = self._base_headers(connection, cseq) | {"Transport": reply}
        return build_response(200, _REASONS[200], headers), True

    def _play(self, connection: Connection, message: RtspMessage, cseq: str) -> tuple[bytes, bool]:
        del message
        program = connection.program
        if not connection.transports or program is None:
            return self._error(455, cseq), True

        player, first = program.play(connection)
        headers = self._base_headers(connection, cseq) | {"Range": "npt=0.000-"}
        rtp_info = self._rtp_info(connection, first)
        if rtp_info:
            headers["RTP-Info"] = rtp_info
        connection.start_player(player)
        return build_response(200, _REASONS[200], headers), True

    def _rtp_info(self, connection: Connection, first: dict[str, bytes]) -> str:
        """Tell the reader which sequence number and timestamp to expect first."""
        parts = []
        for control, packet in first.items():
            header = rtp.parse(packet)
            if header is None:
                continue
            parts.append(
                f"url={self._route_url(connection)}/{control};"
                f"seq={header.sequence};rtptime={header.timestamp}"
            )
        return ",".join(parts)

    def _pause(self, connection: Connection, message: RtspMessage, cseq: str) -> tuple[bytes, bool]:
        """PAUSE is deliberately unimplemented.

        Resuming would have to restart the player mid-timeline with continuous
        RTP counters. Anything less rewinds the sequence numbers and timestamps
        the loop machinery works to keep monotonic, so a reader that "paused"
        would get a stream its decoder stalls on. A 501 is the honest answer.
        """
        del message, connection
        return self._error(501, cseq), True

    def _teardown(
        self, connection: Connection, message: RtspMessage, cseq: str
    ) -> tuple[bytes, bool]:
        del message
        headers = self._base_headers(connection, cseq)
        connection.close()
        return build_response(200, _REASONS[200], headers), False

    def _keepalive(
        self, connection: Connection, message: RtspMessage, cseq: str
    ) -> tuple[bytes, bool]:
        del message
        return build_response(200, _REASONS[200], self._base_headers(connection, cseq)), True


def _listens_on_loopback(host: str) -> bool:
    """Whether a listener on ``host`` already accepts readers at ``127.0.0.1``."""
    return host in ("", "0.0.0.0", "127.0.0.1", "localhost")


__all__ = [
    "Connection",
    "Pacer",
    "Program",
    "Reader",
    "ReaderLink",
    "ReplayServer",
    "Route",
    "Served",
    "ServedTrack",
    "route_outage",
]
