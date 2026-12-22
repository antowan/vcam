"""Transcoded streams and effects on a clock play from a cached render (phase 4)."""

from __future__ import annotations

import shutil
import subprocess
from fractions import Fraction
from pathlib import Path
from typing import Any

import pytest

from vcam import encoders
from vcam import render as render_module
from vcam.control_v2 import CAPABILITIES
from vcam.model_v2 import StackV2, to_v1
from vcam.models import CameraSpec, CameraStack, VideoCodec
from vcam.reconcile import AdmissionFailed, plan_changes, preflight
from vcam.render import clock_input, needs_render, render, render_recipe
from vcam.synchronized import SourceRejected, admit_source, compatible_sources

needs_media = pytest.mark.skipif(
    shutil.which("ffmpeg") is None, reason="rendering needs the ffmpeg binary"
)


@pytest.fixture(autouse=True)
def _render_cache(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    cache = tmp_path / "cache"
    monkeypatch.setenv("VCAM_CACHE_DIR", str(cache))
    return cache / "renders"


def _generate(path: Path, rate: str, frames: int, encode: str) -> bool:
    """Write a test pattern clip with ffmpeg; False if this ffmpeg cannot."""
    pytest.importorskip("av")
    pattern = f"testsrc2=size=320x240:rate={rate}"
    command = ["ffmpeg", "-v", "error", "-y", "-f", "lavfi", "-i", pattern]
    command += ["-frames:v", str(frames), *encode.split(), str(path)]
    return subprocess.run(command, check=False).returncode == 0


def _clip(path: Path, frames: int = 50) -> Path:
    encode = "-c:v libx264 -g 25 -bf 2 -x264-params open-gop=0:scenecut=0 -pix_fmt yuv420p"
    assert _generate(path, "25", frames, encode)
    return path


def _stream(source: Path, name: str = "gate/low", **fields: object) -> CameraSpec:
    return CameraSpec.model_validate(
        {"name": name, "source": str(source), "sync_group": "gate", **fields}
    )


def _gate(source: Path, low: dict[str, object], **sensor: object) -> CameraStack:
    stack = StackV2.model_validate(
        {
            "version": 2,
            "cameras": [
                {
                    "id": "gate",
                    "sensors": [{"id": "cam", "source": str(source), **sensor}],
                    "streams": [
                        {"name": "main", "sensor": "cam", "path": "gate"},
                        {"name": "low", "sensor": "cam", **low},
                        {"name": "copy", "sensor": "cam", "source": str(source)},
                    ],
                }
            ],
        }
    )
    return to_v1(stack)


def test_capability_is_advertised() -> None:
    assert "sync-transcode" in CAPABILITIES


def test_streams_render_only_when_they_transcode_or_have_effects(tmp_path: Path) -> None:
    source = tmp_path / "clip.mp4"
    assert not needs_render(_stream(source))
    assert needs_render(_stream(source, mode="transcode"))
    assert needs_render(_stream(source, video={"bitrate": "800k"}))
    assert needs_render(_stream(source, simulation={"mode": "blackout"}))
    assert needs_render(_stream(source, simulation={"filters": "hflip"}))
    assert clock_input(_stream(source)) == source


def test_recipe_keeps_every_frame_and_closes_gops() -> None:
    camera = _stream(Path("clip.mp4"), video={"resolution": "640x360", "bitrate": "800k"})
    recipe = render_recipe(camera, Fraction(25))
    filters = recipe[recipe.index("-vf") + 1]
    assert filters == "scale=640:360,settb=1/25,setpts=N"
    assert recipe[recipe.index("-fps_mode") + 1 : recipe.index("-r") + 2] == ["cfr", "-r", "25/1"]
    assert recipe[recipe.index("-g") + 1] == "50"  # two seconds at 25 fps
    assert recipe[recipe.index("-bf") + 1] == "0"
    assert "+cgop" in recipe and "-b:v" in recipe
    degraded = _stream(Path("clip.mp4"), simulation={"mode": "degraded"})
    recipe = render_recipe(degraded, Fraction(30000, 1001))
    assert "settb=1001/30000,setpts=N" in recipe[recipe.index("-vf") + 1]
    assert recipe[recipe.index("-g") + 1] == "299"  # the longest admissible GOP
    assert recipe[recipe.index("-b:v") + 1] == "150k"


@needs_media
def test_render_keeps_rate_and_frame_count_and_is_cached(
    tmp_path: Path, _render_cache: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    source = _clip(tmp_path / "clip.mp4")
    camera = _stream(
        source,
        mode="transcode",
        video={"resolution": "160x120", "bitrate": "300k"},
        simulation={"mode": "noise"},
    )
    rendered = render(camera)
    assert rendered.parent == _render_cache
    original, clip = admit_source(source), admit_source(rendered)
    assert (clip.rate, clip.frames) == (original.rate, original.frames)
    assert clip.points[0] == 0
    compatible_sources([original, clip])

    # A second render of the same recipe and source reuses the file.
    def refuse(*_: object, **__: object) -> None:
        raise AssertionError("rendered again")

    monkeypatch.setattr(render_module.subprocess, "run", refuse)
    assert render(camera) == rendered
    other = _stream(source, video={"resolution": "160x120", "bitrate": "200k"})
    with pytest.raises(AssertionError, match="rendered again"):
        render(other)


@needs_media
def test_fractional_rate_and_hevc_sources_render(tmp_path: Path) -> None:
    source = tmp_path / "hevc.mp4"
    if not _generate(source, "30000/1001", 45, "-c:v libx265 -x265-params log-level=error"):
        pytest.skip("ffmpeg has no libx265")
    clip = admit_source(render(_stream(source, mode="transcode")))
    assert (clip.rate, clip.frames) == (Fraction(30000, 1001), 45)


@needs_media
@pytest.mark.parametrize(
    "video",
    [{"encoder": "auto", "bitrate": "500k"}, {"bitrate": "500k"}],
    ids=["auto", "unset"],
)
def test_a_render_with_a_hardware_encoder_keeps_the_frame_lock(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, video: dict[str, str]
) -> None:
    """An ffmpeg without libx264 renders with its hardware encoder, and admission accepts it.

    With no encoder too: it resolves as ``auto`` when ffmpeg lacks the software one.
    """

    def without_x264(argv: list[str], **kwargs: Any) -> Any:
        result = subprocess.run(argv, **kwargs)
        if "-encoders" in argv:
            lines = [line for line in result.stdout.splitlines() if " libx264 " not in line]
            result.stdout = "\n".join(lines)
        return result

    detector = encoders.Detector("ffmpeg", run=without_x264)
    hardware = detector.detection().on_clock(VideoCodec.H264)
    if hardware is None:
        pytest.skip("no usable hardware H.264 encoder on this host")
    monkeypatch.setattr(encoders, "_detector", detector)
    source = _clip(tmp_path / "clip.mp4", frames=75)
    camera = _stream(source, mode="transcode", video=video)
    assert hardware in render_recipe(camera, Fraction(25))
    original, clip = admit_source(source), admit_source(render(camera))
    assert (clip.rate, clip.frames) == (original.rate, original.frames)
    assert clip.points[0] == 0
    compatible_sources([original, clip])


@needs_media
def test_a_failed_render_is_rejected(tmp_path: Path, _render_cache: Path) -> None:
    source = _clip(tmp_path / "clip.mp4", frames=10)
    with pytest.raises(SourceRejected) as caught:
        render(_stream(source, simulation={"filters": "nosuchfilter=1"}))
    assert caught.value.code == "render_failed"
    assert "nosuchfilter" not in caught.value.reason
    assert not list(_render_cache.glob(".render-*"))


@needs_media
def test_admission_renders_and_checks_the_clock(tmp_path: Path) -> None:
    source = _clip(tmp_path / "clip.mp4")
    empty = CameraStack()
    good = _gate(source, {"video": {"resolution": "160x120"}}, simulation={"mode": "blackout"})
    admission = preflight(good, plan_changes(empty, good), "ffprobe")
    # Every stream renders with the sensor's blackout; main and copy read the
    # same file with the same recipe, so they share one render.
    clips = list(admission.synchronized.values())
    assert len(clips) == 2
    assert {(c.rate, c.frames) for c in clips} == {(Fraction(25), 50)}

    # A filter that drops frames breaks the frame lock; a broken one fails
    # to render, on its own stream only.
    def low_filter(filters: str) -> CameraStack:
        stack = _gate(source, {"mode": "transcode"})
        cameras = [
            c.model_copy(
                update={"simulation": c.simulation.model_copy(update={"filters": filters})}
            )
            if c.name == "gate/low"
            else c
            for c in stack.cameras
        ]
        return stack.model_copy(update={"cameras": cameras})

    for filters, code in (
        ("select='lt(n,40)'", "frame_count_mismatch"),
        ("nope=1", "render_failed"),
    ):
        stack = low_filter(filters)
        with pytest.raises(AdmissionFailed) as caught:
            preflight(stack, plan_changes(empty, stack), "ffprobe")
        assert [(r.code, r.camera) for r in caught.value.rejections] == [(code, (8554, "gate/low"))]


@needs_media
def test_api_renders_clock_streams_and_reports_render_failures(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from test_control_v2_writes import _applied, _client, _owner

    _clip(tmp_path / "clip.mp4")
    owner = _owner(
        tmp_path,
        monkeypatch,
        "version: 2\n"
        "control: {enabled: true, port: 0}\n"
        "cameras:\n"
        "  - {id: gate, sensors: [{id: cam, source: clip.mp4}],"
        " streams: [{name: main, sensor: cam}]}\n",
    )
    sub = {"name": "sub", "sensor": "cam", "mode": "transcode", "video": {"resolution": "160x120"}}
    # A pre-encoded rendition gives the camera two file sources, so a clock.
    rendition = {"name": "hd", "sensor": "cam", "source": str(tmp_path / "clip.mp4")}
    gate = {
        "sensors": [{"id": "cam", "source": str(tmp_path / "clip.mp4")}],
        "streams": [{"name": "main", "sensor": "cam"}, rendition, sub],
    }
    with _client(owner) as client:
        assert "sync-transcode" in client.get("status").json()["capabilities"]
        _applied(owner, client, client.put("cameras/gate", json=gate))
        streams = client.get("cameras/gate").json()["camera"]["streams"]
        assert [s["mode"] for s in streams] == ["auto", "auto", "transcode"]
        assert owner.supervisor.stack.cameras[-1].sync_group == "gate"

        broken = {**gate, "sensors": [{**gate["sensors"][0], "simulation": {"filters": "nope=1"}}]}
        refused = client.put("cameras/gate", json=broken, params={"allow_disruption": "true"})
        assert refused.status_code == 422, refused.json()
        error = refused.json()["error"]
        assert error["code"] == "admission_failed"
        reasons = error["details"]["reasons"]
        assert {r["code"] for r in reasons} == {"render_failed"}
        assert "nope" not in str(reasons)
