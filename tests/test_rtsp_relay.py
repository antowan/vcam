"""The relay: a live stream read from another RTSP server and served again.

The upstream here is the engine's own RTSP server playing a capture, which
stands in for MediaMTX; the live test (``test_live_relay.py``) reads a real one.
"""

from __future__ import annotations

import itertools
import socket
import sys
import threading
import time
from collections.abc import Iterator
from pathlib import Path

import pytest

from captures import rtp_packet, rtp_series, write_udp_capture
from test_rtsp_replay import RtspClient
from vcam import replay_source, rtp, rtsp_relay, rtsp_replay
from vcam.capture_server import CaptureServer, read_json, write_json
from vcam.netfaults import NetworkFaults
from vcam.rtp_sender import PortRange
from vcam.rtsp_messages import InterleavedFrame
from vcam.rtsp_relay import RelayFeed, RelayProgram, Subscription, Upstream
from vcam.rtsp_replay import Program, ReplayServer, Route

PACKETS = 200
INTERVAL = 0.002


@pytest.fixture
def capture(tmp_path: Path) -> replay_source.ReplaySource:
    path = tmp_path / "cam.pcap"
    write_udp_capture(path, packets=rtp_series(PACKETS), interval=INTERVAL)
    return replay_source.load(path)


@pytest.fixture
def upstream(capture) -> Iterator[ReplayServer]:
    """The clean stream at ``gate/main``, as MediaMTX would serve it."""
    server = ReplayServer(host="127.0.0.1", port=0)
    server.start()
    publish(server, capture)
    yield server
    server.shutdown()


@pytest.fixture
def relay() -> Iterator[ReplayServer]:
    server = ReplayServer(host="127.0.0.1", port=0)
    server.start()
    yield server
    server.shutdown()


def publish(server: ReplayServer, capture, credentials: tuple[str, str] | None = None) -> None:
    server.add_program(
        Program(
            capture,
            name="gate/cam",
            routes=(Route.build("gate/main", *(credentials or (None, None))),),
            epoch_ns=time.monotonic_ns(),
        )
    )


def copy(
    relay: ReplayServer,
    upstream: ReplayServer,
    *,
    faults: NetworkFaults | None = None,
    linger: float = 10.0,
    credentials: tuple[str, str] | None = None,
    route_credentials: tuple[str, str] | None = None,
) -> RelayProgram:
    username, password = credentials or (None, None)
    feed = RelayFeed(
        Upstream(f"rtsp://127.0.0.1:{upstream.port}/gate/main", username, password),
        name="gate/main",
        linger=linger,
    )
    program = RelayProgram(
        feed,
        name="gate/main",
        routes=(Route.build("gate/main", *(route_credentials or (None, None)), faults=faults),),
    )
    relay.add_program(program)
    return program


def play_tcp(server: ReplayServer, path: str = "gate/main", **kwargs: str) -> RtspClient:
    client = RtspClient("127.0.0.1", server.port, path, **kwargs)
    assert client.request("DESCRIBE").status == 200
    setup = client.request(
        "SETUP", f"{client.url}/trackID=0", Transport="RTP/AVP/TCP;interleaved=0-1"
    )
    assert setup.status == 200
    assert client.request("PLAY").status == 200
    return client


def sequences(packets: list[bytes]) -> list[int]:
    headers = [rtp.parse(packet) for packet in packets]
    return [header.sequence for header in headers if header is not None]


def gaps(numbers: list[int]) -> int:
    return sum((b - a) % 65536 - 1 for a, b in itertools.pairwise(numbers) if b != a)


def wait_for(condition, timeout: float = 5.0) -> bool:
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        if condition():
            return True
        time.sleep(0.02)
    return condition()


def closed(client: RtspClient, timeout: float = 5.0) -> bool:
    """Whether the server hangs up on ``client`` within ``timeout``."""
    client.socket.settimeout(timeout)
    deadline = time.monotonic() + timeout
    try:
        while time.monotonic() < deadline:
            if not client.socket.recv(65536):
                return True
    except (TimeoutError, ConnectionResetError):
        return False
    return False


# -- the stream --------------------------------------------------------------------


def test_the_copy_is_the_upstream_stream_packet_for_packet(relay, upstream, capture) -> None:
    copy(relay, upstream)
    client = play_tcp(relay)
    try:
        packets = client.interleaved(400)
    finally:
        client.close()
    assert gaps(sequences(packets)) == 0
    recorded = {packet.data[12:] for packet in capture.tracks[0].packets}
    assert {packet[12:] for packet in packets} <= recorded


def test_the_copy_describes_the_upstream_with_its_own_controls(relay, upstream) -> None:
    copy(relay, upstream)
    client = RtspClient("127.0.0.1", relay.port, "gate/main")
    try:
        reply = client.request("DESCRIBE")
    finally:
        client.close()
    body = reply.body.decode()
    assert reply.status == 200
    assert reply.headers["content-base"] == f"rtsp://127.0.0.1:{relay.port}/gate/main/"
    assert "m=video 0 RTP/AVP 96" in body
    assert "a=control:trackID=0" in body
    assert "s=vcam relay" in body


def test_the_copy_adds_little_latency(relay, upstream) -> None:
    copy(relay, upstream)
    clean = play_tcp(upstream)
    relayed = play_tcp(relay)
    arrivals: dict[str, dict[int, float]] = {"clean": {}, "relayed": {}}

    def read(name: str, client: RtspClient) -> None:
        while len(arrivals[name]) < 600:
            frame = client._next(InterleavedFrame)
            header = rtp.parse(frame.payload)  # type: ignore[attr-defined]
            if header is not None:
                arrivals[name].setdefault(header.sequence, time.perf_counter())

    threads = [
        threading.Thread(target=read, args=("clean", clean)),
        threading.Thread(target=read, args=("relayed", relayed)),
    ]
    for thread in threads:
        thread.start()
    for thread in threads:
        thread.join(15)
    clean.close()
    relayed.close()
    shared = sorted(set(arrivals["clean"]) & set(arrivals["relayed"]))
    assert len(shared) > 300
    behind = sorted(arrivals["relayed"][s] - arrivals["clean"][s] for s in shared)
    # Loose on a loaded test machine: the deployment test measures the real figure.
    assert behind[len(behind) // 2] < 0.02, behind[len(behind) // 2]


def test_faults_apply_to_the_copy_only(relay, upstream) -> None:
    copy(relay, upstream, faults=NetworkFaults(loss=20, seed=4))
    clean, faulted = play_tcp(upstream), play_tcp(relay)
    try:
        assert gaps(sequences(clean.interleaved(300))) == 0
        assert 20 < gaps(sequences(faulted.interleaved(300))) < 160
        report = relay.faulted_readers("gate/main")
        assert report[0]["lost"] > 0
    finally:
        clean.close()
        faulted.close()


def test_a_reader_over_udp_gets_its_ports_from_the_range(upstream) -> None:
    relay = ReplayServer(host="127.0.0.1", port=0, udp_ports=PortRange(18700, 18709))
    relay.start()
    receiver = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
    receiver.bind(("127.0.0.1", 0))
    port = receiver.getsockname()[1]
    try:
        copy(relay, upstream)
        client = RtspClient("127.0.0.1", relay.port, "gate/main")
        assert client.request("DESCRIBE").status == 200
        setup = client.request(
            "SETUP", f"{client.url}/trackID=0", Transport=f"RTP/AVP;client_port={port}-{port + 1}"
        )
        server_port = int(setup.headers["transport"].split("server_port=")[1].split("-")[0])
        assert 18700 <= server_port <= 18708 and server_port % 2 == 0
        assert client.request("PLAY").status == 200
        receiver.settimeout(3)
        packets = [receiver.recvfrom(65536) for _ in range(100)]
        assert {source[1] for _, source in packets} == {server_port}
        assert gaps(sequences([data for data, _ in packets])) == 0
        client.close()
    finally:
        receiver.close()
        relay.shutdown()


# -- on demand, and the upstream's lifecycle ---------------------------------------


def test_the_upstream_is_read_only_while_the_copy_has_readers(relay, upstream) -> None:
    program = copy(relay, upstream, linger=0.3)
    time.sleep(0.3)
    assert upstream.readers("gate/cam") == 0
    assert program.feed.state["upstream"] == "idle"
    client = play_tcp(relay)
    assert client.interleaved(10)
    assert upstream.readers("gate/cam") == 1
    second = play_tcp(relay)
    assert second.interleaved(10)
    assert upstream.readers("gate/cam") == 1  # one upstream session for every reader
    client.close()
    second.close()
    assert wait_for(lambda: upstream.readers("gate/cam") == 0)
    assert wait_for(lambda: program.feed.state["upstream"] == "idle")
    again = play_tcp(relay)  # a reader after the upstream closed opens it again
    try:
        assert again.interleaved(10)
    finally:
        again.close()
    assert program.feed.sessions == 2


def test_a_relay_needs_an_rtsp_url() -> None:
    with pytest.raises(ValueError, match="rtsp://"):
        RelayFeed(Upstream("http://127.0.0.1/gate/main"))


def test_a_copy_whose_upstream_has_no_stream_answers_404(relay, upstream, monkeypatch) -> None:
    monkeypatch.setattr(rtsp_relay, "CONNECT_WAIT", 0.5)
    upstream.remove_program("gate/cam")
    copy(relay, upstream)
    client = RtspClient("127.0.0.1", relay.port, "gate/main")
    try:
        assert client.request("DESCRIBE").status == 404
    finally:
        client.close()


def test_the_readers_follow_the_upstream_through_a_restart(relay, upstream, capture) -> None:
    program = copy(relay, upstream)
    client = play_tcp(relay)
    assert client.interleaved(10)
    upstream.remove_program("gate/cam")  # the publisher goes away
    assert closed(client)  # as MediaMTX hangs up on the readers of the path
    client.close()
    publish(upstream, capture)  # and comes back
    again = play_tcp(relay)
    try:
        assert gaps(sequences(again.interleaved(100))) == 0
    finally:
        again.close()
    assert program.feed.sessions == 2


def test_a_slow_reader_holds_back_nobody(relay, upstream) -> None:
    copy(relay, upstream)
    stuck = RtspClient("127.0.0.1", relay.port, "gate/main")
    stuck.socket.setsockopt(socket.SOL_SOCKET, socket.SO_RCVBUF, 4096)
    assert stuck.request("DESCRIBE").status == 200
    stuck.request("SETUP", f"{stuck.url}/trackID=0", Transport="RTP/AVP/TCP;interleaved=0-1")
    stuck.request("PLAY")  # and never reads again
    reader = play_tcp(relay)
    try:
        assert gaps(sequences(reader.interleaved(1500))) == 0
    finally:
        reader.close()
        stuck.close()


@pytest.fixture
def heavy(tmp_path, monkeypatch) -> Iterator[ReplayServer]:
    """A clean stream of 2.8 MB/s, which fills a reader's socket buffers in a moment.

    The server's read poll is shortened, so a blocked reader outlasts it many times.
    """
    monkeypatch.setattr(rtsp_replay, "READ_TIMEOUT", 0.05)
    path = tmp_path / "heavy.pcap"
    packets = [
        rtp_packet(sequence=1000 + n, timestamp=90000 + 3000 * n, payload=bytes(1400))
        for n in range(PACKETS)
    ]
    write_udp_capture(path, packets=packets, interval=0.0005)
    server = ReplayServer(host="127.0.0.1", port=0)
    server.start()
    publish(server, replay_source.load(path))
    yield server
    server.shutdown()


def slow_drops(server: ReplayServer) -> int:
    (entry,) = server.faulted_readers("gate/main")
    dropped = entry["slow_drops"]
    assert isinstance(dropped, int)
    return dropped


def test_the_packets_a_slow_reader_loses_are_reported(relay, heavy, monkeypatch) -> None:
    """A reader that stops reading, then reads on, misses what its entry says and no more."""
    monkeypatch.setattr(rtsp_relay, "QUEUE_LIMIT", 50)
    program = copy(relay, heavy, faults=NetworkFaults())
    reader = play_tcp(relay)
    try:
        read = sequences(reader.interleaved(1))
        # It reads nothing: the socket buffers fill, then its queue in the relay.
        assert wait_for(lambda: slow_drops(relay) > 1000, timeout=20)
        # From here nothing more is dropped, however slow this machine is, so
        # the count stands still while the reader reads past its last gap.
        (subscription,) = program.feed._subscribers
        subscription.limit = sys.maxsize
        lost = slow_drops(relay)

        def caught_up() -> bool:
            read.extend(sequences(reader.interleaved(500)))
            return gaps(read) >= lost

        assert wait_for(caught_up, timeout=20)
        read.extend(sequences(reader.interleaved(500)))
        assert gaps(read) == slow_drops(relay)
    finally:
        reader.close()


def test_a_reader_of_a_capture_that_pauses_misses_nothing(heavy) -> None:
    reader = play_tcp(heavy)
    try:
        read = sequences(reader.interleaved(1))
        time.sleep(3)  # longer than the socket buffers hold, and than many read polls
        read += sequences(reader.interleaved(8000))
        assert gaps(read) == 0
    finally:
        reader.close()


def test_a_reader_that_takes_nothing_for_long_is_disconnected(relay, heavy, monkeypatch) -> None:
    monkeypatch.setattr(rtsp_replay, "WRITE_TIMEOUT", 0.3)
    copy(relay, heavy, faults=NetworkFaults())
    reader = play_tcp(relay)
    try:
        assert relay.readers("gate/main") == 1
        assert wait_for(lambda: relay.readers("gate/main") == 0, timeout=20)
    finally:
        reader.close()


# -- authentication ---------------------------------------------------------------


def test_the_copy_asks_for_its_routes_credentials(relay, upstream) -> None:
    copy(relay, upstream, route_credentials=("viewer", "secret"))
    anonymous = RtspClient("127.0.0.1", relay.port, "gate/main")
    try:
        assert anonymous.request("DESCRIBE").status == 401
    finally:
        anonymous.close()
    client = play_tcp(relay, credentials="viewer:secret")
    try:
        assert client.interleaved(10)
    finally:
        client.close()


def test_the_relay_reads_a_protected_upstream_with_its_credentials(
    relay, upstream, capture
) -> None:
    upstream.remove_program("gate/cam")
    publish(upstream, capture, credentials=("engine", "inside"))
    copy(relay, upstream, credentials=("engine", "inside"))
    client = play_tcp(relay)
    try:
        assert client.interleaved(10)
    finally:
        client.close()


# -- the capture server -----------------------------------------------------------


def test_the_capture_server_serves_a_relay_and_changes_its_faults_live(
    tmp_path: Path, upstream
) -> None:
    programs, status = tmp_path / "programs.json", tmp_path / "status.json"
    route: dict[str, object] = {"path": "gate/main", "network": {}}
    spec = {
        "name": "gate/main",
        "relay": {"url": f"rtsp://127.0.0.1:{upstream.port}/gate/main"},
        "routes": [route],
    }
    write_json(programs, {"programs": [spec]})
    server = ReplayServer(host="127.0.0.1", port=0)
    capture_server = CaptureServer(server, programs, status)
    stop = threading.Event()
    thread = threading.Thread(target=capture_server.run, args=(stop,), daemon=True)
    thread.start()
    try:
        assert wait_for(lambda: "gate/main" in server.programs)
        client = play_tcp(server)
        assert gaps(sequences(client.interleaved(100))) == 0
        route["network"] = {"loss": 100}
        write_json(programs, {"programs": [spec]})
        time.sleep(0.6)
        client.socket.settimeout(0.6)
        with pytest.raises(TimeoutError):
            while True:
                client.socket.recv(65536)  # drains what was sent, then nothing comes
        client.socket.settimeout(5)
        capture_server.write_status()
        report = (read_json(status) or {})["programs"]["gate/main"]
        assert report["status"] == "running"
        assert report["readers"] == 1
        assert report["relay"]["upstream"] == "reading"
        assert report["network"][0]["lost"] > 0
        client.close()
    finally:
        stop.set()
        thread.join(5)


# -- the parts --------------------------------------------------------------------


def test_a_subscription_keeps_its_tracks_and_drops_the_oldest_when_full() -> None:
    subscription = Subscription(frozenset({0}), limit=3)
    for index in range(5):
        subscription.put(0, bytes([index]))
    subscription.put(1, b"other track")
    assert subscription.dropped == 2
    assert [subscription.get(0) for _ in range(3)] == [
        (0, b"\x02", False),
        (0, b"\x03", False),
        (0, b"\x04", False),
    ]
    assert subscription.get(0) is None
    subscription.close()
    assert subscription.get(1.0) is None  # closed: no wait
