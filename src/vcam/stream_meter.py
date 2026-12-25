"""What one published stream sends, measured from the headers of its packets.

:class:`StreamMeter` is fed the bytes of an RTSP connection that carries the
stream interleaved. It reads the packets where they are and makes no object of
them, so that one thread can follow many streams (:mod:`vcam.stream_monitor`).
"""

from __future__ import annotations

import statistics
import struct
from collections import deque
from dataclasses import dataclass
from typing import Any

from . import rtp
from .errors import RtspFramingError
from .parameter_sets import Picture
from .replay_timeline import keyframe_detector
from .rtsp_messages import INTERLEAVED_HEADER_LENGTH, INTERLEAVED_MAGIC

#: Seconds that the frame rate and the bitrate are taken over.
RATE_WINDOW = 5
#: Seconds a timestamp may move further than the clock did before it is a jump.
JUMP_TOLERANCE = 1.0
#: The most frames a decoder reorders (H.264 and H.265): a stream with B-frames
#: sends its timestamps out of order by up to that many.
REORDERED_FRAMES = 16
#: How far RTP sequence numbers may move, ahead for packets that are missing and
#: back for one that is late. Further, the sender numbers from somewhere else
#: (RFC 3550, appendix A.1).
MOST_MISSING = 3000
MOST_LATE = 100

_RTP = struct.Struct("!BBHI")


@dataclass(frozen=True, slots=True)
class Format:
    """What the packets of one RTP payload type hold."""

    encoding: str | None
    clock_rate: int
    picture: Picture | None = None


@dataclass(frozen=True, slots=True)
class Track:
    """The video track that a connection carries, and the formats it may send, by payload type."""

    channel: int
    formats: dict[int, Format]


class StreamMeter:
    """The measures of one stream, over every connection that read it.

    The counters go on from one connection to the next; the rates and the
    positions in the stream start again with each.
    """

    def __init__(self) -> None:
        self.since: float | None = None
        self.track: Track | None = None
        self.frames = 0
        self.keyframes = 0
        self.keyframe_interval: float | None = None
        self.payload_bytes = 0
        self.missing = 0
        self.jumps_back = 0
        self.jumps_ahead = 0
        self._begin(0.0)

    def _begin(self, now: float) -> None:
        self._framed_at = now
        self._intervals: deque[float] = deque(maxlen=REORDERED_FRAMES)
        """Seconds between the last frames, as they came."""
        self._marks: deque[tuple[float, int, int]] = deque(maxlen=RATE_WINDOW)
        self._marks.append((now, self.frames, self.payload_bytes))
        self._forget_position()

    def _forget_position(self) -> None:
        self._ssrc: bytes | None = None
        self._sequence = 0
        self._holes: deque[int] = deque(maxlen=MOST_LATE)
        """The last sequence numbers found missing: one of them can still come late."""
        self._timestamp = 0
        """The current frame's."""
        self._latest = 0
        """The furthest timestamp, and when it came."""
        self._latest_at = 0.0
        self._is_key = False
        self._last_key: int | None = None

    def connected(self, track: Track, now: float, at: float) -> None:
        """A connection carries ``track`` from ``now``, ``at`` seconds since the epoch."""
        self.track = track
        self.since = self.since or at
        self._use(next(iter(track.formats.values())))
        self._begin(now)

    def _use(self, format: Format) -> None:
        self.format = format
        self._is_keyframe = keyframe_detector(format.encoding or "")

    # -- packets ---------------------------------------------------------------

    def scan(self, data: bytearray, end: int, now: float) -> int:
        """Measure the packets in ``data[:end]``, and say how many bytes they take.

        The rest is the start of a packet, to be given again with what follows.
        """
        assert self.track is not None
        channel, view, at = self.track.channel, memoryview(data), 0
        while at + INTERLEAVED_HEADER_LENGTH <= end:
            if data[at] != INTERLEAVED_MAGIC:
                raise RtspFramingError("not an interleaved packet")
            start = at + INTERLEAVED_HEADER_LENGTH
            stop = start + (data[at + 2] << 8 | data[at + 3])
            if stop > end:
                break
            if data[at + 1] == channel and stop - start >= rtp.RTP_HEADER_LENGTH:
                self._packet(data, view, start, stop, now)
            at = stop
        return at

    def _packet(self, data: bytearray, view: memoryview, start: int, stop: int, now: float) -> None:
        flags, kind, sequence, timestamp = _RTP.unpack_from(data, start)
        if flags >> 6 != rtp.RTP_VERSION:
            return
        payload = start + rtp.RTP_HEADER_LENGTH + 4 * (flags & 0x0F)
        if flags & 0x10 and payload + 4 <= stop:
            payload += 4 + 4 * int.from_bytes(view[payload + 2 : payload + 4], "big")
        if flags & 0x20:
            stop -= data[stop - 1]
        self.payload_bytes += max(0, stop - payload)

        ssrc = data[start + 8 : start + 12]
        if ssrc != self._ssrc:
            self._forget_position()
            self._ssrc = bytes(ssrc)
            assert self.track is not None
            self._use(self.track.formats.get(kind & 0x7F, self.format))
            self._new_frame(timestamp, now, first=True)
        else:
            ahead = (sequence - self._sequence - 1) % rtp.SEQUENCE_MODULO
            if ahead >= rtp.SEQUENCE_MODULO - MOST_LATE:
                if sequence in self._holes:  # Late. If not, sent twice.
                    self._holes.remove(sequence)
                    self.missing -= 1
                return
            if 0 < ahead <= MOST_MISSING:
                self.missing += ahead
                self._holes.extend(
                    (sequence - back) % rtp.SEQUENCE_MODULO
                    for back in range(min(ahead, MOST_LATE), 0, -1)
                )
            if timestamp != self._timestamp:
                self._new_frame(timestamp, now)
        self._sequence = sequence
        if (
            not self._is_key
            and self._is_keyframe is not None
            and payload < stop
            and self._is_keyframe(bytes(view[payload:stop]))
        ):
            self._key(timestamp)

    def _new_frame(self, timestamp: int, now: float, *, first: bool = False) -> None:
        self.frames += 1
        self._intervals.append(now - self._framed_at)
        self._framed_at = now
        self._timestamp = timestamp
        self._is_key = False
        step = 0.0 if first else _signed(timestamp - self._latest) / self.format.clock_rate
        beyond = step - (now - self._latest_at) if step > 0 else -step
        if beyond > JUMP_TOLERANCE and beyond > self._reordering():
            if step > 0:
                self.jumps_ahead += 1
            else:
                self.jumps_back += 1
        elif step < 0:
            return  # A B-frame, sent after a frame that is shown later.
        self._latest, self._latest_at = timestamp, now

    def _reordering(self) -> float:
        """How far, in seconds, a frame sent out of order can be from its turn.

        From the median interval, which a freeze does not move.
        """
        return REORDERED_FRAMES * statistics.median(self._intervals)

    def _key(self, timestamp: int) -> None:
        self._is_key = True
        self.keyframes += 1
        if self._last_key is not None:
            interval = _signed(timestamp - self._last_key) / self.format.clock_rate
            self.keyframe_interval = round(interval, 3) if interval > 0 else None
        self._last_key = timestamp

    # -- results ---------------------------------------------------------------

    def sample(self, now: float, *, reading: bool) -> dict[str, Any] | None:
        """The measures now, or None before the first connection.

        Called once a second. The rates are null while nothing reads the
        stream: unknown, which is not zero.
        """
        if self.track is None:
            return None
        fps = bitrate = None
        if reading:
            then, frames, sent = self._marks[0]
            if now - then >= 0.9:
                fps = round((self.frames - frames) / (now - then), 2)
                bitrate = round(8 * (self.payload_bytes - sent) / (now - then))
            self._marks.append((now, self.frames, self.payload_bytes))
        picture = self.format.picture
        return {
            "since": self.since,
            "codec": self.format.encoding,
            "profile": picture.profile if picture else None,
            "width": picture.width if picture else None,
            "height": picture.height if picture else None,
            "fps": fps,
            "bitrate": bitrate,
            "frames": self.frames,
            "keyframes": self.keyframes if self._is_keyframe is not None else None,
            "keyframe_interval": self.keyframe_interval if self._is_keyframe is not None else None,
            "missing_packets": self.missing,
            "timestamp_jumps": {"back": self.jumps_back, "ahead": self.jumps_ahead},
        }


def _signed(difference: int) -> int:
    """A difference of RTP timestamps, across their wrap."""
    half = rtp.TIMESTAMP_MODULO // 2
    return (difference + half) % rtp.TIMESTAMP_MODULO - half
