"""What a stream sends, measured from known packets."""

from __future__ import annotations

import random
from typing import Any

import pytest

from captures import rtp_packet
from vcam.errors import RtspFramingError
from vcam.parameter_sets import Picture
from vcam.rtsp_messages import build_interleaved
from vcam.stream_meter import Format, StreamMeter, Track

SLICE, IDR, SPS = b"\x41", b"\x65", b"\x67"
H264 = Track(0, {96: Format("H264", 90000, Picture("High", 1280, 720))})


class Camera:
    """Sends frames of known size and time to a meter, one read per frame."""

    def __init__(self, track: Track = H264, fps: float = 25.0) -> None:
        self.meter = StreamMeter()
        self.track, self.fps = track, fps
        self.now, self.sequence, self.timestamp = 100.0, 65500, 2**32 - 90000
        self.meter.connected(track, self.now, 1000.0)
        self.sample_at = self.now + 1
        self.last: dict[str, Any] = {}

    def feed(self, data: bytes) -> None:
        assert self.meter.scan(bytearray(data), len(data), self.now) == len(data)

    def packet(self, payload: bytes, timestamp: int | None = None, **header: int) -> None:
        stamp = self.timestamp if timestamp is None else timestamp
        packet = rtp_packet(
            sequence=self.sequence, timestamp=stamp % 2**32, payload=payload, **header
        )
        self.feed(build_interleaved(self.track.channel, packet))
        self.sequence += 1

    def advance(self) -> None:
        self.now += 1 / self.fps
        self.timestamp += round(90000 / self.fps)
        if self.now >= self.sample_at - 1e-6:
            self.sample_at += 1
            self.sample()

    def sample(self, *, reading: bool = True) -> dict[str, Any]:
        self.last = self.meter.sample(self.now, reading=reading) or {}
        return self.last

    def play(self, frames: int, *, gop: int = 25, size: int = 1000) -> None:
        for index in range(frames):
            kind = IDR if index % gop == 0 else SLICE
            self.packet(kind + bytes(size - 1))
            self.packet(kind + bytes(size - 1))
            self.advance()

    @property
    def jumps(self) -> dict[str, int]:
        return self.sample()["timestamp_jumps"]


def test_a_known_stream() -> None:
    camera = Camera()
    assert camera.sample()["fps"] is None, "no second went by: unknown"
    camera.play(250)
    assert camera.last == {
        "since": 1000.0,
        "codec": "H264",
        "profile": "High",
        "width": 1280,
        "height": 720,
        "fps": pytest.approx(25, abs=0.3),
        "bitrate": pytest.approx(25 * 2000 * 8, rel=0.01),
        "frames": 250,
        "keyframes": 10,
        "keyframe_interval": 1.0,
        "missing_packets": 0,
        "timestamp_jumps": {"back": 0, "ahead": 0},
    }


def test_the_rates_are_those_of_the_last_seconds() -> None:
    camera = Camera()
    camera.play(250)
    camera.now += 10  # Frozen: connected, and nothing comes.
    for _ in range(6):
        camera.now += 1
        camera.sample()
    assert (camera.last["fps"], camera.last["bitrate"], camera.last["frames"]) == (0.0, 0, 250)


def test_the_rates_forget_what_is_older_than_five_seconds() -> None:
    camera = Camera()
    camera.play(250)
    seen = []
    for _ in range(6):
        camera.now += 1
        seen.append(camera.sample()["fps"])
    assert seen == [pytest.approx(rate, abs=0.3) for rate in (20, 15, 10, 5, 0, 0)]


def test_a_stream_nobody_reads_is_unknown_and_keeps_its_counts() -> None:
    camera = Camera()
    camera.play(50)
    before = camera.last
    after = camera.sample(reading=False)
    assert (after["fps"], after["bitrate"]) == (None, None)
    assert (after["frames"], after["keyframes"]) == (before["frames"], before["keyframes"])
    # Its publisher restarted: other sequence numbers and timestamps, no fault of the stream.
    camera.now += 30
    camera.sequence, camera.timestamp = 7, 12345
    camera.meter.connected(H264, camera.now, 1030.0)
    camera.sample_at = camera.now + 1
    assert camera.sample()["fps"] is None
    camera.play(50)
    assert camera.last["since"] == 1000.0
    assert camera.last["frames"] == 100
    assert camera.last["fps"] == pytest.approx(25, abs=0.6)
    assert camera.last["missing_packets"] == 0
    assert camera.last["timestamp_jumps"] == {"back": 0, "ahead": 0}


def test_never_read_has_no_measures() -> None:
    assert StreamMeter().sample(1.0, reading=False) is None


def test_bytes_cut_anywhere_measure_the_same() -> None:
    packets = [
        build_interleaved(
            channel,
            rtp_packet(sequence=index, timestamp=index * 3600, payload=IDR + bytes(index)),
        )
        for index in range(300)
        for channel in (0, 1, 2)
    ]
    data, cuts = b"".join(packets), random.Random(1)
    whole, pieces = StreamMeter(), StreamMeter()
    for meter in (whole, pieces):
        meter.connected(H264, 0.0, 0.0)
    whole.scan(bytearray(data), len(data), 1.0)
    rest = b""
    while data:
        size = cuts.randrange(1, 900)
        chunk, data = rest + data[:size], data[size:]
        # What lies after the end is left over from the read before.
        used = pieces.scan(bytearray(chunk + b"$\x00\x00\x04junk"), len(chunk), 1.0)
        rest = chunk[used:]
    assert rest == b""
    assert pieces.sample(2.0, reading=True) == whole.sample(2.0, reading=True)
    assert whole.frames == 300, "the other channels are not the video's"


def test_bytes_that_are_no_packets_end_the_reading() -> None:
    meter = StreamMeter()
    meter.connected(H264, 0.0, 0.0)
    with pytest.raises(RtspFramingError):
        meter.scan(bytearray(b"HTTP/1.1 400"), 12, 0.0)


def test_header_extensions_and_padding_are_not_payload() -> None:
    camera = Camera()
    plain = rtp_packet(sequence=1, timestamp=90, payload=IDR + bytes(99))
    extension = b"\xbe\xde\x00\x02" + bytes(8)
    padded = bytes([plain[0] | 0x31]) + plain[1:12] + bytes(4) + extension
    padded += IDR + bytes(99) + bytes(7) + b"\x08"
    camera.feed(build_interleaved(0, padded))
    assert (camera.meter.payload_bytes, camera.meter.keyframes) == (100, 1)


def test_damaged_packets_do_no_harm() -> None:
    camera, noise = Camera(), random.Random(2)
    for _ in range(3000):
        camera.feed(build_interleaved(0, noise.randbytes(noise.randrange(40))))
    camera.sample()


def test_missing_packets_count_once_and_late_ones_not() -> None:
    camera = Camera()
    camera.play(10)
    camera.sequence += 3
    camera.play(1)
    assert camera.sample()["missing_packets"] == 3
    # One of them was only late, and one packet is sent twice.
    camera.sequence -= 4
    camera.packet(SLICE)
    assert camera.sample()["missing_packets"] == 2
    camera.sequence += 2
    camera.packet(SLICE)
    camera.sequence -= 2
    camera.packet(SLICE)
    assert camera.sample()["missing_packets"] == 2
    # Late packets are no part of the frames that came since.
    assert camera.meter.frames == 11


@pytest.mark.parametrize("step", [-5000, 5000])
def test_a_camera_that_numbers_again_is_still_measured(step: int) -> None:
    camera = Camera()
    camera.play(250)
    camera.sequence += step
    camera.timestamp -= 5000 * 90000 // 25
    camera.play(250)
    assert camera.last["fps"] == pytest.approx(25, abs=0.3)
    assert (camera.last["frames"], camera.last["missing_packets"]) == (500, 0)
    assert camera.last["timestamp_jumps"] == {"back": 1, "ahead": 0}


@pytest.mark.parametrize(("hole", "missing"), [(50, 50), (3000, 3000), (3001, 0)])
def test_a_longer_hole_is_another_numbering(hole: int, missing: int) -> None:
    camera = Camera()
    camera.play(50)
    camera.sequence += hole
    camera.play(50)
    assert camera.last["missing_packets"] == missing


def test_the_codec_is_that_of_the_packets() -> None:
    formats = {98: Format("H265", 90000), 96: Format("H264", 90000)}
    camera = Camera(Track(0, formats))
    camera.play(50)
    assert (camera.last["codec"], camera.last["keyframes"]) == ("H264", 2)


@pytest.mark.parametrize("fps", [30.0, 5.0, 1.0])
def test_b_frames_are_no_jump(fps: float) -> None:
    camera = Camera(fps=fps)
    camera.play(3)
    start, frame = camera.timestamp, round(90000 / fps)
    for group in range(20):
        # Decoding order of a pyramid: the last frame of the group first.
        for position in (8, 4, 2, 1, 3, 6, 5, 7):
            camera.packet(SLICE, start + (group * 8 + position) * frame)
            camera.advance()
    assert camera.jumps == {"back": 0, "ahead": 0}
    assert camera.meter.frames == 163


def test_timestamps_that_jump() -> None:
    camera = Camera()
    camera.play(50)
    camera.timestamp -= 10 * 90000
    camera.play(50)
    assert camera.jumps == {"back": 1, "ahead": 0}
    camera.timestamp += 5 * 90000
    camera.play(50)
    assert camera.jumps == {"back": 1, "ahead": 1}


@pytest.mark.parametrize(
    ("fps", "seconds", "counted"),
    [(25, -0.9, 0), (25, -1.5, 1), (25, 0.9, 0), (25, 1.5, 1), (2, -7, 0), (2, -9, 1)],
)
def test_a_jump_is_more_than_a_second_and_than_sixteen_frames(
    fps: float, seconds: float, counted: int
) -> None:
    camera = Camera(fps=fps)
    camera.play(50)
    camera.timestamp += round((seconds - 1 / fps if seconds < 0 else seconds) * 90000)
    camera.packet(SLICE)
    assert sum(camera.jumps.values()) == counted


@pytest.mark.parametrize("told", [True, False])
def test_a_jump_after_a_long_freeze_is_counted(told: bool) -> None:
    camera = Camera()
    camera.play(250)
    camera.now += 600
    camera.timestamp += 600 * 90000 * told
    camera.play(20)
    camera.timestamp -= 3 * 90000
    camera.play(20)
    assert camera.jumps == {"back": 1, "ahead": 0}


def test_a_pause_that_the_timestamps_tell_is_no_jump() -> None:
    camera = Camera()
    camera.play(50)
    camera.now += 20
    camera.timestamp += 20 * 90000
    camera.play(50)
    # And a backlog, sent at once after a pause.
    camera.now += 3
    for _ in range(75):
        camera.timestamp += 3600
        camera.packet(SLICE)
    assert camera.jumps == {"back": 0, "ahead": 0}


def test_another_source_starts_again() -> None:
    camera = Camera()
    camera.play(50)
    camera.sequence, camera.timestamp = 5000, 9
    camera.packet(IDR, ssrc=1)
    found = camera.sample()
    assert (found["missing_packets"], found["frames"]) == (0, 51)
    assert found["timestamp_jumps"] == {"back": 0, "ahead": 0}


def test_a_keyframe_in_pieces_counts_once() -> None:
    camera = Camera()
    for first in (0x80, 0, 0, 0x40):  # FU-A: start, two middles, end
        camera.packet(bytes([0x7C, first | 5]) + bytes(50))
    assert camera.meter.keyframes == 1
    camera.advance()
    camera.packet(SPS)
    camera.packet(IDR)
    camera.packet(IDR)
    assert camera.meter.keyframes == 2


def test_h265_keyframes() -> None:
    camera = Camera(Track(0, {96: Format("H265", 90000)}))
    for kind in (19, 1, 1, 21, 1):
        camera.packet(bytes([kind << 1, 1]) + bytes(20))
        camera.advance()
    assert (camera.meter.frames, camera.meter.keyframes) == (5, 2)
    assert camera.sample()["keyframe_interval"] == 0.12
    assert camera.last["width"] is None


def test_the_keyframes_of_another_codec_are_unknown() -> None:
    camera = Camera(Track(0, {26: Format("JPEG", 90000)}))
    camera.play(50)
    assert (camera.last["frames"], camera.last["keyframes"]) == (50, None)
    assert camera.last["fps"] == pytest.approx(25, abs=0.6)


def test_a_stream_whose_codec_changes_forgets_its_keyframe_interval() -> None:
    camera = Camera()
    camera.play(50)
    assert camera.last["keyframe_interval"] == 1.0
    camera.meter.connected(Track(0, {26: Format("JPEG", 90000)}), camera.now, 0.0)
    camera.play(50)
    assert (camera.last["codec"], camera.last["keyframe_interval"]) == ("JPEG", None)
