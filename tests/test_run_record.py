"""What is kept of a run: on disk, readable at any time, until it is deleted."""

# ruff: noqa: F811 - `engine`, `commands` and `client` are fixtures of other tests

from __future__ import annotations

import gzip
import json
import stat
import threading
from pathlib import Path
from typing import Any

import pytest
from fastapi.testclient import TestClient
from typer.testing import CliRunner

from test_scenario import engine  # noqa: F401
from test_scenario_run import Commands, client, commands, finished, off, text, until  # noqa: F401
from vcam import __version__, run_record
from vcam.cli import app
from vcam.control import ControlError, Controller, Operation, runs_dir
from vcam.control_api import ControlServer
from vcam.control_scenarios import ScenarioRuns, _action_document
from vcam.run_record import RunRecorder, RunStore

RUN = "0123456789abcdef0123456789abcdef"


@pytest.fixture(autouse=True)
def quick(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(run_record, "POLL_SECONDS", 0.02)
    monkeypatch.setattr(run_record, "SAVE_SECONDS", 0.1)


def start(client: TestClient, *steps: dict[str, Any], duration: float = 60) -> str:
    answer = client.post("/api/v2/runs", json={"text": text(*steps, duration=duration)})
    assert answer.status_code == 201, answer.text
    return str(answer.json()["id"])


def complete(engine: Controller, run_id: str) -> dict[str, Any]:
    """The record as another engine finds it on the disk."""
    store = RunStore(runs_dir(engine))
    until(lambda: json.loads((store.root / run_id / "run.json").read_text())["run"]["finished_at"])
    document = store.load(run_id)
    assert document is not None
    return document


def lines(answer: Any) -> list[dict[str, Any]]:
    return [json.loads(line) for line in answer.text.splitlines()]


def test_a_run_keeps_its_steps_measures_actions_and_notes(
    engine: Controller, commands: Commands, client: TestClient, monkeypatch: pytest.MonkeyPatch
) -> None:
    assert "run-records" in client.get("/api/v2/status").json()["capabilities"]
    run_id = start(client, off("gate", 0, **{"for": 1}))
    until(lambda: client.get(f"/api/v2/runs/{run_id}").json()["status"] == "running")
    assert engine.on_samples is not None
    for number in (4, 5):
        row = {"camera": "gate", "stream": "main", "time": number / 2, "fps": None}
        engine.on_samples([row, {**row, "stream": "sub"}])

    monkeypatch.setattr(engine, "on_samples", None)
    engine.tick(engine.supervisor)  # which now says that it runs
    assert client.post("/api/v2/cameras/gate/actions", json={"action": "stop"}).status_code == 202
    note = client.post(f"/api/v2/runs/{run_id}/notes", json={"text": "gate shown offline"})
    assert note.status_code == 201 and 0 < note.json()["at"] < 10
    early = client.post(f"/api/v2/runs/{run_id}/notes", json={"text": "before", "at": 0.5})
    assert early.json() == {"at": 0.5, "text": "before"}
    client.post(f"/api/v2/runs/{run_id}/stop")

    seen = client.get(f"/api/v2/runs/{run_id}").json()
    assert seen["notes"] == [note.json(), early.json()]
    [action] = seen["actions"]
    assert (action["kind"], action["target"]) == ("camera.stop", "gate")
    assert action["status"] == "succeeded" and 0 < action["at"] < 10
    assert (seen["vcam_version"], seen["record_error"]) == (__version__, None)
    assert "configuration" not in seen

    kept = complete(engine, run_id)
    assert kept["run"]["firings"] == seen["firings"]
    assert kept["text"] == text(off("gate", 0, **{"for": 1}), duration=60)
    assert "gate" in [camera["id"] for camera in kept["configuration"]["cameras"]]
    assert client.get(f"/api/v2/runs/{run_id}/record").json() == kept

    # Only what was measured during the run, in order, and each sample once.
    samples = client.get(f"/api/v2/runs/{run_id}/samples")
    assert samples.headers["content-type"].startswith("application/x-ndjson")
    assert [(row["stream"], row["time"]) for row in lines(samples)] == [
        ("main", 2.0),
        ("sub", 2.0),
        ("main", 2.5),
        ("sub", 2.5),
    ]

    # The next engine of the same configuration has it too, and nobody else reads it.
    [listed] = ScenarioRuns(engine).latest()
    assert (listed["id"], listed["status"], "firings" in listed) == (run_id, "stopped", False)
    folder = runs_dir(engine)
    assert {stat.S_IMODE(p.stat().st_mode) for p in (folder, folder / run_id)} == {0o700}
    assert stat.S_IMODE((folder / run_id / "run.json").stat().st_mode) == 0o600


def test_a_change_during_a_run_is_recorded_without_what_it_sent(
    engine: Controller, commands: Commands, client: TestClient, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr("vcam.control.check_listeners", lambda *a: None)
    run_id = start(client, off("gate", 0, **{"for": 1}))
    auth = {"username": "user", "password": "hunter2"}
    body = {"id": "yard", "url": "rtsp://cam.example/1", "name": "Yard", "auth": auth}
    revision = client.get("/api/v2/config").json()["revision"]
    made = client.post("/api/v2/inputs", json=body, headers={"If-Match": f'"{revision}"'})
    assert made.status_code == 202, made.text
    client.post(f"/api/v2/runs/{run_id}/stop")
    complete(engine, run_id)
    written = (runs_dir(engine) / run_id / "run.json").read_text()
    [action] = json.loads(written)["actions"]
    assert (action["kind"], action["target"]) == ("input.create", "yard")
    assert "hunter2" not in written


def test_a_killed_engine_leaves_a_run_that_can_be_read(
    engine: Controller, commands: Commands, client: TestClient
) -> None:
    run_id = start(client, off("gate", 0, **{"for": 1}), duration=1)
    finished(client, run_id)
    document = complete(engine, run_id)
    until(lambda: client.delete(f"/api/v2/runs/{run_id}").status_code == 200)

    folder = runs_dir(engine) / RUN
    folder.mkdir()
    run = {**document["run"], "id": RUN, "status": "running", "finished_at": None}
    (folder / "run.json").write_text(json.dumps({**document, "run": run}))
    with gzip.open(folder / "samples.jsonl.gz", "wb") as stream:
        stream.write(b'{"time":1}\n')
        stream.flush()
        flushed = (folder / "samples.jsonl.gz").stat().st_size
        stream.write(b'{"time":2}\n' * 500)
    whole = (folder / "samples.jsonl.gz").read_bytes()
    assert flushed < len(whole)
    (folder / "samples.jsonl.gz").write_bytes(whole[:flushed])

    seen = client.get(f"/api/v2/runs/{RUN}").json()
    written = (folder / "run.json").stat().st_mtime
    assert (seen["status"], seen["finished_at"]) == ("interrupted", pytest.approx(written))
    assert lines(client.get(f"/api/v2/runs/{RUN}/samples")) == [{"time": 1}]
    assert client.post(f"/api/v2/runs/{RUN}/stop").json()["status"] == "interrupted"
    # It does not hold up the next one.
    finished(client, start(client, off("gate", 0, **{"for": 1}), duration=1))

    (folder / "run.json").write_text("{")
    assert client.get(f"/api/v2/runs/{RUN}").status_code == 404
    assert len(client.get("/api/v2/runs").json()["runs"]) == 1


def test_a_run_that_is_over_takes_notes_and_can_be_deleted(
    engine: Controller, commands: Commands, client: TestClient, monkeypatch: pytest.MonkeyPatch
) -> None:
    run_id = start(client, off("gate", 0, **{"for": 1}))
    notes = f"/api/v2/runs/{run_id}/notes"
    active = client.delete(f"/api/v2/runs/{run_id}")
    assert (active.status_code, active.json()["error"]["code"]) == (409, "run_active")
    client.post(f"/api/v2/runs/{run_id}/stop")

    when = client.post(notes, json={"text": "late"})
    assert (when.status_code, when.json()["error"]["code"]) == (422, "note_time_needed")
    assert client.post(notes, json={"text": "late", "at": 0.2}).status_code == 201
    complete(engine, run_id)
    assert client.post(notes, json={"text": "later", "at": 0.3}).status_code == 201
    kept = RunStore(runs_dir(engine)).load(run_id)
    assert kept is not None and [note["text"] for note in kept["notes"]] == ["late", "later"]
    for wrong in ({"text": ""}, {"text": "x", "at": -1}, {"text": "x" * 2001}, {}):
        assert client.post(notes, json=wrong).status_code == 422
    monkeypatch.setattr("vcam.control_scenarios.MAX_NOTES", 2)
    assert client.post(notes, json={"text": "x", "at": 1}).status_code == 409

    assert client.delete(f"/api/v2/runs/{run_id}").json() == {"id": run_id}
    assert not (runs_dir(engine) / run_id).exists()
    assert client.get("/api/v2/runs").json() == {"runs": []}
    for path in ("", "/record", "/samples"):
        assert client.get(f"/api/v2/runs/{run_id}{path}").status_code == 404
    assert client.delete(f"/api/v2/runs/{run_id}").status_code == 404


def test_only_runs_are_read_and_deleted(engine: Controller, client: TestClient) -> None:
    root = runs_dir(engine)
    (root / "other").mkdir(parents=True)
    (root / "other" / "run.json").write_text('{"format": 1, "run": {}}')
    assert client.get("/api/v2/runs").json() == {"runs": []}
    for name in ("other", "..", "%2e%2e"):
        assert client.delete(f"/api/v2/runs/{name}").status_code in {404, 405, 422}
    assert (root / "other").is_dir()


def test_a_run_that_cannot_be_recorded_does_not_start(
    engine: Controller, commands: Commands, client: TestClient
) -> None:
    root = runs_dir(engine)
    root.parent.mkdir(parents=True)
    root.write_text("in the way")
    refused = client.post("/api/v2/runs", json={"text": text(off("gate", 0))})
    assert (refused.status_code, refused.json()["error"]["code"]) == (507, "record_failed")
    assert commands.asked == []


def test_a_full_disk_does_not_stop_a_run(
    engine: Controller, commands: Commands, client: TestClient, monkeypatch: pytest.MonkeyPatch
) -> None:
    run_id = start(client, off("gate", 0, **{"for": 1}), duration=1)
    save, full = RunStore.save, [True]

    def fails(self: RunStore, run_id: str, document: dict[str, Any]) -> None:
        if full[0]:
            raise OSError(28, "No space left on device")
        save(self, run_id, document)

    monkeypatch.setattr(RunStore, "save", fails)
    run = finished(client, run_id)
    assert (run["status"], run["firings"][0]["error"]) == ("completed", None)
    until(lambda: client.get(f"/api/v2/runs/{run_id}").json()["record_error"] is not None)
    full[0] = False
    kept = complete(engine, run_id)
    assert (kept["run"]["status"], kept["record_error"]) == ("completed", "No space left on device")


def test_a_note_that_comes_with_the_last_save_is_kept(tmp_path: Path) -> None:
    store = RunStore(tmp_path / "runs")
    run = {"id": RUN, "finished_at": 1.0}
    recorder = RunRecorder(store, RUN, lambda: run, {})
    save, came = store.save, [False]

    def noted(run_id: str, document: dict[str, Any]) -> None:
        save(run_id, document)
        if not came[0]:
            came[0] = recorder.add_note({"at": 1, "text": "just in time"})

    store.save = noted  # type: ignore[method-assign]
    recorder.start()
    recorder.wait(5)
    assert recorder.closed
    document = store.load(RUN)
    assert document is not None and len(document["notes"]) == 1
    assert not recorder.add_note({"at": 2, "text": "too late"})


def test_an_engine_that_stops_completes_the_record(engine: Controller, commands: Commands) -> None:
    server = ControlServer(engine)
    server.start()
    runs = server.app.app.state.runs
    run_id = runs.start(text(off("gate", 0)))["id"]
    until(lambda: bool(commands.asked))
    engine.supervisor.engine_state = "stopping"
    server.stop()
    document = json.loads((runs_dir(engine) / run_id / "run.json").read_text())
    assert document["run"]["status"] == "interrupted"
    assert document["run"]["finished_at"] is not None


def test_the_commands_list_note_record_and_delete(
    engine: Controller, commands: Commands, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("COLUMNS", "200")
    row = {"camera": "gate", "stream": "main", "time": 1.0}

    def run(*words: str) -> Any:
        config = str(tmp_path / "cameras.yaml")
        return CliRunner().invoke(app, ["scenario", *words, "-c", config])

    file, samples = tmp_path / "nightly.yaml", tmp_path / "samples.jsonl"
    file.write_text(text(off("gate", 0, **{"for": 1}), duration=1), encoding="utf-8")
    server = ControlServer(engine)
    try:
        server.start()
        engine.publish_discovery(server.endpoint)
        assert run("run", str(file), "--detach").exit_code == 0
        assert engine.on_samples is not None
        engine.on_samples([row])
        until(lambda: "completed" in run("status").output)
        assert "noted at 00:00:30" in run("note", "it came back", "--at", "30s").output
        assert run("note", "now").exit_code == 1, "the run is over"
        assert run("note", "x", "--at", "soon").exit_code == 1

        printed = run("record", "--samples", str(samples))
        assert printed.exit_code == 0, printed.output
        record = json.loads(printed.output)
        assert record["notes"] == [{"at": 30, "text": "it came back"}]
        assert json.loads(samples.read_text().splitlines()[0]) == row

        run_id = record["run"]["id"]
        listed = run("list").output
        assert run_id in listed and "completed" in listed
        assert f"run {run_id} deleted" in run("delete", run_id).output
        assert json.loads(run("list", "--json").output) == {"runs": []}
        assert run("delete", run_id).exit_code == 1
    finally:
        server.stop()


def test_the_engine_gives_each_sample_once(engine: Controller) -> None:
    given: list[list[dict[str, Any]]] = []
    engine.on_samples = given.append
    engine.samples._taken_at = -1e9
    engine.tick(engine.supervisor)
    engine.tick(engine.supervisor)  # too soon for another one
    assert len(given) == 1 and {row["camera"] for row in given[0]} >= {"gate", "lobby"}


def test_the_configuration_kept_is_that_of_the_engine(
    engine: Controller, commands: Commands, client: TestClient
) -> None:
    assert engine.config_path is not None
    engine.config_path.write_text("cameras: [half an edit")
    run_id = start(client, off("gate", 0, **{"for": 1}), duration=1)
    finished(client, run_id)
    cameras = complete(engine, run_id)["configuration"]["cameras"]
    assert {camera["id"] for camera in cameras} >= {"gate", "lobby"}


def recorder(
    tmp_path: Path, over: list[bool], status: list[str] | None = None
) -> tuple[RunStore, RunRecorder]:
    """A record on its own, of a run that is over once ``over`` says so."""
    store = RunStore(tmp_path / "runs")

    def run() -> dict[str, Any]:
        return {"id": RUN, "status": "running", "finished_at": 1.0 if over[0] else None}

    found = RunRecorder(store, RUN, run, {})
    if status is not None:
        found.add_action(lambda: {"kind": "engine.stop", "status": status[0]})
    found.start()
    return store, found


def test_the_record_waits_for_what_was_done_by_hand(tmp_path: Path) -> None:
    status = ["running"]
    store, record = recorder(tmp_path, [True], status)
    until(lambda: (store.load(RUN) or {})["run"]["finished_at"] is not None)
    record.wait(0.2)
    assert not record.closed
    status[0] = "failed"
    record.wait(5)
    kept = store.load(RUN)
    assert record.closed and kept is not None
    assert kept["actions"] == [{"kind": "engine.stop", "status": "failed"}]


def test_a_slow_disk_loses_no_sample(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(run_record, "MAX_WAITING", 5)
    over, slow = [False], threading.Event()
    save = RunStore.save

    def waits(self: RunStore, run_id: str, document: dict[str, Any]) -> None:
        saving.set()
        slow.wait(5)
        save(self, run_id, document)

    saving = threading.Event()
    store, record = recorder(tmp_path, over)
    monkeypatch.setattr(RunStore, "save", waits)
    assert saving.wait(5)
    for number in range(5):
        record.add_samples([{"time": number}])
    assert record.document()["record_error"] is None
    record.add_samples([{"time": 5}])
    assert record.document()["record_error"] == "the disk is too slow for the measures"
    slow.set()
    over[0] = True
    record.wait(5)
    assert [json.loads(line)["time"] for line in store.samples(RUN)] == [0, 1, 2, 3, 4]


def test_a_run_that_filled_the_disk_can_be_deleted(
    engine: Controller, commands: Commands, client: TestClient, monkeypatch: pytest.MonkeyPatch
) -> None:
    run_id = start(client, off("gate", 0, **{"for": 1}), duration=1)

    def full(*a: object) -> None:
        raise OSError(28, "No space left on device")

    monkeypatch.setattr(RunStore, "save", full)
    finished(client, run_id)
    until(lambda: client.get(f"/api/v2/runs/{run_id}").json()["record_error"] is not None)
    assert client.delete(f"/api/v2/runs/{run_id}").status_code == 200
    assert not (runs_dir(engine) / run_id).exists()


def test_a_record_that_breaks_is_not_taken_for_an_interrupted_run(
    engine: Controller, commands: Commands, client: TestClient, monkeypatch: pytest.MonkeyPatch
) -> None:
    def broken(*a: object) -> None:
        raise AttributeError("a bug")

    monkeypatch.setattr(RunRecorder, "_write_samples", broken)
    run_id = start(client, off("gate", 0, **{"for": 1}))
    until(lambda: not any(t.name == "vcam-run-record" for t in threading.enumerate()))
    seen = client.get(f"/api/v2/runs/{run_id}").json()
    assert (seen["finished_at"], seen["record_error"]) == (None, "a bug")
    assert client.post(f"/api/v2/runs/{run_id}/stop").json()["status"] == "stopped"


def test_a_run_of_another_engine_is_left_to_it(
    engine: Controller, commands: Commands, client: TestClient
) -> None:
    run_id = start(client, off("gate", 0, **{"for": 1}))
    until(lambda: client.get(f"/api/v2/runs/{run_id}").json()["status"] == "running")
    played = engine.on_samples, engine.on_operation
    other = ScenarioRuns(engine)  # as an engine of the same inline stack
    engine.on_samples, engine.on_operation = played
    assert other.get(run_id)["finished_at"] is None
    for change in (
        lambda: other.stop(run_id),
        lambda: other.delete(run_id),
        lambda: other.add_note(run_id, "x", 1),
    ):
        with pytest.raises(ControlError) as refused:
            change()
        assert refused.value.code == "run_elsewhere"
    client.post(f"/api/v2/runs/{run_id}/stop")
    complete(engine, run_id)
    until(lambda: other.get(run_id)["status"] == "stopped")
    other.delete(run_id)


def test_the_active_run_comes_first_whatever_the_clock_says(
    engine: Controller, commands: Commands, client: TestClient, monkeypatch: pytest.MonkeyPatch
) -> None:
    finished(client, start(client, off("gate", 0, **{"for": 1}), duration=1))
    monkeypatch.setattr("vcam.scenario_run.time.time", lambda: 1000.0)
    run_id = start(client, off("gate", 0, **{"for": 1}))
    assert client.get("/api/v2/runs").json()["runs"][0]["id"] == run_id
    client.post(f"/api/v2/runs/{run_id}/stop")


def test_a_change_that_failed_made_no_revision() -> None:
    operation = Operation(id="1", kind="v2.camera.patch", instance_id="i")
    operation.result = {"revision": "abc"}
    asked = {"request": {"id": "gate", "body": {}}, "allow_disruption": False}
    for status, persisted, revision in (
        ("failed", False, None),
        ("failed", True, "abc"),
        ("succeeded", False, "abc"),
    ):
        operation.status, operation.config_persisted = status, persisted
        document = _action_document(operation, asked, 1.5)
        assert (document["kind"], document["target"]) == ("camera.patch", "gate")
        assert document["revision"] == revision
