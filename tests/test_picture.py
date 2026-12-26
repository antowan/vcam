"""Picture effects: ready in ffmpeg's graph, and switched while it runs."""

from __future__ import annotations

import io
import os
import re
import sys
import threading
import time
from collections.abc import Callable, Iterator
from pathlib import Path
from typing import IO

import pytest

from vcam.commands import PictureCommand, ReadyCommand, StepResult
from vcam.devices import Device, Opened
from vcam.ffmpeg import build_sensor_command, encoded_for
from vcam.mediamtx import ServerInstance
from vcam.models import (
    CameraSpec,
    CameraStack,
    SensorFormat,
    StreamMode,
    VideoCodec,
    VideoSettings,
)
from vcam.picture import PictureEffect, PictureSwitch, StreamEffects, effect_filters
from vcam.probe import MediaInfo
from vcam.processes import DevicePublisher, FilePublisher, LivePublisher, ManagedProcess
from vcam.supervisor import Supervisor

BLACK, NOISE, FREEZE, DEGRADE = (PictureEffect(n) for n in ("black", "noise", "freeze", "degrade"))
URL = "rtsp://127.0.0.1:8554/"


# -- the graph -------------------------------------------------------------------------


def test_every_effect_is_in_the_graph_and_off() -> None:
    assert effect_filters((), 0) == []
    first, *filters = effect_filters(set(PictureEffect), 3, 1080)
    assert first == "format=yuv420p"
    assert [text.partition("=")[0] for text in filters] == [
        "noise@noise3",
        "pixelize@degrade3",
        "limiter@input3",
        "drawbox@black3",
    ]
    assert "w=36:h=36:enable=0" in filters[1]
    assert filters[2] == "limiter@input3=max=65535,lagfun@freeze3=decay=0"
    assert all("enable=0" in filters[index] for index in (0, 1, 3))
    # Only what a run asks for: each one costs, even off.
    assert effect_filters({BLACK}, 0) == [
        "format=yuv420p",
        "drawbox@black0=color=black:t=fill:enable=0",
    ]
    assert "w=8:h=8" in effect_filters({DEGRADE}, 0, 120)[1]


def camera(source: Path, name: str = "gate/main", **values: object) -> CameraSpec:
    return CameraSpec.model_validate({"name": name, "source": str(source), **values})


def test_a_copy_is_encoded_as_its_source_is(video_file: Path) -> None:
    gate = camera(video_file)
    info = MediaInfo(path=video_file, codec="hevc", height=720, fps=30.0, bitrate=2_500_000)
    assert encoded_for(gate, info, ()) is gate
    encoded = encoded_for(gate, info, {FREEZE})
    assert encoded.mode is StreamMode.TRANSCODE
    assert encoded.video == VideoSettings(
        codec=VideoCodec.H265, encoder="auto", bitrate="2500k", gop=60
    )
    # At a low bitrate, the encoder would smooth the noise away.
    assert encoded_for(gate, info, {NOISE}).video.bitrate == "4000k"
    unknown = encoded_for(gate, None, {FREEZE}).video
    # Left to itself, a hardware encoder sends several times what a camera does.
    assert (unknown.codec, unknown.bitrate, unknown.gop) == (VideoCodec.H264, "2M", 50)
    live = MediaInfo(path="rtsp://10.0.0.1/a", codec="h264", height=1080)
    assert encoded_for(gate, live, {FREEZE}).video.bitrate == "4M"
    assert encoded_for(gate, None, {NOISE}).video.bitrate == "4M"


def test_a_stream_that_is_encoded_keeps_its_own_settings(video_file: Path) -> None:
    video = {"codec": "h265", "bitrate": "800k", "gop": 10, "resolution": "640x360"}
    gate = camera(video_file, mode="transcode", video=video)
    assert encoded_for(gate, None, {NOISE}).video == gate.video
    slow = camera(video_file, mode="transcode", video={"fps": 5})
    assert encoded_for(slow, None, {BLACK}).video.gop == 10


def test_only_the_streams_of_a_sensor_that_need_it_are_encoded(
    video_file: Path, h264_info: MediaInfo
) -> None:
    main = camera(video_file, "lobby/main", sensor="lobby")
    small = {"mode": "transcode", "video": {"resolution": "640x360"}}
    sub = camera(video_file, "lobby/sub", sensor="lobby", **small)
    outputs = [(main, URL + "main"), (sub, URL + "sub")]

    plain = build_sensor_command(outputs, info=h264_info)
    assert "-nostdin" in plain and "-progress" not in plain
    assert build_sensor_command(outputs, info=h264_info, effects={}) == plain

    on_sub = build_sensor_command(outputs, info=h264_info, effects={1: {DEGRADE}})
    graph = on_sub[on_sub.index("-filter_complex") + 1]
    assert "scale=640:360,format=yuv420p,pixelize@degrade1=w=12:h=12" in graph
    assert on_sub[on_sub.index("0:v:0") + 1 :][:2] == ["-c:v", "copy"], "main is still a copy"
    # ffmpeg listens, and says how far it is.
    assert "-nostdin" not in on_sub
    assert on_sub[on_sub.index("-progress") + 1] == "pipe:1"

    both = build_sensor_command(outputs, info=h264_info, effects={0: {BLACK}, 1: {BLACK}})
    graph = both[both.index("-filter_complex") + 1]
    assert "drawbox@black0" in graph and "drawbox@black1" in graph
    assert "copy" not in both


def test_a_copy_keeps_the_times_and_the_orientation_of_its_frames(
    video_file: Path, h264_info: MediaInfo
) -> None:
    main = camera(video_file, "lobby/main", sensor="lobby")
    twin = camera(video_file, "lobby/twin", sensor="lobby")
    small = {"mode": "transcode", "video": {"resolution": "640x360"}}
    sub = camera(video_file, "lobby/sub", sensor="lobby", **small)

    def kept(*cameras: CameraSpec, effects: dict[int, set[PictureEffect]]) -> tuple[bool, int]:
        outputs = [(item, URL + item.name) for item in cameras]
        command = build_sensor_command(outputs, info=h264_info, effects=effects)
        return "-noautorotate" in command[: command.index("-i")], command.count("-fps_mode")

    assert kept(main, effects={0: {BLACK}}) == (True, 1)
    assert kept(main, twin, effects={0: {BLACK}}) == (True, 1)
    assert kept(main, effects={}) == kept(main, twin, effects={}) == (False, 0)
    # What is encoded outside a run too stays as it is then.
    assert kept(sub, effects={0: {BLACK}}) == (False, 0)
    assert kept(main, sub, effects={0: {BLACK}, 1: {BLACK}}) == (False, 1)


# -- the switch ------------------------------------------------------------------------


class Pipe:
    """ffmpeg's standard input, and what was written on it."""

    def __init__(self) -> None:
        read, write = os.pipe()
        self.stdin: IO[bytes] = os.fdopen(write, "wb")
        self._out = os.fdopen(read, "rb", buffering=0)

    def lines(self) -> list[tuple[str, float, str]]:
        """Each command: its filter, its stream time, and what it sets."""
        os.set_blocking(self._out.fileno(), False)
        found = []
        for line in (self._out.read() or b"").decode().splitlines():
            match = re.fullmatch(r"C(\S+) (\S+) (.+)", line)
            assert match is not None, line
            found.append((match[1], float(match[2]), match[3]))
        return found

    def close(self) -> None:
        self._out.close()


@pytest.fixture
def pipe() -> Iterator[Pipe]:
    made = Pipe()
    yield made
    made.close()


def switch(*effects: PictureEffect, start_offset: float = 0.0) -> PictureSwitch:
    streams = {"gate/sub": StreamEffects(frozenset(effects))}
    return PictureSwitch(["gate/main", "gate/sub"], streams, start_offset)


def test_a_switch_takes_the_progress_and_leaves_the_rest() -> None:
    take = switch(BLACK).attach(None)
    for line in (
        "frame=50",
        "fps=25.00",
        "stream_0_0_q=28.0",
        "bitrate= 310.4kbits/s",
        "total_size=N/A",
        "out_time_us=N/A",
        "out_time=00:00:02.000000",
        "speed=   1x",
        "progress=continue",
        "Enter command: <target>|all <time>|-1 <command>[ <argument>]",
    ):
        assert take(line), line
    for line in ("[rtsp @ 0x1] Connection refused", "frame=1 is late", "x=1", ""):
        assert not take(line), line


def test_an_effect_changes_at_one_stream_time(pipe: Pipe) -> None:
    picture = switch(FREEZE, BLACK, start_offset=6)
    take = picture.attach(pipe.stdin)
    assert picture.ready == {1: {FREEZE, BLACK}}
    assert picture.ready_on("gate/main") == frozenset()
    assert not picture.publishing
    take("out_time_us=2000000")
    assert picture.publishing
    now = time.monotonic()
    at = picture.switch("gate/sub", FREEZE, True)
    (blank, first, black), (hold, second, last) = pipe.lines()
    assert (blank, black, hold, last) == ("limiter@input1", "max 0", "lagfun@freeze1", "decay 1")
    # One frame gets both, or the picture would fade; the filters also saw the skipped head.
    assert first == second
    assert at is not None and first - 8 == pytest.approx(at - now, abs=0.2)
    assert 0.5 < at - now < 2

    # ffmpeg reads one command at a time: the next ones wait for their turn.
    later = [picture.switch("gate/sub", FREEZE, False), picture.switch("gate/sub", BLACK, True)]
    assert at < later[0] < later[1]  # type: ignore[operator]
    commands = pipe.lines()
    assert [(name, value) for name, _, value in commands] == [
        ("limiter@input1", "max 65535"),
        ("lagfun@freeze1", "decay 0"),
        ("drawbox@black1", "enable 1"),
    ]


def test_an_ffmpeg_that_comes_back_gets_the_effects_that_are_on(pipe: Pipe) -> None:
    picture = switch(NOISE, BLACK)
    assert picture.switch("gate/sub", NOISE, True) is None, "nothing runs yet"
    old = picture.attach(pipe.stdin)
    assert pipe.lines() == [], "it does not publish yet"
    old("out_time_us=40000")
    assert [(name, value) for name, _, value in pipe.lines()] == [("noise@noise1", "enable 1")]
    old("out_time_us=140000")
    assert pipe.lines() == [], "once is enough"

    new = Pipe()
    take = picture.attach(new.stdin)
    assert pipe.stdin.closed
    old("out_time_us=9000000")  # what the reader of the old one still had
    assert not picture.publishing
    assert picture.switch("gate/sub", NOISE, False) is None
    take("out_time_us=40000")
    assert new.lines() == [], "it was turned off meanwhile"
    new.close()
    assert picture.switch("gate/sub", BLACK, True) is None, "ffmpeg went away"


def test_a_stuck_ffmpeg_does_not_hold_the_engine(pipe: Pipe) -> None:
    picture = switch(BLACK)
    picture.attach(pipe.stdin)("out_time_us=1000000")
    began = time.monotonic()
    for _ in range(4000):  # far more than a pipe holds
        picture.switch("gate/sub", BLACK, True)
    assert time.monotonic() - began < 5
    assert picture.switch("gate/sub", BLACK, False) is None


# -- the process -----------------------------------------------------------------------

#: An ffmpeg that publishes, and says which commands it got.
FAKE = """
import sys
print("out_time_us=1000000", flush=True)
print("a warning", flush=True)
for line in sys.stdin:
    print("got " + line.strip(), flush=True)
"""


def until(condition: Callable[[], object]) -> None:
    deadline = time.monotonic() + 10
    while not condition():
        assert time.monotonic() < deadline, "too long"
        time.sleep(0.02)


def test_a_process_with_effects_takes_commands() -> None:
    picture = switch(BLACK)
    process = ManagedProcess("gate", [sys.executable, "-c", FAKE], "publisher", picture=picture)
    assert process.start()
    try:
        until(lambda: picture.publishing)
        picture.switch("gate/sub", BLACK, True)
        until(lambda: len(process.tail) == 2)
        warning, got = process.tail  # the progress is not in the log
        assert warning == "a warning"
        assert re.fullmatch(r"got Cdrawbox@black1 [\d.]+ enable 1", got)
        assert process.process is not None
        stdin = process.process.stdin
    finally:
        process.stop()
    assert isinstance(stdin, io.BufferedWriter) and stdin.closed


def test_a_process_without_effects_has_no_input() -> None:
    process = ManagedProcess("gate", [sys.executable, "-c", FAKE], "publisher")
    assert process.start()
    until(lambda: not process.running)
    assert list(process.tail) == ["out_time_us=1000000", "a warning"]
    process.stop()


# -- the supervisor --------------------------------------------------------------------


@pytest.fixture
def engine(
    tmp_path: Path, video_file: Path, monkeypatch: pytest.MonkeyPatch
) -> tuple[Supervisor, list[str]]:
    """A sensor of two streams, a file, a live source and a device; what restarts is noted."""
    small = {"mode": "transcode", "video": {"resolution": "640x360"}}
    cameras = [
        camera(video_file, "lobby/main", sensor="lobby"),
        camera(video_file, "lobby/sub", sensor="lobby", **small),
        camera(video_file, "gate/main"),
        CameraSpec(name="live/main", source="rtsp://10.0.0.1/a"),
        CameraSpec(name="desk/main", source="device://test-pattern"),
    ]
    supervisor = Supervisor(CameraStack(cameras=cameras), None, work_dir=tmp_path, verify=False)
    monkeypatch.setattr("vcam.supervisor.try_probe", lambda *a, **k: None)
    instance = ServerInstance(rtsp_port=8554, api_port=9997)
    shared: dict[str, ManagedProcess] = {}
    supervisor.runtimes = [
        supervisor._build_runtime(item, instance, {}, None, shared) for item in cameras
    ]
    restarted: list[str] = []

    def act(key: tuple[int, str], action: str) -> None:
        assert action == "restart"
        restarted.append(key[1])

    monkeypatch.setattr(supervisor, "_camera_action", act)
    return supervisor, restarted


def ready(supervisor: Supervisor, **effects: set[PictureEffect]) -> StepResult:
    wanted = {(8554, name.replace("_", "/")): frozenset(e) for name, e in effects.items()}
    result = supervisor._execute(ReadyCommand(wanted))
    assert isinstance(result, StepResult)
    return result


def modes(supervisor: Supervisor) -> dict[str, str]:
    return {runtime.camera.name: runtime.mode.value for runtime in supervisor.runtimes}


def test_only_the_publishers_that_change_start_again(
    engine: tuple[Supervisor, list[str]],
) -> None:
    supervisor, restarted = engine
    before = modes(supervisor)
    assert before["lobby/main"] == before["gate/main"] == before["live/main"] == "copy"
    assert ready(supervisor, lobby_main={BLACK}, gate_main={FREEZE}).errors == []
    assert restarted == ["lobby/main", "gate/main"], "a sensor starts again once"
    assert modes(supervisor) == {**before, "lobby/main": "transcode", "gate/main": "transcode"}
    gate = supervisor.runtimes[2]
    assert isinstance(gate.process, FilePublisher)
    switched = gate.process.picture
    assert "lagfun@freeze0" in " ".join(gate.process._command())

    restarted.clear()
    ready(supervisor, gate_main={FREEZE}, live_main={NOISE}, desk_main={NOISE})
    assert restarted == ["lobby/main", "live/main", "desk/main"]
    assert gate.process.picture is switched, "it goes on with its ffmpeg"
    for runtime in supervisor.runtimes[3:]:
        assert isinstance(runtime.process, LivePublisher)
        assert runtime.process.picture is not None

    restarted.clear()
    ready(supervisor)
    assert restarted == ["gate/main", "live/main", "desk/main"]
    assert modes(supervisor) == before
    assert "-nostdin" in gate.process._command()
    assert supervisor.not_ready() == []


def test_live_and_device_publishers_have_the_effects_in_their_command(
    engine: tuple[Supervisor, list[str]], monkeypatch: pytest.MonkeyPatch
) -> None:
    supervisor, _ = engine
    ready(supervisor, live_main={BLACK}, desk_main={BLACK})
    live, desk = (runtime.process for runtime in supervisor.runtimes[3:])
    assert isinstance(live, LivePublisher) and isinstance(desk, DevicePublisher)
    live.info = MediaInfo(path="rtsp://10.0.0.1/a", codec="hevc")
    assert "drawbox@black0" in " ".join(live._command())
    desk.opened = Opened(
        Device(id="test-pattern", name="Test", locator="testsrc2"),
        SensorFormat(resolution="1280x720", fps=30),
        ["-f", "lavfi", "-i", "testsrc2"],
    )
    assert "drawbox@black0" in " ".join(desk._command())


def test_a_stopped_stream_takes_its_effects_as_it_starts(
    engine: tuple[Supervisor, list[str]],
) -> None:
    supervisor, restarted = engine
    gate, live = supervisor.runtimes[2].process, supervisor.runtimes[3].process
    assert isinstance(gate, ManagedProcess) and isinstance(live, ManagedProcess)
    gate.held = live.suspended = True
    ready(supervisor, gate_main={BLACK}, live_main={BLACK})
    assert restarted == []
    assert gate.picture is not None and live.picture is not None
    assert supervisor.not_ready() == [], "nobody waits for what was stopped on purpose"
    gate.held = False
    assert supervisor.not_ready() == ["gate/main"]


def test_an_effect_reaches_the_streams_it_can(
    engine: tuple[Supervisor, list[str]], monkeypatch: pytest.MonkeyPatch
) -> None:
    supervisor, _ = engine
    ready(supervisor, lobby_sub={BLACK}, gate_main={BLACK}, live_main={FREEZE})
    monkeypatch.setattr(ManagedProcess, "running", property(lambda self: self.name != "gate/main"))
    lobby, live = supervisor.runtimes[1].process, supervisor.runtimes[3].process
    assert isinstance(lobby, ManagedProcess) and isinstance(live, ManagedProcess)
    assert lobby.picture is not None
    pipe = Pipe()
    lobby.picture.attach(pipe.stdin)("out_time_us=1000000")
    assert supervisor.not_ready() == ["gate/main", "live/main"]
    names = ("lobby/sub", "gate/main", "live/main", "nowhere/main")
    streams = tuple((8554, name) for name in names)
    now = time.monotonic()
    result = supervisor._execute(PictureCommand(streams, BLACK, True))
    assert isinstance(result, StepResult)
    assert result.began > now + 0.5, "when the picture changes, not when it was asked"
    assert [name for name, _, _ in pipe.lines()] == ["drawbox@black1"]
    assert result.errors == [
        "'gate/main' on port 8554 is not publishing now",
        "'live/main' on port 8554 cannot get this effect now",
        "'nowhere/main' on port 8554 cannot get this effect now",
    ]
    off = supervisor._execute(PictureCommand(streams, BLACK, False))
    assert isinstance(off, StepResult) and off.errors == []
    assert [value for _, _, value in pipe.lines()] == ["enable 0"]
    pipe.close()


def test_a_stream_that_is_coming_back_gets_the_effect_as_it_does(
    engine: tuple[Supervisor, list[str]], monkeypatch: pytest.MonkeyPatch
) -> None:
    supervisor, _ = engine
    ready(supervisor, gate_main={BLACK}, live_main={BLACK})
    live = supervisor.runtimes[3].process
    assert isinstance(live, LivePublisher)
    streams = ((8554, "gate/main"), (8554, "live/main"))

    def errors() -> list[str]:
        result = supervisor._execute(PictureCommand(streams, BLACK, True))
        assert isinstance(result, StepResult)
        return result.errors

    monkeypatch.setattr(ManagedProcess, "running", property(lambda self: self is not live))
    live._source_thread = threading.Thread()
    assert errors() == [], "its source is looked at for the first time"
    assert supervisor.effects[streams[1]].on == {BLACK}
    live.source_failures = 1
    assert errors() == ["'live/main' on port 8554 is not publishing now"]


def test_an_effect_ends_on_a_stream_without_a_publisher(
    engine: tuple[Supervisor, list[str]],
) -> None:
    supervisor, _ = engine
    ready(supervisor, gate_main={BLACK})
    gate = supervisor.runtimes[2]
    stream = ((8554, "gate/main"),)
    supervisor._execute(PictureCommand(stream, BLACK, True))
    supervisor.runtimes.remove(gate)  # its camera is disabled by hand
    supervisor._execute(PictureCommand(stream, BLACK, False))
    assert supervisor.effects[stream[0]].on == set(), "or it would be black once enabled again"


def test_a_publisher_built_during_a_run_has_the_effects(
    engine: tuple[Supervisor, list[str]],
) -> None:
    supervisor, _ = engine
    ready(supervisor, gate_main={BLACK})
    gate = supervisor.runtimes[2]
    again = supervisor._build_runtime(gate.camera, gate.instance, {})
    assert isinstance(again.process, FilePublisher) and again.process.picture is not None
    assert "drawbox@black0" in " ".join(again.process._command())
    assert again.mode is StreamMode.TRANSCODE


def test_a_file_publisher_starts_with_the_effects_of_the_moment(video_file: Path) -> None:
    outputs = [(camera(video_file), URL + "gate/main")]
    file = FilePublisher(outputs, info=None, ffmpeg=sys.executable, log_level="warning", name="f")
    assert "-nostdin" in file.command
    streams = {"gate/main": StreamEffects(frozenset({BLACK}))}
    file.picture = PictureSwitch(["gate/main"], streams)
    assert file.start()
    file.stop()
    assert "drawbox@black0" in " ".join(file.command)
