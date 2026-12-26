"""One shared replay timeline that late readers join at a keyframe.

A standalone replay gives every reader its own copy of the capture from packet
0. A shared timeline is anchored to an epoch instead: loop ``n`` of the
capture starts at ``epoch + n * loop_period / speed`` for every reader, and a
reader that connects mid-loop starts at the next access point (the first
packet of an access unit holding an H.264 IDR or H.265 IRAP picture). Packets
stay byte-identical; loops after the first rewrite only the RTP sequence
number and timestamp, so every reader sees the same headers for the same
packet of the same loop.
"""

from __future__ import annotations

import math
from collections.abc import Callable
from dataclasses import dataclass

from . import rtp
from .replay_source import ReplaySource

_H264_IDR = 5
_H264_STAP_A = 24
_H264_FU_A = 28
_H265_IRAP = range(16, 22)
_H265_AP = 48
_H265_FU = 49


def _aggregated(payload: bytes, header: int) -> list[bytes]:
    """NAL units of an aggregation packet whose units follow ``header`` bytes."""
    units: list[bytes] = []
    index = header
    while index + 2 <= len(payload):
        size = int.from_bytes(payload[index : index + 2], "big")
        index += 2
        if size == 0 or index + size > len(payload):
            break
        units.append(payload[index : index + size])
        index += size
    return units


def _h264_keyframe(payload: bytes) -> bool:
    kind = payload[0] & 0x1F
    if kind == _H264_IDR:
        return True
    if kind == _H264_STAP_A:
        return any(unit[0] & 0x1F == _H264_IDR for unit in _aggregated(payload, 1))
    if kind == _H264_FU_A and len(payload) > 1:
        return bool(payload[1] & 0x80) and payload[1] & 0x1F == _H264_IDR
    return False


def _h265_keyframe(payload: bytes) -> bool:
    if len(payload) < 2:
        return False
    kind = (payload[0] >> 1) & 0x3F
    if kind in _H265_IRAP:
        return True
    if kind == _H265_AP:
        return any(
            len(unit) >= 2 and (unit[0] >> 1) & 0x3F in _H265_IRAP
            for unit in _aggregated(payload, 2)
        )
    if kind == _H265_FU and len(payload) > 2:
        return bool(payload[2] & 0x80) and payload[2] & 0x3F in _H265_IRAP
    return False


_DETECTORS = {"H264": _h264_keyframe, "H265": _h265_keyframe, "HEVC": _h265_keyframe}


def keyframe_detector(encoding: str) -> Callable[[bytes], bool] | None:
    """What tells whether an RTP payload of ``encoding`` carries (the start of) a keyframe."""
    return _DETECTORS.get(encoding.upper())


def is_keyframe(encoding: str, packet: bytes) -> bool:
    """True when ``packet`` carries (the start of) an IDR or IRAP picture."""
    detector = keyframe_detector(encoding)
    header = rtp.parse(packet)
    if detector is None or header is None:
        return False
    end = len(packet)
    if packet[0] & 0x20 and end > header.header_length:
        end -= packet[-1]  # RTP padding
    payload = packet[header.header_length : end]
    return bool(payload) and detector(payload)


def access_points(source: ReplaySource) -> tuple[int, ...]:
    """Timeline positions where a reader can start decoding.

    The keyframes of :func:`keyframes`; without any, readers join at the
    start of a loop.
    """
    return keyframes(source) or (0,)


def keyframes(source: ReplaySource) -> tuple[int, ...]:
    """Timeline positions of the access units that start with a keyframe.

    Each is the first packet of an access unit (packets of one track sharing
    an RTP timestamp, so parameter sets sent before the IDR come along) on the
    first H.264 or H.265 track. Empty without such a track or keyframe.
    """
    track = next(
        (
            t
            for t in source.tracks
            if t.media_type == "video" and t.media.encoding(t.payload_type) in _DETECTORS
        ),
        None,
    )
    if track is None:
        return ()
    encoding = track.media.encoding(track.payload_type) or ""
    points: list[int] = []
    unit_start: int | None = None
    unit_timestamp: int | None = None
    unit_has_key = False
    for position, entry in enumerate(source.timeline):
        if entry.track_index != track.index:
            continue
        header = rtp.parse(entry.data)
        if header is None:
            continue
        if header.timestamp != unit_timestamp:
            if unit_has_key and unit_start is not None:
                points.append(unit_start)
            unit_start, unit_timestamp, unit_has_key = position, header.timestamp, False
        unit_has_key = unit_has_key or is_keyframe(encoding, entry.data)
    if unit_has_key and unit_start is not None:
        points.append(unit_start)
    return tuple(points)


@dataclass(frozen=True)
class Join:
    """Where a reader starts: ``position`` in the timeline during loop ``iteration``."""

    iteration: int
    position: int


@dataclass(frozen=True)
class SharedTimeline:
    source: ReplaySource
    epoch_ns: int
    speed: float
    points: tuple[int, ...]
    loop_period: float
    """Seconds per loop at speed 1: the capture's own, or its scene's."""

    @classmethod
    def build(
        cls,
        source: ReplaySource,
        epoch_ns: int,
        speed: float,
        loop_period: float | None = None,
    ) -> SharedTimeline:
        period = loop_period if loop_period is not None else source.loop_period()
        return cls(source, epoch_ns, speed, access_points(source), period)

    @property
    def period(self) -> float:
        """Wall-clock seconds between the starts of two loops."""
        return self.loop_period / self.speed

    def loops(self, now_ns: int) -> int:
        """Loops completed by ``now_ns`` (on ``time.monotonic_ns``), whether read or not."""
        if self.period <= 0 or now_ns <= self.epoch_ns:
            return 0
        return int((now_ns - self.epoch_ns) / 1e9 // self.period)

    def start_ns(self, join: Join) -> int:
        """When the first packet of ``join`` is due, on ``time.monotonic_ns``."""
        offset = self.source.timeline[join.position].offset / self.speed
        return self.epoch_ns + round((join.iteration * self.period + offset) * 1e9)

    def join(self, earliest_ns: int) -> Join:
        """The first access point due at or after ``earliest_ns``."""
        period = self.period
        timeline = self.source.timeline
        elapsed = max(0.0, (earliest_ns - self.epoch_ns) / 1e9)
        iteration = math.floor(elapsed / period) if period > 0 else 0
        within = elapsed - iteration * period
        for position in self.points:
            if timeline[position].offset / self.speed >= within:
                return Join(iteration, position)
        return Join(iteration + 1, self.points[0])

    def first_packets(self, join: Join) -> dict[int, tuple[int, int]]:
        """Per track, the position and loop of its first packet from ``join`` on."""
        timeline = self.source.timeline
        found: dict[int, tuple[int, int]] = {}
        tracks = {track.index for track in self.source.tracks}
        for iteration, start in ((join.iteration, join.position), (join.iteration + 1, 0)):
            for position in range(start, len(timeline)):
                index = timeline[position].track_index
                if index not in found:
                    found[index] = (position, iteration)
                    if len(found) == len(tracks):
                        return found
        return found


def _video_span(source: ReplaySource) -> tuple[int, int, int] | None:
    """``(timestamp_span, frame_steps, clock_rate)`` of the first video track."""
    for track in source.tracks:
        if track.media_type != "video" or track.clock_rate <= 0:
            continue
        for span in track.ssrc_spans.values():
            if span.timestamp_steps > 0:
                return span.timestamp_span, span.timestamp_steps, track.clock_rate
    return None


def frame_interval(source: ReplaySource) -> float | None:
    """Mean seconds per frame of the first video track, from its RTP clock."""
    found = _video_span(source)
    if found is None:
        return None
    timestamps, steps, clock = found
    return timestamps / steps / clock


def scene_loop_length(source: ReplaySource) -> float:
    """Seconds one loop of the capture covers, for lining it up with a scene.

    A video capture of ``n`` frames covers ``n`` frame intervals, measured on
    its RTP clock: the clock that stamps each frame, and steadier than the
    times packets reached the capture, which jitter by up to a frame. The
    replay's own :meth:`ReplaySource.loop_period` pads the capture's duration
    by the mean packet gap, which is all there is to go on without video.
    """
    found = _video_span(source)
    if found is None:
        return source.loop_period()
    timestamps, steps, clock = found
    return timestamps * (steps + 1) / steps / clock


__all__ = [
    "Join",
    "SharedTimeline",
    "access_points",
    "frame_interval",
    "is_keyframe",
    "keyframe_detector",
    "keyframes",
    "scene_loop_length",
]
