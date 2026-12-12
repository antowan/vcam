"""The control API v2 client and the CLI commands that use it, against a real listener."""

from __future__ import annotations

import json
import sys
import threading
from collections.abc import Iterator
from fractions import Fraction
from pathlib import Path
from typing import Any
from urllib.error import URLError

import pytest
import yaml
from typer.testing import CliRunner

from vcam import cli
from vcam.config import parse_stack_text
from vcam.config_store import ConfigStore
from vcam.control import Controller
from vcam.control_client import ControlClient, ControlClientError, OperationFailed
from vcam.control_client_v2 import ControlClientV2, _path, served_versions
from vcam.probe import MediaInfo
from vcam.supervisor import Supervisor
from vcam.synchronized import CopySource, media_backend

pytest.importorskip("fastapi")
from vcam.control_api import ControlServer

runner = CliRunner()

V2 = (
    "version: 2\n"
    "control: {enabled: true, port: 0}\n"
    "cameras:\n"
    "  - id: gate\n"
    "    name: North gate\n"
    "    enabled: false\n"
    "    sensors: [{id: cam, source: gate.mp4}]\n"
    "    streams: [{name: main, sensor: cam}]\n"
    "  - id: door\n"
    "    enabled: false\n"
    "    sensors: [{id: cam, source: door.mp4}]\n"
    "    streams: [{name: main, sensor: cam}]\n"
)

RUNNING = (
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

V1 = (
    "control: {enabled: true, port: 0}\n"
    "cameras: [{name: lobby, source: lobby.mp4, enabled: false}]\n"
)


class Engine:
    def __init__(self, owner: Controller, server: ControlServer, token_file: Path) -> None:
        self.owner = owner
        self.endpoint = server.endpoint
        self.token_file = token_file

    def client(self) -> ControlClientV2:
        return ControlClientV2.connect(self.endpoint, token=self.owner.token)

    def cli(self, *args: str) -> Any:
        return runner.invoke(
            cli.app, [*args, "--endpoint", self.endpoint, "--token-file", str(self.token_file)]
        )


@pytest.fixture
def media(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """Admit every .mp4 as 25 fps H.264, without ffprobe."""

    def admit(path: Path) -> CopySource:
        return CopySource(path, Fraction(25), (), (0,), 1, "x")

    monkeypatch.setattr("vcam.reconcile.probe", lambda p, **kw: MediaInfo(path=p, codec="h264"))
    monkeypatch.setattr("vcam.synchronized.admit_source", admit)
    for name in ("front.mp4", "side.mp4", "gate.mp4", "door.mp4"):
        (tmp_path / name).touch()


def _serve(tmp_path: Path, monkeypatch: pytest.MonkeyPatch, text: str) -> Iterator[Engine]:
    monkeypatch.setenv("VCAM_STATE_DIR", str(tmp_path / "state"))
    monkeypatch.setenv("COLUMNS", "240")
    for name in ("VCAM_ENDPOINT", "VCAM_CONTROL_ENDPOINT", "VCAM_CONTROL_TOKEN_FILE"):
        monkeypatch.delenv(name, raising=False)
    config = tmp_path / "cameras.yaml"
    document = ConfigStore(config).commit(text, expected_revision=None)
    stack = parse_stack_text(text, config, allow_empty=True)
    runtime = Supervisor(stack, None, work_dir=tmp_path / "runtime", allow_empty=True)
    owner = Controller(
        runtime, config, effective=lambda s: s, spec=stack.control, revision=document.revision
    )
    owner.tick(runtime)
    token_file = tmp_path / "operator.token"
    token_file.touch(mode=0o600)
    token_file.write_text(owner.token + "\n")

    # The engine loop is not running: apply queued changes as it would.
    stop = threading.Event()

    def drain() -> None:
        while not stop.wait(0.02):
            runtime._drain_commands()

    worker = threading.Thread(target=drain, daemon=True)
    server = ControlServer(owner)
    server.start()
    worker.start()
    try:
        yield Engine(owner, server, token_file)
    finally:
        stop.set()
        worker.join()
        server.stop()


@pytest.fixture
def engine(tmp_path, monkeypatch, media) -> Iterator[Engine]:
    yield from _serve(tmp_path, monkeypatch, V2)


@pytest.fixture
def running(tmp_path, monkeypatch, media) -> Iterator[Engine]:
    yield from _serve(tmp_path, monkeypatch, RUNNING)


@pytest.fixture
def v1_engine(tmp_path, monkeypatch) -> Iterator[Engine]:
    yield from _serve(tmp_path, monkeypatch, V1)


def _actions_run(engine: Engine, monkeypatch: pytest.MonkeyPatch) -> list[tuple]:
    """Let camera and scene actions through, recording them instead of touching ffmpeg."""
    calls: list[tuple] = []
    supervisor = engine.owner.supervisor
    monkeypatch.setattr(
        supervisor, "_clock_action", lambda name, action: calls.append((name, action)) or {}
    )
    monkeypatch.setattr(
        supervisor, "_camera_action", lambda key, action: calls.append((key, action)) or {}
    )
    supervisor.engine_state = "running"
    engine.owner.tick(supervisor)
    return calls


def _yaml(engine: Engine) -> str:
    assert engine.owner.config_path is not None
    return engine.owner.config_path.read_text()


# -- discovery ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    ("status", "versions"),
    [
        ({"api_version": 1, "api_versions": [1, 2]}, [1, 2]),
        ({"api_version": 1}, [1]),  # predates v2
        ({"api_version": 1, "api_versions": "1,2"}, []),
        ({"api_versions": [1, True, "2", 2]}, [1, 2]),
        (None, []),
    ],
)
def test_served_versions_reads_only_what_the_engine_reports(status, versions) -> None:
    assert served_versions(status) == versions


def test_connect_refuses_an_engine_that_serves_only_v1(monkeypatch) -> None:
    seen = []

    def request(_client, method, path, *args, **kwargs):
        seen.append((_client.base_url, method, path))
        return {"api_version": 1, "instance_id": "old"}

    monkeypatch.setattr(ControlClient, "request", request)
    with pytest.raises(ControlClientError) as failure:
        ControlClientV2.connect("http://127.0.0.1:9", token="t")
    assert failure.value.code == "unsupported_api"
    assert seen == [("http://127.0.0.1:9/api/v1", "GET", "status")]


def test_version_specific_clients_share_credentials_and_validate_endpoints() -> None:
    v1 = ControlClient("http://localhost:8080/api/v1/", token="t", timeout=3)
    v2 = v1.for_version(2)
    assert (v2.base_url, v2.api_version, v2.timeout) == ("http://localhost:8080/api/v2", 2, 3)
    assert v2._url("/api/v2/cameras/gate") == "http://localhost:8080/api/v2/cameras/gate"
    assert v1.for_version(1) is v1
    with pytest.raises(ValueError):
        ControlClient("http://localhost:8080/api/v3", token="t")
    with pytest.raises(ValueError):
        ControlClient("http://localhost:8080", token="t", api_version=3)


def test_query_flags_keep_zero_and_drop_only_none_and_false() -> None:
    assert (
        _path("logs", limit=0, since=None, level=False, follow=True) == "logs?limit=0&follow=true"
    )
    assert _path("cameras", dry_run=False, allow_disruption=None) == "cameras"


def test_waiting_backs_off_to_one_poll_a_second(monkeypatch) -> None:
    states = iter(["running"] * 8 + ["succeeded"])
    naps: list[float] = []
    monkeypatch.setattr(
        ControlClient, "request", lambda *a, **k: {"id": "op", "status": next(states)}
    )
    monkeypatch.setattr("vcam.control_client.time.sleep", naps.append)
    assert ControlClient("http://127.0.0.1:9", token="t").wait("op")["status"] == "succeeded"
    assert naps[0] == pytest.approx(0.2) and naps[-1] == pytest.approx(1.0)
    assert naps == sorted(naps)


def test_local_argument_checks_send_nothing(monkeypatch) -> None:
    monkeypatch.setattr(ControlClient, "request", lambda *a, **k: pytest.fail("sent a request"))
    client = ControlClientV2("http://127.0.0.1:9", token="t")
    with pytest.raises(ValueError):
        client.apply({"plan_id": "p"})  # no base_revision
    with pytest.raises(ValueError):
        client.probe("a.mp4", camera="gate", sensor="cam")
    with pytest.raises(ValueError):
        client.probe(camera="gate")


# -- the client ----------------------------------------------------------------------------


def test_client_creates_edits_and_removes_cameras_and_scenes(engine: Engine) -> None:
    client = engine.client()
    assert {"cameras", "scenes", "v2-writes"} <= client.capabilities
    assert client.config()["version"] == 2
    assert [c["id"] for c in client.cameras()] == ["gate", "door"]

    yard = {
        "id": "yard",
        "enabled": False,
        "sensors": [{"id": "cam", "source": "yard.mp4"}],
        "streams": [{"name": "main", "sensor": "cam"}],
    }
    before = _yaml(engine)
    plan = client.create_camera(yard, dry_run=True)
    assert {"id": "yard", "effect": "add"} in plan["cameras"] and not plan["disruptive"]
    assert _yaml(engine) == before  # a dry run changes nothing

    assert client.create_camera(yard)["status"] == "succeeded"
    assert client.camera("yard")["streams"][0]["path"] == "yard/main"
    client.patch_camera("yard", {"name": "Yard"})
    assert client.camera("yard")["name"] == "Yard"

    client.put_scene("entrance", {"cameras": ["gate", "door"]})
    assert client.scene("entrance")["cameras"] == ["gate", "door"]
    assert client.camera("gate")["scene"] == "entrance"
    client.delete_scene("entrance")
    assert client.scenes() == []

    client.delete_camera("yard")
    assert [c["id"] for c in client.cameras()] == ["gate", "door"]
    assert "yard" not in _yaml(engine)


def test_client_lists_assets_and_replaces_the_media_roots(engine: Engine, tmp_path: Path) -> None:
    client = engine.client()
    client.require("asset-roots")
    (tmp_path / "clips").mkdir()
    (tmp_path / "clips" / "lane.mp4").touch()
    assert client.assets() == {"roots": []}

    before = _yaml(engine)
    plan = client.put_asset_roots(["clips"], dry_run=True)
    assert not plan["disruptive"] and all(c["effect"] == "none" for c in plan["cameras"])
    assert _yaml(engine) == before

    assert client.put_asset_roots(["clips"])["status"] == "succeeded"
    assert client.assets() == {"roots": [{"root": "clips", "available": True, "readable": True}]}
    listed = client.assets("clips")
    assert [(e["name"], e["source"]) for e in listed["entries"]] == [("lane.mp4", "clips/lane.mp4")]
    (tmp_path / "clips" / "north").mkdir()
    (tmp_path / "clips" / "north" / "dawn.mp4").touch()
    client.require("asset-depth")
    assert [e["path"] for e in client.assets("clips")["entries"]] == ["lane.mp4", "north"]
    for bad in (True, -1, 100):
        with pytest.raises(ValueError):
            client.assets("clips", depth=bad)
    with pytest.raises(ValueError):
        client.assets(depth="all")
    for depth in (1, "all"):
        assert [e["path"] for e in client.assets("clips", depth=depth)["entries"]] == [
            "lane.mp4",
            "north",
            "north/dawn.mp4",
        ]
    with pytest.raises(ControlClientError) as failure:
        client.put_asset_roots(["clips", "clips/"])
    assert (failure.value.status, failure.value.code) == (422, "validation_failed")
    assert client.put_asset_roots([])["status"] == "succeeded"
    assert client.assets() == {"roots": []}


def test_client_and_cli_read_the_ingest_and_the_client_turns_it_on(engine: Engine) -> None:
    client = engine.client()
    client.require("ingest-feeds")
    assert client.ingest() == {"enabled": False, "feeds": []}
    off = engine.cli("ingest")
    assert off.exit_code == 0 and "The ingest is off" in off.output

    before = _yaml(engine)
    assert client.put_ingest(dry_run=True)["disruptive"]
    with pytest.raises(ControlClientError) as failure:
        client.put_ingest()
    assert (failure.value.status, failure.value.code) == (409, "disruption_required")
    assert _yaml(engine) == before
    turned_on = client.put_ingest(password="s3cret-pass", allow_disruption=True)
    assert turned_on["status"] == "succeeded"
    quiet = engine.cli("ingest")
    assert quiet.exit_code == 0 and "No feed is publishing" in quiet.output
    assert "rtsp://sim@127.0.0.1:8654/sim/<camera-id> with the ingest password" in quiet.output
    assert "s3cret-pass" not in quiet.output

    manifest = {
        "schema": "eais-sim-streams/1",
        "cameras": [
            {
                "id": "anpr-front",
                "ingest_url": "rtsp://sim-host.lan:8654/sim/anpr-front",
                "width": 1920,
                "height": 1080,
                "fps": 30,
            }
        ],
    }
    cameras = client.ingest_manifest(manifest)
    assert cameras[0]["sensors"] == [
        {"id": "cam", "source": "rtsp://127.0.0.1:8654/sim/anpr-front"}
    ]
    assert [c["id"] for c in client.cameras()] == ["gate", "door"]
    with pytest.raises(ControlClientError) as failure:
        client.ingest_manifest({"schema": "eais-sim-streams/1", "cameras": []})
    assert (failure.value.status, failure.value.code) == (422, "validation_failed")

    # What the ingest server would list once the simulator publishes.
    engine.owner._ingest_paths.sample = lambda target: {  # type: ignore[method-assign]
        "sim/anpr-front": {"ready": True, "tracks": ["H264"]}
    }
    engine.owner.tick(engine.owner.supervisor)
    feeds = client.ingest("10.0.0.5")["feeds"]
    assert [(f["id"], f["ready"], f["source"]) for f in feeds] == [
        ("anpr-front", True, "rtsp://127.0.0.1:8654/sim/anpr-front")
    ]
    listed = engine.cli("ingest")
    assert listed.exit_code == 0 and "anpr-front" in listed.output and "H264" in listed.output
    as_json = engine.cli("ingest", "--json", "--host", "10.0.0.5")
    assert json.loads(as_json.output)["feeds"] == feeds

    assert client.delete_ingest(allow_disruption=True)["status"] == "succeeded"
    assert client.ingest() == {"enabled": False, "feeds": []}


def _document(engine: Engine) -> dict[str, Any]:
    return yaml.safe_load(_yaml(engine))


def test_client_and_cli_save_an_input_and_make_a_camera_of_it(
    engine: Engine, monkeypatch: pytest.MonkeyPatch
) -> None:
    client = engine.client()
    client.require("network-inputs")
    assert client.inputs() == []
    empty = engine.cli("inputs", "list")
    assert empty.exit_code == 0 and "No input is saved" in empty.output

    monkeypatch.setenv("VCAM_INPUT_PASSWORD", "g@te pass")
    added = engine.cli(
        "inputs",
        "add",
        "north-gate",
        "rtsp://192.0.2.10/stream1",
        "--name",
        "North gate",
        "--username",
        "operator",
        "--rendition",
        "sub=rtsp://192.0.2.10/stream2",
    )
    assert added.exit_code == 0, added.output
    assert "g@te pass" not in added.output
    saved = client.input("north-gate")
    assert saved["auth"] == {"username": "operator"} and saved["in_use_by"] == []
    assert _document(engine)["inputs"][0]["auth"]["password"] == "g@te pass"
    bad = engine.cli("inputs", "add", "other", "rtsp://h/s", "--rendition", "sub")
    assert bad.exit_code == 2 and "NAME=URL" in bad.output

    # A camera of a saved input relays each of its renditions as a stream.
    made = engine.cli("camera", "add", "input://north-gate", "--name", "north", "--disabled")
    assert made.exit_code == 0, made.output
    north = client.camera("north")
    assert north["sensors"][0]["input"] == "north-gate"
    assert [(s["name"], s["source"]) for s in north["streams"]] == [
        ("main", None),
        ("sub", "input://north-gate/sub"),
    ]
    assert engine.cli("camera", "add", "input://missing", "--name", "x").exit_code != 0
    assert engine.cli("camera", "add", "input://north-gate/sub", "--name", "x").exit_code == 2

    listed = engine.cli("inputs", "list")
    assert listed.exit_code == 0 and "north-gate" in listed.output and "north/cam" in listed.output
    assert "g@te pass" not in listed.output
    as_json = engine.cli("inputs", "list", "--json")
    assert json.loads(as_json.output)["inputs"] == client.inputs()

    # Renaming restarts nothing; removing waits until no camera reads the input.
    assert client.patch_input("north-gate", {"name": "North"})["status"] == "succeeded"
    assert client.input("north-gate")["name"] == "North"
    refused = engine.cli("inputs", "remove", "north-gate")
    assert refused.exit_code != 0 and "input_in_use" in refused.output
    with pytest.raises(ControlClientError) as failure:
        client.delete_input("north-gate")
    assert (failure.value.status, failure.value.code) == (409, "input_in_use")
    client.delete_camera("north")
    read = client.input("north-gate")
    assert client.replace_input("north-gate", {**read, "renditions": []})["status"] == "succeeded"
    assert _document(engine)["inputs"][0]["auth"]["password"] == "g@te pass"
    removed = engine.cli("inputs", "remove", "north-gate")
    assert removed.exit_code == 0, removed.output
    assert client.inputs() == [] and "inputs" not in _document(engine)
    created = client.create_input({"id": "open", "url": "udp://239.0.0.1:5000"})
    assert created["status"] == "succeeded" and client.inputs()[0]["id"] == "open"


def test_client_and_cli_save_file_inputs(engine: Engine, tmp_path: Path) -> None:
    client = engine.client()
    client.require("file-inputs")
    assert client.create_input({"id": "gate-clip", "path": "gate.mp4"})["status"] == "succeeded"
    saved = client.input("gate-clip")
    assert (saved["kind"], saved["path"], saved["url"]) == ("file", "gate.mp4", None)
    assert saved["available"] and saved["size"] == 0
    # The camera that plays gate.mp4 names the file, and the input finds it.
    assert saved["in_use_by"] == [{"camera": "gate", "sensor": "cam"}]

    capture = str(tmp_path / "lane.pcapng")
    added = engine.cli("inputs", "add", "lane", "--path", capture, "--name", "Lane 1")
    assert added.exit_code == 0, added.output
    assert _document(engine)["inputs"][1] == {"id": "lane", "name": "Lane 1", "path": capture}
    lane = client.input("lane")
    assert (lane["kind"], lane["available"], lane["in_use_by"]) == ("capture", False, [])
    for bad in (
        ("inputs", "add", "x"),
        ("inputs", "add", "x", "rtsp://h/s", "--path", "a.mp4"),
        ("inputs", "add", "x", "--path", "a.mp4", "--username", "operator"),
        ("inputs", "add", "x", "--path", "a.mp4", "--rendition", "sub=rtsp://h/s"),
    ):
        assert engine.cli(*bad).exit_code == 2, bad
    refused = engine.cli("inputs", "add", "notes", "--path", "notes.txt")
    assert refused.exit_code != 0 and "validation_failed" in refused.output

    listed = engine.cli("inputs", "list")
    assert listed.exit_code == 0, listed.output
    assert "gate.mp4" in listed.output and "gate/cam" in listed.output
    assert "capture (missing)" in listed.output and "Lane 1" in listed.output
    as_json = engine.cli("inputs", "list", "--json")
    assert json.loads(as_json.output)["inputs"] == client.inputs()

    # A file is played by its path: a camera cannot name the input.
    by_reference = engine.cli("camera", "add", "input://gate-clip", "--name", "x")
    assert by_reference.exit_code == 2 and "is a file" in by_reference.output

    assert client.patch_input("gate-clip", {"name": "Gate"})["status"] == "succeeded"
    read = client.input("gate-clip")
    assert client.replace_input("gate-clip", {**read, "path": "door.mp4"})["status"] == "succeeded"
    assert client.input("gate-clip")["in_use_by"] == [{"camera": "door", "sensor": "cam"}]
    with pytest.raises(ControlClientError) as failure:
        client.delete_input("gate-clip")
    assert (failure.value.status, failure.value.code) == (409, "input_in_use")
    removed = engine.cli("inputs", "remove", "lane")
    assert removed.exit_code == 0, removed.output
    assert [item["id"] for item in client.inputs()] == ["gate-clip"]


def test_client_change_against_a_stale_revision_is_refused(engine: Engine) -> None:
    client = engine.client()
    stale = client.revision()
    client.patch_camera("gate", {"name": "Gate"})
    with pytest.raises(ControlClientError) as failure:
        client.patch_camera("door", {"name": "Door"}, revision=stale)
    assert (failure.value.status, failure.value.code) == (412, "revision_mismatch")
    assert "Door" not in _yaml(engine)


def test_reads_record_the_revision_a_change_can_be_made_against(engine: Engine) -> None:
    client = engine.client()
    assert client.seen_revision is None
    client.cameras()
    read = client.seen_revision
    assert read == client.revision()
    client.patch_camera("gate", {"name": "Gate"}, revision=read)
    client.camera("gate")
    assert client.seen_revision not in (None, read)


def test_client_can_return_before_an_operation_settles(engine: Engine) -> None:
    client = engine.client()
    op = client.patch_camera("gate", {"name": "Gate"}, wait=False)
    assert op["status"] in {"queued", "running", "succeeded"}
    assert client.wait(op["id"])["status"] == "succeeded"
    assert client.camera("gate")["name"] == "Gate"


def test_client_reports_the_plan_of_a_disruptive_change(running: Engine) -> None:
    client = running.client()
    before = _yaml(running)
    with pytest.raises(ControlClientError) as failure:
        client.put_scene("lane", {"cameras": ["front", "side"]})
    assert failure.value.code == "disruption_required"
    plan = failure.value.details["plan"]
    assert plan["disruptive"] and {"id": "lane", "effect": "form"} in plan["scenes"]
    assert _yaml(running) == before


def test_client_rejects_an_unknown_id_with_the_engine_error(engine: Engine) -> None:
    with pytest.raises(ControlClientError) as failure:
        engine.client().camera("nope")
    assert (failure.value.status, failure.value.code) == (404, "camera_not_found")
    with pytest.raises(ValueError):
        engine.client().camera("")


# -- the CLI ---------------------------------------------------------------------------------


def test_cli_status_says_it_changes_a_v2_config_through_v2(engine: Engine) -> None:
    result = engine.cli("status")
    assert result.exit_code == 0, result.stderr
    assert "v1, v2 (this CLI changes it through v2)" in result.stdout


def test_cli_manages_cameras_by_id_on_a_v2_config(engine: Engine) -> None:
    listed = engine.cli("camera", "list", "--json")
    assert listed.exit_code == 0, listed.stderr
    assert [c["id"] for c in json.loads(listed.stdout)["cameras"]] == ["gate", "door"]

    # By display name, as long as exactly one camera has it.
    shown = engine.cli("camera", "get", "North gate")
    assert shown.exit_code == 0 and json.loads(shown.stdout)["id"] == "gate"

    added = engine.cli("camera", "add", "yard.mp4", "--name", "yard", "--disabled")
    assert added.exit_code == 0, added.stderr
    assert "added yard to the running instance and its config" in added.stdout
    yard = engine.client().camera("yard")
    assert yard["sensors"][0]["source"] == "yard.mp4"  # sent as typed to a named endpoint
    assert [s["name"] for s in yard["streams"]] == ["main"]

    preview = engine.cli("camera", "edit", "yard", "--set", "name=Yard", "--dry-run")
    assert preview.exit_code == 0 and "dry run: nothing changed" in preview.stdout
    assert engine.client().camera("yard")["name"] == "yard"

    edited = engine.cli("camera", "edit", "yard", "--set", "name=Yard")
    assert edited.exit_code == 0 and "updated yard" in edited.stdout
    assert engine.client().camera("yard")["name"] == "Yard"

    removed = engine.cli("camera", "remove", "yard")
    assert removed.exit_code == 0 and "removed yard" in removed.stdout
    assert "yard" not in _yaml(engine)

    missing = engine.cli("camera", "get", "nope")
    assert missing.exit_code == 1 and "no camera with ID or name 'nope'" in missing.stderr


def test_cli_change_reads_the_config_once_and_writes_what_it_read(
    engine: Engine, monkeypatch
) -> None:
    sent: list[tuple[str, str]] = []
    real = ControlClient._open

    def counted(self, request, timeout):
        sent.append((request.get_method(), request.full_url.split("/api/", 1)[1]))
        return real(self, request, timeout)

    monkeypatch.setattr(ControlClient, "_open", counted)
    edited = engine.cli("camera", "edit", "gate", "--set", "name=Gate")
    assert edited.exit_code == 0, edited.stderr
    calls = [c for c in sent if not c[1].startswith("v2/operations/")]
    assert calls == [
        ("GET", "v1/status"),
        ("GET", "v2/status"),
        ("GET", "v2/config"),
        ("GET", "v2/cameras"),
        ("PATCH", "v2/cameras/gate"),
    ]


def test_cli_change_fails_when_the_config_changes_after_it_was_read(
    engine: Engine, monkeypatch
) -> None:
    other = engine.client()
    real = ControlClientV2.cameras

    def then_someone_edits(self):
        cameras = real(self)
        if self is not other:
            other.patch_camera("door", {"name": "Door"})
        return cameras

    monkeypatch.setattr(ControlClientV2, "cameras", then_someone_edits)
    refused = engine.cli("camera", "edit", "gate", "--set", "name=Gate")
    assert refused.exit_code == 2 and "run it again" in refused.stderr
    assert "Gate" not in _yaml(engine) and "Door" in _yaml(engine)


def test_cli_scene_commands_form_list_and_dissolve(engine: Engine) -> None:
    formed = engine.cli("scene", "set", "entrance", "--camera", "gate", "--camera", "door")
    assert formed.exit_code == 0, formed.stderr
    listed = engine.cli("scene", "list", "--json")
    assert json.loads(listed.stdout)["scenes"][0]["cameras"] == ["gate", "door"]
    table = engine.cli("scene", "list")
    assert "entrance" in table.stdout and "gate, door" in table.stdout

    removed = engine.cli("scene", "remove", "entrance")
    assert removed.exit_code == 0 and engine.client().scenes() == []
    assert engine.cli("scene", "set", "empty").exit_code == 2


def test_cli_refuses_an_unacknowledged_disruption_and_shows_the_plan(running: Engine) -> None:
    before = _yaml(running)
    refused = running.cli("scene", "set", "lane", "--camera", "front", "--camera", "side")
    assert refused.exit_code == 2 and not refused.stdout
    assert "form     scene lane" in refused.stderr
    assert "--allow-disruption" in refused.stderr
    assert _yaml(running) == before


def test_cli_plans_a_v2_document_through_v2(engine: Engine, tmp_path: Path) -> None:
    proposed = tmp_path / "proposed.yaml"
    proposed.write_text(V2.replace("name: North gate", "name: Gate"))
    planned = engine.cli("config", "plan", str(proposed))
    assert planned.exit_code == 0, planned.stderr
    assert "update   camera gate" in planned.stdout

    shown = engine.cli("config", "show")
    assert shown.exit_code == 0 and "id: gate" in shown.stdout


def test_cli_keeps_v1_on_a_v1_config(v1_engine: Engine) -> None:
    listed = v1_engine.cli("camera", "list", "--json")
    assert listed.exit_code == 0, listed.stderr
    assert json.loads(listed.stdout)["cameras"][0]["name"] == "lobby"
    assert "v1, v2" in v1_engine.cli("status").stdout
    assert "through v2" not in v1_engine.cli("status").stdout

    scenes = v1_engine.cli("scene", "list")
    assert scenes.exit_code == 2 and "needs a version 2 config" in scenes.stderr
    preview = v1_engine.cli("camera", "edit", "lobby", "--set", "loop=false", "--dry-run")
    assert preview.exit_code == 2 and "--dry-run needs a version 2 config" in preview.stderr


# -- transport: timeouts, failures, idempotency ----------------------------------------------


def test_writes_wait_longer_than_reads_and_a_lost_answer_is_not_unreachable(monkeypatch) -> None:
    timeouts: dict[str, float] = {}

    def no_answer(self, request, timeout):
        timeouts[request.get_method()] = timeout
        raise URLError(TimeoutError("timed out"))

    monkeypatch.setattr(ControlClient, "_open", ControlClient._open)
    monkeypatch.setattr(ControlClient, "_opener", None, raising=False)
    client = ControlClient("http://127.0.0.1:9", token="t")
    monkeypatch.setattr(
        client._opener, "open", lambda request, timeout: no_answer(None, request, timeout)
    )
    with pytest.raises(ControlClientError) as read:
        client.request("GET", "status")
    with pytest.raises(ControlClientError) as write:
        client.request("PATCH", "cameras/gate", {"name": "x"})
    assert timeouts == {"GET": 5, "PATCH": 60}
    assert read.value.code == "unavailable"
    assert write.value.code == "outcome_unknown" and "check before retrying" in str(write.value)


def test_a_failed_operation_is_told_apart_from_a_refused_request(monkeypatch) -> None:
    failed = {
        "id": "op1",
        "status": "failed",
        "error": {"code": "admission_failed", "message": "no", "details": {"x": 1}},
        "config_persisted": True,
        "applied": False,
    }
    monkeypatch.setattr(ControlClient, "request", lambda *a, **k: failed)
    with pytest.raises(OperationFailed) as failure:
        ControlClient("http://127.0.0.1:9", token="t").wait("op1")
    assert failure.value.code == "admission_failed" and failure.value.status is None
    assert failure.value.details == {
        "x": 1,
        "id": "op1",
        "config_persisted": True,
        "applied": False,
    }


def test_changes_send_an_idempotency_key_and_dry_runs_do_not(monkeypatch) -> None:
    sent: list[tuple[str, str | None]] = []

    def request(self, method, path, payload=None, **kw):
        sent.append((path, kw.get("idempotency_key")))
        return {"revision": "r"} if path == "config" else {"plan_id": "p"}

    monkeypatch.setattr(ControlClient, "request", request)
    client = ControlClientV2("http://127.0.0.1:9", token="t")
    client.patch_camera("gate", {}, revision="r", wait=False)
    client.patch_camera("gate", {}, revision="r", dry_run=True)
    client.patch_camera("gate", {}, revision="r", wait=False, idempotency_key="mine")
    client.camera_action("gate", "restart", wait=False, idempotency_key="act")
    keys = [key for path, key in sent]
    assert keys[0] and len(keys[0]) == 32 and keys[1] is None
    assert keys[2:] == ["mine", "act"]


def test_resending_a_change_with_its_key_does_not_repeat_it(running: Engine, monkeypatch) -> None:
    calls = _actions_run(running, monkeypatch)
    client = running.client()
    first = client.camera_action("front", "restart", idempotency_key="retry-1")
    again = client.camera_action("front", "restart", idempotency_key="retry-1")
    assert first["id"] == again["id"] and len(calls) == 1
    with pytest.raises(ControlClientError) as reused:
        client.camera_action("side", "restart", idempotency_key="retry-1")
    assert reused.value.code == "idempotency_key_reused"


# -- revisions -------------------------------------------------------------------------------


def test_changes_chain_on_the_revision_each_one_produced(engine: Engine) -> None:
    client = engine.client()
    client.cameras()
    client.patch_camera("gate", {"name": "Gate"}, revision=client.seen_revision)
    client.patch_camera("door", {"name": "Door"}, revision=client.seen_revision)
    assert client.seen_revision == client.revision()
    assert "name: Gate" in _yaml(engine) and "name: Door" in _yaml(engine)


def test_an_implicit_revision_read_is_not_recorded_as_seen(engine: Engine) -> None:
    client = engine.client()
    client.cameras()
    read = client.seen_revision
    other = engine.client()
    other.patch_camera("door", {"name": "Door"})
    op = client.patch_camera("gate", {"name": "Gate"}, wait=False)  # last writer wins
    assert client.seen_revision == read  # not the revision read just before writing
    client.wait(op["id"])
    assert client.seen_revision == client.revision()


# -- the rest of the client against a real engine ------------------------------------------


def test_client_replaces_acts_on_and_lists_everything(running: Engine, monkeypatch) -> None:
    client = running.client()
    front = client.camera("front")
    replaced = {
        "id": "front",
        "name": "Front",
        "sensors": [{"id": "cam", "source": front["sensors"][0]["source"]}],
        "streams": [{"name": "main", "sensor": "cam"}],
    }
    assert client.replace_camera("front", replaced)["status"] == "succeeded"
    assert client.camera("front")["name"] == "Front"

    urls = client.urls("cams.example")
    assert {u["url"] for u in urls} >= {f"rtsp://cams.example:{front['port']}/front/main"}
    assert client.replays() == []
    assert client.health()["engine"]
    assert {"records", "cursor"} <= client.logs(limit=5).keys()

    calls = _actions_run(running, monkeypatch)
    assert client.camera_action("front", "stop")["status"] == "succeeded"
    assert client.camera_action("front", "start")["status"] == "succeeded"
    op = client.camera_action("side", "restart", wait=False)
    assert client.operation(op["id"])["id"] == op["id"]
    client.wait(op["id"])
    assert [action for _, action in calls] == ["stop", "start", "restart"]


def test_disruptive_scene_changes_need_and_accept_acknowledgement(
    running: Engine, monkeypatch
) -> None:
    client = running.client()
    client.require("scene-actions")
    with pytest.raises(ControlClientError) as refused:
        client.put_scene("lane", {"cameras": ["front", "side"]})
    plan = refused.value.details["plan"]

    # Applying the refused plan still needs the acknowledgement...
    with pytest.raises(ControlClientError) as again:
        client.apply(plan)
    assert again.value.code == "disruption_not_acknowledged"
    # ...and works with it.
    assert client.apply(plan, allow_disruption=True)["status"] == "succeeded"
    assert client.scene("lane")["cameras"] == ["front", "side"]

    client.delete_scene("lane", allow_disruption=True)
    client.put_scene("lane", {"cameras": ["front", "side"]}, allow_disruption=True)
    assert [s["id"] for s in client.scenes()] == ["lane"]

    calls = _actions_run(running, monkeypatch)
    assert client.scene_action("lane", "restart")["status"] == "succeeded"
    assert calls == [("lane", "restart")]


def test_a_planned_document_applies_through_v2(engine: Engine) -> None:
    client = engine.client()
    plan = client.plan(V2.replace("name: North gate", "name: Gate"))
    assert {"id": "gate", "effect": "update"} in [
        {k: c[k] for k in ("id", "effect")} for c in plan["cameras"]
    ]
    assert client.apply(plan)["status"] == "succeeded"
    assert client.camera("gate")["name"] == "Gate"
    with pytest.raises(ValueError):
        client.plan(None, revision="r")


def test_missing_pyav_is_reported_as_missing_not_as_bad_media(running: Engine, monkeypatch) -> None:
    monkeypatch.setitem(sys.modules, "av", None)  # `import av` now fails
    monkeypatch.setattr("vcam.synchronized.admit_source", lambda path: media_backend())
    with pytest.raises(ControlClientError) as failure:
        running.client().put_scene("lane", {"cameras": ["front", "side"]}, allow_disruption=True)
    assert (failure.value.status, failure.value.code) == (501, "capability_unavailable")
    assert "vcam[sync]" in str(failure.value)


def test_status_must_answer_as_v2(monkeypatch) -> None:
    monkeypatch.setattr(ControlClient, "request", lambda *a, **k: {"api_version": 1})
    with pytest.raises(ControlClientError) as failure:
        ControlClientV2("http://127.0.0.1:9", token="t").status()
    assert failure.value.code == "invalid_response"


# -- more of the CLI -------------------------------------------------------------------------


def test_cli_status_counts_v2_cameras_not_streams(running: Engine) -> None:
    client = running.client()
    client.patch_camera(
        "front",
        {"streams": [{"name": "main", "sensor": "cam"}, {"name": "copy", "sensor": "cam"}]},
    )
    shown = running.cli("status")
    assert shown.exit_code == 0, shown.stderr
    # Three streams, two cameras: the engine's own count would say 3 declared.
    assert running.owner.status()["counts"]["cameras"] == 3
    assert "0 running of 2 enabled (2 declared), 0 streams running" in shown.stdout


def test_cli_status_counts_a_camera_running_from_its_state(running: Engine, monkeypatch) -> None:
    real = ControlClientV2.cameras

    def front_runs(self):
        cameras = real(self)
        cameras[0]["state"] = {**cameras[0]["state"], "status": "running"}
        return cameras

    monkeypatch.setattr(ControlClientV2, "cameras", front_runs)
    shown = running.cli("status")
    assert "1 running of 2 enabled (2 declared)" in shown.stdout, shown.stdout


def test_cli_keeps_working_when_the_config_file_is_broken(engine: Engine) -> None:
    assert engine.owner.config_path is not None
    engine.owner.config_path.write_text("cameras: [unclosed\n")
    listed = engine.cli("camera", "list")
    assert listed.exit_code == 0, listed.stderr
    assert "cannot read the config through v2" in listed.stderr
    assert engine.cli("status").exit_code == 0


def test_cli_v2_toggles_actions_and_scene_commands(running: Engine, monkeypatch) -> None:
    def ok(args: tuple[str, ...], said: str) -> None:
        result = running.cli(*args)
        assert result.exit_code == 0, (args, result.stderr)
        assert said in result.stdout, (args, result.stdout)

    ok(("camera", "disable", "side"), "disable side")
    assert running.client().camera("side")["enabled"] is False
    ok(("camera", "enable", "side"), "enable side")
    ok(("scene", "set", "lane", "--camera", "front", "--camera", "side", "--yes"), "lane")

    calls = _actions_run(running, monkeypatch)
    ok(("camera", "restart", "front"), "restart front")
    ok(("camera", "stop", "front"), "stop front")
    ok(("camera", "start", "front"), "start front")
    ok(("scene", "restart", "lane"), "restart scene lane")
    assert [action for _, action in calls] == ["restart", "stop", "start", "restart"]
    shown = running.cli("scene", "get", "lane")
    assert json.loads(shown.stdout)["cameras"] == ["front", "side"]
    assert running.cli("camera", "start", "front", "--dry-run").exit_code == 2


def test_cli_refuses_scene_replays_an_older_engine_cannot_run(
    engine: Engine, monkeypatch: pytest.MonkeyPatch
) -> None:
    from vcam import control_api

    older = [c for c in control_api.CAPABILITIES if c != "replay-scenes"]
    monkeypatch.setattr(control_api, "CAPABILITIES", older)
    refused = engine.cli("scene", "set", "lane", "--camera", "gate", "--replay", "cap")
    assert refused.exit_code == 2 and "replay-scenes" in refused.stderr


def test_cli_applies_and_reloads_a_v2_config(engine: Engine, tmp_path: Path) -> None:
    proposed = tmp_path / "proposed.yaml"
    proposed.write_text(V2.replace("name: North gate", "name: Gate"))
    applied = engine.cli("config", "apply", str(proposed))
    assert applied.exit_code == 0, applied.stderr
    assert engine.client().camera("gate")["name"] == "Gate"

    assert engine.owner.config_path is not None
    engine.owner.config_path.write_text(_yaml(engine).replace("id: door", "id: back"))
    preview = engine.cli("config", "reload")
    assert preview.exit_code == 0 and "camera back" in preview.stdout
    reloaded = engine.cli("config", "reload", "--apply")
    assert reloaded.exit_code == 0, reloaded.stderr
    assert [c["id"] for c in engine.client().cameras()] == ["gate", "back"]


def test_cli_names_resolve_by_id_first_and_refuse_ambiguity(engine: Engine) -> None:
    client = engine.client()
    client.patch_camera("door", {"name": "gate"})  # a name equal to another camera's ID
    assert json.loads(engine.cli("camera", "get", "gate").stdout)["id"] == "gate"
    client.patch_camera("gate", {"name": "Twin"})
    client.patch_camera("door", {"name": "Twin"})
    ambiguous = engine.cli("camera", "get", "Twin")
    assert ambiguous.exit_code == 1 and "pass the camera ID" in ambiguous.stderr


def test_cli_refuses_a_v2_endpoint_that_is_another_instance(engine: Engine, monkeypatch) -> None:
    real = ControlClientV2.status

    def impostor(self):
        return {**real(self), "instance_id": "someone-else"}

    monkeypatch.setattr(ControlClientV2, "status", impostor)
    refused = engine.cli("camera", "list")
    assert refused.exit_code == 1 and "another instance" in refused.stderr


def test_resending_a_camera_change_with_its_key_returns_the_first_operation(
    engine: Engine,
) -> None:
    client = engine.client()
    first = client.patch_camera("gate", {"name": "Gate"}, idempotency_key="edit-1")
    # The answer was "lost"; the retry reads a newer revision but is the same change.
    again = client.patch_camera("gate", {"name": "Gate"}, idempotency_key="edit-1")
    assert again["id"] == first["id"]
    assert _yaml(engine).count("name: Gate") == 1


def test_client_and_cli_find_describe_and_save_an_onvif_camera(
    engine: Engine, monkeypatch: pytest.MonkeyPatch
) -> None:
    from onvif_fake import FakeCamera
    from vcam import discovery

    camera = FakeCamera().start()
    try:
        client = engine.client()
        client.require("onvif-discovery")
        found = discovery.Found("cam-1", "AXIS P1375", "P1375", "127.0.0.1", camera.service)
        monkeypatch.setattr(discovery, "scan", lambda timeout, address: [found])
        assert client.scan_inputs(address="127.0.0.1") == [
            {**found.as_dict(), "input": None, "inputs": []}
        ]
        scanned = engine.cli("inputs", "scan")
        assert scanned.exit_code == 0 and "AXIS P1375" in scanned.output, scanned.output
        assert json.loads(engine.cli("inputs", "scan", "--json").output)["devices"][0]["uuid"] == (
            "cam-1"
        )

        described = client.describe_input(
            camera.service, username="admin", password=camera.password, uuid="cam-1"
        )
        assert described["input"]["onvif"] == {"service": camera.service, "uuid": "cam-1"}
        with pytest.raises(ValueError):
            client.describe_input()

        monkeypatch.setenv("VCAM_INPUT_PASSWORD", camera.password)
        saved = engine.cli(
            "inputs", "describe", camera.service, "--username", "admin", "--save", "north-gate"
        )
        assert saved.exit_code == 0, saved.output
        assert "2560x1440" in saved.output and camera.password not in saved.output
        stored = client.input("north-gate")
        assert stored["url"] == described["input"]["url"]
        assert [r["name"] for r in stored["renditions"]] == ["main", "sub"]
        assert stored["auth"] == {"username": "admin"} and stored["name"] == "AXIS P1375"
        assert _document(engine)["inputs"][0]["auth"]["password"] == camera.password

        again = engine.cli("inputs", "describe", "--input", "north-gate", "--json")
        assert again.exit_code == 0, again.output
        assert json.loads(again.output)["input"]["id"] == "north-gate"
        assert engine.cli("inputs", "describe").exit_code == 2
        refused = engine.cli("inputs", "describe", camera.service)
        assert refused.exit_code != 0 and "onvif_unauthorized" in refused.output
    finally:
        camera.stop()
