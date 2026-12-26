"""Opt-in: what a reader sees while a scenario changes the picture of a stream."""

from __future__ import annotations

import json
import os
import random
import shutil
import subprocess
import sys
import threading
import time
import urllib.request
from pathlib import Path
from typing import Any

import pytest

from test_live_integration import _free_port, wait_until
from vcam.binaries import resolve_binary

pytestmark = pytest.mark.skipif(
    os.environ.get("VCAM_LIVE_TESTS") != "1",
    reason="set VCAM_LIVE_TESTS=1 for real FFmpeg/MediaMTX live checks",
)

CONFIG = """\
version: 2
server: {{host: 127.0.0.1, rtsp_port: {rtsp}, api_port: {api}, rtp_port: {rtp}}}
control: {{port: {control}}}
cameras:
  - id: gate
    sensors: [{{id: cam, source: clip.mp4, start_offset: 3}}]
    streams:
      - {{name: main, sensor: cam}}
      - {{name: sub, sensor: cam, mode: transcode, video: {{resolution: 320x180}}}}
"""
SCENARIO = """\
scenario: picture
duration: 11s
steps:
  - {at: 1s, targets: [gate/main], action: black, for: 2s}
  - {at: 5s, targets: [gate/main], action: freeze, for: 3s}
"""
WIDTH, HEIGHT = 160, 90


class Reader:
    """Decodes a stream to small grey pictures, with the time each one came."""

    def __init__(self, url: str) -> None:
        self.process = subprocess.Popen(
            ["ffmpeg", "-nostdin", "-v", "error", "-rtsp_transport", "tcp", "-i", url,
             "-vf", f"scale={WIDTH}:{HEIGHT}:flags=area,format=gray", "-fps_mode", "passthrough",
             "-f", "rawvideo", "-"],
            stdout=subprocess.PIPE, stderr=subprocess.DEVNULL,
        )  # fmt: skip
        self.frames: list[tuple[float, bytes]] = []
        threading.Thread(target=self._read, daemon=True).start()

    def _read(self) -> None:
        assert self.process.stdout is not None
        while len(frame := self.process.stdout.read(WIDTH * HEIGHT)) == WIDTH * HEIGHT:
            self.frames.append((time.time(), frame))

    def black(self) -> list[int]:
        return [n for n, (_, f) in enumerate(self.frames) if max(f) < 40]

    def still(self) -> list[int]:
        """The frames that show, but for what an encoder changes, the one before."""
        pictures = [frame for _, frame in self.frames]
        return [
            n
            for n in range(1, len(pictures))
            if max(pictures[n]) >= 40
            and sum(abs(a - b) > 12 for a, b in zip(pictures[n - 1], pictures[n], strict=True)) < 3
        ]


def test_picture_effects_reach_a_reader_that_stays_connected(tmp_path: Path) -> None:
    if not shutil.which("ffmpeg"):
        pytest.fail("ffmpeg is required for VCAM_LIVE_TESTS=1")
    resolve_binary(allow_download=False)
    subprocess.run(
        ["ffmpeg", "-nostdin", "-v", "error", "-f", "lavfi", "-i", "testsrc2=size=640x360:rate=25",
         "-t", "60", "-c:v", "libx264", "-pix_fmt", "yuv420p", "-g", "25",
         str(tmp_path / "clip.mp4")],
        check=True, timeout=60,
    )  # fmt: skip
    control, state = _free_port(), tmp_path / "state"
    config = tmp_path / "cameras.yaml"
    rtp = random.randrange(20000, 40000, 8)
    config.write_text(CONFIG.format(rtsp=_free_port(), api=_free_port(), rtp=rtp, control=control))
    with (tmp_path / "run.log").open("w") as log:
        engine = subprocess.Popen(
            [sys.executable, "-m", "vcam", "run", "-c", str(config), "--control"],
            env={**os.environ, "VCAM_STATE_DIR": str(state)},
            stdout=log, stderr=subprocess.STDOUT, cwd=tmp_path,
        )  # fmt: skip

    def call(path: str, body: dict[str, Any] | None = None) -> dict[str, Any]:
        token = next((state / "control").glob("*.token")).read_text().strip()
        request = urllib.request.Request(
            f"http://127.0.0.1:{control}/api/v2/{path}",
            headers={"Authorization": f"Bearer {token}", "Content-Type": "application/json"},
            data=json.dumps(body).encode() if body is not None else None,
        )
        with urllib.request.urlopen(request, timeout=30) as reply:
            return json.load(reply)

    def streams() -> list[dict[str, Any]]:
        return call("cameras/gate")["camera"]["state"]["streams"]

    def up() -> bool:
        try:
            return all(stream["status"] == "running" for stream in streams())
        except (OSError, StopIteration):
            return False

    readers: list[Reader] = []
    try:
        wait_until(up, timeout=60)
        assert [stream["effective_mode"] for stream in streams()] == ["copy", "transcode"]
        run_id = call("runs", {"text": SCENARIO})["id"]
        wait_until(lambda: call(f"runs/{run_id}")["status"] == "running", timeout=40)
        assert streams()[0]["effective_mode"] == "transcode"
        readers = [Reader(stream["url"]) for stream in streams()]
        main, sub = readers
        wait_until(lambda: call(f"runs/{run_id}")["elapsed"] > 10.5, timeout=30)
        assert main.process.poll() is None and sub.process.poll() is None, "nobody was cut"
        seen = len(main.frames)
        wait_until(lambda: call(f"runs/{run_id}")["finished_at"] is not None, timeout=30)
        run = call(f"runs/{run_id}")
        assert (run["status"], run["error"]) == ("completed", None)
        assert [firing["error"] for firing in run["firings"]] == [None, None]

        main.frames = main.frames[:seen]
        black, still = main.black(), main.still()
        planned = [f["ended_at"] - f["started_at"] for f in run["firings"]]
        assert len(black) == pytest.approx(planned[0] * 25, abs=4)
        assert black == list(range(black[0], black[-1] + 1))
        frozen = [n for n in still if n > black[-1]]
        assert len(frozen) == pytest.approx(planned[1] * 25, abs=6)
        assert frozen[-1] - frozen[0] < len(frozen) + 6, "in one go"
        # Frames kept coming at their rate, black and frozen ones included.
        (first, _), (last, _) = main.frames[black[0]], main.frames[frozen[-1]]
        assert frozen[-1] - black[0] == pytest.approx((last - first) * 25, rel=0.15)
        assert sub.black() == [], "the other stream of the sensor is as it was"

        wait_until(up, timeout=30)
        assert [stream["effective_mode"] for stream in streams()] == ["copy", "transcode"]
        assert "Enter command" not in (tmp_path / "run.log").read_text()
    finally:
        for reader in readers:
            reader.process.kill()
        engine.terminate()
        engine.wait(timeout=30)
