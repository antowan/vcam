"""Opt-in: what a reader sees while a scenario changes the picture of a stream."""

from __future__ import annotations

import contextlib
import itertools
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
from vcam.ffmpeg import build_sensor_command
from vcam.models import CameraSpec
from vcam.picture import PictureEffect, PictureSwitch, StreamEffects
from vcam.probe import MediaInfo
from vcam.processes import ManagedProcess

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
duration: 18s
steps:
  - {at: 1s, targets: [gate/main], action: black, for: 2s}
  - {at: 5s, targets: [gate/main], action: freeze, for: 3s}
  - {at: 10s, targets: [gate/main], action: noise, for: 2s}
  - {at: 14s, targets: [gate/main], action: degrade, for: 2s}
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

    def grain(self, start: float, end: float) -> list[float]:
        """How much neighbours differ in each picture that came between two times."""
        return [
            sum(abs(a - b) for a, b in itertools.pairwise(frame)) / len(frame)
            for at, frame in self.frames
            if start <= at < end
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
        wait_until(lambda: call(f"runs/{run_id}")["elapsed"] > 17.5, timeout=40)
        assert main.process.poll() is None and sub.process.poll() is None, "nobody was cut"
        seen = len(main.frames)
        wait_until(lambda: call(f"runs/{run_id}")["finished_at"] is not None, timeout=30)
        run = call(f"runs/{run_id}")
        assert (run["status"], run["error"]) == ("completed", None)
        assert [firing["error"] for firing in run["firings"]] == [None] * 4

        main.frames = main.frames[:seen]
        began = run["started_at"]
        times = [(began + f["started_at"], began + f["ended_at"]) for f in run["firings"]]
        black, still = main.black(), main.still()
        # A reader is a moment behind the engine.
        assert -0.1 < main.frames[black[0]][0] - times[0][0] < 1.5
        planned = [f["ended_at"] - f["started_at"] for f in run["firings"]]
        assert len(black) == pytest.approx(planned[0] * 25, abs=4)
        assert black == list(range(black[0], black[-1] + 1))
        frozen = [n for n in still if n > black[-1] and main.frames[n][0] < times[2][0]]
        assert len(frozen) == pytest.approx(planned[1] * 25, abs=6)
        assert frozen[-1] - frozen[0] < len(frozen) + 6, "in one go"
        # Frames kept coming at their rate, black and frozen ones included.
        (first, _), (last, _) = main.frames[black[0]], main.frames[frozen[-1]]
        assert frozen[-1] - black[0] == pytest.approx((last - first) * 25, rel=0.15)
        clean = main.grain(times[2][1] + 1.2, times[3][0])
        assert min(main.grain(times[2][0] + 1.2, times[2][1])) > 1.5 * max(clean), "noise"
        assert max(main.grain(times[3][0] + 1.2, times[3][1])) < min(clean), "blocks"
        assert sub.black() == [], "the other stream of the sensor is as it was"

        wait_until(up, timeout=30)
        assert [stream["effective_mode"] for stream in streams()] == ["copy", "transcode"]
        assert "Enter command" not in (tmp_path / "run.log").read_text()
    finally:
        for reader in readers:
            reader.process.kill()
        engine.terminate()
        engine.wait(timeout=30)


@pytest.mark.parametrize(("rate", "stall"), [(25, 0), (25, 4), (5, 0)])
def test_an_effect_lasts_as_long_as_it_says(tmp_path: Path, rate: int, stall: float) -> None:
    """With a source that stalls as the effect starts and ends, and with few frames a second."""
    if not shutil.which("ffmpeg"):
        pytest.fail("ffmpeg is required for VCAM_LIVE_TESTS=1")
    clip = tmp_path / "clip.ts"
    source = tmp_path / "source.ts" if stall else clip
    subprocess.run(
        ["ffmpeg", "-nostdin", "-v", "error", "-f", "lavfi", "-i",
         f"testsrc2=size={WIDTH}x{HEIGHT}:rate={rate}", "-t", "20", "-c:v", "libx264",
         "-pix_fmt", "yuv420p", "-g", str(rate), "-muxrate", "1M", str(clip)],
        check=True, timeout=60,
    )  # fmt: skip
    paused = threading.Event()

    def feed() -> None:
        data, began = clip.read_bytes(), time.monotonic()
        with contextlib.suppress(BrokenPipeError), source.open("wb") as pipe:
            for sent in range(0, len(data), 12_500):  # 0.1 s
                if paused.is_set():
                    time.sleep(stall)
                    began += stall
                    paused.clear()
                time.sleep(max(0.0, began + sent / 125_000 - time.monotonic()))
                pipe.write(data[sent : sent + 12_500])
                pipe.flush()

    software = {"mode": "transcode", "video": {"encoder": "libx264"}}
    camera = CameraSpec.model_validate(
        {"name": "gate", "source": str(source), "loop": False, **software}
    )
    info = MediaInfo(path=source, codec="h264", width=WIDTH, height=HEIGHT, fps=float(rate))
    black = PictureEffect.BLACK
    # Looked at for a moment only, or ffmpeg would keep seconds of it ahead.
    opened = ["-probesize", "50000", "-analyzeduration", "0", "-i", str(source)] if stall else None
    command = build_sensor_command(
        [(camera, "rtsp://x/gate")], info=info, input_args=opened, effects={0: {black}}
    )
    out = tmp_path / "out.mkv"
    command = [*command[: command.index("rtsp") - 1], "-f", "matroska", str(out)]
    picture = PictureSwitch(["gate"], {"gate": StreamEffects(frozenset({black}))})
    process = ManagedProcess("gate", command, "publisher", picture=picture)
    if stall:
        os.mkfifo(source)
        threading.Thread(target=feed, daemon=True).start()
    assert process.start()
    try:
        wait_until(lambda: picture.publishing, timeout=30)
        if stall:
            time.sleep(1)
            paused.set()
            time.sleep(0.5)
        assert picture.switch("gate", black, True)
        time.sleep(2)
        assert picture.switch("gate", black, False)
        wait_until(lambda: not process.running, timeout=40)
    finally:
        process.stop()
    pictures = subprocess.run(
        ["ffmpeg", "-nostdin", "-v", "error", "-i", str(out), "-vf", "format=gray",
         "-fps_mode", "passthrough", "-f", "rawvideo", "-"],
        check=True, timeout=60, capture_output=True,
    ).stdout  # fmt: skip
    size = WIDTH * HEIGHT
    dark = [n for n in range(len(pictures) // size) if max(pictures[n * size :][:size]) < 40]
    assert len(dark) == pytest.approx(2 * rate, abs=0.2 * rate + 1)
    assert dark == list(range(dark[0], dark[-1] + 1))
