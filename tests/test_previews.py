"""Thumbnails and clips (capability ``input-previews``): files, captures, live sources."""

from __future__ import annotations

import base64
import json
import logging
import os
import shutil
import subprocess
import sys
import threading
from collections.abc import Iterator
from pathlib import Path
from typing import Any

import pytest

import captures
from vcam import annexb, encoders, previews, rtp, sdp
from vcam.previews import Media, PreviewError, Previews, Subject

needs_ffmpeg = pytest.mark.skipif(
    shutil.which("ffmpeg") is None or shutil.which("ffprobe") is None,
    reason="thumbnails and clips need the ffmpeg and ffprobe binaries",
)


def _detector(*usable: str) -> encoders.Detector:
    """A detector whose FFmpeg lists every encoder, and only ``usable`` pass their test."""

    def run(command: list[str], **_: Any) -> subprocess.CompletedProcess[Any]:
        if "-encoders" in command:
            listed = "".join(f" V....D {c.name}  x\n" for c in encoders.CANDIDATES)
            return subprocess.CompletedProcess(command, 0, listed, "")
        passed = command[command.index("-c:v") + 1] in usable
        return subprocess.CompletedProcess(command, 0 if passed else 1, b"", b"")

    return encoders.Detector("ffmpeg", platform="linux", run=run)


@pytest.fixture
def detector() -> Iterator[None]:
    before = encoders.current()
    yield
    encoders.use(before)


# -- what FFmpeg is asked ---------------------------------------------------------


def test_a_file_is_shown_a_tenth_in_and_at_most_five_seconds_in() -> None:
    assert previews.file_offset(20) == 2
    assert previews.file_offset(600) == 5
    for unknown in (None, 0, -1, float("nan"), float("inf")):
        assert previews.file_offset(unknown) == 0


def test_a_thumbnail_is_one_small_jpeg_frame() -> None:
    command = previews.thumbnail_command("ffmpeg", ["-ss", "2.000", "-i", "gate.mp4"])
    assert command[command.index("-i") - 2 : command.index("-i") + 2] == [
        "-ss",
        "2.000",
        "-i",
        "gate.mp4",
    ]
    assert command[command.index("-frames:v") + 1] == "1"
    # At most 480 wide, never enlarged, aspect kept, even sides.
    assert command[command.index("-vf") + 1] == "scale='trunc(min(480,iw)/2)*2':-2"
    assert command[-3:] == ["-f", "mjpeg", "pipe:1"]


def test_a_clip_is_a_few_seconds_of_h264_that_plays_as_it_downloads(tmp_path: Path) -> None:
    command = previews.preview_command("ffmpeg", ["-i", "gate.mp4"], "libx264", tmp_path / "c.mp4")
    filters = command[command.index("-vf") + 1].split(",", 1)
    assert filters[0] == "setpts=PTS-STARTPTS"
    assert filters[1] == (
        "fps='min(15,source_fps)',scale='trunc(min(640,iw)/2)*2':-2,format=yuv420p"
    )
    assert "-an" in command and command[command.index("-t") + 1] == "6"
    assert command[command.index("-c:v") + 1] == "libx264"
    assert command[command.index("-movflags") + 1] == "+faststart"
    assert command[-3:] == ["-f", "mp4", str(tmp_path / "c.mp4")]


def test_a_live_source_is_read_over_tcp_and_a_missing_file_is_told() -> None:
    reading, stdin = previews._reading(Subject("live", "rtsp://u:p@192.0.2.1/s"), "ffprobe", "x")  # type: ignore[arg-type]
    assert stdin is None and reading[-2:] == ["-i", "rtsp://u:p@192.0.2.1/s"]
    assert reading[reading.index("-rtsp_transport") + 1] == "tcp"
    assert "-user_agent" not in reading, "another server is not told who reads it"
    own = Subject("live", "rtsp://127.0.0.1:8600/s", own=True)
    reading, _ = previews._reading(own, "ffprobe", "thumbnail")
    assert reading[reading.index("-user_agent") + 1] == "vcam-engine"
    with pytest.raises(PreviewError) as failure:
        previews._reading(Subject("file", Path("/nowhere/gate.mp4")), "ffprobe", "thumbnail")
    assert (failure.value.status, failure.value.code) == (502, "preview_failed")


def test_a_clip_is_encoded_in_software_or_by_a_working_hardware_encoder(detector: None) -> None:
    encoders.use(_detector("libx264", "h264_nvenc"))
    assert previews.clip_encoder("ffmpeg") == "libx264"
    encoders.use(_detector("h264_nvenc", "libx265"))
    assert previews.clip_encoder("ffmpeg") == "h264_nvenc"
    encoders.use(_detector("libx265", "hevc_nvenc"))
    with pytest.raises(PreviewError) as failure:
        previews.clip_encoder("ffmpeg")
    assert (failure.value.status, failure.value.code) == (422, "preview_unsupported")
    assert "H.264 encoder" in failure.value.message
    # Told before the source is opened.
    with pytest.raises(PreviewError, match=r"H\.264 encoder"):
        previews.make("preview", Subject("live", "rtsp://192.0.2.1/s"), "ffmpeg", "ffprobe")


def test_a_failure_gives_a_short_reason_and_never_what_ffmpeg_said(
    caplog: pytest.LogCaptureFixture,
) -> None:
    url = "rtsp://operator:s3cret@192.0.2.1/stream1"
    subject = Subject("live", url)
    said = f"[rtsp] method DESCRIBE failed: 401 Unauthorized\\n{url}: Server returned 401"
    script = f"import sys; sys.stderr.write('{said}'); sys.exit(1)"
    caplog.set_level(logging.DEBUG, logger="vcam")
    with pytest.raises(PreviewError) as failure:
        previews._run([sys.executable, "-c", script], subject, timeout=20)
    error = failure.value
    assert (error.status, error.code) == (502, "preview_failed")
    assert error.message == "the source refused the credentials"
    assert "401 Unauthorized" in caplog.text and "s3cret" not in caplog.text

    with pytest.raises(PreviewError) as failure:
        previews._run([sys.executable, "-c", "import time; time.sleep(30)"], subject, timeout=0.2)
    assert failure.value.message == "the source did not answer in time"
    with pytest.raises(PreviewError) as failure:
        previews._run([sys.executable, "-c", "raise SystemExit(3)"], subject, timeout=20)
    assert failure.value.message == "the engine could not read the source"
    with pytest.raises(PreviewError) as failure:
        previews._run(["/nowhere/ffmpeg"], subject, timeout=20)
    assert failure.value.message == "FFmpeg could not be run"
    # Read, but not decodable by this FFmpeg: unsupported, not a failure to read.
    undecodable = "import sys; sys.stderr.write('Decoder (codec none) not found'); sys.exit(1)"
    with pytest.raises(PreviewError) as failure:
        previews._run([sys.executable, "-c", undecodable], subject, timeout=20)
    assert (failure.value.status, failure.value.code) == (422, "preview_unsupported")


def test_a_thumbnail_falls_back_to_the_first_frame(monkeypatch: pytest.MonkeyPatch) -> None:
    asked: list[list[str]] = []

    def run(command: list[str], subject: Subject, **_: Any) -> bytes:
        asked.append(command)
        if "-ss" in command:
            raise PreviewError(502, "preview_failed", "nothing there")
        return b"first"

    monkeypatch.setattr(previews, "_run", run)
    subject = Subject("file", Path("gate.mp4"))
    seeking = ["-ss", "2.000", "-i", "gate.mp4"]
    assert previews._thumbnail("ffmpeg", seeking, subject, None) == b"first"
    assert ["-ss" in command for command in asked] == [True, False]
    # A source that is not seeked has no other frame to fall back to.
    monkeypatch.setattr(previews, "_run", lambda *a, **kw: b"")
    assert previews._thumbnail("ffmpeg", ["-i", "rtsp://h/s"], subject, None) == b""


# -- the cache -------------------------------------------------------------------


class _Maker:
    """Stands in for FFmpeg: counts what is made, and of what."""

    def __init__(self, monkeypatch: pytest.MonkeyPatch) -> None:
        self.made: list[tuple[str, Subject]] = []
        self.error: PreviewError | None = None
        monkeypatch.setattr(previews, "make", self)

    def __call__(self, variant: str, subject: Subject, ffmpeg: str, ffprobe: str) -> bytes:
        if self.error is not None:
            raise self.error
        self.made.append((variant, subject))
        return f"{variant} {len(self.made)}".encode()


def _fetch(cache: Previews, variant: str, subject: Subject, **options: Any) -> Media:
    return cache.fetch(variant, subject, ffmpeg="ffmpeg", ffprobe="ffprobe", **options)  # type: ignore[arg-type]


def test_a_files_result_is_kept_until_the_file_changes(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    maker = _Maker(monkeypatch)
    cache = Previews(threading.BoundedSemaphore(2))
    clip = tmp_path / "gate.mp4"
    clip.write_bytes(b"one")
    subject = Subject("file", clip)

    first = _fetch(cache, "thumbnail", subject)
    assert first == Media(b"thumbnail 1", "image/jpeg", first.etag, previews.FILE_MAX_AGE)
    assert first.etag.startswith('"') and first.etag.endswith('"')
    assert _fetch(cache, "thumbnail", subject) == first and len(maker.made) == 1
    # A clip is another result of the same file.
    clip_of = _fetch(cache, "preview", subject)
    assert (clip_of.media_type, clip_of.body) == ("video/mp4", b"preview 2")
    assert clip_of.etag != first.etag

    # The caller's copy is current: no body, and nothing is made.
    for known in (first.etag, f"W/{first.etag}", f'"other", {first.etag}', "*"):
        assert _fetch(cache, "thumbnail", subject, known=known).body is None
    assert _fetch(Previews(threading.BoundedSemaphore(2)), "thumbnail", subject, known=first.etag)
    assert _fetch(cache, "thumbnail", subject, known='"other"').body == b"thumbnail 1"
    assert len(maker.made) == 2

    # `refresh` makes it again, whatever the caller holds.
    again = _fetch(cache, "thumbnail", subject, refresh=True, known=first.etag)
    assert (again.body, again.etag) == (b"thumbnail 3", first.etag)
    assert _fetch(cache, "thumbnail", subject).body == b"thumbnail 3"

    clip.write_bytes(b"another")
    changed = _fetch(cache, "thumbnail", subject, known=first.etag)
    assert changed.body == b"thumbnail 4" and changed.etag != first.etag

    clip.unlink()
    with pytest.raises(PreviewError) as failure:
        _fetch(cache, "thumbnail", subject)
    assert (failure.value.status, failure.value.message) == (502, "the file is not there")


def test_a_live_result_is_kept_for_half_a_minute(monkeypatch: pytest.MonkeyPatch) -> None:
    maker = _Maker(monkeypatch)
    cache = Previews(threading.BoundedSemaphore(2))
    subject = Subject("live", "rtsp://192.0.2.1/s")

    first = _fetch(cache, "thumbnail", subject)
    assert first.body == b"thumbnail 1" and 1 <= first.max_age <= 30
    assert _fetch(cache, "thumbnail", subject) == first
    assert _fetch(cache, "thumbnail", subject, known=first.etag).body is None
    assert _fetch(cache, "thumbnail", Subject("live", "rtsp://192.0.2.2/s")).body == b"thumbnail 2"
    assert _fetch(cache, "thumbnail", subject, refresh=True).body == b"thumbnail 3"

    monkeypatch.setattr(previews, "LIVE_LIFETIME", 0.0)
    late = _fetch(cache, "thumbnail", subject, known=first.etag)
    assert late.body == b"thumbnail 4" and late.max_age == 1
    assert len(maker.made) == 4


def test_the_cache_is_bounded_in_entries_and_in_bytes(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    maker = _Maker(monkeypatch)
    cache = Previews(threading.BoundedSemaphore(2), entries=2)
    a, b, c = (Subject("live", f"rtsp://192.0.2.{n}/s") for n in (1, 2, 3))
    for subject in (a, b, a, c):  # `a` was used last, so `b` leaves
        _fetch(cache, "thumbnail", subject)
    assert len(cache._cache) == 2 and len(maker.made) == 3
    _fetch(cache, "thumbnail", a)
    assert len(maker.made) == 3
    _fetch(cache, "thumbnail", b)
    assert len(maker.made) == 4

    small = Previews(threading.BoundedSemaphore(2), size=15)
    for subject in (a, b):
        _fetch(small, "thumbnail", subject)
    # Two results of 11 bytes do not fit in 15: the older one left.
    assert len(small._cache) == 1
    assert _fetch(small, "thumbnail", b).body == b"thumbnail 6"


def test_a_request_waits_for_a_worker_then_is_turned_away(monkeypatch: pytest.MonkeyPatch) -> None:
    maker = _Maker(monkeypatch)
    slots = threading.BoundedSemaphore(1)
    cache = Previews(slots)
    subject = Subject("live", "rtsp://192.0.2.1/s")
    monkeypatch.setattr(previews, "SLOT_WAIT", 0.05)
    slots.acquire()
    with pytest.raises(PreviewError) as failure:
        _fetch(cache, "thumbnail", subject)
    assert (failure.value.status, failure.value.code) == (429, "diagnostics_busy")
    assert failure.value.retry_after == 1

    # A worker that frees in time is waited for.
    monkeypatch.setattr(previews, "SLOT_WAIT", 5.0)
    threading.Timer(0.05, slots.release).start()
    assert _fetch(cache, "thumbnail", subject).body == b"thumbnail 1"
    # The worker is given back, also after a failure.
    maker.error = PreviewError(502, "preview_failed", "no")
    with pytest.raises(PreviewError):
        _fetch(cache, "thumbnail", subject, refresh=True)
    assert slots.acquire(blocking=False)


# -- captures: RTP back to an elementary stream -----------------------------------


def _header(sequence: int) -> rtp.RtpHeader:
    return rtp.RtpHeader(96, False, sequence, 0, 1, 12)


def test_h264_payloads_become_nal_units() -> None:
    reader = annexb.Depacketizer("H264")
    sps, pps, idr = b"\x67\x42\x00\x1e", b"\x68\xce", b"\x65" + b"\x88" * 10
    reader.push(_header(1), b"\x18" + b"\x00\x04" + sps + b"\x00\x02" + pps)  # STAP-A
    reader.push(_header(2), b"\x7c\x85" + idr[1:5])  # FU-A start of an IDR
    reader.push(_header(3), b"\x7c\x05" + idr[5:8])
    reader.push(_header(4), b"\x7c\x45" + idr[8:])  # end
    reader.push(_header(5), b"\x41\x9a\x01")  # a single unit
    assert reader.units == [sps, pps, idr, b"\x41\x9a\x01"]

    # A lost packet drops the unit it was part of, and nothing else.
    lossy = annexb.Depacketizer("H264")
    lossy.push(_header(1), b"\x7c\x85" + idr[1:5])
    lossy.push(_header(3), b"\x7c\x45" + idr[8:])
    lossy.push(_header(4), b"\x7c\x45" + idr[8:])  # an end without its start
    lossy.push(_header(5), b"\x41\x9a\x01")
    lossy.push(_header(6), b"")
    lossy.push(_header(7), b"\x19\x00")  # STAP-B: not carried by cameras, skipped
    assert lossy.units == [b"\x41\x9a\x01"]


def test_h265_payloads_become_nal_units() -> None:
    reader = annexb.Depacketizer("H265")
    vps, sps, idr = b"\x40\x01\x0c", b"\x42\x01\x01", b"\x26\x01" + b"\xaf" * 9
    reader.push(_header(1), b"\x60\x01" + b"\x00\x03" + vps + b"\x00\x03" + sps)  # AP
    reader.push(_header(2), b"\x62\x01\x93" + idr[2:6])  # FU start, type 19
    reader.push(_header(3), b"\x62\x01\x53" + idr[6:])  # end
    reader.push(_header(4), b"\x02\x01\xd0")  # a single unit
    reader.push(_header(5), b"\x64\x01\x00\x00")  # PACI: skipped
    assert reader.units == [vps, sps, idr, b"\x02\x01\xd0"]


def test_parameter_sets_come_from_the_description() -> None:
    sets = [b"\x67\x42\x00\x1e", b"\x68\xce\x3c\x80"]
    encoded = ",".join(base64.b64encode(unit).decode() for unit in sets)
    media = sdp.MediaDescription(
        "m=video 0 RTP/AVP 96",
        [
            "a=rtpmap:96 H264/90000",
            f"a=fmtp:96 packetization-mode=1; Sprop-Parameter-Sets={encoded},!!; level=3",
            "a=fmtp:97 sprop-parameter-sets=AAAA",
        ],
    )
    assert annexb.parameter_sets(media, 96) == sets
    assert annexb.parameter_sets(media, 98) == []
    h265 = sdp.MediaDescription(
        "m=video 0 RTP/AVP 96",
        ["a=fmtp:96 sprop-pps=RAE=;sprop-sps=QgE=;sprop-vps=QAE="],
    )
    assert annexb.parameter_sets(h265, 96) == [b"\x40\x01", b"\x42\x01", b"\x44\x01"]


def test_a_capture_without_video_to_decode_is_unsupported(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    pytest.importorskip("scapy")
    capture = tmp_path / "lane.pcap"
    captures.write_udp_capture(capture)  # packets that hold no keyframe
    with pytest.raises(PreviewError) as failure:
        previews.make("thumbnail", Subject("capture", capture), "ffmpeg", "ffprobe")
    error = failure.value
    assert (error.status, error.code) == (422, "preview_unsupported")
    assert error.message == "this capture has no keyframe to start decoding at"

    monkeypatch.setattr(captures, "SDP_TEXT", captures.SDP_TEXT.replace("H264", "MP4V-ES"))
    captures.write_udp_capture(capture)
    with pytest.raises(PreviewError) as failure:
        previews.make("thumbnail", Subject("capture", capture), "ffmpeg", "ffprobe")
    assert failure.value.code == "preview_unsupported"
    assert failure.value.message == "this capture has no H.264 or H.265 video track"

    capture.write_bytes(b"not a capture")
    with pytest.raises(PreviewError) as failure:
        previews.make("thumbnail", Subject("capture", capture), "ffmpeg", "ffprobe")
    assert (failure.value.status, failure.value.message) == (
        502,
        "this capture could not be read",
    )


# -- real files and captures ------------------------------------------------------


def _video(path: Path, *options: str, size: str = "800x450", rate: int = 30) -> Path:
    command = ["ffmpeg", "-hide_banner", "-loglevel", "error", "-y", "-f", "lavfi"]
    command += ["-i", f"testsrc2=size={size}:rate={rate}", *options, str(path)]
    subprocess.run(command, check=True, capture_output=True, timeout=60)
    return path


def _streams(data: bytes, tmp_path: Path, name: str) -> tuple[list[dict[str, Any]], float]:
    """The streams of a picture or a clip, and its duration, as ffprobe reads them."""
    file = tmp_path / name
    file.write_bytes(data)
    command = ["ffprobe", "-v", "error", "-print_format", "json", "-show_streams", "-show_format"]
    done = subprocess.run([*command, str(file)], check=True, capture_output=True, timeout=60)
    found = json.loads(done.stdout)
    return found["streams"], float(found["format"].get("duration") or 0)


def _is_thumbnail(data: bytes, tmp_path: Path, width: int, height: int) -> None:
    assert data[:3] == b"\xff\xd8\xff"
    streams, _ = _streams(data, tmp_path, "thumbnail.jpg")
    assert [(s["codec_name"], s["width"], s["height"]) for s in streams] == [
        ("mjpeg", width, height)
    ]


def _is_clip(data: bytes, tmp_path: Path, width: int, height: int, fps: str) -> float:
    assert data[4:8] == b"ftyp"
    # `+faststart`: the index comes before the pictures.
    assert 0 < data.find(b"moov") < data.find(b"mdat")
    streams, duration = _streams(data, tmp_path, "clip.mp4")
    assert [
        (s["codec_type"], s["codec_name"], s["pix_fmt"], s["width"], s["height"]) for s in streams
    ] == [("video", "h264", "yuv420p", width, height)]
    assert streams[0]["avg_frame_rate"] == fps
    return duration


@needs_ffmpeg
def test_a_video_file_gives_a_thumbnail_and_a_clip(tmp_path: Path) -> None:
    with_sound = ["-f", "lavfi", "-i", "sine=frequency=440", "-shortest", "-c:a", "aac"]
    wide = _video(tmp_path / "wide.mp4", *with_sound, "-t", "8", "-c:v", "libx264")
    subject = Subject("file", wide)
    _is_thumbnail(previews.make("thumbnail", subject, "ffmpeg", "ffprobe"), tmp_path, 480, 270)
    clip = previews.make("preview", subject, "ffmpeg", "ffprobe")
    # Scaled down, slowed to 15 frames a second, cut to 6 seconds, without the sound.
    assert 5.5 <= _is_clip(clip, tmp_path, 640, 360, "15/1") <= 6.1

    # A small, slow, short file is neither enlarged nor sped up.
    small = _video(tmp_path / "small.mkv", "-t", "2", "-c:v", "libx264", size="322x180", rate=10)
    subject = Subject("file", small)
    _is_thumbnail(previews.make("thumbnail", subject, "ffmpeg", "ffprobe"), tmp_path, 322, 180)
    clip = previews.make("preview", subject, "ffmpeg", "ffprobe")
    assert 1.5 <= _is_clip(clip, tmp_path, 322, 180, "10/1") <= 2.1

    broken = tmp_path / "broken.mp4"
    broken.write_bytes(b"not a video" * 100)
    for variant in ("thumbnail", "preview"):
        with pytest.raises(PreviewError) as failure:
            previews.make(variant, Subject("file", broken), "ffmpeg", "ffprobe")  # type: ignore[arg-type]
        assert (failure.value.status, failure.value.code) == (502, "preview_failed")
        assert str(tmp_path) not in failure.value.message


def _nal_units(stream: bytes) -> list[bytes]:
    units: list[bytes] = []
    for part in stream.split(b"\x00\x00\x01")[1:]:
        # A four-byte start code leaves its first zero at the end of the unit before it.
        units.append(part.rstrip(b"\x00"))
    return units


def _capture_of(video: Path, capture: Path, codec: str, monkeypatch: pytest.MonkeyPatch) -> None:
    """Write ``video`` (an Annex B file) as a capture of a camera that sends it over RTP.

    The parameter sets are in the description only, and large units are fragmented.
    """
    h265 = codec == "H265"

    def kind(unit: bytes) -> int:
        return (unit[0] >> 1) & 0x3F if h265 else unit[0] & 0x1F

    def fragments(unit: bytes) -> list[bytes]:
        if len(unit) <= 1000:
            return [unit]
        if h265:
            head, body = bytes([(unit[0] & 0x81) | (49 << 1), unit[1]]), unit[2:]
        else:
            head, body = bytes([(unit[0] & 0xE0) | 28]), unit[1:]
        chunks = [body[at : at + 1000] for at in range(0, len(body), 1000)]
        flags = [0x80, *[0] * (len(chunks) - 2), 0x40]
        return [
            head + bytes([flag | kind(unit)]) + chunk
            for flag, chunk in zip(flags, chunks, strict=True)
        ]

    names = {32: "sprop-vps", 33: "sprop-sps", 34: "sprop-pps"} if h265 else {7: "sps", 8: "pps"}
    sets: dict[str, str] = {}
    packets: list[bytes] = []
    sequence, timestamp = 100, 90000
    for unit in _nal_units(video.read_bytes()):
        if kind(unit) in names:
            sets.setdefault(names[kind(unit)], base64.b64encode(unit).decode())
            continue
        picture = kind(unit) < 32 if h265 else kind(unit) in (1, 5)
        payloads = fragments(unit)
        for payload in payloads:
            last = picture and payload is payloads[-1]
            packets.append(
                captures.rtp_packet(
                    sequence=sequence, timestamp=timestamp, marker=last, payload=payload
                )
            )
            sequence += 1
        if picture:
            timestamp += 9000  # 10 frames a second
    if h265:
        fmtp = ";".join(f"{name}={value}" for name, value in sets.items())
    else:
        fmtp = f"packetization-mode=1;sprop-parameter-sets={sets['sps']},{sets['pps']}"
    description = captures.SDP_TEXT.replace("H264", codec).split("a=fmtp")[0]
    description += f"a=fmtp:96 {fmtp}\r\na=control:trackID=0\r\n"
    monkeypatch.setattr(captures, "SDP_TEXT", description)
    captures.write_udp_capture(capture, packets=packets, interval=4 / len(packets))


@needs_ffmpeg
@pytest.mark.parametrize(("codec", "encoder"), [("H264", "libx264"), ("H265", "libx265")])
def test_a_capture_gives_a_thumbnail_and_a_clip(
    codec: str, encoder: str, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    pytest.importorskip("scapy")
    listed = subprocess.run(["ffmpeg", "-hide_banner", "-encoders"], capture_output=True)
    if encoder.encode() not in listed.stdout:
        pytest.skip(f"this ffmpeg has no {encoder}")
    options = ["-t", "4", "-c:v", encoder, "-preset", "ultrafast", "-bf", "0", "-g", "10"]
    options += ["-pix_fmt", "yuv420p", "-f", "h264" if codec == "H264" else "hevc"]
    video = _video(tmp_path / "camera.bin", *options, size="320x180", rate=10)
    capture = tmp_path / "lane.pcap"
    _capture_of(video, capture, codec, monkeypatch)

    subject = Subject("capture", capture)
    _is_thumbnail(previews.make("thumbnail", subject, "ffmpeg", "ffprobe"), tmp_path, 320, 180)
    clip = previews.make("preview", subject, "ffmpeg", "ffprobe")
    # It starts at the keyframe a tenth in, and runs to the end of the capture.
    assert 3.0 <= _is_clip(clip, tmp_path, 320, 180, "10/1") <= 4.1


# -- the API ----------------------------------------------------------------------

pytest.importorskip("fastapi")

FILE = """\
version: 2
control: {media_roots: [media]}
ingest: {}
inputs:
  - id: north-gate
    url: rtsp://192.0.2.10/stream1
    auth: {username: operator, password: "s3cret pass"}
  - {id: gate-clip, path: media/gate.mp4}
  - {id: lane, path: media/lane.pcapng}
cameras:
  - id: sim
    enabled: false
    sensors: [{id: cam, source: "rtsp://127.0.0.1:8654/sim/anpr-front"}]
    streams: [{name: main, sensor: cam}]
"""


def _fail(response: Any) -> tuple[int, str]:
    return response.status_code, response.json()["error"]["code"]


@pytest.fixture
def api(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Iterator[Any]:
    from test_control_v2_writes import _client, _owner

    (tmp_path / "media").mkdir()
    (tmp_path / "media" / "gate.mp4").write_bytes(b"x")
    (tmp_path / "media" / "lane.pcapng").write_bytes(b"x")
    (tmp_path / "media" / "notes.txt").write_bytes(b"x")
    owner = _owner(tmp_path, monkeypatch, FILE)
    with _client(owner) as client:
        client.owner = owner  # type: ignore[attr-defined]
        yield client


def test_api_serves_thumbnails_and_clips_of_inputs(
    api: Any, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    maker = _Maker(monkeypatch)
    assert "input-previews" in api.get("status").json()["capabilities"]

    first = api.get("inputs/gate-clip/thumbnail")
    assert first.status_code == 200 and first.content == b"thumbnail 1"
    assert first.headers["content-type"] == "image/jpeg"
    assert first.headers["cache-control"] == "private, max-age=60"
    tag = first.headers["etag"]
    assert maker.made == [("thumbnail", Subject("file", tmp_path.resolve() / "media" / "gate.mp4"))]

    # Kept: asked again, nothing is made. A current copy is not sent again.
    assert api.get("inputs/gate-clip/thumbnail").content == b"thumbnail 1"
    current = api.get("inputs/gate-clip/thumbnail", headers={"If-None-Match": tag})
    assert current.status_code == 304 and current.content == b""
    assert current.headers["etag"] == tag
    assert current.headers["cache-control"] == "private, max-age=60"
    assert len(maker.made) == 1
    again = api.get("inputs/gate-clip/thumbnail", params={"refresh": "true"})
    assert again.content == b"thumbnail 2" and again.headers["etag"] == tag

    clip = api.get("inputs/gate-clip/preview")
    assert clip.status_code == 200 and clip.content == b"preview 3"
    assert clip.headers["content-type"] == "video/mp4"
    assert maker.made[-1][1].kind == "file"
    assert api.get("inputs/lane/thumbnail").status_code == 200
    assert maker.made[-1][1] == Subject("capture", tmp_path.resolve() / "media" / "lane.pcapng")

    # A network camera is read with its stored credentials, which stay in the engine.
    live = api.get("inputs/north-gate/thumbnail")
    assert live.status_code == 200 and live.headers["cache-control"].startswith("private, max-age=")
    assert maker.made[-1][1] == Subject("live", "rtsp://operator:s3cret%20pass@192.0.2.10/stream1")
    assert not maker.made[-1][1].own
    assert 1 <= int(live.headers["cache-control"].rpartition("=")[2]) <= 30
    kept = api.get("inputs/north-gate/thumbnail", headers={"If-None-Match": live.headers["etag"]})
    assert kept.status_code == 304

    assert _fail(api.get("inputs/nobody/thumbnail")) == (404, "input_not_found")
    assert _fail(api.get("inputs/nobody/preview")) == (404, "input_not_found")
    # Everything else is still not to be kept by a client.
    assert api.get("inputs").headers["cache-control"] == "no-store"
    assert api.get("inputs/nobody/thumbnail").headers["cache-control"] == "no-store"


def test_api_serves_thumbnails_and_clips_of_media_files_and_feeds(
    api: Any, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    maker = _Maker(monkeypatch)
    named = {"root": "media", "path": "gate.mp4"}
    for variant, kind in (("thumbnail", "image/jpeg"), ("preview", "video/mp4")):
        found = api.get(f"assets/{variant}", params=named)
        assert found.status_code == 200 and found.headers["content-type"] == kind
        assert maker.made[-1] == (
            variant,
            Subject("file", tmp_path.resolve() / "media" / "gate.mp4"),
        )
    capture = api.get("assets/thumbnail", params={"root": "media", "path": "lane.pcapng"})
    assert capture.status_code == 200 and maker.made[-1][1].kind == "capture"

    # The file is named, and refused, as `POST /assets/probe` does.
    for params, error in (
        ({"root": "elsewhere", "path": "gate.mp4"}, (404, "asset_root_not_found")),
        ({"root": "media", "path": "missing.mp4"}, (404, "asset_not_found")),
        ({"root": "media", "path": "../cameras.yaml"}, (422, "invalid_asset_path")),
        ({"root": "media", "path": "notes.txt"}, (422, "unsupported_asset")),
        ({"root": "media"}, (422, "invalid_request")),
        ({"path": "gate.mp4"}, (422, "invalid_request")),
    ):
        probed = api.post("assets/probe", json=params)
        for variant in ("thumbnail", "preview"):
            assert _fail(api.get(f"assets/{variant}", params=params)) == error, params
        assert _fail(probed) == error, params

    # A feed is read where a camera reads it; one that nothing names is not found.
    for variant in ("thumbnail", "preview"):
        found = api.get(f"ingest/{variant}", params={"feed": "anpr-front"})
        assert found.status_code == 200, found.json()
        assert maker.made[-1] == (variant, Subject("live", "rtsp://127.0.0.1:8654/sim/anpr-front"))
        assert _fail(api.get(f"ingest/{variant}", params={"feed": "nobody"})) == (
            404,
            "feed_not_found",
        )
        assert _fail(api.get(f"ingest/{variant}")) == (422, "invalid_request")


def test_api_reports_what_cannot_be_shown(
    api: Any, monkeypatch: pytest.MonkeyPatch, detector: None
) -> None:
    # Both workers are taken: the request waits, then is asked to come back.
    monkeypatch.setattr(previews, "SLOT_WAIT", 0.05)
    slots = api.owner.media_slots
    assert slots.acquire(blocking=False) and slots.acquire(blocking=False)
    try:
        busy = api.get("inputs/gate-clip/thumbnail")
        assert _fail(busy) == (429, "diagnostics_busy")
        assert busy.headers["retry-after"] == "1"
        assert busy.headers["cache-control"] == "no-store"
        assert _fail(api.get("ingest/preview", params={"feed": "anpr-front"})) == (
            429,
            "diagnostics_busy",
        )
    finally:
        slots.release()
        slots.release()

    encoders.use(_detector())
    unsupported = api.get("inputs/gate-clip/preview")
    assert _fail(unsupported) == (422, "preview_unsupported")
    assert "H.264 encoder" in unsupported.json()["error"]["message"]

    maker = _Maker(monkeypatch)
    maker.error = PreviewError(502, "preview_failed", "the source did not answer in time")
    failed = api.get("inputs/north-gate/thumbnail")
    assert _fail(failed) == (502, "preview_failed")
    assert failed.json()["error"]["message"] == "the source did not answer in time"
    assert "s3cret" not in failed.text
    # The file is gone: there is nothing to read.
    os.unlink(api.owner.base_dir / "media" / "gate.mp4")
    assert _fail(api.get("inputs/gate-clip/thumbnail")) == (502, "preview_failed")
    assert _fail(api.get("assets/thumbnail", params={"root": "media", "path": "gate.mp4"})) == (
        404,
        "asset_not_found",
    )


@needs_ffmpeg
def test_api_shows_a_real_file(api: Any, tmp_path: Path) -> None:
    _video(tmp_path / "media" / "gate.mp4", "-t", "3", "-c:v", "libx264", size="960x540")
    thumbnail = api.get("inputs/gate-clip/thumbnail")
    assert thumbnail.status_code == 200, thumbnail.json()
    _is_thumbnail(thumbnail.content, tmp_path, 480, 270)
    by_path = api.get("assets/thumbnail", params={"root": "media", "path": "gate.mp4"})
    # One file, one picture, however it is named.
    assert by_path.content == thumbnail.content
    assert by_path.headers["etag"] == thumbnail.headers["etag"]
    clip = api.get("assets/preview", params={"root": "media", "path": "gate.mp4"})
    assert clip.status_code == 200, clip.json()
    assert 2.5 <= _is_clip(clip.content, tmp_path, 640, 360, "15/1") <= 3.1


@pytest.fixture
def served(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Iterator[Any]:
    from test_control_client_v2 import _serve

    (tmp_path / "media").mkdir()
    (tmp_path / "media" / "gate.mp4").write_bytes(b"x")
    text = FILE.replace("control: {", "control: {enabled: true, port: 0, ")
    yield from _serve(tmp_path, monkeypatch, text)


def test_client_reads_thumbnails_and_clips_as_bytes(
    served: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    from vcam.control_client import ControlClientError

    maker = _Maker(monkeypatch)
    client = served.client()
    client.require("input-previews")
    assert client.input_thumbnail("gate-clip") == b"thumbnail 1"
    assert client.input_thumbnail("gate-clip") == b"thumbnail 1"
    assert client.input_thumbnail("gate-clip", refresh=True) == b"thumbnail 2"
    assert client.input_preview("gate-clip") == b"preview 3"
    # The same file, named by its media root: the same picture.
    assert client.asset_thumbnail("media", "gate.mp4") == b"thumbnail 2"
    assert client.asset_preview("media", "gate.mp4", refresh=True) == b"preview 4"
    assert client.ingest_thumbnail("anpr-front") == b"thumbnail 5"
    assert client.ingest_preview("anpr-front") == b"preview 6"
    assert [variant for variant, _ in maker.made] == [
        "thumbnail",
        "thumbnail",
        "preview",
        "preview",
        "thumbnail",
        "preview",
    ]
    for call, code in (
        (lambda: client.input_thumbnail("nobody"), "input_not_found"),
        (lambda: client.asset_preview("media", "missing.mp4"), "asset_not_found"),
        (lambda: client.ingest_thumbnail("nobody"), "feed_not_found"),
    ):
        with pytest.raises(ControlClientError) as failure:
            call()
        assert (failure.value.status, failure.value.code) == (404, code)


# -- what a camera publishes (capability ``camera-previews``) ---------------------

CAMERAS = """\
version: 2
server: {auth: {username: viewer, password: "p@ss#1&x"}}
control: {}
cameras:
  - id: gate
    sensors: [{id: cam, source: media/gate.mp4}]
    streams:
      - {name: main, sensor: cam}
      - {name: sub, sensor: cam, video: {resolution: 640x360}}
  - id: door
    port: 8555
    auth: {username: door, password: "d00r!"}
    sensors: [{id: cam, source: media/gate.mp4}]
    streams: [{name: main, sensor: cam}]
  - id: lobby
    sensors: [{id: cam, source: media/lobby.pcap}]
    streams:
      - {name: main, sensor: cam}
      - {name: sub, sensor: cam, video: {resolution: 640x360}}
  - id: spare
    enabled: false
    sensors: [{id: cam, source: media/gate.mp4}]
    streams: [{name: main, sensor: cam}]
"""

#: The engine as it runs: `gate/sub` waits for its encoder, the rest publish.
RUNNING = {
    "engine": "running",
    "cameras": [
        {"port": 8554, "name": "gate/main", "state": "publishing", "mode": "copy"},
        {"port": 8554, "name": "gate/sub", "state": "waiting", "mode": "transcode"},
        {"port": 8555, "name": "door/main", "state": "running", "mode": "copy"},
        {"port": 8554, "name": "lobby/sub", "state": "running", "mode": "transcode"},
    ],
    "replays": [
        {"port": 8600, "name": "lobby/cam", "state": "running", "capture": True, "readers": 1}
    ],
}


def _views(text: str, snapshot: dict[str, Any] | None = None, **server: Any) -> Any:
    import yaml

    from vcam.control_v2 import V2Views
    from vcam.model_v2 import StackV2, to_v1

    document = yaml.safe_load(text)
    document["server"] = {**document.get("server", {}), **server}
    stack = StackV2.model_validate(document)
    return V2Views(stack, to_v1(stack), snapshot or RUNNING, host="cams.example")


def test_a_stream_is_read_where_a_client_reads_it_with_its_credentials() -> None:
    views = _views(CAMERAS)
    cameras = {camera.id: camera for camera in views.stack.cameras}

    def url(camera: str, stream: str) -> str:
        found = cameras[camera]
        return str(views.local_url(found, next(s for s in found.streams if s.name == stream)))

    # Loopback, never the caller's host; the server's credentials, encoded.
    assert url("gate", "main") == "rtsp://viewer:p%40ss%231%26x@127.0.0.1:8554/gate/main"
    # A camera's own credentials, on its own port.
    assert url("door", "main") == "rtsp://door:d00r%21@127.0.0.1:8555/door/main"
    # An exact capture stream is on the capture port; a derived one on the camera port.
    assert url("lobby", "main") == "rtsp://viewer:p%40ss%231%26x@127.0.0.1:8600/lobby/main"
    assert url("lobby", "sub") == "rtsp://viewer:p%40ss%231%26x@127.0.0.1:8554/lobby/sub"
    # The same address and credentials as the engine's own reader URLs, on loopback.
    target = views.target
    door = next(c for c in target.cameras if c.name == "door/main")
    assert url("door", "main") == target.read_url(door, "127.0.0.1")
    program = next(r for r in target.replays if r.name == "lobby/cam")
    assert url("lobby", "main") == target.replay_url(program, "127.0.0.1")

    # Without credentials there are none; a server bound to one address is read there.
    bare = _views(CAMERAS.replace('server: {auth: {username: viewer, password: "p@ss#1&x"}}', ""))
    gate = bare.stack.cameras[0]
    assert bare.local_url(gate, gate.streams[0]) == "rtsp://127.0.0.1:8554/gate/main"
    for host, shown in (("::", "127.0.0.1"), ("192.0.2.7", "192.0.2.7"), ("fd00::7", "[fd00::7]")):
        bound = _views(CAMERAS, host=host)
        gate = bound.stack.cameras[0]
        assert bound.local_url(gate, gate.streams[0]).endswith(f"@{shown}:8554/gate/main")


@pytest.fixture
def cameras_api(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Iterator[Any]:
    from test_control_v2_writes import _client, _owner

    owner = _owner(tmp_path, monkeypatch, CAMERAS)
    snapshot = {"value": RUNNING}
    monkeypatch.setattr(owner, "snapshot", lambda: snapshot["value"])
    with _client(owner) as client:
        client.owner = owner  # type: ignore[attr-defined]
        client.snapshot = snapshot  # type: ignore[attr-defined]
        yield client


def test_api_serves_thumbnails_and_clips_of_what_a_camera_publishes(
    cameras_api: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    api = cameras_api
    maker = _Maker(monkeypatch)
    assert "camera-previews" in api.get("status").json()["capabilities"]

    first = api.get("cameras/gate/streams/main/thumbnail")
    assert first.status_code == 200 and first.content == b"thumbnail 1"
    assert first.headers["content-type"] == "image/jpeg"
    gate = Subject("live", "rtsp://viewer:p%40ss%231%26x@127.0.0.1:8554/gate/main")
    assert maker.made == [("thumbnail", gate)]
    # Kept as a live source's picture is: a short while, then made again.
    max_age = int(first.headers["cache-control"].removeprefix("private, max-age="))
    assert 1 <= max_age <= previews.LIVE_LIFETIME
    tag = first.headers["etag"]
    assert api.get("cameras/gate/streams/main/thumbnail").content == b"thumbnail 1"
    current = api.get("cameras/gate/streams/main/thumbnail", headers={"If-None-Match": tag})
    assert current.status_code == 304 and current.content == b""
    assert current.headers["etag"] == tag
    assert current.headers["cache-control"].startswith("private, max-age=")
    assert len(maker.made) == 1
    again = api.get("cameras/gate/streams/main/thumbnail", params={"refresh": "true"})
    assert again.status_code == 200 and again.content == b"thumbnail 2"
    assert again.headers["etag"] != tag

    clip = api.get("cameras/gate/streams/main/preview")
    assert clip.status_code == 200 and clip.content == b"preview 3"
    assert clip.headers["content-type"] == "video/mp4"
    assert maker.made[-1] == ("preview", gate)

    # Each stream at its own port and path, with the credentials its readers need.
    for path, url in (
        ("door/streams/main", "rtsp://door:d00r%21@127.0.0.1:8555/door/main"),
        ("lobby/streams/main", "rtsp://viewer:p%40ss%231%26x@127.0.0.1:8600/lobby/main"),
        ("lobby/streams/sub", "rtsp://viewer:p%40ss%231%26x@127.0.0.1:8554/lobby/sub"),
    ):
        assert api.get(f"cameras/{path}/thumbnail").status_code == 200
        assert maker.made[-1] == ("thumbnail", Subject("live", url))
        assert maker.made[-1][1].own, "not one of the stream's clients"
    # The credentials stay in the engine.
    assert "p@ss" not in api.get("cameras/gate").text

    assert _fail(api.get("cameras/nobody/streams/main/thumbnail")) == (404, "camera_not_found")
    assert _fail(api.get("cameras/gate/streams/nothing/preview")) == (404, "stream_not_found")
    assert api.get("cameras/nobody/streams/main/thumbnail").headers["cache-control"] == "no-store"


def test_api_shows_only_a_stream_that_publishes(
    cameras_api: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    api = cameras_api
    maker = _Maker(monkeypatch)

    def refused(path: str) -> dict[str, Any]:
        response = api.get(path)
        assert _fail(response) == (409, "stream_not_publishing"), response.json()
        assert response.headers["cache-control"] == "no-store"
        return dict(response.json()["error"]["details"])

    assert refused("cameras/gate/streams/sub/thumbnail") == {
        "camera": "gate",
        "stream": "sub",
        "camera_status": "degraded",
        "stream_status": "starting",
    }
    disabled = refused("cameras/spare/streams/main/preview")
    assert (disabled["camera_status"], disabled["stream_status"]) == ("disabled", "stopped")

    # A picture made while it published is not served once it stops.
    assert api.get("cameras/gate/streams/main/thumbnail").status_code == 200
    api.snapshot["value"] = {
        **RUNNING,
        "cameras": [
            {"port": 8554, "name": "gate/main", "state": "waiting-for-source"},
            {"port": 8554, "name": "gate/sub", "state": "stopped"},
        ],
        "replays": [{"port": 8600, "name": "lobby/cam", "state": "failed", "capture": True}],
    }
    waiting = refused("cameras/gate/streams/main/thumbnail")
    assert (waiting["camera_status"], waiting["stream_status"]) == (
        "starting",
        "waiting-for-source",
    )
    exact = refused("cameras/lobby/streams/main/thumbnail")
    assert (exact["camera_status"], exact["stream_status"]) == ("failed", "failed")
    api.snapshot["value"] = {"engine": "stopped"}
    stopped = refused("cameras/door/streams/main/preview")
    assert (stopped["camera_status"], stopped["stream_status"]) == ("stopped", "stopped")
    assert len(maker.made) == 1


def test_api_reports_a_stream_that_cannot_be_shown(
    cameras_api: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    api = cameras_api
    # The workers are shared with the previews of inputs.
    monkeypatch.setattr(previews, "SLOT_WAIT", 0.05)
    slots = api.owner.media_slots
    assert slots.acquire(blocking=False) and slots.acquire(blocking=False)
    try:
        busy = api.get("cameras/gate/streams/main/thumbnail")
        assert _fail(busy) == (429, "diagnostics_busy")
        assert busy.headers["retry-after"] == "1"
    finally:
        slots.release()
        slots.release()

    maker = _Maker(monkeypatch)
    maker.error = PreviewError(502, "preview_failed", "the connection was refused")
    failed = api.get("cameras/door/streams/main/preview")
    assert _fail(failed) == (502, "preview_failed")
    assert failed.json()["error"]["message"] == "the connection was refused"
    assert "d00r" not in failed.text
    maker.error = PreviewError(
        422, "preview_unsupported", "the engine's FFmpeg cannot decode this video"
    )
    assert _fail(api.get("cameras/lobby/streams/main/thumbnail")) == (422, "preview_unsupported")


@pytest.fixture
def served_cameras(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Iterator[Any]:
    from test_control_client_v2 import _serve

    text = CAMERAS.replace("control: {}", "control: {enabled: true, port: 0}")
    for engine in _serve(tmp_path, monkeypatch, text):
        monkeypatch.setattr(engine.owner, "snapshot", lambda: RUNNING)
        yield engine


def test_client_reads_what_a_camera_publishes_as_bytes(
    served_cameras: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    from vcam.control_client import ControlClientError

    maker = _Maker(monkeypatch)
    client = served_cameras.client()
    client.require("camera-previews")
    assert client.camera_thumbnail("gate", "main") == b"thumbnail 1"
    assert client.camera_thumbnail("gate", "main") == b"thumbnail 1"
    assert client.camera_thumbnail("gate", "main", refresh=True) == b"thumbnail 2"
    assert client.camera_preview("lobby", "main") == b"preview 3"
    assert maker.made[-1][1] == Subject(
        "live", "rtsp://viewer:p%40ss%231%26x@127.0.0.1:8600/lobby/main"
    )
    for call, status, code in (
        (lambda: client.camera_thumbnail("nobody", "main"), 404, "camera_not_found"),
        (lambda: client.camera_preview("gate", "nothing"), 404, "stream_not_found"),
        (lambda: client.camera_thumbnail("gate", "sub"), 409, "stream_not_publishing"),
    ):
        with pytest.raises(ControlClientError) as failure:
            call()
        assert (failure.value.status, failure.value.code) == (status, code)
