"""ONVIF discovery (capability ``onvif-discovery``): the scan, the lookup and their API."""

from __future__ import annotations

import errno
import socket
from collections.abc import Iterator
from pathlib import Path
from typing import Any

import pytest

from onvif_fake import HIK_LIKE, WINDOWS, FakeCamera, Responder, probe_match
from vcam import discovery, onvif_client
from vcam.discovery import ScanBlocked, device_uuid, parse_matches
from vcam.onvif_client import OnvifError, describe, draft_input, parse_xml

UUID = "5f5a69c2-e0ae-504f-829b-00408cdd5ab1"
MESSAGE = "0b0e3a35-1d0a-4c1c-9d8f-2c7d1b3c4e5f"


@pytest.fixture
def camera() -> Iterator[FakeCamera]:
    fake = FakeCamera().start()
    yield fake
    fake.stop()


# -- parsing ----------------------------------------------------------------------------


def test_a_probe_match_gives_the_device_at_the_address_that_answered() -> None:
    [found] = parse_matches(probe_match(f"urn:uuid:{MESSAGE}"), "127.0.0.1", MESSAGE)
    assert found.as_dict() == {
        "uuid": UUID,
        "name": "AXIS P1375",
        "hardware": "P1375",
        "address": "127.0.0.1",
        # The link-local address is listed first; the one that answered wins.
        "service": "http://127.0.0.1/onvif/device_service",
    }


def test_answers_that_are_not_onvif_cameras_are_dropped() -> None:
    relates = f"urn:uuid:{MESSAGE}"
    # A Windows PC answers a typed probe with its own WSD device.
    assert parse_matches(probe_match(relates, **WINDOWS), "192.168.3.60", MESSAGE) == []
    assert parse_matches(probe_match("urn:uuid:other"), "127.0.0.1", MESSAGE) == []
    assert parse_matches(probe_match(relates, xaddrs="ftp://h/x"), "127.0.0.1", MESSAGE) == []
    assert parse_matches(b"<not-xml", "127.0.0.1", MESSAGE) == []
    bomb = b'<?xml version="1.0"?><!DOCTYPE l [<!ENTITY a "aa">]><l>&a;</l>'
    assert parse_matches(bomb, "127.0.0.1", MESSAGE) == []
    # A device with ONVIF scopes but another type still counts; a bad EPR gives no UUID.
    [odd] = parse_matches(
        probe_match(relates, types="tds:Device", endpoint="urn:dev:has space"), "127.0.0.1", MESSAGE
    )
    assert odd.uuid is None and odd.name == "AXIS P1375"


def test_device_uuid_and_xml_safety() -> None:
    assert device_uuid(f"urn:uuid:{UUID}") == UUID
    assert device_uuid(f"URN:UUID:{UUID}") == UUID
    assert device_uuid("urn:uuid:") is None
    assert device_uuid("has space") is None
    with pytest.raises(ValueError, match="DTD"):
        parse_xml('<!DOCTYPE x [<!ENTITY a "b">]><x>&a;</x>'.encode("utf-16"))
    with pytest.raises(ValueError, match="malformed"):
        parse_xml(b"<a><b></a>")


# -- scan -------------------------------------------------------------------------------


def test_a_scan_collects_every_camera_once_until_the_timeout() -> None:
    responder = Responder(
        WINDOWS,
        {},
        {"xaddrs": "http://127.0.0.1/onvif/device_service"},  # The same device again.
        {"endpoint": "urn:uuid:other-cam", "scopes": "onvif://www.onvif.org/name/Gate"},
    )
    try:
        # A loopback "group" stands in for the multicast one.
        found = discovery.scan(1, group="127.0.0.1", port=responder.port)
    finally:
        responder.close()
    assert [(d.uuid, d.name) for d in found] == [(UUID, "AXIS P1375"), ("other-cam", "Gate")]
    # Sent three times, as SOAP over UDP repeats a multicast message, each time the same.
    assert len(responder.probes) == 3
    assert len(set(responder.probes)) == 1
    assert b"dn:NetworkVideoTransmitter" in responder.probes[0]


def test_a_camera_is_found_when_the_first_probes_are_lost() -> None:
    responder = Responder({}, ignore=2)
    try:
        found = discovery.scan(1, group="127.0.0.1", port=responder.port)
    finally:
        responder.close()
    assert [d.uuid for d in found] == [UUID]
    assert len(responder.probes) == 3


def test_a_probe_to_an_address_is_sent_twice() -> None:
    responder = Responder({}, ignore=1)
    try:
        [found] = discovery.scan(1, "127.0.0.1", port=responder.port)
    finally:
        responder.close()
    assert found.uuid == UUID
    assert len(responder.probes) == 2


def test_repeats_follow_soap_over_udp_delays() -> None:
    assert discovery.send_offsets(0, 0.1) == [0.0]
    assert discovery.send_offsets(2, 0.1) == pytest.approx([0.0, 0.1, 0.3])
    # The delay doubles up to the upper delay: 0.25, then 0.5 and not 0.5 + 0.25.
    assert discovery.send_offsets(3, 0.25) == pytest.approx([0.0, 0.25, 0.75, 1.25])
    # Every send of a scan falls well within the shortest timeout.
    assert (
        discovery.send_offsets(discovery.MULTICAST_UDP_REPEAT, discovery.UDP_MAX_DELAY)[-1]
        < discovery.MIN_TIMEOUT
    )


def test_a_scan_by_address_stops_at_the_first_answer() -> None:
    responder = Responder(WINDOWS, {})
    try:
        [found] = discovery.scan(10, "127.0.0.1", port=responder.port)
    finally:
        responder.close()
    assert found.uuid == UUID and found.address == "127.0.0.1"


def test_a_silent_address_is_tried_at_its_usual_service_url(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    silent = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
    silent.bind(("127.0.0.1", 0))
    port = silent.getsockname()[1]
    asked: list[str] = []

    def reachable(host: str, *, timeout: float) -> str | None:
        asked.append(host)
        return "http://127.0.0.1/onvif/device_service"

    monkeypatch.setattr(discovery, "reachable_service", reachable)
    try:
        [found] = discovery.scan(1, "127.0.0.1", port=port)
        monkeypatch.setattr(discovery, "reachable_service", lambda host, *, timeout: None)
        assert discovery.scan(1, "127.0.0.1", port=port) == []
    finally:
        silent.close()
    assert asked == ["127.0.0.1"]
    assert found.as_dict() == {
        "uuid": None,
        "name": None,
        "hardware": None,
        "address": "127.0.0.1",
        "service": "http://127.0.0.1/onvif/device_service",
    }


def test_a_refused_probe_is_reported_as_blocked(monkeypatch: pytest.MonkeyPatch) -> None:
    class Denied(socket.socket):
        def sendto(self, *args: Any) -> int:  # type: ignore[override]
            raise OSError(errno.EHOSTUNREACH, "No route to host")

    monkeypatch.setattr(discovery.socket, "socket", Denied)
    with pytest.raises(ScanBlocked, match="No route to host"):
        discovery.scan(1)
    with pytest.raises(ValueError, match="host name or an IP address"):
        discovery.scan(1, "http://cam")


def _unused_port() -> int:
    with socket.socket() as unused:
        unused.bind(("127.0.0.1", 0))
        return int(unused.getsockname()[1])


def test_the_usual_service_url_is_found_only_on_a_soap_service(camera: FakeCamera) -> None:
    # The fake camera wants a password: an answer that asks for one is still a device.
    assert onvif_client.reachable_service("127.0.0.1", timeout=1, port=camera.port) == (
        camera.service
    )
    camera.raw = b"<html>router login</html>"
    assert onvif_client.reachable_service("127.0.0.1", timeout=1, port=camera.port) is None
    assert onvif_client.reachable_service("127.0.0.1", timeout=1, port=_unused_port()) is None


# -- lookup -----------------------------------------------------------------------------


def test_a_lookup_reads_the_media2_profiles_with_a_password_digest(camera: FakeCamera) -> None:
    found = describe(camera.service, "admin", camera.password, uuid=UUID)
    assert found["device"] == {
        "manufacturer": "AXIS",
        "model": "P1375",
        "serial": "00408CDD5AB1",
        "firmware": "10.12",
    }
    assert [(p["token"], p["codec"], p["resolution"], p["fps"]) for p in found["profiles"]] == [
        ("profile_1_h264", "h264", "1920x1080", 30),
        ("profile_2_h264", "h264", "640x360", 15),
        ("profile_3_h265", "h265", "2560x1440", 25),
    ]
    assert found["input"] == {
        "name": "AXIS P1375",
        "url": camera.rtsp("/h265"),
        "renditions": [
            {"name": "main", "url": camera.rtsp("/axis-media/media.amp?camera=1")},
            {"name": "sub", "url": camera.rtsp("/axis-media/media.amp?res=640x360")},
        ],
        "onvif": {"service": camera.service, "uuid": UUID},
    }
    actions = [action for action, _ in camera.calls]
    assert actions[:3] == ["GetSystemDateAndTime", "GetDeviceInformation", "GetServices"]
    assert all(auth == "wsse" for action, auth in camera.calls[1:])
    # The password travels as a digest only.
    assert not any(camera.password.encode() in body for body in camera.bodies)


def test_a_lookup_falls_back_to_the_media_service_and_get_capabilities() -> None:
    camera = FakeCamera(
        media2=False,
        services=False,
        manufacturer="HIKVISION",
        model="DS-2CD2143",
        profiles=HIK_LIKE,
    ).start()
    camera.rtsp_userinfo = True
    try:
        found = describe(camera.service, "admin", camera.password)
    finally:
        camera.stop()
    assert "GetCapabilities" in [action for action, _ in camera.calls]
    # Returned URLs never carry user info.
    assert all("@" not in p["url"] for p in found["profiles"])
    assert found["input"] == {
        "name": "HIKVISION DS-2CD2143",
        "url": "rtsp://127.0.0.1:8554/Streaming/Channels/101",
        "renditions": [
            {"name": "subStream", "url": "rtsp://127.0.0.1:8554/Streaming/Channels/102"}
        ],
        "onvif": {"service": camera.service, "uuid": None},
    }


def test_a_lookup_answers_http_digest() -> None:
    camera = FakeCamera(http_digest=True).start()
    try:
        found = describe(camera.service, "admin", camera.password)
        assert found["input"] is not None
        with pytest.raises(OnvifError) as refused:
            describe(camera.service, "admin", "wrong")
    finally:
        camera.stop()
    assert refused.value.code == "onvif_unauthorized"


def test_lookup_errors(camera: FakeCamera) -> None:
    with pytest.raises(OnvifError) as missing:
        describe(camera.service)
    assert (missing.value.code, missing.value.message) == (
        "onvif_unauthorized",
        "the device asks for a username and password",
    )
    with pytest.raises(OnvifError) as wrong:
        describe(camera.service, "admin", "wrong")
    assert wrong.value.code == "onvif_unauthorized" and "wrong" not in wrong.value.message

    open_camera = FakeCamera(username=None).start()
    try:
        assert describe(open_camera.service)["input"] is not None
        open_camera.raw = b"<html>Not found</html>"
        with pytest.raises(OnvifError) as html:
            describe(open_camera.service)
        assert html.value.code == "onvif_unsupported"
        open_camera.raw = b'<!DOCTYPE x [<!ENTITY a "b">]><x>&a;</x>'
        with pytest.raises(OnvifError) as dtd:
            describe(open_camera.service)
        assert dtd.value.code == "onvif_unsupported"
        open_camera.raw = b"<x>" + b"a" * onvif_client.MAX_ANSWER + b"</x>"
        with pytest.raises(OnvifError) as large:
            describe(open_camera.service)
        assert (large.value.code, large.value.message) == (
            "onvif_unsupported",
            "the device answered with more than 1 MiB",
        )
    finally:
        open_camera.stop()

    with pytest.raises(OnvifError) as unreachable:
        describe(f"http://127.0.0.1:{_unused_port()}/onvif/device_service", "admin", "pw")
    assert unreachable.value.code == "onvif_unreachable" and "pw" not in unreachable.value.message
    for service in ("file:///etc/passwd", "http://admin:pw@127.0.0.1/onvif"):
        with pytest.raises(OnvifError) as refused:
            describe(service)
        assert refused.value.code == "onvif_unsupported"


def test_a_draft_names_its_renditions_from_the_profiles() -> None:
    device = {"manufacturer": None, "model": "X"}
    profiles = [
        {"name": "Main stream", "token": "t1", "resolution": "1280x720", "url": "rtsp://h/1"},
        {"name": "Main stream", "token": "t2", "resolution": "640x360", "url": "rtsp://h/2"},
        {"name": "!!", "token": "t3", "resolution": None, "url": "rtsp://h/3"},
        {"name": None, "token": None, "resolution": None, "url": "rtsp://h/4"},
        {"name": "http", "token": "t5", "resolution": "4000x3000", "url": "http://h/5"},
        {"name": "none", "token": "t6", "resolution": "4000x3000", "url": None},
    ]
    draft = draft_input("http://h/onvif/device_service", None, device, profiles)
    assert draft is not None
    assert draft["name"] == "X" and draft["url"] == "rtsp://h/1"
    assert [r["name"] for r in draft["renditions"]] == ["Main-stream", "t3", "stream"]
    assert draft_input("http://h/s", None, device, profiles[4:]) is None


# -- saved inputs -----------------------------------------------------------------------


def _input(id_: str, url: str | None = None, **onvif: str) -> Any:
    from vcam.model_v2 import InputSpec

    return InputSpec.model_validate({"id": id_, "url": url, **({"onvif": onvif} if onvif else {})})


def _device(address: str = "192.0.2.10", uuid_: str | None = UUID) -> discovery.Found:
    return discovery.Found(uuid_, "AXIS", "P1375", address, f"http://{address}/onvif")


def _saved(device: discovery.Found, inputs: list[Any]) -> list[str]:
    [answer] = discovery.with_saved_inputs([device], inputs)
    assert answer["input"] == (answer["inputs"][0] if answer["inputs"] else None)
    return answer["inputs"]


def test_a_saved_input_is_found_by_uuid_first_then_by_host() -> None:
    from vcam.model_v2 import InputSpec

    typed = _input("typed", "rtsp://192.0.2.10:554/stream1")
    by_uuid = _input(
        "by-uuid", "rtsp://cam.example/1", service="http://cam.example/onvif", uuid=UUID
    )
    by_service = _input(
        "by-service", "rtsp://cam.local/1", service="http://192.0.2.10:8080/onvif/device_service"
    )
    other_host = _input("other-host", "rtsp://192.0.2.99/stream1")
    file_input = InputSpec.model_validate({"id": "file", "path": "clips/gate.mp4"})
    inputs = [typed, other_host, by_service, by_uuid, file_input]
    # The UUID match wins and comes first; host matches follow in file order.
    assert _saved(_device(), inputs) == ["by-uuid", "typed", "by-service"]
    # Without a UUID match, the host matches name the device.
    assert _saved(_device(), [typed, by_service]) == ["typed", "by-service"]
    # A device without a UUID (found at its address) matches saved ONVIF inputs by host too.
    onvif_here = _input(
        "onvif-here", "rtsp://cam.local/2", service="http://192.0.2.10/onvif", uuid="cam-2"
    )
    assert _saved(_device(uuid_=None), [onvif_here]) == ["onvif-here"]
    # An input with another device's UUID is another device, even at the same host.
    assert _saved(_device(), [onvif_here]) == []
    assert _saved(_device(), [other_host, file_input]) == []
    assert _saved(_device(), []) == []
    # A UUID saved in another case or with its urn:uuid: prefix is the same UUID.
    urn = _input(
        "urn",
        "rtsp://cam.local/3",
        service="http://cam.local/onvif",
        uuid="urn:uuid:" + UUID.upper(),
    )
    assert _saved(_device(), [urn]) == ["urn"]


def test_a_host_match_names_no_device_when_several_answer_from_that_address() -> None:
    channels = [
        _device("192.0.2.20", "channel-1"),
        _device("192.0.2.20", "channel-2"),
        _device("192.0.2.30", "camera"),
    ]
    saved = [
        _input("recorder", "rtsp://192.0.2.20/ch1"),
        _input("channel-2", "rtsp://h/2", service="http://192.0.2.20/onvif", uuid="channel-2"),
        _input("camera", "rtsp://192.0.2.30/live"),
    ]
    answer = discovery.with_saved_inputs(channels, saved)
    assert [(d["input"], d["inputs"]) for d in answer] == [
        (None, ["recorder"]),
        ("channel-2", ["channel-2", "recorder"]),
        ("camera", ["camera"]),
    ]


def test_hosts_are_compared_as_written_without_dns() -> None:
    assert discovery.same_host("2001:db8::1", "2001:DB8:0::1")
    assert discovery.same_host("Cam.Example.", "cam.example")
    assert discovery.same_host("::ffff:192.0.2.10", "192.0.2.10")
    assert not discovery.same_host("192.0.2.10", "192.0.2.1")
    assert not discovery.same_host("cam.example", "192.0.2.10")
    ipv6 = _input("v6", "rtsp://[2001:db8::1]:554/s")
    assert _saved(_device("2001:db8:0::1"), [ipv6]) == ["v6"]
    zoned = _input("zoned", "rtsp://[fe80::1%25en0]/s")
    assert _saved(_device("fe80::1%en0"), [zoned]) == ["zoned"]


# -- API --------------------------------------------------------------------------------

pytest.importorskip("fastapi")

FILE = """\
version: 2
cameras: []
"""


def _fail(response) -> tuple[int, str]:
    return response.status_code, response.json()["error"]["code"]


def _owner(tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    from test_control_v2_writes import _owner

    return _owner(tmp_path, monkeypatch, FILE)


def test_api_scan_marks_saved_devices_and_runs_one_at_a_time(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from test_control_v2_writes import _applied, _client

    owner = _owner(tmp_path, monkeypatch)
    asked: list[tuple[float, str | None]] = []
    devices = [
        discovery.Found(UUID, "AXIS P1375", "P1375", "192.0.2.10", "http://192.0.2.10/onvif"),
        discovery.Found(None, None, None, "192.0.2.11", "http://192.0.2.11/onvif"),
    ]

    def scan(timeout: float, address: str | None) -> list[discovery.Found]:
        asked.append((timeout, address))
        return devices

    monkeypatch.setattr(discovery, "scan", scan)
    with _client(owner) as client:
        assert "onvif-discovery" in client.get("status").json()["capabilities"]
        saved = {
            "id": "north-gate",
            "url": "rtsp://192.0.2.10/stream1",
            "onvif": {"service": "http://192.0.2.10/onvif", "uuid": UUID},
        }
        _applied(owner, client, client.post("inputs", json=saved))
        answer = client.post("inputs/scan", json={})
        assert answer.status_code == 200, answer.json()
        assert answer.json() == {
            "devices": [
                {**devices[0].as_dict(), "input": "north-gate", "inputs": ["north-gate"]},
                {**devices[1].as_dict(), "input": None, "inputs": []},
            ]
        }
        assert "onvif-host-match" in client.get("status").json()["capabilities"]
        typed = [
            {"id": "door", "url": "rtsp://192.0.2.11/live"},
            {"id": "door-sub", "url": "rtsp://192.0.2.11/sub"},
        ]
        for spec in typed:
            _applied(owner, client, client.post("inputs", json=spec))
        again = client.post("inputs/scan", json={}).json()["devices"]
        assert [(d["input"], d["inputs"]) for d in again] == [
            ("north-gate", ["north-gate"]),
            ("door", ["door", "door-sub"]),
        ]
        by_address = client.post("inputs/scan", json={"address": "192.0.2.11", "timeout": 5})
        assert by_address.status_code == 200
        assert asked == [(3.0, None), (3.0, None), (5.0, "192.0.2.11")]
        assert client.post("inputs/scan", json={"timeout": 11}).status_code == 422
        assert client.post("inputs/scan", json={"address": "http://x/"}).status_code == 422

        def blocked(timeout: float, address: str | None) -> list[discovery.Found]:
            raise ScanBlocked("the probe could not be sent: No route to host")

        monkeypatch.setattr(discovery, "scan", blocked)
        assert _fail(client.post("inputs/scan", json={})) == (503, "scan_blocked")

        def unresolved(timeout: float, address: str | None) -> list[discovery.Found]:
            raise OnvifError("onvif_unreachable", "cannot resolve 'cam'")

        monkeypatch.setattr(discovery, "scan", unresolved)
        assert _fail(client.post("inputs/scan", json={"address": "cam"})) == (
            502,
            "onvif_unreachable",
        )

        # A second scan while one runs is refused.
        import threading

        started, release = threading.Event(), threading.Event()

        def slow(timeout: float, address: str | None) -> list[discovery.Found]:
            started.set()
            release.wait(5)
            return []

        monkeypatch.setattr(discovery, "scan", slow)
        first: dict[str, Any] = {}
        worker = threading.Thread(
            target=lambda: first.update(r=client.post("inputs/scan", json={}))
        )
        worker.start()
        assert started.wait(5)
        assert _fail(client.post("inputs/scan", json={})) == (429, "scan_busy")
        release.set()
        worker.join(5)
        assert first["r"].status_code == 200


def test_api_describes_a_device_and_a_saved_input_without_returning_passwords(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, camera: FakeCamera
) -> None:
    from test_control_v2_writes import _applied, _client

    owner = _owner(tmp_path, monkeypatch)
    with _client(owner) as client:
        body = {"service": camera.service, "username": "admin", "password": camera.password}
        answer = client.post("inputs/describe", json={**body, "uuid": UUID})
        assert answer.status_code == 200, answer.json()
        draft = answer.json()["input"]
        assert draft["onvif"] == {"service": camera.service, "uuid": UUID}
        assert camera.password not in answer.text

        # What a client does next: save the draft with an ID and the credentials.
        saved = {
            "id": "north-gate",
            **draft,
            "auth": {"username": "admin", "password": camera.password},
        }
        _applied(owner, client, client.post("inputs", json=saved))

        # A saved input is described with its stored password.
        again = client.post("inputs/describe", json={"input": "north-gate"})
        assert again.status_code == 200, again.json()
        assert again.json()["input"] == {"id": "north-gate", **draft}
        assert camera.password not in again.text

        assert _fail(client.post("inputs/describe", json={**body, "password": "no"})) == (
            422,
            "onvif_unauthorized",
        )
        assert _fail(client.post("inputs/describe", json={"input": "south"})) == (
            404,
            "input_not_found",
        )
        _applied(owner, client, client.post("inputs", json={"id": "open", "url": "rtsp://h/s"}))
        assert _fail(client.post("inputs/describe", json={"input": "open"})) == (
            422,
            "onvif_unsupported",
        )
        for wrong in (
            {},
            {"service": camera.service, "input": "north-gate"},
            {"input": "north-gate", "username": "admin"},
            {"service": camera.service, "password": "x"},
        ):
            assert _fail(client.post("inputs/describe", json=wrong)) == (422, "invalid_request")
        assert client.post("inputs/describe", json={"service": "ftp://h/x"}).status_code == 422
        camera.stop()
        assert _fail(client.post("inputs/describe", json=body)) == (502, "onvif_unreachable")
