"""Camera model v2 phase 1c: writes, plans and admission reasons on /api/v2."""

import contextlib
import io
from collections.abc import Iterator
from dataclasses import replace
from fractions import Fraction
from pathlib import Path

import pytest
from ruamel.yaml.comments import CommentedMap

from captures import rtp_series, write_udp_capture
from vcam.commands import ClockCommand
from vcam.config import parse_stack_text, replays_to_cameras
from vcam.config_store import ConfigDocument, ConfigStore
from vcam.control import Controller
from vcam.control_v2 import camera_document, impact, merge_patch, replace_node, stream_places
from vcam.errors import SupervisorError
from vcam.model_v2 import StackV2, to_v1
from vcam.models import CameraStack
from vcam.probe import MediaInfo
from vcam.reconcile import AdmissionFailed, moved_holds, plan_changes, preflight
from vcam.supervisor import Supervisor
from vcam.synchronized import CopySource

pytest.importorskip("fastapi")
from fastapi.testclient import TestClient

from vcam.control_api import create_app

SECRET = "rtsp://user:secret@192.0.2.10/s1"

DISABLED = (
    "version: 2\n"
    "control: {enabled: true, port: 0}\n"
    "# cameras below are edited through the API\n"
    "cameras:\n"
    "  - id: gate  # north gate\n"
    "    name: North gate\n"
    "    enabled: false\n"
    "    sensors:\n"
    f"      - id: cam  # relay\n        source: '{SECRET}'\n"
    "    streams:\n"
    "      - {name: main, sensor: cam}\n"
    "  - id: door\n"
    "    enabled: false\n"
    "    sensors: [{id: cam, source: door.mp4}]\n"
    "    streams: [{name: main, sensor: cam, path: door}]\n"
    "scenes: [{id: lane, cameras: [door]}]\n"
)

ENABLED = (
    "version: 2\n"
    "control: {enabled: true, port: 0}\n"
    "cameras:\n"
    "  - id: front\n"
    "    sensors: [{id: cam, source: front.mp4}]\n"
    "    streams: [{name: main, sensor: cam}]\n"
    "  - id: side\n"
    "    sensors: [{id: cam, source: side.mp4}]\n"
    "    streams: [{name: main, sensor: cam}]\n"
)


def _owner(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, text: str, port: int | None = None
) -> Controller:
    """An engine on ``text``; ``port`` is the one of ``vcam run --port``."""

    def effective(declared: CameraStack) -> CameraStack:
        served = declared.model_copy(deep=True)
        if port is not None:
            served.server.rtsp_port = port
        return served

    monkeypatch.setenv("VCAM_STATE_DIR", str(tmp_path / "state"))
    config = tmp_path / "cameras.yaml"
    document = ConfigStore(config).commit(text, expected_revision=None)
    stack = effective(parse_stack_text(text, config, allow_empty=True))
    runtime = Supervisor(stack, None, work_dir=tmp_path / "runtime", allow_empty=True)
    controller = Controller(
        runtime, config, effective=effective, spec=stack.control, revision=document.revision
    )
    controller.tick(runtime)
    return controller


@contextlib.contextmanager
def _client(controller: Controller) -> Iterator[TestClient]:
    with TestClient(
        create_app(controller),
        base_url="http://localhost/api/v2/",
        headers={"Authorization": f"Bearer {controller.token}"},
    ) as client:
        client.headers["If-Match"] = controller.expected_revision
        yield client


def _applied(controller: Controller, client: TestClient, response) -> dict:
    assert response.status_code == 202, response.json()
    assert response.headers["location"].startswith("/api/v2/operations/")
    controller.supervisor._drain_commands()
    operation = client.get(f"operations/{response.json()['id']}").json()
    assert operation["status"] == "succeeded", operation
    client.headers["If-Match"] = controller.expected_revision
    return operation


@pytest.fixture
def media(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> dict[str, Fraction]:
    """Admit every existing .mp4 as H.264 at the rate set per file name."""
    rates: dict[str, Fraction] = {}

    def admit(path: Path) -> CopySource:
        return CopySource(path, rates.get(path.name, Fraction(25)), (), (0,), 1, "x")

    monkeypatch.setattr("vcam.reconcile.probe", lambda p, **kw: MediaInfo(path=p, codec="h264"))
    monkeypatch.setattr("vcam.synchronized.admit_source", admit)
    for name in ("front.mp4", "side.mp4", "door.mp4"):
        (tmp_path / name).touch()
    return rates


def test_status_advertises_writes_and_config_is_v2(tmp_path, monkeypatch) -> None:
    owner = _owner(tmp_path, monkeypatch, DISABLED)
    with _client(owner) as client:
        capabilities = client.get("status").json()["capabilities"]
        assert {"v2-writes", "config-plan", "diagnostics", "scene-actions", "scoped-apply"} <= set(
            capabilities
        )
        assert {"camera-rejoin", "shared-pipeline"} <= set(capabilities)
        config = client.get("config")
        assert config.headers["etag"] == f'"{owner.expected_revision}"'
        body = config.json()
        assert body["version"] == 2
        assert body["declared"]["cameras"][0]["id"] == "gate"
        assert "secret" not in config.text
        assert client.get("schema/config").json()["title"] == "StackV2"
        assert client.get("ready").status_code == 200


def test_the_port_of_the_command_line_never_reaches_the_file(tmp_path, monkeypatch) -> None:
    owner = _owner(tmp_path, monkeypatch, DISABLED, port=9554)
    with _client(owner) as client:
        gate = client.get("cameras/gate").json()["camera"]
        assert gate["port"] == 9554
        for sensor in gate["sensors"]:
            del sensor["source"]
        before = owner.config_path.read_text()
        _applied(owner, client, client.put("cameras/gate", json=gate))
        assert owner.config_path.read_text() == before

        yard = {
            "id": "yard",
            "enabled": False,
            "port": 9554,
            "sensors": [{"id": "cam", "source": "yard.mp4"}],
            "streams": [{"name": "main", "sensor": "cam", "path": "door"}],
        }
        for port in (9554, 8554):  # where it is served, and in the file by itself
            taken = client.post("cameras", json={**yard, "port": port})
            assert taken.status_code == 409, taken.json()
            details = {"port": port, "path": "door", "camera": "door"}
            assert taken.json()["error"]["details"] == details
        yard["streams"][0]["path"] = "yard/main"
        _applied(owner, client, client.post("cameras", json=yard))
        assert "port: 9554" not in owner.config_path.read_text()
        # The file's own port is another one now, so it is kept.
        _applied(owner, client, client.patch("cameras/yard", json={"port": 8554}))
        assert "port: 8554" in owner.config_path.read_text()


def test_camera_crud_keeps_comments_and_stored_sources(tmp_path, monkeypatch) -> None:
    owner = _owner(tmp_path, monkeypatch, DISABLED)
    config = owner.config_path
    with _client(owner) as client:
        # Round-tripping a GET response without `source` keeps the credentials.
        gate = client.get("cameras/gate").json()["camera"]
        for sensor in gate["sensors"]:
            del sensor["source"]
        before = config.read_text()
        _applied(owner, client, client.put("cameras/gate", json=gate))
        assert config.read_text() == before

        _applied(owner, client, client.patch("cameras/gate", json={"name": "Gate"}))
        text = config.read_text()
        assert "name: Gate" in text and SECRET in text
        assert text.index("name: Gate") < text.index("enabled: false")  # after id, not last
        assert "# north gate" in text and "# relay" in text and "# cameras below" in text

        # Arrays replace whole; a sensor matched by id keeps its stored source.
        patch = {"sensors": [{"id": "cam", "loop": False}]}
        _applied(owner, client, client.patch("cameras/gate", json=patch))
        assert SECRET in config.read_text() and "loop: false" in config.read_text()

        created = {
            "id": "yard",
            "enabled": False,
            "sensors": [{"id": "cam", "source": "yard.mp4"}],
            "streams": [{"name": "main", "sensor": "cam"}, {"name": "sub", "sensor": "cam"}],
        }
        _applied(owner, client, client.post("cameras", json=created))
        yard = client.get("cameras/yard").json()["camera"]
        assert [s["path"] for s in yard["streams"]] == ["yard/main", "yard/sub"]
        assert "path: yard/main" not in config.read_text()  # defaults stay implicit

        _applied(owner, client, client.delete("cameras/door"))
        stored = StackV2.model_validate(__import__("yaml").safe_load(config.read_text()))
        assert [c.id for c in stored.cameras] == ["gate", "yard"]
        assert stored.scenes[0].cameras == []  # deleting a member leaves the scene
        assert "# north gate" in config.read_text()


def test_writes_reject_conflicts_and_invalid_documents(tmp_path, monkeypatch) -> None:
    owner = _owner(tmp_path, monkeypatch, DISABLED)
    before = owner.config_path.read_bytes()
    camera = {
        "id": "gate",
        "enabled": False,
        "sensors": [{"id": "cam", "source": "x.mp4"}],
        "streams": [{"name": "main", "sensor": "cam"}],
    }
    with _client(owner) as client:

        def error(response, status: int, code: str) -> dict:
            assert response.status_code == status, response.json()
            assert response.json()["error"]["code"] == code
            return response.json()["error"]

        error(client.post("cameras", json=camera), 409, "id_in_use")
        error(client.post("cameras", json={**camera, "id": "lane"}), 409, "id_in_use")
        taken = {
            **camera,
            "id": "other",
            "streams": [{"name": "m", "sensor": "cam", "path": "door"}],
        }
        conflict = error(client.post("cameras", json=taken), 409, "path_in_use")
        assert conflict["details"]["camera"] == "door"
        broken = {**camera, "id": "other", "streams": [{"name": "m", "sensor": "nope"}]}
        invalid = error(client.post("cameras", json=broken), 422, "validation_failed")
        assert "unknown sensor" in invalid["details"]["errors"][0]["message"]
        redacted = {
            **camera,
            "id": "x",
            "sensors": [{"id": "cam", "source": "rtsp://h/s?[REDACTED]"}],
        }
        error(client.post("cameras", json=redacted), 422, "redacted_input")
        error(client.patch("cameras/gate", json={"id": "renamed"}), 422, "validation_failed")
        error(client.put("cameras/nope", json={**camera, "id": "nope"}), 404, "camera_not_found")
        error(client.delete("scenes/nope"), 404, "scene_not_found")
        error(client.put("scenes/lane", json={"cameras": ["gate"]}), 422, "validation_failed")
        error(client.put("scenes/door", json={"cameras": []}), 409, "id_in_use")
        error(client.put("scenes/lane", json={"replays": ["x"]}), 422, "validation_failed")
        missing = client.delete("cameras/gate", headers={"If-Match": ""})
        assert missing.status_code in {412, 428}
        error(
            client.delete("cameras/gate", headers={"If-Match": "stale"}), 412, "revision_mismatch"
        )
    assert owner.config_path.read_bytes() == before


def test_v1_file_refuses_v2_writes_but_plans_v2_documents(tmp_path, monkeypatch) -> None:
    text = "control: {enabled: true, port: 0}\ncameras: []\n"
    owner = _owner(tmp_path, monkeypatch, text)
    with _client(owner) as client:
        body = {"id": "x", "sensors": [{"id": "c", "source": "x.mp4"}], "streams": []}
        refused = client.post("cameras", json=body)
        assert refused.json()["error"]["code"] == "config_version_mismatch"
        assert client.post("config/plan", json={"text": text}).status_code == 409
        plan = client.post("config/plan", json={"text": "version: 2\n" + text}).json()
        assert plan["disruptive"] is False and plan["plan_id"]
        assert client.post("config/reload").json()["cameras"] == []


def test_disruptive_change_needs_confirmation_and_dry_run_plans(
    tmp_path, monkeypatch, media
) -> None:
    owner = _owner(tmp_path, monkeypatch, ENABLED)
    before = owner.config_path.read_bytes()
    with _client(owner) as client:
        body = {"cameras": ["front", "side"]}
        refused = client.put("scenes/lane", json=body)
        assert refused.status_code == 409
        error = refused.json()["error"]
        assert error["code"] == "disruption_required"
        plan = error["details"]["plan"]
        assert plan["disruptive"] is True
        assert plan["scenes"] == [{"id": "lane", "effect": "form"}]
        assert {c["id"]: c["effect"] for c in plan["cameras"]} == {
            "front": "restart",
            "side": "restart",
        }
        assert all(c["reason"] == "scene lane forms" for c in plan["cameras"])
        assert plan["reasons"] == ["scene lane forms"]
        # Scoped apply: forming the scene restarts its members, not the server.
        assert plan["servers"] == [{"port": 8554, "effect": "none"}]
        assert owner.config_path.read_bytes() == before

        dry = client.put("scenes/lane", json=body, params={"dry_run": True})
        assert dry.status_code == 200 and dry.json()["plan_id"]
        assert owner.config_path.read_bytes() == before and owner.supervisor.commands.empty()

        rename = client.patch("cameras/front", json={"name": "Front"}, params={"dry_run": True})
        quiet = rename.json()
        assert quiet["disruptive"] is False
        assert {c["id"]: c["effect"] for c in quiet["cameras"]} == {
            "front": "update",
            "side": "none",
        }

        applied = client.post(
            "config/apply", json={"plan_id": dry.json()["plan_id"], "allow_disruption": True}
        )
        assert applied.status_code == 202
        assert applied.headers["location"].startswith("/api/v2/operations/")
        accepted = client.put("scenes/lane", json=body, params={"allow_disruption": True})
        assert accepted.status_code == 202


def test_plan_reasons_say_what_happens_to_the_scene(tmp_path, monkeypatch, media) -> None:
    (tmp_path / "other.mp4").touch()
    owner = _owner(
        tmp_path, monkeypatch, ENABLED + "scenes: [{id: lane, cameras: [front, side]}]\n"
    )
    with _client(owner) as client:
        # Editing one member re-forms the scene; the other restarts because of it.
        edit = client.patch(
            "cameras/front",
            json={"sensors": [{"id": "cam", "source": "other.mp4"}]},
            params={"dry_run": True},
        ).json()
        assert edit["scenes"] == [{"id": "lane", "effect": "reform"}]
        assert edit["reasons"] == ["scene lane re-forms"]
        assert [c.get("reason") for c in edit["cameras"]] == [None, "scene lane re-forms"]

        # Removing the scene dissolves it, and the plan says so.
        gone = client.delete("scenes/lane", params={"dry_run": True}).json()
        assert gone["scenes"] == [{"id": "lane", "effect": "dissolve"}]
        assert gone["reasons"] == ["scene lane dissolves"]
        assert {c["id"]: c["reason"] for c in gone["cameras"]} == {
            "front": "scene lane dissolves",
            "side": "scene lane dissolves",
        }


def test_admission_reasons_name_cameras_sensors_and_streams(tmp_path, monkeypatch, media) -> None:
    text = ENABLED + "scenes: [{id: lane, cameras: [front]}]\n"
    owner = _owner(tmp_path, monkeypatch, text)
    with _client(owner) as client:
        media["side.mp4"] = Fraction(30)
        mismatch = client.put(
            "scenes/lane", json={"cameras": ["front", "side"]}, params={"dry_run": True}
        )
        assert mismatch.status_code == 422
        error = mismatch.json()["error"]
        assert error["code"] == "admission_failed"
        assert error["details"]["reasons"] == [
            {
                "camera": "side",
                "sensor": "cam",
                "stream": "main",
                "code": "fps_mismatch",
                "message": "synchronization group sources must have identical rate/frame count",
            }
        ]
        missing = {
            "id": "back",
            "sensors": [{"id": "ir", "source": "missing.mp4"}],
            "streams": [{"name": "main", "sensor": "ir"}],
        }
        reasons = client.post("cameras", json=missing).json()["error"]["details"]["reasons"]
        assert reasons == [
            {
                "camera": "back",
                "sensor": "ir",
                "stream": "main",
                "code": "unreadable_source",
                "message": "cannot read the source",
            }
        ]
        assert "missing.mp4" not in str(reasons)


def test_camera_and_scene_actions_follow_clocks(tmp_path, monkeypatch) -> None:
    text = (
        "version: 2\ncontrol: {enabled: true, port: 0}\ncameras:\n"
        "  - id: solo\n    sensors: [{id: cam, source: 'rtsp://192.0.2.1/s'}]\n"
        "    streams: [{name: main, sensor: cam}, {name: sub, sensor: cam}]\n"
        "  - id: pair\n    sensors: [{id: a, source: a.mp4}, {id: b, source: b.mp4}]\n"
        "    streams: [{name: a, sensor: a}, {name: b, sensor: b}]\n"
        "  - id: m1\n    sensors: [{id: c, source: m1.mp4}]\n"
        "    streams: [{name: main, sensor: c}]\n"
        "  - id: m2\n    sensors: [{id: c, source: m2.mp4}]\n"
        "    streams: [{name: main, sensor: c}]\n"
        "  - id: spare\n    enabled: false\n"
        "    sensors: [{id: c, source: spare.mp4}]\n    streams: [{name: main, sensor: c}]\n"
        "  - id: loner\n    sensors: [{id: c, source: loner.mp4}]\n"
        "    streams: [{name: main, sensor: c}]\n"
        "  - id: idle\n    enabled: false\n"
        "    sensors: [{id: c, source: idle.mp4}]\n    streams: [{name: main, sensor: c}]\n"
        "scenes:\n  - {id: lane, cameras: [m1, m2]}\n"
        "  - {id: duo, cameras: [loner, spare]}\n  - {id: off_air, cameras: [idle]}\n"
    )
    owner = _owner(tmp_path, monkeypatch, text)
    with _client(owner) as client:

        def code(path: str) -> tuple[int, str]:
            response = client.post(path, json={"action": "restart"})
            return response.status_code, response.json()["error"]["code"]

        assert code("cameras/nope/actions") == (404, "camera_not_found")
        assert code("cameras/spare/actions") == (409, "camera_disabled")
        assert code("cameras/m1/actions") == (409, "engine_stopped")
        assert code("cameras/pair/actions") == (409, "engine_stopped")
        assert code("scenes/lane/actions") == (409, "engine_stopped")
        assert code("scenes/nope/actions") == (404, "scene_not_found")
        assert code("scenes/off_air/actions") == (409, "camera_disabled")

        calls: list[tuple[str, object, str]] = []
        supervisor = owner.supervisor
        monkeypatch.setattr(
            supervisor,
            "_clock_action",
            lambda name, action: calls.append(("clock", name, action)) or {"clock": name},
        )
        monkeypatch.setattr(
            supervisor,
            "_camera_action",
            lambda key, action: calls.append(("stream", key, action)) or {"stream": key[1]},
        )
        supervisor.engine_state = "running"
        owner.tick(supervisor)

        def act(path: str, action: str) -> dict:
            calls.clear()
            response = client.post(path, json={"action": action}, headers={"If-Match": ""})
            return _applied(owner, client, response)["result"]

        # A camera clock restarts alone; a free camera acts on each stream.
        assert act("cameras/pair/actions", "restart") == {
            "clocks": [{"clock": "pair"}],
            "streams": [],
        }
        assert calls == [("clock", "pair", "restart")]
        act("cameras/solo/actions", "stop")
        assert calls == [
            ("stream", (8554, "solo/main"), "stop"),
            ("stream", (8554, "solo/sub"), "stop"),
        ]
        # A scene member acts on its own streams, which rejoin the scene's epoch.
        act("cameras/m1/actions", "restart")
        assert calls == [("stream", (8554, "m1/main"), "restart")]
        # An active scene is one clock; a dormant one acts on its enabled camera.
        act("scenes/lane/actions", "stop")
        assert calls == [("clock", "lane", "stop")]
        act("scenes/duo/actions", "start")
        assert calls == [("stream", (8554, "loner/main"), "start")]

    command = ClockCommand(("lane",), "restart", ((8554, "solo/main"),))
    calls.clear()
    assert supervisor._execute(command) == {
        "clocks": [{"clock": "lane"}],
        "streams": [{"stream": "solo/main"}],
    }


def test_preflight_reports_every_rejected_source(tmp_path: Path) -> None:
    text = (
        "cameras:\n  - {name: a, source: a.mp4}\n  - {name: b, source: b.mp4}\n"
        "  - {name: live, source: 'rtsp://192.0.2.1/s'}\n"
    )
    stack = parse_stack_text(text, tmp_path / "cameras.yaml")
    empty = parse_stack_text("cameras: []\n", tmp_path / "cameras.yaml", allow_empty=True)
    with pytest.raises(AdmissionFailed) as failed:
        preflight(stack, plan_changes(empty, stack), "ffprobe")
    assert [(r.camera, r.code) for r in failed.value.rejections] == [
        ((8554, "a"), "unreadable_source"),
        ((8554, "b"), "unreadable_source"),
    ]


def test_camera_document_drops_read_only_fields_and_keeps_sources() -> None:
    stored = {
        "id": "gate",
        "sensors": [{"id": "cam", "source": SECRET, "loop": True}],
        "streams": [{"name": "main", "sensor": "cam", "path": "gate/main"}],
    }
    response = {
        "id": "gate",
        "name": "gate",
        "enabled": True,
        "port": None,
        "scene": "lane",
        "clock": "none",
        "state": {"status": "running"},
        "sync_sensors": True,
        "sensors": [
            {"id": "cam", "kind": "rtsp", "credentials": True, "loop": True, "realtime": True}
        ],
        "streams": [
            {"name": "main", "sensor": "cam", "path": "gate/main", "source": None, "mode": "auto"},
            {"name": "sub", "sensor": "cam", "path": "gate/sub", "video": None},
        ],
    }
    assert camera_document(response, "gate", stored) == {
        "id": "gate",
        "sensors": [{"id": "cam", "source": SECRET, "loop": True}],
        "streams": [
            {"name": "main", "sensor": "cam", "path": "gate/main"},
            {"name": "sub", "sensor": "cam"},
        ],
    }
    assert merge_patch({"a": {"b": 1, "c": 2}, "l": [1]}, {"a": {"b": None}, "l": [2]}) == {
        "a": {"c": 2},
        "l": [2],
    }


def test_replace_node_reuses_matched_nodes() -> None:
    document = ConfigDocument.parse(
        "cameras:\n"
        "  - id: a  # keep me\n"
        "    sensors:\n"
        "      - id: s1  # first\n        source: one.mp4\n"
        "      - id: s2  # second\n        source: two.mp4\n"
    )
    node = document.data["cameras"][0]
    replace_node(
        node,
        {"id": "a", "name": "A", "sensors": [{"id": "s2", "source": "two.mp4", "loop": False}]},
    )
    text = ConfigStore.preview(document)
    assert list(node) == ["id", "name", "sensors"]
    assert "# keep me" in text and "# second" in text
    assert "s1" not in text and "loop: false" in text
    assert isinstance(node["sensors"][0], CommentedMap)


def test_impact_is_scoped_unless_the_engine_restarts(tmp_path: Path) -> None:
    def stack(extra: str) -> StackV2:
        return StackV2.model_validate(__import__("yaml").safe_load("version: 2\n" + extra))

    cameras = (
        "cameras:\n"
        "  - {id: a, sensors: [{id: c, source: a.mp4}], streams: [{name: m, sensor: c}]}\n"
        "  - {id: b, port: 8600, sensors: [{id: c, source: b.mp4}],"
        " streams: [{name: m, sensor: c}]}\n"
        "replays: [{id: r, source: r.pcap, port: 8700}]\n"
    )
    from vcam.reconcile import ChangePlan

    engine = ChangePlan(
        updated=((8554, "a/m"),),
        engine_reasons=("server settings changed",),
        disruptive_reasons=("server settings changed",),
    )
    result = impact(stack(cameras), stack(cameras), engine, ports=(8554, 8554))
    assert {c["id"]: c["effect"] for c in result["cameras"]} == {"a": "restart", "b": "restart"}
    assert result["cameras"][1]["reason"] == "the engine restarts: server settings changed"
    assert result["disruptive"] and result["reasons"] == ["server settings changed"]
    assert result["servers"] == [
        {"port": 8554, "effect": "restart"},
        {"port": 8600, "effect": "restart"},
    ]
    assert result["replays"] == [
        {"id": "r", "effect": "restart", "reason": "the engine restarts: server settings changed"}
    ]

    # Without an engine change only what changed restarts: a camera's own
    # clock re-forming restarts that camera alone, which is not disruptive.
    scoped = ChangePlan(
        updated=((8554, "a/m"),),
        reformed=("a",),
        restarted=((8554, "a/s"),),
        disruptive_reasons=("sync_group a re-forms",),
        replays_updated=((8700, "r"),),
    )
    edited = cameras.replace("source: a.mp4", "source: a2.mp4")
    result = impact(stack(cameras), stack(edited), scoped, ports=(8554, 8554))
    assert {c["id"]: c["effect"] for c in result["cameras"]} == {"a": "restart", "b": "none"}
    assert not result["disruptive"] and result["reasons"] == []
    assert {s["effect"] for s in result["servers"]} == {"none"}
    assert result["replays"] == [{"id": "r", "effect": "restart"}]


def test_impact_names_the_replays_a_change_adds_and_removes() -> None:
    import yaml

    def stack(replays: str) -> StackV2:
        return StackV2.model_validate(yaml.safe_load("version: 2\nreplays:\n" + replays))

    before = stack(
        "  - {id: kept, source: k.pcap, port: 8700}\n"
        "  - {id: gone, source: g.pcap, port: 8701}\n"
        "  - {id: idle, source: i.pcap, port: 8702, enabled: false}\n"
        "  - {id: moved, source: m.pcap, port: 8703}\n"
        "  - {id: woken, source: w.pcap, port: 8704, enabled: false}\n"
    )
    after = stack(
        "  - {id: kept, source: k.pcap, port: 8700}\n"
        "  - {id: moved, source: m.pcap, port: 8705}\n"
        "  - {id: woken, source: w.pcap, port: 8704}\n"
        # A new replay on the URL of a removed one: the runtime sees one
        # replay change in place, the plan names both by ID.
        "  - {id: fresh, source: f.pcap, port: 8701, path: gone}\n"
    )
    plan = plan_changes(to_v1(before), to_v1(after))
    result = impact(before, after, plan, ports=(8554, 8554))
    assert result["replays"] == [
        {"id": "kept", "effect": "none"},
        {"id": "gone", "effect": "remove"},
        {"id": "idle", "effect": "remove"},
        # Moving or enabling a replay restarts it, as it does a camera.
        {"id": "moved", "effect": "restart"},
        {"id": "woken", "effect": "restart"},
        {"id": "fresh", "effect": "add"},
    ]
    # Like a camera, a replay the change adds, edits or removes is not a disruption.
    assert not result["disruptive"] and result["reasons"] == []

    # A full engine restart restarts the replays that stay; the others are
    # still added or removed.
    engine = replace(plan, engine_reasons=("server settings changed",))
    result = impact(before, after, engine, ports=(8554, 8554))
    assert {r["id"]: r["effect"] for r in result["replays"]} == {
        "kept": "restart",
        "gone": "remove",
        "idle": "remove",
        "moved": "restart",
        "woken": "restart",
        "fresh": "add",
    }


def test_impact_names_the_replays_a_scene_restarts() -> None:
    import yaml

    def stack(a: str, replay: str = "r.pcap", scene: str = "cameras: [a], replays: [r]") -> StackV2:
        return StackV2.model_validate(
            yaml.safe_load(
                "version: 2\ncameras:\n"
                f"  - {{id: a, {a}, streams: [{{name: m, sensor: c}}]}}\n"
                "  - {id: b, sensors: [{id: c, source: b.mp4}], streams: [{name: m, sensor: c}]}\n"
                f"replays: [{{id: r, source: {replay}, port: 8700}}]\n"
                f"scenes: [{{id: lane, {scene}}}]\n"
            )
        )

    def plan(before: StackV2, after: StackV2) -> dict:
        return impact(before, after, plan_changes(to_v1(before), to_v1(after)), ports=(8554, 8554))

    source = "sensors: [{id: c, source: a.mp4}]"
    edited = "sensors: [{id: c, source: a2.mp4}]"
    disabled = "enabled: false, " + source

    # Editing camera a re-forms the scene: the runtime restarts replay r on the
    # new epoch, which the change does not edit, so the plan is disruptive.
    before, after = stack(source), stack(edited)
    assert plan_changes(to_v1(before), to_v1(after)).replays_restarted == ((8700, "r"),)
    result = plan(before, after)
    assert result["scenes"] == [{"id": "lane", "effect": "reform"}]
    assert result["cameras"] == [{"id": "a", "effect": "restart"}, {"id": "b", "effect": "none"}]
    assert result["replays"] == [{"id": "r", "effect": "restart", "reason": "scene lane re-forms"}]
    assert result["disruptive"] and result["reasons"] == ["scene lane re-forms"]

    # Forming or dissolving the scene restarts r too, with the scene's reason.
    for was, now, verb in ((disabled, source, "forms"), (source, disabled, "dissolves")):
        result = plan(stack(was), stack(now))
        assert result["replays"] == [
            {"id": "r", "effect": "restart", "reason": f"scene lane {verb}"}
        ]
        assert result["disruptive"] and result["reasons"] == [f"scene lane {verb}"]

    # A replay the change edits restarts on the re-formed scene without a reason.
    result = plan(stack(source), stack(edited, replay="r2.pcap"))
    assert result["replays"] == [{"id": "r", "effect": "restart"}]
    assert not result["disruptive"] and result["reasons"] == []

    # A camera joining re-forms the scene: its replay restarts with it.
    pair = "cameras: [a, b], replays: [r]"
    result = plan(stack(source), stack(source, scene=pair))
    assert result["replays"] == [{"id": "r", "effect": "restart", "reason": "scene lane re-forms"}]
    assert result["disruptive"]

    # A replay joining or leaving a running scene restarts alone: no re-form.
    alone, joined = stack(source, scene="cameras: [a, b]"), stack(source, scene=pair)
    for was, now in ((alone, joined), (joined, alone)):
        result = plan(was, now)
        assert result["scenes"] == [{"id": "lane", "effect": "none"}]
        assert result["replays"] == [{"id": "r", "effect": "restart"}]
        assert not result["disruptive"] and result["reasons"] == []


def test_a_plan_that_swaps_replays_lists_both(tmp_path, monkeypatch, media) -> None:
    from rich.console import Console

    from vcam.control_cli_plan import print_plan_v2

    for name in ("old.pcap", "new.pcap"):
        write_udp_capture(tmp_path / name, packets=rtp_series(5))
    owner = _owner(
        tmp_path, monkeypatch, ENABLED + "replays: [{id: old, source: old.pcap, port: 8700}]\n"
    )
    text = ENABLED + "replays: [{id: new, source: new.pcap, port: 8700}]\n"
    with _client(owner) as client:
        response = client.post("config/plan", json={"text": text})
    assert response.status_code == 200, response.json()
    plan = response.json()
    assert plan["replays"] == [
        {"id": "old", "effect": "remove"},
        {"id": "new", "effect": "add"},
    ]
    assert {c["effect"] for c in plan["cameras"]} == {"none"}
    assert not plan["disruptive"]

    # `vcam config plan` prints every effect but `none`.
    out = io.StringIO()
    print_plan_v2(plan, Console(file=out, width=80))
    assert out.getvalue().splitlines() == ["  remove   replay old", "  add      replay new"]


def test_a_plan_names_the_media_path_of_every_stream(tmp_path, monkeypatch, media) -> None:
    from rich.console import Console

    from vcam.control_cli_plan import print_plan_v2

    owner = _owner(tmp_path, monkeypatch, ENABLED)
    scene = ENABLED + "scenes: [{id: lane, cameras: [front, side]}]\n"
    with _client(owner) as client:
        assert "media-paths" in client.get("status").json()["capabilities"]
        response = client.post("config/plan", json={"text": scene})
        assert response.status_code == 200, response.json()
        plan = response.json()
        dry_run = client.post(
            "cameras",
            params={"dry_run": "true"},
            json={
                "id": "door",
                "sensors": [{"id": "cam", "source": "door.mp4"}],
                "streams": [{"name": "main", "sensor": "cam"}],
            },
        )
        assert dry_run.status_code == 200, dry_run.json()
        disabled = client.post(
            "cameras",
            params={"dry_run": "true"},
            json={
                "id": "porch",
                "enabled": False,
                "sensors": [{"id": "cam", "source": "door.mp4"}],
                "streams": [{"name": "main", "sensor": "cam"}],
            },
        )
        assert disabled.status_code == 200, disabled.json()
    # A disabled camera serves nothing, so it has no path.
    assert "porch" not in {entry["camera"] for entry in disabled.json()["media_paths"]}
    assert plan["media_paths"] == [
        {"camera": "front", "stream": "main", "media_path": "clock"},
        {"camera": "side", "stream": "main", "media_path": "clock"},
    ]
    assert dry_run.json()["media_paths"][-1] == {
        "camera": "door",
        "stream": "main",
        "media_path": "ffmpeg",
    }

    # `vcam config plan` prints the path under each camera it changes.
    out = io.StringIO()
    print_plan_v2(plan, Console(file=out, width=80))
    assert out.getvalue().splitlines()[:4] == [
        "  restart  camera front (scene lane forms)",
        "           stream main: clock",
        "  restart  camera side (scene lane forms)",
        "           stream main: clock",
    ]


def test_put_bodies_are_bounded_and_must_be_json(tmp_path, monkeypatch, media) -> None:
    from vcam.control_api import MAX_BODY

    owner = _owner(tmp_path, monkeypatch, ENABLED)

    def chunks(size: int) -> Iterator[bytes]:
        # No Content-Length: the limit must hold while the body streams in.
        for _ in range(0, size, 64 * 1024):
            yield b" " * (64 * 1024)

    with _client(owner) as client:
        for method in ("PUT", "POST", "PATCH"):
            huge = client.request(
                method,
                "cameras/front" if method != "POST" else "cameras",
                content=chunks(MAX_BODY + 64 * 1024),
                headers={"Content-Type": "application/json"},
            )
            assert huge.status_code == 413, (method, huge.json())
            assert huge.json()["error"]["code"] == "body_too_large"
        plain = client.put(
            "scenes/lane", content=b'{"cameras": ["front"]}', headers={"Content-Type": "text/plain"}
        )
        assert plain.status_code == 415
        assert plain.json()["error"]["code"] == "unsupported_media_type"


def test_a_document_the_engine_cannot_serve_is_invalid_not_an_error(
    tmp_path, monkeypatch, media
) -> None:
    owner = _owner(tmp_path, monkeypatch, ENABLED)
    clash = ENABLED + "replays:\n  - {id: r, source: cap.pcap, port: 8554}\n"
    # A path on a clock that a camera on another port also uses.
    shared = (
        "version: 2\n"
        "control: {enabled: true, port: 0}\n"
        "cameras:\n"
        "  - id: front\n"
        "    sensors: [{id: a, source: front.mp4}, {id: b, source: door.mp4}]\n"
        "    streams: [{name: main, sensor: a, path: x}, {name: ir, sensor: b}]\n"
        "  - id: side\n"
        "    port: 8555\n"
        "    sensors: [{id: cam, source: side.mp4}]\n"
        "    streams: [{name: main, sensor: cam, path: x}]\n"
    )
    with _client(owner) as client:
        for text in (clash, shared):
            refused = client.post("config/plan", json={"text": text})
            assert refused.status_code == 422, refused.json()
            error = refused.json()["error"]
            assert error["code"] == "validation_failed"
            assert error["details"]["errors"] and all(
                e["path"] == "" for e in error["details"]["errors"]
            )


class _SlowAdmission:
    """Holds the first admission until released; later ones run at once."""

    def __init__(self, monkeypatch: pytest.MonkeyPatch) -> None:
        import threading

        from vcam import control

        self.entered, self.release = threading.Event(), threading.Event()
        self.calls = 0
        real = control.preflight

        def preflight(*args, **kwargs):
            self.calls += 1
            if self.calls == 1:
                self.entered.set()
                assert self.release.wait(10)
            return real(*args, **kwargs)

        monkeypatch.setattr(control, "preflight", preflight)

    def run(self, write) -> tuple[object, dict]:
        import threading

        outcome: dict = {}

        def target() -> None:
            try:
                outcome["result"] = write()
            except Exception as exc:
                outcome["error"] = exc

        thread = threading.Thread(target=target, daemon=True)
        thread.start()
        assert self.entered.wait(10)
        return thread, outcome


def test_slow_admission_does_not_hold_up_other_writes(tmp_path, monkeypatch, media) -> None:
    import time

    owner = _owner(tmp_path, monkeypatch, ENABLED)
    slow = _SlowAdmission(monkeypatch)
    options = {"idempotency_key": None, "dry_run": False, "allow_disruption": True}
    thread, outcome = slow.run(
        lambda: owner.put_scene_v2(
            "lane", {"cameras": ["front", "side"]}, if_match=owner.expected_revision, **options
        )
    )
    # The scene write is inside admission; an engine stop is accepted at once.
    started = time.monotonic()
    stop = owner.engine_action("stop", allow_disruption=True, idempotency_key=None)
    assert stop["status"] == "queued"
    assert time.monotonic() - started < 1
    slow.release.set()
    thread.join(10)
    assert outcome["result"]["status"] == "queued", outcome


def test_a_write_admitted_against_an_older_file_is_refused(tmp_path, monkeypatch, media) -> None:
    from vcam.control import ControlError

    owner = _owner(tmp_path, monkeypatch, ENABLED)
    slow = _SlowAdmission(monkeypatch)
    options = {"idempotency_key": None, "dry_run": False, "allow_disruption": True}
    read = owner.expected_revision
    thread, outcome = slow.run(
        lambda: owner.put_scene_v2("lane", {"cameras": ["front", "side"]}, if_match=read, **options)
    )
    # Another write lands while the first one is in admission.
    owner.patch_camera_v2("side", {"port": 8555}, if_match=read, **options)
    owner.supervisor._drain_commands()
    slow.release.set()
    thread.join(10)
    # The first write was prepared again, saw the newer file and was refused
    # instead of committing over the second one.
    error = outcome.get("error")
    assert isinstance(error, ControlError) and error.status == 412, outcome
    text = (tmp_path / "cameras.yaml").read_text()
    assert "8555" in text and "lane" not in text


def test_v2_apply_reports_admission_failures_by_v2_id(tmp_path, monkeypatch, media) -> None:
    owner = _owner(tmp_path, monkeypatch, ENABLED)
    text = ENABLED.replace("side.mp4", "door.mp4")
    with _client(owner) as client:
        plan = client.post("config/plan", json={"text": text})
        assert plan.status_code == 200, plan.json()
        (tmp_path / "door.mp4").unlink()  # the source disappears after the plan
        refused = client.post("config/apply", json={"plan_id": plan.json()["plan_id"]})
        assert refused.status_code == 422, refused.json()
        error = refused.json()["error"]
        assert error["code"] == "admission_failed"
        assert error["details"]["reasons"] == [
            {
                "camera": "side",
                "sensor": "cam",
                "stream": "main",
                "code": "unreadable_source",
                "message": "cannot read the source",
            }
        ]


def test_busy_probes_do_not_refuse_config_changes(tmp_path, monkeypatch, media) -> None:
    owner = _owner(tmp_path, monkeypatch, ENABLED)
    taken = 0
    while owner.media_slots.acquire(blocking=False):
        taken += 1
    try:
        with _client(owner) as client:
            # Every probe worker is taken; config admission has its own.
            change = client.put(
                "scenes/lane", json={"cameras": ["front", "side"]}, params={"dry_run": True}
            )
            assert change.status_code == 200, change.json()
    finally:
        for _ in range(taken):
            owner.media_slots.release()


def test_an_idempotency_key_never_outlives_its_operation(tmp_path, monkeypatch) -> None:
    from vcam import control
    from vcam.control import ControlError

    monkeypatch.setattr(control, "MAX_OPERATIONS", 2)
    owner = _owner(tmp_path, monkeypatch, ENABLED)
    original = owner.engine_action("start", allow_disruption=False, idempotency_key="k1")
    assert owner.engine_action("start", allow_disruption=False, idempotency_key="k1") == original
    for _ in range(2):  # evict the keyed operation
        owner.engine_action("start", allow_disruption=False, idempotency_key=None)
    with pytest.raises(ControlError) as other:
        owner.engine_action("stop", allow_disruption=True, idempotency_key="k1")
    assert (other.value.status, other.value.code) == (422, "idempotency_key_reused")
    with pytest.raises(ControlError) as same:
        owner.engine_action("start", allow_disruption=False, idempotency_key="k1")
    assert (same.value.status, same.value.code) == (409, "idempotency_key_expired")
    assert owner.supervisor.commands.qsize() == 3


def test_v2_engine_actions_need_acknowledgement_and_replay_by_key(tmp_path, monkeypatch) -> None:
    owner = _owner(tmp_path, monkeypatch, ENABLED)
    with _client(owner) as client:
        refused = client.post("engine/actions", json={"action": "stop"})
        assert refused.status_code == 409, refused.json()
        assert refused.json()["error"]["code"] == "disruption_not_acknowledged"
        assert client.post("engine/actions", json={"action": "pause"}).status_code == 422
        assert owner.supervisor.commands.empty()

        body = {"action": "stop", "allow_disruption": True}
        first = client.post("engine/actions", json=body, headers={"Idempotency-Key": "stop-1"})
        again = client.post("engine/actions", json=body, headers={"Idempotency-Key": "stop-1"})
        assert again.json()["id"] == first.json()["id"]
        operation = _applied(owner, client, first)
        assert operation["kind"].endswith("stop"), operation
        assert owner.supervisor.engine_state == "stopped"


def test_v2_doctor_reports_the_engine_tools(tmp_path, monkeypatch) -> None:
    owner = _owner(tmp_path, monkeypatch, ENABLED)
    seen = []

    def doctor(ffmpeg, ffprobe, mediamtx_binary):
        seen.append((ffmpeg, ffprobe))
        return {"tools": {"ffmpeg": True, "ffprobe": True, "mediamtx": False}}

    monkeypatch.setattr("vcam.diagnostics.doctor", doctor)
    with _client(owner) as client:
        response = client.post("diagnostics/doctor")
        assert response.status_code == 200, response.json()
        assert response.json()["tools"]["mediamtx"] is False
    assert seen == [(owner.supervisor.ffmpeg, owner.supervisor.ffprobe)]


def test_v2_probe_takes_a_source_or_a_camera_sensor(tmp_path, monkeypatch) -> None:
    from vcam.errors import ProbeError

    owner = _owner(tmp_path, monkeypatch, ENABLED)
    requested: list[Path] = []

    def probe(path, ffprobe, timeout):
        if path.name == "broken.mp4":
            raise ProbeError("no video stream")
        requested.append(path)
        return MediaInfo(path=path, codec="h264")

    monkeypatch.setattr("vcam.diagnostics.probe", probe)
    for name in ("front.mp4", "side.mp4", "broken.mp4"):
        (tmp_path / name).touch()
    with _client(owner) as client:

        def post(body: dict):
            return client.post("diagnostics/probe", json=body)

        by_source = post({"source": "front.mp4"})
        assert by_source.status_code == 200, by_source.json()
        assert by_source.json()["codec"] == "h264" and "path" not in by_source.json()
        assert post({"camera": "side", "sensor": "cam"}).status_code == 200
        assert requested == [tmp_path / "front.mp4", tmp_path / "side.mp4"]

        for body, status, code in (
            ({"camera": "nope", "sensor": "cam"}, 404, "camera_not_found"),
            ({"camera": "side", "sensor": "nope"}, 404, "sensor_not_found"),
            ({"source": "broken.mp4"}, 422, "probe_failed"),
            ({"source": "front.mp4", "ffprobe": "other"}, 422, None),
        ):
            response = post(body)
            assert response.status_code == status, (body, response.json())
            if code:
                assert response.json()["error"]["code"] == code

        # Probes share two workers; a third concurrent probe is refused, not queued.
        assert owner.media_slots.acquire(blocking=False)
        assert owner.media_slots.acquire(blocking=False)
        try:
            busy = post({"source": "front.mp4"})
            assert busy.status_code == 429 and busy.json()["error"]["code"] == "diagnostics_busy"
        finally:
            owner.media_slots.release()
            owner.media_slots.release()


def test_converted_replays_plan_and_apply_as_capture_cameras(tmp_path, monkeypatch, media) -> None:
    """What `vcam config migrate --replays-to-cameras` sends to a running engine."""
    write_udp_capture(tmp_path / "lobby.pcap", packets=rtp_series(6), interval=0.01)
    text = ENABLED + "replays: [{id: lobby, source: lobby.pcap, port: 8555}]  # legacy\n"
    owner = _owner(tmp_path, monkeypatch, text)
    conversion = replays_to_cameras(text, owner.config_path)
    with _client(owner) as client:
        plan = client.post("config/plan", json={"text": conversion.text})
        assert plan.status_code == 200, plan.json()
        assert plan.json()["disruptive"] is False
        assert {c["id"]: c["effect"] for c in plan.json()["cameras"]} == {
            "front": "none",
            "side": "none",
            "lobby": "add",
        }
        assert plan.json()["replays"] == [{"id": "lobby", "effect": "remove"}]
        applied = client.post(
            "config/apply", json={"plan_id": plan.json()["plan_id"], "allow_disruption": True}
        )
        _applied(owner, client, applied)
        assert owner.config_path.read_text(encoding="utf-8") == conversion.text
        assert client.get("replays").json()["replays"] == []
        lobby = client.get("cameras/lobby").json()["camera"]
        assert [(s["path"], s["port"], s["exact"]) for s in lobby["streams"]] == [
            ("lobby/main", 8600, True)
        ]


# ---------------------------------------------------------------------------
# What is stopped stays stopped where it moves to
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    ("change", "now"),
    [
        ({"port": 8600}, (8600, "front/main")),
        ({"streams": [{"name": "main", "sensor": "cam", "path": "lobby"}]}, (8554, "lobby")),
    ],
)
def test_a_stopped_camera_stays_stopped_at_its_new_address(
    tmp_path, monkeypatch, media, change, now
) -> None:
    owner = _owner(tmp_path, monkeypatch, ENABLED)
    owner.supervisor.held_keys = {(8554, "front/main")}
    with _client(owner) as client:
        _applied(owner, client, client.patch("cameras/front", json=change))
        assert owner.supervisor.held_keys == {now}
        # A camera that moves to where a stopped one was is not stopped by it.
        there = {"streams": [{"name": "main", "sensor": "cam", "path": "front/main"}]}
        _applied(owner, client, client.patch("cameras/side", json=there))
        assert owner.supervisor.held_keys == {now}
        _applied(owner, client, client.patch("cameras/front", json={"enabled": False}))
        assert owner.supervisor.held_keys == set()


def test_a_whole_new_configuration_moves_what_is_stopped(tmp_path, monkeypatch, media) -> None:
    owner = _owner(tmp_path, monkeypatch, ENABLED)
    owner.supervisor.held_keys = {(8554, "front/main")}
    swapped = ENABLED.replace(
        "streams: [{name: main, sensor: cam}]\n  - id: side",
        "streams: [{name: main, sensor: cam, path: side/main}]\n  - id: side",
    )
    swapped = swapped.removesuffix("sensor: cam}]\n") + "sensor: cam, path: front/main}]\n"
    with _client(owner) as client:
        plan = client.post("config/plan", json={"text": swapped}).json()
        body = {"plan_id": plan["plan_id"], "allow_disruption": True}
        _applied(owner, client, client.post("config/apply", json=body))
    assert owner.supervisor.held_keys == {(8554, "side/main")}


def test_a_stop_follows_a_capture_camera() -> None:
    def stack(port: int, **sub: object) -> StackV2:
        camera = {
            "id": "gate",
            "sensors": [{"id": "cam", "source": "gate.pcap"}],
            "streams": [
                {"name": "main", "sensor": "cam"},
                {"name": "sub", "sensor": "cam", "video": {"resolution": "320x180"}, **sub},
            ],
        }
        document = {"version": 2, "captures": {"port": port}, "cameras": [camera]}
        return StackV2.model_validate(document)

    program, sub = (8600, "gate/cam"), (8554, "gate/sub")
    before = stream_places(stack(8600), 8554)
    after = stream_places(stack(8700, path="small"), 8555)
    assert moved_holds({program}, before, after) == {(8700, "gate/cam")}
    assert moved_holds({sub}, before, after) == {(8555, "small")}
    # The exact stream becomes a re-encoded one: the program plays on for both.
    both = stack(8600)
    both.cameras[0].streams[0].video = both.cameras[0].streams[1].video
    after = stream_places(both, 8554)
    assert moved_holds({program}, before, after) == {program, (8554, "gate/main")}
    assert moved_holds({program, (8554, "gate/main")}, after, before) == {program}


def test_a_stop_stays_with_its_stream_not_with_the_place_it_leaves() -> None:
    def places(**paths: str) -> dict[tuple[str, str, str], tuple[int, str]]:
        return {("stream", camera, "main"): (8554, path) for camera, path in paths.items()}

    a, b, c = (8554, "a"), (8554, "b"), (8554, "c")
    before, swapped = places(one="a", two="b"), places(one="b", two="a")
    assert moved_holds({a}, before, swapped) == {b}
    assert moved_holds({a, b}, before, swapped) == {a, b}
    assert moved_holds({a}, before, places(two="a")) == set(), "one is gone: two took its place"
    assert moved_holds({a, c}, before, places(one="b")) == {b, c}, "nothing is known of c"
    assert moved_holds({a}, before, {}) == {a}


def test_a_stop_follows_a_change_that_is_retried_after_it_failed(
    tmp_path, monkeypatch, media
) -> None:
    owner = _owner(tmp_path, monkeypatch, ENABLED)
    runtime = owner.supervisor
    runtime.held_keys = {(8554, "front/main")}
    with _client(owner) as client, monkeypatch.context() as patch:

        def refused(*args: object, **kwargs: object) -> None:
            raise SupervisorError("refused")

        patch.setattr(runtime, "_apply", refused)
        accepted = client.patch("cameras/front", json={"port": 8600}).json()
        runtime._drain_commands()
        operation = client.get(f"operations/{accepted['id']}").json()
        assert operation["status"] == "failed" and operation["config_persisted"]
        assert runtime.held_keys == {(8554, "front/main")}
    with _client(owner) as client:
        plan = client.post("config/reload").json()
        body = {"plan_id": plan["plan_id"], "allow_disruption": True}
        _applied(owner, client, client.post("config/apply", json=body))
    assert runtime.held_keys == {(8600, "front/main")}
