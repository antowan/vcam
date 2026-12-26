"""Network faults from a version 2 file and the API: the copy beside each stream (#162)."""

from __future__ import annotations

import json
import socket
import threading
import time
from pathlib import Path
from typing import Any

import pytest
from pydantic import ValidationError

from captures import rtp_series, write_udp_capture
from test_rtsp_replay import RtspClient
from vcam.capture_host import (
    CaptureHost,
    LinkFault,
    NetworkCopy,
    copy_route,
    relay_program,
    served_copies,
)
from vcam.capture_server import spec_hash, write_json
from vcam.commands import LinkCommand, StepResult
from vcam.config import ConfigError, parse_stack_text
from vcam.control_v2 import CAPABILITIES, V2Views, camera_document, impact
from vcam.model_v2 import StackV2, to_v1
from vcam.models import CameraStack, ServerSpec
from vcam.netfaults import NetworkFaults, OutageMode, Refusal
from vcam.reconcile import plan_changes
from vcam.refusals import RefuseCommand
from vcam.supervisor import ManagedProcess, Supervisor


def stack(*cameras: dict[str, Any], **extra: Any) -> StackV2:
    return StackV2.model_validate({"version": 2, "cameras": list(cameras), **extra})


def file_camera(network: dict[str, Any] | None = None, **camera: Any) -> dict[str, Any]:
    stream: dict[str, Any] = {"name": "main", "sensor": "cam"}
    if network is not None:
        stream["network"] = network
    return {
        "id": "gate",
        "sensors": [{"id": "cam", "source": "/media/gate.mp4"}],
        "streams": [stream],
        **camera,
    }


def capture_camera(network: dict[str, Any] | None = None) -> dict[str, Any]:
    stream: dict[str, Any] = {"name": "main", "sensor": "cam"}
    if network is not None:
        stream["network"] = network
    return {
        "id": "lobby",
        "sensors": [{"id": "cam", "source": "/media/lobby.pcap"}],
        "streams": [stream],
    }


# -- the block -----------------------------------------------------------------


@pytest.mark.parametrize(
    "network",
    [
        {"loss": 101},
        {"loss": -1},
        {"delay_ms": 10_001},
        {"queue_ms": 20_000},
        {"loss_burst": 0.5},
        {"reorder_gap": 0},
        {"duplicate": 200},
        {"delay_ms": 10, "jitter_ms": 20},
        {"rate": "fast"},
        {"outage": {"mode": "blink", "interval": 1, "duration": 1}},
        {"outage": {"mode": "stall", "interval": 0, "duration": 1}},
        {"path": "not a path"},
        {"drop": 3},
    ],
)
def test_out_of_range_faults_are_refused(network: dict[str, Any]) -> None:
    with pytest.raises(ValidationError):
        stack(file_camera(network))


def test_every_fault_is_optional_and_an_empty_block_is_a_copy() -> None:
    doc = stack(file_camera({}))
    network = doc.cameras[0].streams[0].network
    assert network is not None
    assert network.faults.model_dump(exclude_defaults=True) == {}
    assert doc.has_network


def test_the_copy_is_served_at_the_streams_path_or_beside_an_exact_stream() -> None:
    doc = stack(file_camera({"loss": 2}), capture_camera({"delay_ms": 80}))
    gate, lobby = doc.cameras
    assert doc.network_path(gate, gate.streams[0]) == "gate/main"
    assert doc.network_path(lobby, lobby.streams[0]) == "lobby/main-net"
    moved = stack(file_camera({"path": "gate/faulty"}))
    assert moved.network_path(moved.cameras[0], moved.cameras[0].streams[0]) == "gate/faulty"


def test_a_copy_cannot_take_a_path_already_served_on_the_capture_port() -> None:
    with pytest.raises(ValidationError, match="network copy"):
        stack(file_camera({"path": "lobby/main"}), capture_camera())
    with pytest.raises(ValidationError, match="network copy"):
        stack(capture_camera({"path": "lobby/main"}))


def test_the_capture_port_of_a_copy_is_checked_without_capture_cameras() -> None:
    with pytest.raises(ValidationError, match=r"captures\.port 8554"):
        stack(file_camera({"path": "gate/net"}), captures={"port": 8554})
    # Without a copy, no capture server is needed: the port is not checked.
    stack(file_camera(), captures={"port": 8554})


def test_a_version_1_file_that_sets_network_points_to_version_2() -> None:
    text = "cameras:\n  - name: gate\n    source: /media/gate.mp4\n    network: {loss: 2}\n"
    with pytest.raises(ConfigError, match=r"version 2.*vcam config migrate"):
        parse_stack_text(text, Path("cameras.yaml"))
    with pytest.raises(ConfigError, match="version 2"):
        parse_stack_text(
            "cameras: [{name: gate, source: /media/gate.mp4}]\nnetwork_copies: [{}]\n",
            Path("cameras.yaml"),
        )


def test_the_schema_describes_the_block() -> None:
    schema = json.dumps(StackV2.model_json_schema())
    assert "StreamNetwork" in schema
    for field in ("loss_burst", "reorder_gap", "queue_ms", "outage", "seed"):
        assert field in schema


def test_the_capability_is_listed() -> None:
    assert "network-faults" in CAPABILITIES


# -- what the engine serves ----------------------------------------------------


def test_a_stream_of_mediamtx_is_copied_by_a_relay_with_its_readers_credentials() -> None:
    auth = {"username": "u", "password": "p"}
    doc = stack(file_camera({"loss": 2, "rate": "2M"}, port=8555, auth=auth))
    target = to_v1(doc)
    (copy,) = target.network_copies
    assert copy.name == "gate/main@network"
    assert (copy.port, copy.path) == (8600, "gate/main")
    assert (copy.upstream, copy.upstream_port) == ("gate/main", 8555)
    assert copy.program is None
    assert copy.faults.rate == 2_000_000
    assert copy.udp_ports == "8700-8799"
    assert target.copy_url(copy) == "rtsp://u:p@127.0.0.1:8600/gate/main"
    auth_spec = target.copy_auth(copy)
    route = copy_route(copy, auth_spec)
    relay = relay_program(copy, route, target.copy_upstream(copy), auth_spec)
    assert relay == {
        "name": "gate/main@network",
        "relay": {"url": "rtsp://127.0.0.1:8555/gate/main", "username": "u", "password": "p"},
        "routes": [
            {
                "path": "gate/main",
                "username": "u",
                "password": "p",
                "network": {"loss": 2.0, "rate": 2_000_000},
            }
        ],
    }


def test_an_exact_stream_is_copied_in_process_by_its_capture_program() -> None:
    target = to_v1(stack(capture_camera({"delay_ms": 80})))
    (copy,) = target.network_copies
    assert (copy.program, copy.upstream, copy.path) == ("lobby/cam", None, "lobby/main-net")
    assert copy_route(copy, None) == {"path": "lobby/main-net", "network": {"delay_ms": 80.0}}


def test_a_disabled_camera_serves_no_copy() -> None:
    target = to_v1(stack(file_camera({}, enabled=False)))
    assert target.network_copies[0].enabled is False
    assert target.enabled_copies == []


# -- plans ---------------------------------------------------------------------


def test_a_plan_that_adds_a_copy_disrupts_nothing() -> None:
    before, after = stack(file_camera()), stack(file_camera({"loss": 5}))
    plan = plan_changes(to_v1(before), to_v1(after))
    assert plan.copies_added == ("gate/main@network",)
    assert not (plan.added or plan.updated or plan.removed or plan.restarted)
    assert not plan.disruptive and not plan.empty
    assert plan.to_dict()["network"] == {
        "added": ["gate/main@network"],
        "removed": [],
        "updated": [],
    }
    footprint = impact(before, after, plan, ports=(8554, 8554))
    assert footprint["disruptive"] is False
    assert footprint["cameras"] == [{"id": "gate", "effect": "update"}]
    assert footprint["network"] == [{"camera": "gate", "stream": "main", "effect": "add"}]


def test_a_plan_that_changes_or_removes_faults_disrupts_nothing() -> None:
    first = stack(capture_camera({"loss": 5}))
    second = stack(capture_camera({"loss": 10}))
    plan = plan_changes(to_v1(first), to_v1(second))
    assert plan.copies_updated == ("lobby/main@network",)
    assert not (plan.replays_updated or plan.replays_restarted or plan.disruptive)
    footprint = impact(first, second, plan, ports=(8554, 8554))
    assert footprint["network"] == [{"camera": "lobby", "stream": "main", "effect": "update"}]
    third = stack(capture_camera())
    plan = plan_changes(to_v1(second), to_v1(third))
    assert plan.copies_removed == ("lobby/main@network",)
    assert not (plan.replays_updated or plan.disruptive)


# -- the API's view ------------------------------------------------------------


def test_urls_list_each_copy_as_its_own_row() -> None:
    doc = stack(file_camera({"loss": 2}), capture_camera({}))
    views = V2Views(doc, to_v1(doc), {"engine": "running"}, host="cams.local")
    rows = views.urls(include_disabled=False)
    network = [row for row in rows if row["kind"] == "network"]
    assert network == [
        {
            "camera": "gate",
            "stream": "main",
            "kind": "network",
            "url": "rtsp://cams.local:8600/gate/main",
        },
        {
            "camera": "lobby",
            "stream": "main",
            "kind": "network",
            "url": "rtsp://cams.local:8600/lobby/main-net",
        },
    ]
    assert [row["kind"] for row in rows if row.get("camera") == "gate"] == ["camera", "network"]


def test_the_stream_reports_its_copy_and_each_readers_counters() -> None:
    doc = stack(file_camera({"loss": 2}))
    reader = {
        "peer": "10.0.0.9:5555",
        "sent": 90,
        "dropped": 10,
        "lost": 8,
        "queue_drops": 2,
        "outage_drops": 0,
        "duplicated": 1,
        "reordered": 3,
        "queued": 4,
        "outage": "stalled",
    }
    snapshot = {
        "engine": "running",
        "cameras": [{"port": 8554, "name": "gate/main", "state": "running"}],
        "network_copies": {
            "gate/main@network": {
                "state": "running",
                "readers": 1,
                "connections": [reader],
                "clients": [{"address": "10.0.0.9", "connected": 1}],
                "upstream": "reading",
            }
        },
    }
    camera = V2Views(doc, to_v1(doc), snapshot, host="cams.local").camera(doc.cameras[0])
    assert camera["streams"][0]["network"] == {"loss": 2.0}
    (state,) = camera["state"]["streams"]
    assert state["status"] == "running"
    assert state["network"] == {
        "status": "running",
        "url": "rtsp://cams.local:8600/gate/main",
        "readers": 1,
        "connections": [reader],
        "clients": [{"address": "10.0.0.9", "connected": 1}],
        "upstream": "reading",
        "last_error": None,
        "refusing": None,
    }
    plain = stack(file_camera())
    camera = V2Views(plain, to_v1(plain), snapshot).camera(plain.cameras[0])
    assert camera["streams"][0]["network"] is None
    assert camera["state"]["streams"][0]["network"] is None


def test_a_stream_sent_back_as_read_keeps_its_faults_compact() -> None:
    values = {
        "sensors": [{"id": "cam", "source": "/media/gate.mp4"}],
        "streams": [
            {
                "name": "main",
                "sensor": "cam",
                "port": 8554,
                "exact": False,
                "network": {"loss": 2, "seed": None, "outage": None},
            }
        ],
    }
    document = camera_document(values, "gate", None, 8554)
    assert document["streams"][0]["network"] == {"loss": 2}
    StackV2.model_validate({"version": 2, "cameras": [document]})


# -- the capture server's side -------------------------------------------------


def _host(tmp_path: Path) -> CaptureHost:
    process = ManagedProcess(name="capture server", kind="server", command=["true"])
    return CaptureHost(
        port=8600,
        process=process,
        programs_file=tmp_path / "programs.json",
        status_file=tmp_path / "status.json",
    )


def test_copies_join_their_program_and_relays_stand_alone(tmp_path: Path) -> None:
    host = _host(tmp_path)
    program = {"name": "lobby/cam", "source": "/m.pcap", "routes": [{"path": "lobby/main"}]}
    host.programs["lobby/cam"] = program
    copy = NetworkCopy(route={"path": "lobby/main-net", "network": {}}, program="lobby/cam")
    relay = {"name": "gate/main@network", "relay": {"url": "rtsp://x/y"}, "routes": []}
    assert host.set_copies(
        {
            "lobby/main@network": copy,
            "gate/main@network": NetworkCopy(route={"path": "gate/main"}, relay=relay),
        }
    )
    assert not host.set_copies(dict(host.copies)), "the same copies write nothing"
    written = json.loads(host.programs_file.read_text())["programs"]
    assert written == [
        {**program, "routes": [{"path": "lobby/main"}, {"path": "lobby/main-net", "network": {}}]},
        relay,
    ]
    assert host.spec("lobby/cam") == written[0]
    assert host.spec("gate/main@network") == relay
    host.process.process = None
    assert host.serves
    host.set_copies({})
    assert json.loads(host.programs_file.read_text())["programs"] == [program]


def test_a_copy_reports_its_readers_and_what_its_faults_did(tmp_path: Path) -> None:
    host = _host(tmp_path)
    program = {"name": "lobby/cam", "source": "/m.pcap", "routes": [{"path": "lobby/main"}]}
    host.programs["lobby/cam"] = program
    route = {"path": "lobby/main-net", "network": {"loss": 2}}
    host.copies = {"lobby/main@network": NetworkCopy(route=route, program="lobby/cam")}
    measures = {
        "transport": "udp",
        "connected_at": 1.5,
        "packets": 6,
        "bytes": 600,
        "report": {"at": 2.5, "lost": 5, "loss": 1.0, "jitter_ms": 0.2},
    }
    client = {"address": "10.0.0.9", "connected": 1, "disconnections": 0}
    entry = {
        "path": "lobby/main-net",
        "peer": "10.0.0.9:5555",
        **measures,
        "queued": 2,
        "outage": "stall",
        "received": 10,
        "sent": 6,
        "lost": 2,
        "queue_drops": 1,
        "outage_drops": 1,
        "slow_drops": 3,
        "duplicated": 0,
        "reordered": 1,
    }
    spec = host.spec("lobby/cam")
    assert spec is not None
    write_json(
        host.status_file,
        {
            "pid": 4242,
            "programs": {
                "lobby/cam": {
                    "status": "running",
                    "spec": spec_hash(spec),
                    "readers": 3,
                    "paths": {"lobby/main": 2, "lobby/main-net": 1},
                    "network": [entry, {**entry, "path": "other"}],
                }
            },
            "clients": {"lobby/main": [], "lobby/main-net": [client]},
        },
    )

    class Running:
        pid = 4242

        def poll(self) -> None:
            return None

    host.process.process = Running()  # type: ignore[assignment]
    assert host.copy_report("lobby/main@network") == {
        "state": "running",
        "readers": 1,
        "connections": [
            {
                "peer": "10.0.0.9:5555",
                **measures,
                "sent": 6,
                "dropped": 7,
                "lost": 2,
                "queue_drops": 1,
                "outage_drops": 1,
                "slow_drops": 3,
                "duplicated": 0,
                "reordered": 1,
                "queued": 2,
                "outage": "stalled",
            }
        ],
        "clients": [client],
    }
    assert host.copy_report("missing") == {"state": "stopped"}
    clients = {"lobby/main-net": [client]}
    for reported, expected in (
        ({"status": "failed", "error": "no"}, {"state": "failed", "last_error": "no"}),
        ({"spec": "an older one"}, {"state": "starting"}),
    ):
        entry = {"spec": spec_hash(spec), **reported}
        write_json(
            host.status_file, {"pid": 4242, "programs": {"lobby/cam": entry}, "clients": clients}
        )
        assert host.copy_report("lobby/main@network") == {**expected, "clients": [client]}
    host.programs.clear()
    assert host.copy_report("lobby/main@network") == {"state": "stopped", "clients": [client]}


def test_the_supervisor_serves_copies_and_changes_them_in_place(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A copy added, changed and removed through the capture server, readers kept."""
    capture = tmp_path / "cam.pcap"
    write_udp_capture(capture, packets=rtp_series(200), interval=0.01)
    with socket.socket() as probe:
        probe.bind(("127.0.0.1", 0))
        port = probe.getsockname()[1]
    runtime = Supervisor(
        CameraStack(server=ServerSpec(host="127.0.0.1")),
        None,
        work_dir=tmp_path / "runtime",
        allow_empty=True,
    )
    doc = stack(
        {
            "id": "lobby",
            "sensors": [{"id": "cam", "source": str(capture)}],
            "streams": [{"name": "main", "sensor": "cam", "network": {"loss": 0}}],
        },
        captures={"port": port, "host": "127.0.0.1"},
    )
    target = to_v1(doc)
    (copy,) = target.network_copies
    host = runtime._capture_host(port, "127.0.0.1", target.replays[0].udp_ports)
    spec = {"name": "lobby/cam", "source": str(capture), "routes": [{"path": "lobby/main"}]}
    try:
        host.put("lobby/cam", spec)
        runtime._sync_copies(target)
        deadline = time.monotonic() + 20
        while runtime.copy_report(copy)["state"] != "running" and time.monotonic() < deadline:
            time.sleep(0.1)
        assert runtime.copy_report(copy)["state"] == "running"

        reader = RtspClient("127.0.0.1", port, "lobby/main-net")
        try:
            assert reader.request("DESCRIBE").status == 200
            assert (
                reader.request(
                    "SETUP",
                    f"{reader.url}/trackID=0",
                    Transport="RTP/AVP/TCP;unicast;interleaved=0-1",
                ).status
                == 200
            )
            assert reader.request("PLAY").status == 200
            changed = to_v1(
                stack(
                    {
                        "id": "lobby",
                        "sensors": [{"id": "cam", "source": str(capture)}],
                        "streams": [{"name": "main", "sensor": "cam", "network": {"loss": 100}}],
                    },
                    captures={"port": port, "host": "127.0.0.1"},
                )
            )
            runtime._sync_copies(changed)

            def report() -> dict[str, Any]:
                return runtime.copy_report(changed.network_copies[0])

            deadline = time.monotonic() + 10
            while time.monotonic() < deadline:
                links = report().get("connections", [])
                if links and links[0]["lost"] > 0:
                    break
                time.sleep(0.1)
            assert report()["readers"] == 1, "the reader stayed connected"
            assert report()["connections"][0]["lost"] > 0, "the new faults reached it"

            # A scenario faults the link for a while, apart from the configuration.
            runtime.stack, runtime.engine_state = changed, "running"
            name = changed.network_copies[0].name

            def link(fault: LinkFault | None, name: str = name) -> list[str]:
                result = runtime._execute(LinkCommand({name: fault}))
                assert isinstance(result, StepResult)
                return result.errors

            monkeypatch.setattr("vcam.supervisor.LINK_SECONDS", 20)
            assert link(LinkFault(down=OutageMode.STALL)) == []
            assert report()["connections"][0]["outage"] == "stalled", "applied when it returns"
            runtime._sync_copies(changed)
            assert report()["connections"][0]["outage"] == "stalled", "a reload keeps it"
            # A write that fails is made again by the next try.
            with monkeypatch.context() as patch:
                full = OSError("no space left on device")
                patch.setattr(host, "write", lambda: (_ for _ in ()).throw(full))
                with pytest.raises(OSError, match="no space left"):
                    link(None)
            assert link(None) == []
            assert report()["connections"][0]["outage"] == "up"
            assert host.copies[name].route["network"] == {"loss": 100.0}, "its own faults are back"
            other = "lobby/other@network"
            assert link(LinkFault(down=OutageMode.RESET), other) == [
                f"no such faulted copy: {other}"
            ]
            assert runtime.link_faults == {}

            # New readers are turned away, at both doors, and this one plays on.
            both = ((port, "lobby/cam"), (port, name))

            def refuse(refusal: Refusal | None, seconds: float | None = None) -> list[str]:
                on = refusal is not None
                command = RefuseCommand("action", both, refusal, on, seconds)
                result = runtime._execute(command)
                assert isinstance(result, StepResult)
                return result.errors

            def answers() -> list[int]:
                found = []
                for path in ("lobby/main", "lobby/main-net"):
                    late = RtspClient("127.0.0.1", port, path)
                    found.append(late.request("DESCRIBE").status)
                    late.close()
                return found

            assert refuse(Refusal.REFUSE) == [] and answers() == [503, 503]
            assert refuse(Refusal.FAIL_AUTH) == [] and answers() == [503, 503], "it asks nothing"
            assert reader.request("OPTIONS").status == 200
            assert reader.request("GET_PARAMETER").status == 200
            assert report()["readers"] == 1
            assert refuse(None) == [] and answers() == [200, 200]
            assert refuse(Refusal.FAIL_AUTH, 0.5) == [] and answers() == [401, 401]
            assert not runtime.refusals.expire(time.monotonic())
            time.sleep(runtime.refusals.wait(time.monotonic(), 5) + 0.01)
            assert runtime.refusals.expire(time.monotonic())
            assert runtime._apply_refusals() == [] and runtime._wait_for_links({name}) == []
            assert answers() == [200, 200] and report()["readers"] == 1
            monkeypatch.setattr(host, "status", lambda name: None)
            monkeypatch.setattr("vcam.supervisor.LINK_SECONDS", 0.2)
            late = [f"the capture server did not apply it to {name}"]
            assert link(LinkFault(faults=NetworkFaults(loss=1))) == late
            # A server that is down is not waited for: its restart needs this thread.
            monkeypatch.setattr("vcam.supervisor.LINK_SECONDS", 60)
            monkeypatch.setattr(ManagedProcess, "running", property(lambda self: False))
            began = time.monotonic()
            assert link(LinkFault(faults=NetworkFaults(loss=2))) == late
            assert time.monotonic() - began < 1
            monkeypatch.undo()
            link(None)
        finally:
            reader.close()
        runtime._sync_copies(None)
        assert json.loads(host.programs_file.read_text())["programs"] == [spec]
    finally:
        stop = threading.Event()
        stop.set()
        host.process.stop()


def test_vcam_list_shows_each_copy(capsys: pytest.CaptureFixture[str]) -> None:
    from rich.console import Console

    from vcam.network_table import network_rows, network_table

    link = {"sent": 90, "dropped": 10}
    cameras = [
        {
            "id": "gate",
            "state": {
                "streams": [
                    {
                        "name": "main",
                        "network": {
                            "status": "running",
                            "readers": 1,
                            "connections": [link],
                            "url": "rtsp://h:8600/gate/main",
                        },
                    },
                    {"name": "sub", "network": None},
                ]
            },
        }
    ]
    rows = network_rows(cameras)
    assert [(row["camera"], row["stream"], row["readers"]) for row in rows] == [("gate", "main", 1)]
    Console().print(network_table(rows))
    out = "".join(capsys.readouterr().out.split())  # the table folds long cells
    assert "Networkcopies" in out and "rtsp://h:8600" in out and "│90│10│" in out


def test_a_relay_reads_where_mediamtx_listens() -> None:
    target = to_v1(stack(file_camera({}), server={"host": "192.168.1.10"}))
    (copy,) = target.network_copies
    assert target.copy_upstream(copy) == "rtsp://192.168.1.10:8554/gate/main"

    # `vcam run --host --port` change the stack once the document is read.
    target.server.host, target.server.rtsp_port = "::1", 9554
    served = served_copies(target)[8600]["gate/main@network"]
    assert served.relay is not None
    assert served.relay["relay"]["url"] == "rtsp://[::1]:9554/gate/main"

    own_port = to_v1(stack(file_camera({}, port=8555)))
    own_port.server.rtsp_port = 9554
    url = own_port.copy_upstream(own_port.network_copies[0])
    assert url == "rtsp://127.0.0.1:8555/gate/main"


def test_the_views_show_the_port_served_not_the_one_of_the_file() -> None:
    doc = stack(file_camera({}), {**file_camera(None, port=8555), "id": "yard"})
    served = to_v1(doc).model_copy(deep=True)  # as `vcam run --port` does
    served.server.rtsp_port = 9554
    live = {"state": "running", "mode": "copy", "generation": 1}
    snapshot = {
        "engine": "running",
        "cameras": [
            {"port": 9554, "name": "gate/main", **live},
            {"port": 8555, "name": "yard/main", **live},
        ],
        "streams": {(9554, "gate/main"): {"fps": 25}},
    }
    views = V2Views(doc, served, snapshot, host="cams.local")
    gate, yard = views.cameras()
    assert (gate["port"], gate["streams"][0]["port"]) == (9554, 9554)
    (state,) = gate["state"]["streams"]
    assert (state["status"], state["url"]) == ("running", "rtsp://cams.local:9554/gate/main")
    assert state["metrics"] == {"fps": 25}
    assert yard["state"]["streams"][0]["url"] == "rtsp://cams.local:8555/yard/main"
    assert yard["state"]["status"] == "running"
    urls = {link["url"] for link in views.urls(False) if link["kind"] == "camera"}
    assert urls == {"rtsp://cams.local:9554/gate/main", "rtsp://cams.local:8555/yard/main"}
    assert set(views.stream_targets()) == {(9554, "gate/main"), (8555, "yard/main")}
    assert views.local_url(doc.cameras[0], doc.cameras[0].streams[0]).endswith(":9554/gate/main")


def test_a_new_camera_port_or_credentials_updates_its_copy() -> None:
    """The relay reads its stream with them, so the plan names the copy."""
    before = stack(file_camera({"loss": 1}))
    for after in (
        stack(file_camera({"loss": 1}, port=8555)),
        stack(file_camera({"loss": 1}, auth={"username": "u", "password": "p"})),
    ):
        plan = plan_changes(to_v1(before), to_v1(after))
        footprint = impact(before, after, plan, ports=(8554, 8554))
        assert footprint["network"] == [{"camera": "gate", "stream": "main", "effect": "update"}]


def test_the_copy_of_a_stopped_capture_program_is_stopped(tmp_path: Path) -> None:
    host = _host(tmp_path)
    host.copies = {"lobby/main@network": NetworkCopy(route={"path": "x"}, program="lobby/cam")}
    assert host.copy_report("lobby/main@network") == {"state": "stopped", "clients": []}
