"""New readers turned away for a while (capability ``reader-faults``)."""

from __future__ import annotations

from typing import Any

import pytest

from vcam.control_models import CameraAction
from vcam.control_v2 import V2Views
from vcam.model_v2 import StackV2, to_v1
from vcam.netfaults import Refusal
from vcam.refusals import READER_ACTIONS, Refusals, RefuseCommand, reader_command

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
    refusals = Refusals()
    refusals.update(RefuseCommand("run", (A, C), Refusal.FAIL_AUTH), 100)
    refusals.update(RefuseCommand("action", (A, B), Refusal.FAIL_AUTH, seconds=30), 100)
    refusals.update(RefuseCommand("action", (C,), Refusal.REFUSE, seconds=0.2), 100)
    assert refusals.at(8554) == {"a": Refusal.FAIL_AUTH, "b": Refusal.FAIL_AUTH}
    assert refusals.at(8600) == {"c": Refusal.REFUSE}
    assert refusals.wait(100, 1) == pytest.approx(0.2) and refusals.wait(200, 1) == 0
    assert not refusals.expire(100.1) and refusals.expire(100.2)
    assert refusals.at(8600) == {"c": Refusal.FAIL_AUTH}, "that of the run is left"
    refusals.update(RefuseCommand("action", (A, B, C), None, on=False), 101)
    assert refusals.to_list() == [
        {"port": 8554, "name": "a", "refusing": "fail-auth"},
        {"port": 8600, "name": "c", "refusing": "fail-auth"},
    ]
    refusals.update(RefuseCommand("run", (A, C), Refusal.FAIL_AUTH, on=False), 102)
    assert refusals.to_list() == [] and refusals.wait(102, 1) == 1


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
