"""Scenarios: the file, and its check against the cameras (capability ``scenarios``)."""

from __future__ import annotations

import json
from collections.abc import Iterator
from pathlib import Path
from typing import Any

import pytest
import yaml
from click.testing import Result
from fastapi.testclient import TestClient
from pydantic import ValidationError
from typer.testing import CliRunner

from vcam.cli import app
from vcam.config import parse_stack_text
from vcam.config_store import ConfigStore
from vcam.control import Controller
from vcam.control_api import ControlServer, create_app
from vcam.control_client import ControlClientError
from vcam.control_client_v2 import ControlClientV2
from vcam.control_scenarios import check_document, check_scenario
from vcam.control_v2 import V2Views
from vcam.model_v2 import CameraV2, StackV2, StreamSpec, to_v1
from vcam.scenario import (
    MAX_FIRINGS,
    Scenario,
    ScenarioSyntaxError,
    check,
    parse_scenario,
    parse_time,
    show_time,
)
from vcam.supervisor import Supervisor

STACK = """\
version: 2
control: {port: 0}
cameras:
  - id: gate
    sensors: [{id: main, source: gate.mp4}]
    streams: [{name: main, sensor: main, network: {}}]
  - id: lobby
    sensors: [{id: main, source: lobby.mp4}]
    streams:
      - {name: main, sensor: main}
      - {name: sub, sensor: main, mode: transcode, video: {resolution: 640x360}}
  - id: door
    enabled: false
    sensors: [{id: main, source: door.mp4}]
    streams: [{name: main, sensor: main}]
  - id: left
    sensors: [{id: main, source: left.mp4}]
    streams: [{name: main, sensor: main}]
  - id: right
    sensors: [{id: main, source: right.mp4}]
    streams: [{name: main, sensor: main}]
scenes:
  - {id: yard, cameras: [left, right, door]}
"""


#: A restart that fires for the last time as the hour ends.
FOUR_TIMES = {"every": "20m", "times": 4}
OUTAGE = {"mode": "stall", "interval": 5, "duration": 5}


def scenario(*steps: dict[str, Any], duration: object = "01:00:00") -> Scenario:
    return Scenario.model_validate({"scenario": "nightly", "duration": duration, "steps": steps})


def step(**values: Any) -> dict[str, Any]:
    return {"at": "5m", "targets": ["gate"], "action": "disconnect", "for": "30s", **values}


def running(camera: CameraV2, stream: StreamSpec, copy: bool) -> str:
    return "running"


def checked(*steps: dict[str, Any], status: Any = running, stack: str = STACK) -> dict[str, Any]:
    found = check(scenario(*steps), StackV2.model_validate(yaml.safe_load(stack)), status)
    return check_document(scenario(*steps), found)


def codes(found: dict[str, Any]) -> list[tuple[str, str]]:
    return [(problem["path"], problem["code"]) for problem in found["problems"]]


@pytest.mark.parametrize(
    ("written", "seconds"),
    [
        ("01:30:00", 5400),
        ("05:00", 300),
        ("00:00:01.5", 1.5),
        ("1h30m", 5400),
        ("2m", 120),
        ("1.5s", 1.5),
        ("100:00:00", 360_000),
        (90, 90),
        (0.5, 0.5),
    ],
)
def test_a_time_can_be_written_in_several_ways(written: object, seconds: float) -> None:
    assert parse_time(written) == seconds


@pytest.mark.parametrize(
    "written",
    [
        "",
        " ",
        "5",
        "00:90",
        "61:00",
        "30m1h",
        "-5s",
        "1d",
        True,
        None,
        [],
        10**400,
        "9" * 400 + ":00:00",
    ],
)
def test_what_is_not_a_time_is_refused(written: object) -> None:
    with pytest.raises(ValueError, match="a time is written"):
        parse_time(written)


def test_a_time_that_yaml_reads_as_a_number_is_the_same_time() -> None:
    text = """\
scenario: nightly
duration: 12:00:00
steps:
  - {at: 10:00:00, targets: all, action: restart}
  - {at: 1:30, targets: all, action: restart}
"""
    found = parse_scenario(text)
    assert (found.duration, [s.at for s in found.steps]) == (43_200, [36_000, 90])


def test_times_are_shown_as_a_clock() -> None:
    assert [show_time(t) for t in (0, 300, 5400.25, 360_000)] == [
        "00:00:00",
        "00:05:00",
        "01:30:00.250",
        "100:00:00",
    ]


def test_a_step_fires_as_often_as_its_repeat_says() -> None:
    found = scenario(
        step(repeat={"every": "10m", "times": 3}),
        step(repeat={"every": "10m"}),
        step(**{"for": None}),
        {"at": 0, "targets": "all", "action": "restart", "repeat": {"every": "20m"}},
    )
    fired = [found.firings(s) for s in found.steps]
    assert fired[0] == [(300, 330), (900, 930), (1500, 1530)]
    # As often as fits: the last one ends before the hour.
    assert [start for start, _ in fired[1]] == [300, 900, 1500, 2100, 2700, 3300]
    # Without `for`, until the scenario ends.
    assert fired[2] == [(300, 3600)]
    # No restart as the scenario ends.
    assert fired[3] == [(0, 0), (1200, 1200), (2400, 2400)]


def test_a_repeat_that_ends_with_the_scenario_fits() -> None:
    found = scenario(step(at=0.1, **{"for": 1.1}, repeat={"every": 1.2}), duration=12)
    fired = found.firings(found.steps[0])
    assert len(fired) == 10
    assert fired[-1][1] == pytest.approx(12)


@pytest.mark.parametrize(
    ("steps", "message"),
    [
        ([], "at least 1 item"),
        ([step(repeat={"every": "30s"})], "must be longer than `for`"),
        ([step(**{"for": None}, repeat={"every": "5m"})], "needs `for`"),
        ([step(action="restart")], "a restart has no `for`"),
        (
            [step(action="burn")],
            "'refuse', 'fail-auth', 'black', 'noise', 'freeze' or 'degrade'",
        ),
        ([step(action="network")], "needs `faults`"),
        ([step(action="network", faults={})], "at least one fault"),
        ([step(action="network", faults={"seed": 4})], "at least one fault"),
        ([step(action="network", faults={"loss_burst": 9, "queue_ms": 5})], "at least one fault"),
        ([step(faults={"loss": 5})], "goes with the network action"),
        ([step(targets=[])], "targets is `all`"),
        ([step(targets="gate")], "targets is `all`"),
        ([step(targets=["a/b/c"])], "is not the ID"),
        ([step(targets=["gate/"])], "is not the ID"),
        ([step(targets=[4])], "a target is text"),
        ([step(targets=["gate"] * 1001)], "at most 1000 targets"),
        ([step(targets=yaml.safe_load("[off]"))], "quote the ID"),
        ([step(**{"for": "0s"})], "greater than or equal to 1"),
        ([step(at=float("nan"))], "greater than or equal to 0"),
        ([step(unknown=1)], "Extra inputs"),
        ([step()] * 1001, "at most 1000 items"),
        ([step(targets=[f"cam{n}" for n in range(501)])] * 10, "more than 5000 targets"),
        ([step(repeat={"every": "1m", "times": 1})], "greater than or equal to 2"),
        ([step(repeat={"every": "1m", "times": True})], "valid integer"),
        (
            [step(action="network", faults={"loss": 5, "outage": OUTAGE})],
            "takes no `outage`: use the stall or reset action",
        ),
        ([step(action="network", faults={"rate": "9" * 400 + "M"})], "rate is too large"),
    ],
)
def test_a_scenario_that_makes_no_sense_is_refused(
    steps: list[dict[str, Any]], message: str
) -> None:
    with pytest.raises(ValidationError) as refused:
        scenario(*steps)
    assert message in str(refused.value)


def test_the_name_and_the_duration_are_checked() -> None:
    for change in ({"scenario": "a b"}, {"duration": "168h1s"}, {"duration": 0}):
        with pytest.raises(ValidationError):
            Scenario.model_validate(
                {"scenario": "nightly", "duration": 60, "steps": [step(at=0)], **change}
            )


@pytest.mark.parametrize(
    ("text", "message"),
    [
        ("scenario: a\n\tb: 1", "invalid YAML at line 2, column 1: found character"),
        ("duration: 1h\nduration: 2h", "line 2, column 1: 'duration' is given twice"),
        # A forgotten dash: the first step would vanish.
        ("steps:\n  - at: 1m\n    for: 5s\n    at: 2m\n", "line 4, column 5: 'at' is given twice"),
        ("scenario: 2026-02-30", "a date that does not exist; quote it"),
        ('scenario: !!timestamp "x"', "quote it"),
        ('scenario: !!bool "x"', "quote it"),
        ('scenario: !!int ""', "quote it"),
        ("[" * 5000, "nested too deeply"),
        ("a: \x00", "invalid YAML"),
    ],
)
def test_what_is_not_yaml_is_refused_with_its_place(text: str, message: str) -> None:
    with pytest.raises(ScenarioSyntaxError) as refused:
        parse_scenario(text)
    assert message in str(refused.value)


def test_a_step_can_be_written_once_and_used_again() -> None:
    text = """\
scenario: nightly
duration: 1h
steps:
  - &drop {at: 1m, targets: all, action: disconnect, for: 5s}
  - {<<: *drop, at: 2m}
"""
    assert [s.at for s in parse_scenario(text).steps] == [60, 120]


def test_every_step_that_does_not_fit_is_named() -> None:
    found = checked(
        step(at="01:00:00"),
        step(at="59m45s", targets=["left"]),
        step(at=0, targets=["right"], repeat={"every": "20m", "times": 4}),
        step(at=0, targets=["lobby"], action="restart", **{"for": None}, repeat=FOUR_TIMES),
        step(at="59m50s", action="stall", repeat={"every": "10m"}),
        step(at=0, targets=["nope"]),
    )
    assert codes(found) == [
        *((f"steps.{index}.at", "too_late") for index in range(5)),
        ("steps.5.targets.0", "unknown_target"),
    ]
    assert [problem["message"] for problem in found["problems"]][:4] == [
        "starts at 01:00:00; the scenario ends at 01:00:00",
        "ends at 01:00:15; the scenario ends at 01:00:00",
        "ends at 01:00:30; the scenario ends at 01:00:00",
        "ends at 01:00:00; the scenario ends at 01:00:00",
    ]


def test_a_scenario_cannot_fire_without_end() -> None:
    every_second = {"at": 0, "targets": "all", "action": "restart", "repeat": {"every": 1}}
    assert scenario(every_second, duration=MAX_FIRINGS)
    with pytest.raises(ValidationError, match="more than 5000 times"):
        scenario(every_second, duration="168h")


def test_targets_name_cameras_streams_scenes_or_all() -> None:
    found = checked(
        step(at=0, targets=["gate", "gate/main", "lobby"]),
        step(at=60, targets=["yard"]),
        step(at=120, targets="all"),
        step(at=180, targets=["left/main"], action="restart", **{"for": None}),
    )
    assert found["ok"] and found["problems"] == []
    assert [s["targets"] for s in found["steps"]] == [
        ["gate/main", "lobby/main", "lobby/sub"],
        # A scene and `all` stand for the cameras that are enabled.
        ["left/main", "right/main"],
        ["gate/main", "lobby/main", "lobby/sub", "left/main", "right/main"],
        ["left/main"],
    ]
    assert found["steps"][0]["firings"] == [{"at": 0, "until": 30}]
    assert (found["scenario"], found["duration"]) == ("nightly", 3600)


def test_a_camera_named_all_is_only_a_camera() -> None:
    stack = STACK.replace("id: gate", "id: all", 1)
    assert checked(step(targets=["all"]), stack=stack)["steps"][0]["targets"] == ["all/main"]


def test_every_target_that_cannot_be_acted_on_is_named() -> None:
    found = checked(step(targets=["nope", "gate/nope", "nope/main", "door", "yard/main"]))
    assert not found["ok"]
    assert codes(found) == [
        ("steps.0.targets.0", "unknown_target"),
        ("steps.0.targets.1", "unknown_target"),
        ("steps.0.targets.2", "unknown_target"),
        ("steps.0.targets.3", "camera_disabled"),
        ("steps.0.targets.4", "unknown_target"),
    ]
    messages = [problem["message"] for problem in found["problems"]]
    assert messages[:3] == [
        "no camera or scene 'nope'",
        "camera 'gate' has no stream 'nope'",
        "no camera 'nope'",
    ]


def test_a_target_with_no_enabled_camera_is_a_problem() -> None:
    off = STACK.replace(
        "sensors: [{id: main, source:", "enabled: false\n    sensors: [{id: main, source:"
    )
    off = off.replace("enabled: false\n    enabled: false", "enabled: false")
    found = checked(step(at=0, targets="all"), step(targets=["yard"]), stack=off)
    assert codes(found) == [("steps.0.targets", "no_target"), ("steps.1.targets.0", "no_target")]


def test_a_network_step_needs_the_faulted_copy() -> None:
    found = checked(
        step(targets=["gate"], action="stall"),
        step(targets=["gate", "lobby"], action="network", faults={"loss": 5}, at=60),
    )
    assert codes(found) == [("steps.1.targets", "no_network_copy")]
    assert found["problems"][0]["message"] == (
        "no faulted copy to act on: lobby/main, lobby/sub; add `network: {}` to the stream"
    )


def test_a_stream_or_a_copy_that_does_not_run_is_a_problem() -> None:
    def status(camera: CameraV2, stream: StreamSpec, copy: bool) -> str:
        return "running" if copy or camera.id != "gate" else "failed"

    found = checked(step(targets=["gate", "left"]), step(action="reset"), status=status)
    assert codes(found) == [("steps.0.targets", "not_running")]
    assert found["problems"][0]["message"] == "not running: gate/main (failed)"


def test_streams_published_together_stop_together() -> None:
    found = checked(step(targets=["lobby/sub"]))
    assert codes(found) == [("steps.0.targets", "published_together")]
    assert "lobby/sub cannot stop alone: lobby/main would stop with it" in str(found["problems"])
    assert checked(step(targets=["lobby/sub", "lobby/main"]))["ok"]

    capture = """\
version: 2
cameras:
  - id: site
    sensors: [{id: main, source: site.pcap}]
    streams:
      - {name: exact, sensor: main}
      - {name: small, sensor: main, mode: transcode}
"""
    # The re-encoded stream reads the exact one, not the other way round.
    assert checked(step(targets=["site/small"]), stack=capture)["ok"]
    assert codes(checked(step(targets=["site/exact"]), stack=capture)) == [
        ("steps.0.targets", "published_together")
    ]
    # On a clock, each stream has its own publisher.
    clocked = """\
version: 2
cameras:
  - id: pair
    sensors: [{id: a, source: a.mp4}, {id: b, source: b.mp4}]
    streams:
      - {name: a, sensor: a}
      - {name: b, sensor: b}
      - {name: small, sensor: b, mode: transcode}
"""
    assert checked(step(targets=["pair/b"]), stack=clocked)["ok"]


def test_a_run_says_which_streams_its_picture_effects_restart() -> None:
    assert checked(step(targets=["lobby/sub"], action="stall"))["restarts"] == []
    found = checked(
        step(targets=["lobby/sub"], action="black"),
        step(targets=["gate"], action="freeze"),
        step(targets=["gate"], action="noise", at="10m"),
        step(targets=["left"], action="disconnect"),
    )
    assert found["ok"], "a picture changes alone, whatever the stream is published with"
    # Both streams of the sensor, whose ffmpeg gets the filters.
    assert found["restarts"] == ["lobby/main", "lobby/sub", "gate/main"]


def test_a_run_says_which_streams_play_from_their_start() -> None:
    stack = """\
version: 2
devices: {enabled: true}
cameras:
  - id: gate
    sensors: [{id: main, source: a.mp4}]
    streams: [{name: main, sensor: main}, {name: sub, sensor: main}]
  - id: site
    sensors: [{id: main, source: site.pcap}]
    streams: [{name: exact, sensor: main}, {name: small, sensor: main, mode: transcode}]
  - id: door
    enabled: false
    sensors: [{id: main, source: a.mp4}]
    streams: [{name: main, sensor: main}]
  - id: live
    sensors: [{id: main, source: "rtsp://10.0.0.1/a"}]
    streams: [{name: main, sensor: main}]
  - id: desk
    sensors: [{id: main, source: "device://test-pattern"}]
    streams: [{name: main, sensor: main}]
"""
    names = ["gate/main", "gate/sub", "site/exact", "site/small"]
    assert checked(step(), stack=stack)["rewinds"] == names

    def status(camera: CameraV2, stream: StreamSpec, copy: bool) -> str:
        return {"exact": "stopped", "small": "failed", "sub": "suspended"}.get(
            stream.name, "running"
        )

    assert checked(step(), stack=stack, status=status)["rewinds"] == names[:2]


def test_random_faults_are_drawn_from_the_seed_of_the_scenario() -> None:
    loss = step(action="network", faults={"loss": 5})
    given = step(action="network", faults={"loss": 5, "seed": 7}, at="10m")

    def seeds(found: Scenario) -> list[int | None]:
        faults = [found.faults(s, t) for s in found.steps for t in ("gate/main", "left/main")]
        return [f.seed for f in faults if f is not None]

    first = seeds(scenario(loss, given))
    assert None not in first and first[0] != first[1] and first[2:] == [7, 7]
    assert seeds(scenario(step(), loss, given)) == first, "adding a step changes no other"
    other = scenario(loss, given)
    other.seed = 1
    assert seeds(other)[0] != first[0] and seeds(other)[2:] == [7, 7]
    assert scenario(step()).faults(scenario(step()).steps[0], "gate/main") is None
    for wrong in (-1, "1", True, 1.5, 2**53):
        with pytest.raises(ValidationError):
            Scenario.model_validate(
                {"scenario": "n", "duration": 60, "seed": wrong, "steps": [step(at=0)]}
            )


def test_a_picture_that_no_ffmpeg_encodes_cannot_change() -> None:
    stack = """\
version: 2
cameras:
  - id: site
    sensors: [{id: main, source: site.pcap}]
    streams:
      - {name: exact, sensor: main}
      - {name: small, sensor: main, mode: transcode}
  - id: left
    sensors: [{id: main, source: left.mp4}]
    streams: [{name: main, sensor: main}]
  - id: right
    sensors: [{id: main, source: right.mp4}]
    streams: [{name: main, sensor: main}]
scenes: [{id: yard, cameras: [left, right]}]
"""
    found = checked(step(targets=["site", "left"], action="black"), stack=stack)
    assert codes(found) == [("steps.0.targets", "fixed_picture")]
    assert found["problems"][0]["message"] == (
        "the picture cannot change: site/exact (served as captured: target a re-encoded stream), "
        "left/main (on a clock) (see Media paths in docs/camera-model.md)"
    )
    # Read faster than it plays, a file has no time to switch at.
    alone = stack.replace("cameras: [left, right]", "cameras: [left]")
    fast = alone.replace("source: right.mp4", "source: right.mp4, realtime: false")
    found = checked(step(targets=["right"], action="freeze"), stack=fast)
    assert codes(found) == [("steps.0.targets", "fixed_picture")]
    assert "right/main (realtime: false)" in found["problems"][0]["message"]
    # Alone in its scene, a camera is on no clock.
    assert checked(step(targets=["site/small", "left"], action="black"), stack=alone)["ok"]


def test_streams_that_have_a_publisher_of_their_own_stop_alone() -> None:
    stack = """\
version: 2
cameras:
  - id: cam
    sensors: [{id: a, source: "rtsp://10.0.0.1/a"}, {id: b, source: "rtsp://10.0.0.1/b"}]
    streams:
      - {name: a, sensor: a, network: {}}
      - {name: a2, sensor: a, network: {}}
      - {name: low, sensor: a, source: "rtsp://10.0.0.1/low"}
      - {name: b, sensor: b}
  - id: one
    sensors: [{id: s, source: a.mp4}]
    streams: [{name: main, sensor: s}, {name: sub, sensor: s, mode: transcode}]
  - id: two
    sensors: [{id: s, source: a.mp4}]
    streams: [{name: main, sensor: s}]
scenes: [{id: yard, cameras: [one, two]}]
"""
    for target in ("cam/low", "cam/b", "one/main", "one/sub"):
        assert checked(step(targets=[target]), stack=stack)["ok"], target
    found = checked(step(targets=["cam/a"]), stack=stack)
    assert "cam/a cannot stop alone: cam/a2 would" in found["problems"][0]["message"]
    # A faulted copy has its own link, whatever publishes the stream.
    assert checked(step(targets=["cam/a"], action="stall"), stack=stack)["ok"]

    # The rule is the one the engine groups its publishers by.
    model = StackV2.model_validate(yaml.safe_load(stack))
    served = {camera.name: camera for camera in to_v1(model).cameras}
    for camera in model.cameras:
        for stream in camera.streams:
            spec = served[camera.stream_path(stream)]
            shared = [
                other.name
                for other in camera.streams
                if other is stream
                or (spec.sensor and served[camera.stream_path(other)].sensor == spec.sensor)
            ]
            assert [other.name for other in model.published_with(camera, stream)] == shared


def test_two_steps_cannot_act_on_one_stream_at_once() -> None:
    found = checked(
        step(at=0, **{"for": "2m"}),
        step(at=60, targets="all"),
        step(at=120),
        step(at=130, targets=["gate"], action="restart", **{"for": None}),
    )
    assert codes(found) == [("steps.1.at", "overlap"), ("steps.3.at", "overlap")]
    assert found["problems"][0]["message"] == "at 00:01:00, step 1 still acts on gate/main"


def test_steps_that_touch_do_not_overlap() -> None:
    assert checked(step(at=0), step(at=30), step(at=60, action="restart", **{"for": None}))["ok"]
    # Whatever the rounding of 0.1 + 1.1, which is more than 1.2.
    assert checked(step(at=0.1, **{"for": 1.1}), step(at=1.2))["ok"]
    # The faulted copy is apart from the stream.
    assert checked(step(), step(action="stall"))["ok"]
    twice = step(action="restart", **{"for": None})
    assert codes(checked(twice, twice)) == [("steps.1.at", "overlap")]
    # A long step hides behind a short one that started later.
    found = checked(step(at=0, **{"for": "10m"}), step(at=60), step(at=300))
    assert codes(found) == [("steps.1.at", "overlap"), ("steps.2.at", "overlap")]


def test_problems_come_in_the_order_of_the_file() -> None:
    found = checked(step(), step(), step(targets=["nope"]))
    assert codes(found) == [("steps.1.at", "overlap"), ("steps.2.targets.0", "unknown_target")]


def test_a_repeated_overlap_is_said_once() -> None:
    again = {"every": "1m", "times": 10}
    assert codes(checked(step(repeat=again), step(repeat=again))) == [("steps.1.at", "overlap")]


SCENARIO = """\
scenario: nightly
duration: 01:00:00
steps:
  - {at: 00:05:00, targets: [lobby], action: disconnect, for: 30s, repeat: {every: 10m, times: 2}}
"""

#: Ten levels of aliases: a hundred bytes that print as ten billion characters.
ALIASES = "a: &a [x, x, x, x, x, x, x, x, x, x]\n" + "".join(
    f"{b}: &{b} [{', '.join([f'*{a}'] * 10)}]\n"
    for a, b in zip("abcdefghi", "bcdefghij", strict=True)
)


@pytest.fixture
def engine(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Iterator[Controller]:
    monkeypatch.setenv("VCAM_STATE_DIR", str(tmp_path / "state"))
    config = tmp_path / "cameras.yaml"
    revision = ConfigStore(config).commit(STACK, expected_revision=None).revision
    stack = parse_stack_text(STACK, config)
    runtime = Supervisor(stack, None, work_dir=tmp_path / "runtime")
    controller = Controller(
        runtime, config, effective=lambda s: s, spec=stack.control, revision=revision
    )
    controller.tick(runtime)
    yield controller
    runtime.shutdown()
    controller.withdraw_discovery()


def test_the_api_checks_a_scenario(engine: Controller) -> None:
    with TestClient(
        create_app(engine),
        base_url="http://localhost",
        headers={"Authorization": f"Bearer {engine.token}"},
    ) as client:
        assert "scenarios" in client.get("/api/v2/status").json()["capabilities"]
        answer = client.post("/api/v2/scenarios/check", json={"text": SCENARIO})
        assert answer.status_code == 200
        found = answer.json()
        # Nothing runs in this engine: the steps are there, and the reason with them.
        assert found["ok"] is False
        assert codes(found) == [("steps.0.targets", "not_running")]
        assert found["steps"] == [
            {
                "action": "disconnect",
                "targets": ["lobby/main", "lobby/sub"],
                "firings": [{"at": 300.0, "until": 330.0}, {"at": 900.0, "until": 930.0}],
            }
        ]
        for text, path in (
            (SCENARIO.replace("30s", "soon"), "steps.0.for"),
            ("steps: [", ""),
            ("", ""),
            ("just text", ""),
            ("scenario: 2026-02-30", ""),
            (ALIASES + SCENARIO.replace("[lobby]", "[*j]"), "steps.0.targets"),
        ):
            answer = client.post("/api/v2/scenarios/check", json={"text": text})
            error = answer.json()["error"]
            assert (answer.status_code, error["code"]) == (422, "validation_failed")
            assert error["details"]["errors"][0]["path"] == path


def test_a_copy_whose_stream_is_down_is_a_problem(
    engine: Controller, monkeypatch: pytest.MonkeyPatch
) -> None:
    text = SCENARIO.replace("lobby", "gate").replace("disconnect", "stall")
    for stream, copy, message in (
        ("running", "running", None),
        ("failed", "running", "faulted copy not running: gate/main (failed)"),
        ("running", "starting", "faulted copy not running: gate/main (starting)"),
    ):
        state = {"status": stream, "network": {"status": copy}}
        monkeypatch.setattr(V2Views, "stream_state", lambda *a, state=state: state)
        found = check_scenario(engine, text)
        assert [p["message"] for p in found["problems"]] == ([message] if message else [])


def test_the_command_checks_a_file(
    engine: Controller, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    file = tmp_path / "nightly.yaml"
    file.write_text(SCENARIO, encoding="utf-8")
    monkeypatch.setenv("COLUMNS", "200")

    def run(*options: str, path: Path = file) -> Result:
        config = str(tmp_path / "cameras.yaml")
        return CliRunner().invoke(app, ["scenario", "check", str(path), "-c", config, *options])

    server = ControlServer(engine)
    try:
        server.start()
        engine.publish_discovery(server.endpoint)

        refused = run()
        assert refused.exit_code == 1, refused.output
        row = next(line for line in refused.output.splitlines() if "disconnect" in line)
        assert row.split() == (
            ["1", "00:05:00", "disconnect", "00:00:30", "2", "lobby/main,", "lobby/sub"]
        )
        assert "nightly (01:00:00) cannot run on this engine" in refused.output
        assert "step 1: not running" in refused.output
        as_json = run("--json")
        assert as_json.exit_code == 1
        assert codes(json.loads(as_json.output)) == [("steps.0.targets", "not_running")]

        state = {"status": "running", "network": None}
        with monkeypatch.context() as patch:
            patch.setattr(V2Views, "stream_state", lambda *a: state)
            passed = run()
            assert passed.exit_code == 0, passed.output
            assert "can run on this engine" in passed.output
            files = "from the start of their file: gate/main, lobby/main, lobby/sub, left/main"
            assert files in passed.output and "as it ends" not in passed.output
            file.write_text(SCENARIO.replace("disconnect", "black"), encoding="utf-8")
            assert "once more as it ends: " in run().output
            file.write_text(SCENARIO, encoding="utf-8")
            assert json.loads(run("--json").output)["ok"] is True

        # Steps count from one, as in the messages.
        file.write_text(SCENARIO.replace("30s", "soon") + "  - {at: 1m}\n", encoding="utf-8")
        invalid = run()
        assert invalid.exit_code == 1
        assert "  - step 1, for: a time is written" in invalid.output
        assert "  - step 2, targets: Field required" in invalid.output
        file.write_text("steps: 4\nsteps: 5\n", encoding="utf-8")
        assert "  - invalid YAML at line 2, column 1: 'steps' is given twice" in run().output

        assert "cannot read" in run(path=tmp_path / "missing.yaml").output
        file.write_bytes(b"\xff\xfe\x00")
        unreadable = run()
        assert unreadable.exit_code == 1 and "cannot read" in unreadable.output

        file.write_text(SCENARIO, encoding="utf-8")
        monkeypatch.setattr("vcam.control_api.CAPABILITIES", ["cameras", "v2-writes"])
        assert "does not offer 'scenarios'" in run().output
    finally:
        server.stop()


def test_the_client_says_why_a_file_is_refused(engine: Controller) -> None:
    server = ControlServer(engine)
    try:
        server.start()
        client = ControlClientV2.connect(server.endpoint, token=engine.token)
        assert client.check_scenario(SCENARIO)["scenario"] == "nightly"
        with pytest.raises(ControlClientError) as refused:
            client.check_scenario("steps: 4")
        assert refused.value.code == "validation_failed"
        paths = [error["path"] for error in refused.value.details["errors"]]
        assert paths == ["scenario", "duration", "steps"]
    finally:
        server.stop()


def test_new_readers_are_turned_away_where_the_stream_is_served() -> None:
    refuse = step(targets=["lobby/sub"], action="refuse")
    (problem,) = checked(refuse)["problems"]
    assert problem["code"] == "no_network_copy" and "lobby/sub" in problem["message"]
    # One stream of a sensor alone, a stream without a copy, and beside the other faults.
    fail = step(targets=["lobby/sub"], action="fail-auth")
    assert checked(fail)["ok"]
    assert checked(fail, step(targets=["lobby"]))["ok"]
    gate = [step(targets=["gate"], action=a) for a in ("refuse", "stall", "disconnect")]
    assert checked(*gate)["ok"]
    (problem,) = checked(gate[0], step(targets=["gate"], action="fail-auth"))["problems"]
    assert problem["code"] == "overlap"
