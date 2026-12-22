"""Encoder detection and ``encoder: auto`` (capability ``encoders``)."""

from __future__ import annotations

import contextlib
import subprocess
import threading
from collections.abc import Iterator
from fractions import Fraction
from pathlib import Path
from typing import Any

import pytest
import yaml

from vcam import diagnostics, encoders
from vcam.control_v2 import encoder_notes
from vcam.ffmpeg import build_publish_command, build_sensor_command
from vcam.model_v2 import StackV2
from vcam.models import (
    CameraSpec,
    SimulationSpec,
    StreamMode,
    VideoCodec,
    VideoSettings,
    render_problems,
)
from vcam.render import render_recipe
from vcam.synchronized import SourceRejected

URL = "rtsp://127.0.0.1:8554/cam"
LISTING = """Encoders:
 V..... = Video
 ------
 V....D libx264              libx264 H.264 / AVC / MPEG-4 AVC / MPEG-4 part 10 (codec h264)
 V....D h264_videotoolbox    VideoToolbox H.264 Encoder (codec h264)
 V....D libx265              libx265 H.265 / HEVC (codec hevc)
 V....D hevc_videotoolbox    VideoToolbox H.265 Encoder (codec hevc)
 V....D h264_nvenc           NVIDIA NVENC H.264 encoder (codec h264)
 A....D aac                  AAC (Advanced Audio Coding)
"""


class FakeFfmpeg:
    """Answers ``-encoders`` with ``listed`` and test encodes by encoder name."""

    def __init__(
        self,
        listed: tuple[str, ...] = ("libx264", "libx265", "h264_videotoolbox", "hevc_videotoolbox"),
        *,
        failing: tuple[str, ...] = (),
        slow: tuple[str, ...] = (),
        missing: bool = False,
    ) -> None:
        self.listed, self.failing, self.slow, self.missing = listed, failing, slow, missing
        self.tested: list[str] = []
        self.commands: list[list[str]] = []

    def __call__(self, argv: list[str], **_: Any) -> subprocess.CompletedProcess[Any]:
        if self.missing:
            raise FileNotFoundError(argv[0])
        if "-encoders" in argv:
            lines = [
                line
                for line in LISTING.splitlines()
                if not line.startswith(" V....D") or line.split()[1] in self.listed
            ]
            return subprocess.CompletedProcess(argv, 0, stdout="\n".join(lines), stderr="")
        self.commands.append(argv)
        encoder = argv[argv.index("-c:v") + 1]
        self.tested.append(encoder)
        if encoder in self.slow:
            raise subprocess.TimeoutExpired(argv, encoders.TEST_TIMEOUT)
        return subprocess.CompletedProcess(argv, 1 if encoder in self.failing else 0, b"", b"")


@contextlib.contextmanager
def detector(fake: FakeFfmpeg, platform: str = "darwin") -> Iterator[encoders.Detector]:
    before = encoders.current()
    made = encoders.Detector("ffmpeg", platform=platform, run=fake)
    encoders.use(made)
    try:
        yield made
    finally:
        encoders.use(before)


# ---------------------------------------------------------------------------
# Options
# ---------------------------------------------------------------------------


def test_software_encoders_keep_todays_options() -> None:
    assert encoders.encoder_args("libx264", preset="fast", bitrate="2M", gop=50) == [
        "-c:v", "libx264", "-preset", "fast", "-tune", "zerolatency",
        "-b:v", "2M", "-maxrate", "2M", "-bufsize", "4M",
        "-g", "50", "-keyint_min", "50", "-sc_threshold", "0",
    ]  # fmt: skip


def test_videotoolbox_encodes_in_real_time_with_rate_headroom() -> None:
    args = encoders.encoder_args("h264_videotoolbox", preset="fast", bitrate="2M", gop=60)
    assert args == [
        "-c:v", "h264_videotoolbox", "-realtime", "1", "-bf", "0",
        "-b:v", "2M", "-maxrate", "3M", "-bufsize", "3M",
        "-g", "60", "-keyint_min", "60", "-sc_threshold", "0",
    ]  # fmt: skip
    assert "-preset" not in args
    assert encoders.encoder_args("hevc_videotoolbox", preset="x", bitrate="800k", gop=None)[
        -4:
    ] == ["-maxrate", "1200k", "-bufsize", "1200k"]


def test_other_encoders_get_the_generic_rate_options_and_no_preset() -> None:
    assert encoders.encoder_args("h264_nvenc", preset="fast", bitrate=None, gop=None) == [
        "-c:v",
        "h264_nvenc",
    ]
    assert encoders.scale_bitrate("2.5M", 2) == "5M"
    assert encoders.scale_bitrate("odd", 2) == "odd"


# ---------------------------------------------------------------------------
# Detection
# ---------------------------------------------------------------------------


def test_detection_tests_what_the_build_lists_for_the_platform() -> None:
    fake = FakeFfmpeg(failing=("hevc_videotoolbox",))
    detection = encoders.detect("ffmpeg", platform="darwin", run=fake)
    assert sorted(fake.tested) == sorted(
        ["h264_videotoolbox", "hevc_videotoolbox", "libx264", "libx265"]
    )
    assert detection.to_dict() == {
        "encoders": [
            {"name": "h264_videotoolbox", "codec": "h264", "hardware": True, "usable": True},
            {"name": "hevc_videotoolbox", "codec": "h265", "hardware": True, "usable": False},
            {"name": "libx264", "codec": "h264", "hardware": False, "usable": True},
            {"name": "libx265", "codec": "h265", "hardware": False, "usable": True},
        ],
        "auto": {"h264": "h264_videotoolbox", "h265": "libx265"},
    }


def test_the_test_encode_uses_the_engines_options() -> None:
    fake = FakeFfmpeg(listed=("h264_videotoolbox",))
    encoders.detect("ffmpeg", platform="darwin", run=fake)
    (command,) = fake.commands
    assert command[command.index("-i") + 1] == encoders.TEST_SOURCE
    assert command[command.index("-frames:v") + 1] == "30"
    assert command[command.index("-realtime") + 1] == "1"
    assert command[command.index("-b:v") + 1] == encoders.TEST_BITRATE
    assert command[-3:] == ["-f", "null", "-"]


def test_an_nvenc_build_without_a_gpu_lists_nvenc_and_fails_it() -> None:
    fake = FakeFfmpeg(listed=("libx264", "h264_nvenc"), failing=("h264_nvenc",))
    detection = encoders.detect("ffmpeg", platform="linux", run=fake)
    names = [result.name for result in detection.results]
    # Linux tries NVENC, never VideoToolbox; an unlisted candidate is reported, untested.
    assert names == ["h264_nvenc", "hevc_nvenc", "libx264", "libx265"]
    assert sorted(fake.tested) == ["h264_nvenc", "libx264"]
    assert detection.usable("h264_nvenc") is False
    assert detection.usable("hevc_nvenc") is False
    assert detection.usable("h264_videotoolbox") is None
    assert detection.auto(VideoCodec.H264) == "libx264"


def test_a_slow_test_encode_counts_as_unusable() -> None:
    detection = encoders.detect(
        "ffmpeg", platform="darwin", run=FakeFfmpeg(slow=("h264_videotoolbox",))
    )
    assert detection.usable("h264_videotoolbox") is False
    assert detection.auto(VideoCodec.H264) == "libx264"


def test_without_ffmpeg_nothing_is_usable_and_auto_names_the_software_encoder() -> None:
    detection = encoders.detect("ffmpeg", platform="darwin", run=FakeFfmpeg(missing=True))
    assert not any(result.usable for result in detection.results)
    assert detection.to_dict()["auto"] == {"h264": "libx264", "h265": "libx265"}


def test_detection_runs_once_until_refreshed() -> None:
    fake = FakeFfmpeg()
    with detector(fake) as made:
        assert made.known() is None
        made.detection()
        made.detection()
        assert len(fake.tested) == 4
        made.refresh()
        assert len(fake.tested) == 8


def test_configure_keeps_the_detector_of_the_same_ffmpeg() -> None:
    with detector(FakeFfmpeg()) as made:
        assert encoders.configure("ffmpeg") is made
        other = encoders.configure("/opt/ffmpeg/bin/ffmpeg")
        assert other is not made
        assert other.ffmpeg == "/opt/ffmpeg/bin/ffmpeg"


# ---------------------------------------------------------------------------
# auto
# ---------------------------------------------------------------------------


def test_auto_takes_the_hardware_encoder_off_a_clock_and_software_on_one() -> None:
    with detector(FakeFfmpeg()):
        auto = VideoSettings(encoder="auto")
        assert encoders.resolve(auto) == "h264_videotoolbox"
        assert encoders.resolve(auto, on_clock=True) == "libx264"
        hevc = VideoSettings(encoder="auto", codec=VideoCodec.H265)
        assert encoders.resolve(hevc) == "hevc_videotoolbox"
        assert encoders.resolve(hevc, on_clock=True) == "libx265"


def test_on_a_clock_auto_takes_hardware_only_without_a_usable_software_encoder() -> None:
    auto = VideoSettings(encoder="auto")
    hevc = VideoSettings(encoder="auto", codec=VideoCodec.H265)
    # An LGPL ffmpeg: no x264 or x265 at all.
    with detector(FakeFfmpeg(("h264_videotoolbox", "hevc_videotoolbox"))):
        assert encoders.resolve(auto, on_clock=True) == "h264_videotoolbox"
        assert encoders.resolve(hevc, on_clock=True) == "hevc_videotoolbox"
    # Listed but failing its test counts the same.
    with detector(FakeFfmpeg(failing=("libx264",))):
        assert encoders.resolve(auto, on_clock=True) == "h264_videotoolbox"
    with detector(FakeFfmpeg(("h264_nvenc",)), platform="linux"):
        assert encoders.resolve(auto, on_clock=True) == "h264_nvenc"


def test_on_a_clock_auto_without_any_usable_encoder_names_the_codec_and_what_was_tried() -> None:
    auto = VideoSettings(encoder="auto")
    with detector(FakeFfmpeg(("hevc_videotoolbox",), failing=("h264_videotoolbox",))):
        with pytest.raises(encoders.NoUsableEncoder) as caught:
            encoders.resolve(auto, on_clock=True)
        # Off a clock, auto still names the software encoder.
        assert encoders.resolve(auto) == "libx264"
    assert caught.value.codec is VideoCodec.H264
    assert caught.value.tried == ("libx264", "h264_videotoolbox")
    assert str(caught.value) == (
        "no usable h264 encoder in this ffmpeg (tried libx264, h264_videotoolbox)"
    )
    nvenc_without_gpu = FakeFfmpeg(("h264_nvenc",), failing=("h264_nvenc",))
    with (
        detector(nvenc_without_gpu, platform="linux"),
        pytest.raises(encoders.NoUsableEncoder, match=r"tried libx264, h264_nvenc\)"),
    ):
        encoders.resolve(auto, on_clock=True)


def test_on_a_clock_auto_keeps_the_software_encoder_when_nothing_could_be_listed() -> None:
    # No ffmpeg, or `-encoders` failed or timed out: the render runs as before
    # detection existed and fails, if it does, with ffmpeg's own error.
    with detector(FakeFfmpeg(missing=True)):
        assert encoders.resolve(VideoSettings(encoder="auto"), on_clock=True) == "libx264"


def test_known_resolution_on_a_clock_never_detects() -> None:
    auto = VideoSettings(encoder="auto")
    fake = FakeFfmpeg(("h264_videotoolbox",))
    with detector(fake) as made:
        assert encoders.resolve_known(auto, on_clock=True) is None
        assert fake.tested == []
        made.detection()
        assert encoders.resolve_known(auto, on_clock=True) == "h264_videotoolbox"
        assert encoders.resolve_known(VideoSettings(), on_clock=True) == "libx264"
    with detector(FakeFfmpeg(("hevc_videotoolbox",))) as made:
        made.detection()
        assert encoders.resolve_known(auto, on_clock=True) is None


def test_unset_and_named_encoders_are_not_detected() -> None:
    fake = FakeFfmpeg()
    with detector(fake) as made:
        assert encoders.resolve(VideoSettings()) == "libx264"
        assert encoders.resolve(VideoSettings(codec=VideoCodec.H265)) == "libx265"
        assert encoders.resolve(VideoSettings(encoder="h264_nvenc")) == "h264_nvenc"
        assert made.known() is None
        assert fake.tested == []


LGPL = ("h264_videotoolbox", "hevc_videotoolbox")  # an ffmpeg without x264 or x265


def test_an_unset_encoder_resolves_as_auto_when_ffmpeg_lacks_the_software_one() -> None:
    unset, hevc = VideoSettings(), VideoSettings(codec=VideoCodec.H265)
    with detector(FakeFfmpeg(LGPL)):
        assert encoders.resolve(unset) == "h264_videotoolbox"
        assert encoders.resolve(unset, on_clock=True) == "h264_videotoolbox"
        assert encoders.resolve(hevc) == "hevc_videotoolbox"
        # A named encoder is never replaced, even one that is not there.
        assert encoders.resolve(VideoSettings(encoder="libx264")) == "libx264"
    # Listed but failing its test: the software encoder is still what runs.
    with detector(FakeFfmpeg(failing=("libx264",))) as made:
        assert encoders.resolve(unset) == "libx264"
        assert made.known() is None


def test_an_unset_encoder_without_any_usable_one_fails_on_a_clock_only() -> None:
    unset = VideoSettings()
    with detector(FakeFfmpeg(LGPL, failing=LGPL)):
        # Off a clock, the stream runs libx264 and fails when it starts, as before.
        assert encoders.resolve(unset) == "libx264"
        with pytest.raises(encoders.NoUsableEncoder, match=r"tried libx264, h264_videotoolbox"):
            encoders.resolve(unset, on_clock=True)


def test_known_resolution_of_an_unset_encoder_never_lists_or_detects() -> None:
    unset = VideoSettings()
    fake = FakeFfmpeg(LGPL)
    with detector(fake) as made:
        # Nothing read yet: the software encoder, as before.
        assert encoders.resolve_known(unset) == "libx264"
        assert made.known_listed() is None
        made.listed()
        assert encoders.resolve_known(unset) is None  # listed, not detected yet
        made.detection()
        assert encoders.resolve_known(unset) == "h264_videotoolbox"
    with detector(FakeFfmpeg()) as made:
        made.listed()
        assert encoders.resolve_known(unset) == "libx264"


def test_a_doctor_keeps_what_an_unset_encoder_resolves_to() -> None:
    unset = VideoSettings()
    with detector(FakeFfmpeg(LGPL)) as made:
        assert encoders.resolve(unset) == "h264_videotoolbox"
        made.refresh()
        assert made.known_listed() is not None
        assert encoders.resolve_known(unset) == "h264_videotoolbox"


def test_listing_never_waits_for_a_detection_run() -> None:
    with detector(FakeFfmpeg()) as made:
        listed: list[frozenset[str]] = []
        with made._lock:  # a detection run in progress
            reader = threading.Thread(target=lambda: listed.append(made.listed()))
            reader.start()
            reader.join(timeout=5)
        assert listed and "libx264" in listed[0]


def test_the_publisher_and_a_render_use_the_hardware_encoder_for_an_unset_one(
    video_file: Path,
) -> None:
    camera = CameraSpec(
        name="cam", source=video_file, mode=StreamMode.TRANSCODE, video=VideoSettings(bitrate="2M")
    )
    with detector(FakeFfmpeg(LGPL)):
        cmd = build_publish_command(camera, URL)
        recipe = render_recipe(camera, Fraction(25))
    assert cmd[cmd.index("-c:v") + 1] == "h264_videotoolbox"
    assert "-preset" not in cmd
    assert recipe[recipe.index("-c:v") + 1] == "h264_videotoolbox"
    with detector(FakeFfmpeg()):
        cmd = build_publish_command(camera, URL)
    assert cmd[cmd.index("-c:v") + 1] == "libx264"


def test_a_named_encoder_is_unusable_only_once_detection_failed_it() -> None:
    named = VideoSettings(encoder="hevc_videotoolbox")
    with detector(FakeFfmpeg(failing=("hevc_videotoolbox",))) as made:
        assert encoders.unusable(named) is False
        made.detection()
        assert encoders.unusable(named) is True
        assert encoders.unusable(VideoSettings(encoder="h264_videotoolbox")) is False
        assert encoders.unusable(VideoSettings(encoder="libsvtav1")) is False
        assert encoders.unusable(VideoSettings(encoder="auto")) is False


def test_the_publisher_encodes_auto_with_the_detected_encoder(video_file: Path) -> None:
    camera = CameraSpec(
        name="cam",
        source=video_file,
        mode=StreamMode.TRANSCODE,
        video=VideoSettings(encoder="auto", bitrate="2M"),
    )
    with detector(FakeFfmpeg()):
        cmd = build_publish_command(camera, URL)
    assert cmd[cmd.index("-c:v") + 1] == "h264_videotoolbox"
    assert cmd[cmd.index("-maxrate") + 1] == "3M"
    assert "-preset" not in cmd
    with detector(FakeFfmpeg(failing=("h264_videotoolbox",))):
        cmd = build_publish_command(camera, URL)
    assert cmd[cmd.index("-c:v") + 1] == "libx264"
    assert cmd[cmd.index("-preset") + 1] == "veryfast"


def test_each_stream_of_a_sensor_resolves_its_own_encoder(video_file: Path) -> None:
    main = CameraSpec(
        name="cam/main",
        source=video_file,
        mode=StreamMode.TRANSCODE,
        sensor="cam/cam",
        video=VideoSettings(encoder="auto"),
    )
    sub = main.model_copy(
        update={"name": "cam/sub", "video": VideoSettings(resolution="640x360", bitrate="800k")}
    )
    with detector(FakeFfmpeg()):
        cmd = build_sensor_command([(main, URL), (sub, URL + "2")])
    codecs = [cmd[i + 1] for i, arg in enumerate(cmd) if arg == "-c:v"]
    assert codecs == ["h264_videotoolbox", "libx264"]


def test_a_render_on_a_clock_encodes_auto_in_software_when_it_can(video_file: Path) -> None:
    camera = CameraSpec(
        name="cam", source=video_file, video=VideoSettings(encoder="auto", bitrate="2M")
    )
    with detector(FakeFfmpeg()):
        recipe = render_recipe(camera, Fraction(25))
    # The same options as before hardware fallback, so cached renders stay valid.
    assert recipe[recipe.index("-c:v") :] == [
        "-c:v", "libx264", "-preset", "veryfast", "-tune", "zerolatency",
        "-b:v", "2M", "-maxrate", "2M", "-bufsize", "4M",
        "-g", "50", "-keyint_min", "50", "-sc_threshold", "0", "-bf", "0",
        "-flags", "+cgop", "-pix_fmt", "yuv420p", "-an", "-sn", "-dn",
    ]  # fmt: skip


def test_a_render_without_a_software_encoder_uses_the_live_rate_control(video_file: Path) -> None:
    camera = CameraSpec(
        name="cam", source=video_file, video=VideoSettings(encoder="auto", bitrate="2M")
    )
    with detector(FakeFfmpeg(("h264_videotoolbox",))):
        recipe = render_recipe(camera, Fraction(25))
    assert recipe[recipe.index("-c:v") :] == [
        "-c:v", "h264_videotoolbox", "-realtime", "1", "-bf", "0",
        "-b:v", "2M", "-maxrate", "3M", "-bufsize", "3M",
        "-g", "50", "-keyint_min", "50", "-sc_threshold", "0",
        "-flags", "+cgop", "-pix_fmt", "yuv420p", "-an", "-sn", "-dn",
    ]  # fmt: skip


def test_a_render_without_any_usable_encoder_is_rejected(video_file: Path) -> None:
    camera = CameraSpec(name="cam", source=video_file, video=VideoSettings(encoder="auto"))
    with detector(FakeFfmpeg(())), pytest.raises(SourceRejected) as caught:
        render_recipe(camera, Fraction(25))
    assert caught.value.code == "render_failed"
    assert caught.value.reason == (
        "no usable h264 encoder in this ffmpeg (tried libx264, h264_videotoolbox)"
    )


def test_a_clock_accepts_auto_but_not_another_codec() -> None:
    normal = SimulationSpec()
    assert render_problems(VideoSettings(encoder="auto"), normal) == []
    assert render_problems(VideoSettings(encoder="auto", codec=VideoCodec.H265), normal) == [
        "codec h265 (clocks publish H.264)"
    ]
    assert render_problems(VideoSettings(encoder="hevc_videotoolbox"), normal) == [
        "encoder hevc_videotoolbox (clocks publish H.264)"
    ]


# ---------------------------------------------------------------------------
# Plans and diagnostics
# ---------------------------------------------------------------------------


def _stack(text: str) -> StackV2:
    return StackV2.model_validate(yaml.safe_load(text))


PLAN = """
version: 2
cameras:
  - id: desk
    sensors: [{id: cam, source: desk.mp4}]
    streams:
      - {name: main, sensor: cam, mode: transcode, video: {encoder: auto}}
      - {name: sub, sensor: cam, mode: transcode, video: {encoder: hevc_videotoolbox}}
      - {name: plain, sensor: cam}
  - id: lane-a
    sensors: [{id: cam, source: a.mp4}]
    streams: [{name: main, sensor: cam, mode: transcode, video: {encoder: auto}}]
  - id: lane-b
    sensors: [{id: cam, source: b.mp4}]
    streams: [{name: main, sensor: cam}]
scenes: [{id: lane, cameras: [lane-a, lane-b]}]
"""


def test_a_plan_names_what_auto_resolves_to_and_warns_of_failed_encoders() -> None:
    stack = _stack(PLAN)
    with detector(FakeFfmpeg(failing=("hevc_videotoolbox",))):
        notes = encoder_notes(stack)
    assert notes == {
        "encoders": [
            {"camera": "desk", "stream": "main", "encoder": "h264_videotoolbox"},
            # A scene's clock renders in software when it can.
            {"camera": "lane-a", "stream": "main", "encoder": "libx264"},
        ],
        "warnings": [
            {
                "camera": "desk",
                "stream": "sub",
                "code": "encoder_unusable",
                "message": "encoder hevc_videotoolbox failed its test on this engine",
            }
        ],
    }


def test_a_plan_warns_when_a_clock_has_no_usable_encoder_for_auto() -> None:
    stack = _stack(PLAN)
    with detector(FakeFfmpeg(("h264_videotoolbox",))):
        assert {"camera": "lane-a", "stream": "main", "encoder": "h264_videotoolbox"} in (
            encoder_notes(stack)["encoders"]
        )
    with detector(FakeFfmpeg(())):
        notes = encoder_notes(stack)
    assert notes["encoders"] == [{"camera": "desk", "stream": "main", "encoder": "libx264"}]
    assert notes["warnings"][-1] == {
        "camera": "lane-a",
        "stream": "main",
        "code": "encoder_unavailable",
        "message": "no usable h264 encoder in this ffmpeg (tried libx264, h264_videotoolbox)",
    }


UNSET_PLAN = """
version: 2
cameras:
  - id: desk
    sensors: [{id: cam, source: desk.mp4}]
    streams:
      - {name: main, sensor: cam}
      - {name: sub, sensor: cam, mode: transcode, video: {resolution: 640x360}}
      - {name: bare, sensor: cam, mode: transcode}
  - id: fog
    sensors: [{id: cam, source: fog.mp4, simulation: {mode: noise}}]
    streams: [{name: main, sensor: cam}]
"""


def test_a_plan_names_what_an_unset_encoder_runs_only_without_the_software_one() -> None:
    stack = _stack(UNSET_PLAN)
    with detector(FakeFfmpeg()) as made:
        assert encoder_notes(stack) == {"encoders": [], "warnings": []}
        assert made.known() is None
    with detector(FakeFfmpeg(LGPL)):
        # Also the streams that encode with no `video` block: transcoded, or with effects.
        assert encoder_notes(stack)["encoders"] == [
            {"camera": "desk", "stream": "sub", "encoder": "h264_videotoolbox"},
            {"camera": "desk", "stream": "bare", "encoder": "h264_videotoolbox"},
            {"camera": "fog", "stream": "main", "encoder": "h264_videotoolbox"},
        ]


def test_doctor_runs_detection_again(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr("shutil.which", lambda tool: f"/usr/bin/{tool}")
    fake = FakeFfmpeg()
    with detector(fake) as made:
        made.detection()
        report = diagnostics.doctor("ffmpeg", "ffprobe", None)
    assert len(fake.tested) == 8
    assert report["encoders"]["auto"] == {"h264": "h264_videotoolbox", "h265": "hevc_videotoolbox"}


def test_doctor_without_ffmpeg_reports_no_encoders(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr("shutil.which", lambda tool: None)
    fake = FakeFfmpeg()
    with detector(fake):
        report = diagnostics.doctor("ffmpeg", "ffprobe", None)
    assert report["encoders"] is None
    assert fake.tested == []


# ---------------------------------------------------------------------------
# API
# ---------------------------------------------------------------------------


def test_api_lists_the_encoders_and_the_doctor_tests_them_again(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    pytest.importorskip("fastapi")
    from test_control_v2_writes import ENABLED, _client, _owner

    monkeypatch.setattr("shutil.which", lambda tool: f"/usr/bin/{tool}")
    fake = FakeFfmpeg(failing=("libx265",))
    with detector(fake):
        owner = _owner(tmp_path, monkeypatch, ENABLED)
        with _client(owner) as client:
            assert "encoders" in client.get("status").json()["capabilities"]
            listed = client.get("encoders")
            assert listed.status_code == 200, listed.json()
            assert listed.json()["auto"] == {
                "h264": "h264_videotoolbox",
                "h265": "hevc_videotoolbox",
            }
            assert {e["name"]: e["usable"] for e in listed.json()["encoders"]}["libx265"] is False
            # Kept: a second listing runs no test encode.
            client.get("encoders")
            assert len(fake.tested) == 4
            report = client.post("diagnostics/doctor").json()
            assert report["encoders"] == listed.json()
            assert len(fake.tested) == 8
            # A stream that is not running reports no encoder.
            camera = client.get("cameras/front").json()["camera"]
            stream = camera["state"]["streams"][0]
            assert stream["encoder"] is None


def test_a_running_transcoded_stream_reports_its_encoder(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The camera document's stream state names the encoder, `auto` resolved (#127)."""
    pytest.importorskip("fastapi")
    from test_control_v2_writes import _client, _owner
    from vcam.mediamtx import ServerInstance
    from vcam.models import StreamMode
    from vcam.supervisor import CameraRuntime, ManagedProcess

    text = (
        "version: 2\n"
        "control: {enabled: true, port: 0}\n"
        "cameras:\n"
        "  - id: front\n"
        "    sensors: [{id: cam, source: front.mp4}]\n"
        "    streams:\n"
        "      - {name: main, sensor: cam, mode: transcode, video: {encoder: auto}}\n"
        "      - {name: sub, sensor: cam, mode: copy}\n"
    )
    monkeypatch.setattr("shutil.which", lambda tool: f"/usr/bin/{tool}")
    with detector(FakeFfmpeg()) as made:
        owner = _owner(tmp_path, monkeypatch, text)
        supervisor = owner.supervisor
        cameras = supervisor.stack.cameras
        instance = ServerInstance(rtsp_port=8554, api_port=9997, rtp_port=8000, cameras=cameras)
        for camera in cameras:
            transcode = camera.name.endswith("main")
            supervisor.runtimes.append(
                CameraRuntime(
                    camera=camera,
                    instance=instance,
                    mode=StreamMode.TRANSCODE if transcode else StreamMode.COPY,
                    info=None,
                    read_url="rtsp://127.0.0.1:8554/" + camera.name,
                    read_url_with_credentials="rtsp://127.0.0.1:8554/" + camera.name,
                    process=ManagedProcess(camera.name, ["true"], "publisher"),
                )
            )
        supervisor.engine_state = "running"

        def reported() -> dict[str, str | None]:
            owner.tick(supervisor)
            with _client(owner) as client:
                streams = client.get("cameras/front").json()["camera"]["state"]["streams"]
            return {s["name"]: s["encoder"] for s in streams}

        # The monitor thread never runs detection itself: `auto` waits for a kept result.
        assert reported() == {"main": None, "sub": None}
        assert made.known() is None
        made.detection()
        assert reported() == {"main": "h264_videotoolbox", "sub": None}
        health = {c["name"]: c["encoder"] for c in supervisor.health_snapshot()["cameras"]}
        assert health == {"front/main": "h264_videotoolbox", "front/sub": None}


def test_client_and_cli_report_the_engines_encoders(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    pytest.importorskip("fastapi")
    from test_control_client_v2 import V2, _serve

    monkeypatch.setattr("shutil.which", lambda tool: f"/usr/bin/{tool}")
    with detector(FakeFfmpeg(failing=("hevc_videotoolbox",))):
        for engine in _serve(tmp_path, monkeypatch, V2):
            client = engine.client()
            client.require("encoders")
            assert client.encoders()["auto"] == {"h264": "h264_videotoolbox", "h265": "libx265"}
            assert client.doctor()["encoders"]["auto"]["h265"] == "libx265"
            result = engine.cli("doctor")
            assert "OK   encoder h264_videotoolbox (hardware)" in result.output
            assert "encoder hevc_videotoolbox (hardware): not usable" in result.output
            assert "encoder auto: h264 → h264_videotoolbox, h265 → libx265" in result.output
