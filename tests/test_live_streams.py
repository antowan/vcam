"""Opt-in: what a running engine measures of streams whose rates are known."""

from __future__ import annotations

import itertools
import json
import os
import random
import shutil
import signal
import subprocess
import sys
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
  - id: copy
    sensors: [{{id: cam, source: clip.mp4}}]
    streams: [{{name: main, sensor: cam}}]
  - id: hevc
    auth: {{username: ann, password: s3cret}}
    sensors: [{{id: cam, source: clip.mp4}}]
    streams:
      - name: main
        sensor: cam
        video: {{codec: h265, resolution: 320x180, fps: 10, gop: 20, bitrate: 300k}}
"""


def test_the_measures_of_known_streams(tmp_path: Path) -> None:
    if not shutil.which("ffmpeg"):
        pytest.fail("ffmpeg is required for VCAM_LIVE_TESTS=1")
    resolve_binary(allow_download=False)
    clip = tmp_path / "clip.mp4"
    # B-frames, and a constant bitrate: 25 fps, a keyframe every 2 s, 1 Mbit/s.
    # Longer than the test: where a file loops, ffmpeg can send a few frames early.
    subprocess.run(
        ["ffmpeg", "-nostdin", "-v", "error", "-f", "lavfi", "-i", "testsrc2=size=640x360:rate=25",
         "-t", "120", "-c:v", "libx264", "-pix_fmt", "yuv420p", "-bf", "3", "-b:v", "1M",
         "-x264-params", "keyint=50:scenecut=0:nal-hrd=cbr:vbv-maxrate=1000:vbv-bufsize=1000",
         str(clip)],
        check=True, timeout=60,
    )  # fmt: skip
    control, state = _free_port(), tmp_path / "state"
    config = tmp_path / "cameras.yaml"
    config.write_text(
        CONFIG.format(
            rtsp=_free_port(),
            api=_free_port(),
            rtp=random.randrange(20000, 40000, 8),
            control=control,
        )
    )
    with (tmp_path / "run.log").open("w") as log:
        engine = subprocess.Popen(
            [sys.executable, "-m", "vcam", "run", "-c", str(config), "--control"],
            env={**os.environ, "VCAM_STATE_DIR": str(state)},
            stdout=log, stderr=subprocess.STDOUT, cwd=tmp_path,
        )  # fmt: skip

    def get(path: str) -> dict[str, Any]:
        token = next((state / "control").glob("*.token")).read_text().strip()
        request = urllib.request.Request(
            f"http://127.0.0.1:{control}/api/v2/cameras/{path}",
            headers={"Authorization": f"Bearer {token}"},
        )
        with urllib.request.urlopen(request, timeout=10) as reply:
            return json.load(reply)

    def stream(camera: str) -> dict[str, Any]:
        return get(camera)["camera"]["state"]["streams"][0]

    def measured(camera: str) -> bool:
        try:
            return bool((stream(camera)["metrics"] or {}).get("fps"))
        except (OSError, StopIteration):
            return False

    try:
        wait_until(lambda: measured("copy") and measured("hevc"), timeout=60)
        # ffmpeg 8.0 sends a file 5 % too fast for its first ten seconds.
        time.sleep(20)
        copy, hevc = stream("copy"), stream("hevc")
        assert (copy["readers"], copy["connections"], copy["clients"]) == (0, [], [])
        found = copy["metrics"]
        assert (found["codec"], found["profile"]) == ("H264", "High")
        assert (found["width"], found["height"]) == (640, 360)
        assert found["fps"] == pytest.approx(25, abs=1)
        assert found["bitrate"] == pytest.approx(1_000_000, rel=0.15)
        assert found["keyframe_interval"] == pytest.approx(2, abs=0.01)
        assert found["missing_packets"] == 0
        assert found["timestamp_jumps"] == {"back": 0, "ahead": 0}
        found = hevc["metrics"]
        assert (found["codec"], found["profile"]) == ("H265", "Main")
        assert (found["width"], found["height"]) == (320, 180)
        assert found["fps"] == pytest.approx(10, abs=0.6)
        assert found["keyframe_interval"] == pytest.approx(2, abs=0.01)

        # A reader comes for a few seconds, and leaves.
        subprocess.run(
            ["ffmpeg", "-nostdin", "-v", "error", "-rtsp_transport", "tcp", "-i", copy["url"],
             "-t", "5", "-c", "copy", "-f", "null", "-"],
            check=True, timeout=60,
        )  # fmt: skip
        wait_until(lambda: stream("copy")["readers"] == 0, timeout=15)

        # Its publisher dies: unknown, then measured again, the counts going on.
        before = copy["metrics"]
        publishers = subprocess.check_output(
            ["pgrep", "-P", str(engine.pid), "-f", "ffmpeg.*copy/main"], text=True
        )
        os.kill(int(publishers.split()[0]), signal.SIGKILL)
        wait_until(lambda: stream("copy")["metrics"]["fps"] is None, timeout=15)
        wait_until(lambda: measured("copy"), timeout=30)
        after = stream("copy")["metrics"]
        assert after["frames"] > before["frames"]
        assert after["since"] == before["since"]
        assert after["timestamp_jumps"] == {"back": 0, "ahead": 0}

        # The samples kept all of it, second after second.
        history = get("copy/streams/main/samples")
        samples = history["samples"]
        times = samples["time"]
        steps = [later - sooner for sooner, later in itertools.pairwise(times)]
        assert sum(steps) / len(steps) == pytest.approx(1, abs=0.15)
        assert "running" in samples["status"] and len(set(samples["status"])) > 1
        assert samples["fps"][-1] is not None and None in samples["fps"]
        frames = [count for count in samples["frames"] if count is not None]
        assert frames == sorted(frames)
        assert max(samples["restarts"]) >= 1
        (reader,) = history["connections"]
        assert reader["transport"] == "tcp" and not reader["network"]
        sent = reader["samples"]["packets"]
        assert len(sent) >= 3 and sent == sorted(sent) and sent[-1] > sent[0]
        assert times[-1] > reader["samples"]["time"][-1]
        assert get(f"copy/streams/main/samples?since={times[-1]}")["connections"] == []
    finally:
        engine.send_signal(signal.SIGINT)
        engine.wait(timeout=30)
    assert "Traceback" not in (tmp_path / "run.log").read_text()
