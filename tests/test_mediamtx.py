"""Tests for MediaMTX config rendering and server instance planning."""

from __future__ import annotations

import socket
from pathlib import Path

import pytest
import yaml

from vcam.mediamtx import (
    API_HOST,
    UDP_BLOCK_SIZE,
    build_auth_users,
    plan_instances,
    render_server_config,
    render_server_config_yaml,
    write_server_config,
)
from vcam.models import AuthSpec, CameraSpec, CameraStack, ServerSpec

# ---------------------------------------------------------------------------
# instance planning
# ---------------------------------------------------------------------------


def test_cameras_share_one_instance_by_default(stack: CameraStack) -> None:
    instances = plan_instances(stack)

    assert len(instances) == 1
    assert instances[0].rtsp_port == 8554
    assert [camera.name for camera in instances[0].cameras] == ["cam1", "cam2"]


def test_port_override_spawns_a_second_instance(video_file: Path) -> None:
    stack = CameraStack(
        cameras=[
            CameraSpec(name="cam1", source=video_file),
            CameraSpec(name="cam2", source=video_file),
            CameraSpec(name="isolated", source=video_file, port=8555),
        ]
    )
    instances = plan_instances(stack)

    assert [instance.rtsp_port for instance in instances] == [8554, 8555]
    assert [camera.name for camera in instances[0].cameras] == ["cam1", "cam2"]
    assert [camera.name for camera in instances[1].cameras] == ["isolated"]


def test_instances_get_distinct_api_and_udp_ports(video_file: Path) -> None:
    stack = CameraStack(
        cameras=[
            CameraSpec(name="a", source=video_file),
            CameraSpec(name="b", source=video_file, port=8555),
            CameraSpec(name="c", source=video_file, port=8556),
        ]
    )
    instances = plan_instances(stack)

    api_ports = [instance.api_port for instance in instances]
    rtp_ports = [instance.rtp_port for instance in instances]
    assert len(set(api_ports)) == 3
    assert len(set(rtp_ports)) == 3
    # UDP blocks must not overlap: MediaMTX binds 8 consecutive ports.
    for first, second in zip(sorted(rtp_ports), sorted(rtp_ports)[1:], strict=False):
        assert second - first >= UDP_BLOCK_SIZE


def test_disabled_cameras_are_not_planned(video_file: Path) -> None:
    stack = CameraStack(
        cameras=[
            CameraSpec(name="on", source=video_file),
            CameraSpec(name="off", source=video_file, enabled=False),
        ]
    )
    instances = plan_instances(stack)
    assert [camera.name for camera in instances[0].cameras] == ["on"]


# ---------------------------------------------------------------------------
# config rendering
# ---------------------------------------------------------------------------


def test_rendered_config_listens_on_the_requested_ports(stack: CameraStack) -> None:
    instance = plan_instances(stack)[0]
    config = render_server_config(instance, stack.server)

    assert config["rtsp"] is True
    assert config["rtspAddress"] == ":8554"
    assert config["apiAddress"] == f"127.0.0.1:{instance.api_port}"
    assert config["rtpAddress"] == f":{instance.rtp_port}"
    assert config["rtcpAddress"] == f":{instance.rtp_port + 1}"


def test_explicit_bind_host_is_rendered(stack: CameraStack) -> None:
    stack.server.host = "10.0.0.5"
    config = render_server_config(plan_instances(stack)[0], stack.server)
    assert config["rtspAddress"] == "10.0.0.5:8554"


def test_only_rtsp_is_enabled(stack: CameraStack) -> None:
    """Every other listener must be off, otherwise instances collide on shared ports."""
    config = render_server_config(plan_instances(stack)[0], stack.server)

    for protocol in ("rtmp", "hls", "webrtc", "srt", "moq", "metrics", "pprof", "playback"):
        assert config[protocol] is False, f"{protocol} should be disabled"


def test_paths_are_declared_explicitly(stack: CameraStack) -> None:
    config = render_server_config(plan_instances(stack)[0], stack.server)
    assert set(config["paths"]) == {"cam1", "cam2"}


def test_rendered_config_is_valid_yaml(stack: CameraStack) -> None:
    text = render_server_config_yaml(plan_instances(stack)[0], stack.server)
    assert yaml.safe_load(text)["rtspAddress"] == ":8554"


def test_write_server_config_records_path(stack: CameraStack, tmp_path: Path) -> None:
    instance = plan_instances(stack)[0]
    path = write_server_config(instance, stack.server, tmp_path / "work")

    assert path.name == "mediamtx-8554.yml"
    assert instance.config_path == path
    assert yaml.safe_load(path.read_text())["rtsp"] is True


# ---------------------------------------------------------------------------
# authentication
# ---------------------------------------------------------------------------


def test_anonymous_readers_by_default() -> None:
    public = [user for user in build_auth_users(ServerSpec()) if user["ips"] == []]

    assert [user["user"] for user in public] == ["any"]
    assert public[0]["permissions"] == [{"action": "read"}, {"action": "playback"}]


def test_auth_requires_credentials_from_readers() -> None:
    server = ServerSpec(auth=AuthSpec(username="reader", password="s3cr3t"))
    users = build_auth_users(server)

    anonymous = [user for user in users if user["user"] == "any"]
    named = [user for user in users if user["user"] == "reader"]

    assert len(named) == 1
    assert named[0]["pass"] == "s3cr3t"
    assert {p["action"] for p in named[0]["permissions"]} >= {"read", "playback"}

    # No anonymous user may read, from any IP.
    for user in anonymous:
        actions = {permission["action"] for permission in user["permissions"]}
        assert "read" not in actions


@pytest.mark.parametrize("auth", [None, AuthSpec(username="reader", password="s3cr3t")])
@pytest.mark.parametrize("own", [None, AuthSpec(username="ann", password="pw")])
def test_only_this_machine_publishes(auth: AuthSpec | None, own: AuthSpec | None) -> None:
    """The ffmpeg children publish over loopback without credentials; a login only reads."""
    cameras = [
        CameraSpec(name="open", source="a.mp4"),
        CameraSpec(name="own", source="a.mp4", auth=own),
    ]
    users = build_auth_users(ServerSpec(auth=auth), cameras)

    publishers = [u for u in users if any(p["action"] == "publish" for p in u["permissions"])]
    assert publishers == [
        {
            "user": "any",
            "pass": "",
            "ips": ["127.0.0.1", "::1"],
            "permissions": [{"action": "publish"}],
        }
    ]


@pytest.mark.parametrize("auth", [None, AuthSpec(username="reader", password="s3cr3t")])
def test_nobody_may_read_a_closed_camera(auth: AuthSpec | None) -> None:
    server = ServerSpec(auth=auth)
    own = AuthSpec(username="ann", password="pw")
    cameras = [
        CameraSpec(name="shut", source="a.mp4"),
        CameraSpec(name="own", source="a.mp4", auth=own),
        CameraSpec(name="open", source="a.mp4"),
    ]

    def readable(closed: set[str]) -> set[str | None]:
        users = build_auth_users(server, cameras, closed)
        return {p.get("path") for u in users for p in u["permissions"] if p["action"] == "read"}

    assert readable(set()) == {"shut", "own", "open"}
    assert readable({"shut"}) == {"own", "open"}
    assert readable({"shut", "own", "open"}) == set()
    users = build_auth_users(server, cameras[:1], {"shut"})
    assert any(p == {"action": "publish"} for u in users for p in u["permissions"])


def test_api_is_restricted_to_loopback(stack: CameraStack) -> None:
    users = build_auth_users(stack.server)
    api_users = [
        user
        for user in users
        if any(permission["action"] == "api" for permission in user["permissions"])
    ]
    assert api_users
    for user in api_users:
        assert user["ips"] == ["127.0.0.1", "::1"]


def test_api_port_probe_respects_a_loopback_only_listener(stack: CameraStack, monkeypatch) -> None:
    """A port held on 127.0.0.1 must not be handed out as the API port.

    MediaMTX binds its API on loopback specifically. Probing the wildcard
    address instead reports such a port as free on BSD and macOS, because
    SO_REUSEADDR allows binding 0.0.0.0:p while another socket holds
    127.0.0.1:p - so MediaMTX dies on a port vcam just called available.
    """
    holder = socket.socket()
    holder.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
    holder.bind((API_HOST, 0))
    holder.listen(1)
    held_port = holder.getsockname()[1]

    try:
        # Start the search exactly on the held port.
        monkeypatch.setattr(stack.server, "api_port", held_port)
        instances = plan_instances(stack)
        assert instances
        assert instances[0].api_port != held_port
    finally:
        holder.close()


def test_api_address_matches_the_probed_address(stack: CameraStack) -> None:
    """The rendered config must bind whatever the preflight probed."""
    instance = plan_instances(stack)[0]
    config = render_server_config(instance, stack.server)
    assert config["apiAddress"].startswith(f"{API_HOST}:")
