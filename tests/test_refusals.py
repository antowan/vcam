"""New readers turned away for a while (capability ``reader-faults``)."""

from __future__ import annotations

import time
from pathlib import Path
from typing import Any

import pytest

from vcam.commands import StepResult
from vcam.control_models import CameraAction
from vcam.control_v2 import V2Views
from vcam.mediamtx import MediaMTXAPIError, MediaMTXClient
from vcam.model_v2 import StackV2, to_v1
from vcam.netfaults import Refusal
from vcam.processes import ManagedProcess
from vcam.refusals import READER_ACTIONS, Refusals, RefuseCommand, reader_command
from vcam.supervisor import Supervisor

A, B, C = (8554, "a"), (8554, "b"), (8600, "c")


def stack() -> StackV2:
    return StackV2.model_validate(
        {
            "version": 2,
            "cameras": [
                {
                    "id": "gate",
                    "sensors": [{"id": "cam", "source": "a.mp4"}],
                    "streams": [
                        {"name": "main", "sensor": "cam", "network": {}},
                        {"name": "sub", "sensor": "cam"},
                    ],
                },
                {
                    "id": "shot",
                    "port": 9000,
                    "sensors": [{"id": "cam", "source": "a.pcap"}],
                    "streams": [
                        {"name": "main", "sensor": "cam"},
                        {"name": "sub", "sensor": "cam", "mode": "transcode"},
                    ],
                },
            ],
        }
    )


def test_what_one_sets_another_does_not_end() -> None:
    found = (
        Refusals()
        .updated(RefuseCommand("run", (A, C), Refusal.FAIL_AUTH), 100)
        .updated(RefuseCommand("action", (A, B), Refusal.FAIL_AUTH, seconds=30), 100)
        .updated(RefuseCommand("action", (C,), Refusal.REFUSE, seconds=0.2), 100)
    )
    assert found.at(8554) == {"a": Refusal.FAIL_AUTH, "b": Refusal.FAIL_AUTH}
    assert found.at(8600) == {"c": Refusal.REFUSE}
    assert found.wait(100, 1) == pytest.approx(0.2) and found.wait(200, 1) == 0
    assert (found.over(100.1), found.over(100.2)) == (set(), {C})
    left = found.left(100.2)
    assert left.at(8600) == {"c": Refusal.FAIL_AUTH}, "that of the run is left"
    left = left.updated(RefuseCommand("action", (A, B, C), None, on=False), 101)
    assert left.to_list() == [
        {"port": 8554, "name": "a", "refusing": "fail-auth"},
        {"port": 8600, "name": "c", "refusing": "fail-auth"},
    ]
    assert left.among({C}).to_list() == left.to_list()[1:]
    left = left.updated(RefuseCommand("run", (A, C), Refusal.FAIL_AUTH, on=False), 102)
    assert left.to_list() == [] and left.wait(102, 1) == 1


def served(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> tuple[Supervisor, list[Any]]:
    """A supervisor with one MediaMTX server, and the users it was given over its API."""
    monkeypatch.chdir(tmp_path)
    (tmp_path / "a.mp4").touch()
    document = stack().model_copy(update={"cameras": stack().cameras[:1]})
    runtime = Supervisor(to_v1(document), Path("unused"), work_dir=tmp_path / "work")
    given: list[Any] = []
    monkeypatch.setattr(MediaMTXClient, "set_users", lambda self, users: given.append(users))
    monkeypatch.setattr(ManagedProcess, "running", property(lambda self: True))
    runtime.prepare()
    runtime.engine_state = "running"
    return runtime, given


def test_an_action_that_fails_leaves_nothing_behind(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    runtime, given = served(tmp_path, monkeypatch)
    (instance,) = runtime.instances
    before, answers = instance.users, [False]

    def set_users(self: MediaMTXClient, users: Any) -> None:
        given.append(users)  # It has them, whether its answer comes or not.
        if not (answers.pop(0) if answers else True):
            raise MediaMTXAPIError("timed out")

    def act(*doors: tuple[int, str]) -> list[str]:
        result = runtime._execute(RefuseCommand("action", doors, Refusal.FAIL_AUTH, seconds=60))
        assert isinstance(result, StepResult)
        return result.errors

    monkeypatch.setattr(MediaMTXClient, "set_users", set_users)
    sub = (8554, "gate/sub")
    assert act(sub) == ["mediamtx:8554: timed out"]
    assert runtime.refusals.to_list() == [] and runtime._refusals_retry is None
    assert len(given) == 2 and given[1] == instance.users == before != given[0]

    assert act(sub) == [] and given[-1] == given[0]
    # The end of one is not given up, nor asked for at each turn of the loop.
    end = time.monotonic() + 60
    answers[:] = [False, False, False]
    runtime._end_refusals(end)
    assert len(given) == 4
    # What that server still has to do is not a failure of an action elsewhere.
    assert act((9000, "shot/sub")) == [] and len(given) == 5
    runtime._end_refusals(time.monotonic())
    assert len(given) == 5
    runtime._end_refusals(time.monotonic() + 10)
    assert len(given) == 6 and instance.users is None
    runtime._end_refusals(time.monotonic() + 10)
    assert given[-1] == instance.users == before and runtime._refusals_retry is None
    assert len([r for r in caplog.records if "cannot change yet" in r.message]) == 1


def test_a_server_that_is_down_learns_it_as_it_starts(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    runtime, given = served(tmp_path, monkeypatch)
    monkeypatch.setattr(ManagedProcess, "running", property(lambda self: False))
    command = RefuseCommand("run", ((8554, "gate/sub"),), Refusal.FAIL_AUTH)
    result = runtime._execute(command)
    assert isinstance(result, StepResult) and (result.errors, given) == ([], [])
    (server,), (instance,) = runtime.servers, runtime.instances
    assert server.before_start is not None and instance.users is not None
    server.before_start()
    paths = {p.get("path") for user in instance.users for p in user["permissions"]}
    assert "gate/main" in paths and "gate/sub" not in paths


def test_one_ends_with_its_door(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    runtime, _ = served(tmp_path, monkeypatch)
    runtime.engine_state, runtime.stack = "stopped", to_v1(stack())
    exact, copy = (8600, "shot/cam"), (8600, "gate/main@network")

    def left(document: StackV2) -> set[object]:
        doors = ((8554, "gate/main"), (8554, "gate/sub"), exact, copy)
        runtime._execute(RefuseCommand("action", doors, Refusal.FAIL_AUTH, seconds=60))
        runtime._apply(to_v1(document), full=False)
        return {item["name"] for item in runtime.refusals.to_list()}

    everywhere = {"gate/main", "gate/sub", "shot/cam", "gate/main@network"}
    assert left(stack()) == everywhere and runtime._refusals_retry is None
    document = stack()
    gate, shot = document.cameras
    gate.streams[1].path, shot.streams[0].path = "away", "elsewhere"
    assert left(document) == {"gate/main", "gate/main@network"}
    assert runtime._refusals_retry is not None
    gate.streams[0].network = None
    del shot.streams[0]
    assert left(document) == {"gate/main"}


@pytest.mark.parametrize(
    ("camera", "action", "stream", "doors"),
    [
        (0, "refuse", None, [(8600, "gate/main@network")]),
        (0, "fail-auth", "sub", [(8554, "gate/sub")]),
        (0, "fail-auth", "main", [(8554, "gate/main"), (8600, "gate/main@network")]),
        (0, "accept", "main", [(8600, "gate/main@network"), (8554, "gate/main")]),
        (1, "refuse", None, [(8600, "shot/cam")]),
        (1, "fail-auth", None, [(8600, "shot/cam"), (9000, "shot/sub")]),
    ],
)
def test_the_doors_of_a_stream(
    camera: int, action: str, stream: str | None, doors: list[tuple[int, str]]
) -> None:
    found = stack()
    command = reader_command(found, found.cameras[camera], action, stream, 5, 8554)
    assert sorted(command.doors) == sorted(doors)
    assert command.on is (action != "accept")


def test_a_stream_that_only_mediamtx_serves_cannot_refuse() -> None:
    found = stack()
    with pytest.raises(ValueError, match="add `network"):
        reader_command(found, found.cameras[0], "refuse", "sub", 5, 8554)
    with pytest.raises(LookupError, match="has no stream 'third'"):
        reader_command(found, found.cameras[0], "refuse", "third", 5, 8554)


@pytest.mark.parametrize(
    ("body", "message"),
    [
        ({"action": "refuse"}, "needs `for`"),
        ({"action": "restart", "for": 5}, "goes with refuse"),
        ({"action": "stop", "stream": "main"}, "`stream` goes with"),
        ({"action": "fail-auth", "for": 0}, "greater than or equal to 1"),
    ],
)
def test_the_api_says_what_an_action_lacks(body: dict[str, Any], message: str) -> None:
    with pytest.raises(ValueError, match=message):
        CameraAction.model_validate(body)
    assert {"start", "stop", "restart"} | READER_ACTIONS == set(
        CameraAction.model_json_schema()["properties"]["action"]["enum"]
    )


def test_the_state_of_a_stream_says_what_its_new_readers_get() -> None:
    found = stack()
    refusals = [
        {"port": 8600, "name": "gate/main@network", "refusing": "refuse"},
        {"port": 9000, "name": "shot/sub", "refusing": "fail-auth"},
        {"port": 8600, "name": "shot/cam", "refusing": "refuse"},
    ]
    views = V2Views(found, to_v1(found), {"engine": "running", "refusals": refusals}, host="h")
    states = {(camera, name): state for camera, name, state in views.stream_states()}
    assert {key: state["refusing"] for key, state in states.items()} == {
        ("gate", "main"): None,
        ("gate", "sub"): None,
        ("shot", "main"): "refuse",
        ("shot", "sub"): "fail-auth",
    }
    assert states["gate", "main"]["network"]["refusing"] == "refuse"
