"""Opt-in real FFmpeg/MediaMTX contract check; no Unity or GPU benchmark."""

from __future__ import annotations

import contextlib
import json
import os
import platform
import shutil
import socket
import subprocess
import threading
import time
from collections.abc import Callable
from pathlib import Path

import pytest

from vcam.binaries import resolve_binary
from vcam.models import CameraSpec, CameraStack, IngestSpec, SimulationSpec
from vcam.supervisor import Supervisor, _wait_for_port

pytestmark = pytest.mark.skipif(
    os.environ.get("VCAM_LIVE_TESTS") != "1",
    reason="set VCAM_LIVE_TESTS=1 for real FFmpeg/MediaMTX live checks",
)


def wait_until(check, timeout: float = 30) -> None:
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        if check():
            return
        time.sleep(0.2)
    pytest.fail("live contract condition did not become true before timeout")


def stream_format(url: str) -> dict:
    result = subprocess.run(
        [
            "ffprobe",
            "-v",
            "error",
            "-rtsp_transport",
            "tcp",
            "-timeout",
            "5000000",
            "-select_streams",
            "v:0",
            "-show_streams",
            "-of",
            "json",
            url,
        ],
        capture_output=True,
        text=True,
        timeout=12,
        check=True,
    )
    video = json.loads(result.stdout)["streams"][0]
    keys = (
        "codec_name",
        "profile",
        "width",
        "height",
        "r_frame_rate",
        "pix_fmt",
        "has_b_frames",
        "color_range",
        "color_space",
        "color_transfer",
        "color_primaries",
    )
    return {key: video.get(key) for key in keys}


def cpu_seconds(pid: int) -> float:
    value = subprocess.check_output(["ps", "-p", str(pid), "-o", "time="], text=True).strip()
    parts = value.split(":")
    return sum(float(part) * 60**index for index, part in enumerate(reversed(parts)))


def test_copy_fault_and_publisher_outage(tmp_path: Path) -> None:
    if platform.system() not in {"Darwin", "Linux"}:
        pytest.skip("CPU measurement uses Unix ps")
    if not shutil.which("ffmpeg") or not shutil.which("ffprobe"):
        pytest.fail("ffmpeg and ffprobe are required for VCAM_LIVE_TESTS=1")
    binary = resolve_binary(allow_download=False)
    # Never displace another session's listeners.
    for port in (8554, 8654):
        with socket.socket() as sock:
            try:
                sock.bind(("127.0.0.1", port))
            except OSError:
                pytest.skip(f"live verification port {port} is already in use")

    ingest_url = "rtsp://127.0.0.1:8654/sim/anpr-front"
    stack = CameraStack(
        ingest=IngestSpec(),
        cameras=[
            CameraSpec(name="anpr-front", source=ingest_url),
            CameraSpec(
                name="fault",
                source=ingest_url,
                simulation=SimulationSpec.model_validate({"mode": "blackout"}),
            ),
        ],
    )
    supervisor = Supervisor(
        stack,
        binary,
        work_dir=tmp_path,
        verify=False,
        health_file=tmp_path / "health.json",
        max_restarts=0,
    )
    errors = []

    def serve():
        try:
            supervisor.run()
        except Exception as exc:
            errors.append(exc)

    thread = threading.Thread(target=serve, name="vcam-live-test")
    publisher = None
    log = (tmp_path / "publisher.log").open("w")
    encoder = "h264_videotoolbox" if platform.system() == "Darwin" else "libx264"

    def publish():
        command = [
            "ffmpeg",
            "-hide_banner",
            "-nostdin",
            "-loglevel",
            "warning",
            "-re",
            "-f",
            "lavfi",
            "-i",
            "testsrc2=size=1920x1080:rate=30",
            "-c:v",
            encoder,
            "-profile:v",
            "high",
            "-pix_fmt",
            "yuv420p",
            "-g",
            "30",
            "-bf",
            "0",
            "-b:v",
            "8M",
            "-color_range",
            "tv",
            "-colorspace",
            "bt709",
            "-color_trc",
            "bt709",
            "-color_primaries",
            "bt709",
        ]
        if encoder == "libx264":
            command += ["-preset", "veryfast", "-tune", "zerolatency"]
        command += [
            "-f",
            "rtsp",
            "-rtsp_transport",
            "tcp",
            "rtsp://sim:@127.0.0.1:8654/sim/anpr-front",
        ]
        return subprocess.Popen(command, stdout=log, stderr=log)

    def stop_publisher():
        assert publisher is not None
        publisher.terminate()
        try:
            publisher.wait(timeout=5)
        except subprocess.TimeoutExpired:
            publisher.kill()
            publisher.wait(timeout=5)

    def camera_state(name):
        return next(
            camera for camera in supervisor.health_snapshot()["cameras"] if camera["name"] == name
        )

    try:
        thread.start()
        wait_until(lambda: len(supervisor.runtimes) == 2)
        wait_until(lambda: camera_state("anpr-front")["state"] == "waiting-for-source")
        assert _wait_for_port("127.0.0.1", 8654)
        for credentials in ("", "intruder:wrong@"):
            denied = subprocess.run(
                [
                    "ffmpeg",
                    "-hide_banner",
                    "-nostdin",
                    "-v",
                    "error",
                    "-f",
                    "lavfi",
                    "-i",
                    "testsrc2=size=64x64:rate=1",
                    "-frames:v",
                    "1",
                    "-c:v",
                    "libx264",
                    "-f",
                    "rtsp",
                    "-rtsp_transport",
                    "tcp",
                    f"rtsp://{credentials}127.0.0.1:8654/sim/forbidden",
                ],
                capture_output=True,
                text=True,
                timeout=15,
            )
            assert denied.returncode != 0
            assert "401 Unauthorized" in denied.stderr
        publisher = publish()
        wait_until(lambda: camera_state("anpr-front")["state"] == "running", timeout=45)
        assert publisher.poll() is None, (tmp_path / "publisher.log").read_text()
        wait_until(lambda: camera_state("fault")["state"] == "running")
        ingest = stream_format(ingest_url)
        output = stream_format("rtsp://127.0.0.1:8554/anpr-front")
        assert output == ingest
        assert output["codec_name"] == "h264"
        assert output["profile"] == "High"
        assert (output["width"], output["height"], output["r_frame_rate"]) == (1920, 1080, "30/1")
        assert output["has_b_frames"] == 0
        assert output["color_space"] == "bt709"
        assert camera_state("anpr-front")["mode"] == "copy"
        assert camera_state("fault")["mode"] == "transcode"
        commands = [runtime.process.command for runtime in supervisor.runtimes]
        assert commands[0][commands[0].index("-c:v") + 1] == "copy"
        assert commands[1][commands[1].index("-c:v") + 1] == "libx264"
        pid = camera_state("anpr-front")["pid"]
        started = time.monotonic()
        cpu_start = cpu_seconds(pid)
        time.sleep(15)
        cpu = 100 * (cpu_seconds(pid) - cpu_start) / (time.monotonic() - started)
        print(f"\ncopy-forwarder CPU: {cpu:.2f}%; format: {json.dumps(output, sort_keys=True)}")
        assert cpu < 5, f"copy-forwarder CPU {cpu:.2f}% exceeds the contract's 5% limit"

        stop_publisher()
        publisher = None
        wait_until(lambda: camera_state("anpr-front")["state"] == "waiting-for-source")
        assert not supervisor.runtimes[0].process.gave_up
        publisher = publish()
        wait_until(lambda: camera_state("anpr-front")["state"] == "running", timeout=45)
        assert stream_format("rtsp://127.0.0.1:8554/anpr-front") == ingest
        assert camera_state("anpr-front")["restarts"] >= 1
    finally:
        if publisher is not None:
            stop_publisher()
        supervisor._stop.set()
        thread.join(timeout=20)
        log.close()
    assert not thread.is_alive()
    assert not errors, errors


def test_udp_source_read_timeout_and_forwarding(tmp_path: Path) -> None:
    binary = resolve_binary(allow_download=False)
    with socket.socket(type=socket.SOCK_DGRAM) as sock:
        sock.bind(("127.0.0.1", 0))
        udp_port = sock.getsockname()[1]
    with socket.socket() as sock:
        sock.bind(("127.0.0.1", 0))
        rtsp_port = sock.getsockname()[1]
    source = f"udp://127.0.0.1:{udp_port}"
    supervisor = Supervisor(
        CameraStack(
            cameras=[
                CameraSpec(name="udp", source=source, source_timeout=2, port=rtsp_port),
            ]
        ),
        binary,
        work_dir=tmp_path,
        verify=False,
    )
    errors = []

    def serve():
        try:
            supervisor.run()
        except Exception as exc:
            errors.append(exc)

    thread = threading.Thread(target=serve, name="vcam-live-udp-test")
    with (tmp_path / "udp-publisher.log").open("w") as log:
        publisher = subprocess.Popen(
            [
                "ffmpeg",
                "-hide_banner",
                "-nostdin",
                "-v",
                "error",
                "-re",
                "-f",
                "lavfi",
                "-i",
                "testsrc2=size=320x240:rate=30",
                "-c:v",
                "libx264",
                "-preset",
                "veryfast",
                "-tune",
                "zerolatency",
                "-g",
                "30",
                "-bf",
                "0",
                "-f",
                "mpegts",
                source,
            ],
            stdout=log,
            stderr=log,
        )
        try:
            thread.start()

            def state():
                cameras = supervisor.health_snapshot()["cameras"]
                return cameras[0]["state"] if cameras else None

            wait_until(lambda: state() == "running")
            video = stream_format(f"rtsp://127.0.0.1:{rtsp_port}/udp")
            assert (video["width"], video["height"], video["r_frame_rate"]) == (320, 240, "30/1")
            assert supervisor.health_snapshot()["cameras"][0]["mode"] == "copy"
            publisher.terminate()
            publisher.wait(timeout=5)
            wait_until(lambda: state() == "waiting-for-source", timeout=15)
        finally:
            if publisher.poll() is None:
                publisher.terminate()
                publisher.wait(timeout=5)
            supervisor._stop.set()
            thread.join(timeout=15)
    assert not thread.is_alive()
    assert not errors, errors


def _free_port() -> int:
    with socket.socket() as sock:
        sock.bind(("127.0.0.1", 0))
        return sock.getsockname()[1]


def _progress_frames(path: Path) -> int:
    frames = [
        int(line.split("=", 1)[1])
        for line in path.read_text().splitlines()
        if line.startswith("frame=") and line.split("=", 1)[1].isdigit()
    ]
    return frames[-1] if frames else 0


def test_control_cli_adds_camera_while_running_without_disturbing_readers(
    tmp_path: Path,
) -> None:
    """`vcam camera add` against `vcam run --control` must not touch cam1's reader."""
    import random
    import signal
    import sys

    if not shutil.which("ffmpeg"):
        pytest.fail("ffmpeg is required for VCAM_LIVE_TESTS=1")
    resolve_binary(allow_download=False)
    clip = tmp_path / "clip.mp4"
    subprocess.run(
        ["ffmpeg", "-v", "error", "-f", "lavfi", "-i", "testsrc=size=320x240:rate=25",
         "-t", "6", "-c:v", "libx264", "-g", "25", "-pix_fmt", "yuv420p", str(clip)],
        check=True,
        timeout=60,
    )  # fmt: skip
    rtsp, api, control = _free_port(), _free_port(), _free_port()
    rtp = random.randrange(20000, 40000, 8)
    config = tmp_path / "cameras.yaml"
    config.write_text(
        "# live control e2e\n"
        f"server:\n  host: 127.0.0.1\n  rtsp_port: {rtsp}\n  api_port: {api}\n"
        f"  rtp_port: {rtp}\n"
        "cameras:\n  - name: cam1  # keep me\n    source: clip.mp4\n"
    )
    env = {**os.environ, "VCAM_STATE_DIR": str(tmp_path / "state")}
    vcam = [sys.executable, "-m", "vcam"]

    def cli(*args: str) -> subprocess.CompletedProcess[str]:
        return subprocess.run(
            [*vcam, *args, "-c", str(config)],
            env=env, capture_output=True, text=True, timeout=120, cwd=tmp_path,
        )  # fmt: skip

    log = (tmp_path / "run.log").open("w")
    engine = subprocess.Popen(
        [*vcam, "run", "-c", str(config), "--control", "--control-port", str(control)],
        env=env, stdout=log, stderr=subprocess.STDOUT, cwd=tmp_path,
    )  # fmt: skip
    reader = None
    try:
        descriptors = tmp_path / "state" / "control"
        wait_until(lambda: any(descriptors.glob("*.json")), timeout=60)

        def cam1_state() -> str:
            shown = cli("camera", "get", "cam1")
            return json.loads(shown.stdout)["camera"]["state"] if shown.returncode == 0 else ""

        wait_until(lambda: cam1_state() == "running", timeout=60)
        cam1 = json.loads(cli("camera", "get", "cam1").stdout)["camera"]
        publisher_pid = cam1["runtime"]["pid"]
        status = json.loads(cli("status", "--json").stdout)
        server_pid = status["servers"][0]["pid"]
        assert status["pid"] == engine.pid

        progress = tmp_path / "reader.progress"
        reader = subprocess.Popen(
            ["ffmpeg", "-v", "error", "-rtsp_transport", "tcp", "-i",
             f"rtsp://127.0.0.1:{rtsp}/cam1", "-f", "null", "-", "-progress", str(progress)],
            stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
        )  # fmt: skip
        wait_until(lambda: progress.exists() and _progress_frames(progress) > 25)

        added = cli("camera", "add", "clip.mp4", "--name", "cam2")
        assert added.returncode == 0, added.stdout + added.stderr
        before = _progress_frames(progress)

        decode = subprocess.run(
            ["ffmpeg", "-v", "error", "-rtsp_transport", "tcp", "-i",
             f"rtsp://127.0.0.1:{rtsp}/cam2", "-frames:v", "30", "-f", "null", "-"],
            capture_output=True, text=True, timeout=30,
        )  # fmt: skip
        assert decode.returncode == 0, decode.stderr
        wait_until(lambda: _progress_frames(progress) > before + 25)
        assert reader.poll() is None, "the unaffected reader was disconnected"
        cam1 = json.loads(cli("camera", "get", "cam1").stdout)["camera"]
        assert cam1["runtime"]["pid"] == publisher_pid
        text = config.read_text()
        assert "# keep me" in text and "name: cam2" in text

        # The owned config refuses offline writers while the engine runs.
        offline = cli("add", "clip.mp4", "--name", "cam3", "--offline")
        assert offline.returncode != 0

        # Persistent and transient changes must both leave cam1's reader alone.
        for args in (("camera", "edit", "cam2", "--set", "start_offset=1"),
                     ("camera", "stop", "cam2"), ("camera", "start", "cam2"),
                     ("camera", "disable", "cam2"), ("camera", "enable", "cam2"),
                     ("camera", "remove", "cam2")):  # fmt: skip
            previous = config.read_bytes()
            changed = cli(*args, "--json")
            assert changed.returncode == 0, changed.stdout + changed.stderr
            transient = args[1] in {"stop", "start"}
            assert json.loads(changed.stdout)["config_persisted"] is not transient
            if transient:
                assert config.read_bytes() == previous
            mark = _progress_frames(progress)
            wait_until(lambda mark=mark: _progress_frames(progress) > mark + 25)
            assert reader.poll() is None, f"reader disconnected by {args}"
        cam1 = json.loads(cli("camera", "get", "cam1").stdout)["camera"]
        assert cam1["runtime"]["pid"] == publisher_pid
        final = json.loads(cli("status", "--json").stdout)
        assert (
            final["instance_id"] == status["instance_id"]
            and final["servers"][0]["pid"] == server_pid
        )
        assert "name: cam2" not in config.read_text()
    finally:
        engine.send_signal(signal.SIGINT)
        try:
            assert engine.wait(timeout=30) == 0
        finally:
            if engine.poll() is None:
                engine.kill()
                engine.wait(timeout=5)
            if reader is not None:
                try:
                    reader.wait(timeout=15)
                except subprocess.TimeoutExpired:
                    reader.kill()
                    reader.wait(timeout=5)
            log.close()
    assert not list((tmp_path / "state" / "control").glob("*.json"))


def test_control_requires_confirmation_for_sync_reload_and_restores_it_after_restart(
    tmp_path: Path,
) -> None:
    import sys

    from captures import rtp_series, write_udp_capture
    from vcam.control import read_token_file
    from vcam.control_client import ControlClient, ControlClientError

    pytest.importorskip("av")
    resolve_binary(allow_download=False)
    clip = tmp_path / "scene.mp4"
    subprocess.run(
        ["ffmpeg", "-nostdin", "-v", "error", "-f", "lavfi", "-i", "testsrc2=size=160x120:rate=15",
         "-t", "2", "-c:v", "libx264", "-x264-params",
         "keyint=15:scenecut=0:open-gop=0:bframes=0", str(clip)],
        check=True, timeout=30,
    )  # fmt: skip
    with socket.socket() as reservation:
        reservation.bind(("127.0.0.1", 0))
        replay_port = reservation.getsockname()[1]
        rtsp = _free_port()
    write_udp_capture(tmp_path / "scene.pcap", packets=rtp_series(5))
    config = tmp_path / "cameras.yaml"
    prefix = (
        f"control: {{enabled: true, port: 0}}\nserver: {{host: 127.0.0.1, rtsp_port: {rtsp}}}\n"
    )

    def scene(*names: str) -> str:
        return "cameras:\n" + "".join(
            f"  - {{name: {name}, source: scene.mp4, sync_group: scene}}\n" for name in names
        )

    config.write_text(prefix + scene("left", "right"))
    state = tmp_path / "state"
    env = {**os.environ, "VCAM_STATE_DIR": str(state)}
    identity = None
    for launch in range(2):
        with (tmp_path / f"run-{launch}.log").open("w+") as log:
            daemon = subprocess.Popen(
                [sys.executable, "-m", "vcam", "run", "-c", str(config)],
                env=env,
                stdout=log,
                stderr=subprocess.STDOUT,
                cwd=tmp_path,
            )
            try:
                wait_until(
                    lambda d=daemon: any((state / "control").glob("*.json")) or d.poll() is not None
                )
                assert daemon.poll() is None, (tmp_path / f"run-{launch}.log").read_text()
                descriptor = json.loads(next((state / "control").glob("*.json")).read_text())
                client = ControlClient(
                    descriptor["endpoint"], token=read_token_file(Path(descriptor["token_file"]))
                )
                if launch == 0:
                    identity = descriptor["instance_id"]
                    wait_until(
                        lambda c=client: c.request("GET", "status")["counts"]["running"] == 2,
                        timeout=60,
                    )
                    config.write_text(
                        prefix
                        + scene("left", "right", "center")
                        + "replays:\n"
                        + f"  - {{name: capture, source: scene.pcap, port: {replay_port}}}\n"
                    )
                    # Joining the scene re-forms its clock: left and right restart
                    # with center, so it needs confirmation. The new replay starts
                    # alone and the engine keeps running.
                    plan = client.request("POST", "config/reload", {"preview": True})
                    assert plan["disruptive"] and plan["reset_sync_groups"] == ["scene"]
                    assert not plan["engine_restart"] and plan["restart_replays"] == []
                    assert plan["replays"]["added"] == [{"port": replay_port, "name": "capture"}]
                    assert {c["name"] for c in plan["restarted"]} == {"left", "right"}
                    body = {"plan_id": plan["plan_id"]}
                    with pytest.raises(ControlClientError) as denied:
                        client.request("POST", "config/apply", body, revision=plan["base_revision"])
                    assert denied.value.code == "disruption_not_acknowledged"
                    names = {c["name"] for c in client.request("GET", "cameras")["cameras"]}
                    assert names == {"left", "right"}
                    op = client.request(
                        "POST",
                        "config/apply",
                        {**body, "allow_disruption": True},
                        revision=plan["base_revision"],
                    )
                    assert client.wait(op["id"], timeout=60)["applied"]
                else:
                    assert descriptor["instance_id"] != identity
                wait_until(
                    lambda c=client: c.request("GET", "status")["counts"]["running"] == 3,
                    timeout=60,
                )
                group = client.request("GET", "sync-groups/scene")["sync_group"]
                assert set(group["members"]) == {"left", "right", "center"} and group["epoch_ns"]
                replay = client.request("GET", f"replays/{replay_port}/capture")["replay"]
                assert replay["state"] == "running"
                with socket.create_connection(("127.0.0.1", replay_port), timeout=5) as listener:
                    listener.sendall(
                        f"DESCRIBE {replay['url']} RTSP/1.0\r\nCSeq: 1\r\n\r\n".encode()
                    )
                    with listener.makefile("rb") as response:
                        assert response.readline().startswith(b"RTSP/1.0 200 ")
                subprocess.run(
                    [
                        "ffmpeg",
                        "-nostdin",
                        "-v",
                        "error",
                        "-rtsp_transport",
                        "tcp",
                        "-i",
                        f"rtsp://127.0.0.1:{rtsp}/left",
                        "-frames:v",
                        "5",
                        "-f",
                        "null",
                        "-",
                    ],
                    check=True,
                    timeout=20,
                )
            finally:
                daemon.terminate()
                try:
                    assert daemon.wait(timeout=20) == 0
                except subprocess.TimeoutExpired:
                    daemon.kill()
                    daemon.wait(timeout=5)
                    raise
        assert not list((state / "control").glob("*.json"))


V2_CONFIG = """\
version: 2
server: {{host: 127.0.0.1, rtsp_port: {rtsp}, api_port: {api}, rtp_port: {rtp}}}
control: {{enabled: true, port: 0}}
# edited through /api/v2 by the live check
cameras:
  - id: gate                       # camera clock: two sensors + a pre-encoded rendition
    sensors:
      - {{id: visible, source: rgb.mp4}}
      - {{id: thermal, source: ir.mp4}}
    streams:
      - {{name: main, sensor: visible}}
      - {{name: sub, sensor: visible, source: rgb-160.mp4}}
      - {{name: ir, sensor: thermal}}
  - id: lobby                      # no clock
    sensors: [{{id: cam, source: lobby.mp4}}]
    streams:
      - {{name: main, sensor: cam}}
"""


def test_api_v2_writes_cameras_and_scenes_on_a_running_engine(tmp_path: Path) -> None:
    """Phase 1 end to end: v2 cameras on clocks, changed and restarted through /api/v2."""
    import random
    import sys

    from vcam.control import read_token_file
    from vcam.control_client import ControlClient, ControlClientError

    if not shutil.which("ffmpeg") or not shutil.which("ffprobe"):
        pytest.fail("ffmpeg and ffprobe are required for VCAM_LIVE_TESTS=1")
    resolve_binary(allow_download=False)
    # Scene members must share fps and frame count and be closed-GOP H.264.
    for name, pattern, size in (
        ("rgb", "testsrc2", "320x240"),
        ("rgb-160", "testsrc2", "160x120"),
        ("ir", "smptebars", "320x240"),
        ("lobby", "testsrc", "320x240"),
        ("door", "mandelbrot", "320x240"),
    ):
        subprocess.run(
            ["ffmpeg", "-nostdin", "-v", "error", "-f", "lavfi", "-i",
             f"{pattern}=size={size}:rate=25", "-frames:v", "100", "-c:v", "libx264",
             "-pix_fmt", "yuv420p", "-x264-params", "keyint=25:scenecut=0:open-gop=0:bframes=0",
             str(tmp_path / f"{name}.mp4")],
            check=True, timeout=60,
        )  # fmt: skip
    (tmp_path / "bad.mp4").write_bytes(b"not a video")
    rtsp, api = _free_port(), _free_port()
    config = tmp_path / "cameras.yaml"
    config.write_text(V2_CONFIG.format(rtsp=rtsp, api=api, rtp=random.randrange(20000, 40000, 8)))
    state = tmp_path / "state"
    log_path = tmp_path / "run.log"

    def decodes(path: str) -> dict:
        # An operation succeeds once the publisher starts; it publishes a moment later.
        found: list[dict] = []

        def probe() -> bool:
            try:
                found.append(stream_format(f"rtsp://127.0.0.1:{rtsp}/{path}"))
            except subprocess.CalledProcessError:
                return False
            return True

        wait_until(probe, timeout=30)
        return found[-1]

    def keeps_playing(path: str, action: Callable[[], None]) -> None:
        """Run ``action`` while a reader of ``path`` stays connected and keeps decoding."""
        progress = tmp_path / f"{path.replace('/', '-')}.progress"
        progress.unlink(missing_ok=True)
        reader = subprocess.Popen(
            ["ffmpeg", "-v", "error", "-rtsp_transport", "tcp", "-i",
             f"rtsp://127.0.0.1:{rtsp}/{path}", "-f", "null", "-", "-progress", str(progress)],
            stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
        )  # fmt: skip
        try:
            wait_until(lambda: progress.exists() and _progress_frames(progress) > 25)
            action()
            mark = _progress_frames(progress)
            wait_until(lambda: _progress_frames(progress) > mark + 25)
            assert reader.poll() is None, f"the {path} reader was disconnected"
        finally:
            reader.terminate()
            reader.wait(timeout=10)

    with log_path.open("w") as log:
        engine = subprocess.Popen(
            [sys.executable, "-m", "vcam", "run", "-c", str(config)],
            env={**os.environ, "VCAM_STATE_DIR": str(state)},
            stdout=log, stderr=subprocess.STDOUT, cwd=tmp_path,
        )  # fmt: skip
        try:
            wait_until(
                lambda: any((state / "control").glob("*.json")) or engine.poll() is not None,
                timeout=60,
            )
            assert engine.poll() is None, log_path.read_text()
            descriptor = json.loads(next((state / "control").glob("*.json")).read_text())
            client = ControlClient(
                descriptor["endpoint"], token=read_token_file(Path(descriptor["token_file"]))
            )
            client.base_url = client.base_url.removesuffix("/api/v1") + "/api/v2"

            def ready() -> bool:
                try:
                    return bool(client.request("GET", "ready")["ready"])
                except ControlClientError as exc:
                    if exc.status != 503:
                        raise
                    return False

            def write(method: str, path: str, body=None, **query: str):
                suffix = "?" + "&".join(f"{k}={v}" for k, v in query.items()) if query else ""
                revision = client.request("GET", "config")["revision"]
                return client.request(method, path + suffix, body, revision=revision)

            def rejected(method: str, path: str, body=None, **query: str) -> ControlClientError:
                with pytest.raises(ControlClientError) as caught:
                    write(method, path, body, **query)
                return caught.value

            def apply(method: str, path: str, body=None, **query: str) -> None:
                client.wait(write(method, path, body, **query)["id"], timeout=90)
                wait_until(ready, timeout=60)

            wait_until(ready, timeout=60)
            capabilities = client.request("GET", "status")["capabilities"]
            assert {"v2-writes", "scene-actions", "scoped-apply", "camera-rejoin"} <= set(
                capabilities
            )

            def camera_status(camera_id: str) -> str:
                return client.request("GET", f"cameras/{camera_id}")["camera"]["state"]["status"]

            wait_until(lambda: camera_status("gate") == "running", timeout=60)
            assert client.request("GET", "cameras/gate")["camera"]["clock"] == "camera"
            assert decodes("gate/sub")["width"] == 160

            # A camera clock restarts on its own; other cameras keep playing.
            keeps_playing(
                "lobby/main", lambda: apply("POST", "cameras/gate/actions", {"action": "restart"})
            )
            wait_until(lambda: camera_status("gate") == "running", timeout=60)
            assert decodes("gate/ir")["codec_name"] == "h264"

            # A granular update leaves the file's comments in place.
            apply("PATCH", "cameras/lobby", {"name": "Lobby"})
            assert client.request("GET", "cameras/lobby")["camera"]["name"] == "Lobby"

            door = {
                "id": "door",
                "sensors": [{"id": "cam", "source": "door.mp4"}],
                "streams": [{"name": "main", "sensor": "cam"}],
            }
            before = config.read_text()
            plan = write("POST", "cameras", door, dry_run="true")
            assert not plan["disruptive"]
            assert {"id": "door", "effect": "add"} in plan["cameras"]
            assert config.read_text() == before
            apply("POST", "cameras", door)
            assert decodes("door/main")["codec_name"] == "h264"

            bad = {**door, "id": "bad", "sensors": [{"id": "cam", "source": "bad.mp4"}]}
            refused = rejected("POST", "cameras", bad)
            assert refused.status == 422 and refused.code == "admission_failed"
            assert {
                (r.get("camera"), r.get("stream"), r["code"]) for r in refused.details["reasons"]
            } == {("bad", "main", "unreadable_source")}

            # Forming a scene merges the clocks of gate and door, restarting
            # both though neither is edited, so it needs confirmation. Scoped
            # apply leaves lobby and the server playing.
            scene = {"cameras": ["gate", "door"]}
            refused = rejected("PUT", "scenes/entrance", scene)
            assert refused.status == 409 and refused.code == "disruption_required"
            plan = refused.details["plan"]
            effects = {c["id"]: c["effect"] for c in plan["cameras"]}
            assert effects == {"gate": "restart", "lobby": "none", "door": "restart"}
            assert {"id": "entrance", "effect": "form"} in plan["scenes"]
            assert {server["effect"] for server in plan["servers"]} == {"none"}
            keeps_playing(
                "lobby/main",
                lambda: apply("PUT", "scenes/entrance", scene, allow_disruption="true"),
            )

            def entrance() -> dict:
                return client.request("GET", "scenes/entrance")["scene"]["state"]

            wait_until(lambda: entrance()["status"] == "running", timeout=60)
            formed = entrance()
            assert len(formed["members"]) == 4
            assert formed["fps"] == 25 and formed["frame_count"] == 100
            for path in ("gate/main", "gate/sub", "gate/ir", "door/main", "lobby/main"):
                assert decodes(path)["codec_name"] == "h264", path

            # A scene member leaves and rejoins the running scene alone: gate
            # keeps playing and the scene keeps its epoch.
            def door_action(action: str) -> Callable[[], None]:
                return lambda: apply("POST", "cameras/door/actions", {"action": action})

            epoch = formed["epoch_ns"]
            keeps_playing("gate/main", door_action("stop"))
            wait_until(lambda: camera_status("door") == "stopped", timeout=30)
            assert entrance()["status"] == "running" and entrance()["epoch_ns"] == epoch
            keeps_playing("gate/main", door_action("start"))
            wait_until(lambda: camera_status("door") == "running", timeout=60)
            assert entrance()["status"] == "running" and entrance()["epoch_ns"] == epoch
            assert decodes("door/main")["codec_name"] == "h264"

            # The scene's clock acts without the rest of the engine; free
            # cameras act alone.
            def scene_action(action: str) -> Callable[[], None]:
                return lambda: apply("POST", "scenes/entrance/actions", {"action": action})

            keeps_playing("lobby/main", scene_action("stop"))
            assert entrance()["status"] == "stopped"
            assert camera_status("gate") == camera_status("door") == "stopped"
            keeps_playing("lobby/main", scene_action("start"))
            wait_until(lambda: entrance()["status"] == "running", timeout=60)
            started = entrance()["epoch_ns"]
            keeps_playing("lobby/main", scene_action("restart"))
            wait_until(lambda: entrance()["status"] == "running", timeout=60)
            assert epoch < started < entrance()["epoch_ns"]
            for path in ("gate/main", "door/main"):
                assert decodes(path)["codec_name"] == "h264", path
            apply("POST", "cameras/lobby/actions", {"action": "restart"})
            assert decodes("lobby/main")["codec_name"] == "h264"

            text = config.read_text()
            assert "# edited through /api/v2 by the live check" in text
            assert "# camera clock: two sensors" in text and "# no clock" in text
            assert "name: Lobby" in text and "id: door" in text and "id: entrance" in text
            assert "id: bad" not in text
        finally:
            engine.terminate()
            try:
                assert engine.wait(timeout=30) == 0, log_path.read_text()
            except subprocess.TimeoutExpired:
                engine.kill()
                engine.wait(timeout=5)
                raise
    assert not list((state / "control").glob("*.json"))


SENSOR_CONFIG = """\
version: 2
server: {{host: 127.0.0.1, rtsp_port: {rtsp}, api_port: {api}, rtp_port: {rtp}}}
cameras:
  - id: file
    sensors: [{{id: cam, source: clip.mp4}}]
    streams:
      - {{name: main, sensor: cam}}
      - {{name: sub, sensor: cam, mode: transcode, video: {{resolution: {sub}, gop: 25}}}}
  - id: relay
    sensors: [{{id: cam, source: "rtsp://127.0.0.1:{rtsp}/file/main"}}]
    streams:
      - {{name: main, sensor: cam}}
      - {{name: sub, sensor: cam, mode: transcode, video: {{resolution: 160x120, gop: 25}}}}
"""


def test_shared_sensor_runs_one_ffmpeg_and_one_upstream_session(tmp_path: Path) -> None:
    """Phase 2c: each sensor's streams come from one ffmpeg reading its source once."""
    import random

    from vcam.commands import ApplyCommand
    from vcam.config import parse_stack_text
    from vcam.mediamtx import MediaMTXClient

    if not shutil.which("ffmpeg") or not shutil.which("ffprobe"):
        pytest.fail("ffmpeg and ffprobe are required for VCAM_LIVE_TESTS=1")
    binary = resolve_binary(allow_download=False)
    subprocess.run(
        ["ffmpeg", "-nostdin", "-v", "error", "-f", "lavfi", "-i", "testsrc2=size=320x240:rate=25",
         "-frames:v", "100", "-c:v", "libx264", "-pix_fmt", "yuv420p",
         "-x264-params", "keyint=25:scenecut=0", str(tmp_path / "clip.mp4")],
        check=True, timeout=60,
    )  # fmt: skip
    rtsp, api, rtp = _free_port(), _free_port(), random.randrange(20000, 40000, 8)

    def stack(sub: str) -> CameraStack:
        text = SENSOR_CONFIG.format(rtsp=rtsp, api=api, rtp=rtp, sub=sub)
        return parse_stack_text(text, tmp_path / "cameras.yaml")

    supervisor = Supervisor(stack("160x120"), binary, work_dir=tmp_path / "work", verify=False)
    errors: list[Exception] = []

    def serve() -> None:
        try:
            supervisor.run()
        except Exception as exc:
            errors.append(exc)

    def state(name: str) -> dict:
        cameras = supervisor.health_snapshot()["cameras"]
        return next(camera for camera in cameras if camera["name"] == name)

    def width(path: str) -> int:
        found: list[int] = []

        def probe() -> bool:
            try:
                found.append(stream_format(f"rtsp://127.0.0.1:{rtsp}/{path}")["width"])
            except subprocess.CalledProcessError:
                return False
            return True

        wait_until(probe, timeout=45)
        return found[-1]

    thread = threading.Thread(target=serve, name="vcam-sensor-test")
    try:
        thread.start()
        wait_until(lambda: len(supervisor.runtimes) == 4)
        assert (width("file/main"), width("file/sub")) == (320, 160)
        assert (width("relay/main"), width("relay/sub")) == (320, 160)
        for camera in ("file", "relay"):
            main, sub = state(f"{camera}/main"), state(f"{camera}/sub")
            assert main["pid"] == sub["pid"] and main["pid"] is not None
            assert (main["mode"], sub["mode"]) == ("copy", "transcode")
        # Both relay streams come from one upstream session.
        upstream = supervisor.runtimes[0].instance.api_url
        wait_until(
            lambda: len(MediaMTXClient(upstream).list_paths()["file/main"]["readers"]) == 1,
            timeout=20,
        )

        # Editing one stream restarts its sensor's ffmpeg. The relay is not part
        # of the change; it reconnects on its own once its upstream is back.
        relay = supervisor.runtime_for((rtsp, "relay/main"))
        old = state("file/main")["pid"]
        result = supervisor.submit(ApplyCommand(stack("240x180"))).result(timeout=60)
        assert [c["name"] for c in result["plan"]["restarted"]] == ["file/main"]
        assert width("file/sub") == 240
        assert state("file/main")["pid"] == state("file/sub")["pid"] != old
        assert supervisor.runtime_for((rtsp, "relay/main")) is relay
        assert width("relay/sub") == 160
    finally:
        supervisor._stop.set()
        thread.join(timeout=20)
    assert not thread.is_alive()
    assert not errors, errors


PHASE2_CONFIG = """\
version: 2
server: {{host: 127.0.0.1, rtsp_port: {rtsp}, api_port: {api}, rtp_port: {rtp}}}
control: {{enabled: true, port: 0}}
cameras:
  - id: a
    sensors: [{{id: cam, source: a.mp4}}]
    streams: [{{name: main, sensor: cam}}]
  - id: b
    sensors: [{{id: cam, source: b.mp4}}]
    streams: [{{name: main, sensor: cam}}]
  - id: shared
    sensors: [{{id: cam, source: s.mp4}}]
    streams:
      - {{name: main, sensor: cam}}
      - {{name: sub, sensor: cam, mode: transcode, video: {{resolution: 160x120, gop: 25}}}}
scenes:
  - {{id: lane, cameras: [a, b]}}
"""


def test_scoped_apply_rejoin_and_shared_sensor_in_one_engine(tmp_path: Path) -> None:
    """Phase 2 together: a scene and a shared sensor change and act without touching each other."""
    import random
    import sys

    from vcam.control import read_token_file
    from vcam.control_client import ControlClient, ControlClientError

    if not shutil.which("ffmpeg") or not shutil.which("ffprobe"):
        pytest.fail("ffmpeg and ffprobe are required for VCAM_LIVE_TESTS=1")
    resolve_binary(allow_download=False)
    # Scene members must share fps and frame count and be closed-GOP H.264.
    for name, pattern in (
        ("a", "testsrc2"),
        ("a2", "smptebars"),
        ("b", "testsrc"),
        ("s", "rgbtestsrc"),
    ):
        subprocess.run(
            ["ffmpeg", "-nostdin", "-v", "error", "-f", "lavfi", "-i",
             f"{pattern}=size=320x240:rate=25", "-frames:v", "100", "-c:v", "libx264",
             "-pix_fmt", "yuv420p", "-x264-params", "keyint=25:scenecut=0:open-gop=0:bframes=0",
             str(tmp_path / f"{name}.mp4")],
            check=True, timeout=60,
        )  # fmt: skip
    rtsp, api = _free_port(), _free_port()
    config = tmp_path / "cameras.yaml"
    config.write_text(
        PHASE2_CONFIG.format(rtsp=rtsp, api=api, rtp=random.randrange(20000, 40000, 8))
    )
    state = tmp_path / "state"
    log_path = tmp_path / "run.log"

    def width(path: str) -> int:
        found: list[int] = []

        def probe() -> bool:
            try:
                found.append(stream_format(f"rtsp://127.0.0.1:{rtsp}/{path}")["width"])
            except subprocess.CalledProcessError:
                return False
            return True

        wait_until(probe, timeout=45)
        return found[-1]

    def keeps_playing(path: str, action: Callable[[], None]) -> None:
        """Run ``action`` while a reader of ``path`` stays connected and keeps decoding."""
        progress = tmp_path / f"{path.replace('/', '-')}.progress"
        progress.unlink(missing_ok=True)
        reader = subprocess.Popen(
            ["ffmpeg", "-v", "error", "-rtsp_transport", "tcp", "-i",
             f"rtsp://127.0.0.1:{rtsp}/{path}", "-f", "null", "-", "-progress", str(progress)],
            stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
        )  # fmt: skip
        try:
            wait_until(lambda: progress.exists() and _progress_frames(progress) > 25)
            action()
            mark = _progress_frames(progress)
            wait_until(lambda: _progress_frames(progress) > mark + 25)
            assert reader.poll() is None, f"the {path} reader was disconnected"
        finally:
            reader.terminate()
            reader.wait(timeout=10)

    with log_path.open("w") as log:
        engine = subprocess.Popen(
            [sys.executable, "-m", "vcam", "run", "-c", str(config)],
            env={**os.environ, "VCAM_STATE_DIR": str(state)},
            stdout=log, stderr=subprocess.STDOUT, cwd=tmp_path,
        )  # fmt: skip
        try:
            wait_until(
                lambda: any((state / "control").glob("*.json")) or engine.poll() is not None,
                timeout=60,
            )
            assert engine.poll() is None, log_path.read_text()
            descriptor = json.loads(next((state / "control").glob("*.json")).read_text())
            token = read_token_file(Path(descriptor["token_file"]))
            client = ControlClient(descriptor["endpoint"], token=token)
            v1 = ControlClient(descriptor["endpoint"], token=token)
            client.base_url = client.base_url.removesuffix("/api/v1") + "/api/v2"

            def ready() -> bool:
                try:
                    return bool(client.request("GET", "ready")["ready"])
                except ControlClientError as exc:
                    if exc.status != 503:
                        raise
                    return False

            def write(method: str, path: str, body=None, **query: str):
                suffix = "?" + "&".join(f"{k}={v}" for k, v in query.items()) if query else ""
                revision = client.request("GET", "config")["revision"]
                return client.request(method, path + suffix, body, revision=revision)

            def apply(method: str, path: str, body=None, **query: str) -> None:
                client.wait(write(method, path, body, **query)["id"], timeout=90)
                wait_until(ready, timeout=60)

            def status(camera_id: str) -> str:
                return client.request("GET", f"cameras/{camera_id}")["camera"]["state"]["status"]

            def lane() -> dict:
                return client.request("GET", "scenes/lane")["scene"]["state"]

            def pids() -> dict[str, int | None]:
                return {
                    c["name"]: (c["runtime"] or {}).get("pid")
                    for c in v1.request("GET", "cameras")["cameras"]
                }

            def shared_pid() -> int:
                found = pids()
                assert found["shared/main"] == found["shared/sub"] is not None, found
                return found["shared/main"]

            def effects(plan: dict) -> dict[str, str]:
                return {c["id"]: c["effect"] for c in plan["cameras"]}

            wait_until(ready, timeout=60)
            capabilities = client.request("GET", "status")["capabilities"]
            assert {"scoped-apply", "camera-rejoin", "shared-pipeline"} <= set(capabilities)
            wait_until(lambda: lane()["status"] == "running", timeout=60)
            assert (width("shared/main"), width("shared/sub")) == (320, 160)
            pid, epoch = shared_pid(), lane()["epoch_ns"]

            # 2a + 2c: editing a stream of the shared sensor restarts that
            # sensor alone; the scene keeps its epoch.
            edited = {
                "id": "shared",
                "sensors": [{"id": "cam", "source": "s.mp4"}],
                "streams": [
                    {"name": "main", "sensor": "cam"},
                    {"name": "sub", "sensor": "cam", "mode": "transcode",
                     "video": {"resolution": "240x180", "gop": 25}},
                ],
            }  # fmt: skip
            plan = write("PUT", "cameras/shared", edited, dry_run="true")
            assert not plan["disruptive"], plan
            assert effects(plan) == {"a": "none", "b": "none", "shared": "restart"}
            assert {"id": "lane", "effect": "none"} in plan["scenes"]
            keeps_playing("a/main", lambda: apply("PUT", "cameras/shared", edited))
            assert width("shared/sub") == 240
            assert shared_pid() != pid
            assert lane()["status"] == "running" and lane()["epoch_ns"] == epoch
            pid = shared_pid()

            # 2b + 2c: a scene member leaves and rejoins; the shared sensor's
            # ffmpeg is not touched.
            def act(camera_id: str, action: str) -> Callable[[], None]:
                return lambda: apply("POST", f"cameras/{camera_id}/actions", {"action": action})

            keeps_playing("shared/sub", act("b", "stop"))
            wait_until(lambda: status("b") == "stopped", timeout=30)
            keeps_playing("shared/sub", act("b", "start"))
            wait_until(lambda: status("b") == "running", timeout=60)
            assert lane()["status"] == "running" and lane()["epoch_ns"] == epoch
            assert shared_pid() == pid

            # A camera action on the shared sensor stops and starts both of its
            # streams together; the scene keeps playing.
            keeps_playing("a/main", act("shared", "stop"))
            wait_until(lambda: status("shared") == "stopped", timeout=30)
            assert pids()["shared/main"] is None and pids()["shared/sub"] is None
            keeps_playing("a/main", act("shared", "start"))
            wait_until(lambda: status("shared") == "running", timeout=60)
            assert (width("shared/main"), width("shared/sub")) == (320, 240)
            assert lane()["epoch_ns"] == epoch
            pid = shared_pid()

            # 2a: changing a scene member re-forms the scene on a new epoch,
            # restarting its other member; the shared sensor keeps playing.
            member = {
                "id": "a",
                "sensors": [{"id": "cam", "source": "a2.mp4"}],
                "streams": [{"name": "main", "sensor": "cam"}],
            }
            with pytest.raises(ControlClientError) as caught:
                write("PUT", "cameras/a", member)
            assert caught.value.status == 409 and caught.value.code == "disruption_required"
            plan = caught.value.details["plan"]
            assert effects(plan) == {"a": "restart", "b": "restart", "shared": "none"}
            assert {"id": "lane", "effect": "reform"} in plan["scenes"]
            keeps_playing(
                "shared/sub",
                lambda: apply("PUT", "cameras/a", member, allow_disruption="true"),
            )
            wait_until(lambda: lane()["status"] == "running", timeout=60)
            assert lane()["epoch_ns"] > epoch
            assert shared_pid() == pid
            assert width("a/main") == 320 and width("b/main") == 320
        finally:
            engine.terminate()
            try:
                assert engine.wait(timeout=30) == 0, log_path.read_text()
            except subprocess.TimeoutExpired:
                engine.kill()
                engine.wait(timeout=5)
                raise
    assert not list((state / "control").glob("*.json"))


def test_assets_probe_real_files_for_scene_eligibility(tmp_path: Path) -> None:
    """Phase 3a: a closed-GOP H.264 clip can play on a clock; an MPEG-4 clip cannot."""
    from vcam import assets

    if not shutil.which("ffmpeg") or not shutil.which("ffprobe"):
        pytest.fail("ffmpeg and ffprobe are required for VCAM_LIVE_TESTS=1")
    pytest.importorskip("av")
    media = tmp_path / "media"
    media.mkdir()
    for name, codec in (
        ("closed.mp4", ["libx264", "-x264-params", "keyint=25:scenecut=0:open-gop=0:bframes=0"]),
        ("legacy.mp4", ["mpeg4"]),
    ):
        subprocess.run(
            ["ffmpeg", "-nostdin", "-v", "error", "-f", "lavfi", "-i",
             "testsrc2=size=320x240:rate=25", "-frames:v", "100", "-pix_fmt", "yuv420p",
             "-c:v", *codec, str(media / name)],
            check=True, timeout=60,
        )  # fmt: skip
    roots = assets.media_roots(["media"], tmp_path)
    assert [e["name"] for e in assets.list_directory(roots, "media")["entries"]] == [
        "closed.mp4",
        "legacy.mp4",
    ]
    closed = assets.probe_asset(roots, "media", "closed.mp4", "ffprobe")
    assert closed["source"] == "media/closed.mp4"
    assert closed["media"]["codec"] == "h264" and closed["media"]["width"] == 320
    assert closed["scene"] == {"eligible": True, "fps": 25.0, "frame_count": 100}
    legacy = assets.probe_asset(roots, "media", "legacy.mp4", "ffprobe")
    assert legacy["media"]["codec"] == "mpeg4"
    assert legacy["scene"] == {
        "eligible": False,
        "code": "not_h264",
        "reason": "H.264 video is required",
    }


def test_shared_timeline_replay_decodes_after_a_late_join(tmp_path: Path) -> None:
    """Phase 3b: a reader joining a shared replay mid-loop decodes from its first packet."""
    from vcam import replay_source
    from vcam.pcap import PcapWriter
    from vcam.rtsp_replay import ReplayServer

    if not shutil.which("ffmpeg"):
        pytest.fail("ffmpeg is required for VCAM_LIVE_TESTS=1")
    # Record two seconds of real H.264 RTP (an IDR every 0.4 s) into a capture.
    receiver = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
    receiver.bind(("127.0.0.1", 0))
    receiver.settimeout(0.5)
    port = receiver.getsockname()[1]
    sdp = tmp_path / "camera.sdp"
    sender = subprocess.Popen(
        ["ffmpeg", "-nostdin", "-v", "error", "-re", "-f", "lavfi", "-i",
         "testsrc2=size=320x240:rate=25", "-frames:v", "50", "-pix_fmt", "yuv420p",
         "-c:v", "libx264", "-x264-params", "keyint=10:scenecut=0:bframes=0:repeat-headers=1",
         "-f", "rtp", "-sdp_file", str(sdp), f"rtp://127.0.0.1:{port}"],
    )  # fmt: skip
    datagrams: list[tuple[float, bytes]] = []
    try:
        while True:
            try:
                datagrams.append((time.time(), receiver.recv(65536)))
            except TimeoutError:
                if sender.poll() is not None:
                    break
    finally:
        sender.wait(timeout=30)
        receiver.close()
    assert sender.returncode == 0 and len(datagrams) > 50
    capture = tmp_path / "camera.pcap"
    with PcapWriter(capture) as writer:
        for ts, data in datagrams:
            writer.write_udp(data, ts, src=("192.168.1.10", 40000), dst=("192.168.1.50", 60000))
    source = replay_source.load(capture, sdp_override=sdp)
    assert 1.0 < source.loop_period() < 2.5  # -re bursts the first frames

    server = ReplayServer(
        source, host="127.0.0.1", port=0, path="lane", epoch_ns=time.monotonic_ns()
    )
    server.start()
    try:
        time.sleep(source.loop_period() * 0.55)  # Mid-loop, most likely between keyframes.
        decoded = subprocess.run(
            ["ffmpeg", "-nostdin", "-v", "error", "-rtsp_transport", "tcp", "-i",
             server.rtsp_url(), "-frames:v", "30", "-f", "framemd5", "-"],
            capture_output=True, text=True, timeout=30,
        )  # fmt: skip
    finally:
        server.shutdown()
    frames = [line for line in decoded.stdout.splitlines() if line and not line.startswith("#")]
    assert decoded.returncode == 0, decoded.stderr
    assert len(frames) == 30
    # Starting on an IDR with its parameter sets means no decode errors at all.
    assert decoded.stderr == ""


SCENE_REPLAY_CONFIG = """\
version: 2
server: {{host: 127.0.0.1, rtsp_port: {rtsp}, api_port: {api}, rtp_port: {rtp}}}
cameras:
  - id: front
    sensors: [{{id: cam, source: clip.mp4}}]
    streams: [{{name: main, sensor: cam}}]
replays:
  - {{id: rear, source: rear.pcap, sdp: rear.sdp, port: {replay}}}
scenes:
  - {{id: lane, cameras: [front], replays: [rear]}}
"""


def test_scene_replay_plays_on_the_camera_clock(tmp_path: Path) -> None:
    """Phase 3b: a replay in a scene loops on its cameras' epoch and joins late readers cleanly."""
    import random

    from vcam import replay_source
    from vcam.commands import ClockCommand
    from vcam.config import parse_stack_text
    from vcam.pcap import PcapWriter
    from vcam.replay_timeline import scene_loop_length

    if not shutil.which("ffmpeg") or not shutil.which("ffprobe"):
        pytest.fail("ffmpeg and ffprobe are required for VCAM_LIVE_TESTS=1")
    pytest.importorskip("av")
    binary = resolve_binary(allow_download=False)
    x264 = "keyint=10:scenecut=0:open-gop=0:bframes=0:repeat-headers=1"
    # The camera: a two-second clip, 50 frames at 25 fps.
    subprocess.run(
        ["ffmpeg", "-nostdin", "-v", "error", "-f", "lavfi", "-i", "testsrc2=size=320x240:rate=25",
         "-frames:v", "50", "-pix_fmt", "yuv420p", "-c:v", "libx264", "-x264-params", x264,
         str(tmp_path / "clip.mp4")],
        check=True, timeout=60,
    )  # fmt: skip
    # The replay: a capture of the same length, cut from the steady part of a live RTP stream.
    receiver = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
    receiver.bind(("127.0.0.1", 0))
    receiver.settimeout(0.5)
    sender = subprocess.Popen(
        ["ffmpeg", "-nostdin", "-v", "error", "-re", "-f", "lavfi", "-i",
         "testsrc2=size=320x240:rate=25", "-frames:v", "120", "-pix_fmt", "yuv420p",
         "-c:v", "libx264", "-x264-params", x264, "-f", "rtp",
         "-sdp_file", str(tmp_path / "rear.sdp"), f"rtp://127.0.0.1:{receiver.getsockname()[1]}"],
    )  # fmt: skip
    datagrams: list[tuple[float, bytes]] = []
    try:
        while True:
            try:
                datagrams.append((time.time(), receiver.recv(65536)))
            except TimeoutError:
                if sender.poll() is not None:
                    break
    finally:
        sender.wait(timeout=30)
        receiver.close()
    first = int.from_bytes(datagrams[0][1][4:8], "big")
    with PcapWriter(tmp_path / "rear.pcap") as writer:
        for ts, data in datagrams:
            frame = (int.from_bytes(data[4:8], "big") - first) // 3600
            if 50 <= frame < 100:  # Frame 50 is an IDR (keyint=10).
                writer.write_udp(data, ts, src=("192.168.1.10", 40000), dst=("192.168.1.50", 60000))
    capture = replay_source.load(tmp_path / "rear.pcap", sdp_override=tmp_path / "rear.sdp")
    assert abs(scene_loop_length(capture) - 2.0) <= 0.04

    rtsp, api, replay_port = _free_port(), _free_port(), _free_port()
    text = SCENE_REPLAY_CONFIG.format(
        rtsp=rtsp, api=api, rtp=random.randrange(20000, 40000, 8), replay=replay_port
    )
    stack = parse_stack_text(text, tmp_path / "cameras.yaml")
    assert [r.sync_group for r in stack.replays] == ["lane"]
    supervisor = Supervisor(stack, binary, work_dir=tmp_path / "work", verify=False)
    errors: list[Exception] = []

    def serve() -> None:
        try:
            supervisor.run()
        except Exception as exc:
            errors.append(exc)

    thread = threading.Thread(target=serve, name="vcam-scene-replay-test")
    try:
        thread.start()
        wait_until(
            lambda: (
                bool(supervisor.sync_groups)
                and bool(supervisor.sync_groups[0].epoch_ns)
                and bool(supervisor.replays)
                and supervisor.replays[0].process.running
            )
        )
        group, replay = supervisor.sync_groups[0], supervisor.replays[0]
        command = replay.process.command
        # Loop 0 of the replay starts with frame 0 of the camera clock.
        lead_ns = round(group.lead * 1_000_000_000 / 25)
        assert int(command[command.index("--epoch-ns") + 1]) == group.epoch_ns + lead_ns
        assert float(command[command.index("--loop-period") + 1]) == 2.0

        def camera_up() -> bool:
            try:
                return stream_format(f"rtsp://127.0.0.1:{rtsp}/front/main")["width"] == 320
            except subprocess.CalledProcessError:
                return False

        wait_until(camera_up, timeout=45)
        wait_until(lambda: _port_open(replay_port), timeout=15)
        time.sleep(1.1)  # Mid-loop, between keyframes.
        decoded = subprocess.run(
            ["ffmpeg", "-nostdin", "-v", "error", "-rtsp_transport", "tcp", "-i",
             f"rtsp://127.0.0.1:{replay_port}/rear", "-frames:v", "30", "-f", "framemd5", "-"],
            capture_output=True, text=True, timeout=30,
        )  # fmt: skip
        frames = [line for line in decoded.stdout.splitlines() if line and line[0] != "#"]
        assert decoded.returncode == 0, decoded.stderr
        assert len(frames) == 30 and decoded.stderr == ""
        health = supervisor.health_snapshot()["replays"][0]
        assert health["sync_group"] == "lane" and not health["held"]

        # Stopping the scene stops its replay; starting it moves the replay to the new epoch.
        supervisor.submit(ClockCommand(("lane",), "stop")).result(timeout=30)
        assert replay.process.held and not replay.process.running
        old_epoch = group.epoch_ns
        supervisor.submit(ClockCommand(("lane",), "start")).result(timeout=60)
        assert group.epoch_ns and group.epoch_ns != old_epoch
        assert replay.process.running and not replay.process.held
        command = replay.process.command
        assert int(command[command.index("--epoch-ns") + 1]) == group.epoch_ns + lead_ns
    finally:
        supervisor._stop.set()
        thread.join(timeout=20)
    assert not thread.is_alive()
    assert not errors, errors


def _port_open(port: int) -> bool:
    try:
        with socket.create_connection(("127.0.0.1", port), timeout=0.5):
            return True
    except OSError:
        return False


SYNC_TRANSCODE_CONFIG = """\
version: 2
server: {{host: 127.0.0.1, rtsp_port: {rtsp}, api_port: {api}, rtp_port: {rtp}}}
cameras:
  - id: gate
    sensors:
      - {{id: visible, source: clip.mp4}}
      - {{id: thermal, source: clip.mp4, simulation: {{mode: blackout}}}}
    streams:
      - {{name: main, sensor: visible}}
      - name: sub
        sensor: visible
        mode: transcode
        video: {{resolution: 160x120, bitrate: 300k}}
      - {{name: ir, sensor: thermal}}
"""


def test_sync_transcode_renders_streams_on_the_camera_clock(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Phase 4: a transcoded stream and an effect play frame-locked from cached renders."""
    import random

    from vcam.config import parse_stack_text

    if not shutil.which("ffmpeg") or not shutil.which("ffprobe"):
        pytest.fail("ffmpeg and ffprobe are required for VCAM_LIVE_TESTS=1")
    pytest.importorskip("av")
    binary = resolve_binary(allow_download=False)  # From the real cache, before moving it.
    monkeypatch.setenv("VCAM_CACHE_DIR", str(tmp_path / "cache"))
    subprocess.run(
        ["ffmpeg", "-nostdin", "-v", "error", "-f", "lavfi", "-i", "testsrc2=size=320x240:rate=25",
         "-frames:v", "50", "-pix_fmt", "yuv420p", "-c:v", "libx264", "-x264-params",
         "keyint=10:scenecut=0:open-gop=0:bframes=0", str(tmp_path / "clip.mp4")],
        check=True, timeout=60,
    )  # fmt: skip
    rtsp, api = _free_port(), _free_port()
    text = SYNC_TRANSCODE_CONFIG.format(rtsp=rtsp, api=api, rtp=random.randrange(20000, 40000, 8))
    stack = parse_stack_text(text, tmp_path / "cameras.yaml")
    assert {c.sync_group for c in stack.cameras} == {"gate"}
    supervisor = Supervisor(stack, binary, work_dir=tmp_path / "work", verify=False)
    errors: list[Exception] = []

    def serve() -> None:
        try:
            supervisor.run()
        except Exception as exc:
            errors.append(exc)

    thread = threading.Thread(target=serve, name="vcam-sync-transcode-test")
    try:
        thread.start()
        wait_until(
            lambda: bool(supervisor.sync_groups) and bool(supervisor.sync_groups[0].epoch_ns)
        )
        group = supervisor.sync_groups[0]
        assert sorted(m.name for m in group.members) == ["gate/ir", "gate/main", "gate/sub"]
        # Each rendered stream is its own cached render; the copy stream is the source.
        renders = sorted((tmp_path / "cache" / "renders").glob("*.mp4"))
        assert len(renders) == 2
        sources = {m.name: m.source.path for m in group.members}
        assert sources["gate/main"] == (tmp_path / "clip.mp4").resolve()
        assert {sources["gate/sub"], sources["gate/ir"]} == {r.resolve() for r in renders}

        def width(path: str) -> int | None:
            try:
                return int(stream_format(f"rtsp://127.0.0.1:{rtsp}/{path}")["width"])
            except subprocess.CalledProcessError:
                return None

        wait_until(lambda: width("gate/main") == 320, timeout=45)
        assert width("gate/sub") == 160
        assert width("gate/ir") == 320
        time.sleep(0.5)  # Join mid-loop, between keyframes.
        decoded = subprocess.run(
            ["ffmpeg", "-nostdin", "-v", "error", "-rtsp_transport", "tcp", "-i",
             f"rtsp://127.0.0.1:{rtsp}/gate/sub", "-frames:v", "20", "-f", "framemd5", "-"],
            capture_output=True, text=True, timeout=30,
        )  # fmt: skip
        frames = [line for line in decoded.stdout.splitlines() if line and line[0] != "#"]
        assert decoded.returncode == 0, decoded.stderr
        assert len(frames) == 20 and decoded.stderr == ""

        # The blackout render is black: its luma stays near 0, the test pattern's does not.
        def luma(path: str) -> float:
            picture = subprocess.run(
                ["ffmpeg", "-nostdin", "-v", "error", "-rtsp_transport", "tcp", "-i",
                 f"rtsp://127.0.0.1:{rtsp}/{path}", "-frames:v", "1", "-pix_fmt", "gray",
                 "-f", "rawvideo", "-"],
                capture_output=True, timeout=30, check=True,
            ).stdout  # fmt: skip
            return sum(picture) / len(picture)

        assert luma("gate/ir") < 20 < luma("gate/main")
        health = supervisor.health_snapshot()["cameras"]
        modes = {entry["name"]: entry["mode"] for entry in health}
        assert modes == {"gate/main": "copy", "gate/sub": "transcode", "gate/ir": "transcode"}
    finally:
        supervisor._stop.set()
        thread.join(timeout=20)
    assert not thread.is_alive()
    assert not errors, errors


ENCODER_AUTO_CONFIG = """\
version: 2
server: {{host: 127.0.0.1, rtsp_port: {rtsp}, api_port: {api}, rtp_port: {rtp}}}
cameras:
  - id: desk
    sensors: [{{id: cam, source: clip.mp4}}]
    streams:
      - {{name: main, sensor: cam, mode: transcode, video: {{encoder: auto, bitrate: 1M}}}}
      - {{name: sub, sensor: cam, mode: transcode, video: {{resolution: 160x120, bitrate: 300k}}}}
"""


def test_encoder_auto_publishes_with_the_detected_encoder(tmp_path: Path) -> None:
    """Device cameras step 1: detection on the host, and `auto` on a transcoded stream."""
    import random

    from vcam import encoders
    from vcam.config import parse_stack_text
    from vcam.models import VideoCodec

    if not shutil.which("ffmpeg") or not shutil.which("ffprobe"):
        pytest.fail("ffmpeg and ffprobe are required for VCAM_LIVE_TESTS=1")
    detection = encoders.configure("ffmpeg").refresh()
    assert detection.usable("libx264") is True
    if platform.system() == "Darwin":
        assert detection.usable("h264_videotoolbox") is True
    expected = detection.auto(VideoCodec.H264)
    binary = resolve_binary(allow_download=False)
    subprocess.run(
        ["ffmpeg", "-nostdin", "-v", "error", "-f", "lavfi", "-i", "testsrc2=size=320x240:rate=25",
         "-t", "4", "-pix_fmt", "yuv420p", "-c:v", "mpeg4", str(tmp_path / "clip.mp4")],
        check=True, timeout=60,
    )  # fmt: skip
    rtsp, api = _free_port(), _free_port()
    text = ENCODER_AUTO_CONFIG.format(rtsp=rtsp, api=api, rtp=random.randrange(20000, 40000, 8))
    stack = parse_stack_text(text, tmp_path / "cameras.yaml")
    supervisor = Supervisor(stack, binary, work_dir=tmp_path / "work", verify=False)
    errors: list[Exception] = []

    def serve() -> None:
        try:
            supervisor.run()
        except Exception as exc:
            errors.append(exc)

    thread = threading.Thread(target=serve, name="vcam-encoder-auto-test")
    try:
        thread.start()

        def width(path: str) -> int | None:
            try:
                return int(stream_format(f"rtsp://127.0.0.1:{rtsp}/{path}")["width"])
            except subprocess.CalledProcessError:
                return None

        wait_until(lambda: width("desk/main") == 320, timeout=45)
        assert width("desk/sub") == 160
        health = {entry["name"]: entry for entry in supervisor.health_snapshot()["cameras"]}
        assert health["desk/main"]["encoder"] == expected
        assert health["desk/sub"]["encoder"] == "libx264"
    finally:
        supervisor._stop.set()
        thread.join(timeout=20)
    assert not thread.is_alive()
    assert not errors, errors


DEVICE_CONFIG = """\
version: 2
server: {{host: 127.0.0.1, rtsp_port: {rtsp}, api_port: {api}, rtp_port: {rtp}}}
devices: {{enabled: true}}
cameras:
  - id: desk
    sensors: [{{id: cam, source: "device://test-pattern", format: {{resolution: 1280x720}}}}]
    streams:
      - {{name: main, sensor: cam}}
      - {{name: sub, sensor: cam, video: {{resolution: 640x360}}}}
"""


def test_device_camera_publishes_main_and_sub_and_waits_for_an_unplugged_device(
    tmp_path: Path,
) -> None:
    """The test backend's device, through one ffmpeg, then unplugged and plugged again."""
    import random

    from vcam import devices
    from vcam.config import parse_stack_text

    class Pluggable(devices.PatternBackend):
        attached = True

        def list_devices(self) -> list[devices.Device]:
            return super().list_devices() if self.attached else []

    backend = Pluggable()
    before = devices.current()
    host = devices.Devices(backend)
    binary = resolve_binary(allow_download=False)
    rtsp, api = _free_port(), _free_port()
    text = DEVICE_CONFIG.format(rtsp=rtsp, api=api, rtp=random.randrange(20000, 40000, 8))
    stack = parse_stack_text(text, tmp_path / "cameras.yaml")
    supervisor = Supervisor(stack, binary, work_dir=tmp_path / "work", verify=False)
    devices.use(host)
    original = devices.configure
    devices.configure = lambda ffmpeg: host  # type: ignore[assignment]
    errors: list[Exception] = []

    def serve() -> None:
        try:
            supervisor.run()
        except Exception as exc:
            errors.append(exc)

    def size(path: str) -> tuple[int, int] | None:
        try:
            found = stream_format(f"rtsp://127.0.0.1:{rtsp}/{path}")
        except subprocess.CalledProcessError:
            return None
        return int(found["width"]), int(found["height"])

    def health() -> dict[str, dict]:
        return {entry["name"]: entry for entry in supervisor.health_snapshot()["cameras"]}

    thread = threading.Thread(target=serve, name="vcam-device-test")
    try:
        thread.start()
        wait_until(lambda: size("desk/main") == (1280, 720), timeout=45)
        assert size("desk/sub") == (640, 360)
        assert health()["desk/main"]["mode"] == "transcode"
        assert health()["desk/main"]["encoder"] == devices_auto()
        (runtime,) = {id(r.process): r for r in supervisor.runtimes}.values()
        publisher = runtime.process
        backend.attached = False
        assert publisher.process is not None
        publisher.process.kill()  # what unplugging does to ffmpeg
        wait_until(lambda: getattr(publisher, "reason", None) == "device_unavailable", 30)
        assert health()["desk/main"]["state"] == "waiting-for-source"
        assert publisher.last_error == "the device is not attached"
        backend.attached = True
        wait_until(lambda: size("desk/main") == (1280, 720), timeout=60)
    finally:
        supervisor._stop.set()
        thread.join(timeout=20)
        devices.configure = original  # type: ignore[assignment]
        devices.use(before)
    assert not thread.is_alive()
    assert not errors, errors


def devices_auto() -> str:
    from vcam import encoders
    from vcam.models import VideoCodec

    return encoders.configure("ffmpeg").detection().auto(VideoCodec.H264)


CREDENTIALS_CONFIG = """\
version: 2
server: {{host: 127.0.0.1, rtsp_port: {rtsp}, api_port: {api}, rtp_port: {rtp}}}
control: {{enabled: true, port: 0}}
cameras:
  - id: gate
    auth: {{username: op, password: pw1}}
    sensors: [{{id: cam, source: gate.mp4}}]
    streams: [{{name: main, sensor: cam}}, {{name: sub, sensor: cam}}]
  - id: yard
    sensors: [{{id: cam, source: yard.mp4}}]
    streams: [{{name: main, sensor: cam}}]
"""


def test_camera_credentials_change_on_a_running_engine(tmp_path: Path) -> None:
    """Phase 5a: a camera's own credentials, rotated and dropped while it publishes."""
    import random
    import sys

    from vcam.control import read_token_file
    from vcam.control_client import ControlClient, ControlClientError

    if not shutil.which("ffmpeg") or not shutil.which("ffprobe"):
        pytest.fail("ffmpeg and ffprobe are required for VCAM_LIVE_TESTS=1")
    resolve_binary(allow_download=False)
    for name in ("gate", "yard"):
        subprocess.run(
            ["ffmpeg", "-nostdin", "-v", "error", "-f", "lavfi", "-i",
             "testsrc2=size=320x240:rate=25", "-frames:v", "100", "-c:v", "libx264",
             "-pix_fmt", "yuv420p", str(tmp_path / f"{name}.mp4")],
            check=True, timeout=60,
        )  # fmt: skip
    rtsp, api = _free_port(), _free_port()
    config = tmp_path / "cameras.yaml"
    config.write_text(
        CREDENTIALS_CONFIG.format(rtsp=rtsp, api=api, rtp=random.randrange(20000, 40000, 8))
    )
    state = tmp_path / "state"
    log_path = tmp_path / "run.log"

    def url(path: str, login: str = "") -> str:
        return f"rtsp://{login + '@' if login else ''}127.0.0.1:{rtsp}/{path}"

    def readable(path: str, login: str = "") -> bool:
        try:
            stream_format(url(path, login))
        except subprocess.CalledProcessError:
            return False
        return True

    def reader(path: str, login: str = "") -> tuple[subprocess.Popen, Path]:
        progress = tmp_path / f"{path.replace('/', '-')}-{login or 'anonymous'}.progress"
        process = subprocess.Popen(
            ["ffmpeg", "-v", "error", "-rtsp_transport", "tcp", "-i", url(path, login),
             "-f", "null", "-", "-progress", str(progress)],
            stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
        )  # fmt: skip
        wait_until(lambda: progress.exists() and _progress_frames(progress) > 25)
        return process, progress

    with log_path.open("w") as log:
        engine = subprocess.Popen(
            [sys.executable, "-m", "vcam", "run", "-c", str(config)],
            env={**os.environ, "VCAM_STATE_DIR": str(state)},
            stdout=log, stderr=subprocess.STDOUT, cwd=tmp_path,
        )  # fmt: skip
        readers: list[subprocess.Popen] = []
        try:
            wait_until(
                lambda: any((state / "control").glob("*.json")) or engine.poll() is not None,
                timeout=60,
            )
            assert engine.poll() is None, log_path.read_text()
            descriptor = json.loads(next((state / "control").glob("*.json")).read_text())
            client = ControlClient(
                descriptor["endpoint"], token=read_token_file(Path(descriptor["token_file"]))
            )
            client.base_url = client.base_url.removesuffix("/api/v1") + "/api/v2"

            def ready() -> bool:
                try:
                    return bool(client.request("GET", "ready")["ready"])
                except ControlClientError as exc:
                    if exc.status != 503:
                        raise
                    return False

            def patch_gate(body: dict) -> dict:
                revision = client.request("GET", "config")["revision"]
                operation = client.request("PATCH", "cameras/gate", body, revision=revision)
                return client.wait(operation["id"], timeout=60)

            def generations() -> list:
                camera = client.request("GET", "cameras/gate")["camera"]
                return [stream["generation"] for stream in camera["state"]["streams"]]

            wait_until(ready, timeout=60)
            assert "camera-credentials" in client.request("GET", "status")["capabilities"]
            assert client.request("GET", "cameras/gate")["camera"]["auth"] == {"username": "op"}
            wait_until(lambda: readable("gate/sub", "op:pw1"), timeout=60)
            assert readable("gate/main", "op:pw1") and readable("yard/main")
            assert not readable("gate/main") and not readable("gate/main", "op:pw2")
            assert "pw1" not in json.dumps(client.request("GET", "urls"))

            gate, _ = reader("gate/main", "op:pw1")
            yard, yard_progress = reader("yard/main")
            readers += [gate, yard]
            before = generations()
            assert None not in before
            operation = patch_gate({"auth": {"username": "op", "password": "pw2"}})
            assert operation["status"] == "succeeded", operation
            # The gate reader is disconnected; the publisher and other readers carry on.
            wait_until(lambda: gate.poll() is not None, timeout=20)
            mark = _progress_frames(yard_progress)
            wait_until(lambda: _progress_frames(yard_progress) > mark + 25)
            assert yard.poll() is None, "the yard reader was disconnected"
            assert generations() == before, "the gate streams restarted"
            assert readable("gate/main", "op:pw2") and not readable("gate/main", "op:pw1")

            operation = patch_gate({"auth": None})
            assert operation["status"] == "succeeded", operation
            assert readable("gate/sub") and generations() == before
            assert "auth" not in config.read_text()
        finally:
            for process in readers:
                if process.poll() is None:
                    process.terminate()
                    process.wait(timeout=10)
            engine.terminate()
            try:
                assert engine.wait(timeout=30) == 0, log_path.read_text()
            except subprocess.TimeoutExpired:
                engine.kill()
                engine.wait(timeout=5)
                raise
    assert not list((state / "control").glob("*.json"))


INGEST_CONFIG = """\
version: 2
server: {{host: 127.0.0.1, rtsp_port: {rtsp}, api_port: {api}, rtp_port: {rtp}}}
control: {{enabled: true, port: 0}}
cameras: []
"""


def test_simulator_feed_is_listed_announced_and_played(tmp_path: Path) -> None:
    """Input catalog step 3: a publisher on the ingest is a feed, and a camera relays it."""
    import random
    import sys

    from vcam.control import read_token_file
    from vcam.control_client import ControlClientError
    from vcam.control_client_v2 import ControlClientV2

    if not shutil.which("ffmpeg") or not shutil.which("ffprobe"):
        pytest.fail("ffmpeg and ffprobe are required for VCAM_LIVE_TESTS=1")
    resolve_binary(allow_download=False)
    rtsp, api, ingest_port = _free_port(), _free_port(), _free_port()
    config = tmp_path / "cameras.yaml"
    config.write_text(
        INGEST_CONFIG.format(rtsp=rtsp, api=api, rtp=random.randrange(20000, 40000, 8))
    )
    state = tmp_path / "state"
    log_path = tmp_path / "run.log"
    publisher: subprocess.Popen | None = None

    with log_path.open("w") as log:
        engine = subprocess.Popen(
            [sys.executable, "-m", "vcam", "run", "-c", str(config)],
            env={**os.environ, "VCAM_STATE_DIR": str(state)},
            stdout=log, stderr=subprocess.STDOUT, cwd=tmp_path,
        )  # fmt: skip
        try:
            wait_until(
                lambda: any((state / "control").glob("*.json")) or engine.poll() is not None,
                timeout=60,
            )
            assert engine.poll() is None, log_path.read_text()
            descriptor = json.loads(next((state / "control").glob("*.json")).read_text())
            token = read_token_file(Path(descriptor["token_file"]))
            client = ControlClientV2.connect(descriptor["endpoint"], token=token)

            def ready() -> bool:
                try:
                    return bool(client.http.request("GET", "ready")["ready"])
                except ControlClientError as exc:
                    if exc.status != 503:
                        raise
                    return False

            wait_until(ready, timeout=60)
            client.require("ingest-feeds")
            assert client.ingest() == {"enabled": False, "feeds": []}

            # Turning the ingest on restarts the engine, and the plan says so.
            assert client.put_ingest(rtsp_port=ingest_port, dry_run=True)["disruptive"]
            with pytest.raises(ControlClientError) as refused:
                client.put_ingest(rtsp_port=ingest_port)
            assert refused.value.code == "disruption_required"
            turned_on = client.put_ingest(rtsp_port=ingest_port, allow_disruption=True, timeout=90)
            assert turned_on["status"] == "succeeded", turned_on
            wait_until(ready, timeout=60)
            quiet = client.ingest()
            assert quiet["publish_url"] == f"rtsp://sim@127.0.0.1:{ingest_port}/sim/<camera-id>"
            assert quiet["feeds"] == [] and not quiet["password_set"]

            announced: list[dict] = []

            def follow() -> None:
                listener = ControlClientV2.connect(descriptor["endpoint"], token=token)
                with contextlib.suppress(ControlClientError):
                    for event in listener.events():
                        if event.event == "ingest":
                            announced.append({k: event.data[k] for k in ("id", "ready")})

            threading.Thread(target=follow, daemon=True).start()

            def feed() -> dict | None:
                feeds = client.ingest()["feeds"]
                return next((f for f in feeds if f["id"] == "anpr-front"), None)

            publisher = subprocess.Popen(
                ["ffmpeg", "-nostdin", "-v", "error", "-re", "-f", "lavfi", "-i",
                 "testsrc2=size=320x240:rate=25", "-c:v", "libx264", "-pix_fmt", "yuv420p",
                 "-preset", "veryfast", "-tune", "zerolatency", "-g", "25", "-bf", "0",
                 "-f", "rtsp", "-rtsp_transport", "tcp",
                 f"rtsp://sim:@127.0.0.1:{ingest_port}/sim/anpr-front"],
                stdin=subprocess.DEVNULL, stdout=log, stderr=log,
            )  # fmt: skip
            wait_until(lambda: (found := feed()) is not None and found["ready"], timeout=30)
            assert feed() == {
                "id": "anpr-front",
                "path": "sim/anpr-front",
                "source": f"rtsp://127.0.0.1:{ingest_port}/sim/anpr-front",
                "ready": True,
                "tracks": ["H264"],
                "in_use_by": [],
            }
            wait_until(lambda: {"id": "anpr-front", "ready": True} in announced, timeout=15)

            # The manifest names the address the simulator publishes to; the camera reads locally.
            cameras = client.ingest_manifest(
                {
                    "schema": "eais-sim-streams/1",
                    "cameras": [
                        {
                            "id": "anpr-front",
                            "ingest_url": f"rtsp://sim-host.lan:{ingest_port}/sim/anpr-front",
                            "codec": "h264",
                            "width": 320,
                            "height": 240,
                            "fps": 25,
                        }
                    ],
                }
            )
            assert cameras[0]["sensors"][0]["source"] == (
                f"rtsp://127.0.0.1:{ingest_port}/sim/anpr-front"
            )
            assert client.cameras() == []
            assert client.create_camera(cameras[0], timeout=90)["status"] == "succeeded"

            def status() -> str:
                return client.camera("anpr-front")["state"]["status"]

            wait_until(lambda: status() == "running", timeout=60)
            url = next(u["url"] for u in client.urls() if u.get("camera") == "anpr-front")

            def decodes() -> bool:
                try:
                    return stream_format(url)["width"] == 320
                except subprocess.CalledProcessError:
                    return False

            wait_until(decodes, timeout=30)
            assert feed()["in_use_by"] == [{"camera": "anpr-front", "sensor": "cam"}]

            # The simulator stops: the feed a camera reads stays listed, not publishing.
            publisher.terminate()
            publisher.wait(timeout=10)
            wait_until(lambda: {"id": "anpr-front", "ready": False} in announced, timeout=30)
            silent = feed()
            assert silent is not None and not silent["ready"] and silent["in_use_by"]
            wait_until(
                lambda: (
                    client.camera("anpr-front")["state"]["streams"][0]["status"]
                    == "waiting-for-source"
                ),
                timeout=60,
            )
        finally:
            if publisher is not None and publisher.poll() is None:
                publisher.kill()
                publisher.wait(timeout=5)
            engine.terminate()
            try:
                assert engine.wait(timeout=30) == 0, log_path.read_text()
            except subprocess.TimeoutExpired:
                engine.kill()
                engine.wait(timeout=5)
                raise
    assert not list((state / "control").glob("*.json"))


INPUT_CONFIG = """\
version: 2
server: {{host: 127.0.0.1, rtsp_port: {rtsp}, api_port: {api}, rtp_port: {rtp}}}
control: {{enabled: true, port: 0}}
cameras:
  - id: door
    auth: {{username: op, password: "p@ss#1&x"}}
    sensors: [{{id: cam, source: door.mp4}}]
    streams: [{{name: main, sensor: cam}}]
  - id: door-low
    auth: {{username: op, password: "p@ss#1&x"}}
    sensors: [{{id: cam, source: door-low.mp4}}]
    streams: [{{name: main, sensor: cam}}]
"""


def test_saved_input_is_read_with_its_credentials(tmp_path: Path) -> None:
    """Input catalog step 4: a camera reads a saved input, password and renditions included."""
    import random
    import sys

    from vcam.control import read_token_file
    from vcam.control_client import ControlClientError
    from vcam.control_client_v2 import ControlClientV2

    if not shutil.which("ffmpeg") or not shutil.which("ffprobe"):
        pytest.fail("ffmpeg and ffprobe are required for VCAM_LIVE_TESTS=1")
    resolve_binary(allow_download=False)
    for name, size in (("door", "320x240"), ("door-low", "160x120")):
        subprocess.run(
            ["ffmpeg", "-nostdin", "-v", "error", "-f", "lavfi", "-i",
             f"testsrc2=size={size}:rate=25", "-frames:v", "100", "-c:v", "libx264",
             "-pix_fmt", "yuv420p", str(tmp_path / f"{name}.mp4")],
            check=True, timeout=60,
        )  # fmt: skip
    rtsp, api = _free_port(), _free_port()
    config = tmp_path / "cameras.yaml"
    config.write_text(
        INPUT_CONFIG.format(rtsp=rtsp, api=api, rtp=random.randrange(20000, 40000, 8))
    )
    state = tmp_path / "state"
    log_path = tmp_path / "run.log"
    # The password needs percent-encoding in a URL: FFmpeg must get it back whole.
    password, encoded = "p@ss#1&x", "p%40ss%231%26x"
    saved = {
        "id": "front-door",
        "name": "Front door",
        "url": f"rtsp://127.0.0.1:{rtsp}/door/main",
        "auth": {"username": "op", "password": password},
        "renditions": [{"name": "sub", "url": f"rtsp://127.0.0.1:{rtsp}/door-low/main"}],
    }

    with log_path.open("w") as log:
        engine = subprocess.Popen(
            [sys.executable, "-m", "vcam", "run", "-c", str(config)],
            env={**os.environ, "VCAM_STATE_DIR": str(state)},
            stdout=log, stderr=subprocess.STDOUT, cwd=tmp_path,
        )  # fmt: skip
        try:
            wait_until(
                lambda: any((state / "control").glob("*.json")) or engine.poll() is not None,
                timeout=60,
            )
            assert engine.poll() is None, log_path.read_text()
            descriptor = json.loads(next((state / "control").glob("*.json")).read_text())
            token = read_token_file(Path(descriptor["token_file"]))
            client = ControlClientV2.connect(descriptor["endpoint"], token=token)

            def ready() -> bool:
                try:
                    return bool(client.http.request("GET", "ready")["ready"])
                except ControlClientError as exc:
                    if exc.status != 503:
                        raise
                    return False

            def status(stream: str) -> str:
                streams = client.camera("relay")["state"]["streams"]
                return next(s["status"] for s in streams if s["name"] == stream)

            def width(stream: str) -> int | None:
                url = next(
                    u["url"]
                    for u in client.urls()
                    if u.get("camera") == "relay" and u.get("stream") == stream
                )
                try:
                    return stream_format(url)["width"]
                except subprocess.CalledProcessError:
                    return None

            wait_until(ready, timeout=60)
            client.require("network-inputs")
            assert client.inputs() == []
            wait_until(
                lambda: (
                    client.camera("door-low")["state"]["status"] == "running"
                    and client.camera("door")["state"]["status"] == "running"
                ),
                timeout=60,
            )

            # Saving an input changes no camera, and the password is not given back.
            created = client.create_input(saved, timeout=60)
            assert created["status"] == "succeeded", created
            assert client.inputs() == [
                {
                    **saved,
                    "kind": "network",
                    "path": None,
                    "auth": {"username": "op"},
                    "onvif": None,
                    "in_use_by": [],
                }
            ]
            assert client.probe("input://front-door")["width"] == 320
            assert client.probe("input://front-door/sub")["width"] == 160
            # A picture and a clip of it, read with the stored password too.
            client.require("input-previews")
            assert client.input_thumbnail("front-door")[:3] == b"\xff\xd8\xff"
            assert client.input_preview("front-door")[4:8] == b"ftyp"
            # What a camera publishes, read by the engine as one of its clients would,
            # with the camera's own password, at the stream's own resolution.
            client.require("camera-previews")
            picture = tmp_path / "door.jpg"
            picture.write_bytes(client.camera_thumbnail("door", "main"))
            shown = subprocess.run(
                ["ffprobe", "-v", "error", "-show_entries", "stream=codec_name,width,height",
                 "-of", "json", str(picture)],
                capture_output=True, text=True, timeout=12, check=True,
            )  # fmt: skip
            assert json.loads(shown.stdout)["streams"][0] == {
                "codec_name": "mjpeg",
                "width": 320,
                "height": 240,
            }
            assert client.camera_preview("door-low", "main")[4:8] == b"ftyp"

            relay = {
                "id": "relay",
                "sensors": [{"id": "cam", "source": "input://front-door"}],
                "streams": [
                    {"name": "main", "sensor": "cam"},
                    {"name": "sub", "sensor": "cam", "source": "input://front-door/sub"},
                ],
            }
            assert client.create_camera(relay, timeout=90)["status"] == "succeeded"
            wait_until(lambda: width("main") == 320, timeout=60)
            wait_until(lambda: width("sub") == 160, timeout=60)
            sensor = client.camera("relay")["sensors"][0]
            assert sensor["source"] == "input://front-door" and sensor["input"] == "front-door"
            assert sensor["kind"] == "rtsp" and sensor["credentials"] is True
            users = [{"camera": "relay", "sensor": "cam"}]
            assert client.input("front-door")["in_use_by"] == users

            # The file names the input; the password is written once, under the input.
            written = config.read_text()
            assert "input://front-door/sub" in written and written.count(password) == 3
            told = json.dumps([client.camera("relay"), client.urls(), client.logs()])
            assert password not in told and encoded not in told
            assert password not in log_path.read_text() and encoded not in log_path.read_text()

            # A wrong password restarts the camera that reads the input, and the plan says so.
            wrong = {"auth": {"username": "op", "password": "not-it"}}
            plan = client.patch_input("front-door", wrong, dry_run=True)
            assert plan["disruptive"], plan
            with pytest.raises(ControlClientError) as refused:
                client.patch_input("front-door", wrong)
            assert refused.value.code == "disruption_required"
            changed = client.patch_input("front-door", wrong, allow_disruption=True, timeout=90)
            assert changed["status"] == "succeeded", changed
            wait_until(lambda: status("main") == "waiting-for-source", timeout=60)
            assert client.camera("door")["state"]["status"] == "running"
            # A stream that is not publishing has nothing to show.
            with pytest.raises(ControlClientError) as idle:
                client.camera_thumbnail("relay", "main")
            assert (idle.value.status, idle.value.code) == (409, "stream_not_publishing")

            # A new name is not a new address: nothing restarts, the stored password stays.
            assert client.patch_input("front-door", {"name": "Door"}, timeout=60)["status"] == (
                "succeeded"
            )
            assert status("main") == "waiting-for-source"

            right = {"auth": {"username": "op", "password": password}}
            restored = client.patch_input("front-door", right, allow_disruption=True, timeout=90)
            assert restored["status"] == "succeeded", restored
            wait_until(lambda: width("main") == 320 and width("sub") == 160, timeout=60)

            with pytest.raises(ControlClientError) as in_use:
                client.delete_input("front-door")
            assert in_use.value.code == "input_in_use"
            assert client.delete_camera("relay", timeout=60)["status"] == "succeeded"
            assert client.delete_input("front-door", timeout=60)["status"] == "succeeded"
            assert client.inputs() == [] and "inputs" not in config.read_text()
        finally:
            engine.terminate()
            try:
                assert engine.wait(timeout=30) == 0, log_path.read_text()
            except subprocess.TimeoutExpired:
                engine.kill()
                engine.wait(timeout=5)
                raise
    assert not list((state / "control").glob("*.json"))


def _rtp_capture(size: str, payload_type: int, frames: int, tmp: Path) -> tuple[list, str]:
    """Real H.264 RTP from ffmpeg: the datagrams and their SDP media block."""
    receiver = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
    receiver.bind(("127.0.0.1", 0))
    receiver.settimeout(0.5)
    sdp = tmp / f"{size}.sdp"
    sender = subprocess.Popen(
        ["ffmpeg", "-nostdin", "-v", "error", "-re", "-f", "lavfi", "-i",
         f"testsrc2=size={size}:rate=25", "-frames:v", str(frames), "-pix_fmt", "yuv420p",
         "-c:v", "libx264", "-x264-params", "keyint=10:scenecut=0:bframes=0:repeat-headers=1",
         "-payload_type", str(payload_type), "-f", "rtp", "-sdp_file", str(sdp),
         f"rtp://127.0.0.1:{receiver.getsockname()[1]}"],
    )  # fmt: skip
    datagrams: list[tuple[float, bytes]] = []
    try:
        while True:
            try:
                datagrams.append((time.time(), receiver.recv(65536)))
            except TimeoutError:
                if sender.poll() is not None:
                    break
    finally:
        sender.wait(timeout=30)
        receiver.close()
    text = sdp.read_text()
    return datagrams, text[text.index("m=video") :]


def test_a_capture_route_with_a_track_feeds_ffmpeg_that_track(tmp_path: Path) -> None:
    """#111: a derived stream decodes the track its sensor names, not the first one."""
    from vcam import replay_source
    from vcam.pcap import PcapWriter
    from vcam.rtsp_replay import Program, ReplayServer, Route

    if not shutil.which("ffmpeg") or not shutil.which("ffprobe"):
        pytest.fail("ffmpeg and ffprobe are required for VCAM_LIVE_TESTS=1")
    big, big_media = _rtp_capture("640x360", 96, 50, tmp_path)
    small, small_media = _rtp_capture("160x120", 97, 50, tmp_path)
    capture, sdp = tmp_path / "cam.pcap", tmp_path / "cam.sdp"
    with PcapWriter(capture) as writer:
        for ts, data in big:
            writer.write_udp(data, ts, src=("192.168.1.10", 40000), dst=("192.168.1.50", 60000))
        for ts, data in small:
            writer.write_udp(data, ts, src=("192.168.1.10", 40002), dst=("192.168.1.50", 60002))
    header = "v=0\r\no=- 1 1 IN IP4 127.0.0.1\r\ns=Two\r\nc=IN IP4 0.0.0.0\r\nt=0 0\r\n"
    sdp.write_text(
        header
        + big_media.strip() + "\r\na=control:streamid=0\r\n"
        + small_media.strip() + "\r\na=control:streamid=1\r\n"
    )  # fmt: skip
    source = replay_source.load(capture, sdp_override=sdp)
    assert len(source.tracks) == 2
    server = ReplayServer(host="127.0.0.1", port=0)
    server.add_program(
        Program(
            source,
            name="lobby/cam",
            routes=(Route.build("first"), Route.build("second", track="streamid=1")),
            epoch_ns=time.monotonic_ns(),
        )
    )
    server.start()
    try:
        sizes = {
            path: stream_format(f"rtsp://127.0.0.1:{server.port}/{path}")
            for path in ("first", "second")
        }
    finally:
        server.shutdown()
    assert (sizes["first"]["width"], sizes["first"]["height"]) == (640, 360)
    assert (sizes["second"]["width"], sizes["second"]["height"]) == (160, 120)
