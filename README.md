<div align="center">

<img src="docs/assets/banner.jpg" alt="vcam — RTSP Camera Simulator" width="100%">

# vcam — RTSP Camera Simulator

**Develop and stress-test video analytics without physical cameras.**

[![CI](https://img.shields.io/github/actions/workflow/status/antowan/virtual-rtsp-camera/ci.yml?branch=main&label=build)](https://github.com/antowan/virtual-rtsp-camera/actions/workflows/ci.yml)
[![Release](https://img.shields.io/github/v/release/antowan/virtual-rtsp-camera)](https://github.com/antowan/virtual-rtsp-camera/releases)
[![Docker Pulls](https://img.shields.io/docker/pulls/konekuto/vcam)](https://hub.docker.com/r/konekuto/vcam)
[![License](https://img.shields.io/github/license/antowan/virtual-rtsp-camera)](LICENSE)

</div>

`vcam` turns local video files or **live RTSP/UDP sources** into virtual RTSP camera streams,
looping files or forwarding live video without re-encoding, so video
analytics pipelines — NVIDIA DeepStream, Frigate, or any RTSP-based CCTV/NVR software —
can be developed and tested without physical IP cameras.

For devices with several streams, such as main and sub, and for cameras that
must stay in step, use a [version 2 configuration](#devices-and-scenes-camera-model-v2):
a camera keeps its streams frame-locked, and a scene shares one clock across
cameras and capture replays, rejoining a member after an isolated failure.
Version 1 files, with [`sync_group`](docs/synchronized-playback.md), keep working,
and independent cameras remain the default.

```bash
# no clip handy? generate a few throwaway samples first:
docker run --rm -v "$PWD/videos:/vcam/videos" \
  --entrypoint /opt/vcam/scripts/make-sample-videos.sh konekuto/vcam /vcam/videos

docker run --rm -p 8554:8554 -v "$PWD/videos:/vcam/videos:ro" \
  konekuto/vcam run --source /vcam/videos/cam1.mp4
# -> rtsp://localhost:8554/cam1
```

## Why vcam?

- **No cameras needed** — serve many cameras from one port, one path per camera
  (`rtsp://host:8554/cam1`, `/cam2`, …), looping forever and paced in real time.
- **Break things on purpose** — [seven simulation modes](docs/simulation-modes.md)
  (noise, frozen, blackout, flaky, …) reproduce camera faults deterministically, and
  [network faults](docs/network-faults.md) serve a copy of a stream with packets lost,
  late or reordered, a slow link, or a connection that stalls or is reset.
- **Replay the real thing** — [replay packet captures](docs/capture-replay.md) from
  actual cameras byte for byte when a synthetic feed is not faithful enough.
- **Publish a real camera too** — [device cameras](docs/device-cameras.md) serve the
  engine host's webcam or USB camera as a main and a sub stream, opt-in.
- **Runs anywhere** — multi-arch Docker image (amd64 + arm64, including Jetson edge
  devices), Python CLI, or a [systemd/launchd service](docs/service.md).

## Quick start

One camera from one file:

```bash
uv run vcam run --source videos/cam1.mp4
# -> rtsp://127.0.0.1:8554/cam1
```

Several cameras on the same port, different paths:

```bash
uv run vcam run \
  --camera cam1=videos/cam1.mp4 \
  --camera cam2=videos/cam2.mp4 \
  --camera cam3=videos/cam3.mp4
```

Read a stream back:

```bash
ffprobe -rtsp_transport tcp rtsp://127.0.0.1:8554/cam1
ffplay  -rtsp_transport tcp rtsp://127.0.0.1:8554/cam1
```

Make a camera misbehave:

```bash
# drops off the network for 5s every 30s
uv run vcam run -s videos/cam1.mp4 --simulation flaky \
  --simulation-interval 30 --simulation-duration 5
```

## Install

**Docker** (no local setup needed) — multi-arch image on Docker Hub,
[`konekuto/vcam`](https://hub.docker.com/r/konekuto/vcam):

```bash
docker pull konekuto/vcam:latest
```

**Python CLI** — requires Python ≥ 3.12, [uv](https://docs.astral.sh/uv/), and
`ffmpeg`/`ffprobe` on `PATH`:

```bash
uv sync                 # dev install into ./.venv
uv run vcam --help
uv run vcam doctor      # check your environment
```

Or install the CLI globally, from a checkout or from the wheel attached to a
[GitHub release](https://github.com/antowan/virtual-rtsp-camera/releases)
(replace `0.13.0` with the release you want):

```bash
uv tool install .
uv tool install "vcam @ https://github.com/antowan/vcam/releases/download/v0.13.0/vcam-0.13.0-py3-none-any.whl"
vcam --help
```

vcam is not published on PyPI. The `vcam` package there is an unrelated
project, so do not `pip install vcam`.

Capture replay needs `scapy`, an optional extra:

```bash
uv sync --extra replay          # or, installed globally: uv tool install '.[replay]'
```

Synchronized playback needs `PyAV`, also an optional extra (Docker images include it):

```bash
uv sync --extra sync            # or, installed globally: uv tool install '.[sync]'
```

## How it works

Under the hood the tool runs a [MediaMTX](https://github.com/bluenviron/mediamtx) server
(auto-downloaded for your architecture, SHA-256 verified) and one `ffmpeg` publisher per
camera, restarted automatically if it dies. [Capture replay](docs/capture-replay.md)
bypasses both and serves recorded packets from its own RTSP server, so nothing
re-packetises the stream on the way out.

`--mode` controls what happens between the file and the wire:

| mode | behaviour |
| --- | --- |
| `auto` *(default)* | files: **copy** H.264/HEVC, otherwise **transcode**; live: **copy** clean feeds, **transcode** cameras with faults |
| `copy` | pure passthrough — just read the video and stream it, no re-encode, near-zero CPU |
| `transcode` | re-encode with the resolution / fps / bitrate / codec / GOP you ask for |

In a `version: 2` file, a stream with `video` settings is re-encoded with them
under `auto` too, so it uses the CPU of a transcode.

```bash
# force a 720p15 2 Mbit/s H.264 feed regardless of the source
uv run vcam run -s videos/cam1.mp4 \
  --mode transcode --resolution 1280x720 --fps 15 --bitrate 2M --gop 30

# inspect a file and see which mode `auto` would pick
uv run vcam probe videos/cam1.mp4
```

## Configuration

For anything beyond a couple of cameras, use a YAML file — `vcam run` picks up
`./cameras.yaml` automatically:

```bash
uv run vcam init -s videos/cam1.mp4 -s videos/cam2.mp4   # write a seeded config
uv run vcam list                                          # table of cameras and URLs
```

```yaml
cameras:
  - name: cam1
    source: videos/cam1.mp4
  - name: grainy
    source: videos/cam2.mp4
    simulation:
      mode: noise
      noise_level: 60
```

Full reference: [docs/configuration.md](docs/configuration.md) — ports, auth, health
file, `start_offset`, legacy manifests, and the MediaMTX binary resolution order.

### Devices and scenes (camera model v2)

A `version: 2` file describes cameras the way IP cameras work: a camera has
sensors (its video inputs) and streams (the renditions it publishes), and a
scene keeps cameras that filmed the same place in step.

```yaml
version: 2
cameras:
  - id: gate
    sensors: [{id: visible, source: videos/gate.mp4}]
    streams:
      - {name: main, sensor: visible}     # rtsp://127.0.0.1:8554/gate/main
      - {name: sub, sensor: visible, mode: transcode, video: {resolution: 640x360}}
  - id: door
    sensors: [{id: cam, source: videos/door.mp4}]
    streams: [{name: main, sensor: cam}]  # rtsp://127.0.0.1:8554/door/main
scenes:
  - {id: entrance, cameras: [gate, door]}
```

```bash
uv run vcam config migrate --dry-run   # preview a v1 file as version 2; URLs stay the same
uv run vcam config migrate --replays-to-cameras   # list how replays: become capture cameras; --yes writes
```

With `--control`, the engine also serves `/api/v2`, a stable API for cameras,
scenes, replays and media assets. See [Camera model v2](docs/camera-model.md).

A network camera can be saved by name, with its password, and relayed as
`input://<id>`: `vcam inputs add yard-cam rtsp://192.0.2.20/stream1 -u operator`,
then `vcam camera add input://yard-cam --name yard`. ONVIF cameras are found
with `vcam inputs scan` and saved with
`vcam inputs describe SERVICE -u operator --save yard-cam`. A video file or
a capture is saved by name too, with
`vcam inputs add gate-clip --path media/gate.mp4`, and still played by its
path. See [Saved inputs](docs/configuration.md#saved-inputs).

A camera of the engine's host can be a sensor too: `vcam devices` lists them,
and with `devices: {enabled: true}` a sensor with `source: device://<id>`
publishes one as a main and a sub stream. See [Device cameras](docs/device-cameras.md).

### Control cameras while they stream

```bash
# Terminal 1: serve your config and enable the authenticated loopback API.
uv run --extra control vcam run -c cameras.yaml --control

# Terminal 2, in the same directory: add a stream without disconnecting other readers.
.venv/bin/vcam add videos/door.mp4 --name door
.venv/bin/vcam status
```

The first command owns the streams; exiting a client does not stop them.
The [control API guide](docs/control-api.md) covers remote clients, the
OpenAPI contract, and which changes persist in YAML.

### Live simulator streams

```bash
uv run vcam import-sim sim-streams.json -o cameras.yaml
uv run vcam run -c cameras.yaml --health-file /tmp/vcam-health.json
# -> rtsp://127.0.0.1:8554/<camera-id>
```

The `eais-sim-streams/1` manifest maps camera id, ingest URL, resolution and fps
to VCAM settings. Clean streams use `-c:v copy`; faults affect only the configured
camera. Missing publishers report `waiting-for-source` and reconnect with backoff.
Add `ingest: {}` to the YAML to run a separate loopback MediaMTX on port 8654.
Publishers must use the dedicated user, e.g. `rtsp://sim:@127.0.0.1:8654/sim/anpr-front`;
the manifest's credential-free URL remains valid for VCAM's local reader.
`vcam ingest` lists the feeds publishing to a running engine's ingest.
See [the live-source reference](docs/configuration.md#live-sources-and-simulator-ingest)
for authentication, timeout and synthetic-publisher verification.

## Documentation

| Doc | What's in it |
| --- | --- |
| [Simulation modes](docs/simulation-modes.md) | noise, degraded, frozen, blackout, flaky, stutter, custom filters |
| [Capture replay](docs/capture-replay.md) | replay `tcpdump` captures byte for byte, looping, redaction |
| [Capture cameras](docs/capture-cameras.md) | a `.pcap` as a v2 sensor: exact replay on port 8600, re-encoded streams, scenes |
| [Network faults](docs/network-faults.md) | a faulted copy of a stream: loss, delay, jitter, reordering, bandwidth cap, outages, over UDP and TCP |
| [Scenarios](docs/scenarios.md) | a timeline of faults across cameras in a file, checked and run by the engine |
| [Network chaos](docs/network-chaos.md) | Toxiproxy sidecar: latency, bandwidth, stalls, disconnects |
| [Configuration](docs/configuration.md) | full `cameras.yaml` reference, auth, health file, server binary |
| [Clock sync](docs/clock-sync.md) | RTCP NTP timestamps, visible system-clock adjustment and skew testing |
| [Synchronized playback](docs/synchronized-playback.md) | opt-in `vcam run` shared scene groups, compatible assets, isolated recovery and Docker usage |
| [Shared-clock experiment](docs/sync-prototype.md) | original synthetic feasibility harness and diagnostic measurements |
| [Control API](docs/control-api.md) | opt-in `vcam run --control`: add, edit, start/stop cameras on a running engine without touching other streams |
| [Device cameras](docs/device-cameras.md) | the host's webcam or USB camera as a v2 sensor, and encoder detection with `encoder: auto` |
| [Input catalog](docs/input-catalog.md) | media roots, simulator feeds, saved network cameras, ONVIF discovery, thumbnails and previews |
| [Camera model v2](docs/camera-model.md) | `version: 2` files: cameras with sensors and streams, scenes, the stable `/api/v2` and its compatibility rules, migration from v1 |
| [Running as a service](docs/service.md) | systemd (Linux) and launchd (macOS) installation |
| [Docker](docs/docker.md) | image details, compose, multi-arch builds, aarch64/Jetson |
| [Cheat sheet](CHEATSHEET.md) | one-page command map |
| [Proposals](docs/proposals/) | designs not built yet: recordings, destinations, media paths, ONVIF device emulation |

## Development

```bash
uv sync --extra control --extra prototype
uv run --extra control --extra prototype pytest
```

Without the `control` extra, the control API tests are skipped.

`scripts/preflight.sh` runs what CI runs (lint, types, tests); add `--live` for
streaming changes and `--docker` for the image. The checks one by one:

```bash
uv run ruff check .          # lint (pyflakes, import order, pyupgrade, bugbear)
uv run ruff format --check . # formatting, 100 columns
uv run mypy                  # type check src/vcam
```

`ruff check --fix` and `ruff format` apply the mechanical fixes.

## Contributing

Contributions are welcome, but this repository is intentionally maintained with a narrow
scope to keep it sustainable. For non-trivial changes, open an issue first and wait for
maintainer feedback. See [CONTRIBUTING.md](CONTRIBUTING.md) and
[CODE_OF_CONDUCT.md](CODE_OF_CONDUCT.md) for details.

## License

[MIT](LICENSE)
