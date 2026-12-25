"""The thread that reads streams back, against the engine's own RTSP server."""

from __future__ import annotations

import contextlib
import socket
import threading
import time
from collections.abc import Callable, Iterator, Sequence
from itertools import pairwise
from pathlib import Path
from typing import Any

import pytest
import yaml

from captures import rtp_packet, rtp_series, write_udp_capture
from vcam import replay_source, stream_monitor
from vcam.config import parse_stack_text
from vcam.config_store import ConfigStore
from vcam.control import Controller
from vcam.control_v2 import V2Views
from vcam.model_v2 import StackV2, to_v1
from vcam.rtsp_client import RtspClient, RtspClientError
from vcam.rtsp_messages import RtspMessage, RtspStreamParser, build_interleaved
from vcam.rtsp_replay import Program, ReplayServer, Route
from vcam.sdp import parse
from vcam.stream_meter import Format, StreamMeter, Track
from vcam.stream_monitor import StreamMonitor, Target
from vcam.supervisor import Supervisor

KEY = (8600, "lobby/main")


def wait_for(condition: Callable[[], Any], timeout: float = 8.0) -> Any:
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        if found := condition():
            return found
        time.sleep(0.02)
    return condition()


@pytest.fixture
def server(tmp_path: Path) -> Iterator[ReplayServer]:
    path = tmp_path / "cam.pcap"
    write_udp_capture(path, packets=rtp_series(100), interval=0.01)
    server = ReplayServer(host="127.0.0.1", port=0)
    server.start()
    routes = (
        Route.build("lobby/main"),
        Route.build("lobby/locked", "ann", "s3cret"),
    )
    server.add_program(
        Program(
            replay_source.load(path), name="lobby/cam", routes=routes, epoch_ns=time.monotonic_ns()
        )
    )
    yield server
    server.shutdown()


@pytest.fixture
def monitor() -> Iterator[StreamMonitor]:
    monitor = StreamMonitor()
    yield monitor
    monitor.close()


def url(server: ReplayServer, path: str = "lobby/main") -> str:
    return f"rtsp://127.0.0.1:{server.port}/{path}"


def measured(monitor: StreamMonitor, key: tuple[int, str] = KEY) -> dict[str, Any]:
    return monitor.measures().get(key) or {}


def test_a_stream_is_measured_and_its_reading_is_no_reader(
    server: ReplayServer, monitor: StreamMonitor
) -> None:
    monitor.follow({KEY: Target(url(server))})
    # 100 packets/s, each its own frame; a loaded test machine sends some late.
    assert wait_for(lambda: abs((measured(monitor).get("fps") or 0) - 100) < 10, timeout=15)
    found = measured(monitor)
    assert found["bitrate"] == pytest.approx(found["fps"] * 40 * 8, rel=0.01)
    assert (found["codec"], found["profile"]) == ("H264", "Constrained Baseline")
    assert (found["missing_packets"], found["timestamp_jumps"]) == (0, {"back": 0, "ahead": 0})
    assert server.clean_readers("lobby/cam") == []
    assert (server.readers("lobby/cam"), server.readers_by_path("lobby/cam")) == (0, {})
    assert server.history.clients() == {}


def test_credentials_are_given(server: ReplayServer, monitor: StreamMonitor) -> None:
    locked, refused = (1, "locked"), (1, "refused")
    target = Target(url(server, "lobby/locked"), "ann", "s3cret")
    monitor.follow({locked: target, refused: Target(target.url, "ann", "wrong")})
    assert "s3cret" not in repr(target)
    assert wait_for(lambda: measured(monitor, locked).get("fps"))
    assert monitor.measures()[refused] is None


def test_a_stream_that_stops_is_unknown_then_goes_on(
    server: ReplayServer, monitor: StreamMonitor
) -> None:
    monitor.follow({KEY: Target(url(server))})
    before = wait_for(lambda: measured(monitor).get("fps") and measured(monitor))
    monitor.follow({KEY: Target(url(server), published=False)})
    assert wait_for(lambda: measured(monitor)["fps"] is None)
    stopped = measured(monitor)["frames"]
    assert stopped >= before["frames"]
    monitor.follow({KEY: Target(url(server), generation=2)})
    assert wait_for(lambda: measured(monitor)["fps"])
    assert measured(monitor)["frames"] > stopped
    assert measured(monitor)["since"] == before["since"]
    monitor.follow({})
    assert wait_for(lambda: monitor.measures() == {})


def test_a_connection_that_ends_is_opened_again(
    server: ReplayServer, monitor: StreamMonitor, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(stream_monitor, "RETRY_DELAY", 0.1)
    monitor.follow({KEY: Target(url(server))})
    before = wait_for(lambda: measured(monitor).get("fps") and measured(monitor))
    program = server.programs["lobby/cam"]
    for connection in server._connections_of(program):
        connection.disconnect()
    assert wait_for(lambda: measured(monitor)["frames"] > before["frames"] + 150)


def test_a_stream_that_breaks_the_measures_costs_only_itself(
    server: ReplayServer, monitor: StreamMonitor, monkeypatch: pytest.MonkeyPatch
) -> None:
    real = stream_monitor._open

    def opened(target: Target) -> stream_monitor.Opened:
        sock, rest, track = real(target)
        broken = {96: Format("H264", 0)} if target.generation == 13 else track.formats
        return sock, rest, Track(track.channel, broken)

    monkeypatch.setattr(stream_monitor, "_open", opened)
    monitor.follow({(1, "breaks"): Target(url(server), generation=13), KEY: Target(url(server))})
    before = wait_for(lambda: measured(monitor).get("fps") and measured(monitor))
    assert wait_for(lambda: measured(monitor)["frames"] > before["frames"])
    assert measured(monitor, (1, "breaks"))["fps"] is None


# -- a server that does as it is told ---------------------------------------------

SDP = """\
v=0
m=audio 0 RTP/AVP 0
a=control:audio
m=video 0 RTP/AVP 96
a=rtpmap:96 H264/90000
a=control:video
"""


class ScriptedServer:
    """Answers RTSP requests, then sends ``writes`` right behind its reply to PLAY."""

    def __init__(self, writes: Sequence[bytes] = (), sdp: str = SDP) -> None:
        self.writes, self.sdp = writes, sdp
        self.requests: list[str] = []
        self.received = b""
        """What came after PLAY."""
        self.connections = 0
        self._listener = socket.create_server(("127.0.0.1", 0))
        self.url = f"rtsp://127.0.0.1:{self._listener.getsockname()[1]}/cam"
        self._thread = threading.Thread(target=self._serve, name="vcam-test-server", daemon=True)
        self._thread.start()

    def __enter__(self) -> ScriptedServer:
        return self

    def __exit__(self, *_: object) -> None:
        with contextlib.suppress(OSError):
            self._listener.shutdown(socket.SHUT_RDWR)
        self._listener.close()
        self._thread.join(timeout=5)

    def _serve(self) -> None:
        # One connection at a time: the monitor opens another only after the last.
        while True:
            try:
                connection, _ = self._listener.accept()
            except OSError:
                return
            self.connections += 1
            with connection, contextlib.suppress(OSError):
                self._answer(connection)

    def _answer(self, connection: socket.socket) -> None:
        connection.setsockopt(socket.IPPROTO_TCP, socket.TCP_NODELAY, 1)
        parser, playing = RtspStreamParser(), False
        while data := connection.recv(4096):
            if playing:
                self.received += data
                continue
            for request in parser.feed(data):
                assert isinstance(request, RtspMessage)
                method, uri, _ = request.start_line.split()
                self.requests.append(f"{method} {uri.rpartition('/')[2]}")
                body = self.sdp.replace("\n", "\r\n") if method == "DESCRIBE" else ""
                headers = f"CSeq: {request.cseq}\r\nSession: 1\r\n"
                if method == "SETUP":
                    headers += f"Transport: {request.headers['transport']}\r\n"
                reply = f"RTSP/1.0 200 OK\r\n{headers}Content-Length: {len(body)}\r\n\r\n{body}"
                playing = method == "PLAY"
                first, *others = self.writes if playing and self.writes else (b"",)
                connection.sendall(reply.encode() + first)
                for write in others:
                    time.sleep(0.03)
                    connection.sendall(write)


def video(count: int, size: int = 1200) -> bytes:
    """``count`` frames of one packet each, on the channel of the second media block."""
    return b"".join(
        build_interleaved(
            2, rtp_packet(sequence=n, timestamp=n * 3600, payload=b"\x65" + bytes(size))
        )
        for n in range(count)
    )


def test_packets_cut_between_reads_are_all_measured(monitor: StreamMonitor) -> None:
    data, writes = video(40), [1216 + 700]  # The first read holds a frame and a half.
    while writes[-1] < len(data):
        writes.append(writes[-1] + 1777)
    cuts = [data[start:stop] for start, stop in pairwise([0, *writes])]
    with ScriptedServer(cuts) as camera:
        monitor.follow({KEY: Target(camera.url)})
        assert wait_for(lambda: measured(monitor).get("frames") == 40)
        assert (measured(monitor)["codec"], measured(monitor)["missing_packets"]) == ("H264", 0)
        assert camera.connections == 1
        assert camera.requests == ["DESCRIBE cam", "SETUP video", "PLAY cam"], "no audio"
        monitor.close()


def test_a_connection_is_handed_over_with_all_that_came() -> None:
    data = video(3)
    with ScriptedServer([data[:-500]]) as camera:
        client = RtspClient(camera.url)
        client.open(video_only=True)
        sock, rest = client.detach()
        with sock:
            while len(rest) < len(data) - 500:
                rest += sock.recv(4096)
        client.close()
    assert rest == data[:-500]


def test_a_stream_without_video_is_not_measured(monitor: StreamMonitor) -> None:
    with ScriptedServer(sdp=SDP.partition("m=video")[0]) as camera:
        with pytest.raises(RtspClientError, match="has no video"):
            RtspClient(camera.url).open(video_only=True)
        monitor.follow({KEY: Target(camera.url)})
        assert wait_for(lambda: KEY in monitor.measures())
        assert monitor.measures()[KEY] is None
        monitor.close()


def test_a_silent_stream_is_kept_and_holds_nobody_up(
    server: ReplayServer, monitor: StreamMonitor, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(stream_monitor, "KEEPALIVE_INTERVAL", 0.2)
    silent = (1, "silent")
    with ScriptedServer() as camera:
        monitor.follow({silent: Target(camera.url), KEY: Target(url(server))})
        assert wait_for(lambda: measured(monitor, silent).get("fps") == 0.0)
        # Longer than the client's timeout: a reading that waited would end here.
        time.sleep(3.5)
        assert (measured(monitor, silent)["fps"], camera.connections) == (0.0, 1)
        assert measured(monitor)["fps"] > 60
        monitor.close()
    # An empty receiver report on the RTCP channel, again and again.
    report = b"$\x03\x00\x08\x80\xc9\x00\x01" + bytes(4)
    assert camera.received.startswith(report * 5)
    assert camera.received.replace(report, b"") == b""


def test_a_stream_that_is_not_there_yet_is_tried_again(
    server: ReplayServer, monitor: StreamMonitor, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(stream_monitor, "RETRY_DELAY", 0.1)
    monitor.follow({KEY: Target(url(server, "late/main"))})
    assert wait_for(lambda: KEY in monitor.measures())
    assert monitor.measures()[KEY] is None
    program = Program(
        server.programs["lobby/cam"].source,
        name="late/cam",
        routes=(Route.build("late/main"),),
        epoch_ns=time.monotonic_ns(),
    )
    server.add_program(program)
    assert wait_for(lambda: measured(monitor).get("fps"))


def test_a_thread_that_fails_is_replaced(
    server: ReplayServer, monitor: StreamMonitor, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(stream_monitor, "RESTART_DELAY", 0.1)
    targets = {KEY: Target(url(server))}
    monitor.follow(targets)
    assert wait_for(lambda: measured(monitor).get("fps"))
    with monkeypatch.context() as broken:
        broken.setattr(StreamMeter, "sample", lambda *_, **__: 1 / 0)
        assert wait_for(lambda: monitor.measures() == {}), "old figures are not current ones"
    assert wait_for(lambda: (monitor.follow(targets), measured(monitor).get("fps"))[1])


def test_a_clock_rate_of_zero_is_not_believed() -> None:
    media = parse("m=video 0 RTP/AVP 96\r\na=rtpmap:96 H264/0\r\n").media[0]
    assert stream_monitor._format(media, 96) == Format("H264", 90000)


def test_nothing_there_and_a_server_that_hangs_leave_the_others_alone(
    server: ReplayServer, monitor: StreamMonitor
) -> None:
    with socket.create_server(("127.0.0.1", 0)) as hangs:
        port = hangs.getsockname()[1]
        gone, stuck = (1, "gone"), (2, "stuck")
        monitor.follow(
            {
                gone: Target(url(server, "nothing/here")),
                stuck: Target(f"rtsp://127.0.0.1:{port}/stuck"),
                KEY: Target(url(server)),
            }
        )
        assert wait_for(lambda: measured(monitor).get("fps"))
        assert monitor.measures()[gone] is None
        assert monitor.measures()[stuck] is None
        started = time.monotonic()
        monitor.close()
        assert time.monotonic() - started < 2


def test_closing_ends_the_thread_and_the_connections(server: ReplayServer) -> None:
    monitor = StreamMonitor()
    monitor.follow({KEY: Target(url(server))})
    program = server.programs["lobby/cam"]
    assert wait_for(lambda: server._connections_of(program))
    monitor.close()
    assert wait_for(lambda: not server._connections_of(program))
    monitor.follow({KEY: Target(url(server))})
    time.sleep(0.2)
    assert not server._connections_of(program)


# -- which streams, and where they show ------------------------------------------

STACK = """\
version: 2
server: {auth: {username: reader, password: private-example}}
control: {enabled: true, port: 0}
cameras:
  - id: gate
    auth: {username: ann, password: s3cret}
    sensors: [{id: cam, source: gate.mp4}]
    streams: [{name: main, sensor: cam}]
  - id: lobby
    sensors: [{id: cam, source: lobby.pcap}]
    streams: [{name: main, sensor: cam}, {name: sub, sensor: cam, video: {bitrate: 1M}}]
  - id: door
    enabled: false
    sensors: [{id: cam, source: door.mp4}]
    streams: [{name: main, sensor: cam}]
"""
MEASURED = {"fps": 25.0, "bitrate": 2_000_000}
LIVE = {
    "engine": "running",
    "cameras": [
        {"port": 8554, "name": "gate/main", "state": "running", "generation": 3},
        {"port": 8554, "name": "lobby/sub", "state": "restarting", "generation": 1},
    ],
    "replays": [{"port": 8600, "name": "lobby/cam", "state": "running"}],
    "streams": {(8554, "gate/main"): MEASURED, (8554, "lobby/sub"): None},
}


def test_every_stream_of_the_enabled_cameras_is_followed() -> None:
    doc = StackV2.model_validate(yaml.safe_load(STACK))
    views = V2Views(doc, to_v1(doc), LIVE, host="cams.local")
    assert views.stream_targets() == {
        (8554, "gate/main"): Target(
            "rtsp://127.0.0.1:8554/gate/main", "ann", "s3cret", generation=3
        ),
        (8600, "lobby/main"): Target(
            "rtsp://127.0.0.1:8600/lobby/main", "reader", "private-example"
        ),
        (8554, "lobby/sub"): Target(
            "rtsp://127.0.0.1:8554/lobby/sub",
            "reader",
            "private-example",
            generation=1,
            published=False,
        ),
    }


def test_the_measures_show_in_the_streams_state() -> None:
    doc = StackV2.model_validate(yaml.safe_load(STACK))
    views = V2Views(doc, to_v1(doc), LIVE)
    shown = {
        f"{camera['id']}/{stream['name']}": stream["metrics"]
        for camera in views.cameras()
        for stream in camera["state"]["streams"]
    }
    assert shown == {
        "gate/main": MEASURED,
        "lobby/main": None,
        "lobby/sub": None,
        "door/main": None,
    }


@pytest.mark.parametrize("on", [True, False])
def test_a_setting_turns_the_measures_off(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, on: bool
) -> None:
    monkeypatch.setenv("VCAM_STATE_DIR", str(tmp_path / "state"))
    config = tmp_path / "cameras.yaml"
    text = STACK if on else STACK.replace("port: 0", "port: 0, stream_metrics: false")
    revision = ConfigStore(config).commit(text, expected_revision=None).revision
    stack = parse_stack_text(text, config)
    runtime = Supervisor(stack, None, work_dir=tmp_path / "runtime")
    controller = Controller(
        runtime, config, effective=lambda s: s, spec=stack.control, revision=revision
    )
    followed: list[dict[Any, Target]] = []
    monkeypatch.setattr(StreamMonitor, "follow", lambda self, targets: followed.append(targets))
    monkeypatch.setattr(StreamMonitor, "measures", lambda self: {(8554, "gate/main"): MEASURED})
    controller.tick(runtime)
    try:
        assert [len(targets) for targets in followed] == ([3] if on else [])
        views, _ = controller.v2_views()
        assert views.cameras()[0]["state"]["streams"][0]["metrics"] == (MEASURED if on else None)
    finally:
        controller.withdraw_discovery()
