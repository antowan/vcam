"""Readers of MediaMTX streams, worked out from its session list."""

from __future__ import annotations

import socket
import threading
import time
from collections.abc import Callable
from typing import Any

import pytest

from vcam import session_readers
from vcam.mediamtx import MediaMTXAPIError, MediaMTXClient
from vcam.session_readers import SessionPoll, SessionReaders

CREATED = "2026-12-25T12:50:37.416426+09:00"


def session(key: str = "s1", **changes: Any) -> dict[str, Any]:
    return {
        "id": key,
        "created": CREATED,
        "remoteAddr": "10.0.0.9:51234",
        "state": "read",
        "path": "gate/main",
        "userAgent": "Lavf63",
        "transport": "UDP",
        "inboundRTCPPackets": 0,
        "outboundBytes": 5000,
        "outboundRTPPackets": 100,
        "outboundRTPPacketsDiscarded": 0,
        "outboundRTPPacketsReportedLost": 0,
        **changes,
    }


def connection(readers: SessionReaders) -> dict[str, Any]:
    (found,) = readers.paths()["gate/main"]["connections"]
    return found


def client(readers: SessionReaders) -> dict[str, Any]:
    (found,) = readers.paths()["gate/main"]["clients"]
    return found


def test_a_connection_says_what_mediamtx_counted() -> None:
    readers = SessionReaders()
    readers.observe([session(outboundRTPPacketsDiscarded=30)], 1000.0)
    assert connection(readers) == {
        "peer": "10.0.0.9:51234",
        "transport": "udp",
        "connected_at": 1798170637.416426,
        "packets": 70,  # MediaMTX counts the discarded ones as sent
        "bytes": 5000,
        "slow_drops": 30,
        "report": None,
    }


def test_no_report_is_unknown_and_a_report_is_dated() -> None:
    readers = SessionReaders()
    readers.observe([session()], 1000.0)
    assert connection(readers)["report"] is None
    # ffmpeg opens its UDP port with an empty receiver report.
    readers.observe([session(inboundRTCPPackets=1)], 1000.5)
    assert connection(readers)["report"] is None
    readers.observe([session(inboundRTCPPackets=2, outboundRTPPacketsReportedLost=7)], 1001.0)
    report = {"at": 1001.0, "lost": 7, "loss": None, "jitter_ms": None}
    assert connection(readers)["report"] == report
    # Nothing new since: still the report of that time.
    readers.observe([session(inboundRTCPPackets=2, outboundRTPPacketsReportedLost=7)], 1002.0)
    assert connection(readers)["report"] == report


@pytest.mark.parametrize(
    ("raw", "lost"),
    [
        (0, 0),
        (8388607, 8388607),
        (8388608, 0),
        (16777215, 0),
        (16777215 + 500, 499),  # two tracks added up: one at -1, one at 500
        (2 * 16777215, 0),
    ],
)
def test_a_negative_loss_is_none(raw: int, lost: int) -> None:
    readers = SessionReaders()
    item = session(inboundRTCPPackets=2, outboundRTPPacketsReportedLost=raw)
    readers.observe([item], 1000.0)
    assert connection(readers)["report"]["lost"] == lost


def test_a_reader_that_leaves_and_comes_back() -> None:
    readers = SessionReaders()
    readers.observe([session("s1")], 1000.0)
    readers.observe([], 1001.0)
    assert readers.paths()["gate/main"]["connections"] == []
    assert (client(readers)["connected"], client(readers)["disconnections"]) == (0, 1)
    readers.observe([session("s2", remoteAddr="10.0.0.9:51300")], 1002.0)
    # Gone and back between two looks.
    readers.observe([session("s3", remoteAddr="10.0.0.9:51400")], 1003.0)
    found = client(readers)
    assert found["address"] == "10.0.0.9"
    assert (found["connected"], found["disconnections"], found["reconnections"]) == (1, 2, 2)


def test_only_clients_are_listed() -> None:
    readers = SessionReaders()
    readers.observe(
        [
            session("publisher", state="publish"),
            session("idle", state="idle"),
            session("thumbnail", userAgent="vcam-engine", remoteAddr="127.0.0.1:5000"),
            session("relay", userAgent="vcam-relay", remoteAddr="[::1]:5001"),
            session("odd", path=None),
        ],
        1000.0,
    )
    assert readers.paths() == {}
    # The name alone is not enough: anyone can send it.
    readers.observe([session(userAgent="vcam-engine")], 1001.0)
    assert connection(readers)["peer"] == "10.0.0.9:51234"


@pytest.mark.parametrize(
    ("host", "peer"), [("192.168.1.5", "192.168.1.5:5000"), ("fd00::5", "[fd00::5]:5000")]
)
def test_the_engine_reads_a_server_on_one_address_from_it(host: str, peer: str) -> None:
    readers = SessionReaders()
    relay = session(userAgent="vcam-relay", remoteAddr=peer)
    readers.observe([relay], 1000.0, host)
    assert readers.paths() == {}
    readers.observe([session(remoteAddr=peer)], 1001.0, host)
    assert connection(readers)["peer"] == peer, "a client on the same machine"


def test_an_answer_cut_short_is_a_failed_look() -> None:
    """MediaMTX killed while it answers: an API error, not a crash of the monitor."""
    with socket.create_server(("127.0.0.1", 0)) as server:

        def answer() -> None:
            sock, _ = server.accept()
            with sock:
                sock.recv(4096)
                sock.sendall(b"HTTP/1.1 200 OK\r\nContent-Length: 500\r\n\r\n{")

        thread = threading.Thread(target=answer)
        thread.start()
        with pytest.raises(MediaMTXAPIError):
            MediaMTXClient(f"http://127.0.0.1:{server.getsockname()[1]}").list_sessions()
        thread.join(5)


def test_fields_mediamtx_leaves_out_do_not_fail_the_look() -> None:
    readers = SessionReaders()
    readers.observe(
        [{"id": "s1", "state": "read", "path": "gate/main", "remoteAddr": "10.0.0.9:1"}], 1000.0
    )
    found = connection(readers)
    assert (found["connected_at"], found["transport"], found["packets"]) == (1000.0, None, 0)


class Servers:
    """MediaMTX servers by URL: their sessions, or an error."""

    def __init__(self) -> None:
        self.sessions: dict[str, list[dict[str, Any]] | None] = {}
        self.looks: list[str] = []

    def client(self, url: str, timeout: float) -> Any:
        servers = self

        class Client:
            def list_sessions(self) -> list[dict[str, Any]]:
                servers.looks.append(url)
                found = servers.sessions[url]
                if found is None:
                    raise MediaMTXAPIError("unreachable")
                return found

        return Client()


@pytest.fixture
def servers(monkeypatch: pytest.MonkeyPatch) -> Servers:
    found = Servers()
    monkeypatch.setattr(session_readers, "MediaMTXClient", found.client)
    monkeypatch.setattr(session_readers, "POLL_INTERVAL", 0.0)
    return found


def until(condition: Callable[[], bool]) -> bool:
    deadline = time.monotonic() + 5
    while time.monotonic() < deadline:
        if condition():
            return True
        time.sleep(0.005)
    return False


def test_each_port_has_its_own_readers(servers: Servers) -> None:
    servers.sessions = {"a": [session()], "b": []}
    poll = SessionPoll()
    try:
        ports = {8554: ("a", 1), 8555: ("b", 2)}
        assert until(lambda: len(poll.sample(ports)) == 2)
        found = poll.sample(ports)
        assert len(found[8554]["gate/main"]["connections"]) == 1
        assert found[8555] == {}, "answered: nobody reads it"
    finally:
        poll.close()


def test_a_failed_look_keeps_the_last_one_and_a_new_server_starts_empty(servers: Servers) -> None:
    servers.sessions = {"a": [session()]}
    poll = SessionPoll()

    def clients(pid: int) -> dict[str, Any]:
        found = poll.sample({8554: ("a", pid)}).get(8554, {}).get("gate/main", {})
        return found["clients"][0] if found else {}

    try:
        assert until(lambda: clients(1).get("connected") == 1)
        servers.sessions["a"] = None
        looks = len(servers.looks)
        assert until(lambda: bool(clients(1)) and len(servers.looks) > looks + 2)
        assert clients(1)["connected"] == 1
        # MediaMTX restarted: every reader lost its connection, and one is back.
        assert clients(2)["disconnections"] == 1
        servers.sessions["a"] = [session("s2")]
        assert until(lambda: clients(2)["connected"] == 1)
        assert clients(2)["reconnections"] == 1
        # Stopped altogether: what is known of its clients stays.
        (gone,) = poll.sample({})[8554]["gate/main"]["clients"]
        assert (gone["connected"], gone["disconnections"]) == (0, 2)
    finally:
        poll.close()


def test_a_look_at_a_replaced_server_is_dropped(
    servers: Servers, monkeypatch: pytest.MonkeyPatch
) -> None:
    release = threading.Event()

    def slow(url: str) -> list[dict[str, Any]]:
        release.wait(5)
        return [session()]

    monkeypatch.setattr(SessionPoll, "_read", staticmethod(slow))
    poll = SessionPoll()
    try:
        poll.sample({8554: ("a", 1)})
        monkeypatch.setattr(session_readers, "POLL_INTERVAL", 60.0)
        release.set()
        assert until(lambda: poll._pending[8554][1].done())
        assert poll.sample({8554: ("a", 2)}) == {}
    finally:
        poll.close()


def test_a_server_is_looked_at_once_a_second() -> None:
    assert session_readers.POLL_INTERVAL == 1.0


def test_the_stream_state_lists_its_readers() -> None:
    from test_previews import CAMERAS as text
    from test_previews import RUNNING, _views

    readers = SessionReaders()
    readers.observe([session()], 1000.0)
    live = [
        {**camera, "measures": readers.paths().get(camera["name"], {})}
        for camera in RUNNING["cameras"]
    ]
    views = _views(text, {**RUNNING, "cameras": live})
    states = {
        f"{camera['id']}/{stream['name']}": stream
        for camera in views.cameras()
        for stream in camera["state"]["streams"]
    }
    gate = states["gate/main"]
    assert (gate["readers"], gate["connections"][0]["packets"]) == (1, 100)
    assert gate["clients"][0]["connected"] == 1
    other = states["door/main"]
    assert (other["readers"], other["connections"], other["clients"]) == (0, [], [])
