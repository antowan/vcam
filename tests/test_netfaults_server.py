"""Network faults on the wire: the engine's RTSP server and its readers.

Each test serves one capture at two paths, the clean stream and a faulted
copy, and reads them with a real RTSP client over TCP-interleaved or UDP.
"""

from __future__ import annotations

import itertools
import socket
import time
from collections.abc import Iterator
from pathlib import Path

import pytest

from captures import rtp_series, write_udp_capture
from test_rtsp_replay import RtspClient
from vcam import replay_source, rtp
from vcam.capture_server import CaptureServer, read_json, write_json
from vcam.netfaults import NetworkFaults
from vcam.rtsp_messages import InterleavedFrame
from vcam.rtsp_replay import Program, ReplayServer, Route

#: 500 packets/s, looping, so every test has a steady stream to fault.
PACKETS = 200
INTERVAL = 0.002


@pytest.fixture
def capture(tmp_path: Path) -> replay_source.ReplaySource:
    path = tmp_path / "cam.pcap"
    write_udp_capture(path, packets=rtp_series(PACKETS), interval=INTERVAL)
    return replay_source.load(path)


@pytest.fixture
def server() -> Iterator[ReplayServer]:
    server = ReplayServer(host="127.0.0.1", port=0)
    server.start()
    yield server
    server.shutdown()


def serve(
    server: ReplayServer,
    source: replay_source.ReplaySource,
    faults: NetworkFaults | None,
    *,
    epoch_ns: int | None = None,
) -> Program:
    program = Program(
        source,
        name="lobby/cam",
        routes=(Route.build("lobby/main"), Route.build("lobby/main-net", faults=faults)),
        epoch_ns=epoch_ns if epoch_ns is not None else time.monotonic_ns(),
    )
    server.add_program(program)
    return program


def faults(**values: object) -> NetworkFaults:
    return NetworkFaults.model_validate({"seed": 3, **values})


def play_tcp(server: ReplayServer, path: str) -> RtspClient:
    client = RtspClient("127.0.0.1", server.port, path)
    assert (
        client.request("SETUP", f"{client.url}/trackID=0", Transport="RTP/AVP/TCP;interleaved=0-1")
    ).status == 200
    assert client.request("PLAY").status == 200
    return client


def sequences(packets: list[bytes]) -> list[int]:
    headers = [rtp.parse(packet) for packet in packets]
    return [header.sequence for header in headers if header is not None]


def gaps(numbers: list[int]) -> int:
    return sum((b - a) % 65536 - 1 for a, b in itertools.pairwise(numbers) if b != a)


def drain(client: RtspClient, limit: float = 3.0) -> None:
    """Read and drop what is already on its way, until the line goes quiet."""
    client._pending.clear()
    client.socket.settimeout(0.2)
    deadline = time.monotonic() + limit
    try:
        while time.monotonic() < deadline:
            if not client.socket.recv(65536):
                return
    except TimeoutError:
        pass
    finally:
        client.socket.settimeout(5)
    client._parser = type(client._parser)()


def nothing_arrives(client: RtspClient, seconds: float) -> bool:
    client.socket.settimeout(seconds)
    try:
        frame = client._next(InterleavedFrame)
    except TimeoutError:
        return True
    finally:
        client.socket.settimeout(5)
    return frame is None


# -- per packet ------------------------------------------------------------------


def test_the_copy_loses_packets_and_the_clean_stream_does_not(server, capture) -> None:
    serve(server, capture, faults(loss=20))
    clean, copy = play_tcp(server, "lobby/main"), play_tcp(server, "lobby/main-net")
    try:
        assert gaps(sequences(clean.interleaved(300))) == 0
        lost = gaps(sequences(copy.interleaved(300)))
        assert 20 < lost < 150, lost
    finally:
        clean.close()
        copy.close()


def test_the_copy_is_delayed(server, capture) -> None:
    serve(server, capture, faults(delay_ms=300))
    started = time.monotonic()
    copy = play_tcp(server, "lobby/main-net")
    try:
        copy.interleaved(1)
        assert time.monotonic() - started >= 0.3
    finally:
        copy.close()


def test_a_udp_reader_of_the_copy_loses_packets(server, capture) -> None:
    serve(server, capture, faults(loss=20))
    receiver = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
    receiver.bind(("127.0.0.1", 0))
    port = receiver.getsockname()[1]
    client = RtspClient("127.0.0.1", server.port, "lobby/main-net")
    try:
        transport = f"RTP/AVP;unicast;client_port={port}-{port + 1}"
        assert client.request("SETUP", f"{client.url}/trackID=0", Transport=transport).status == 200
        assert client.request("PLAY").status == 200
        receiver.settimeout(2)
        received = [receiver.recv(2048) for _ in range(250)]
        assert 20 < gaps(sequences(received)) < 150
    finally:
        client.close()
        receiver.close()


def test_two_readers_of_the_copy_lose_different_packets(server, capture) -> None:
    serve(server, capture, NetworkFaults(loss=20))  # no seed: each reader its own
    first, second = play_tcp(server, "lobby/main-net"), play_tcp(server, "lobby/main-net")
    try:
        assert set(sequences(first.interleaved(200))) != set(sequences(second.interleaved(200)))
    finally:
        first.close()
        second.close()


# -- live changes ----------------------------------------------------------------


def test_new_values_reach_a_reader_without_a_reconnect(server, capture) -> None:
    program = serve(server, capture, faults(loss=100))
    copy = play_tcp(server, "lobby/main-net")
    try:
        assert nothing_arrives(copy, 0.4)
        serve(server, capture, None, epoch_ns=program.epoch_ns)
        assert server.programs["lobby/cam"].source is capture
        assert len(copy.interleaved(20)) == 20
        assert server.readers("lobby/cam") == 1
    finally:
        copy.close()


def test_a_changed_copy_leaves_clean_readers_alone(server, capture) -> None:
    program = serve(server, capture, faults(loss=10))
    clean = play_tcp(server, "lobby/main")
    try:
        clean.interleaved(10)
        serve(server, capture, faults(delay_ms=50), epoch_ns=program.epoch_ns)
        assert gaps(sequences(clean.interleaved(200))) == 0
    finally:
        clean.close()


# -- outages ---------------------------------------------------------------------


def test_a_stalled_link_sends_and_answers_nothing(server, capture) -> None:
    outage = {"mode": "stall", "interval": 0.4, "duration": 30}
    serve(server, capture, faults(outage=outage))
    copy = play_tcp(server, "lobby/main-net")
    clean = play_tcp(server, "lobby/main")
    try:
        assert copy.interleaved(5)
        time.sleep(0.5)
        drain(copy)
        assert nothing_arrives(copy, 0.5)
        copy.socket.settimeout(0.5)
        with pytest.raises(TimeoutError):
            copy.request("GET_PARAMETER")
        assert clean.interleaved(50), "the clean stream does not stall"
    finally:
        copy.close()
        clean.close()


def test_a_reset_link_drops_readers_and_refuses_new_ones(server, capture) -> None:
    outage = {"mode": "reset", "interval": 0.4, "duration": 30}
    serve(server, capture, faults(outage=outage))
    copy = play_tcp(server, "lobby/main-net")
    try:
        assert copy.interleaved(5)
        copy.socket.settimeout(2)
        with pytest.raises((ConnectionResetError, AssertionError)):
            while True:
                copy.interleaved(1)
    finally:
        copy.close()
    late = RtspClient("127.0.0.1", server.port, "lobby/main-net")
    try:
        with pytest.raises((ConnectionResetError, AssertionError)):
            late.request("DESCRIBE")
    finally:
        late.close()
    clean = RtspClient("127.0.0.1", server.port, "lobby/main")
    try:
        assert clean.request("DESCRIBE").status == 200
    finally:
        clean.close()


# -- the capture server ------------------------------------------------------------


def test_the_capture_server_serves_and_reports_a_faulted_copy(tmp_path: Path) -> None:
    capture_path = tmp_path / "cam.pcap"
    write_udp_capture(capture_path, packets=rtp_series(PACKETS), interval=INTERVAL)
    programs, status = tmp_path / "programs.json", tmp_path / "status.json"
    replay = ReplayServer(host="127.0.0.1", port=0)
    host = CaptureServer(replay, programs, status)
    routes = [{"path": "lobby/main"}, {"path": "lobby/main-net", "network": {"loss": 100}}]
    write_json(
        programs,
        {"programs": [{"name": "lobby/cam", "source": str(capture_path), "routes": routes}]},
    )
    replay.start()
    try:
        assert host.reload()
        copy = play_tcp(replay, "lobby/main-net")
        try:
            assert nothing_arrives(copy, 0.3)
            host.write_status()
            report = read_json(status)
            assert report is not None
            [reader] = report["programs"]["lobby/cam"]["network"]
            assert reader["path"] == "lobby/main-net"
            assert reader["outage"] == "up"
            assert reader["lost"] > 0
            assert reader["sent"] == 0

            routes[1]["network"] = {}
            write_json(
                programs,
                {
                    "programs": [
                        {"name": "lobby/cam", "source": str(capture_path), "routes": routes}
                    ]
                },
            )
            assert host.reload()
            assert len(copy.interleaved(10)) == 10, "the same reader, now clean"
        finally:
            copy.close()
    finally:
        replay.shutdown()


def test_the_capture_server_refuses_bad_fault_values(tmp_path: Path) -> None:
    capture_path = tmp_path / "cam.pcap"
    write_udp_capture(capture_path, packets=rtp_series(6), interval=0.01)
    replay = ReplayServer(host="127.0.0.1", port=0)
    host = CaptureServer(replay, tmp_path / "programs.json", None)
    try:
        routes = [{"path": "lobby/main-net", "network": {"loss": 300}}]
        host.apply([{"name": "lobby/cam", "source": str(capture_path), "routes": routes}])
        assert host.status()["programs"]["lobby/cam"]["status"] == "failed"
        assert "loss" in host.status()["programs"]["lobby/cam"]["error"]
    finally:
        replay.shutdown()


def test_options_of_a_stalled_reader_get_no_answer(server, capture) -> None:
    serve(server, capture, faults(outage={"mode": "stall", "interval": 0.3, "duration": 30}))
    copy = play_tcp(server, "lobby/main-net")
    try:
        time.sleep(0.4)
        drain(copy)
        copy.socket.settimeout(0.5)
        with pytest.raises(TimeoutError):
            copy.request("OPTIONS")
    finally:
        copy.close()


def test_removed_faults_leave_the_status(server, capture) -> None:
    program = serve(server, capture, faults(delay_ms=10))
    copy = play_tcp(server, "lobby/main-net")
    try:
        copy.interleaved(5)
        assert len(server.faulted_readers("lobby/cam")) == 1
        serve(server, capture, None, epoch_ns=program.epoch_ns)
        assert server.faulted_readers("lobby/cam") == []
        assert copy.interleaved(5)
    finally:
        copy.close()


def test_a_link_goes_down_and_comes_back_without_a_schedule(tmp_path: Path) -> None:
    """``down`` in a route of the programs file, as a scenario sets it."""
    capture_path = tmp_path / "cam.pcap"
    write_udp_capture(capture_path, packets=rtp_series(PACKETS), interval=INTERVAL)
    replay = ReplayServer(host="127.0.0.1", port=0)
    host = CaptureServer(replay, tmp_path / "programs.json", None)

    def apply(**route: object) -> None:
        routes = [{"path": "lobby/main"}, {"path": "lobby/main-net", "network": {}, **route}]
        host.apply([{"name": "lobby/cam", "source": str(capture_path), "routes": routes}])

    def outage() -> object:
        return host.status()["programs"]["lobby/cam"]["network"][0]["outage"]

    replay.start()
    apply()
    copy, clean = play_tcp(replay, "lobby/main-net"), play_tcp(replay, "lobby/main")
    try:
        assert copy.interleaved(5) and outage() == "up"
        apply(down="stall")
        assert outage() == "stall"
        drain(copy)
        assert nothing_arrives(copy, 0.5)
        assert clean.interleaved(50), "the clean stream does not stall"
        apply()
        assert len(copy.interleaved(10)) == 10, "the same reader, again"
        apply(down="reset")
        copy.socket.settimeout(2)
        with pytest.raises((ConnectionResetError, AssertionError)):
            while True:
                copy.interleaved(1)
        assert clean.interleaved(5)
        apply()
        again = play_tcp(replay, "lobby/main-net")
        assert again.interleaved(5)
        again.close()
    finally:
        copy.close()
        clean.close()
        replay.shutdown()
