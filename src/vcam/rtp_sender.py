"""Sending paced RTP to a reader.

Two concerns live here because they are two halves of one job. `Pacer` decides
*when* each packet goes out; `RtpSender` and `bind_rtp_pair` decide *where*,
owning the UDP sockets and the even/odd port pairing RFC 3550 requires.

Pacing is done against absolute deadlines derived from a single monotonic base
rather than by sleeping each inter-packet gap in turn: sleeping accumulates the
scheduler's jitter, so a 10 Mbps stream would drift by seconds over a few
minutes of replay.
"""

from __future__ import annotations

import contextlib
import socket
import threading
import time

#: Below this, `time.sleep` overshoots more than it is worth waiting on the
#: stop event. Kept well under a typical inter-packet gap: at 1.5 ms a 4 Mbps
#: H.264 stream — let alone the FU-A fragments of one I-frame — would take this
#: branch for every packet and pin a core per reader.
BUSY_WAIT_WINDOW = 0.0002


class Pacer:
    """Stoppable clock that waits until an absolute monotonic deadline."""

    def __init__(self) -> None:
        self._stop = threading.Event()
        self.base = time.perf_counter()
        self.late_packets = 0
        """Packets whose deadline had already passed when they came up."""

    def reset(self, base: float | None = None) -> None:
        self.base = time.perf_counter() if base is None else base

    def wait_until(self, deadline: float) -> bool:
        """Block until *deadline*; return ``False`` if stopped while waiting.

        A deadline in the past returns immediately: replay catches up rather
        than shifting every later packet by the amount it ran late.
        """
        while not self._stop.is_set():
            remaining = deadline - time.perf_counter()
            if remaining <= 0:
                if remaining < -BUSY_WAIT_WINDOW:
                    self.late_packets += 1
                return True
            if remaining > BUSY_WAIT_WINDOW:
                # Wait on the event so stop() interrupts long gaps at once.
                self._stop.wait(remaining - BUSY_WAIT_WINDOW)
            else:
                # Yield rather than spin: deadlines are absolute, so the small
                # overshoot of a short sleep never accumulates.
                time.sleep(remaining / 2)
        return False

    def stop(self) -> None:
        self._stop.set()

    @property
    def stopped(self) -> bool:
        return self._stop.is_set()


class RtpSender:
    """UDP socket used to deliver RTP and RTCP to one reader, and to hear its reports."""

    def __init__(self, host: str = "0.0.0.0", port: int = 0, *, reuse: bool = True) -> None:
        """``reuse=False`` for a port taken from a fixed range.

        On Linux ``SO_REUSEADDR`` lets a second UDP socket bind a port that is
        in use, so two readers given the same port of a range would share it.
        """
        self._socket = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
        if reuse:
            self._socket.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
        try:
            self._socket.bind((host, port))
        except OSError:
            self._socket.close()
            raise
        self._closed = False

    @property
    def port(self) -> int:
        return int(self._socket.getsockname()[1])

    def send_to(self, data: bytes, address: tuple[str, int]) -> None:
        if self._closed:
            return
        # A reader that vanished mid-replay must not take the server down.
        with contextlib.suppress(OSError):
            self._socket.sendto(data, address)

    def receive_from(self, host: str, limit: int = 64) -> list[bytes]:
        """The datagrams ``host`` sent here since the last call, ``limit`` at most, without waiting.

        Anyone can send to the port, so what comes from elsewhere is dropped.
        """
        received: list[bytes] = []
        # Nothing left to read, or closed meanwhile by another thread.
        with contextlib.suppress(OSError):
            for _ in range(limit):
                data, address = self._socket.recvfrom(2048, socket.MSG_DONTWAIT)
                if address[0] == host:
                    received.append(data)
        return received

    def close(self) -> None:
        if self._closed:
            return
        self._closed = True
        self._socket.close()

    def __enter__(self) -> RtpSender:
        return self

    def __exit__(self, _exc_type, _exc, _tb) -> None:
        self.close()


def parse_port_range(value: str) -> tuple[int, int]:
    """``"8700-8799"`` as ``(8700, 8799)``: both ends included, room for one pair at least."""
    first, separator, last = value.partition("-")
    try:
        low, high = int(first), int(last if separator else first)
    except ValueError:
        raise ValueError(f"not a port range: {value!r}, expected FIRST-LAST") from None
    if not 0 < low < high <= 65535:
        raise ValueError(f"not a port range: {value!r}, expected 0 < FIRST < LAST <= 65535")
    if not any(port % 2 == 0 and port + 1 <= high for port in range(low, high)):
        raise ValueError(f"port range {value!r} holds no even/odd RTP and RTCP pair")
    return low, high


class PortRange:
    """A fixed block of UDP ports handed out as even/odd RTP/RTCP pairs.

    A reader behind Docker's port publishing, or a firewall, can only be
    reached on ports known in advance. Pairs are tried from where the last one
    was found, so a port freed a moment ago is not handed out again at once.
    """

    def __init__(self, low: int, high: int) -> None:
        self.low, self.high = low, high
        self._pairs = [port for port in range(low + low % 2, high, 2)]
        self._next = 0
        self._lock = threading.Lock()

    def bind(self, host: str) -> tuple[RtpSender, RtpSender]:
        with self._lock:
            for step in range(len(self._pairs)):
                position = (self._next + step) % len(self._pairs)
                port = self._pairs[position]
                try:
                    rtp_sender = RtpSender(host, port, reuse=False)
                except OSError:
                    continue
                try:
                    rtcp_sender = RtpSender(host, port + 1, reuse=False)
                except OSError:
                    rtp_sender.close()
                    continue
                self._next = position + 1
                return rtp_sender, rtcp_sender
        raise OSError(f"every RTP/RTCP port pair of {self.low}-{self.high} is in use")


def bind_rtp_pair(
    host: str = "0.0.0.0", *, attempts: int = 50, ports: PortRange | None = None
) -> tuple[RtpSender, RtpSender]:
    """Bind an even RTP port with its odd RTCP neighbour, as RFC 3550 expects.

    From ``ports`` when given, else from the ports the system hands out.
    """
    if ports is not None:
        return ports.bind(host)
    for _ in range(attempts):
        rtp_sender = RtpSender(host)
        if rtp_sender.port % 2 != 0:
            rtp_sender.close()
            continue
        try:
            rtcp_sender = RtpSender(host, rtp_sender.port + 1)
        except OSError:
            rtp_sender.close()
            continue
        return rtp_sender, rtcp_sender
    raise OSError("could not bind a consecutive RTP/RTCP port pair")
