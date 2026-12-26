"""Opt-in: ffprobe is turned away, and the readers that are connected play on."""

from __future__ import annotations

import os
import random
import shutil
import signal
import subprocess
import sys
import time
from pathlib import Path
from typing import Literal

import pytest

from test_live_integration import _free_port, wait_until
from vcam.binaries import resolve_binary
from vcam.control_client import ControlClientError
from vcam.control_client_v2 import ControlClientV2

pytestmark = pytest.mark.skipif(
    os.environ.get("VCAM_LIVE_TESTS") != "1",
    reason="set VCAM_LIVE_TESTS=1 for real FFmpeg/MediaMTX live checks",
)

CONFIG = """\
version: 2
server: {{host: 127.0.0.1, rtsp_port: {rtsp}, api_port: {api}, rtp_port: {rtp}}}
captures: {{port: {captures}}}
control: {{port: {control}}}
cameras:
  - id: gate
    sensors: [{{id: cam, source: clip.mp4}}]
    streams: [{{name: main, sensor: cam, network: {{}}}}]
  - id: hall
    auth: {{username: ann, password: s3cret}}
    sensors: [{{id: cam, source: clip.mp4}}]
    streams: [{{name: main, sensor: cam}}]
"""


def test_new_readers_are_turned_away_and_the_others_play_on(tmp_path: Path) -> None:
    if not shutil.which("ffmpeg"):
        pytest.fail("ffmpeg is required for VCAM_LIVE_TESTS=1")
    resolve_binary(allow_download=False)
    subprocess.run(
        ["ffmpeg", "-nostdin", "-v", "error", "-f", "lavfi", "-i", "testsrc2=size=320x180:rate=25",
         "-t", "60", "-c:v", "libx264", "-pix_fmt", "yuv420p", "-g", "25",
         str(tmp_path / "clip.mp4")],
        check=True, timeout=60,
    )  # fmt: skip
    rtsp, captures, control = _free_port(), _free_port(), _free_port()
    config, state = tmp_path / "cameras.yaml", tmp_path / "state"
    config.write_text(
        CONFIG.format(
            rtsp=rtsp,
            api=_free_port(),
            rtp=random.randrange(20000, 40000, 8),
            captures=captures,
            control=control,
        )
    )
    urls = {
        "gate": f"rtsp://127.0.0.1:{rtsp}/gate/main",
        "copy": f"rtsp://127.0.0.1:{captures}/gate/main",
        "hall": f"rtsp://ann:s3cret@127.0.0.1:{rtsp}/hall/main",
    }
    with (tmp_path / "run.log").open("w") as log:
        engine = subprocess.Popen(
            [sys.executable, "-m", "vcam", "run", "-c", str(config), "--control"],
            env={**os.environ, "VCAM_STATE_DIR": str(state)},
            stdout=log, stderr=subprocess.STDOUT, cwd=tmp_path,
        )  # fmt: skip
    readers: dict[str, subprocess.Popen] = {}

    def probe(name: str) -> str:
        """`ok`, or the RTSP status that ffprobe got."""
        done = subprocess.run(
            ["ffprobe", "-v", "error", "-rtsp_transport", "tcp", "-show_entries",
             "stream=codec_name", "-of", "csv=p=0", urls[name]],
            capture_output=True, text=True, timeout=30,
        )  # fmt: skip
        if done.returncode == 0:
            return "ok"
        found = [code for code in ("401", "404", "503") if code in done.stderr]
        return found[0] if found else done.stderr or "failed"

    def client() -> ControlClientV2:
        token = next((state / "control").glob("*.token")).read_text().strip()
        return ControlClientV2.connect(f"http://127.0.0.1:{control}", token=token)

    def playing() -> bool:
        try:
            states = [camera["state"]["streams"][0] for camera in client().cameras()]
        except (OSError, StopIteration, ControlClientError):
            return False
        return len(states) == 2 and all(
            s["status"] == "running" and (s["network"] or s)["status"] == "running" for s in states
        )

    def reading() -> list[int]:
        """Bytes sent to the reader of each URL, by its state."""
        cameras = {camera["id"]: camera["state"]["streams"][0] for camera in client().cameras()}
        places = (cameras["gate"], cameras["gate"]["network"], cameras["hall"])
        return [sum(reader["bytes"] for reader in place["connections"]) for place in places]

    def turned_away(how: Literal["refuse", "fail-auth"], camera: str) -> None:
        assert client().turn_readers_away(camera, how, 600)["status"] == "succeeded"

    try:
        wait_until(playing, timeout=60)
        for name, url in urls.items():
            readers[name] = subprocess.Popen(
                ["ffmpeg", "-nostdin", "-v", "error", "-rtsp_transport", "tcp", "-i", url,
                 "-c", "copy", "-f", "null", "-"],
                stderr=subprocess.DEVNULL,
            )  # fmt: skip
        wait_until(lambda: all(reading()), timeout=30)
        assert [probe(name) for name in urls] == ["ok", "ok", "ok"]

        turned_away("fail-auth", "gate")
        assert [probe(name) for name in urls] == ["401", "401", "ok"]
        turned_away("fail-auth", "hall")
        assert probe("hall") == "401", "its own password is refused"
        turned_away("refuse", "gate")
        assert [probe(name) for name in urls] == ["401", "503", "401"]
        with pytest.raises(ControlClientError, match="network"):
            turned_away("refuse", "hall")

        before = reading()
        time.sleep(3)
        assert all(now > then for now, then in zip(reading(), before, strict=True))
        assert all(reader.poll() is None for reader in readers.values())

        client().accept_readers("gate")
        assert [probe(name) for name in urls] == ["ok", "ok", "401"]
        client().turn_readers_away("hall", "fail-auth", 3)
        assert probe("hall") == "401"
        time.sleep(3.5)
        assert probe("hall") == "ok", "it ends by itself"
        assert all(reader.poll() is None for reader in readers.values())
    finally:
        for reader in readers.values():
            reader.kill()
            reader.wait()
        engine.send_signal(signal.SIGINT)
        try:
            engine.wait(30)
        except subprocess.TimeoutExpired:
            engine.kill()
            engine.wait()
    log_text = (tmp_path / "run.log").read_text()
    assert "Traceback" not in log_text, log_text
