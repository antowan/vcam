"""What the engine's RTSP server measures of its readers (capability ``reader-metrics``).

The parser and the history alone, then a real server and readers that send
receiver reports over TCP-interleaved and UDP, leave and come back.
"""

from __future__ import annotations

import errno
import socket
import time
from collections.abc import Iterator
from pathlib import Path

import pytest

from captures import rtp_series, write_udp_capture
from test_rtsp_replay import RtspClient
from vcam import replay_source
from vcam.capture_server import CaptureServer, read_json, write_json
from vcam.netfaults import NetworkFaults
from vcam.reader_stats import ReaderHistory, ReaderStats, parse_receiver_report
from vcam.rtsp_messages import RtspMessage, build_interleaved
from vcam.rtsp_relay import RelayFeed, RelayProgram, Upstream
from vcam.rtsp_replay import (
    Connection,
    Program,
    ReaderLink,
    ReplayServer,
    Route,
    _RtspHandler,
    _Transport,
)

#: 100 packets/s, looping: a known stream to count.
PACKETS = 100
INTERVAL = 0.01


def block(*, lost: int = 0, fraction: int = 0, jitter: int = 0, ssrc: int = 1) -> bytes:
    return (
        ssrc.to_bytes(4, "big")
        + bytes([fraction])
        + lost.to_bytes(3, "big", signed=True)
        + bytes(4)  # highest sequence number received
        + jitter.to_bytes(4, "big")
        + bytes(8)  # LSR, DLSR
    )


def rtcp(kind: int, body: bytes, count: int = 0) -> bytes:
    return bytes([0x80 | count, kind]) + (len(body) // 4).to_bytes(2, "big") + body


def receiver_report(*blocks: bytes) -> bytes:
    """A receiver report as readers send it: compound, with an SDES after it."""
    return rtcp(201, bytes(4) + b"".join(blocks), len(blocks)) + rtcp(202, bytes(8), 1)


def wait_for(condition, timeout: float = 5.0) -> bool:
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        if condition():
            return True
        time.sleep(0.02)
    return bool(condition())


# -- receiver reports -------------------------------------------------------------


def test_a_receiver_report_gives_loss_and_jitter() -> None:
    report = parse_receiver_report(receiver_report(block(lost=12, fraction=64, jitter=900)))
    assert report is not None
    assert (report.lost, report.loss, report.jitter) == (12, 25.0, 900)


def test_a_sender_report_with_a_reception_block_counts_too() -> None:
    data = rtcp(200, bytes(24) + block(lost=3, fraction=128, jitter=5), 1)
    report = parse_receiver_report(data)
    assert report is not None
    assert (report.lost, report.loss, report.jitter) == (3, 50.0, 5)


def test_a_negative_loss_is_no_loss() -> None:
    """VLC and GStreamer report -1 on a clean link."""
    report = parse_receiver_report(receiver_report(block(lost=-1)))
    assert report is not None and report.lost == 0


@pytest.mark.parametrize(
    "data",
    [
        b"",
        b"\x80",
        bytes(40),
        rtcp(202, bytes(8), 1),
        rtcp(201, bytes(4)),
        receiver_report(block(lost=5))[:20],
        rtcp(201, bytes(4), 3),
    ],
    ids=["empty", "short", "not-rtcp", "sdes", "no-block", "cut-short", "missing-blocks"],
)
def test_what_holds_no_report_is_unknown_not_zero(data: bytes) -> None:
    assert parse_receiver_report(data) is None
    stats = ReaderStats()
    stats.set_up(0, "udp", 90000)
    stats.reported(0, data)
    assert stats.as_dict()["report"] is None


def test_a_track_described_with_no_clock_rate_still_reports() -> None:
    stats = ReaderStats()
    stats.set_up(0, "tcp", 0)
    stats.reported(0, receiver_report(block(jitter=900)))
    assert stats.as_dict()["report"]["jitter_ms"] == 10.0


def test_a_readers_tracks_add_up_to_one_report() -> None:
    stats = ReaderStats()
    stats.set_up(0, "tcp", 90000)
    stats.set_up(1, "tcp", 8000)
    stats.reported(0, receiver_report(block(lost=4, fraction=128, jitter=900)))
    stats.reported(1, receiver_report(block(lost=1, jitter=160)))
    stats.reported(7, receiver_report(block(lost=99)))  # a track it never set up
    report = stats.as_dict()["report"]
    assert report["at"] == pytest.approx(time.time(), abs=5)
    # 900 units of 90 kHz are 10 ms, 160 of 8 kHz are 20 ms: the worst is kept.
    assert {k: v for k, v in report.items() if k != "at"} == {
        "lost": 5,
        "loss": 50.0,
        "jitter_ms": 20.0,
    }


# -- history ---------------------------------------------------------------------


def test_the_history_tells_a_reconnection_from_a_second_reader() -> None:
    history = ReaderHistory()
    history.connected("gate", "10.0.0.9")
    history.connected("gate", "10.0.0.9")
    (client,) = history.clients()["gate"]
    assert (client["connected"], client["reconnections"]) == (2, 0), "side by side"
    assert client["last_disconnected_at"] is None
    history.disconnected("gate", "10.0.0.9", 1)
    (client,) = history.clients()["gate"]
    assert client["reconnections"] == 0, "the other one was there all along"
    history.connected("gate", "10.0.0.9")
    history.connected("gate", "10.0.0.9")
    (client,) = history.clients()["gate"]
    assert client["address"] == "10.0.0.9"
    assert (client["connected"], client["disconnections"], client["reconnections"]) == (3, 1, 1)
    assert client["last_disconnected_at"] == pytest.approx(time.time(), abs=5)
    assert "door" not in history.clients()


def test_a_reader_back_before_its_old_connection_is_known_lost_reconnected() -> None:
    history = ReaderHistory()
    old = history.connected("gate", "10.0.0.9")
    new = history.connected("gate", "10.0.0.9")
    history.disconnected("gate", "10.0.0.9", old, unnoticed=65)
    (client,) = history.clients()["gate"]
    assert (client["connected"], client["disconnections"], client["reconnections"]) == (1, 1, 1)
    # Gone for good this time: nothing newer took its place.
    history.disconnected("gate", "10.0.0.9", new, unnoticed=65)
    (client,) = history.clients()["gate"]
    assert (client["connected"], client["disconnections"], client["reconnections"]) == (0, 2, 1)


def test_a_reader_that_was_there_all_along_is_no_return(monkeypatch: pytest.MonkeyPatch) -> None:
    now = 1000.0
    monkeypatch.setattr("vcam.reader_stats.time.monotonic", lambda: now)
    history = ReaderHistory()
    lost = history.connected("gate", "10.0.0.9")
    history.connected("gate", "10.0.0.9")
    now += 66
    history.disconnected("gate", "10.0.0.9", lost, unnoticed=65)
    assert history.clients()["gate"][0]["reconnections"] == 0


def test_the_history_forgets_who_left_longest_ago_and_nobody_connected() -> None:
    history = ReaderHistory(limit=3)
    for address in ("stays", "a", "b"):
        history.connected("gate", address)
    # a came first and leaves last.
    for address in ("b", "a"):
        history.disconnected("gate", address, 1)
    history.connected("gate", "c")
    assert [client["address"] for client in history.clients()["gate"]] == ["a", "c", "stays"]


# -- on the wire -----------------------------------------------------------------


@pytest.fixture
def capture_file(tmp_path: Path) -> Path:
    path = tmp_path / "cam.pcap"
    write_udp_capture(path, packets=rtp_series(PACKETS), interval=INTERVAL)
    return path


@pytest.fixture
def server(capture_file: Path) -> Iterator[ReplayServer]:
    server = ReplayServer(host="127.0.0.1", port=0)
    server.start()
    server.add_program(
        Program(
            replay_source.load(capture_file),
            name="lobby/cam",
            routes=(
                Route.build("lobby/main"),
                Route.build("lobby/main-net", faults=NetworkFaults(loss=50, seed=3)),
            ),
            epoch_ns=time.monotonic_ns(),
        )
    )
    yield server
    server.shutdown()


def play(server: ReplayServer, path: str, transport: str) -> RtspClient:
    client = RtspClient("127.0.0.1", server.port, path)
    assert client.request("SETUP", f"{client.url}/trackID=0", Transport=transport).status == 200
    assert client.request("PLAY").status == 200
    return client


def play_tcp(server: ReplayServer, path: str = "lobby/main") -> RtspClient:
    return play(server, path, "RTP/AVP/TCP;interleaved=0-1")


def test_a_tcp_readers_packets_bytes_and_report(server: ReplayServer) -> None:
    client = play_tcp(server)
    try:
        packets = client.interleaved(50)
        # The count follows the packet: the last ones may not be in it yet.
        assert wait_for(lambda: int(str(server.clean_readers("lobby/cam")[0]["packets"])) >= 50)
        (reader,) = server.clean_readers("lobby/cam")
        host, port = client.socket.getsockname()
        assert (reader["path"], reader["peer"]) == ("lobby/main", f"{host}:{port}")
        assert reader["transport"] == "tcp"
        assert reader["connected_at"] == pytest.approx(time.time(), abs=5)
        # Every packet of the capture has the same size; the next may be half counted.
        size, late = len(packets[0]), int(str(reader["packets"]))
        assert reader["bytes"] in {size * late, size * (late - 1), size * (late + 1)}
        assert reader["report"] is None, "no report yet: unknown"
        # On the RTCP channel; the same bytes on the RTP one are not a report.
        client.socket.sendall(build_interleaved(0, receiver_report(block(lost=99))))
        client.socket.sendall(build_interleaved(1, receiver_report(block(lost=7, jitter=450))))
        assert wait_for(lambda: server.clean_readers("lobby/cam")[0]["report"] is not None)
        report = server.clean_readers("lobby/cam")[0]["report"]
        assert isinstance(report, dict)
        assert (report["lost"], report["loss"], report["jitter_ms"]) == (7, 0.0, 5.0)
        assert client.request("GET_PARAMETER").status == 200, "requests still get through"
    finally:
        client.close()


def test_a_udp_readers_report_comes_to_the_rtcp_port(server: ReplayServer) -> None:
    with (
        socket.socket(socket.AF_INET, socket.SOCK_DGRAM) as rtp_socket,
        socket.socket(socket.AF_INET, socket.SOCK_DGRAM) as rtcp_socket,
    ):
        rtp_socket.bind(("127.0.0.1", 0))
        rtp_socket.settimeout(5)
        port = rtp_socket.getsockname()[1]
        client = RtspClient("127.0.0.1", server.port, "lobby/main")
        try:
            setup = client.request(
                "SETUP",
                f"{client.url}/trackID=0",
                Transport=f"RTP/AVP;unicast;client_port={port}-{port + 1}",
            )
            rtcp_port = int(setup.headers["transport"].rpartition("-")[2])
            assert client.request("PLAY").status == 200
            rtp_socket.recv(2048)
            rtcp_socket.sendto(b"noise", ("127.0.0.1", rtcp_port))
            rtcp_socket.sendto(
                receiver_report(block(lost=2, fraction=32, jitter=90)), ("127.0.0.1", rtcp_port)
            )
            assert wait_for(lambda: server.clean_readers("lobby/cam")[0]["report"] is not None)
            (reader,) = server.clean_readers("lobby/cam")
            assert reader["transport"] == "udp"
            report = reader["report"]
            assert isinstance(report, dict)
            assert (report["lost"], report["loss"], report["jitter_ms"]) == (2, 12.5, 1.0)
        finally:
            client.close()


def test_a_faulted_reader_counts_what_was_really_sent(server: ReplayServer) -> None:
    client = play_tcp(server, "lobby/main-net")
    try:
        client.interleaved(30)
        assert server.clean_readers("lobby/cam") == []

        def settled() -> bool:
            (reader,) = server.faulted_readers("lobby/cam")
            return reader["packets"] == reader["sent"]  # between two packets

        assert wait_for(settled), "not the packets its faults dropped"
        (reader,) = server.faulted_readers("lobby/cam")
        assert int(str(reader["lost"])) > 5
        assert int(str(reader["packets"])) < int(str(reader["received"]))
        assert reader["transport"] == "tcp"
    finally:
        client.close()


def test_a_reader_that_leaves_and_comes_back(server: ReplayServer) -> None:
    def client_of(path: str) -> dict[str, object]:
        found = server.history.clients().get(path)
        return found[0] if found else {}

    probe = RtspClient("127.0.0.1", server.port, "lobby/main")
    assert probe.request("DESCRIBE").status == 200
    probe.close()
    first = play_tcp(server)
    assert client_of("lobby/main")["connected"] == 1
    first.interleaved(60)
    (before,) = server.clean_readers("lobby/cam")
    # PLAY again on the same connection is still one reader.
    assert first.request("PLAY").status == 200
    assert client_of("lobby/main")["connected"] == 1
    first.close()
    assert wait_for(lambda: client_of("lobby/main")["connected"] == 0)
    assert client_of("lobby/main")["disconnections"] == 1, "a DESCRIBE alone is no reader"
    second = play_tcp(server)
    try:
        client = client_of("lobby/main")
        assert (client["connected"], client["reconnections"]) == (1, 1)
        assert client_of("lobby/main-net") == {}
        # Its counters start again: they are the connection's.
        (after,) = server.clean_readers("lobby/cam")
        assert float(str(after["connected_at"])) > float(str(before["connected_at"]))
        assert int(str(after["packets"])) < 50
    finally:
        second.close()


def test_the_engines_own_reads_are_no_client(server: ReplayServer) -> None:
    client = RtspClient("127.0.0.1", server.port, "lobby/main")
    transport = "RTP/AVP/TCP;interleaved=0-1"
    setup = client.request(
        "SETUP", f"{client.url}/trackID=0", Transport=transport, User_Agent="vcam-engine"
    )
    assert setup.status == 200
    assert client.request("PLAY", User_Agent="vcam-engine").status == 200
    client.interleaved(1)
    assert len(server.clean_readers("lobby/cam")) == 1, "it does receive the stream"
    client.close()
    assert wait_for(lambda: server.clean_readers("lobby/cam") == [])
    assert server.history.clients() == {}


def test_a_derived_streams_read_is_no_client(capture_file: Path) -> None:
    server = ReplayServer(host="127.0.0.1", port=0)
    server.start()
    routes = (Route.build("_vcam/lobby/cam", loopback_only=True),)
    server.add_program(Program(replay_source.load(capture_file), name="lobby/cam", routes=routes))
    try:
        client = play_tcp(server, "_vcam/lobby/cam")
        client.interleaved(1)
        client.close()
        assert wait_for(lambda: server.readers("lobby/cam") == 0)
        assert server.history.clients() == {}
    finally:
        server.shutdown()


def test_only_a_local_reader_can_be_the_engine(server: ReplayServer) -> None:
    left, right = socket.socketpair()
    with left, right:
        options = RtspMessage("OPTIONS * RTSP/1.0", {"user-agent": "vcam-engine"})
        for peer, internal in (("10.0.0.9:5555", False), ("127.0.0.1:5555", True)):
            connection = Connection(left, server, peer)
            server.handle_message(connection, options)
            assert connection.internal is internal


def test_rtcp_is_not_counted(server: ReplayServer) -> None:
    left, right = socket.socketpair()
    with left, right:
        connection = Connection(left, server, "127.0.0.1:5555")
        program = server.programs["lobby/cam"]
        track = program.tracks(program.routes[0])[0]
        connection.set_up(track, _Transport(), "udp")
        sent: list[bytes] = []
        connection.transports[0].send_rtp = sent.append  # type: ignore[method-assign]
        connection.transports[0].send_rtcp = sent.append  # type: ignore[method-assign]
        link = ReaderLink(connection, program)
        packet, report = rtp_series(1)[0], receiver_report(block())
        link.send(0, packet, 0.0)
        link.send(0, report, 0.0)  # recorded among a capture's RTP
        link.send(0, report, 0.0, rtcp=True)  # relayed
        assert sent == [packet, report, report]
        assert (connection.stats.packets, connection.stats.octets) == (1, len(packet))


@pytest.mark.parametrize(
    ("error", "transport", "vanished"),
    [
        (TimeoutError(errno.ETIMEDOUT, "probes unanswered"), "udp", True),
        (OSError(errno.EHOSTUNREACH, "no route"), "tcp", True),
        (ConnectionResetError(errno.ECONNRESET, "rebooted"), "udp", True),
        (ConnectionResetError(errno.ECONNRESET, "closed unread"), "tcp", False),
    ],
)
def test_a_lost_link_ends_the_reader_at_once(
    server: ReplayServer, error: OSError, transport: str, vanished: bool
) -> None:
    """The system's ETIMEDOUT is a TimeoutError too: not the half second between two looks."""

    class Lost:
        reads = 0

        def recv(self, size: int) -> bytes:
            self.reads += 1
            (connection,) = server._connections
            connection.stats.transport = transport
            connection.played_path = "lobby/main"
            connection.client_number = server.history.connected("lobby/main", "10.0.0.9")
            server.history.connected("lobby/main", "10.0.0.9")  # back already
            raise error

        def __getattr__(self, name: str) -> object:
            return lambda *_: None

    sock = Lost()
    _RtspHandler(sock, ("10.0.0.9", 5555), server._server)
    assert sock.reads == 1
    (client,) = server.history.clients()["lobby/main"]
    assert (client["connected"], client["disconnections"]) == (1, 1)
    assert client["reconnections"] == int(vanished)


def test_a_vanished_reader_is_probed_for(server: ReplayServer) -> None:
    client = play_tcp(server)
    try:
        (connection,) = server._connections
        sock = connection.socket
        assert sock.getsockopt(socket.SOL_SOCKET, socket.SO_KEEPALIVE)
        idle = getattr(socket, "TCP_KEEPIDLE", None) or socket.TCP_KEEPALIVE
        waits = [
            sock.getsockopt(socket.IPPROTO_TCP, option)
            for option in (idle, socket.TCP_KEEPINTVL, socket.TCP_KEEPCNT)
        ]
        assert waits[0] + waits[1] * waits[2] <= 60
    finally:
        client.close()


def test_a_reader_hung_up_on_leaves_once(capture_file: Path) -> None:
    """At the end of a capture played once, both threads let go of the connection."""
    server = ReplayServer(
        replay_source.load(capture_file), host="127.0.0.1", port=0, loop=False, speed=10
    )
    server.start()
    try:
        client = play_tcp(server, "replay")
        assert wait_for(lambda: "replay" in server.history.clients())
        assert wait_for(lambda: server.history.clients()["replay"][0]["connected"] == 0)
        client.close()
        time.sleep(0.6)
        (seen,) = server.history.clients()["replay"]
        assert (seen["connected"], seen["disconnections"]) == (0, 1)
    finally:
        server.shutdown()


def test_a_relayed_copy_measures_its_readers(server: ReplayServer) -> None:
    relay = ReplayServer(host="127.0.0.1", port=0)
    relay.start()
    feed = RelayFeed(Upstream(f"rtsp://127.0.0.1:{server.port}/lobby/main"), name="gate")
    routes = (Route.build("gate/main", faults=NetworkFaults()),)
    relay.add_program(RelayProgram(feed, name="gate", routes=routes))
    try:
        client = play_tcp(relay, "gate/main")
        try:
            client.interleaved(20)
            client.socket.sendall(build_interleaved(1, receiver_report(block(jitter=9000))))
            assert wait_for(lambda: relay.faulted_readers("gate")[0]["report"] is not None)
            (reader,) = relay.faulted_readers("gate")
            report = reader["report"]
            assert isinstance(report, dict)
            assert report["jitter_ms"] == 100.0, "the upstream's clock rate"
            assert int(str(reader["packets"])) >= 20
        finally:
            client.close()
    finally:
        relay.shutdown()


def test_the_capture_server_reports_its_readers(tmp_path: Path, capture_file: Path) -> None:
    programs, status = tmp_path / "programs.json", tmp_path / "status.json"
    replay = ReplayServer(host="127.0.0.1", port=0)
    host = CaptureServer(replay, programs, status)
    spec = {"name": "lobby/cam", "source": str(capture_file), "routes": [{"path": "lobby/main"}]}
    write_json(programs, {"programs": [spec]})
    host.reload()
    replay.start()
    try:
        client = play_tcp(replay)
        client.interleaved(5)
        host.write_status()
        report = read_json(status)
        assert report is not None
        program = report["programs"]["lobby/cam"]
        assert [entry["transport"] for entry in program["connections"]] == ["tcp"]
        assert report["clients"]["lobby/main"][0]["connected"] == 1
        client.close()

        # Stopping the camera and starting it again keeps who read it.
        write_json(programs, {"programs": []})
        host.reload()
        assert "lobby/main" in host.status()["clients"]
        write_json(programs, {"programs": [spec]})
        host.reload()
        assert wait_for(lambda: replay.history.clients()["lobby/main"][0]["disconnections"] == 1)
    finally:
        replay.shutdown()
