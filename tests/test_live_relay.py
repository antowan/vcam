"""Opt-in: a faulted copy of a real MediaMTX stream, relayed by the engine's RTSP server.

One file camera publishes through MediaMTX; the engine's own RTSP server relays
its stream as a copy with ``network: {}``. Both are decoded with ffprobe and
ffmpeg, the copy's lag behind the clean stream is measured packet by packet,
and the camera's ffmpeg is killed to check that the relay rides through it.
"""

from __future__ import annotations

import hashlib
import os
import random
import shutil
import statistics
import subprocess
import threading
import time
from pathlib import Path

import pytest

from test_live_integration import _free_port, stream_format, wait_until
from test_rtsp_replay import RtspClient
from vcam import rtp
from vcam.binaries import resolve_binary
from vcam.netfaults import NetworkFaults
from vcam.rtsp_messages import InterleavedFrame
from vcam.rtsp_relay import RelayFeed, RelayProgram, Upstream
from vcam.rtsp_replay import ReplayServer, Route
from vcam.session_readers import SessionPoll

pytestmark = pytest.mark.skipif(
    os.environ.get("VCAM_LIVE_TESTS") != "1",
    reason="set VCAM_LIVE_TESTS=1 for real FFmpeg/MediaMTX live checks",
)

CONFIG = """\
version: 2
server: {{host: 127.0.0.1, rtsp_port: {rtsp}, api_port: {api}, rtp_port: {rtp}}}
cameras:
  - id: gate
    sensors: [{{id: cam, source: clip.mp4}}]
    streams: [{{name: main, sensor: cam}}]
"""


def frame_hashes(url: str, frames: int) -> list[str]:
    result = subprocess.run(
        ["ffmpeg", "-nostdin", "-v", "error", "-rtsp_transport", "tcp", "-i", url,
         "-frames:v", str(frames), "-f", "framemd5", "-"],
        capture_output=True, text=True, timeout=60, check=True,
    )  # fmt: skip
    return [
        line.rsplit(",", 1)[1].strip() for line in result.stdout.splitlines() if line[:1] != "#"
    ]


def arrivals(clients: dict[str, RtspClient], count: int) -> dict[str, dict[str, float]]:
    """When each packet (by its bytes) reached each client, read side by side."""
    seen: dict[str, dict[str, float]] = {name: {} for name in clients}

    def read(name: str, client: RtspClient) -> None:
        while len(seen[name]) < count:
            frame = client._next(InterleavedFrame)
            assert isinstance(frame, InterleavedFrame)
            if frame.channel == 0 and rtp.parse(frame.payload) is not None:
                key = hashlib.blake2b(frame.payload, digest_size=12).hexdigest()
                seen[name].setdefault(key, time.perf_counter())

    threads = [threading.Thread(target=read, args=item, daemon=True) for item in clients.items()]
    for thread in threads:
        thread.start()
    for thread in threads:
        thread.join(30)
    return seen


def play(port: int, path: str) -> RtspClient:
    client = RtspClient("127.0.0.1", port, path)
    assert client.request("DESCRIBE").status == 200
    client.request("SETUP", f"{client.url}/trackID=0", Transport="RTP/AVP/TCP;interleaved=0-1")
    assert client.request("PLAY").status == 200
    return client


def test_a_relayed_copy_of_a_mediamtx_stream(tmp_path: Path) -> None:
    from vcam.config import parse_stack_text
    from vcam.supervisor import Supervisor

    if not shutil.which("ffmpeg") or not shutil.which("ffprobe"):
        pytest.fail("ffmpeg and ffprobe are required for VCAM_LIVE_TESTS=1")
    binary = resolve_binary(allow_download=False)
    subprocess.run(
        ["ffmpeg", "-nostdin", "-v", "error", "-f", "lavfi", "-i", "testsrc2=size=640x360:rate=25",
         "-frames:v", "250", "-c:v", "libx264", "-pix_fmt", "yuv420p", "-b:v", "2M",
         "-x264-params", "keyint=25:scenecut=0", str(tmp_path / "clip.mp4")],
        check=True, timeout=60,
    )  # fmt: skip
    rtsp, api, rtp_port = _free_port(), _free_port(), random.randrange(20000, 40000, 8)
    stack = parse_stack_text(
        CONFIG.format(rtsp=rtsp, api=api, rtp=rtp_port), tmp_path / "cameras.yaml"
    )
    supervisor = Supervisor(stack, binary, work_dir=tmp_path / "work", verify=False)
    errors: list[Exception] = []

    def serve() -> None:
        try:
            supervisor.run()
        except Exception as exc:
            errors.append(exc)

    thread = threading.Thread(target=serve, name="vcam-relay-test")
    relay = ReplayServer(host="127.0.0.1", port=0)
    feed = RelayFeed(Upstream(f"rtsp://127.0.0.1:{rtsp}/gate/main"), name="gate/main")
    relay.add_program(
        RelayProgram(
            feed, name="gate/main", routes=(Route.build("gate/main", faults=NetworkFaults()),)
        )
    )
    relay.start()
    clean_url = f"rtsp://127.0.0.1:{rtsp}/gate/main"
    copy_url = f"rtsp://127.0.0.1:{relay.port}/gate/main"
    try:
        thread.start()

        def decodes(url: str) -> bool:
            try:
                return stream_format(url)["width"] == 640
            except subprocess.CalledProcessError:
                return False

        wait_until(lambda: decodes(clean_url), timeout=45)
        assert stream_format(copy_url) == stream_format(clean_url)

        # The same pictures: every frame of the copy is a frame of the clip.
        clean = frame_hashes(clean_url, 250)
        relayed = frame_hashes(copy_url, 100)
        assert set(relayed) <= set(clean), len(set(relayed) - set(clean))

        # Packet for packet, and how far behind.
        clients = {"clean": play(rtsp, "gate/main"), "copy": play(relay.port, "gate/main")}
        seen = arrivals(clients, 2000)
        # MediaMTX's own words, as the engine reads them: the client, not the relay.
        poll = SessionPoll()
        try:

            def gate() -> dict[str, list[dict[str, object]]]:
                servers = {rtsp: (f"http://127.0.0.1:{api}", 1)}
                return poll.sample(servers).get(rtsp, {}).get("gate/main", {})

            wait_until(lambda: bool(gate().get("connections")), timeout=5)
            (connection,) = gate()["connections"]
            port = clients["clean"].socket.getsockname()[1]
            assert (connection["peer"], connection["transport"]) == (f"127.0.0.1:{port}", "tcp")
            assert int(str(connection["packets"])) >= 1500
            assert int(str(connection["bytes"])) > 1000 * int(str(connection["packets"])) / 2
            assert connection["report"] is None, "this client sends none"
            for client in clients.values():
                client.close()
            wait_until(lambda: gate()["connections"] == [], timeout=5)
            assert gate()["clients"][0]["disconnections"] == 1
        finally:
            poll.close()
        shared = set(seen["clean"]) & set(seen["copy"])
        assert len(shared) > 1500
        behind = [(seen["copy"][key] - seen["clean"][key]) * 1000 for key in shared]
        median = statistics.median(behind)
        print(f"copy behind the clean stream: median {median:.2f} ms over {len(behind)} packets")
        assert median < 5, median

        # The publisher dies; the relay hangs up on its readers and serves the
        # stream again once MediaMTX has it back.
        reader = play(relay.port, "gate/main")
        assert reader.interleaved(20)
        runtime = supervisor.runtimes[0]
        process = runtime.process.process  # type: ignore[union-attr]
        assert process is not None
        process.kill()
        reader.socket.settimeout(10)
        hung_up = False
        try:
            deadline = time.monotonic() + 10
            while time.monotonic() < deadline:
                reader.interleaved(1)
        except (AssertionError, ConnectionResetError):
            hung_up = True  # "connection closed" from the client, or a reset
        except TimeoutError:
            pass
        reader.close()
        assert hung_up
        wait_until(lambda: decodes(copy_url), timeout=45)
        assert feed.sessions >= 2
        assert not feed.state.get("error") or feed.state["upstream"] == "reading"
    finally:
        relay.shutdown()
        supervisor._stop.set()
        thread.join(timeout=20)
    assert not thread.is_alive()
    assert not errors, errors
