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
from vcam.control import Controller
from vcam.control_api import ControlServer, create_app
from vcam.control_client import ControlClientError
from vcam.control_client_v2 import ControlClientV2
from vcam.control_v2 import V2Views
from vcam.model_v2 import StackV2
from vcam.netfaults import OutageMode
from vcam.scenario import PlannedStep, Step, check
from vcam.scenario_run import Begun, ScenarioRun
from vcam.supervisor import ClockCommand, LinkCommand

# -- the run on its own ------------------------------------------------------------


class Fake:
    """Streams that note what is done to them, and when."""

    def __init__(self) -> None:
        self.done: list[str] = []
        self.serving = True
        self.undo_errors: list[str | None] = []
        self.events: list[dict[str, Any]] = []

    def begin(self, step: Step, planned: PlannedStep) -> Begun:
        name = f"{planned.action.value} {planned.target_names[0]}"
        self.done.append(name)

        def undo() -> str | None:
            self.done.append(f"end {name}")
            return self.undo_errors.pop(0) if self.undo_errors else None

        return Begun(None if step.action == "restart" else undo)

    def run(self, *steps: dict[str, Any], duration: object = "3s") -> ScenarioRun:
        found = scenario(*steps, duration=duration)
        checked = check(found, StackV2.model_validate(yaml.safe_load(STACK)), running)
        assert not checked.problems
        run = ScenarioRun(found, checked, self.begin, lambda: self.serving, self.events.append)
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
        assert 0 <= firing["started_at"] - firing["at"] < 0.5
        assert 0 <= firing["ended_at"] - firing["until"] < 0.5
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


def test_a_run_ends_when_the_engine_stops(fake: Fake) -> None:
    run = fake.run(off("gate", 0), duration=60)
    until(lambda: len(fake.events) == 1)
    fake.undo_errors = ["not being served"]
    fake.serving = False
    assert run.wait(5)
    assert run.status == "interrupted"
    assert fake.done[-1] == "end disconnect gate/main", "or it would stay stopped"
    assert run.to_dict()["firings"][0]["error"] is None


def test_what_undoes_a_step_is_tried_again(fake: Fake) -> None:
    fake.undo_errors = ["busy", None, "busy", "busy", "gone"]
    run = fake.run(off("gate", 0, **{"for": 1}), off("left", 1.5, **{"for": 1}))
    assert run.wait(10)
    assert [firing["error"] for firing in run.to_dict()["firings"]] == [None, "gone"]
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


# -- on an engine ------------------------------------------------------------------


class Commands:
    """What the engine is asked, answered at once; ``fail`` says which it refuses."""

    def __init__(self) -> None:
        self.asked: list[ClockCommand | LinkCommand] = []
        self.fail: Callable[[Any], Exception | None] = lambda command: None
        self.errors: list[str] = []

    def submit(self, command: ClockCommand | LinkCommand) -> Future:
        self.asked.append(command)
        error = self.fail(command)
        if error is None:
            command.future.set_result({"began": time.monotonic(), "errors": self.errors})
        else:
            command.future.set_exception(error)
        return command.future


@pytest.fixture
def commands(engine: Controller, monkeypatch: pytest.MonkeyPatch) -> Iterator[Commands]:
    """``engine``, serving every stream, with its commands caught."""
    caught = Commands()
    monkeypatch.setattr(scenario_run, "LOOK_SECONDS", 0.05)
    monkeypatch.setattr(engine.supervisor, "submit", caught.submit)
    monkeypatch.setattr(engine.supervisor, "engine_state", "running")
    state = {"status": "running", "network": {"status": "running"}}
    monkeypatch.setattr(V2Views, "stream_state", lambda *a: state)
    yield caught
    until(lambda: not any(t.name == "vcam-scenario" for t in threading.enumerate()))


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
    assert isinstance(stop, ClockCommand) and isinstance(start, ClockCommand)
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
    assert isinstance(command, ClockCommand) and command.keep_going


def test_a_step_is_undone_however_busy_the_engine_is(
    engine: Controller, commands: Commands, client: TestClient, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(control_scenarios, "RETRY_SECONDS", 0.01)
    monkeypatch.setattr(control_scenarios, "COMMAND_SECONDS", 0.05)
    answer, busy = commands.submit, 5

    def submit(command: ClockCommand | LinkCommand) -> Future:
        nonlocal busy
        if not isinstance(command, ClockCommand) or command.action != "start" or not busy:
            return answer(command)
        busy -= 1
        monkeypatch.setattr(engine.supervisor, "engine_state", "starting")
        if busy % 2:
            raise queue.Full
        return command.future  # never taken: the run withdraws it

    monkeypatch.setattr(engine.supervisor, "submit", submit)
    steps = [off("gate", 0, **{"for": 1})]
    run_id = client.post("/api/v2/runs", json={"text": text(*steps, duration=2)}).json()["id"]
    [firing] = finished(client, run_id)["firings"]
    assert (busy, firing["error"]) == (0, None)
    assert [c.action for c in commands.asked if isinstance(c, ClockCommand)] == ["stop", "start"]


def test_a_step_that_the_engine_never_took_has_nothing_to_undo(
    commands: Commands, client: TestClient
) -> None:
    commands.fail = lambda command: concurrent.futures.CancelledError()
    steps = [off("gate", 0, **{"for": 1})]
    run_id = client.post("/api/v2/runs", json={"text": text(*steps, duration=1)}).json()["id"]
    assert finished(client, run_id)["firings"][0]["error"] == "the engine is shutting down"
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

    server = ControlServer(engine)
    try:
        server.start()
        engine.publish_discovery(server.endpoint)
        assert "no scenario ran" in run("status").output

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
        until(lambda: '"started_at"' in run("status", "--json").output)
        assert json.loads(run("status", "--json").output)["status"] == "running"
        stopped = run("stop")
        assert stopped.exit_code == 0 and "nightly stopped after" in stopped.output
        assert "nightly stopped" in run("status").output
    finally:
        server.stop()
