# Synchronized scene playback

`vcam run` supports opt-in groups of looping publishers that play on one shared
timeline. Each group has one monotonic scene epoch and one isolated process per
camera. Members publish their H.264 files unchanged, or play a clip rendered
once when they transcode or have effects. Capture replays can join a group too
([Replays in a group](#replays-in-a-group)). Cameras and replays outside a
group are unchanged.

A `sync_group` aligns separate cameras, for example several viewpoints of one
scene. It is not a way to group streams of one device. In a `version: 2`
file ([camera model v2](camera-model.md)) it is a scene, which can
also hold capture replays, and camera-level clocks keep the sensors and
streams of one multi-sensor device frame-locked.

## Configuration and install

```yaml
server:
  rtsp_port: 8554

cameras:
  - name: left
    source: videos/left.mp4
    sync_group: scene
  - name: right
    source: videos/right.mp4
    sync_group: scene
  - name: independent
    source: videos/other.mp4
```

The two scene files must describe corresponding scene windows. Matching timing
does not prove that independently filmed assets depict the same event.

For a Python checkout, install the optional backend and launch the normal CLI:

```bash
uv sync --extra sync
uv run --extra sync vcam run --config cameras.yaml --health-file health.json
```

An installed library can use `CameraSpec(sync_group="scene", ...)`,
`CameraStack` and `Supervisor` with the same behavior. The base Python install
does not import PyAV unless a group is admitted. Install `vcam[sync]` to enable
the backend; missing dependencies produce an explicit error before publishers
start.

The Docker runtime includes the `sync` extra and the packaged backend. Use
the same config, video mounts, ports and `run` entrypoint as independent cameras:

```bash
docker run --rm -p 8554:8554 \
  -v "$PWD/cameras.yaml:/vcam/cameras.yaml:ro" \
  -v "$PWD/videos:/vcam/videos:ro" \
  konekuto/vcam:0.12.1 run --config /vcam/cameras.yaml
```

Renders of transcoded members are cached in the container
(`/home/vcam/.cache/vcam/renders`); see [Docker](docker.md#keeping-renders) to
keep them across container restarts.

### Replays in a group

A capture replay joins a group by naming it in `sync_group`. It plays the
group's timeline: each loop starts with frame 0 of the group's cameras and lasts
as long as theirs.

```yaml
replays:
  - name: lane-front
    source: captures/lane-front.pcap
    port: 8600
    loop: true
    rewrite_on_loop: true
    sync_group: scene
```

A replay in a group needs `loop: true`, `speed: 1` and `rewrite_on_loop: true`.
Its capture must loop within one frame of the other members: a replay whose
loop is longer or shorter is refused as `loop_period_mismatch`, and one with
fewer than two packets as `loop_too_short`. Trim captures recorded together to
the same time window. See [Capture replay](capture-replay.md).

## Supported source profile

Admission runs before any server or publisher is started. Every enabled member
published as a copy must have the profile below. A rendered member (see the end
of this section) needs less from its source, but its render must still match
its peers' frame rate and frame count.

- One H.264 video track in MP4-style four-byte AVCC format.
- Constant rational frame rate from 1 through 120 fps; integral PTS/DTS on that
  frame grid, one frame per access unit, and one-frame packet duration.
- A complete scene starting at presentation frame zero, with exactly the same
  frame count and frame rate as its peers.
- An IDR at scene start and subsequent independently decodable closed GOPs,
  with at most ten seconds between access points. Admission inspects actual IDR
  NALs and decodes each GOP independently; it does not trust keyframe flags.
- At most 64 MiB compressed video and 108000 frames per source, and at most
  256 MiB compressed video per group. Indexed payloads are retained in the
  supervisor and copied into spawned workers; these bounds are not total RSS
  limits. Full admission decodes the scene and can take time for large assets.

Packet copy preserves encoded picture bytes and native PTS-DTS offsets.
Production publishing does not insert the diagnostic SEI used by the feasibility
harness and does not decode/re-encode pictures during playback.

Synchronized cameras require `loop: true`, `realtime: true`, `transport: tcp`,
`audio: false` and zero `start_offset`. Unsupported combinations, including
global CLI overrides, are errors rather than silent fallbacks. Non-video tracks
are not published. Camera names in groups must be unique across all ports; at
least two members per group must be enabled.

A member that transcodes (`mode: transcode` or `video` settings) or has a
pixel effect (`noise`, `degraded`, `blackout` or `filters`) is rendered once
into a cached H.264 clip with its source's frame rate and frame count, and the
group plays that clip; see [Transcoded streams and effects on a
clock](camera-model.md#synchronization). Its source then only needs a constant
frame rate that ffmpeg can decode. A member cannot change the frame rate
(`video.fps`), encode H.265 or use the timing faults `frozen`, `stutter` and
`flaky`.

Copy members need H.264 constant-frame-rate files with closed GOPs. Audio
publishing and scene offsets are not supported for groups in this version.
Independent cameras still support their existing modes.
[Media paths](camera-model.md#media-paths) compares, in one table, what each
stream setting does on a clock and off one.

## Startup, recovery and health

After the normal MediaMTX servers start, group members prepare their RTSP
outputs. A bounded readiness barrier commits the epoch with one second of
startup lead. The shared decode preroll accommodates the deepest B-frame
reordering among members. Absolute rational deadlines advance continuously
across scene wraps without restarting the RTSP muxer.

A member that falls more than one frame behind skips stale compressed data
and waits for a future admitted IDR. A worker exit or stalled write triggers
isolated replacement with exponential retry backoff from one to thirty seconds.
The replacement retains the original group epoch, starts at a future IDR and
rebases its transport-local timestamp origin. Healthy peers are not restarted.
Readers of the failed member must reconnect; socket/SSRC continuity is not
promised. `--max-restarts` applies per member, just as it does for independent
publishers. Exhausted members remain failed in health until the service restarts.

Workers use separate command/telemetry pipes, not child-shared stop locks.
`Ctrl-C`/SIGTERM stops owned workers with bounded termination escalation and then
stops servers. Cleanup attempts all resources even if one fails. Replacing the
scene files while running is not supported: a worker checks its admitted file
hash before publication; source changes fail explicitly and require restarting
the service to admit the new assets.

`vcam list` and `run --dry-run` display the selected groups. Dry-run describes the
backend without importing PyAV or decoding assets; actual asset admission
happens on `run`. `--health-file` adds group epoch/rate/frame count/preroll and
per-member state, generation, progress, global frame, GOP skips, last error and
restart-budget exhaustion. These are publication diagnostics, not a claim that
an arbitrary downstream decoder is displaying a fresh frame.

Groups isolate publisher failures, not shared MediaMTX/server/host failures.
Their scene epochs restart when the VCAM process restarts. Monotonic scheduling
is independent of NTP wall-clock synchronization and is not an RTCP accuracy
guarantee.

## Validation

```bash
uv run --extra control --extra prototype pytest
VCAM_SYNC_INTEGRATION=1 uv run --extra control --extra prototype pytest \
  tests/test_synchronized.py -k application_path -s
uv run ruff check .
uv run ruff format --check .
uv run mypy
```

The opt-in application tests launch the real `vcam run` subprocess with YAML
config, three synchronized views and an independent FFmpeg camera. Serial
44-second runs exercise ten scene wraps, decoded marker/native-PTS progression,
late joins/reconnects, B-frame worker-exit and suspended-worker watchdog recovery,
peer isolation, health and shutdown. Recovery checks include the rejoined member,
not just the healthy pair. The controlled same-frame decoded receipt spread threshold is
33.333 ms at 30 fps; it is not widened to accommodate failures. Receipt timestamps
are taken as frames emerge from the decoder, before diagnostic marker extraction.
The baseline and publisher-recovery profiles also capture RTP marker timestamps
and RTCP Sender Reports at a loopback TCP proxy, associate sender-report clock
mappings with decoded scene frames, and require the derived scene-start times
to agree across grouped publishers and reader reconnects within one frame.
This is a generated-fixture regression check, not a guarantee of original
acquisition time or RTCP accuracy for arbitrary assets, receivers or deployment
environments.

### Controlled local validation observations

The three application profiles passed serially at 44 seconds each with at least
ten scene wraps. An independent FFmpeg camera ran alongside the group; healthy
members had no replacements or GOP skips, and shutdown completed normally.

| Profile | Common healthy frames | Maximum healthy spread | Maximum recovered-member spread |
| --- | --- | --- | --- |
| Baseline, no B frames | 1318 | 22.636 ms | Not applicable |
| Worker exit, B frames | 1314 | 1.980 ms | 2.394 ms |
| Worker suspension, B frames | 1314 | 2.756 ms | 2.756 ms |

Late/reconnected readers also passed the same gate. A repeated baseline passed
with 1317 common frames and 5.084 ms maximum healthy spread. Observed decoded
reader gaps were 3.196 seconds for exit and 6.076 seconds for suspension; these
include reader reconnect, health polling and GOP acquisition, not just publisher
replacement time.

An earlier baseline recorded 41.467 ms using timestamps taken after marker
extraction. The test was corrected to capture decoded receipt before that work,
matching the original diagnostic harness; the corrected profiles and repeat
passed without relaxing the gate. The earlier outlier is not conclusively
attributed to marker work or a publisher defect.

The Linux/arm64 Docker runtime was also built and exercised locally through its
normal entrypoint with read-only fixtures and no external network. Two grouped
publishers and an independent camera each decoded 180 consecutive native-PTS
frames, followed by clean SIGTERM shutdown. This verifies packaging and runtime
startup, not synchronization accuracy in arbitrary deployment environments.

### Scale observations

`scripts/sync_prototype/scale.py` measures one scene at a given size, camera
count and CPU load (#120). It starts `vcam run` with N synchronized copy
cameras that play a 4-second, 30 fps clip with no B frames, at a camera-like
bitrate (1, 2.5, 5 and 15 Mbit/s for 360p, 720p, 1080p and 4K). One reader
process per camera decodes its stream over RTSP/TCP. The spread is, for each
scene frame, the time between the first and the last camera's decoded frame.
A second reader of the first camera gives the **measurement floor**: the
spread the readers add themselves. Readers, publishers and MediaMTX share one
machine, so decoding is part of the load. Each run lasted 30 s, about 840
compared frames, and none had a restart, a GOP skip or a reader error.

macOS 26.6, arm64, 18 CPUs. Spread in ms, then the floor's p95. "Load" is the
number of cores kept busy by spinning processes.

| Size | Cameras | Load | Spread p50 | p95 | p99 | max | Floor p95 |
| --- | --- | --- | --- | --- | --- | --- | --- |
| 640x360 | 4 | 0 | 0.18 | 0.95 | 1.57 | 2.73 | 0.16 |
| 640x360 | 16 | 18 | 1.01 | 2.02 | 2.80 | 4.71 | 0.30 |
| 1280x720 | 4 | 0 | 0.23 | 0.76 | 1.04 | 1.62 | 0.25 |
| 1280x720 | 8 | 0 | 1.33 | 4.81 | 6.11 | 35.61 | 0.75 |
| 1280x720 | 16 | 18 | 1.99 | 3.65 | 4.90 | 8.54 | 0.86 |
| 1920x1080 | 4 | 0 | 0.57 | 1.41 | 2.05 | 33.94 | 0.46 |
| 1920x1080 | 8 | 18 | 1.80 | 3.53 | 5.12 | 36.12 | 1.18 |
| 1920x1080 | 16 | 18 | 3.61 | 6.17 | 8.33 | 35.90 | 2.01 |
| 3840x2160 | 4 | 0 | 1.38 | 2.61 | 3.29 | 4.70 | 1.41 |
| 3840x2160 | 8 | 18 | 3.74 | 7.68 | 9.77 | 14.59 | 3.71 |
| 3840x2160 | 16 | 18 | 8.16 | 16.12 | 20.64 | 44.34 | 7.69 |

The table shows 11 of the 24 runs. The others fall between their neighbours.
Lateness, a frame's decode time after its deadline on the scene clock (the
lead already counted), has a p50 of 35 to 49 ms: about one frame period plus
transport and decoding. Where that frame period comes from was not traced.

- **The p99 stays within half a frame (16.7 ms) up to 1080p with 16 cameras,
  and 4K with 8.** At 4K with 16 cameras the p99 is 21 ms, and the floor
  (7.7 ms at p95) shows that the readers' own decoding is then a large part of
  it.
- **CPU load moves the median little.** Keeping every core busy adds a few
  tenths of a millisecond to a few milliseconds at p95.
- **Single frames one frame late.** At 1080p every run, and at 720p one in
  six, had a few frames (0.2 to 0.7 %) that one camera delivered one frame
  period late, then caught up. A second reader of that camera saw the same
  delay, and a proxy in front of a reader saw the same gap between RTP packets,
  so the delay comes before the reader. This is the `max` of about 35 ms
  above, and it is #139.

The same harness in the Linux image, in Docker Desktop's VM on the same Mac
(aarch64, 4 CPUs, 5.8 GiB, readers in the VM too), at 360p, 720p and 1080p
with 4 and 8 cameras:

| Size | Cameras | Load | Spread p50 | p95 | max | Floor p95 | Late frames |
| --- | --- | --- | --- | --- | --- | --- | --- |
| 640x360 | 4 | 0 | 0.88 | 1.88 | 2.82 | 1.01 | 0 |
| 640x360 | 8 | 4 | 2.66 | 5.38 | 8.88 | 2.36 | 0 |
| 1280x720 | 4 | 0 | 1.83 | 40.96 | 47.77 | 2.03 | 131 |
| 1280x720 | 8 | 4 | 6.62 | 44.82 | 51.99 | 3.69 | 238 |
| 1920x1080 | 4 | 0 | 2.79 | 41.59 | 48.68 | 2.45 | 155 |
| 1920x1080 | 8 | 4 | 10.14 | 45.59 | 69.41 | 7.02 | 255 |

At 720p and above, 15 to 30 % of the frames came one frame late, so the
p95 is a frame. The readers' floor stays small. Four CPUs decoding five or
nine streams and running the publishers are close to saturated, so this shows
how the late frames of #139 grow when the publishers are short of CPU. It is
not a measurement of a dedicated Linux host, which was not available.

Not measured: a separate reader machine (so that decoding is not part of the
load), a real network between publisher and reader, B-frame sources, and
durations longer than 30 s (for the long run, see #119).

These controlled local measurements are not a universal maximum-skew SLA,
transport-to-frame timestamp certification, or a guarantee for arbitrary
resolutions, receivers, networks and machine loads. Long-running RTP wrap,
shared server/host failures, dedicated Linux hosts and deployment
environment validation remain separate qualification work.
