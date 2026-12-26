"""Admission, configuration and application-path shared-clock playback tests."""

from __future__ import annotations

import dataclasses
import json
import os
import signal
import socket
import subprocess
import sys
import threading
import time
from fractions import Fraction
from itertools import pairwise
from multiprocessing.connection import Connection
from pathlib import Path

import pytest
from pydantic import ValidationError
from scripts.sync_prototype.proxy import Proxy

from vcam.config import load_stack, save_stack
from vcam.errors import SupervisorError
from vcam.models import CameraSpec, CameraStack, ServerSpec
from vcam.supervisor import ManagedProcess, Supervisor
from vcam.synchronized import SyncMember, admit_source, compatible_sources, has_idr


def sync_stack(path: Path) -> CameraStack:
    return CameraStack(
        cameras=[
            CameraSpec(name="a", source=path, sync_group="scene"),
            CameraSpec(name="b", source=path, sync_group="scene"),
        ]
    )


def _rtcp_scene_start_offsets(
    samples: list[tuple[int, float, int]],
    wire: list[dict],
    lead_frames: int,
    frame_offset: int = 0,
    minimum_reports: int = 2,
) -> list[float]:
    first_marker, first_pts, _ = samples[0]
    packets = [record for record in wire if record["kind"] == "rtp"]
    sender_reports = [record for record in wire if record["kind"] == "sr"]
    mapped_packets = []
    for packet in packets:
        frame_sample = min(samples, key=lambda sample: abs(sample[2] - packet["arrival_ns"]))
        if abs(frame_sample[2] - packet["arrival_ns"]) <= 20_000_000:
            frame = frame_offset + first_marker + round((frame_sample[1] - first_pts) * 30)
            mapped_packets.append((packet, frame))
    assert mapped_packets, "no RTP packets matched decoded frames"
    timestamp_modulo = 1 << 32
    offsets = []
    for sender_report in sender_reports:
        packet, frame = min(
            mapped_packets,
            key=lambda item: abs(
                (item[0]["timestamp"] - sender_report["timestamp"] + timestamp_modulo // 2)
                % timestamp_modulo
                - timestamp_modulo // 2
            ),
        )
        delta = (
            sender_report["timestamp"] - packet["timestamp"] + timestamp_modulo // 2
        ) % timestamp_modulo - timestamp_modulo // 2
        if frame >= 60:
            frame_position = frame + delta / 3000
            offsets.append(sender_report["ntp_unix"] - (frame_position + lead_frames) / 30)
    assert len(offsets) >= minimum_reports, "insufficient RTCP SR/RTP-to-frame evidence"
    return offsets


@pytest.mark.parametrize(
    "change",
    [
        {"video": {"codec": "h265"}},
        {"video": {"encoder": "hevc_nvenc"}},
        {"simulation": {"mode": "stutter"}},
        {"simulation": {"mode": "frozen"}},
        {"loop": False},
        {"realtime": False},
        {"start_offset": 1},
        {"transport": "udp"},
        {"audio": True},
        {"video": {"fps": 30}},
        {"simulation": {"mode": "flaky"}},
        {"sync_group": ""},
    ],
)
def test_sync_settings_reject_unsupported_behavior(change: dict) -> None:
    with pytest.raises(ValidationError):
        CameraSpec.model_validate(
            {"name": "a", "source": "video.mp4", "sync_group": "scene"} | change
        )


def test_groups_require_two_enabled_members_and_unambiguous_names() -> None:
    with pytest.raises(ValidationError, match="two enabled"):
        CameraStack(cameras=[CameraSpec(name="a", source="a.mp4", sync_group="scene")])
    with pytest.raises(ValidationError, match="unique across all ports"):
        CameraStack(
            cameras=[
                CameraSpec(name="a", source="a.mp4", sync_group="scene"),
                CameraSpec(name="b", source="b.mp4", sync_group="scene"),
                CameraSpec(name="a", source="a.mp4", port=8600),
            ]
        )


def test_sync_config_roundtrips_and_resolves_paths(tmp_path: Path) -> None:
    path = tmp_path / "cameras.yaml"
    save_stack(sync_stack(Path("clip.mp4")), path)
    stack = load_stack(path)
    assert [camera.sync_group for camera in stack.cameras] == ["scene", "scene"]
    assert all(camera.source == tmp_path / "clip.mp4" for camera in stack.cameras)


def test_idr_detection_does_not_trust_keyframe_flags() -> None:
    assert has_idr(b"\x00\x00\x00\x02\x65\x88")
    assert not has_idr(b"\x00\x00\x00\x02\x41\x88")
    for data in (b"\x00", b"\x00\x00\x00\x05\x65", b"\x00\x00\x00\x00"):
        with pytest.raises(ValueError):
            has_idr(data)


@pytest.fixture
def clip(tmp_path: Path) -> Path:
    pytest.importorskip("av")
    pytest.importorskip("numpy")
    from scripts.sync_prototype.media import generate_fixture

    path = tmp_path / "clip.mp4"
    generate_fixture(path, 0, 2)
    return path


def test_admission_preserves_real_packet_bytes_and_b_frame_timing(clip: Path) -> None:
    av = pytest.importorskip("av")
    source = admit_source(clip)
    assert source.rate == Fraction(30)
    assert source.frames == 120
    assert source.points == (0, 30, 60, 90)
    assert source.packets[0].dts == -2
    with av.open(str(clip)) as container:
        assert [packet.data for packet in source.packets] == [
            bytes(packet) for packet in container.demux(video=0) if packet.size
        ]


def test_admission_rejects_invalid_and_oversized_sources(clip: Path, monkeypatch) -> None:
    invalid = clip.with_name("invalid.mp4")
    invalid.write_bytes(b"not video")
    with pytest.raises(SupervisorError, match="Cannot synchronize") as unreadable:
        admit_source(invalid)
    assert unreadable.value.code == "unreadable_source"
    assert "invalid.mp4" not in unreadable.value.reason
    monkeypatch.setattr("vcam.synchronized.MAX_SOURCE_BYTES", 10)
    with pytest.raises(SupervisorError, match="64 MiB") as large:
        admit_source(clip)
    assert large.value.code == "source_too_large"


def test_group_rejects_different_rates_or_scene_lengths(clip: Path) -> None:
    from dataclasses import replace

    source = admit_source(clip)
    for incompatible, code in (
        (replace(source, rate=Fraction(25)), "fps_mismatch"),
        (replace(source, packets=source.packets[:-1]), "frame_count_mismatch"),
    ):
        with pytest.raises(SupervisorError, match="identical rate/frame count") as rejected:
            compatible_sources([source, incompatible])
        assert rejected.value.code == code


def test_admission_supports_nonprototype_scene_and_fractional_rate(tmp_path: Path) -> None:
    av = pytest.importorskip("av")
    path = tmp_path / "fractional.mp4"
    rate = Fraction(30000, 1001)
    with av.open(str(path), "w") as output:
        stream = output.add_stream("libx264", rate=rate)
        stream.width, stream.height = 64, 48
        stream.pix_fmt = "yuv420p"
        stream.options = {"x264-params": "keyint=15:min-keyint=15:scenecut=0:open-gop=0:bframes=0"}
        for index in range(45):
            frame = av.VideoFrame(64, 48, "yuv420p")
            for plane in frame.planes:
                plane.update(bytes([32 + index]) * plane.buffer_size)
            frame.pts, frame.time_base = index, 1 / rate
            for packet in stream.encode(frame):
                output.mux(packet)
        for packet in stream.encode():
            output.mux(packet)
    source = admit_source(path)
    assert source.rate == rate
    assert source.frames == 45
    assert source.points == (0, 15, 30)


def test_watchdog_allows_future_idr_and_enforces_restart_budget(clip: Path, monkeypatch) -> None:
    from vcam.synchronized import SyncGroup

    source = admit_source(clip)
    group = SyncGroup("scene", [("a", source, "rtsp://unused")], max_restarts=0)
    member = group.members[0]

    class FakeProcess:
        def is_alive(self) -> bool:
            return True

    member.process = FakeProcess()
    now_ns = time.monotonic_ns()
    member.started_ns = now_ns - 8_000_000_000
    member.deadline_ns = now_ns + 5_000_000_000
    member.tick(time.monotonic())
    assert not member.last_error
    member.deadline_ns = now_ns - 3_000_000_000

    def stop() -> None:
        member.process = None

    monkeypatch.setattr(member, "stop", stop)
    member.tick(time.monotonic())
    assert "watchdog" in member.last_error
    member.tick(time.monotonic() + 2)
    assert member.gave_up
    assert member.state == "failed"
    assert member.restarts == 0


def _suspend_control_receiver(commands: Connection, events: Connection) -> None:
    events.send("ready")
    os.kill(os.getpid(), signal.SIGSTOP)
    commands.recv()


@pytest.mark.skipif(not hasattr(signal, "SIGSTOP"), reason="requires POSIX process suspension")
def test_suspended_publisher_control_cannot_deadlock_stop(clip: Path) -> None:
    from vcam.synchronized import SyncGroup

    group = SyncGroup("scene", [("a", admit_source(clip), "rtsp://unused")], max_restarts=0)
    member = group.members[0]
    member.receiver, events = group.context.Pipe(duplex=False)
    commands, member.commands = group.context.Pipe(duplex=False)
    member.process = group.context.Process(
        target=_suspend_control_receiver, args=(commands, events)
    )
    member.process.start()
    commands.close()
    events.close()
    try:
        assert member.receiver.poll(5)
        assert member.receiver.recv() == "ready"
        time.sleep(0.05)
        began = time.monotonic()
        member.stop(timeout=0.1)
        assert time.monotonic() - began < 1
        assert member.process is None
        assert member.commands is None
        assert member.receiver is None
        assert member.last_exit_code in (-signal.SIGTERM, -signal.SIGKILL)
    finally:
        member.stop(timeout=0.1)


def test_supervisor_routes_grouped_and_independent_cameras(clip: Path, tmp_path: Path) -> None:
    stack = sync_stack(clip)
    stack.cameras.append(CameraSpec(name="independent", source=clip))
    supervisor = Supervisor(stack, Path("unused"), work_dir=tmp_path / "work", verify=False)
    supervisor.prepare()
    assert len(supervisor.sync_groups) == 1
    assert isinstance(supervisor.runtimes[0].process, SyncMember)
    assert isinstance(supervisor.runtimes[2].process, ManagedProcess)
    assert len(supervisor._all_processes()) == 2  # one server, one independent publisher
    health = supervisor.health_snapshot()
    assert health["sync_groups"][0]["frames"] == 120
    assert health["cameras"][0]["sync_group"] == "scene"
    supervisor.shutdown()


def test_supervisor_revalidates_mutated_settings(clip: Path, tmp_path: Path) -> None:
    stack = sync_stack(clip)
    stack.cameras[0].audio = True
    supervisor = Supervisor(stack, Path("unused"), work_dir=tmp_path / "work", verify=False)
    with pytest.raises(ValidationError, match="no audio"):
        supervisor.prepare()


def test_startup_waits_keep_active_groups_serviced(clip: Path, tmp_path: Path, monkeypatch) -> None:
    from vcam.supervisor import _wait_for_port
    from vcam.synchronized import SyncGroup

    source = admit_source(clip)
    active = SyncGroup("active", [("a", source, "rtsp://unused")], max_restarts=0)
    starting = SyncGroup("starting", [("b", source, "rtsp://unused")], max_restarts=0)
    active.epoch_ns = time.monotonic_ns()
    ticks = []
    monkeypatch.setattr(active, "tick", lambda now: ticks.append(now))
    monkeypatch.setattr(starting, "tick", lambda now: pytest.fail("released an unready group"))
    supervisor = Supervisor(sync_stack(clip), Path("unused"), work_dir=tmp_path / "work")
    supervisor.sync_groups = [active, starting]

    def unavailable(*args, **kwargs):
        raise OSError("not listening yet")

    monkeypatch.setattr("vcam.supervisor.socket.create_connection", unavailable)
    assert not _wait_for_port("127.0.0.1", 8554, 0.01, service=supervisor._tick_sync_groups)
    assert len(ticks) == 1
    ticks.clear()
    member = starting.members[0]
    monkeypatch.setattr(member, "start", lambda: None)
    monkeypatch.setattr(member, "release", lambda: None)
    monkeypatch.setattr(member, "drain", lambda: setattr(member, "ready", True))
    monkeypatch.setattr(SyncMember, "running", property(lambda self: True))
    starting.start(service=supervisor._tick_sync_groups)
    assert len(ticks) == 1
    assert starting.epoch_ns > active.epoch_ns


def test_the_clocks_of_a_run_start_together(clip: Path, tmp_path: Path, monkeypatch) -> None:
    from vcam.commands import ReadyCommand
    from vcam.synchronized import SyncGroup

    source = admit_source(clip)
    supervisor = Supervisor(sync_stack(clip), Path("unused"), work_dir=tmp_path / "work")
    supervisor.prepare()
    scene = supervisor.sync_groups[0]
    down = SyncGroup("down", [("c", source, "u")], max_restarts=0)
    held = SyncGroup("held", [("d", source, "u")], max_restarts=0)
    supervisor.sync_groups += [down, held]
    held.held = True
    runtime = supervisor.runtimes[0]
    for number, group in enumerate((down, held)):
        spec = runtime.camera.model_copy(update={"name": f"other{number}"})
        other = dataclasses.replace(runtime, camera=spec, process=group.members[0])
        supervisor.runtimes.append(other)
    started: list[str] = []
    broken = {"c"}
    monkeypatch.setattr(SyncMember, "start", lambda self: started.append(self.name))
    monkeypatch.setattr(SyncMember, "stop", lambda self: started.append(f"-{self.name}"))
    monkeypatch.setattr(SyncMember, "release", lambda self: None)
    monkeypatch.setattr(SyncMember, "drain", lambda self: setattr(self, "ready", True))
    monkeypatch.setattr(SyncMember, "tick", lambda self, now: None)
    monkeypatch.setattr(SyncMember, "running", property(lambda self: self.name not in broken))
    monkeypatch.setattr("vcam.supervisor._ready_paths", lambda url: {scene.members[0].name})
    names = [member.name for member in scene.members]
    keys = tuple((8554, runtime.camera.name) for runtime in supervisor.runtimes)

    result = supervisor._execute(ReadyCommand({}, streams=keys))
    assert result.errors == ["sync_group down: c failed startup: publisher exited"]
    assert started == [*(f"-{name}" for name in names), "-c", *names, "c", "-c"]
    assert scene.epoch_ns == round(result.began * 1e9) and down.epoch_ns == held.epoch_ns == 0
    assert supervisor.not_ready().keys() == {*names[1:], "other0"}

    # What did not come back is tried again as the run ends, and nothing else.
    started.clear()
    broken.clear()
    epoch = scene.epoch_ns
    assert supervisor._execute(ReadyCommand({})).errors == []
    assert started == ["-c", "c"] and down.epoch_ns > epoch == scene.epoch_ns
    started.clear()
    assert supervisor._execute(ReadyCommand({})).errors == [] and started == []


def test_clock_actions_restart_one_clock_and_hold_it(
    clip: Path, tmp_path: Path, monkeypatch
) -> None:
    from types import SimpleNamespace

    from vcam.control import _camera_state
    from vcam.synchronized import SyncGroup

    source = admit_source(clip)
    scene = SyncGroup("scene", [("a", source, "u"), ("b", source, "u")], max_restarts=1)
    other = SyncGroup("other", [("c", source, "u")], max_restarts=1)
    log: list[str] = []
    for member in (*scene.members, *other.members):

        def start(m: SyncMember = member) -> None:
            log.append(m.name)
            m.ready = True

        monkeypatch.setattr(member, "start", start)
        monkeypatch.setattr(member, "stop", lambda m=member: log.append(f"-{m.name}"))
        monkeypatch.setattr(member, "release", lambda: None)
        monkeypatch.setattr(member, "drain", lambda: None)
    monkeypatch.setattr(SyncMember, "running", property(lambda self: True))
    serviced: list[float] = []
    monkeypatch.setattr(other, "tick", serviced.append)
    supervisor = Supervisor(sync_stack(clip), Path("unused"), work_dir=tmp_path / "w", verify=False)
    supervisor.sync_groups = [scene, other]
    scene.epoch_ns, other.epoch_ns = 5, 7
    first = scene.members[0]
    first.gave_up, first.last_error, first.restarts = True, "boom", 3

    # A restart re-forms only this clock, on a new epoch, with a fresh budget.
    restarted = supervisor._clock_action("scene", "restart")
    assert log == ["-a", "-b", "a", "b"]
    assert restarted["state"] == "running" and restarted["epoch_ns"] > 5
    assert (first.gave_up, first.last_error, first.restart_origin) == (False, None, 3)
    assert other.epoch_ns == 7 and serviced  # kept running through the barrier
    log.clear()
    assert supervisor._clock_action("scene", "start")["state"] == "running"
    assert log == []  # already running

    # A stopped clock is held: not ticked, reported stopped, kept on engine start.
    stopped = supervisor._clock_action("scene", "stop")
    assert stopped == {"clock": "scene", "state": "stopped", "epoch_ns": None}
    assert supervisor.held_groups == {"scene"} and scene.held
    monkeypatch.setattr(scene, "tick", lambda now: pytest.fail("ticked a held clock"))
    supervisor._tick_sync_groups()
    assert _camera_state(SimpleNamespace(process=first), None) == "stopped"
    scene.held, other.epoch_ns = False, 0
    log.clear()
    assert supervisor._start_engine()
    assert scene.held and not scene.epoch_ns and log == ["c"]
    with pytest.raises(LookupError, match="nope"):
        supervisor._clock_action("nope", "stop")

    # Held clocks outlive changes that keep them, and go with the clock.
    supervisor.engine_state = "stopped"
    supervisor._apply(sync_stack(clip), full=False)
    assert supervisor.held_groups == {"scene"}
    supervisor._apply(CameraStack(cameras=[CameraSpec(name="x", source=clip)]), full=False)
    assert supervisor.held_groups == set()


def _fake_engine(tmp_path: Path, monkeypatch) -> tuple[list[str], list[tuple[str, str]], Path]:
    """Fake publishers and MediaMTX: returns the start/stop log, path calls and a binary.

    A member runs from its start until its stop; the watchdog never fires.
    """
    from vcam import supervisor as supervisor_module

    log: list[str] = []
    paths: list[tuple[str, str]] = []

    class Paths:
        def __init__(self, api_url: str, timeout: float = 3.0) -> None:
            pass

        def add_path(self, name: str) -> None:
            paths.append(("add", name))

        def delete_path(self, name: str) -> None:
            paths.append(("delete", name))

    def start(member: SyncMember) -> None:
        log.append(member.name)
        member.ready = True

    def stop(member: SyncMember, timeout: float = 1.0) -> None:
        log.append(f"-{member.name}")
        member.ready = False

    def managed_start(process: ManagedProcess) -> bool:
        if process.before_start is not None:
            process.before_start()
        log.append(process.name)
        return True

    monkeypatch.setattr(SyncMember, "start", start)
    monkeypatch.setattr(SyncMember, "stop", stop)
    monkeypatch.setattr(SyncMember, "release", lambda m: None)
    monkeypatch.setattr(SyncMember, "drain", lambda m: None)
    monkeypatch.setattr(SyncMember, "running", property(lambda self: self.ready))
    monkeypatch.setattr(SyncMember, "tick", lambda m, now: None)  # fakes make no progress
    monkeypatch.setattr(ManagedProcess, "start", managed_start)
    monkeypatch.setattr(ManagedProcess, "stop", lambda p, timeout=5.0: log.append(f"-{p.name}"))
    monkeypatch.setattr(supervisor_module, "MediaMTXClient", Paths)
    monkeypatch.setattr(supervisor_module, "_wait_for_port", lambda *a, **k: True)
    binary = tmp_path / "mediamtx"
    binary.write_text("#!/bin/sh\n")
    binary.chmod(0o755)
    return log, paths, binary


def test_scoped_apply_reforms_only_the_changed_clock(
    clip: Path, tmp_path: Path, monkeypatch
) -> None:
    from vcam.models import ReplaySpec
    from vcam.reconcile import plan_changes

    log, paths, binary = _fake_engine(tmp_path, monkeypatch)
    capture = tmp_path / "capture.pcap"
    capture.write_bytes(b"")
    other = tmp_path / "other.mp4"
    other.write_bytes(clip.read_bytes())

    def stack(scene: list[str], pair: Path | None = clip, speed: float = 1.0) -> CameraStack:
        cameras = [CameraSpec(name=n, source=clip, sync_group="scene") for n in scene]
        if pair is not None:
            cameras += [CameraSpec(name=n, source=pair, sync_group="pair") for n in ("c", "d")]
        cameras.append(CameraSpec(name="e", source=clip))
        replays = [ReplaySpec(name="r", source=capture, port=8700, speed=speed)]
        return CameraStack(cameras=cameras, replays=replays)

    supervisor = Supervisor(stack(["a", "b"]), binary, work_dir=tmp_path / "w", verify=False)
    supervisor.prepare()
    assert supervisor._start_engine()
    pair = next(g for g in supervisor.sync_groups if g.name == "pair")
    pair_epoch = pair.epoch_ns
    independent = supervisor.runtime_for((8554, "e"))
    replay = supervisor.replays[0]

    # Joining a scene re-forms that scene alone; it restarts a and b, so it
    # needs confirmation, and kept paths are not declared again.
    widened = stack(["a", "b", "f"])
    plan = plan_changes(supervisor.stack, widened)
    assert (plan.added, plan.reformed, plan.restarted) == (
        ((8554, "f"),),
        ("scene",),
        ((8554, "a"), (8554, "b")),
    )
    assert plan.disruptive_reasons == ("sync_group scene re-forms",) and not plan.full
    with pytest.raises(SupervisorError, match="confirmed apply"):
        supervisor._apply(widened, full=False)
    log.clear()
    assert supervisor._apply(widened, full=True)["mode"] == "granular"
    assert log == ["-a", "-b", "a", "b", "f"]
    assert paths == [("add", "f")]
    scene = next(g for g in supervisor.sync_groups if g.name == "scene")
    assert [m.name for m in scene.members] == ["a", "b", "f"] and scene.epoch_ns
    assert pair.epoch_ns == pair_epoch and pair in supervisor.sync_groups
    assert supervisor.runtime_for((8554, "e")) is independent
    assert supervisor.replays == [replay]

    # A held clock re-forms but stays stopped; a changed replay restarts alone.
    supervisor._clock_action("pair", "stop")
    log.clear()
    edited = stack(["a", "b", "f"], pair=other, speed=2.0)
    supervisor._apply(edited, full=False)
    assert log == ["-r", "r"]
    held = next(g for g in supervisor.sync_groups if g.name == "pair")
    assert held is not pair and held.held and not held.epoch_ns
    assert supervisor.replays[0] is not replay and supervisor.replays[0].replay.speed == 2.0

    # Dropping a clock removes its paths and forgets its hold; nothing else
    # restarts, and the held clock is not stopped twice.
    log.clear()
    paths.clear()
    supervisor._apply(stack(["a", "b", "f"], pair=None, speed=2.0), full=False)
    assert log == [] and paths == [("delete", "c"), ("delete", "d")]
    assert [g.name for g in supervisor.sync_groups] == ["scene"]
    assert supervisor.held_groups == set()

    # Server changes still restart the engine, and only with confirmation.
    moved = supervisor.stack.model_copy(
        update={"server": supervisor.stack.server.model_copy(update={"api_port": 9998})}
    )
    with pytest.raises(SupervisorError, match="full apply"):
        supervisor._apply(moved, full=False)
    assert supervisor._apply(moved, full=True)["mode"] == "full"
    supervisor._engine_stop()


def test_member_actions_leave_and_rejoin_the_running_epoch(
    clip: Path, tmp_path: Path, monkeypatch
) -> None:
    real_tick = SyncMember.tick
    log, _, binary = _fake_engine(tmp_path, monkeypatch)
    supervisor = Supervisor(sync_stack(clip), binary, work_dir=tmp_path / "w", verify=False)
    supervisor.prepare()
    assert supervisor._start_engine()
    scene = supervisor.sync_groups[0]
    epoch = scene.epoch_ns
    a, b = scene.members
    key = (8554, "a")

    # Stopping a member leaves the scene playing on its epoch; the watchdog
    # leaves the held member alone.
    log.clear()
    stopped = supervisor._camera_action(key, "stop")
    assert stopped["state"] == "stopped" and log == ["-a"]
    assert a.held and key in supervisor.held_keys and scene.epoch_ns == epoch
    real_tick(a, time.monotonic())
    assert log == ["-a"]

    # Starting it rejoins the same epoch as a new generation, which targets
    # the next IDR on the running timeline instead of frame 0.
    log.clear()
    generation = a.restarts
    supervisor._camera_action(key, "start")
    assert log == ["a"] and not a.held and key not in supervisor.held_keys
    assert a.restarts == generation + 1 == a.restart_origin and scene.epoch_ns == epoch
    log.clear()
    supervisor._camera_action(key, "start")
    assert log == []  # already playing

    # A held member stays stopped when its clock or the engine restarts.
    supervisor._camera_action(key, "stop")
    log.clear()
    supervisor._clock_action("scene", "restart")
    assert log == ["-a", "-b", "b"] and scene.epoch_ns != epoch
    supervisor._engine_action("restart")
    restarted = supervisor.sync_groups[0]
    assert restarted.members[0].held and not restarted.members[1].held
    assert supervisor._camera_state(supervisor.runtime_for(key)) == "stopped"

    # Starting a member of a stopped clock marks it to start with the clock.
    supervisor._clock_action("scene", "stop")
    log.clear()
    assert supervisor._camera_action(key, "start")["state"] == "stopped"
    assert log == [] and not restarted.members[0].held
    supervisor._clock_action("scene", "start")
    assert log == ["a", "b"]
    assert b is not restarted.members[1]
    supervisor._engine_stop()


def test_cli_override_rejects_invalid_sync_and_dry_run_describes_backend(tmp_path: Path) -> None:
    from typer.testing import CliRunner

    from vcam.cli import app

    path = tmp_path / "cameras.yaml"
    save_stack(sync_stack(Path("a.mp4")), path)
    runner = CliRunner()
    result = runner.invoke(app, ["run", "--config", str(path), "--audio", "--dry-run"])
    assert result.exit_code != 0
    assert "no audio" in result.output
    result = runner.invoke(app, ["run", "--config", str(path), "--dry-run"])
    assert result.exit_code == 0
    assert "synchronized H.264 copy publisher" in result.output
    assert "group=scene" in result.output


def _port() -> int:
    with socket.socket() as sock:
        sock.bind(("127.0.0.1", 0))
        return sock.getsockname()[1]


@pytest.mark.skipif(
    os.environ.get("VCAM_SYNC_INTEGRATION") != "1",
    reason="opt-in 44-second application-path test; requires local MediaMTX and ffmpeg",
)
@pytest.mark.parametrize("scenario", ["baseline", "exit", "stall"])
def test_vcam_run_synchronized_application_path(tmp_path: Path, scenario: str) -> None:
    av = pytest.importorskip("av")
    pytest.importorskip("numpy")
    from scripts.sync_prototype.media import generate_fixture, read_marker

    from vcam.binaries import resolve_binary

    binary = resolve_binary(allow_download=False)
    cameras = []
    for view in range(3):
        path = tmp_path / f"view{view}.mp4"
        generate_fixture(path, view, 0 if scenario == "baseline" else 2)
        cameras.append(CameraSpec(name=f"view{view}", source=path, sync_group="scene"))
    cameras.append(CameraSpec(name="independent", source=cameras[0].source))
    port = _port()
    api_port = _port()
    config = tmp_path / "cameras.yaml"
    health = tmp_path / "health.json"
    save_stack(
        CameraStack(
            server=ServerSpec(host="127.0.0.1", rtsp_port=port, api_port=api_port, rtp_port=22000),
            cameras=cameras,
        ),
        config,
    )
    observations: dict[str, list[tuple[int, float, int]]] = {}
    marker_latencies: dict[str, list[int]] = {}
    errors: list[str] = []
    reader_proxies: dict[str, Proxy] = {}
    stopping = threading.Event()
    reader_stops: dict[str, threading.Event] = {}
    readers: list[threading.Thread] = []

    def read(name: str, view: int, path: str) -> None:
        observations[name] = []
        marker_latencies[name] = []
        try:
            with av.open(
                f"rtsp://127.0.0.1:{reader_proxies[name].port}/{path}",
                options={"rtsp_transport": "tcp", "probesize": "32", "analyzeduration": "0"},
                timeout=(3.0, 2.0),
            ) as source:
                for frame in source.decode(video=0):
                    arrival = time.monotonic_ns()
                    if stopping.is_set() or reader_stops[name].is_set():
                        return
                    actual, marker = read_marker(frame)
                    marker_done = time.monotonic_ns()
                    assert actual == view
                    if frame.pts is not None:
                        marker_latencies[name].append(marker_done - arrival)
                        observations[name].append(
                            (marker, float(frame.pts * frame.time_base), arrival)
                        )
        except Exception as exc:
            if not stopping.is_set() and not (scenario != "baseline" and name == "main1"):
                errors.append(f"{name}: {exc}")

    def launch(name: str, view: int, path: str) -> None:
        reader_stops[name] = threading.Event()
        reader_proxies[name] = Proxy(port, inspect=True)
        thread = threading.Thread(target=read, args=(name, view, path), daemon=True)
        readers.append(thread)
        thread.start()

    with (tmp_path / "run.log").open("w") as log:
        process = subprocess.Popen(
            [
                sys.executable,
                "-m",
                "vcam",
                "run",
                "--config",
                str(config),
                "--mediamtx-binary",
                str(binary),
                "--health-file",
                str(health),
                "--max-restarts",
                "3",
            ],
            stdout=log,
            stderr=subprocess.STDOUT,
        )
        try:
            deadline = time.monotonic() + 20
            while not health.exists():
                assert process.poll() is None, (tmp_path / "run.log").read_text()
                assert time.monotonic() < deadline, "application startup timeout"
                time.sleep(0.02)
            initial = json.loads(health.read_text())
            epoch = initial["sync_groups"][0]["epoch_ns"]
            for view in range(3):
                launch(f"main{view}", view, f"view{view}")
            launch("independent", 0, "independent")
            late = reconnected = injected = False
            while time.monotonic_ns() < epoch + 44_000_000_000:
                elapsed = (time.monotonic_ns() - epoch) / 1_000_000_000
                assert process.poll() is None, (tmp_path / "run.log").read_text()
                if elapsed > 5 and not late:
                    launch("late", 0, "view0")
                    late = True
                if elapsed > 9 and not reconnected:
                    reader_stops["late"].set()
                    launch("reconnect", 0, "view0")
                    reconnected = True
                if scenario != "baseline" and elapsed > 12 and not injected:
                    snapshot = json.loads(health.read_text())
                    affected = next(c for c in snapshot["cameras"] if c["name"] == "view1")
                    os.kill(
                        affected["pid"], signal.SIGKILL if scenario == "exit" else signal.SIGSTOP
                    )
                    injected = True
                if scenario != "baseline" and injected and "recovered" not in observations:
                    snapshot = json.loads(health.read_text())
                    affected = next(c for c in snapshot["cameras"] if c["name"] == "view1")
                    if affected["generation"] == 1 and affected["state"] == "publishing":
                        launch("recovered", 1, "view1")
                time.sleep(0.02)
            snapshot = json.loads(health.read_text())
        finally:
            stopping.set()
            process.terminate()
            try:
                process.wait(10)
            except subprocess.TimeoutExpired:
                process.kill()
                process.wait(5)
            for thread in readers:
                thread.join(4)
            for proxy in reader_proxies.values():
                proxy.close()
        (tmp_path / "observations.json").write_text(
            json.dumps(
                {
                    "observations": observations,
                    "marker_latencies_ns": marker_latencies,
                    "wire": {name: proxy.records for name, proxy in reader_proxies.items()},
                    "epoch_ns": epoch,
                    "health": snapshot,
                    "errors": errors,
                }
            )
        )
        assert process.returncode == 0, (tmp_path / "run.log").read_text()
    assert not errors, errors
    assert all(not thread.is_alive() for thread in readers)
    assert len(observations["independent"]) > 600
    keyed = {}
    for name in ("main0", "main1", "main2") if scenario == "baseline" else ("main0", "main2"):
        samples = observations[name]
        assert len(samples) > 44 * 30 * 0.8
        assert sum(marker == 0 for marker, _, _ in samples) >= 10
        assert samples[-1][2] >= epoch + 43_500_000_000
        first_marker, first_pts, _ = samples[0]
        frames = {}
        for marker, pts, arrival in samples:
            frame = first_marker + round((pts - first_pts) * 30)
            assert frame % 120 == marker
            assert frame not in frames
            assert (
                -1 / 30
                <= (arrival - epoch) / 1e9
                - (frame + snapshot["sync_groups"][0]["lead_frames"]) / 30
                <= 0.5
            )
            frames[frame] = arrival
        assert all(after == before + 1 for before, after in pairwise(frames))
        keyed[name] = frames
    rtcp_medians = {}
    if scenario == "baseline" or "recovered" in observations:
        rtcp_scene_starts = {}
        diagnostic_readers = (
            [*keyed, "late", "reconnect"]
            if scenario == "baseline"
            else ["main0", "main2", "recovered", "reconnect"]
        )
        for name in diagnostic_readers:
            samples = observations[name]
            frame_offset = 0
            if name not in keyed:
                first_marker, _, first_arrival = samples[0]
                initial_frame = min(
                    (frame for frame in keyed["main0"] if frame % 120 == first_marker),
                    key=lambda frame: abs(keyed["main0"][frame] - first_arrival),
                )
                frame_offset = initial_frame - first_marker
            try:
                rtcp_scene_starts[name] = _rtcp_scene_start_offsets(
                    samples,
                    reader_proxies[name].records,
                    snapshot["sync_groups"][0]["lead_frames"],
                    frame_offset,
                    minimum_reports=1 if name not in keyed else 2,
                )
            except AssertionError as exc:
                raise AssertionError(f"{name}: {exc}; see observations.json") from exc
        rtcp_medians = {
            name: sorted(offsets)[len(offsets) // 2] for name, offsets in rtcp_scene_starts.items()
        }
        scene_start_spread = max(rtcp_medians.values()) - min(rtcp_medians.values())
        assert scene_start_spread <= 1 / 30, (
            f"RTCP SR-derived scene starts diverged: {rtcp_medians}; see observations.json"
        )
    else:
        scene_start_spread = None
    common = set.intersection(*(set(frames) for frames in keyed.values()))
    spreads = [
        (
            max(frames[index] for frames in keyed.values())
            - min(frames[index] for frames in keyed.values())
        )
        / 1e6
        for index in common
    ]
    assert len(common) > 1000
    assert max(spreads) <= 1000 / 30, "decoded receipt gate failed; see observations.json"
    acquisition = {}
    for name in ("late", "reconnect") + (("recovered",) if scenario != "baseline" else ()):
        samples = observations[name]
        assert len(samples) >= 30
        first_marker, first_pts, first_arrival = samples[0]
        reference = keyed["main0"]
        initial_frame = min(
            (index for index in reference if index % 120 == first_marker),
            key=lambda index: abs(reference[index] - first_arrival),
        )
        matches = []
        decoded_frames = []
        for marker, pts, arrival in samples:
            frame = initial_frame + round((pts - first_pts) * 30)
            assert frame % 120 == marker
            decoded_frames.append(frame)
            if frame in reference:
                arrivals = [
                    arrival,
                    *(values[frame] for values in keyed.values() if frame in values),
                ]
                matches.append((max(arrivals) - min(arrivals)) / 1e6)
        assert all(after == before + 1 for before, after in pairwise(decoded_frames))
        assert len(matches) >= 30
        assert max(matches) <= 1000 / 30
        assert samples[-1][2] >= epoch + (8_500_000_000 if name == "late" else 43_500_000_000)
        acquisition[name] = f"{len(matches)} matches/{max(matches):.6f} ms max spread"
    for camera in snapshot["cameras"]:
        if camera["name"] == "view1" and scenario != "baseline":
            assert camera["generation"] == 1
        else:
            assert camera["restarts"] == 0
        if camera["name"] != "independent":
            assert camera["gop_skips"] == 0
    rtcp_summary = (
        f"rtcp_scene_start_spread_ms={scene_start_spread * 1000:.6f}"
        if scene_start_spread is not None
        else "RTCP wire records captured for lifecycle diagnostics"
    )
    print(
        f"MEASURED application {scenario}: healthy_matches={len(common)} "
        f"healthy_max_spread_ms={max(spreads):.6f} 10+ wraps; independent camera active; "
        f"acquisition={acquisition}; marker_work_max_ms="
        f"{max(max(values) for values in marker_latencies.values()) / 1e6:.6f}; "
        f"{rtcp_summary}"
    )


def test_a_refused_apply_keeps_stopped_cameras_and_clocks(
    clip: Path, tmp_path: Path, monkeypatch
) -> None:
    _, _, binary = _fake_engine(tmp_path, monkeypatch)

    def stack(*scene: str, extra: bool = True) -> CameraStack:
        cameras = [CameraSpec(name=n, source=clip, sync_group="scene") for n in scene]
        if extra:
            cameras.append(CameraSpec(name="e", source=clip))
        return CameraStack(cameras=cameras)

    supervisor = Supervisor(stack("a", "b"), binary, work_dir=tmp_path / "w", verify=False)
    supervisor.prepare()
    assert supervisor._start_engine()
    supervisor._clock_action("scene", "stop")
    supervisor._camera_action((8554, "e"), "stop")
    # Dropping "e" while widening the scene needs a confirmed apply.
    with pytest.raises(SupervisorError, match="confirmed apply"):
        supervisor._apply(stack("a", "b", "c", extra=False), full=False)
    assert supervisor.held_keys == {(8554, "e")}
    assert supervisor.held_groups == {"scene"}
    supervisor._engine_action("restart")
    assert supervisor.runtime_for((8554, "e")).process.held
    assert all(g.held for g in supervisor.sync_groups)


def test_verifying_streams_does_not_wait_for_a_stopped_clock(
    clip: Path, tmp_path: Path, monkeypatch, caplog
) -> None:
    import logging

    from vcam import supervisor as supervisor_module

    _, _, binary = _fake_engine(tmp_path, monkeypatch)
    stack = CameraStack(
        cameras=[
            CameraSpec(name="a", source=clip, sync_group="scene"),
            CameraSpec(name="b", source=clip, sync_group="scene"),
        ]
    )
    supervisor = Supervisor(stack, binary, work_dir=tmp_path / "w", verify=False)
    supervisor.held_groups.add("scene")
    supervisor.prepare()
    assert supervisor._start_engine()
    monkeypatch.setattr(supervisor_module, "_ready_paths", lambda url: set())
    caplog.set_level(logging.WARNING, logger="vcam")
    # Members of a stopped clock are not waited for, so none is reported late.
    supervisor._verify_streams(timeout=0.5)
    assert not [r for r in caplog.records if "not publishing yet" in r.getMessage()]


def test_a_clock_that_cannot_add_a_member_leaves_nothing_behind(
    clip: Path, tmp_path: Path, monkeypatch
) -> None:
    from vcam import supervisor as supervisor_module
    from vcam.mediamtx import MediaMTXAPIError
    from vcam.supervisor import ApplyError

    _, _, binary = _fake_engine(tmp_path, monkeypatch)

    def stack(*scene: str, fps: int | None = None) -> CameraStack:
        cameras = [CameraSpec(name=n, source=clip, sync_group="scene") for n in scene]
        video = {"video": {"fps": fps}} if fps else {}
        cameras.append(CameraSpec.model_validate({"name": "e", "source": clip, **video}))
        return CameraStack(cameras=cameras)

    supervisor = Supervisor(stack("a", "b"), binary, work_dir=tmp_path / "w", verify=False)
    supervisor.prepare()
    assert supervisor._start_engine()

    client = supervisor_module.MediaMTXClient
    failures = iter([True])

    class Flaky(client):  # type: ignore[misc, valid-type]
        def add_path(self, name: str) -> None:
            if next(failures, False):
                raise MediaMTXAPIError("transient")
            super().add_path(name)

    monkeypatch.setattr(supervisor_module, "MediaMTXClient", Flaky)
    # Adding "c" fails: "a" and "b" are not left on a clock nobody tracks.
    with pytest.raises(ApplyError):
        supervisor._apply(stack("a", "b", "c"), full=True)
    assert supervisor.sync_groups == []
    assert [r.camera.name for r in supervisor.runtimes] == ["e"]

    # An unrelated edit repairs the scene instead of being refused for it.
    supervisor._apply(stack("a", "b", "c", fps=15), full=False)
    names = sorted(r.camera.name for r in supervisor.runtimes)
    assert names == ["a", "b", "c", "e"]
    (group,) = supervisor.sync_groups
    assert group.epoch_ns
    assert all(
        r.process.group is group for r in supervisor.runtimes if isinstance(r.process, SyncMember)
    )
