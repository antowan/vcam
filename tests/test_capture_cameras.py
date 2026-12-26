"""Capture cameras: a network capture as a sensor source (docs/capture-cameras.md)."""

from __future__ import annotations

import json
import logging
import os
import shlex
import shutil
import socket
import threading
import time
from pathlib import Path
from typing import Any

import pytest
from pydantic import ByteSize, ValidationError

from captures import SDP_TEXT, rtp_series, write_udp_capture
from test_rtsp_replay import RtspClient
from vcam import capture_server, replay_source
from vcam.capture_server import CaptureServer, read_json, spec_hash, write_json
from vcam.commands import ReadyCommand, StepResult
from vcam.control_v2 import V2Views, admission_reasons, impact
from vcam.model_v2 import StackV2, to_v1
from vcam.models import AuthSpec, CameraStack, ReplaySpec, ServerSpec, StreamMode
from vcam.reconcile import ChangePlan, Rejection, plan_changes
from vcam.rtsp_messages import RtspMessage
from vcam.rtsp_replay import Connection, Program, ReplayServer, Route
from vcam.supervisor import CaptureHost, CaptureProgram, ManagedProcess, Supervisor


def stack(*cameras: dict[str, Any], **extra: Any) -> StackV2:
    return StackV2.model_validate({"version": 2, "cameras": list(cameras), **extra})


def capture(camera_id: str = "lobby", *streams: dict[str, Any], **sensor: Any) -> dict[str, Any]:
    return {
        "id": camera_id,
        "sensors": [{"id": "cam", "source": f"/media/{camera_id}.pcap", **sensor}],
        "streams": list(streams) or [{"name": "main", "sensor": "cam"}],
    }


SUB = {"name": "sub", "sensor": "cam", "video": {"resolution": "640x360"}}


# -- schema --------------------------------------------------------------------


def test_the_source_decides_the_sensor_kind() -> None:
    doc = stack(
        capture("lobby"),
        {
            "id": "gate",
            "sensors": [{"id": "cam", "source": "/media/gate.mp4"}],
            "streams": [{"name": "main", "sensor": "cam"}],
        },
        {
            "id": "door",
            "sensors": [{"id": "cam", "source": "rtsp://10.0.0.5/live"}],
            "streams": [{"name": "main", "sensor": "cam"}],
        },
    )
    assert [camera.kind for camera in doc.cameras] == ["capture", "file", "live"]
    assert stack(capture("lobby", sdp="/media/x.sdp")).cameras[0].sensors[0].kind == "capture"
    pcapng = {"id": "cam", "source": "/media/a.PCAPNG"}
    assert stack({**capture(), "sensors": [pcapng]}).cameras[0].kind == "capture"


def test_capture_fields_are_for_captures_only() -> None:
    with pytest.raises(ValidationError, match="sdp, speed and track are for capture sources only"):
        stack(
            {
                "id": "gate",
                "sensors": [{"id": "cam", "source": "/media/gate.mp4", "speed": 2}],
                "streams": [{"name": "main", "sensor": "cam"}],
            }
        )


@pytest.mark.parametrize(
    ("field", "value"),
    [("loop", False), ("realtime", False), ("start_offset", 2.0), ("source_timeout", 9.0)],
)
def test_a_capture_always_loops_in_real_time(field: str, value: Any) -> None:
    with pytest.raises(ValidationError, match="always loops in real time"):
        stack(capture(**{field: value}))


def test_a_capture_sensor_accepts_the_defaults_a_client_reads_back() -> None:
    doc = stack(capture(loop=True, realtime=True, start_offset=0, source_timeout=5.0))
    assert doc.cameras[0].kind == "capture"


def test_a_capture_camera_cannot_mix_sensor_kinds() -> None:
    camera = capture()
    camera["sensors"].append({"id": "ir", "source": "/media/ir.mp4"})
    with pytest.raises(ValidationError, match="sensors must all be captures"):
        stack(camera)


def test_exact_and_derived_streams() -> None:
    doc = stack(capture("lobby", {"name": "main", "sensor": "cam"}, SUB), captures={"port": 8700})
    camera = doc.cameras[0]
    main, sub = camera.streams
    assert camera.is_exact(main) and not camera.is_exact(sub)
    assert camera.derived_streams() == [sub]
    assert doc.stream_port(camera, main) == 8700
    assert doc.stream_port(camera, sub) == 8554


def test_effects_make_every_stream_derived() -> None:
    doc = stack(capture("lobby", simulation={"mode": "noise"}))
    camera = doc.cameras[0]
    assert not camera.is_exact(camera.streams[0])
    assert doc.stream_port(camera, camera.streams[0]) == 8554


def test_only_an_exact_only_capture_may_change_speed() -> None:
    assert stack(capture("lobby", speed=2)).cameras[0].sensors[0].speed == 2
    with pytest.raises(ValidationError, match="need speed: 1"):
        stack(capture("lobby", {"name": "main", "sensor": "cam"}, SUB, speed=2))


def test_a_capture_sensor_has_one_exact_stream() -> None:
    with pytest.raises(ValidationError, match="more than one exact stream"):
        stack(
            capture("lobby", {"name": "main", "sensor": "cam"}, {"name": "copy", "sensor": "cam"})
        )


@pytest.mark.parametrize(
    ("stream", "message"),
    [
        ({"name": "main", "sensor": "cam", "source": "/media/b.pcap"}, "cannot set source"),
        (
            {"name": "main", "sensor": "cam", "mode": "copy", "video": {"resolution": "640x360"}},
            "copy is the exact capture",
        ),
        ({"name": "main", "sensor": "cam", "audio": True}, "cannot set audio or transport"),
        ({"name": "main", "sensor": "cam", "transport": "udp"}, "cannot set audio or transport"),
    ],
)
def test_stream_rules_of_capture_cameras(stream: dict[str, Any], message: str) -> None:
    with pytest.raises(ValidationError, match=message):
        stack(capture("lobby", stream))


def test_exact_streams_share_the_capture_port_by_path() -> None:
    doc = stack(capture("lobby"), capture("door"))
    assert {doc.stream_port(c, c.streams[0]) for c in doc.cameras} == {8600}
    with pytest.raises(ValidationError, match="duplicate stream path"):
        stack(
            capture("lobby", {"name": "main", "sensor": "cam", "path": "x/main"}),
            capture("door", {"name": "main", "sensor": "cam", "path": "x/main"}),
        )


def test_an_exact_path_may_repeat_a_path_on_the_camera_port() -> None:
    stack(
        capture("lobby", {"name": "main", "sensor": "cam", "path": "same"}),
        {
            "id": "gate",
            "sensors": [{"id": "cam", "source": "/media/gate.mp4"}],
            "streams": [{"name": "main", "sensor": "cam", "path": "same"}],
        },
    )


@pytest.mark.parametrize(
    ("extra", "taken"),
    [
        ({"captures": {"port": 8554}}, "camera .lobby."),
        ({"captures": {"port": 9997}}, "server.api_port"),
        ({"replays": [{"id": "r", "source": "/m/r.pcap", "port": 8600}]}, "replay 'r'"),
    ],
)
def test_the_capture_port_is_its_own(extra: dict[str, Any], taken: str) -> None:
    with pytest.raises(ValidationError, match=f"captures.port .* {taken}"):
        stack(capture(), **extra)


def test_the_capture_port_is_free_while_no_capture_camera_needs_it() -> None:
    stack(replays=[{"id": "r", "source": "/m/r.pcap", "port": 8600}])


def test_scenes_take_capture_cameras_with_exact_streams_only() -> None:
    stack(capture("lobby"), capture("door"), scenes=[{"id": "s", "cameras": ["lobby", "door"]}])
    with pytest.raises(ValidationError, match="re-encoded streams, which cannot join a scene"):
        stack(
            capture("lobby", {"name": "main", "sensor": "cam"}, SUB),
            capture("door"),
            scenes=[{"id": "s", "cameras": ["lobby", "door"]}],
        )
    with pytest.raises(ValidationError, match="must keep speed: 1"):
        stack(
            capture("lobby", speed=2),
            capture("door"),
            scenes=[{"id": "s", "cameras": ["lobby", "door"]}],
        )


# -- runtime stack ---------------------------------------------------------------


def test_to_v1_makes_one_program_per_sensor_and_one_relay_per_derived_stream() -> None:
    auth = {"username": "viewer", "password": "secret"}
    doc = stack(
        {
            **capture(
                "lobby",
                {"name": "main", "sensor": "cam"},
                SUB,
                {"name": "low", "sensor": "cam", "video": {"resolution": "320x180"}},
                speed=1,
            ),
            "auth": auth,
            "port": 8555,
        }
    )
    runtime = to_v1(doc)
    (program,) = runtime.replays
    assert program.capture and program.name == "lobby/cam"
    assert (program.port, program.path, program.internal) == (8600, "lobby/main", True)
    assert program.auth == AuthSpec(**auth)
    assert program.internal_path == "_vcam/lobby/cam"
    assert [c.name for c in runtime.cameras] == ["lobby/sub", "lobby/low"]
    for relay in runtime.cameras:
        assert relay.source == "rtsp://127.0.0.1:8600/_vcam/lobby/cam"
        assert relay.mode is StreamMode.TRANSCODE
        assert relay.port == 8555 and relay.auth == AuthSpec(**auth)
        # Two derived streams of one sensor share one ffmpeg reading the capture once.
        assert relay.sensor == "lobby/cam"


def test_an_exact_only_camera_needs_no_internal_path() -> None:
    (program,) = to_v1(stack(capture())).replays
    assert (program.path, program.internal) == ("lobby/main", False)
    assert to_v1(stack(capture())).cameras == []


def test_capture_programs_follow_their_scene() -> None:
    doc = stack(
        capture("lobby"), capture("door"), scenes=[{"id": "s", "cameras": ["lobby", "door"]}]
    )
    assert {r.sync_group for r in to_v1(doc).replays} == {"s"}


def test_programs_share_one_port_but_not_with_other_replays() -> None:
    program = {"source": "/m/a.pcap", "port": 8600, "capture": True}
    CameraStack(
        replays=[
            ReplaySpec(name="a/cam", path="a/main", **program),
            ReplaySpec(name="b/cam", path="b/main", **program),
        ]
    )
    with pytest.raises(ValidationError, match="claimed by"):
        CameraStack(
            replays=[
                ReplaySpec(name="a/cam", path="a/main", **program),
                ReplaySpec(name="r", source=Path("/m/r.pcap"), port=8600),
            ]
        )
    with pytest.raises(ValidationError, match="not a valid RTSP path segment"):
        ReplaySpec(name="a/b", source=Path("/m/r.pcap"), port=8601)


def test_a_capture_program_change_is_planned_as_a_replay_update() -> None:
    before = to_v1(stack(capture()))
    after = to_v1(stack(capture("lobby", speed=2)))
    plan = plan_changes(before, after)
    assert plan.replays_updated == ((8600, "lobby/cam"),)
    assert not (plan.added or plan.removed or plan.updated)


# -- capture server ----------------------------------------------------------------


@pytest.fixture
def capture_file(tmp_path: Path) -> Path:
    path = tmp_path / "cam.pcap"
    write_udp_capture(path, packets=rtp_series(6), interval=0.01)
    return path


@pytest.fixture
def server() -> Any:
    server = ReplayServer(host="127.0.0.1", port=0)
    server.start()
    yield server
    server.shutdown()


def program(path: Path, name: str, *routes: Route) -> Program:
    return Program(replay_source.load(path), name=name, routes=routes, epoch_ns=0)


def test_one_listener_serves_several_programs_by_path(server: Any, capture_file: Path) -> None:
    server.add_program(program(capture_file, "lobby/cam", Route.build("lobby/main")))
    server.add_program(program(capture_file, "door/cam", Route.build("door/main")))
    for path in ("lobby/main", "door/main"):
        client = RtspClient("127.0.0.1", server.port, path)
        try:
            response = client.request("DESCRIBE")
            assert response.status == 200
            assert response.headers["content-base"] == f"{client.url}/"
            assert (
                client.request(
                    "SETUP", f"{client.url}/trackID=0", Transport="RTP/AVP/TCP;interleaved=0-1"
                ).status
                == 200
            )
            assert client.request("PLAY").status == 200
            assert client.interleaved(2)
        finally:
            client.close()
    client = RtspClient("127.0.0.1", server.port, "lobby")
    try:
        # Exact paths: a prefix of a path is not the path.
        assert client.request("DESCRIBE").status == 404
    finally:
        client.close()


def test_routes_have_their_own_credentials(server: Any, capture_file: Path) -> None:
    server.add_program(
        program(capture_file, "lobby/cam", Route.build("lobby/main", "viewer", "secret"))
    )
    anonymous = RtspClient("127.0.0.1", server.port, "lobby/main")
    allowed = RtspClient("127.0.0.1", server.port, "lobby/main", "viewer:secret")
    try:
        assert anonymous.request("DESCRIBE").status == 401
        assert allowed.request("DESCRIBE").status == 200
    finally:
        anonymous.close()
        allowed.close()


def test_internal_routes_answer_loopback_readers_only(capture_file: Path) -> None:
    server = ReplayServer(host="127.0.0.1", port=0)
    try:
        route = Route.build("_vcam/lobby/cam", loopback_only=True)
        server.add_program(program(capture_file, "lobby/cam", route))
        uri = f"rtsp://host:{server.port}/_vcam/lobby/cam"
        message = RtspMessage(f"DESCRIBE {uri} RTSP/1.0", {"cseq": "1"})
        for peer, status in (("10.0.0.9:5555", b"404"), ("127.0.0.1:5555", b"200")):
            left, right = socket.socketpair()
            try:
                response, _ = server.handle_message(Connection(left, server, peer), message)
                assert response.split(b" ", 2)[1] == status
            finally:
                left.close()
                right.close()
    finally:
        server.shutdown()


def test_removing_a_program_disconnects_only_its_readers(server: Any, capture_file: Path) -> None:
    server.add_program(program(capture_file, "lobby/cam", Route.build("lobby/main")))
    server.add_program(program(capture_file, "door/cam", Route.build("door/main")))
    readers = {}
    for path in ("lobby/main", "door/main"):
        client = RtspClient("127.0.0.1", server.port, path)
        client.request("DESCRIBE")
        client.request("SETUP", f"{client.url}/trackID=0", Transport="RTP/AVP/TCP;interleaved=0-1")
        client.request("PLAY")
        client.interleaved(1)
        readers[path] = client
    try:
        server.remove_program("lobby/cam")
        assert server.readers("door/cam") == 1
        assert readers["door/main"].interleaved(1)
        with pytest.raises((AssertionError, OSError)):
            while True:
                readers["lobby/main"].interleaved(1)
    finally:
        for client in readers.values():
            client.close()


def test_a_new_route_list_keeps_the_timeline_and_its_readers(
    server: Any, capture_file: Path
) -> None:
    first = program(capture_file, "lobby/cam", Route.build("lobby/main"))
    server.add_program(first)
    client = RtspClient("127.0.0.1", server.port, "lobby/main")
    try:
        client.request("DESCRIBE")
        client.request("SETUP", f"{client.url}/trackID=0", Transport="RTP/AVP/TCP;interleaved=0-1")
        client.request("PLAY")
        client.interleaved(1)
        internal = Route.build("_vcam/lobby/cam", loopback_only=True)
        server.add_program(
            Program(first.source, name="lobby/cam", routes=(*first.routes, internal), epoch_ns=0)
        )
        assert server.readers("lobby/cam") == 1
        assert client.interleaved(1)
    finally:
        client.close()


def test_new_credentials_disconnect_the_readers_of_their_route(
    server: Any, capture_file: Path
) -> None:
    first = program(capture_file, "lobby/cam", Route.build("lobby/main"))
    server.add_program(first)
    client = RtspClient("127.0.0.1", server.port, "lobby/main")
    try:
        client.request("DESCRIBE")
        client.request("SETUP", f"{client.url}/trackID=0", Transport="RTP/AVP/TCP;interleaved=0-1")
        client.request("PLAY")
        client.interleaved(1)
        locked = Route.build("lobby/main", "user", "secret")
        server.add_program(Program(first.source, name="lobby/cam", routes=(locked,), epoch_ns=0))
        deadline = time.monotonic() + 5
        while server.readers("lobby/cam") and time.monotonic() < deadline:
            time.sleep(0.05)
        assert server.readers("lobby/cam") == 0
    finally:
        client.close()


def test_the_capture_server_follows_its_programs_file(tmp_path: Path, capture_file: Path) -> None:
    programs, status = tmp_path / "programs.json", tmp_path / "status.json"
    replay = ReplayServer(host="127.0.0.1", port=0)
    host = CaptureServer(replay, programs, status)
    spec = {"name": "lobby/cam", "source": str(capture_file), "routes": [{"path": "lobby/main"}]}
    broken = {"name": "door/cam", "source": str(tmp_path / "missing.pcap"), "routes": []}
    try:
        write_json(programs, {"programs": [spec, broken]})
        assert host.reload()
        assert not host.reload(), "an unchanged file is not applied twice"
        host.write_status()
        report = read_json(status)
        assert report is not None
        assert report["programs"]["lobby/cam"] == {
            "status": "running",
            "spec": spec_hash(spec),
            "readers": 0,
            "paths": {},
            "connections": [],
            "late_packets": 0,
            "loops": 0,
        }
        assert report["programs"]["door/cam"]["status"] == "failed"
        assert oct(programs.stat().st_mode & 0o777) == "0o600"

        timeline = replay.programs["lobby/cam"]
        write_json(programs, {"programs": [{**spec, "routes": [{"path": "lobby/main2"}]}]})
        assert host.reload()
        assert replay.programs["lobby/cam"].source is timeline.source, "routes alone: same capture"
        assert set(replay.programs) == {"lobby/cam"}

        write_json(programs, {"programs": []})
        assert host.reload()
        assert replay.programs == {}
    finally:
        replay.shutdown()


def test_the_capture_server_runs_until_stopped(tmp_path: Path, capture_file: Path) -> None:
    programs = tmp_path / "programs.json"
    write_json(
        programs,
        {
            "programs": [
                {"name": "a/cam", "source": str(capture_file), "routes": [{"path": "a/main"}]}
            ]
        },
    )
    replay = ReplayServer(host="127.0.0.1", port=0)
    stop = threading.Event()
    thread = threading.Thread(target=CaptureServer(replay, programs, None).run, args=(stop,))
    thread.start()
    try:
        client = RtspClient("127.0.0.1", replay.port, "a/main")
        try:
            # Programs load before the listener answers: no 404 at startup.
            assert client.request("DESCRIBE").status == 200
        finally:
            client.close()
    finally:
        stop.set()
        thread.join(timeout=5)
    assert not thread.is_alive()


# -- supervisor ----------------------------------------------------------------


class _Up:
    pid = 4242

    def poll(self) -> None:
        return None


def test_the_host_reports_a_program_once_its_spec_is_applied(tmp_path: Path) -> None:
    process = ManagedProcess(name="capture", command=["true"], kind="server")
    process.process = _Up()  # type: ignore[assignment]
    host = CaptureHost(8600, process, tmp_path / "p.json", tmp_path / "s.json")
    spec = {"name": "a/cam", "source": "/m/a.pcap", "routes": []}
    host.put("a/cam", spec)
    assert json.loads(host.programs_file.read_text()) == {"programs": [spec]}
    assert host.status("a/cam") is None, "nothing reported yet"
    write_json(
        host.status_file,
        {"pid": 4242, "programs": {"a/cam": {"status": "running", "spec": "stale"}}},
    )
    assert host.status("a/cam") is None, "the server still plays the previous spec"
    write_json(
        host.status_file,
        {"pid": 4242, "programs": {"a/cam": {"status": "running", "spec": spec_hash(spec)}}},
    )
    assert host.status("a/cam") == {"status": "running", "spec": spec_hash(spec)}
    host.drop("a/cam")
    assert json.loads(host.programs_file.read_text()) == {"programs": []}


def test_the_capture_server_runs_from_the_engines_own_install(
    tmp_path: Path, capture_file: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A stale `vcam` earlier on PATH (an old global install) is never launched."""
    stale = tmp_path / "bin"
    stale.mkdir()
    called = tmp_path / "stale-vcam-called"
    fake = stale / "vcam"
    fake.write_text(
        f"#!/bin/sh\ntouch {shlex.quote(str(called))}\necho 'No such command' >&2\nexit 2\n"
    )
    fake.chmod(0o755)
    monkeypatch.setenv("PATH", f"{stale}{os.pathsep}{os.environ.get('PATH', '')}")
    assert shutil.which("vcam") == str(fake)

    with socket.socket() as probe:
        probe.bind(("127.0.0.1", 0))
        port = probe.getsockname()[1]
    stack = CameraStack(server=ServerSpec(host="127.0.0.1"))
    runtime = Supervisor(stack, None, work_dir=tmp_path / "runtime", allow_empty=True)
    host = runtime._capture_host(port, "127.0.0.1")
    spec = {"name": "lobby/cam", "source": str(capture_file), "routes": [{"path": "lobby/main"}]}
    try:
        host.put("lobby/cam", spec)
        host.wait_applied({"lobby/cam"}, timeout=20, stop=threading.Event())
        assert not called.exists(), "the supervisor ran the vcam found on PATH"
        assert host.status("lobby/cam") == {
            "status": "running",
            "spec": spec_hash(spec),
            "readers": 0,
            "paths": {},
            "connections": [],
            "late_packets": 0,
            "loops": 0,
        }
    finally:
        host.process.stop()


@pytest.mark.parametrize(
    ("reported", "logged"),
    [
        ({"status": "running"}, "lobby/cam: ready at rtsp://127.0.0.1:{port}/lobby/main"),
        (
            {"status": "failed", "error": "No module named 'scapy'"},
            "lobby/cam: capture failed: No module named 'scapy'",
        ),
        ({"status": "failed"}, "lobby/cam: capture failed: see the capture server log above"),
    ],
)
def test_the_supervisor_logs_a_capture_as_its_server_reports_it(
    tmp_path: Path, caplog: pytest.LogCaptureFixture, reported: dict[str, Any], logged: str
) -> None:
    # The capture server's port opens whether or not it could serve a program.
    with socket.create_server(("127.0.0.1", 0)) as listener:
        port = listener.getsockname()[1]
        source = tmp_path / "lobby.pcap"
        source.write_bytes(b"")
        doc = stack(
            capture("lobby", source=str(source)),
            server={"host": "127.0.0.1"},
            captures={"port": port},
        )
        supervisor = Supervisor(to_v1(doc), mediamtx_binary=None, work_dir=tmp_path / "work")
        supervisor.prepare()
        (replay,) = supervisor.replays
        program = replay.process
        assert isinstance(program, CaptureProgram) and program.host is not None
        host = program.host
        host.process.process = _Up()  # type: ignore[assignment]
        program.start()
        status = {**reported, "spec": spec_hash(host.programs["lobby/cam"])}
        write_json(host.status_file, {"pid": 4242, "programs": {"lobby/cam": status}})
        with caplog.at_level(logging.INFO, logger="vcam"):
            supervisor._verify_replays(timeout=2)
    assert logged.format(port=port) in caplog.text
    if reported["status"] == "failed":
        assert "ready at" not in caplog.text
        assert program.report() == {
            "state": "failed",
            "last_error": reported.get("error"),
            "clients": [],
        }


def test_a_program_reports_the_readers_of_its_exact_stream_alone(tmp_path: Path) -> None:
    process = ManagedProcess(name="capture", command=["true"], kind="server")
    process.process = _Up()  # type: ignore[assignment]
    host = CaptureHost(8600, process, tmp_path / "p.json", tmp_path / "s.json")
    spec = {"name": "a/cam", "source": "/m/a.pcap", "routes": []}
    program = CaptureProgram(
        name="a/cam", kind="replay", command=[], host=host, spec=lambda: spec, path="a/main"
    )
    program.start()
    measures = {"transport": "tcp", "connected_at": 1.5, "packets": 6, "bytes": 600, "report": None}
    reader = {"path": "a/main", "peer": "10.0.0.9:5555", **measures}
    client = {"address": "10.0.0.9", "connected": 1}
    status = {
        "status": "running",
        "spec": spec_hash(spec),
        "readers": 2,
        "paths": {"a/main": 1, "_vcam/a/cam": 1},
        "connections": [reader, {**reader, "path": "_vcam/a/cam"}],
    }
    clients = {"a/main": [client], "_vcam/a/cam": [client, client]}
    write_json(host.status_file, {"pid": 4242, "programs": {"a/cam": status}, "clients": clients})
    report = program.report()
    assert report["readers"] == 1
    assert report["connections"] == [{"peer": "10.0.0.9:5555", **measures}]
    assert report["clients"] == [client]

    # Stopped, it still says who read it: they were just disconnected.
    program.held = True
    program.stop()
    assert program.report() == {"state": "stopped", "clients": [client]}
    program.held = False
    program.start()
    write_json(host.status_file, {"pid": 1, "programs": {}, "clients": clients})
    assert program.report() == {"state": "starting", "clients": []}, "another server's report"


# -- API views -------------------------------------------------------------------


# -- restart and recovery ------------------------------------------------------


def _play(port: int, path: str) -> RtspClient:
    client = RtspClient("127.0.0.1", port, path)
    client.request("DESCRIBE")
    client.request("SETUP", f"{client.url}/trackID=0", Transport="RTP/AVP/TCP;interleaved=0-1")
    client.request("PLAY")
    client.interleaved(1)
    return client


def _is_cut(client: RtspClient, within: float = 3.0) -> bool:
    """Whether the server closes the connection of ``client``, which goes on reading."""
    deadline = time.monotonic() + within
    try:
        while time.monotonic() < deadline:
            client.interleaved(1)
    except (AssertionError, OSError):
        return True
    return False


@pytest.fixture
def served_capture(tmp_path: Path, capture_file: Path) -> Any:
    """An engine that serves one capture camera from its own capture server process."""
    with socket.socket() as probe:
        probe.bind(("127.0.0.1", 0))
        port = probe.getsockname()[1]
    doc = stack(
        capture("lobby", source=str(capture_file)),
        server={"host": "127.0.0.1"},
        captures={"port": port, "host": "127.0.0.1"},
    )
    supervisor = Supervisor(to_v1(doc), mediamtx_binary=None, work_dir=tmp_path / "work")
    supervisor.verify = False
    supervisor.prepare()
    try:
        assert supervisor._start_engine()
        yield supervisor, doc, port
    finally:
        supervisor.shutdown()


def test_a_restart_cuts_the_readers_and_plays_from_the_start(served_capture: Any) -> None:
    supervisor, _, port = served_capture
    client = _play(port, "lobby/main")
    try:
        report = supervisor._capture_action((port, "lobby/cam"), "restart")
        assert report["state"] == "running"
        assert report["loops"] <= 1, "its timeline started again"
        assert _is_cut(client)
    finally:
        client.close()
    _play(port, "lobby/main").close()


def test_a_stop_then_a_start_at_once_cuts_the_readers(served_capture: Any) -> None:
    supervisor, _, port = served_capture
    client = _play(port, "lobby/main")
    try:
        assert supervisor._capture_action((port, "lobby/cam"), "stop")["state"] == "stopped"
        assert supervisor._capture_action((port, "lobby/cam"), "start")["state"] == "running"
        assert _is_cut(client)
    finally:
        client.close()


def test_a_capture_changed_while_stopped_starts_on_a_server_the_engine_stops(
    served_capture: Any,
) -> None:
    supervisor, doc, port = served_capture
    supervisor._capture_action((port, "lobby/cam"), "stop")
    # Any change removes a capture server that has nothing to serve.
    supervisor._apply(to_v1(doc), full=False)
    assert supervisor.capture_hosts == {}
    assert supervisor._capture_action((port, "lobby/cam"), "start")["state"] == "running"
    process = supervisor.capture_hosts[port].process.process
    _play(port, "lobby/main").close()
    supervisor.shutdown()
    assert process.poll() is not None, "a capture server outlives its engine"


def test_starting_a_capture_that_is_served_keeps_its_readers(served_capture: Any) -> None:
    supervisor, _, port = served_capture
    supervisor._capture_action((port, "lobby/cam"), "restart")
    client = _play(port, "lobby/main")
    try:
        assert supervisor._capture_action((port, "lobby/cam"), "start")["state"] == "running"
        assert not _is_cut(client, within=1.0)
    finally:
        client.close()


def test_a_scene_of_captures_waits_for_a_missing_file(tmp_path: Path, capture_file: Path) -> None:
    doc = stack(
        capture("lobby", source=str(capture_file)),
        capture("door", source=str(capture_file)),
        server={"host": "127.0.0.1"},
        scenes=[{"id": "yard", "cameras": ["lobby", "door"]}],
    )
    supervisor = Supervisor(to_v1(doc), mediamtx_binary=None, work_dir=tmp_path / "work")
    supervisor.prepare()
    timeline = supervisor._scene_timeline("yard")
    assert timeline is not None
    capture_file.unlink()
    assert supervisor._scene_timeline("yard") == timeline, "its program is served, once it can be"


def test_a_run_starts_its_captures_on_one_epoch(
    tmp_path: Path, capture_file: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(ManagedProcess, "start", lambda self: True)
    source = str(capture_file)
    doc = stack(
        capture("alone", source=source),
        capture("coded", SUB, source=source),
        capture("held", source=source),
        capture("left", source=source),
        capture("right", source=source),
        server={"host": "127.0.0.1"},
        scenes=[{"id": "yard", "cameras": ["left", "right"]}],
    )
    supervisor = Supervisor(to_v1(doc), mediamtx_binary=Path("unused"), work_dir=tmp_path / "work")
    supervisor.prepare()
    for replay in supervisor.replays:
        supervisor._start_replay(replay)
    (host,) = supervisor.capture_hosts.values()
    supervisor._capture_action((8600, "held/cam"), "stop")
    before = {name: host.spec(name) for name in host.programs}
    names = ("alone", "coded", "held", "left", "right")
    keys = tuple((8600, f"{name}/cam") for name in names)

    result = supervisor._execute(ReadyCommand({}, captures=keys))
    assert isinstance(result, StepResult) and result.errors == []
    specs = {name: host.spec(name) for name in host.programs}
    assert specs.keys() == before.keys() == {f"{n}/cam" for n in names if n != "held"}
    assert {spec["epoch_ns"] for spec in specs.values() if spec} == {round(result.began * 1e9)}
    assert supervisor.replays[2].process.held, "one that is stopped stays so"
    late = supervisor.not_ready()
    assert late.keys() == specs.keys(), "no capture server serves them here"

    # A restart by hand has its own start, as before.
    supervisor._capture_action((8600, "alone/cam"), "restart")
    alone = host.spec("alone/cam")
    assert alone is not None and (alone["epoch_ns"], alone["run"]) == (None, 2)


def test_a_change_of_routes_after_a_restart_keeps_the_playback(tmp_path: Path) -> None:
    process = ManagedProcess(name="capture", command=["true"], kind="server")
    process.process = _Up()  # type: ignore[assignment]
    host = CaptureHost(8600, process, tmp_path / "p.json", tmp_path / "s.json")
    spec = {"name": "a/cam", "source": "/m/a.pcap", "routes": [{"path": "a/main"}]}
    host.put("a/cam", spec)
    host.renew("a/cam")
    host.drop("a/cam")
    host.put("a/cam", spec)
    assert host.spec("a/cam") == {**spec, "run": 1}
    # A change of credentials replaces the program without a new playback.
    host.drop("a/cam")
    routes = [{"path": "a/main", "username": "u", "password": "p"}]
    host.put("a/cam", {**spec, "routes": routes})
    assert host.spec("a/cam") == {**spec, "routes": routes, "run": 1}


class _Clock:
    """``time`` as the capture server reads it, moved by the test."""

    def __init__(self) -> None:
        self.now = 1000.0

    def monotonic(self) -> float:
        return self.now

    def monotonic_ns(self) -> int:
        return int(self.now * 1_000_000_000)


@pytest.fixture
def clock(monkeypatch: pytest.MonkeyPatch) -> _Clock:
    clock = _Clock()
    monkeypatch.setattr(capture_server, "time", clock)
    return clock


@pytest.fixture
def loads(monkeypatch: pytest.MonkeyPatch) -> list[Path]:
    """The captures the server tried to load, in order."""
    tried: list[Path] = []
    load = replay_source.load

    def counted(path: Path, **options: Any) -> Any:
        tried.append(path)
        return load(path, **options)

    monkeypatch.setattr(replay_source, "load", counted)
    return tried


@pytest.fixture
def failing(tmp_path: Path) -> Any:
    """A capture server whose one program, ``a/cam``, could not be loaded."""
    replay = ReplayServer(host="127.0.0.1", port=0)

    def build(source: Path, **spec: Any) -> CaptureServer:
        programs = tmp_path / "programs.json"
        entry = {"name": "a/cam", "source": str(source), "routes": [{"path": "a/main"}], **spec}
        write_json(programs, {"programs": [entry]})
        served = CaptureServer(replay, programs, None)
        assert served.reload()
        assert served.status()["programs"]["a/cam"]["status"] == "failed"
        return served

    yield build
    replay.shutdown()


def _seconds_until_served(served: CaptureServer, clock: _Clock, limit: float) -> float | None:
    start = clock.now
    while clock.now - start <= limit:
        served.retry()
        if served.status()["programs"]["a/cam"]["status"] == "running":
            return clock.now - start
        clock.now += capture_server.POLL_INTERVAL
    return None


def test_a_missing_capture_is_served_once_it_is_back(
    tmp_path: Path,
    capture_file: Path,
    clock: _Clock,
    failing: Any,
    caplog: pytest.LogCaptureFixture,
) -> None:
    source = tmp_path / "volume" / "cam.pcap"
    served = failing(source)
    assert _seconds_until_served(served, clock, 5) is None
    source.parent.mkdir()
    shutil.copy(capture_file, source)
    took = _seconds_until_served(served, clock, 60)
    assert took is not None and took <= 15
    assert not served.retry(), "a served program is left alone"
    assert caplog.text.count("cannot serve it") == 1


def test_a_capture_away_for_long_is_served_within_the_longest_delay(
    tmp_path: Path, capture_file: Path, clock: _Clock, failing: Any
) -> None:
    source = tmp_path / "volume" / "cam.pcap"
    served = failing(source)
    assert _seconds_until_served(served, clock, 3600) is None
    source.parent.mkdir()
    shutil.copy(capture_file, source)
    took = _seconds_until_served(served, clock, 60)
    assert took is not None
    assert took <= capture_server.RETRY_MAX + capture_server.SETTLE_TIME + 1


def test_a_refused_capture_is_read_again_only_when_it_changes(
    tmp_path: Path, capture_file: Path, clock: _Clock, failing: Any, loads: list[Path]
) -> None:
    source = tmp_path / "bad.pcap"
    source.write_bytes(b"not a capture")
    served = failing(source)
    assert _seconds_until_served(served, clock, 300) is None
    other = {"name": "b/cam", "source": str(capture_file), "routes": []}
    served.apply([*served._specs.values(), other])
    assert loads == [source, capture_file], "a change to another program does not read it either"
    loads.clear()
    shutil.copy(capture_file, source)
    assert _seconds_until_served(served, clock, 60) is not None
    assert loads == [source]


def test_a_capture_still_being_written_is_not_read(
    tmp_path: Path, capture_file: Path, clock: _Clock, failing: Any, loads: list[Path]
) -> None:
    source = tmp_path / "copy.pcap"
    served = failing(source)
    whole = capture_file.read_bytes()
    for size in range(100, 120):
        source.write_bytes(whole[:size])
        clock.now += capture_server.RETRY_MAX
        served.retry()
    assert len(loads) == 1, "half a capture would load, and loop, without an error"
    source.write_bytes(whole)
    assert _seconds_until_served(served, clock, 60) is not None
    assert len(loads) == 2


def test_a_capture_that_cannot_be_read_is_tried_again_unchanged(
    tmp_path: Path, capture_file: Path, clock: _Clock, failing: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    load = replay_source.load

    def refused(*_: Any, **__: Any) -> Any:
        raise PermissionError(13, "Permission denied")

    monkeypatch.setattr(replay_source, "load", refused)
    served = failing(capture_file)
    assert _seconds_until_served(served, clock, 20) is None
    monkeypatch.setattr(replay_source, "load", load)
    assert _seconds_until_served(served, clock, 31) is not None


def test_a_capture_that_goes_away_while_it_is_read_is_not_refused(
    tmp_path: Path, capture_file: Path, clock: _Clock, failing: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    load, away = replay_source.load, tmp_path / "away.pcap"

    def unmounted(path: Path, **options: Any) -> Any:
        if path.exists():
            path.rename(away)
        return load(path, **options)

    monkeypatch.setattr(replay_source, "load", unmounted)
    served = failing(capture_file)
    monkeypatch.setattr(replay_source, "load", load)
    away.rename(capture_file)  # The very same file: its version did not change.
    assert _seconds_until_served(served, clock, 60) is not None


def test_two_captures_that_swap_their_paths_are_both_served(
    tmp_path: Path, capture_file: Path, clock: _Clock
) -> None:
    def spec(name: str, path: str) -> dict[str, Any]:
        return {"name": name, "source": str(capture_file), "routes": [{"path": path}]}

    replay = ReplayServer(host="127.0.0.1", port=0)
    served = CaptureServer(replay, tmp_path / "programs.json", None)
    try:
        served.apply([spec("a/cam", "one"), spec("b/cam", "two")])
        served.apply([spec("a/cam", "two"), spec("b/cam", "one")])
        clock.now += capture_server.RETRY_BASE
        served.retry()
        paths = {name: program.routes[0].path for name, program in replay.programs.items()}
        assert paths == {"a/cam": "two", "b/cam": "one"}
    finally:
        replay.shutdown()


def test_a_restart_lets_go_of_the_old_playback_before_it_loads(
    tmp_path: Path, capture_file: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    spec = {"name": "a/cam", "source": str(capture_file), "routes": [{"path": "a/main"}]}
    replay = ReplayServer(host="127.0.0.1", port=0)
    served = CaptureServer(replay, tmp_path / "programs.json", None)
    load, held = replay_source.load, []

    def watched(path: Path, **options: Any) -> Any:
        held.append(set(replay.programs))
        return load(path, **options)

    monkeypatch.setattr(replay_source, "load", watched)
    try:
        served.apply([spec])
        served.apply([{**spec, "run": 1}])
        assert held == [set(), set()]
        assert set(replay.programs) == {"a/cam"}
    finally:
        replay.shutdown()


def test_a_missing_description_is_waited_for_too(
    tmp_path: Path, capture_file: Path, clock: _Clock, failing: Any
) -> None:
    sdp = tmp_path / "cam.sdp"
    served = failing(capture_file, sdp=str(sdp))
    sdp.write_text(SDP_TEXT)
    assert _seconds_until_served(served, clock, 60) is not None


def test_views_report_exact_streams_on_the_capture_port() -> None:
    doc = stack(capture("lobby", {"name": "main", "sensor": "cam"}, SUB))
    snapshot = {
        "engine": "running",
        "cameras": [{"port": 8554, "name": "lobby/sub", "state": "running", "mode": "transcode"}],
        "replays": [
            {
                "port": 8600,
                "name": "lobby/cam",
                "state": "running",
                "capture": True,
                "readers": 2,
                "connections": [{"peer": "10.0.0.9:5555", "packets": 6}],
                "clients": [{"address": "10.0.0.9", "connected": 1}],
                "late_packets": 3,
            }
        ],
    }
    views = V2Views(doc, to_v1(doc), snapshot, host="cams.local")
    camera = views.camera(doc.cameras[0])
    assert camera["sensors"][0]["kind"] == "capture"
    assert camera["sensors"][0]["speed"] == 1.0
    main, sub = camera["streams"]
    assert (main["port"], main["exact"]) == (8600, True)
    assert (sub["port"], sub["exact"]) == (8554, False)
    states = camera["state"]["streams"]
    assert states[0]["url"] == "rtsp://cams.local:8600/lobby/main"
    assert (states[0]["status"], states[0]["effective_mode"], states[0]["readers"]) == (
        "running",
        "exact",
        2,
    )
    assert states[0]["connections"] == [{"peer": "10.0.0.9:5555", "packets": 6}]
    assert states[0]["clients"] == [{"address": "10.0.0.9", "connected": 1}]
    assert states[1]["readers"] is None, "MediaMTX has not answered yet"
    assert (states[1]["connections"], states[1]["clients"]) == ([], [])
    assert states[1]["url"] == "rtsp://cams.local:8554/lobby/sub"
    assert camera["state"]["status"] == "running"
    assert [link["url"] for link in views.urls(False)] == [
        "rtsp://cams.local:8600/lobby/main",
        "rtsp://cams.local:8554/lobby/sub",
    ]


def test_a_file_sensor_reads_as_before() -> None:
    doc = stack(
        {
            "id": "gate",
            "sensors": [{"id": "cam", "source": "/media/gate.mp4"}],
            "streams": [{"name": "main", "sensor": "cam"}],
        }
    )
    sensor = V2Views(doc, to_v1(doc), {}).camera(doc.cameras[0])["sensors"][0]
    assert "speed" not in sensor and "sdp" not in sensor and "track" not in sensor


def test_impact_restarts_a_capture_camera_whose_program_changes() -> None:
    before, after = stack(capture()), stack(capture("lobby", speed=2))
    plan = plan_changes(to_v1(before), to_v1(after))
    report = impact(before, after, plan, ports=(8554, 8554))
    assert report["cameras"] == [{"id": "lobby", "effect": "restart"}]
    assert report["replays"] == []
    assert not report["disruptive"]


def test_admission_names_the_capture_camera() -> None:
    doc = stack(capture())
    rejection = Rejection(
        "unreadable_source", "cannot read the capture", replay=(8600, "lobby/cam")
    )
    assert admission_reasons((rejection,), doc, 8554) == [
        {
            "camera": "lobby",
            "sensor": "cam",
            "stream": "main",
            "code": "unreadable_source",
            "message": "cannot read the capture",
        }
    ]


def test_capture_cameras_are_offered_as_a_capability() -> None:
    from vcam.control_v2 import CAPABILITIES

    assert "capture-cameras" in CAPABILITIES
    assert ChangePlan().empty


# -- captures.host and captures.max_memory (#110) ------------------------------------


def test_captures_settings_have_documented_defaults() -> None:
    doc = stack(capture())
    assert doc.captures.host is None
    assert int(doc.captures.max_memory) == 2_000_000_000
    served = to_v1(doc)
    assert served.capture_max_memory == 2_000_000_000
    assert [replay.host for replay in served.replays] == [None]
    parsed = stack(capture(), captures={"host": "10.0.0.5", "max_memory": "512MiB"})
    assert int(parsed.captures.max_memory) == 512 * 1024 * 1024
    assert [replay.host for replay in to_v1(parsed).replays] == ["10.0.0.5"]
    # A stack without capture cameras carries no cap: a v1 round trip stays equal.
    assert to_v1(stack()).capture_max_memory is None
    with pytest.raises(ValidationError):
        stack(capture(), captures={"max_memory": 0})


def test_capture_server_settings_are_for_capture_programs_and_v2_files(tmp_path: Path) -> None:
    from vcam.config import parse_stack_text
    from vcam.errors import ConfigError

    with pytest.raises(ValidationError, match="capture programs only"):
        ReplaySpec(name="r", source=Path("/m/r.pcap"), port=8601, host="10.0.0.5")
    with pytest.raises(ValidationError, match="capture programs only"):
        ReplaySpec(name="r", source=Path("/m/r.pcap"), port=8601, udp_ports="8700-8799")
    with pytest.raises(ConfigError, match="version 2"):
        parse_stack_text("capture_max_memory: 1000\nreplays: []\n", None, allow_empty=True)


def test_a_new_captures_host_restarts_every_capture_camera() -> None:
    before = stack(capture(), capture("door"))
    after = stack(capture(), capture("door"), captures={"host": "10.0.0.5"})
    plan = plan_changes(to_v1(before), to_v1(after))
    assert set(plan.replays_updated) == {(8600, "lobby/cam"), (8600, "door/cam")}
    report = impact(before, after, plan, ports=(8554, 8554))
    assert {c["id"]: c.get("reason") for c in report["cameras"]} == {
        "lobby": "the capture server's settings change",
        "door": "the capture server's settings change",
    }
    assert report["disruptive"]


def test_a_new_udp_range_restarts_every_capture_camera() -> None:
    before = stack(capture())
    after = stack(capture(), captures={"udp_ports": "9100-9199"})
    plan = plan_changes(to_v1(before), to_v1(after))
    assert set(plan.replays_updated) == {(8600, "lobby/cam")}
    report = impact(before, after, plan, ports=(8554, 8554))
    assert report["cameras"][0]["reason"] == "the capture server's settings change"


def test_the_udp_range_reaches_the_capture_server_and_mediamtx_keeps_out_of_it(
    tmp_path: Path,
) -> None:
    from vcam.mediamtx import plan_instances

    served = to_v1(stack(capture(), captures={"udp_ports": "8000-8019"}))
    program = next(replay for replay in served.replays if replay.capture)
    assert program.udp_ports == "8000-8019"
    # MediaMTX's UDP blocks start at 8000 by default: they move past the range.
    for instance in plan_instances(served):
        assert instance.rtp_port >= 8020
    runtime = Supervisor(CameraStack(), None, work_dir=tmp_path / "runtime", allow_empty=True)
    host = runtime._capture_host(8600, "0.0.0.0", "8000-8019")
    assert host.process.command[host.process.command.index("--udp-ports") + 1] == "8000-8019"
    assert runtime._capture_host(8600, "0.0.0.0", "8000-8019") is host
    assert runtime._capture_host(8600, "0.0.0.0", "8100-8119") is not host


@pytest.mark.parametrize("value", ["8700", "8799-8700", "8701-8702", "x"])
def test_captures_udp_ports_is_a_range_with_room_for_a_pair(value: str) -> None:
    with pytest.raises(ValidationError, match="port range"):
        stack(capture(), captures={"udp_ports": value})
    assert stack(capture()).captures.udp_ports == "8700-8799"


def test_a_new_memory_cap_restarts_nothing() -> None:
    before = stack(capture())
    after = stack(capture(), captures={"max_memory": "1GB"})
    plan = plan_changes(to_v1(before), to_v1(after))
    assert plan.empty
    report = impact(before, after, plan, ports=(8554, 8554))
    assert report["cameras"] == [{"id": "lobby", "effect": "none"}]


def test_the_plan_reports_the_capture_servers_memory(tmp_path: Path) -> None:
    lobby, door = tmp_path / "lobby.pcap", tmp_path / "door.pcap"
    lobby.write_bytes(b"\0" * 1000)
    door.write_bytes(b"\0" * 3000)
    doc = stack(
        {**capture(), "sensors": [{"id": "cam", "source": str(lobby)}]},
        {**capture("door"), "sensors": [{"id": "cam", "source": str(door)}]},
        captures={"max_memory": "1MB"},
    )
    target = to_v1(doc)
    report = impact(doc, doc, plan_changes(target, target), ports=(8554, 8554), target=target)
    assert report["captures"] == {
        "port": 8600,
        "memory": 24_000,
        "max_memory": 1_000_000,
        "programs": [
            {"camera": "lobby", "sensor": "cam", "memory": 6000},
            {"camera": "door", "sensor": "cam", "memory": 18_000},
        ],
    }
    # No capture camera, no captures section.
    plain = to_v1(stack())
    assert "captures" not in impact(
        stack(), stack(), ChangePlan(), ports=(8554, 8554), target=plain
    )


def test_admission_refuses_captures_over_the_memory_cap(tmp_path: Path) -> None:
    from vcam.reconcile import capture_memory_rejections

    lobby, door = tmp_path / "lobby.pcap", tmp_path / "door.pcap"
    lobby.write_bytes(b"\0" * 1000)
    door.write_bytes(b"\0" * 3000)

    def served(cap: str, *cameras: dict[str, Any]) -> CameraStack:
        return to_v1(stack(*cameras, captures={"max_memory": cap}))

    lobby_camera = {**capture(), "sensors": [{"id": "cam", "source": str(lobby)}]}
    door_camera = {**capture("door"), "sensors": [{"id": "cam", "source": str(door)}]}
    # 6 kB + 18 kB: under a 24 kB cap, over a 20 kB one.
    assert capture_memory_rejections(served("24kB", lobby_camera, door_camera), set()) == []
    over = served("20kB", lobby_camera, door_camera)
    # The camera the change adds carries the refusal.
    rejections = capture_memory_rejections(over, {(8600, "door/cam")})
    assert [(r.code, r.replay) for r in rejections] == [
        ("capture_memory_exceeded", (8600, "door/cam"))
    ]
    assert rejections[0].reason == (
        "the capture server would hold about 24.0KB of parsed captures, "
        "over captures.max_memory (20.0KB)"
    )
    # Nothing changed (a lowered cap, a file that grew): every program carries it.
    assert {r.replay for r in capture_memory_rejections(over, set())} == {
        (8600, "lobby/cam"),
        (8600, "door/cam"),
    }
    assert admission_reasons(tuple(rejections), stack(lobby_camera, door_camera), 8554) == [
        {
            "camera": "door",
            "sensor": "cam",
            "stream": "main",
            "code": "capture_memory_exceeded",
            "message": rejections[0].reason,
        }
    ]


def test_a_capture_server_on_one_address_also_serves_loopback(capture_file: Path) -> None:
    lan = _non_loopback_address()
    if lan is None:
        pytest.skip("no non-loopback IPv4 address on this host")
    server = ReplayServer(host=lan, port=0, loopback=True)
    try:
        server.add_program(program(capture_file, "lobby/cam", Route.build("lobby/main")))
        server.start()
        assert server.listening == [(lan, server.port), ("127.0.0.1", server.port)]
        # Only loopback is read here: a host firewall may hold back a reader on
        # the host's own network address (macOS does for an unsigned Python).
        client = RtspClient("127.0.0.1", server.port, "lobby/main")
        try:
            assert client.request("DESCRIBE").status == 200
        finally:
            client.close()
    finally:
        server.shutdown()
    # A wildcard or loopback listener already serves loopback: no second socket.
    for host in ("0.0.0.0", "127.0.0.1"):
        server = ReplayServer(host=host, port=0, loopback=True)
        try:
            assert len(server.listening) == 1
        finally:
            server.shutdown()


def _non_loopback_address() -> str | None:
    with socket.socket(socket.AF_INET, socket.SOCK_DGRAM) as probe:
        try:
            probe.connect(("192.0.2.1", 9))  # TEST-NET-1: nothing is sent
        except OSError:
            return None
        address = str(probe.getsockname()[0])
    return None if address.startswith("127.") or address == "0.0.0.0" else address


def test_the_supervisor_restarts_the_capture_server_on_a_new_host(tmp_path: Path) -> None:
    runtime = Supervisor(CameraStack(), None, work_dir=tmp_path / "runtime", allow_empty=True)
    first = runtime._capture_host(8600, "0.0.0.0")
    assert runtime._capture_host(8600, "0.0.0.0") is first
    moved = runtime._capture_host(8600, "10.0.0.5")
    assert moved is not first and moved.bind == "10.0.0.5"
    assert moved.process.command[moved.process.command.index("--host") + 1] == "10.0.0.5"


def test_an_engine_over_the_memory_cap_does_not_start(tmp_path: Path) -> None:
    from vcam.errors import SupervisorError

    capture = tmp_path / "lobby.pcap"
    capture.write_bytes(b"\0" * 1000)
    camera = {"id": "lobby", "sensors": [{"id": "cam", "source": str(capture)}]}
    camera["streams"] = [{"name": "main", "sensor": "cam"}]
    served = to_v1(stack(camera, captures={"max_memory": "5kB"}))
    runtime = Supervisor(served, None, work_dir=tmp_path / "runtime")
    with pytest.raises(SupervisorError, match=r"over captures\.max_memory"):
        runtime.prepare()


def test_exact_stream_urls_name_the_capture_servers_address() -> None:
    doc = stack(
        capture("lobby", {"name": "main", "sensor": "cam"}, SUB),
        server={"host": "192.0.2.10"},
        captures={"host": "192.0.2.20"},
    )
    served = to_v1(doc)
    views = V2Views(doc, served, {})
    camera = views.camera(doc.cameras[0])
    assert [s["url"] for s in camera["state"]["streams"]] == [
        "rtsp://192.0.2.20:8600/lobby/main",
        "rtsp://192.0.2.10:8554/lobby/sub",
    ]
    assert [link["url"] for link in views.urls(False)] == [
        "rtsp://192.0.2.20:8600/lobby/main",
        "rtsp://192.0.2.10:8554/lobby/sub",
    ]
    # The engine reads an exact stream on loopback, which the capture server always serves.
    assert views.local_url(doc.cameras[0], doc.cameras[0].streams[0]).startswith(
        "rtsp://127.0.0.1:8600/"
    )
    program = next(replay for replay in served.replays if replay.capture)
    assert served.replay_url(program, with_credentials=False).startswith("rtsp://192.0.2.20:8600/")
    # A caller's own host name wins, as for every other URL.
    assert (
        V2Views(doc, served, {}, host="cams.local")
        .urls(False)[0]["url"]
        .startswith("rtsp://cams.local:8600/")
    )


@pytest.mark.parametrize("host", ["127.0.0.2", "192.0.2.20"])
def test_a_capture_server_on_another_address_also_listens_on_127_0_0_1(host: str) -> None:
    from vcam.rtsp_replay import _listens_on_loopback

    assert not _listens_on_loopback(host)
    for served in ("0.0.0.0", "127.0.0.1", "localhost", ""):
        assert _listens_on_loopback(served)


@pytest.mark.parametrize("host", ["::1", "fe80::1", "bad host", "-x.example"])
def test_captures_host_is_an_ipv4_address_or_a_host_name(host: str) -> None:
    with pytest.raises(ValidationError, match="IPv4 address or a host name"):
        stack(capture(), captures={"host": host})
    stack(capture(), captures={"host": "cams.example.com"})


def test_admission_refuses_a_captures_host_this_machine_does_not_have() -> None:
    from vcam.errors import SupervisorError
    from vcam.reconcile import check_listeners

    served = to_v1(stack(capture(), captures={"host": "192.0.2.77"}))  # TEST-NET-1
    with pytest.raises(SupervisorError, match="not an address of this machine"):
        check_listeners(served, owned={8600}, control_port=None)


def test_derived_streams_restart_with_their_capture_program() -> None:
    before = stack(capture("lobby", {"name": "main", "sensor": "cam"}, SUB))
    after = stack(
        capture("lobby", {"name": "main", "sensor": "cam"}, SUB), captures={"host": "127.0.0.1"}
    )
    plan = plan_changes(to_v1(before), to_v1(after))
    assert plan.replays_updated == ((8600, "lobby/cam"),)
    assert plan.restarted == ((8554, "lobby/sub"),)
    assert not plan.disruptive_reasons


def test_a_memory_cap_alone_gives_no_capture_server_reason() -> None:
    before = stack(capture())
    after = stack(capture(), captures={"max_memory": "1GB"})
    report = impact(before, after, plan_changes(to_v1(before), to_v1(after)), ports=(8554, 8554))
    assert all("reason" not in camera for camera in report["cameras"])


def test_converting_replays_over_the_memory_cap_is_refused(tmp_path: Path) -> None:
    from vcam.config import replays_to_cameras
    from vcam.errors import ConfigError

    (tmp_path / "big.pcap").write_bytes(b"\0" * 2000)
    text = (
        "version: 2\n"
        "captures: {max_memory: 10kB}\n"
        "cameras: []\n"
        "replays:\n"
        "  - {id: big, source: big.pcap, port: 8601}\n"
    )
    with pytest.raises(ConfigError, match=r"raise captures\.max_memory"):
        replays_to_cameras(text, tmp_path / "cameras.yaml")
    converted = replays_to_cameras(text.replace("10kB", "1MB"), tmp_path / "cameras.yaml")
    assert "big" in converted.text


def test_the_urls_endpoint_names_the_capture_servers_address(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from fastapi.testclient import TestClient

    from vcam.config import parse_stack_text
    from vcam.config_store import ConfigStore
    from vcam.control import Controller
    from vcam.control_api import create_app

    monkeypatch.setenv("VCAM_STATE_DIR", str(tmp_path / "state"))
    (tmp_path / "lobby.pcap").write_bytes(b"\0" * 100)
    text = (
        "version: 2\n"
        "server: {host: 192.0.2.10}\n"
        "control: {enabled: true, port: 0}\n"
        "captures: {host: 192.0.2.20}\n"
        "cameras:\n"
        "  - id: lobby\n"
        "    sensors: [{id: cam, source: lobby.pcap}]\n"
        "    streams:\n"
        "      - {name: main, sensor: cam}\n"
        "      - {name: sub, sensor: cam, video: {resolution: 640x360}}\n"
    )
    config = tmp_path / "cameras.yaml"
    document = ConfigStore(config).commit(text, expected_revision=None)
    served = parse_stack_text(text, config, allow_empty=True)
    runtime = Supervisor(served, None, work_dir=tmp_path / "runtime", allow_empty=True)
    controller = Controller(
        runtime, config, effective=lambda s: s, spec=served.control, revision=document.revision
    )
    auth = {"Authorization": f"Bearer {controller.token}"}
    with TestClient(create_app(controller), base_url="http://localhost") as client:
        links = client.get("/api/v2/urls", headers=auth).json()["urls"]
        chosen = client.get("/api/v2/urls", params={"host": "cams.local"}, headers=auth).json()
    assert [link["url"] for link in links] == [
        "rtsp://192.0.2.20:8600/lobby/main",
        "rtsp://192.0.2.10:8554/lobby/sub",
    ]
    assert chosen["urls"][0]["url"] == "rtsp://cams.local:8600/lobby/main"


# -- capture_too_large, capture_no_video and loops (#112) ------------------------------


AUDIO_SDP = (
    "v=0\r\no=- 1 1 IN IP4 127.0.0.1\r\ns=Mic\r\nc=IN IP4 0.0.0.0\r\nt=0 0\r\n"
    "m=audio 0 RTP/AVP 0\r\na=rtpmap:0 PCMU/8000\r\na=control:trackID=0\r\n"
)


def _admit(doc: StackV2) -> list[Rejection]:
    from vcam.reconcile import AdmissionFailed, preflight

    served = to_v1(doc)
    try:
        preflight(served, plan_changes(CameraStack(), served), "ffprobe")
    except AdmissionFailed as exc:
        return list(exc.rejections)
    return []


def test_admission_refuses_a_capture_over_the_size_limit(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    path = tmp_path / "lobby.pcap"
    write_udp_capture(path, packets=rtp_series(6), interval=0.01)
    monkeypatch.setenv("VCAM_MAX_CAPTURE_BYTES", "100")
    size = ByteSize(path.stat().st_size).human_readable()
    assert _admit(stack(capture("lobby", source=str(path)))) == [
        Rejection(
            "capture_too_large",
            f"the capture is {size}, over the 100B limit (VCAM_MAX_CAPTURE_BYTES)",
            replay=(8600, "lobby/cam"),
        )
    ]
    monkeypatch.delenv("VCAM_MAX_CAPTURE_BYTES")
    assert _admit(stack(capture("lobby", source=str(path)))) == []


def test_a_replay_over_the_size_limit_keeps_its_code(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    path = tmp_path / "r.pcap"
    write_udp_capture(path, packets=rtp_series(6), interval=0.01)
    monkeypatch.setenv("VCAM_MAX_CAPTURE_BYTES", "100")
    doc = stack(replays=[{"id": "r", "source": str(path), "port": 8601}])
    assert [r.code for r in _admit(doc)] == ["unreadable_source"]


def test_derived_streams_need_a_video_track(tmp_path: Path) -> None:
    path, sdp = tmp_path / "mic.pcap", tmp_path / "mic.sdp"
    write_udp_capture(path, packets=rtp_series(6, payload_type=0), interval=0.01)
    sdp.write_text(AUDIO_SDP)
    sensor = {"source": str(path), "sdp": str(sdp)}
    assert _admit(stack(capture("mic", {"name": "main", "sensor": "cam"}, SUB, **sensor))) == [
        Rejection(
            "capture_no_video",
            "derived streams need a video track, and the capture has none",
            replay=(8600, "mic/cam"),
        )
    ]
    # An exact stream alone relays every track as recorded.
    assert _admit(stack(capture("mic", **sensor))) == []
    # A capture with video feeds derived streams.
    video = tmp_path / "cam.pcap"
    write_udp_capture(video, packets=rtp_series(6), interval=0.01)
    camera = capture("cam", {"name": "main", "sensor": "cam"}, SUB, source=str(video))
    assert _admit(stack(camera)) == []


def test_the_new_codes_map_to_the_capture_camera() -> None:
    doc = stack(capture("lobby", {"name": "main", "sensor": "cam"}, SUB))
    rejections = (
        Rejection("capture_too_large", "too large", replay=(8600, "lobby/cam")),
        Rejection("capture_no_video", "no video", replay=(8600, "lobby/cam")),
    )
    reasons = admission_reasons(rejections, doc, 8554)
    assert [(r["camera"], r["sensor"], r["code"]) for r in reasons] == [
        ("lobby", "cam", "capture_too_large"),
        ("lobby", "cam", "capture_no_video"),
    ]
    assert reasons[0]["stream"] == "main", "the exact stream carries the size limit"
    assert "stream" not in reasons[1], "no video concerns the derived streams"


def test_a_shared_timeline_counts_completed_loops(capture_file: Path) -> None:
    from vcam.replay_timeline import SharedTimeline

    source = replay_source.load(capture_file)
    timeline = SharedTimeline.build(source, epoch_ns=1_000_000_000, speed=1.0, loop_period=2.0)
    assert timeline.loops(0) == 0  # Before the epoch.
    assert timeline.loops(1_000_000_000) == 0
    assert timeline.loops(2_999_999_999) == 0
    assert timeline.loops(3_000_000_000) == 1
    assert timeline.loops(8_500_000_000) == 3
    fast = SharedTimeline.build(source, epoch_ns=0, speed=2.0, loop_period=2.0)
    assert fast.loops(5_000_000_000) == 5


def test_exact_stream_state_gives_loops(tmp_path: Path, capture_file: Path) -> None:
    programs, status = tmp_path / "p.json", tmp_path / "s.json"
    spec = {"name": "lobby/cam", "source": str(capture_file), "routes": [{"path": "lobby/main"}]}
    spec["epoch_ns"] = time.monotonic_ns() - 10 * 1_000_000_000
    programs.write_text(json.dumps({"programs": [spec]}))
    replay = ReplayServer(host="127.0.0.1", port=0)
    try:
        served = CaptureServer(replay, programs, status)
        served.reload()
        report = served.status()["programs"]["lobby/cam"]
    finally:
        replay.shutdown()
    assert report["loops"] >= 10 / replay_source.load(capture_file).loop_period() - 1
    assert report["loops"] > 0

    doc = stack(capture("lobby", source=str(capture_file)))
    live = {"replays": [{"port": 8600, "name": "lobby/cam", "state": "running", "loops": 7}]}
    views = V2Views(doc, to_v1(doc), {"engine": "running", **live})
    assert views.camera(doc.cameras[0])["state"]["streams"][0]["loops"] == 7


def test_a_refused_capture_does_not_count_toward_the_memory_cap(tmp_path: Path) -> None:
    from vcam.reconcile import capture_memory_rejections

    big, small = tmp_path / "big.pcap", tmp_path / "small.pcap"
    big.write_bytes(b"\0" * 3000)
    small.write_bytes(b"\0" * 100)
    doc = stack(
        capture("big", source=str(big)),
        capture("small", source=str(small)),
        captures={"max_memory": "10kB"},
    )
    served, added = to_v1(doc), {(8600, "big/cam"), (8600, "small/cam")}
    assert {r.replay for r in capture_memory_rejections(served, added)} == added
    assert capture_memory_rejections(served, added, {(8600, "big/cam")}) == []


# -- the sensor field track (#111) ---------------------------------------------------


THREE_TRACK_SDP = (
    "v=0\r\no=- 1 1 IN IP4 127.0.0.1\r\ns=Cam\r\nc=IN IP4 0.0.0.0\r\nt=0 0\r\n"
    "m=video 0 RTP/AVP 96\r\na=rtpmap:96 H264/90000\r\na=control:rtsp://cam/live/streamid=0\r\n"
    "m=audio 0 RTP/AVP 0\r\na=rtpmap:0 PCMU/8000\r\na=control:streamid=1\r\n"
    "m=video 0 RTP/AVP 97\r\na=rtpmap:97 H264/90000\r\na=control:streamid=2\r\n"
)


@pytest.fixture
def three_tracks(tmp_path: Path) -> tuple[Path, Path]:
    """A capture without its handshake, described by an SDP file: video, audio, video.

    The streams are told apart by flow and ordered by size, as the SDP lists them.
    """
    path, sdp = tmp_path / "cam.pcap", tmp_path / "cam.sdp"
    audio = rtp_series(9, ssrc=2, payload_type=0)
    second = rtp_series(6, ssrc=3, payload_type=97)
    write_udp_capture(
        path,
        packets=rtp_series(12, ssrc=1),
        interval=0.01,
        with_handshake=False,
        extra_udp_datagrams=[
            *((p, ("192.168.1.10", 40002), ("192.168.1.50", 60002)) for p in audio),
            *((p, ("192.168.1.10", 40004), ("192.168.1.50", 60004)) for p in second),
        ],
    )
    sdp.write_text(THREE_TRACK_SDP)
    return path, sdp


def test_find_track_by_index_or_recorded_control(three_tracks: tuple[Path, Path]) -> None:
    path, sdp = three_tracks
    tracks = replay_source.load(path, sdp_override=sdp).tracks
    assert [t.media_type for t in tracks] == ["video", "audio", "video"]
    find = replay_source.find_track
    assert find(tracks, None) is tracks[0], "the first video track by default"
    assert find(tracks, 2) is tracks[2]
    assert find(tracks, "streamid=2") is tracks[2]
    assert find(tracks, "streamid=0") is tracks[0], "an absolute control matches by its end"
    assert find(tracks, "rtsp://cam/live/streamid=0") is tracks[0]
    assert find(tracks, 3) is None and find(tracks, "trackID=2") is None
    assert find(tracks[1:2], None) is None, "no video track"
    assert "control=streamid=2" in replay_source.describe(
        replay_source.load(path, sdp_override=sdp)
    )


@pytest.mark.parametrize(
    ("track", "message"),
    [
        (-1, "track is an index from 0"),
        ("", "track control must be nonempty"),
        (" streamid=1", "track control must be nonempty"),
        (True, "track"),
        (1.5, "track"),
    ],
)
def test_track_is_an_index_or_a_control(track: Any, message: str) -> None:
    with pytest.raises(ValidationError, match=message):
        stack(capture("lobby", track=track))


def test_track_is_for_capture_sensors_and_version_2_files(tmp_path: Path) -> None:
    from vcam.config import parse_stack_text
    from vcam.errors import ConfigError

    camera = {
        "id": "gate",
        "sensors": [{"id": "cam", "source": "clip.mp4", "track": 1}],
        "streams": [{"name": "main", "sensor": "cam"}],
    }
    with pytest.raises(ValidationError, match="sdp, speed and track are for capture sources only"):
        stack(camera)
    text = "replays:\n  - {id: r, source: r.pcap, track: 1}\n"
    with pytest.raises((ConfigError, ValidationError), match="track"):
        parse_stack_text(text, tmp_path / "cameras.yaml")


def test_track_needs_derived_streams_and_reaches_their_program() -> None:
    doc = stack(capture("lobby", {"name": "main", "sensor": "cam"}, SUB, track=0))
    assert [(r.track, r.internal) for r in to_v1(doc).replays] == [(0, True)]
    sensor = V2Views(doc, to_v1(doc), {}).camera(doc.cameras[0])["sensors"][0]
    assert sensor["track"] == 0, "a client reads it, so it can send it back"
    with pytest.raises(ValidationError, match="sets track, which picks what re-encoded"):
        stack(capture("lobby", track="streamid=2"))
    with pytest.raises(ValidationError, match="are for capture programs only"):
        ReplaySpec(name="r", source=Path("x.pcap"), port=8601, track=0)
    with pytest.raises(ValidationError, match="set internal"):
        ReplaySpec(name="l/c", source=Path("x.pcap"), port=8600, capture=True, path="a", track=1)


def test_admission_checks_the_track_derived_streams_decode(
    three_tracks: tuple[Path, Path],
) -> None:
    path, sdp = three_tracks
    files = {"source": str(path), "sdp": str(sdp)}

    def admit(track: Any) -> list[str]:
        doc = stack(capture("lobby", {"name": "main", "sensor": "cam"}, SUB, track=track, **files))
        return [f"{r.code}: {r.reason}" for r in _admit(doc)]

    assert admit(None) == [] and admit(2) == [] and admit("streamid=2") == []
    assert admit(1) == ["capture_no_video: track 1 is audio; derived streams decode video"]
    assert admit("streamid=9") == [
        "capture_no_video: the capture has no track 'streamid=9' (see vcam replay --list-tracks)"
    ]
    # A track the DESCRIBE listed but the recording never set up has no packets.
    from vcam.reconcile import _no_video

    tracks = replay_source.load(path, sdp_override=sdp).tracks
    silent = [tracks[0], replay_source.ReplayTrack(1, tracks[2].media)]
    replay = to_v1(stack(capture("lobby", {"name": "main", "sensor": "cam"}, SUB, track=1)))
    assert _no_video(replay.replays[0], silent) == "track 1 has no packets in the capture"


def test_a_route_with_a_track_serves_that_track_alone(
    server: Any, three_tracks: tuple[Path, Path]
) -> None:
    path, sdp = three_tracks
    source = replay_source.load(path, sdp_override=sdp)
    routes = (
        Route.build("lobby/all"),
        Route.build("lobby/second", track="streamid=2"),
        Route.build("lobby/missing", track=7),
    )
    server.add_program(Program(source, name="lobby/cam", routes=routes, epoch_ns=0))
    every = RtspClient("127.0.0.1", server.port, "lobby/all")
    second = RtspClient("127.0.0.1", server.port, "lobby/second")
    missing = RtspClient("127.0.0.1", server.port, "lobby/missing")
    try:
        assert every.request("DESCRIBE").body.decode().count("m=") == 3
        body = second.request("DESCRIBE").body.decode()
        assert body.count("m=") == 1
        assert "m=video 0 RTP/AVP 97" in body and "a=control:trackID=2" in body
        refused = second.request("SETUP", f"{second.url}/trackID=0", Transport="RTP/AVP/TCP")
        assert refused.status == 404
        setup = second.request(
            "SETUP", f"{second.url}/trackID=2", Transport="RTP/AVP/TCP;interleaved=4-5"
        )
        assert setup.status == 200
        second.request("PLAY")
        assert second.interleaved(1, channel=4)
        assert missing.request("DESCRIBE").status == 404
    finally:
        for client in (every, second, missing):
            client.close()


def test_the_capture_server_passes_the_track_to_its_route(tmp_path: Path) -> None:
    from vcam.capture_server import _routes

    (route,) = _routes({"routes": [{"path": "_vcam/a/b", "loopback_only": True, "track": 2}]})
    assert (route.loopback_only, route.track) == (True, 2)
