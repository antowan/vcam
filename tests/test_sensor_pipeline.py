"""One ffmpeg per shared sensor: command, model, plan and engine behaviour."""

from __future__ import annotations

from pathlib import Path

import pytest
import yaml
from pydantic import ValidationError

from test_synchronized import _fake_engine
from vcam.commands import ClockCommand
from vcam.config import parse_stack_text
from vcam.config_store import ConfigDocument
from vcam.control_v2 import impact
from vcam.errors import ConfigError
from vcam.ffmpeg import build_publish_command, build_sensor_command
from vcam.model_v2 import StackV2, to_v1
from vcam.models import (
    CameraSpec,
    CameraStack,
    SimulationMode,
    SimulationSpec,
    StreamMode,
    VideoSettings,
)
from vcam.probe import MediaInfo
from vcam.reconcile import plan_changes
from vcam.supervisor import LivePublisher, ManagedProcess, Supervisor

URL = "rtsp://127.0.0.1:8554/"


def _stream(source: Path | str, name: str, **fields: object) -> CameraSpec:
    return CameraSpec(name=f"cam/{name}", source=source, sensor="cam/s", **fields)  # type: ignore[arg-type]


def _transcode(resolution: str, bitrate: str) -> dict[str, object]:
    return {
        "mode": StreamMode.TRANSCODE,
        "video": VideoSettings(resolution=resolution, bitrate=bitrate, gop=25),
    }


def _v2(text: str) -> StackV2:
    return StackV2.model_validate(yaml.safe_load("version: 2\n" + text))


THREE = (
    "cameras:\n"
    "  - id: cam\n"
    "    sensors: [{id: s, source: a.mp4}]\n"
    "    streams:\n"
    "      - {name: main, sensor: s}\n"
    "      - {name: sub, sensor: s, mode: transcode, video: {resolution: 640x360}}\n"
    "      - {name: mobile, sensor: s, mode: transcode, video: {resolution: 320x180}}\n"
    "  - id: other\n"
    "    sensors: [{id: s, source: b.mp4}]\n"
    "    streams: [{name: main, sensor: s}]\n"
)


# -- command --------------------------------------------------------------------


def test_sensor_command_reads_once_and_splits_transcoded_streams(
    video_file: Path, h264_info: MediaInfo
) -> None:
    outputs = [
        (_stream(video_file, "main"), URL + "cam/main"),
        (_stream(video_file, "sub", **_transcode("640x360", "800k")), URL + "cam/sub"),
        (_stream(video_file, "mobile", **_transcode("320x180", "300k")), URL + "cam/mobile"),
    ]
    cmd = build_sensor_command(outputs, info=h264_info)

    assert cmd.count("-i") == 1 and cmd[cmd.index("-i") + 1] == str(video_file)
    assert cmd[cmd.index("-filter_complex") + 1] == (
        "[0:v]split=2[s1][s2];[s1]scale=640:360[v1];[s2]scale=320:180[v2]"
    )
    # Each output maps its own picture and ends at its own URL, in order.
    assert [cmd[i + 1] for i, arg in enumerate(cmd) if arg == "-map"] == ["0:v:0", "[v1]", "[v2]"]
    assert [arg for arg in cmd if arg.startswith(URL)] == [url for _, url in outputs]
    main = cmd[cmd.index("0:v:0") + 1 : cmd.index(URL + "cam/main")]
    assert main == ["-c:v", "copy", "-an", "-f", "rtsp", "-rtsp_transport", "tcp"]
    sub = cmd[cmd.index(URL + "cam/main") + 1 : cmd.index(URL + "cam/sub")]
    assert sub[sub.index("-b:v") + 1] == "800k" and sub[sub.index("-g") + 1] == "25"


def test_sensor_simulation_runs_once_before_the_split(video_file: Path) -> None:
    noise = SimulationSpec(mode=SimulationMode.NOISE, noise_level=20)
    outputs = [
        (_stream(video_file, "main", simulation=noise), URL + "cam/main"),
        (
            _stream(video_file, "sub", simulation=noise, **_transcode("640x360", "800k")),
            URL + "cam/sub",
        ),
    ]
    cmd = build_sensor_command(outputs)
    # The copy stream cannot carry the noise, so it is encoded from the shared graph too.
    assert cmd[cmd.index("-filter_complex") + 1] == (
        "[0:v]noise=alls=20:allf=t,split=2[s0][s1];[s0]null[v0];[s1]scale=640:360[v1]"
    )


def test_frozen_sensor_keeps_one_frame_per_second(video_file: Path) -> None:
    frozen = SimulationSpec(mode=SimulationMode.FROZEN)
    video = VideoSettings(resolution="640x360", fps=25)
    outputs = [
        (_stream(video_file, "main", simulation=frozen), URL + "cam/main"),
        (_stream(video_file, "sub", simulation=frozen, video=video), URL + "cam/sub"),
    ]
    graph = build_sensor_command(outputs)
    assert "[0:v]fps=1,split=2[s0][s1];[s0]null[v0];[s1]scale=640:360[v1]" in graph


def test_one_stream_or_audio_keeps_the_plain_command(video_file: Path) -> None:
    camera = _stream(video_file, "main", audio=True)
    assert build_sensor_command([(camera, URL + "a")]) == build_publish_command(camera, URL + "a")
    cmd = build_sensor_command([(camera, URL + "a"), (_stream(video_file, "b"), URL + "b")])
    assert cmd[cmd.index("0:v:0") + 3 : cmd.index("0:v:0") + 5] == ["-map", "0:a:0?"]
    assert cmd[cmd.index(URL + "a") + 1 :].count("-an") == 1


# -- model ----------------------------------------------------------------------


def test_to_v1_shares_a_sensor_outside_clocks_only() -> None:
    served = to_v1(_v2(THREE))
    assert {c.name: c.sensor for c in served.cameras} == {
        "cam/main": "cam/s",
        "cam/sub": "cam/s",
        "cam/mobile": "cam/s",
        "other/main": None,
    }
    # Live sensors share too: one upstream session for every rendition.
    live = to_v1(_v2(THREE.replace("source: a.mp4", "source: 'rtsp://10.0.0.1/s'")))
    assert {c.sensor for c in live.cameras if c.name.startswith("cam/")} == {"cam/s"}
    # A camera clock publishes from memory, one member per stream.
    clocked = to_v1(
        _v2(
            "cameras:\n"
            "  - id: cam\n"
            "    sensors: [{id: s, source: a.mp4}]\n"
            "    streams: [{name: main, sensor: s}, {name: sub, sensor: s, source: b.mp4}]\n"
        )
    )
    assert [(c.sync_group, c.sensor) for c in clocked.cameras] == [("cam", None), ("cam", None)]


def test_streams_of_a_sensor_must_agree_on_sensor_settings(video_file: Path) -> None:
    with pytest.raises(ValidationError, match="must agree on port"):
        CameraStack(cameras=[_stream(video_file, "a"), _stream(video_file, "b", loop=False)])
    with pytest.raises(ValidationError, match="cannot share a sensor"):
        _stream(video_file, "a", sync_group="g")
    stack = CameraStack(cameras=[_stream(video_file, "a"), _stream(video_file, "b", audio=True)])
    assert len(stack.cameras) == 2


def test_version_1_files_cannot_name_a_sensor(tmp_path: Path) -> None:
    text = (
        "cameras:\n"
        "  - {name: a, source: a.mp4, sensor: a/s}\n"
        "  - {name: b, source: a.mp4, sensor: a/s}\n"
    )
    with pytest.raises(ConfigError, match="not a version 1 camera setting"):
        parse_stack_text(text, tmp_path / "vcam.yaml")


def test_a_mapping_inside_a_key_is_invalid_yaml_not_a_crash() -> None:
    with pytest.raises(ConfigError, match="a key cannot contain a mapping"):
        ConfigDocument.parse("cameras:\n  - {{name: a, video: {{fps: 5}}}}\n")


# -- plan -----------------------------------------------------------------------


def test_editing_one_stream_restarts_its_sensor_without_disrupting() -> None:
    before = _v2(THREE)
    after = _v2(THREE.replace("resolution: 320x180", "resolution: 256x144"))
    plan = plan_changes(to_v1(before), to_v1(after))
    assert plan.updated == ((8554, "cam/mobile"),)
    assert plan.restarted == ((8554, "cam/main"), (8554, "cam/sub"))
    assert not plan.disruptive and not plan.reformed
    result = impact(before, after, plan, ports=(8554, 8554))
    assert {c["id"]: c["effect"] for c in result["cameras"]} == {
        "cam": "restart",
        "other": "none",
    }
    assert not result["disruptive"]


# -- engine ---------------------------------------------------------------------


def restarted_once(log: list[str]) -> bool:
    """The shared ffmpeg stopped (once per removed stream; stop is idempotent), then started."""
    return log[-1] == "sensor cam/s" and set(log[:-1]) == {"-sensor cam/s"}


def test_engine_runs_one_publisher_per_sensor(
    video_file: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    log, paths, binary = _fake_engine(tmp_path, monkeypatch)

    def stack(sub: str = "640x360", mobile: bool = True) -> CameraStack:
        cameras = [
            _stream(video_file, "main"),
            _stream(video_file, "sub", **_transcode(sub, "800k")),
        ]
        if mobile:
            cameras.append(_stream(video_file, "mobile", **_transcode("320x180", "300k")))
        cameras.append(CameraSpec(name="other", source=video_file))
        return CameraStack(cameras=cameras)

    supervisor = Supervisor(stack(), binary, work_dir=tmp_path / "w", verify=False)
    supervisor.prepare()
    assert supervisor._start_engine()
    assert log == ["mediamtx:8554", "sensor cam/s", "other"]
    shared = supervisor.runtime_for((8554, "cam/main"))
    assert shared is not None and isinstance(shared.process, ManagedProcess)
    assert supervisor.runtime_for((8554, "cam/mobile")).process is shared.process  # type: ignore[union-attr]
    assert shared.process.command.count("-i") == 1
    assert len(supervisor._all_processes()) == 3  # server, sensor, other
    other = supervisor.runtime_for((8554, "other"))

    # Editing one stream restarts the sensor's ffmpeg with every stream on it;
    # the other camera keeps playing and kept paths are not declared again.
    log.clear()
    supervisor._apply(stack(sub="800x450"), full=False)
    assert restarted_once(log)
    assert paths == []
    renewed = supervisor.runtime_for((8554, "cam/main"))
    assert renewed is not None and renewed.process is not shared.process
    assert "scale=800:450" in " ".join(renewed.process.command)  # type: ignore[union-attr]
    assert supervisor.runtime_for((8554, "other")) is other

    # Dropping a stream rebuilds the sensor without it and deletes its path.
    log.clear()
    supervisor._apply(stack(sub="800x450", mobile=False), full=False)
    assert restarted_once(log) and paths == [("delete", "cam/mobile")]
    assert supervisor.runtime_for((8554, "cam/mobile")) is None

    # Stopping one stream stops its sensor: both streams report stopped, and a
    # camera action over both streams acts on the shared ffmpeg once.
    log.clear()
    supervisor._camera_action((8554, "cam/sub"), "stop")
    assert log == ["-sensor cam/s"]
    assert {supervisor._camera_state(r) for r in supervisor.runtimes if r.camera.sensor} == {
        "stopped"
    }
    assert supervisor.held_keys == {(8554, "cam/main"), (8554, "cam/sub")}
    log.clear()
    result = supervisor._execute(ClockCommand((), "start", ((8554, "cam/main"), (8554, "cam/sub"))))
    assert log == ["sensor cam/s"] and not supervisor.held_keys
    assert [s["camera"]["name"] for s in result["streams"]] == ["cam/main", "cam/sub"]


def test_live_sensor_publishes_every_stream_from_one_session(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _, _, binary = _fake_engine(tmp_path, monkeypatch)
    source = "rtsp://10.0.0.1/s"
    stack = CameraStack(
        cameras=[_stream(source, "main"), _stream(source, "sub", **_transcode("640x360", "800k"))]
    )
    supervisor = Supervisor(stack, binary, work_dir=tmp_path / "w", verify=False)
    supervisor.prepare()
    (publisher,) = {id(r.process): r.process for r in supervisor.runtimes}.values()
    assert isinstance(publisher, LivePublisher) and publisher.name == "sensor cam/s"
    assert [camera.name for camera, _ in publisher.outputs] == ["cam/main", "cam/sub"]
