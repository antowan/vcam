"""Running a scenario: its steps in time, undone, and what the API and the command say of it."""

# ruff: noqa: F811 - `engine` is a fixture of test_scenario

from __future__ import annotations

import concurrent.futures
import json
import queue
import threading
import time
from collections.abc import Callable, Iterator
from concurrent.futures import Future
from pathlib import Path
from typing import Any

import pytest
import yaml
from fastapi.testclient import TestClient
from typer.testing import CliRunner

from test_scenario import STACK, engine, running, scenario  # noqa: F401 - engine is a fixture
from vcam import control_cli_scenarios, control_scenarios, scenario_run
from vcam.capture_host import LinkFault
from vcam.cli import app
from vcam.commands import (
    LinkCommand,
    PictureCommand,
    ReadyCommand,
    StepResult,
    StreamsCommand,
)
from vcam.control import Controller
from vcam.control_api import ControlServer, create_app
from vcam.control_client import ControlClientError
from vcam.control_client_v2 import ControlClientV2
from vcam.control_scenarios import ScenarioRuns, _publishers
from vcam.control_v2 import V2Views
from vcam.model_v2 import StackV2, to_v1
from vcam.netfaults import OutageMode, Refusal
from vcam.picture import PictureEffect
from vcam.refusals import RefuseCommand
from vcam.scenario import PlannedStep, Step, check
from vcam.scenario_run import Begun, ScenarioRun, Undone
from vcam.supervisor import Supervisor

Command = StreamsCommand | LinkCommand | RefuseCommand | ReadyCommand | PictureCommand

# -- the run on its own ------------------------------------------------------------


class Fake:
    """Streams that note what is done to them, and when."""

    def __init__(self) -> None:
        self.done: list[str] = []
        self.serving = True
        self.prepared = Begun()
        self.undo_errors: list[str | None] = []
        self.events: list[dict[str, Any]] = []

    def prepare(self, stopped: Callable[[], bool]) -> Begun:
        return self.prepared

    def begin(self, step: Step, planned: PlannedStep) -> Begun:
        name = f"{planned.action.value} {planned.target_names[0]}"
        self.done.append(name)

        def undo() -> Undone:
            self.done.append(f"end {name}")
            return Undone(self.undo_errors.pop(0) if self.undo_errors else None)

        return Begun(None if step.action == "restart" else undo, at=time.monotonic())

    def run(self, *steps: dict[str, Any], duration: object = "3s") -> ScenarioRun:
        found = scenario(*steps, duration=duration)
        checked = check(found, StackV2.model_validate(yaml.safe_load(STACK)), running)
        assert not checked.problems
        run = ScenarioRun(
            found, checked, self.prepare, self.begin, lambda: self.serving, self.events.append
        )
        run.start()
        return run


@pytest.fixture
def fake(monkeypatch: pytest.MonkeyPatch) -> Fake:
    monkeypatch.setattr(scenario_run, "LOOK_SECONDS", 0.05)
    return Fake()


def off(target: str, at: object, **values: Any) -> dict[str, Any]:
    return {"at": at, "targets": [target], "action": "disconnect", **values}


def until(condition: Callable[[], bool], timeout: float = 10) -> None:
    deadline = time.monotonic() + timeout
    while not condition():
        assert time.monotonic() < deadline, "too long"
        time.sleep(0.02)


def test_steps_fire_in_time_and_are_undone(fake: Fake) -> None:
    run = fake.run(
        off("gate", 1.2, **{"for": 1}),
        off("gate", 0.2, **{"for": 1}),
        {"at": 0.5, "targets": ["left"], "action": "restart"},
        off("right", 2.2),
    )
    assert run.active and run.wait(10)
    assert fake.done == [
        "disconnect gate/main",
        "restart left/main",
        "end disconnect gate/main",  # what ends comes before what starts at that time
        "disconnect gate/main",
        "end disconnect gate/main",
        "disconnect right/main",
        "end disconnect right/main",
    ]
    said = run.to_dict()
    assert (said["status"], run.active) == ("completed", False)
    assert said["elapsed"] >= 3
    for firing in said["firings"]:
        assert 0 <= firing["started_at"] - firing["at"] < 5
        assert 0 <= firing["ended_at"] - firing["until"] < 5
        assert firing["error"] is None
    phases = [event.get("phase") for event in fake.events]
    assert phases == ["started", "started", "ended", "started", "ended", "started", "ended", None]
    assert fake.events[-1]["status"] == "completed"


def test_a_stopped_run_undoes_what_is_on_and_fires_nothing_more(fake: Fake) -> None:
    run = fake.run(off("gate", 0, **{"for": 30}), off("left", 30), duration=60)
    until(lambda: len(fake.events) == 1)
    run.stop()
    assert run.wait(5)
    assert fake.done == ["disconnect gate/main", "end disconnect gate/main"]
    first, second = run.to_dict()["firings"]
    assert run.status == "stopped"
    assert first["ended_at"] < 5
    assert second["started_at"] is second["ended_at"] is None


def test_the_time_of_a_run_starts_once_the_streams_are_ready(fake: Fake) -> None:
    ready = threading.Event()

    def give_back() -> Undone:
        fake.done.append("given back")
        return Undone(fake.undo_errors.pop(0) if fake.undo_errors else None)

    def prepare(stopped: Callable[[], bool]) -> Begun:
        assert ready.wait(5)
        return Begun(give_back)

    fake.prepare = prepare  # type: ignore[method-assign]
    run = fake.run(off("gate", 0, **{"for": 1}), duration=1)
    time.sleep(0.3)
    said = run.to_dict()
    assert (said["status"], said["elapsed"], said["finished_at"]) == ("preparing", 0, None)
    asked = said["started_at"]
    ready.set()
    assert run.wait(5)
    said = run.to_dict()
    assert (said["status"], said["error"]) == ("completed", None)
    assert said["started_at"] >= asked + 0.3
    assert said["firings"][0]["started_at"] < 0.3
    assert fake.done == ["disconnect gate/main", "end disconnect gate/main", "given back"]

    fake.undo_errors = [None, "busy", "busy", "gone"]
    run = fake.run(off("gate", 0, **{"for": 1}), duration=1)
    assert run.wait(5)
    assert (run.status, run.error) == ("completed", "gone")


def test_a_run_whose_streams_are_not_ready_fires_nothing(fake: Fake) -> None:
    given_back: list[bool] = []

    def give_back() -> Undone:
        given_back.append(True)
        return Undone()

    fake.prepared = Begun(give_back, "gate/main does not publish")
    run = fake.run(off("gate", 0), duration=1)
    assert run.wait(5)
    said = run.to_dict()
    assert (said["status"], said["error"]) == ("failed", "gate/main does not publish")
    assert said["firings"][0]["started_at"] is None and said["elapsed"] == 0
    assert (fake.done, given_back) == ([], [True])

    # Unless that is because it was stopped, or the engine was.
    fake.serving = False
    run = fake.run(off("gate", 0), duration=1)
    assert run.wait(5)
    assert (run.status, run.error, fake.done) == ("interrupted", None, [])


def test_an_effect_says_when_it_really_ended(fake: Fake) -> None:
    begin = fake.begin

    def ahead(step: Step, planned: PlannedStep) -> Begun:
        begun = begin(step, planned)
        begun.undo = lambda: Undone(at=time.monotonic() + 0.9)
        return begun

    given_back: list[float] = []

    def give_back() -> Undone:
        given_back.append(time.monotonic() - run._origin)
        return Undone()

    fake.prepared = Begun(give_back)
    fake.begin = ahead  # type: ignore[method-assign]
    run = fake.run(off("gate", 0, **{"for": 1}), duration=1)
    assert run.wait(5)
    ended = run.to_dict()["firings"][0]["ended_at"]
    assert 1.9 <= ended < 2.5
    assert given_back[0] >= ended - 0.01, "its ffmpeg stops once the picture is back"


def test_a_run_ends_when_the_engine_stops(fake: Fake) -> None:
    run = fake.run(off("gate", 0), duration=60)
    until(lambda: len(fake.events) == 1)
    fake.undo_errors = ["not being served"]
    fake.serving = False
    assert run.wait(5)
    assert run.status == "interrupted"
    assert fake.done[-1] == "end disconnect gate/main", "or it would stay stopped"
    assert run.to_dict()["firings"][0]["end_error"] is None


def test_what_undoes_a_step_is_tried_again(fake: Fake) -> None:
    fake.undo_errors = ["busy", None, "busy", "busy", "gone"]
    run = fake.run(off("gate", 0, **{"for": 1}), off("left", 1.5, **{"for": 1}))
    assert run.wait(10)
    assert [firing["end_error"] for firing in run.to_dict()["firings"]] == [None, "gone"]
    assert run.status == "completed"


def test_the_streams_come_back_whatever_goes_wrong(fake: Fake) -> None:
    begin = fake.begin

    def broken(step: Step, planned: PlannedStep) -> Begun:
        if planned.target_names == ["left/main"]:
            raise RuntimeError("a bug")
        return begin(step, planned)

    fake.begin = broken  # type: ignore[method-assign]
    run = fake.run(off("gate", 0), off("left", 0.2))
    assert run.wait(5)
    assert run.status == "interrupted"
    assert fake.done == ["disconnect gate/main", "end disconnect gate/main"]


def test_a_bug_in_one_undo_leaves_no_other_stream_behind(fake: Fake) -> None:
    begin = fake.begin

    def broken(step: Step, planned: PlannedStep) -> Begun:
        begun = begin(step, planned)
        if planned.target_names == ["gate/main"]:
            begun.undo = lambda: {}["a bug"]
        return begun

    fake.begin = broken  # type: ignore[method-assign]
    run = fake.run(off("gate", 0), off("left", 0), duration=1)
    assert run.wait(10)
    assert (run.status, run.active) == ("completed", False)
    assert fake.done[-1] == "end disconnect left/main"
    assert [firing["end_error"] for firing in run.to_dict()["firings"]] == ["'a bug'", None]


def test_the_time_of_a_run_does_not_follow_the_clock_of_the_host(
    fake: Fake, monkeypatch: pytest.MonkeyPatch
) -> None:
    run = fake.run(off("gate", 0), duration=1)
    now = time.time
    monkeypatch.setattr(time, "time", lambda: now() - 3600)
    assert run.wait(10)
    assert 1 <= run.to_dict()["elapsed"] < 60


# -- on an engine ------------------------------------------------------------------


class Commands:
    """What the engine is asked, answered at once; ``fail`` says which it refuses."""

    def __init__(self) -> None:
        self.asked: list[Command] = []
        self.fail: Callable[[Any], Exception | None] = lambda command: None
        self.errors: list[str] = []
        self.rewound: list[ReadyCommand] = []
        """What only started the files of a run, which every run does."""
        self.ahead = 0.0
        """How long after the command a picture changes."""

    def submit(self, command: Command) -> Future:
        if isinstance(command, ReadyCommand) and command.streams and not command.effects:
            self.rewound.append(command)
            command.future.set_result(StepResult(time.monotonic(), []))
            return command.future
        self.asked.append(command)
        error = self.fail(command)
        if error is None:
            ahead = self.ahead if isinstance(command, PictureCommand) else 0
            of_a_run = isinstance(command, Command)
            done = StepResult(time.monotonic() + ahead, self.errors) if of_a_run else {}
            command.future.set_result(done)
        else:
            command.future.set_exception(error)
        return command.future


@pytest.fixture
def commands(engine: Controller, monkeypatch: pytest.MonkeyPatch) -> Iterator[Commands]:
    """``engine``, serving every stream, with its commands caught."""
    caught = Commands()
    monkeypatch.setattr(scenario_run, "LOOK_SECONDS", 0.05)
    monkeypatch.setattr(control_scenarios, "START_SECONDS", 0)
    monkeypatch.setattr(engine.supervisor, "submit", caught.submit)
    monkeypatch.setattr(engine.supervisor, "engine_state", "running")
    state = {"status": "running", "network": {"status": "running"}}
    monkeypatch.setattr(V2Views, "stream_state", lambda *a: state)
    yield caught
    threads = {"vcam-scenario", "vcam-run-record"}
    until(lambda: not any(t.name in threads for t in threading.enumerate()))


@pytest.fixture
def client(engine: Controller) -> Iterator[TestClient]:
    headers = {"Authorization": f"Bearer {engine.token}"}
    with TestClient(create_app(engine), base_url="http://localhost", headers=headers) as api:
        yield api


def text(*steps: dict[str, Any], duration: object = 60) -> str:
    return yaml.safe_dump({"scenario": "nightly", "duration": duration, "steps": list(steps)})


def test_the_api_runs_one_scenario_at_a_time(
    engine: Controller,
    commands: Commands,
    client: TestClient,
) -> None:
    assert "scenario-runs" in client.get("/api/v2/status").json()["capabilities"]
    assert client.get("/api/v2/runs").json() == {"runs": []}
    started = client.post("/api/v2/runs", json={"text": text(off("lobby", 0))})
    assert started.status_code == 201
    run_id = started.json()["id"]
    until(lambda: len(commands.asked) == 1)
    second = client.post("/api/v2/runs", json={"text": text(off("gate", 0))})
    assert (second.status_code, second.json()["error"]["code"]) == (409, "run_active")
    assert second.json()["error"]["details"] == {"id": run_id}

    seen = client.get(f"/api/v2/runs/{run_id}").json()
    assert (seen["status"], seen["finished_at"]) == ("running", None)
    assert seen["steps"][0]["targets"] == ["lobby/main", "lobby/sub"]
    stopped = client.post(f"/api/v2/runs/{run_id}/stop")
    assert (stopped.status_code, stopped.json()["status"]) == (200, "stopped")
    assert client.post(f"/api/v2/runs/{run_id}/stop").json()["status"] == "stopped"
    stop, start = commands.asked
    assert isinstance(stop, StreamsCommand) and isinstance(start, StreamsCommand)
    assert (stop.action, start.action) == ("stop", "start")
    assert stop.streams == start.streams == ((8554, "lobby/main"), (8554, "lobby/sub"))

    [listed] = client.get("/api/v2/runs").json()["runs"]
    assert (listed["id"], listed["status"], "firings" in listed) == (run_id, "stopped", False)
    kinds = [event["event"] for event in engine.events_v2.since(0)]
    assert kinds.count("run") == 3
    missing = client.get("/api/v2/runs/nothing")
    assert (missing.status_code, missing.json()["error"]["code"]) == (404, "run_not_found")


def test_a_scenario_that_cannot_run_is_refused_with_its_problems(
    engine: Controller,
    commands: Commands,
    client: TestClient,
) -> None:
    refused = client.post("/api/v2/runs", json={"text": text(off("nowhere", 0))}).json()["error"]
    assert refused["code"] == "scenario_refused"
    assert [p["code"] for p in refused["details"]["problems"]] == ["unknown_target"]
    invalid = client.post("/api/v2/runs", json={"text": "steps: 4"}).json()["error"]
    assert invalid["code"] == "validation_failed"
    assert client.get("/api/v2/runs").json() == {"runs": []}
    assert commands.asked == []


def test_a_network_step_faults_the_copy_and_gives_its_own_faults_back(
    commands: Commands, client: TestClient
) -> None:
    copy = "gate/main@network"
    steps = [
        {"at": 0, "targets": ["gate"], "action": "stall", "for": 1},
        {"at": 1, "targets": ["gate"], "action": "reset", "for": 1},
        {"at": 2, "targets": ["gate"], "action": "network", "faults": {"loss": 5}, "for": 1},
    ]
    run_id = client.post("/api/v2/runs", json={"text": text(*steps, duration=3)}).json()["id"]
    until(lambda: client.get(f"/api/v2/runs/{run_id}").json()["status"] == "completed")
    links = [command.links for command in commands.asked if isinstance(command, LinkCommand)]
    assert len(links) == len(commands.asked) == 6
    assert links[0] == {copy: LinkFault(down=OutageMode.STALL)}
    assert links[2] == {copy: LinkFault(down=OutageMode.RESET)}
    faulted = links[4][copy]
    assert faulted is not None and faulted.faults is not None
    assert (faulted.faults.loss, faulted.down) == (5, None)
    assert links[1] == links[3] == links[5] == {copy: None}


def test_a_step_turns_new_readers_away_and_takes_them_again(
    commands: Commands, client: TestClient
) -> None:
    steps = [
        {"at": 0, "targets": ["gate"], "action": "refuse", "for": 1},
        {"at": 1, "targets": ["gate", "lobby/sub"], "action": "fail-auth", "for": 1},
    ]
    run = client.post("/api/v2/runs", json={"text": text(*steps, duration=2)}).json()
    assert finished(client, run["id"])["status"] == "completed"
    asked = [command for command in commands.asked if isinstance(command, RefuseCommand)]
    copy = (8600, "gate/main@network")
    assert len(asked) == len(commands.asked)
    assert [(c.refusal, c.on, c.holder, set(c.doors)) for c in asked] == [
        (Refusal.REFUSE, True, "run", {copy}),
        (Refusal.REFUSE, False, "run", {copy}),
        (Refusal.FAIL_AUTH, True, "run", {copy, GATE, SUB}),
        (Refusal.FAIL_AUTH, False, "run", {copy, GATE, SUB}),
    ]


def test_a_camera_action_turns_new_readers_away(
    engine: Controller, commands: Commands, client: TestClient, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(engine, "_require_engine", lambda doing: None)

    def act(camera: str, **body: Any) -> dict[str, Any]:
        found = client.post(f"/api/v2/cameras/{camera}/actions", json=body).json()
        if "id" not in found:
            return found["error"]
        return client.get(f"/api/v2/operations/{found['id']}").json()

    assert act("gate", action="fail-auth", **{"for": 30})["status"] == "succeeded"
    (command,) = commands.asked
    assert isinstance(command, RefuseCommand)
    assert (command.holder, command.seconds) == ("action", 30)
    commands.errors = ["the capture server is away"]
    failed = act("gate", action="accept", stream="main")
    assert (failed["status"], failed["error"]["message"]) == ("failed", commands.errors[0])
    assert act("lobby", action="refuse", **{"for": 30})["code"] == "no_network_copy"
    assert act("gate", action="refuse", stream="x", **{"for": 30})["code"] == "stream_not_found"
    assert act("gate", action="refuse")["code"] == "invalid_request"
    assert len(commands.asked) == 2


FX = {"at": 0, "targets": ["lobby/sub", "gate"], "action": "black", "for": 1}
SUB, GATE = (8554, "lobby/sub"), (8554, "gate/main")


def test_a_run_makes_its_streams_ready_for_the_picture_effects(
    engine: Controller, commands: Commands, client: TestClient, monkeypatch: pytest.MonkeyPatch
) -> None:
    late = ["gate/main"] * 3
    monkeypatch.setattr(engine.supervisor, "not_ready", lambda: {late.pop(): ""} if late else {})
    freeze = {"at": 1, "targets": ["gate"], "action": "freeze", "for": 1}
    body = {"text": text(FX, freeze, duration=2)}
    run = finished(client, client.post("/api/v2/runs", json=body).json()["id"])
    assert (run["status"], run["error"], late) == ("completed", None, [])
    assert [firing["error"] for firing in run["firings"]] == [None, None]
    first, *switched, last = commands.asked
    black, frozen = PictureEffect.BLACK, PictureEffect.FREEZE
    assert isinstance(first, ReadyCommand) and isinstance(last, ReadyCommand)
    assert first.effects == {SUB: frozenset({black}), GATE: frozenset({black, frozen})}
    assert last.effects == {}
    assert [(c.streams, c.effect, c.on) for c in switched if isinstance(c, PictureCommand)] == [
        ((SUB, GATE), black, True),
        ((SUB, GATE), black, False),
        ((GATE,), frozen, True),
        ((GATE,), frozen, False),
    ]


def test_two_runs_have_the_same_steps_at_the_same_times(
    engine: Controller, commands: Commands, client: TestClient
) -> None:
    steps = [
        {"at": 0.5, "targets": "all", "action": "restart", "repeat": {"every": 1}},
        {"at": 0.3, "targets": ["gate"], "action": "network", "faults": {"loss": 5}, "for": 1},
        {"at": 1.5, "targets": ["gate"], "action": "network", "faults": {"loss": 5}, "for": 1},
    ]
    runs, sent = [], []
    for _ in range(2):
        body = {"text": text(*steps, duration=3)}
        runs.append(finished(client, client.post("/api/v2/runs", json=body).json()["id"]))
        sent.append(
            [
                command.links if isinstance(command, LinkCommand) else (type(command), command)
                for command in commands.asked
            ]
        )
        commands.asked.clear()
    links = [[item for item in each if isinstance(item, dict)] for each in sent]
    assert links[0] == links[1] and len(links[0]) == 4
    seeds = [link.faults.seed for each in links[0] for link in each.values() if link]
    assert None not in seeds and len(set(seeds)) == 2
    first, second = (run["firings"] for run in runs)
    assert len(first) == len(second) == 5
    for one, other in zip(first, second, strict=True):
        assert (one["step"], one["at"], one["until"]) == (
            other["step"],
            other["at"],
            other["until"],
        )
        # The tolerance that docs/scenarios.md gives, when the engine has nothing else to do.
        assert abs(one["started_at"] - other["started_at"]) < 0.5
        assert abs(one["ended_at"] - other["ended_at"]) < 0.5


def test_the_files_of_a_run_start_from_their_beginning(
    engine: Controller, commands: Commands, client: TestClient, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(control_scenarios, "START_SECONDS", 0.6)
    body = {"text": text(off("gate", 0, **{"for": 1}), duration=1)}
    asked = time.time()
    run = finished(client, client.post("/api/v2/runs", json=body).json()["id"])
    assert 0.6 <= run["started_at"] - asked < 2, "the same time for each run"
    assert run["rewinds"][:2] == ["gate/main", "lobby/main"]
    [ready] = commands.rewound
    assert {GATE, SUB} <= set(ready.streams) and ready.captures == ()

    # With picture effects, one command does both.
    monkeypatch.setattr(engine.supervisor, "not_ready", lambda: {})
    finished(client, client.post("/api/v2/runs", json={"text": text(FX, duration=1)}).json()["id"])
    first = next(c for c in commands.asked if isinstance(c, ReadyCommand))
    assert first.effects.keys() == {SUB, GATE} and first.streams == ready.streams
    assert len(commands.rewound) == 1

    # A stop does not wait.
    monkeypatch.setattr(control_scenarios, "START_SECONDS", 60)
    run_id = client.post("/api/v2/runs", json=body).json()["id"]
    until(lambda: len(commands.rewound) == 2)
    assert client.post(f"/api/v2/runs/{run_id}/stop").json()["status"] == "stopped"


def test_a_run_whose_streams_do_not_come_back_fails(
    engine: Controller, commands: Commands, client: TestClient, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(control_scenarios, "READY_SECONDS", 0.2)
    monkeypatch.setattr(engine.supervisor, "not_ready", lambda: {"gate/main": "No such filter"})
    run_id = client.post("/api/v2/runs", json={"text": text(FX, duration=1)}).json()["id"]
    run = finished(client, run_id)
    assert (run["status"], run["error"]) == (
        "failed",
        "not publishing after 0.2 s: gate/main (No such filter)",
    )
    assert [type(command) for command in commands.asked] == [ReadyCommand, ReadyCommand]

    # A stop does not wait for them.
    monkeypatch.setattr(control_scenarios, "READY_SECONDS", 60)
    run_id = client.post("/api/v2/runs", json={"text": text(FX, duration=1)}).json()["id"]
    until(lambda: len(commands.asked) == 3)
    assert client.post(f"/api/v2/runs/{run_id}/stop").json()["status"] == "stopped"

    commands.fail = lambda command: concurrent.futures.CancelledError()
    run_id = client.post("/api/v2/runs", json={"text": text(FX, duration=1)}).json()["id"]
    run = finished(client, run_id)
    assert (run["status"], run["error"]) == ("failed", "the engine is shutting down")


def test_an_engine_that_stops_ends_a_run_that_is_getting_ready(
    engine: Controller, commands: Commands, client: TestClient, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(engine.supervisor, "not_ready", lambda: {"gate/main": ""})
    run_id = client.post("/api/v2/runs", json={"text": text(FX, duration=1)}).json()["id"]
    until(lambda: bool(commands.asked))
    monkeypatch.setattr(engine.supervisor, "engine_state", "stopping")
    run = finished(client, run_id)
    assert (run["status"], run["error"]) == ("interrupted", None)


def test_a_picture_is_back_when_the_engine_says(
    engine: Controller, commands: Commands, client: TestClient, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(engine.supervisor, "not_ready", lambda: {})
    monkeypatch.setattr(commands, "ahead", 0.8)
    run_id = client.post("/api/v2/runs", json={"text": text(FX, duration=1)}).json()["id"]
    [firing] = finished(client, run_id)["firings"]
    assert 0.8 <= firing["started_at"] < 1.5 and 1.8 <= firing["ended_at"] < 2.5


def test_the_streams_come_back_when_waiting_for_them_breaks(
    engine: Controller, commands: Commands, client: TestClient, monkeypatch: pytest.MonkeyPatch
) -> None:
    def broken() -> dict[str, str]:
        raise AttributeError("a bug")

    monkeypatch.setattr(engine.supervisor, "not_ready", broken)
    run_id = client.post("/api/v2/runs", json={"text": text(FX, duration=1)}).json()["id"]
    run = finished(client, run_id)
    assert (run["status"], run["error"]) == ("failed", "a bug")
    assert [getattr(command, "effects", None) for command in commands.asked][1:] == [{}]


def test_a_stream_with_a_new_path_is_made_ready_again(
    engine: Controller, commands: Commands, client: TestClient, monkeypatch: pytest.MonkeyPatch
) -> None:
    known, moved = ScenarioRuns._streams, (8554, "gate/renamed")
    renamed = [False]

    def streams(self: ScenarioRuns, targets: Any) -> Any:
        found, captures, gone = known(self, targets)
        keys = tuple(moved if renamed[0] and key == GATE else key for key in found)
        return keys, captures, gone

    monkeypatch.setattr(ScenarioRuns, "_streams", streams)
    monkeypatch.setattr(engine.supervisor, "not_ready", lambda: {})
    steps = [FX, {**FX, "at": 2}]
    run_id = client.post("/api/v2/runs", json={"text": text(*steps, duration=3)}).json()["id"]
    until(lambda: len(commands.asked) == 3)
    renamed[0] = True
    assert [f["error"] for f in finished(client, run_id)["firings"]] == [None, None]
    first, off_, black, *_ = [c for c in commands.asked if isinstance(c, PictureCommand)]
    assert first.ready.keys() == {SUB, GATE} and off_.ready == {}
    assert black.ready.keys() == {SUB, moved} == set(black.streams)


def test_a_picture_step_whose_camera_is_gone_fails(
    engine: Controller, commands: Commands, client: TestClient, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(engine.supervisor, "not_ready", lambda: {})
    known = ScenarioRuns._streams
    calls = iter([known] * 3)  # the two streams of the step, then the files

    def streams(self: ScenarioRuns, targets: Any) -> Any:
        found = next(calls, None)
        return found(self, targets) if found else ((), (), ["gate/main is gone"])

    monkeypatch.setattr(ScenarioRuns, "_streams", streams)
    run_id = client.post("/api/v2/runs", json={"text": text(FX, duration=1)}).json()["id"]
    [firing] = finished(client, run_id)["firings"]
    assert (firing["error"], firing["started_at"]) == ("gate/main is gone", None)


def finished(client: TestClient, run_id: str) -> dict[str, Any]:
    until(lambda: client.get(f"/api/v2/runs/{run_id}").json()["finished_at"] is not None)
    return client.get(f"/api/v2/runs/{run_id}").json()


def test_a_step_asks_once_and_says_what_failed(commands: Commands, client: TestClient) -> None:
    commands.errors = ["lobby/sub is gone"]
    steps = [{"at": 0, "targets": ["lobby"], "action": "restart"}]
    started = client.post("/api/v2/runs", json={"text": text(*steps, duration=1)}).json()
    [firing] = finished(client, started["id"])["firings"]
    assert firing["error"] == "lobby/sub is gone"
    [command] = commands.asked  # what did restart is not restarted again
    assert isinstance(command, StreamsCommand)


def test_a_step_is_undone_however_busy_the_engine_is(
    engine: Controller, commands: Commands, client: TestClient, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(control_scenarios, "RETRY_SECONDS", 0.01)
    monkeypatch.setattr(control_scenarios, "COMMAND_SECONDS", 0.05)
    answer, busy = commands.submit, 5

    def submit(command: StreamsCommand | LinkCommand) -> Future:
        nonlocal busy
        if not isinstance(command, StreamsCommand) or command.action != "start" or not busy:
            return answer(command)
        busy -= 1
        monkeypatch.setattr(engine.supervisor, "engine_state", "starting")
        if busy % 2:
            raise queue.Full
        return command.future  # never taken: the run withdraws it

    monkeypatch.setattr(engine.supervisor, "submit", submit)
    steps = [off("gate", 0, **{"for": 1})]
    run_id = client.post("/api/v2/runs", json={"text": text(*steps, duration=3)}).json()["id"]
    [firing] = finished(client, run_id)["firings"]
    assert (busy, firing["error"]) == (0, None)
    assert [c.action for c in commands.asked if isinstance(c, StreamsCommand)] == ["stop", "start"]


def test_a_step_that_the_engine_never_took_has_nothing_to_undo(
    commands: Commands, client: TestClient
) -> None:
    commands.fail = lambda command: concurrent.futures.CancelledError()
    steps = [off("gate", 0, **{"for": 1})]
    run_id = client.post("/api/v2/runs", json={"text": text(*steps, duration=1)}).json()["id"]
    [firing] = finished(client, run_id)["firings"]
    assert firing["error"] == "the engine is shutting down"
    assert firing["started_at"] is firing["ended_at"] is None, "it never fired"
    assert len(commands.asked) == 1


def test_a_late_step_says_when_the_engine_acted(fake: Fake) -> None:
    begin = fake.begin

    def late(step: Step, planned: PlannedStep) -> Begun:
        time.sleep(0.4)
        begun = begin(step, planned)
        begun.at = time.monotonic()
        return begun

    fake.begin = late  # type: ignore[method-assign]
    run = fake.run(off("gate", 0, **{"for": 1}), duration=1)
    assert run.wait(5)
    assert run.to_dict()["firings"][0]["started_at"] >= 0.4


def test_a_run_ends_with_the_engine_that_serves_it(
    engine: Controller, commands: Commands, client: TestClient, monkeypatch: pytest.MonkeyPatch
) -> None:
    run_id = client.post("/api/v2/runs", json={"text": text(off("gate", 0))}).json()["id"]
    until(lambda: len(commands.asked) == 1)
    monkeypatch.setattr(engine.supervisor, "engine_state", "stopped")
    assert finished(client, run_id)["status"] == "interrupted"
    assert commands.asked[-1].action == "start"  # type: ignore[union-attr]


def test_a_step_that_failed_on_the_engine_is_still_undone(
    commands: Commands, client: TestClient
) -> None:
    commands.fail = lambda c: OSError("disk full") if getattr(c, "action", "") == "stop" else None
    steps = [off("gate", 0, **{"for": 1})]
    run_id = client.post("/api/v2/runs", json={"text": text(*steps, duration=1)}).json()["id"]
    run = finished(client, run_id)
    assert (run["status"], run["firings"][0]["error"]) == ("completed", "disk full")
    assert run["firings"][0]["end_error"] is None
    assert [c.action for c in commands.asked if isinstance(c, StreamsCommand)] == ["stop", "start"]


def test_a_command_that_has_begun_is_waited_for(
    engine: Controller, commands: Commands, client: TestClient, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(control_scenarios, "COMMAND_SECONDS", 0.05)

    def slow(command: StreamsCommand | LinkCommand) -> Future:
        commands.asked.append(command)
        assert command.future.set_running_or_notify_cancel()
        result = StepResult(time.monotonic(), [])
        threading.Timer(0.3, command.future.set_result, (result,)).start()
        return command.future

    monkeypatch.setattr(engine.supervisor, "submit", slow)
    steps = [{"at": 0, "targets": ["gate"], "action": "restart"}]
    run_id = client.post("/api/v2/runs", json={"text": text(*steps, duration=1)}).json()["id"]
    [firing] = finished(client, run_id)["firings"]
    assert firing["error"] is None and firing["ended_at"] >= 0.3
    assert [type(command) for command in commands.asked] == [ReadyCommand, StreamsCommand]


CAPTURE = """
  - id: dome
    sensors: [{id: cam, source: dome.pcap}]
    streams:
      - {name: exact, sensor: cam}
      - {name: small, sensor: cam, video: {bitrate: 1M}}
"""


def test_a_step_names_streams_as_the_engine_does_now() -> None:
    before = StackV2.model_validate(yaml.safe_load(STACK.replace("scenes:", CAPTURE + "scenes:")))
    planned = check(scenario(off("dome", 0), off("gate", 0)), before, running).steps
    served = to_v1(before)
    streams, captures, gone = _publishers(before, planned[0].targets, served.server.rtsp_port)
    assert streams == ((8554, "dome/small"),)
    assert captures == tuple((r.port, r.name) for r in served.replays) != ()
    assert gone == []

    # The port of the command line, then a path and a port changed during the run.
    assert _publishers(before, planned[1].targets, 9554)[0] == ((9554, "gate/main"),)
    after = yaml.safe_load(STACK)
    after["cameras"][0]["port"] = 8700
    after["cameras"][0]["streams"][0]["path"] = "gate/renamed"
    changed = StackV2.model_validate(after)
    assert _publishers(changed, planned[1].targets, 9554)[0] == ((8700, "gate/renamed"),)
    assert _publishers(changed, planned[0].targets, 9554) == (
        (),
        (),
        [f"dome/{name} is not in the configuration any more" for name in ("exact", "small")],
    )


def test_an_engine_that_stopped_forgets_what_a_step_held(tmp_path: Path) -> None:
    """Or the next start would leave the stream stopped, or its copy stalled."""
    stack = to_v1(StackV2.model_validate(yaml.safe_load(STACK)))
    runtime = Supervisor(stack, None, work_dir=tmp_path)
    assert [copy.name for copy in stack.enabled_copies] == ["gate/main@network"]
    stream, capture, copy = (8554, "gate/main"), (8600, "dome/cam"), "gate/main@network"
    runtime.held_keys = {stream, capture}
    runtime.link_faults = {copy: LinkFault(down=OutageMode.STALL)}
    runtime._execute(StreamsCommand("start", (stream,), (capture,)))
    assert runtime.held_keys == set()
    result = runtime._execute(LinkCommand({copy: None}))
    assert (runtime.link_faults, result.errors) == ({}, [])
    assert runtime.capture_hosts == {}, "nothing is served while the engine is stopped"


def test_the_commands_run_follow_and_stop(
    engine: Controller,
    commands: Commands,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv("COLUMNS", "200")
    file = tmp_path / "nightly.yaml"

    def run(*words: str) -> Any:
        config = str(tmp_path / "cameras.yaml")
        return CliRunner().invoke(app, ["scenario", *words, "-c", config])

    def shown() -> dict[str, Any]:
        return json.loads(run("status", "--json").output)

    server = ControlServer(engine)
    try:
        server.start()
        engine.publish_discovery(server.endpoint)
        assert "no run is kept" in run("status").output

        file.write_text(text(off("gate", 0, **{"for": 1}), duration=1), encoding="utf-8")
        followed = run("run", str(file))
        assert followed.exit_code == 0, followed.output
        assert "step 1: disconnect gate/main" in followed.output
        assert "step 1: end of disconnect gate/main" in followed.output
        assert "1 of 1 steps fired" in followed.output

        commands.errors = ["gone"]
        failed = run("run", str(file))
        assert failed.exit_code == 1
        assert "failed: gone" in failed.output
        commands.errors = []

        with monkeypatch.context() as patch:
            patch.setattr(control_scenarios, "READY_SECONDS", 0)
            patch.setattr(engine.supervisor, "not_ready", lambda: {"gate/main": "No such filter"})
            file.write_text(text(FX, duration=1), encoding="utf-8")
            unready = run("run", str(file))
            assert unready.exit_code == 1
            assert "nightly failed after" in unready.output
            assert "not publishing after 0 s: gate/main (No such" in unready.output
        file.write_text(text(off("gate", 0, **{"for": 1}), duration=1), encoding="utf-8")

        # An engine that does not answer for a moment does not end the command.
        look, refused_once = ControlClientV2.run, iter([True])

        def flaky(self: ControlClientV2, run_id: str) -> dict[str, Any]:
            if next(refused_once, False):
                raise ControlClientError("cannot reach control endpoint", code="unavailable")
            return look(self, run_id)

        with monkeypatch.context() as patch:
            patch.setattr(ControlClientV2, "run", flaky)
            assert run("run", str(file)).exit_code == 0
            patch.setattr(control_cli_scenarios, "PATIENCE", 0)
            refused_once = iter([True])
            lost = run("run", str(file))
            assert lost.exit_code == 1 and "the run may still be going" in lost.output
        until(lambda: '"completed"' in run("status", "--json").output)

        file.write_text(text(off("nowhere", 0)), encoding="utf-8")
        refused = run("run", str(file))
        assert refused.exit_code == 1
        assert "step 1: no camera or scene 'nowhere'" in refused.output

        file.write_text(text(off("gate", 0)), encoding="utf-8")
        assert run("run", str(file), "--detach").exit_code == 0
        until(lambda: shown()["firings"][0]["started_at"] is not None)
        assert shown()["status"] == "running"

        def interrupted(self: ControlClientV2, run_id: str) -> dict[str, Any]:
            raise KeyboardInterrupt

        with monkeypatch.context() as patch:
            patch.setattr(control_scenarios, "STOP_SECONDS", 0)
            patch.setattr(scenario_run.ScenarioRun, "stop", lambda self: None)
            early = run("stop")
            assert early.exit_code == 1 and "not every stream is back yet" in early.output
        stopped = run("stop")
        assert stopped.exit_code == 0 and "nightly stopped after" in stopped.output
        status = run("status").output
        assert "nightly stopped" in status and "end of disconnect gate/main" in status

        # Ctrl-C ends the command, not the run; a run that is not there ends it at once.
        with monkeypatch.context() as patch:
            patch.setattr(ControlClientV2, "run", interrupted)
            left = run("run", str(file))
            assert left.exit_code == 130 and "still running" in left.output
        assert shown()["status"] == "running"
        run("stop")
        with monkeypatch.context() as patch:
            patch.setattr(ControlClientV2, "run", lambda self, run_id: look(self, "nothing"))
            unknown = run("run", str(file))
            assert unknown.exit_code == 1 and "run_not_found" in unknown.output
        run("stop")
    finally:
        server.stop()
