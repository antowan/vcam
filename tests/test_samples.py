"""The last hour of the measures (capability ``metric-samples``)."""

from __future__ import annotations

import io
import json
import time
import urllib.request
from collections.abc import Iterator
from pathlib import Path
from typing import Any

import pytest
from fastapi.testclient import TestClient

from vcam.config import parse_stack_text
from vcam.config_store import ConfigStore
from vcam.control import Controller
from vcam.control_api import ControlServer, create_app
from vcam.control_client import MAX_EVENT, ControlClientError, _read_events
from vcam.control_client_v2 import ControlClientV2
from vcam.samples import HISTORY_SECONDS, SampleHistory
from vcam.stream_monitor import StreamMonitor
from vcam.supervisor import Supervisor

T0 = 1_782_380_000.0
METRICS = {
    "since": T0,
    "codec": "H264",
    "profile": "High",
    "width": 1280,
    "height": 720,
    "fps": 29.98,
    "bitrate": 2753730,
    "frames": 300,
    "keyframes": 10,
    "keyframe_interval": 1.0,
    "missing_packets": 2,
    "timestamp_jumps": {"back": 1, "ahead": 3},
}


def reader(peer: str = "10.0.0.9:5000", at: float = T0, **changes: Any) -> dict[str, Any]:
    return {
        "peer": peer,
        "transport": "udp",
        "connected_at": at,
        "packets": 100,
        "bytes": 120_000,
        "slow_drops": 4,
        "report": {"at": at, "lost": 3, "loss": 0.39, "jitter_ms": 1.84},
        **changes,
    }


def state(*readers: dict[str, Any], **changes: Any) -> dict[str, Any]:
    return {
        "status": "running",
        "restarts": 0,
        "readers": len(readers),
        "connections": list(readers),
        "metrics": METRICS,
        "network": None,
        **changes,
    }


class Clock:
    """Takes samples one second apart."""

    def __init__(self, history: SampleHistory) -> None:
        self.history, self.second = history, 0

    def take(self, *streams: tuple[str, str, dict[str, Any]]) -> None:
        self.history.take(streams, T0 + self.second, float(self.second))
        self.second += 1


def test_a_sample_holds_the_measures_of_the_stream_and_of_its_readers() -> None:
    clock = Clock(SampleHistory())
    clock.take(("gate", "main", state(reader())))
    clock.take(("gate", "main", state(status="stopped", restarts=1, readers=None, metrics=None)))
    assert clock.history.since("gate", "main", 0) == {
        "more": False,
        "samples": {
            "time": [T0, T0 + 1],
            "status": ["running", "stopped"],
            "restarts": [0, 1],
            "readers": [1, None],
            "fps": [29.98, None],
            "bitrate": [2753730, None],
            "counted_since": [T0, None],
            "frames": [300, None],
            "keyframes": [10, None],
            "keyframe_interval": [1.0, None],
            "missing_packets": [2, None],
            "jumps_back": [1, None],
            "jumps_ahead": [3, None],
        },
        # It left after the first second, and stays in the history.
        "connections": [
            {
                "peer": "10.0.0.9:5000",
                "transport": "udp",
                "connected_at": T0,
                "network": False,
                "samples": {
                    "time": [T0],
                    "packets": [100],
                    "bytes": [120_000],
                    "dropped": [4],
                    "lost": [3],
                    "loss": [0.39],
                    "jitter_ms": [1.84],
                },
            }
        ],
    }


def test_counts_are_whole_numbers() -> None:
    clock = Clock(SampleHistory())
    clock.take(("gate", "main", state(reader(bytes=2**40 + 1))))
    text = json.dumps(clock.history.since("gate", "main", 0))
    assert '"frames": [300]' in text and f'"bytes": [{2**40 + 1}]' in text


def test_the_readers_of_a_faulted_copy_are_told_apart() -> None:
    copy = {"connections": [reader(dropped=102, slow_drops=2, report=None)]}
    clock = Clock(SampleHistory())
    clock.take(("gate", "main", state(reader(), network=copy)))
    readers = clock.history.since("gate", "main", 0)["connections"]
    assert [(r["network"], r["samples"]["dropped"]) for r in readers] == [
        (False, [4]),
        (True, [102]),
    ]
    assert readers[1]["samples"]["lost"] == [None]


def test_a_reader_that_no_server_counts_drops_for_has_none() -> None:
    exact = reader()
    del exact["slow_drops"]
    clock = Clock(SampleHistory())
    clock.take(("gate", "main", state(exact)))
    (found,) = clock.history.since("gate", "main", 0)["connections"]
    assert found["samples"]["dropped"] == [None]


def test_since_gives_what_came_after() -> None:
    clock = Clock(SampleHistory())
    for _ in range(5):
        clock.take(("gate", "main", state(reader())))
    found = clock.history.since("gate", "main", T0 + 2)
    assert found["samples"]["time"] == [T0 + 3, T0 + 4]
    assert found["connections"][0]["samples"]["time"] == [T0 + 3, T0 + 4]
    nothing = clock.history.since("gate", "main", T0 + 4)
    assert nothing["samples"]["time"] == [] and nothing["connections"] == []


def test_a_reader_that_comes_back_is_another_connection() -> None:
    clock = Clock(SampleHistory())
    clock.take(("gate", "main", state(reader("10.0.0.9:5001", T0 + 0.5))))
    clock.take(("gate", "main", state(reader("10.0.0.9:5000", T0 - 9))))
    readers = clock.history.since("gate", "main", 0)["connections"]
    assert [r["peer"] for r in readers] == ["10.0.0.9:5000", "10.0.0.9:5001"]


def test_a_stream_that_is_gone_is_forgotten_and_the_others_go_on() -> None:
    clock = Clock(SampleHistory())
    clock.take(("gate", "main", state()), ("door", "main", state()))
    clock.take(("gate", "main", state()))
    assert len(clock.history.since("gate", "main", 0)["samples"]["time"]) == 2
    assert clock.history.since("door", "main", 0)["samples"]["time"] == []


def test_a_stream_removed_just_after_a_sample_does_not_come_back_with_it() -> None:
    history = SampleHistory()
    history.take([("gate", "main", state(restarts=9))], T0, 0.0)
    history.take([], T0 + 0.3, 0.3)
    history.take([("gate", "main", state(restarts=0))], T0 + 1, 1.0)
    assert history.since("gate", "main", 0)["samples"]["restarts"] == [0]


def test_a_state_that_fails_costs_one_sample_and_no_history() -> None:
    clock = Clock(SampleHistory())
    both = [("gate", "main", state(reader())), ("door", "main", state(reader()))]
    clock.take(*both)

    def failing() -> Iterator[tuple[str, str, dict[str, Any]]]:
        yield both[0]
        raise RuntimeError("no state")

    with pytest.raises(RuntimeError):
        clock.history.take(failing(), T0 + 1, 1.0)
    broken = [("gate", "main", state(reader(packets="many")))]
    clock.second = 2
    with pytest.raises(TypeError):
        clock.take(both[1], *broken)
    clock.second = 3
    clock.take(*both)
    for camera in ("gate", "door"):
        found = clock.history.since(camera, "main", 0)
        assert found["samples"]["time"][0] == T0 and found["samples"]["fps"][-1] == 29.98
        assert found["connections"][0]["samples"]["packets"][-1] == 100


def test_the_latest_sample_has_the_readers_too() -> None:
    clock = Clock(SampleHistory())
    copy = {"connections": [reader("10.0.0.8:1", dropped=7, report=None)]}
    clock.take(("gate", "main", state(reader(), network=copy)))
    number, (row,) = clock.history.latest()
    assert number == 1
    assert (row["camera"], row["stream"], row["time"]) == ("gate", "main", T0)
    assert (row["status"], row["fps"], row["jumps_ahead"]) == ("running", 29.98, 3)
    assert row["connections"] == [
        {
            "peer": peer,
            "transport": "udp",
            "connected_at": T0,
            "network": network,
            "time": T0,
            "packets": 100,
            "bytes": 120_000,
            "dropped": dropped,
            "lost": lost,
            "loss": loss,
            "jitter_ms": jitter,
        }
        for peer, network, dropped, lost, loss, jitter in (
            ("10.0.0.9:5000", False, 4, 3, 0.39, 1.84),
            ("10.0.0.8:1", True, 7, None, None, None),
        )
    ]


def test_two_looks_at_once_are_one_sample() -> None:
    history = SampleHistory()
    for now in (10.0, 10.1, 11.1):
        history.take([("gate", "main", state())], T0 + now, now)
    assert history.since("gate", "main", 0)["samples"]["time"] == [T0 + 10, T0 + 11.1]


def test_an_hour_is_kept() -> None:
    clock = Clock(SampleHistory())
    clock.take(("gate", "main", state(reader("10.0.0.1:1"))))
    for _ in range(HISTORY_SECONDS + 120):
        clock.take(("gate", "main", state(reader("10.0.0.2:2"))))
    found = clock.history.since("gate", "main", 0)
    assert HISTORY_SECONDS <= len(found["samples"]["time"]) <= HISTORY_SECONDS + 60
    assert [r["peer"] for r in found["connections"]] == ["10.0.0.2:2"]
    assert len(found["connections"][0]["samples"]["time"]) <= HISTORY_SECONDS + 60


def test_a_clock_set_back_does_not_let_the_history_grow() -> None:
    history = SampleHistory()
    for second in range(HISTORY_SECONDS + 120):
        history.take([("gate", "main", state(reader()))], T0 - 10 * second, float(second))
    found = history.since("gate", "main", 0)
    assert len(found["samples"]["time"]) <= HISTORY_SECONDS + 60
    assert len(found["connections"][0]["samples"]["time"]) <= HISTORY_SECONDS + 60


def test_a_clock_set_back_hides_no_sample_from_a_client_that_follows() -> None:
    history = SampleHistory()
    times = [T0, T0 + 1, T0 - 59, T0 - 58, T0 + 2]
    last, seen = 0.0, 0
    for second, at in enumerate(times):
        history.take([("gate", "main", state(reader()))], at, float(second))
        found = history.since("gate", "main", last)
        seen += len(found["samples"]["time"])
        last = found["samples"]["time"][-1]
        assert found["connections"][0]["samples"]["time"] == [last]
    assert seen == len(times) and last == T0 + 2


def test_an_answer_with_many_readers_comes_in_parts() -> None:
    clock = Clock(SampleHistory(max_answer_rows=25))
    readers = [reader(f"10.0.0.{number}:1") for number in range(4)]
    for _ in range(20):
        clock.take(("gate", "main", state(*readers)))
    times: list[float] = []
    of_one: list[float] = []
    more, parts = True, 0
    while more:
        found = clock.history.since("gate", "main", times[-1] if times else 0)
        assert sum(len(r["samples"]["time"]) for r in found["connections"]) <= 25
        times += found["samples"]["time"]
        of_one += found["connections"][0]["samples"]["time"]
        more, parts = found["more"], parts + 1
    assert times == of_one == [T0 + second for second in range(20)]
    assert parts > 1


def test_an_answer_has_at_least_one_sample() -> None:
    clock = Clock(SampleHistory(max_answer_rows=2))
    for _ in range(2):
        clock.take(("gate", "main", state(*(reader(f"10.0.0.{n}:1") for n in range(4)))))
    found = clock.history.since("gate", "main", 0)
    assert found["samples"]["time"] == [T0] and found["more"]
    assert len(found["connections"]) == 4


def test_the_readers_that_left_first_are_forgotten_first() -> None:
    clock = Clock(SampleHistory(max_connections=3))
    for number in range(59):
        clock.take(("gate", "main", state(reader(f"10.0.0.{number}:1", T0 + number))))
    stays = reader("10.0.1.1:1", T0 + 59)
    clock.take(("gate", "main", state(stays)))
    readers = clock.history.since("gate", "main", 0)["connections"]
    assert [r["peer"] for r in readers] == ["10.0.0.57:1", "10.0.0.58:1", "10.0.1.1:1"]


def test_who_left_last_is_kept_even_if_it_came_first() -> None:
    clock = Clock(SampleHistory(max_connections=2))
    long, short, stays = reader("10.0.0.1:1"), reader("10.0.0.2:1"), reader("10.0.0.3:1")
    for second in range(60):
        gate = [long] if second < 50 else []
        door = [stays] if second >= 10 else [stays, short]
        clock.take(("gate", "main", state(*gate)), ("door", "main", state(*door)))
    kept = {
        found["peer"]
        for camera in ("gate", "door")
        for found in clock.history.since(camera, "main", 0)["connections"]
    }
    assert kept == {"10.0.0.1:1", "10.0.0.3:1"}


def test_no_more_is_forgotten_than_needed() -> None:
    clock = Clock(SampleHistory(max_reader_rows=85))
    first, second, stays = reader("10.0.0.1:1"), reader("10.0.0.2:1"), reader("10.0.0.3:1")
    for now in range(60):
        others = [first] if now < 20 else [second] if now < 40 else []
        clock.take(("gate", "main", state(stays, *others)))
    found = clock.history.since("gate", "main", 0)["connections"]
    assert {r["peer"]: len(r["samples"]["time"]) for r in found} == {
        "10.0.0.2:1": 20,
        "10.0.0.3:1": 60,
    }


def test_many_readers_at_once_share_a_shorter_history() -> None:
    clock = Clock(SampleHistory(max_reader_rows=100))
    clock.take(("gate", "main", state(reader("10.0.9.9:1"))))
    readers = [reader(f"10.0.0.{number}:1") for number in range(5)]
    for _ in range(59):
        clock.take(("gate", "main", state(*readers)))
    found = clock.history.since("gate", "main", 0)["connections"]
    assert [(r["peer"], len(r["samples"]["time"])) for r in found] == [
        (r["peer"], 20) for r in readers
    ]
    assert found[0]["samples"]["time"][-1] == T0 + 59


# -- through the control API -----------------------------------------------------

STACK = """\
version: 2
control: {port: 0}
cameras:
  - id: gate
    sensors: [{id: cam, source: "rtsp://10.0.0.5/main"}]
    streams: [{name: main, sensor: cam}]
  - id: door
    enabled: false
    sensors: [{id: cam, source: "rtsp://10.0.0.6/main"}]
    streams: [{name: main, sensor: cam}]
"""


@pytest.fixture
def stack_text() -> str:
    return STACK


@pytest.fixture
def engine(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, stack_text: str
) -> Iterator[Controller]:
    monkeypatch.setenv("VCAM_STATE_DIR", str(tmp_path / "state"))
    monkeypatch.setattr(StreamMonitor, "follow", lambda self, targets: None)
    monkeypatch.setattr(StreamMonitor, "measures", lambda self: {(8554, "gate/main"): METRICS})
    monkeypatch.setattr("vcam.samples.MIN_INTERVAL", 0)
    config = tmp_path / "cameras.yaml"
    revision = ConfigStore(config).commit(stack_text, expected_revision=None).revision
    stack = parse_stack_text(stack_text, config)
    runtime = Supervisor(stack, None, work_dir=tmp_path / "runtime")
    controller = Controller(
        runtime, config, effective=lambda s: s, spec=stack.control, revision=revision
    )
    controller.tick(runtime)
    controller.tick(runtime)
    yield controller
    runtime.shutdown()
    controller.withdraw_discovery()


def test_the_api_serves_the_samples_of_a_stream(engine: Controller) -> None:
    with TestClient(
        create_app(engine),
        base_url="http://localhost",
        headers={"Authorization": f"Bearer {engine.token}"},
    ) as client:
        assert "metric-samples" in client.get("/api/v2/status").json()["capabilities"]
        url = "/api/v2/cameras/gate/streams/main/samples"
        found = client.get(url).json()
        assert (found["camera"], found["stream"]) == ("gate", "main")
        assert found["samples"]["fps"] == [29.98, 29.98]
        first, last = found["samples"]["time"]
        later = client.get(url, params={"since": first}).json()
        assert later["samples"]["time"] == [last]
        door = client.get("/api/v2/cameras/door/streams/main/samples").json()
        assert door["samples"]["status"] == ["stopped", "stopped"]
        for path, code in (
            ("nope/streams/main", "camera_not_found"),
            ("gate/streams/nope", "stream_not_found"),
        ):
            answer = client.get(f"/api/v2/cameras/{path}/samples")
            assert (answer.status_code, answer.json()["error"]["code"]) == (404, code)
        for since in ("-1", "nan", "inf", "x"):
            assert client.get(url, params={"since": since}).status_code == 422


def test_the_client_reads_the_samples_and_follows_them(engine: Controller) -> None:
    server = ControlServer(engine)
    try:
        server.start()
        client = ControlClientV2.connect(server.endpoint, token=engine.token)
        found = client.stream_samples("gate", "main")
        assert len(found["samples"]["time"]) == 2
        first = found["samples"]["time"][0]
        assert len(client.stream_samples("gate", "main", since=first)["samples"]["time"]) == 1
        with pytest.raises(ControlClientError) as missing:
            client.stream_samples("gate", "nope")
        assert missing.value.code == "stream_not_found"

        cursor = f"{engine.instance_id}-v2:0"
        events = client.events(cursor, samples=True)
        seen = [next(events)]
        while seen[-1].event != "sample":
            seen.append(next(events))
        logged = seen[-2].id
        gate, door = seen[-1], next(events)
        assert gate.data["camera"] == "gate" and gate.data["fps"] == 29.98
        assert gate.data["time"] == found["samples"]["time"][-1]
        assert gate.data["connections"] == []
        assert (door.data["camera"], door.data["status"]) == ("door", "stopped")
        # A sample is not in the log: the cursor to resume from stays the last event's.
        assert (
            gate.id == door.id == logged == f"{engine.instance_id}-v2:{engine.events_v2.last_seq}"
        )
        # Each sample comes once, however often the stream looks for a new one.
        time.sleep(0.8)
        engine.events_v2.publish("config", {"revision": "x"})
        assert next(events).event == "config"
        engine.tick(engine.supervisor)
        for camera in ("gate", "door"):
            event = next(events)
            assert (event.event, event.data["camera"]) == ("sample", camera)
            assert event.data["time"] > gate.data["time"]
        events.close()
    finally:
        server.stop()


def test_a_sample_that_comes_first_says_where_to_resume(engine: Controller) -> None:
    server = ControlServer(engine)
    try:
        server.start()
        client = ControlClientV2.connect(server.endpoint, token=engine.token)
        events = client.events(samples=True)
        first = next(events)
        events.close()
        assert first.event == "sample"
        engine.events_v2.publish("config", {"revision": "x"})
        resumed = client.events(first.id)
        assert next(resumed).data["revision"] == "x"
        resumed.close()
    finally:
        server.stop()


def test_an_engine_without_streams_still_keeps_the_connection_alive(
    engine: Controller, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr("vcam.control_api.KEEPALIVE_SECONDS", 1.0)
    # A new sample at every look, of no stream at all.
    numbers = iter(range(1, 1000))
    monkeypatch.setattr(engine.samples, "latest", lambda: (next(numbers), []))
    server = ControlServer(engine)
    try:
        server.start()
        request = urllib.request.Request(
            f"{server.endpoint.rstrip('/')}/api/v2/events?samples=true",
            headers={"Authorization": f"Bearer {engine.token}"},
        )
        with urllib.request.urlopen(request, timeout=5) as events:
            assert any(line.startswith(b": keepalive") for line in events)
    finally:
        server.stop()


def test_without_asking_no_sample_comes(engine: Controller) -> None:
    server = ControlServer(engine)
    try:
        server.start()
        client = ControlClientV2.connect(server.endpoint, token=engine.token)
        events = client.events(f"{engine.instance_id}-v2:0")
        kinds = [next(events).event for _ in range(engine.events_v2.last_seq)]
        engine.tick(engine.supervisor)
        engine.events_v2.publish("config", {"revision": "x"})
        assert "sample" not in kinds and next(events).event == "config"
        events.close()
    finally:
        server.stop()


@pytest.mark.parametrize("stack_text", [STACK.replace("port: 0", "port: 0, stream_metrics: false")])
def test_without_the_stream_measures_the_rest_is_kept(engine: Controller) -> None:
    samples = engine.samples.since("gate", "main", 0)["samples"]
    assert len(samples["status"]) == 2 and samples["fps"] == [None, None]


@pytest.mark.parametrize(
    "stack_text",
    [
        STACK.replace(
            "{name: main, sensor: cam}", "{name: main, sensor: cam, network: {loss: 5}}", 1
        )
    ],
)
def test_the_readers_of_a_copy_come_through_the_streams_state(engine: Controller) -> None:
    copy = {"state": "running", "readers": 1, "connections": [reader(dropped=9)], "clients": []}
    engine._measure(
        {**engine.snapshot(), "network_copies": {"gate/main@network": copy}, "updated_at": T0 * 2}
    )
    (found,) = engine.samples.since("gate", "main", 0)["connections"]
    assert found["network"] and found["samples"]["dropped"] == [9]


def test_a_failed_sample_does_not_stop_the_measures(
    engine: Controller, monkeypatch: pytest.MonkeyPatch
) -> None:
    followed: list[Any] = []
    monkeypatch.setattr(StreamMonitor, "follow", lambda self, targets: followed.append(targets))
    monkeypatch.setattr(SampleHistory, "take", lambda *_: 1 / 0)
    engine.tick(engine.supervisor)
    assert len(followed) == 1


def test_a_sample_with_many_readers_fits_in_an_event() -> None:
    history = SampleHistory()
    history.take([("gate", "main", state(*(reader(f"10.0.0.9:{n}") for n in range(1000))))], T0, 0)
    ((row,),) = history.latest()[1:]
    text = f"event: sample\ndata: {json.dumps(row)}\n\n".encode()
    (event,) = _read_events(io.BytesIO(text), "x:1")
    assert len(event.data["connections"]) == 1000
    with pytest.raises(ControlClientError, match="oversized"):
        list(_read_events(io.BytesIO(b"data: " + b"x" * MAX_EVENT + b"\n\n"), ""))
