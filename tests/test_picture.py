"""Picture effects: ready in ffmpeg's graph, and switched while it runs."""

from __future__ import annotations

import io
import os
import re
import sys
import time
from collections.abc import Callable, Iterator
from pathlib import Path
from types import SimpleNamespace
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
    SimulationMode,
    SimulationSpec,
    StreamMode,
    VideoCodec,
    VideoSettings,
)
from vcam.picture import PictureEffect, PictureSwitch, StreamEffects, effect_filters
from vcam.probe import MediaInfo
from vcam.processes import (
    DevicePublisher,
    FilePublisher,
    LivePublisher,
    ManagedProcess,
    SourceCheck,
)
from vcam.simulation import SimulationScheduler
from vcam.supervisor import Supervisor, SupervisorError
from vcam.synchronized import SyncGroup, SyncMember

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


def publish(take: Callable[[str], bool], *times: float) -> None:
    """ffmpeg says how far the stream is."""
    for seconds in times:
        take(f"out_time_us={seconds * 1e6:.0f}")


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
    publish(take, 1.96, 1.96)
    assert not picture.publishing, "one frame, and the decoder holds the next ones"
    publish(take, 2)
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


@pytest.mark.parametrize(
    ("effect", "on", "off"),
    [
        (BLACK, ["drawbox@black1 enable 1"], ["drawbox@black1 enable 0"]),
        (NOISE, ["noise@noise1 enable 1"], ["noise@noise1 enable 0"]),
        (DEGRADE, ["pixelize@degrade1 enable 1"], ["pixelize@degrade1 enable 0"]),
        (
            FREEZE,
            ["limiter@input1 max 0", "lagfun@freeze1 decay 1"],
            ["limiter@input1 max 65535", "lagfun@freeze1 decay 0"],
        ),
    ],
)
def test_each_effect_has_its_commands(
    pipe: Pipe, effect: PictureEffect, on: list[str], off: list[str]
) -> None:
    picture = switch(effect)
    publish(picture.attach(pipe.stdin), 1, 2)
    for turn, commands in ((True, on), (False, off)):
        picture.switch("gate/sub", effect, turn)
        assert [f"{name} {value}" for name, _, value in pipe.lines()] == commands
        # Each goes to a filter of the graph.
        graph = ",".join(effect_filters({effect}, 1))
        assert all(command.split()[0] + "=" in graph for command in commands)


def test_an_effect_keeps_its_length_when_the_source_stalls(
    pipe: Pipe, monkeypatch: pytest.MonkeyPatch
) -> None:
    clock = [100.0]
    monkeypatch.setattr("vcam.picture.time.monotonic", lambda: clock[0])
    picture = switch(BLACK)
    take = picture.attach(pipe.stdin)

    def change(on: bool) -> float:
        picture.switch("gate/sub", BLACK, on)
        [(_, at, _)] = pipe.lines()
        return at

    publish(take, 4.9, 5)
    for _ in range(10):  # ffmpeg goes on saying where it is
        clock[0] += 0.1
        publish(take, 5)
    start = change(True)
    clock[0] += 2
    publish(take, 5)
    assert change(False) == pytest.approx(start + 2)

    # It goes on where it was, 3 s late: what is queued keeps its length.
    clock[0] += 0.1
    publish(take, 5.1)
    assert change(True) == pytest.approx(start + 2.3, abs=0.21)
    # Once all that is over, the lateness is known.
    clock[0] += 6
    publish(take, 11.1)
    assert change(False) == pytest.approx(11.1 + 0.9)
    # Or it catches up at once, as a live source does.
    publish(take, 14.2)
    assert change(True) == pytest.approx(14.2 + 1.1)


def test_an_ffmpeg_that_comes_back_gets_the_effects_that_are_on(pipe: Pipe) -> None:
    picture = switch(NOISE, BLACK)
    assert picture.switch("gate/sub", NOISE, True) is None, "nothing runs yet"
    old = picture.attach(pipe.stdin)
    assert pipe.lines() == [], "it does not publish yet"
    publish(old, 0.04, 0.14)
    assert [(name, value) for name, _, value in pipe.lines()] == [("noise@noise1", "enable 1")]
    publish(old, 0.24)
    assert pipe.lines() == [], "once is enough"

    new = Pipe()
    take = picture.attach(new.stdin)
    assert pipe.stdin.closed
    publish(old, 9, 10)  # what the reader of the old one still had
    assert not picture.publishing
    assert picture.switch("gate/sub", NOISE, False) is None
    publish(take, 0.04, 0.14)
    assert new.lines() == [], "it was turned off meanwhile"
    new.close()
    assert picture.switch("gate/sub", BLACK, True) is None, "ffmpeg went away"


def test_a_stuck_ffmpeg_does_not_hold_the_engine(pipe: Pipe) -> None:
    picture = switch(BLACK)
    publish(picture.attach(pipe.stdin), 1, 2)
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
print("out_time_us=1100000", flush=True)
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
    assert list(process.tail) == ["out_time_us=1000000", "out_time_us=1100000", "a warning"]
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
    assert supervisor.not_ready() == {}


def test_the_files_of_a_run_start_again_together(
    engine: tuple[Supervisor, list[str]], monkeypatch: pytest.MonkeyPatch
) -> None:
    supervisor, restarted = engine
    up = {"sensor lobby", "gate/main"}
    monkeypatch.setattr(ManagedProcess, "running", property(lambda self: self.name in up))
    monkeypatch.setattr(ManagedProcess, "stop", lambda self: restarted.append(f"-{self.name}"))
    keys = tuple((8554, runtime.camera.name) for runtime in supervisor.runtimes)

    def rewind(**effects: set[PictureEffect]) -> None:
        restarted.clear()
        wanted = {(8554, name.replace("_", "/")): frozenset(e) for name, e in effects.items()}
        result = supervisor._execute(ReadyCommand(wanted, streams=keys[:3]))
        assert isinstance(result, StepResult) and result.errors == []

    rewind()
    assert restarted == ["-sensor lobby", "-gate/main", "lobby/main", "gate/main"]
    assert supervisor.not_ready() == {}
    up.remove("gate/main")
    assert supervisor.not_ready() == {"gate/main": ""}
    rewind()
    assert restarted == ["-sensor lobby", "lobby/main"], "one that failed is retried elsewhere"
    rewind(gate_main={BLACK})
    assert restarted == ["-sensor lobby", "-gate/main", "lobby/main", "gate/main"]

    # A `flaky` camera begins its cycle again, down or not; one that is stopped stays so.
    lobby, gate = supervisor.runtimes[0], supervisor.runtimes[2]
    assert isinstance(lobby.process, ManagedProcess) and isinstance(gate.process, ManagedProcess)
    up.clear()
    lobby.process.suspended, gate.process.held = True, True
    flaky = SimulationSpec(mode=SimulationMode.FLAKY, interval=30, duration=5)
    lobby.scheduler = SimulationScheduler(lobby, flaky, now=0.0)
    lobby.scheduler.state = "event"
    rewind()
    assert restarted == ["-sensor lobby", "lobby/main"]
    assert (lobby.process.suspended, lobby.scheduler.state) == (False, "up")
    assert lobby.scheduler._next_event > time.monotonic() + 25


def test_the_clocks_and_captures_of_a_run_start_again_once(
    engine: tuple[Supervisor, list[str]], monkeypatch: pytest.MonkeyPatch
) -> None:
    supervisor, _ = engine
    done: list[object] = []

    def member(name: str, epoch: int, held: bool = False) -> SyncMember:
        found = next((group for group in supervisor.sync_groups if group.name == name), None)
        if found is None:
            found = SyncGroup.__new__(SyncGroup)
            found.name, found.epoch_ns, found.held = name, epoch, held
            supervisor.sync_groups.append(found)
        process = SyncMember.__new__(SyncMember)
        process.group = found
        return process

    clocks = [member("yard", 5), member("yard", 5), member("hall", 5, True), member("down", 0)]
    for runtime, process in zip(supervisor.runtimes, clocks, strict=False):
        runtime.process = process
    keys = tuple((8554, runtime.camera.name) for runtime in supervisor.runtimes[:4])
    scene = SimpleNamespace(replay=SimpleNamespace(port=8600, name="site/a", sync_group="yard"))
    alone = SimpleNamespace(replay=SimpleNamespace(port=8600, name="shop/a", sync_group=None))
    supervisor.replays = [scene, alone]  # type: ignore[list-item]

    def capture(key: object, action: str) -> dict[str, str]:
        done.append((action, key))
        return {"state": "running"}

    def clock(name: str, action: str) -> None:
        done.append((action, name))
        raise SupervisorError("publisher barrier timed out")

    monkeypatch.setattr(supervisor, "_capture_action", capture)
    monkeypatch.setattr(supervisor, "_clock_action", clock)
    captures = ((8600, "site/a"), (8600, "shop/a"))
    result = supervisor._execute(ReadyCommand({}, streams=keys, captures=captures))
    assert isinstance(result, StepResult)
    assert done == [("restart", (8600, "shop/a")), ("restart", "yard")]
    assert result.errors == ["publisher barrier timed out"]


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
    assert supervisor.not_ready() == {}, "nobody waits for what was stopped on purpose"
    gate.held = False
    gate.tail.extend(
        ["a", "[AVFilterGraph] No such filter: 'pixelize'", "Error", "Conversion failed"]
    )
    said = "[AVFilterGraph] No such filter: 'pixelize'; Error; Conversion failed"
    assert supervisor.not_ready() == {"gate/main": said}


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
    publish(lobby.picture.attach(pipe.stdin), 1, 2)
    assert supervisor.not_ready() == {"gate/main": "", "live/main": ""}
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
    live._check = SourceCheck()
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


def test_streams_that_do_not_start_again_are_tried_again(
    engine: tuple[Supervisor, list[str]], monkeypatch: pytest.MonkeyPatch
) -> None:
    supervisor, restarted = engine
    ready(supervisor, gate_main={BLACK}, live_main={BLACK})
    restarted.clear()
    works, act = [False], supervisor._camera_action

    def fails(key: tuple[int, str], action: str) -> None:
        act(key, action)
        if key[1] == "gate/main" and not works[0]:
            raise SupervisorError("gate/main failed to start")

    monkeypatch.setattr(supervisor, "_camera_action", fails)
    for _ in range(2):
        assert ready(supervisor).errors == ["gate/main failed to start"]
    works[0] = True
    assert ready(supervisor).errors == ready(supervisor).errors == []
    assert restarted == ["gate/main", "live/main", "gate/main", "gate/main"]


def test_a_stream_that_came_back_by_itself_is_left_alone(
    engine: tuple[Supervisor, list[str]], monkeypatch: pytest.MonkeyPatch
) -> None:
    supervisor, restarted = engine
    act = supervisor._camera_action

    def fails(key: tuple[int, str], action: str) -> None:
        act(key, action)
        raise SupervisorError("it failed to start")

    monkeypatch.setattr(supervisor, "_camera_action", fails)
    gate, lobby = (8554, "gate/main"), (8554, "lobby/main")
    ready(supervisor, gate_main={BLACK})
    supervisor._execute(PictureCommand((gate,), BLACK, True))
    monkeypatch.setattr(supervisor, "_camera_action", act)
    # The monitor starts it a moment later, with the effect that is on.
    monkeypatch.setattr(ManagedProcess, "running", property(lambda self: self.name == "gate/main"))
    restarted.clear()
    supervisor._execute(PictureCommand((lobby,), BLACK, True, {lobby: frozenset({BLACK})}))
    assert restarted == ["lobby/main"]
    assert supervisor.effects[gate].on == {BLACK}


def test_an_effect_makes_a_stream_with_a_new_path_ready(
    engine: tuple[Supervisor, list[str]],
) -> None:
    supervisor, restarted = engine
    ready(supervisor, gate_main={BLACK}, live_main={BLACK})
    restarted.clear()
    gate, live, lobby = ((8554, name) for name in ("gate/main", "live/main", "lobby/main"))
    black = frozenset({BLACK})
    supervisor._execute(PictureCommand((gate,), BLACK, True, {gate: black}))
    assert restarted == []
    supervisor._execute(PictureCommand((lobby,), BLACK, True, {lobby: black}))
    assert restarted == ["lobby/main"], "the others are not touched"
    assert [supervisor.effects[key].on for key in (gate, live, lobby)] == [{BLACK}, set(), {BLACK}]


def test_a_switch_knows_the_part_of_the_file_that_is_skipped(
    engine: tuple[Supervisor, list[str]], video_file: Path
) -> None:
    supervisor, _ = engine
    ready(supervisor, gate_main={BLACK})
    late = supervisor._picture_switch([camera(video_file, "gate/main", start_offset=7)])
    assert late is not None and late._start_offset == 7


def test_the_noise_of_a_device_gets_the_bitrate_it_needs(
    engine: tuple[Supervisor, list[str]],
) -> None:
    supervisor, _ = engine
    desk = supervisor.runtimes[4].process
    assert isinstance(desk, DevicePublisher)
    desk.opened = Opened(
        Device(id="test-pattern", name="Test", locator="testsrc2"),
        SensorFormat(resolution="640x480", fps=30),
        ["-f", "lavfi", "-i", "testsrc2"],
    )
    for effect, bitrate in ((BLACK, "800k"), (NOISE, "4M")):
        ready(supervisor, desk_main={effect})
        command = desk._command()
        assert command[command.index("-b:v") + 1] == bitrate


def test_settings_that_a_copy_ignores_stay_ignored(video_file: Path) -> None:
    gate = camera(video_file, video={"gop": 600, "bitrate": "1M"})
    info = MediaInfo(path=video_file, codec="h264", fps=25.0)
    video = encoded_for(gate, info, {NOISE}).video
    assert (video.gop, video.bitrate) == (50, "4M")
