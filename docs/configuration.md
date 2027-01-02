# Configuration file

For anything beyond a couple of cameras, use a YAML file:

```bash
uv run vcam generate                      # interactive wizard — scan cwd, write ./cameras.yaml
uv run vcam generate -d videos/           # scan a specific folder
uv run vcam init                          # writes a template ./cameras.yaml
uv run vcam init -s a.mp4 -s b.mp4        # ...seeded with two cameras
uv run vcam add videos/cam2.mp4 -n cam2   # append a camera to it
uv run vcam show                          # print the resolved config
uv run vcam list                          # table of cameras and their URLs
uv run vcam urls                          # one URL per line, for scripts
uv run vcam run                           # picks up ./cameras.yaml automatically
```

```yaml
server:
  host: 0.0.0.0          # bind address of the RTSP listener
  rtsp_port: 8554        # shared port for every camera
  api_port: 9997         # MediaMTX HTTP API, bound to loopback only
  log_level: warn        # error | warn | info | debug
  # auth:                # omit for anonymous access (the default)
  #   username: reader
  #   password: s3cret

cameras:
  - name: cam1           # becomes the RTSP path
    source: videos/cam1.mp4  # relative paths resolve next to this file
    mode: auto                 # auto | copy | transcode
    loop: true
    realtime: true
    start_offset: 0            # seconds to seek into the file
    transport: tcp             # publishing transport
    audio: false
    # sync_group: scene        # opt-in shared scene clock; see synchronized-playback.md

  - name: cam2
    source: videos/cam2.mp4
    start_offset: 12           # de-sync this feed from the others
    mode: transcode
    video:
      codec: h264              # h264 | h265
      resolution: 1280x720
      fps: 15
      bitrate: 2M
      gop: 30
      preset: veryfast
      # encoder: h264_nvenc    # explicit ffmpeg encoder, overrides `codec`
      # encoder: auto          # the usable hardware encoder for `codec`, else the software one

  - name: cam3
    source: videos/cam3.mp4
    port: 8555                 # own port -> its own server instance
    enabled: true
    simulation:                # omit entirely for a clean feed
      mode: normal             # see "Simulation modes"
```

Command line flags override the file for **every** camera, which is handy for
experiments:

```bash
uv run vcam run -c cameras.yaml --mode transcode --resolution 640x360 --fps 10
```

`--port` and `--host` say where the engine serves the streams. They hold for this run only: the control API shows them,
and never writes them to the file.

Other per-camera knobs: `--loop/--no-loop`, `--realtime/--no-realtime` (drop `-re` pacing
to push as fast as possible), `--start-offset` (seek into the file so feeds are de-synced),
`--transport tcp|udp`, `--audio/--no-audio`, and `--encoder` for hardware encoders
(e.g. `--encoder h264_nvenc` on hardware that supports it, or `--encoder auto`).

Legacy `streams.yaml` manifests (`streams:` with `offset_seconds`) are accepted too:

```bash
uv run vcam list -c streams.yaml
```

## Live sources and simulator ingest

`source` can also be an `rtsp://` or `udp://` URL, preserved exactly (including
query parameters). Live inputs ignore `loop` and `realtime`: no `-stream_loop`
or `-re` is applied, no file is required, and `start_offset` must be zero.
They cannot join a `sync_group`, which remains file-replay only. Simulator
cross-camera alignment and ground truth use the simulator manifest's timing
metadata, not VCAM's replay clock or RTCP wall-clock timestamps.

```yaml
ingest:                       # optional; omit if an ingest already runs elsewhere
  host: 127.0.0.1              # loopback by default
  rtsp_port: 8654
  password: ""                # dedicated "sim" user; set a password for off-host publishing
cameras:
  - name: anpr-front
    source: rtsp://127.0.0.1:8654/sim/anpr-front
    source_timeout: 5         # live socket read / probe timeout in seconds (0 < value <= 60)
    video:
      resolution: 1920x1080
      fps: 30
  - name: noisy
    source: rtsp://127.0.0.1:8654/sim/overview
    simulation:
      mode: noise
```

Live `auto` selects **copy** without faults and **transcode** with a non-normal
simulation or custom filters. Video settings apply only when transcoding.
RTSP inputs use TCP; both live protocols use `-fflags nobuffer` and a bounded
socket read timeout. Probes are bounded too and run independently so an absent
camera cannot stall other publishers' supervision. Live probe analysis is capped
at 0.5 seconds of media / 1 MB, rather than the longer file-probe defaults.
File source behavior is unchanged.

The optional ingest is a separately supervised MediaMTX instance, TCP-only,
with paths `~^sim/.+$`. Only user `sim` can publish; anonymous reads and API
access are loopback-only. Camera-facing servers and their authentication are
unchanged. Ingest RTSP, API and UDP port allocations cannot overlap the
camera/replay listeners. Generated configs are owner-readable/writable only.
For remote publishing, explicitly change `ingest.host` and set a non-empty
`ingest.password` (required for non-loopback hosts); keep its local API and
reader restrictions.

The simulator publisher URL must include the username:
`rtsp://sim:@127.0.0.1:8654/sim/<camera-id>` (or `sim:<password>@`).
The credential-free `ingest_url` in the manifest is still readable locally.
An existing anonymous simulator development ingest can also be used: leave
the VCAM `ingest` block out to avoid starting a second listener.

On a running engine, `vcam ingest` lists the feeds publishing to the ingest
and the address to publish to. The control API does the same and can turn
the ingest on: see [Simulator ingest](camera-model.md#simulator-ingest).

### Importing `sim-streams.json`

```bash
uv run vcam import-sim sim-streams.json                 # YAML to stdout
uv run vcam import-sim sim-streams.json -o cameras.yaml # refuses overwrite without --force
```

The importer requires schema `eais-sim-streams/1`, nonempty unique camera ids,
live `ingest_url`, positive width/height and fps. It maps id to name, URL to
source, width/height to `video.resolution`, fps to `video.fps`, and the optional
`hevc` codec to `video.codec: h265`. It ignores unrelated metadata and does not
probe streams, start ingest, watch for manifest updates, or consume ground-truth
events (including the optional SSE endpoint). Add `ingest: {}` explicitly if
VCAM should own ingest.

### Synthetic verification (no Unity required)

Start VCAM with the example above, then publish a synthetic camera on macOS:

```bash
ffmpeg -re -f lavfi -i testsrc2=size=1920x1080:rate=30 \
  -c:v h264_videotoolbox -profile:v high -pix_fmt yuv420p -g 30 -bf 0 \
  -f rtsp -rtsp_transport tcp rtsp://sim:@127.0.0.1:8654/sim/anpr-front
ffprobe -rtsp_transport tcp rtsp://127.0.0.1:8554/anpr-front
```

On Linux use `libx264 -preset veryfast -tune zerolatency` instead of
`h264_videotoolbox`. The opt-in integration test starts and cleans up its own
stack and publisher (ports 8554/8654 must be free):

```bash
uv run vcam install-server
VCAM_LIVE_TESTS=1 uv run pytest tests/test_live_integration.py -s
```

It compares ingest/output codec, profile, dimensions, frame rate, pixel format,
B-frames and color tags; measures the copy forwarder's CPU over 15 seconds
(must be below 5% of one core); verifies one clean and one faulted camera's
encoder commands; kills/restarts the source and checks waiting/recovery with
`--max-restarts 0`; rejects anonymous/wrong-user ingest publishers; and checks
UDP forwarding and read-timeout recovery. This is a stream-contract test,
not a GPU benchmark. The same file also drives a version 2 file through
`/api/v2`: it adds a camera, refuses a bad source, forms a scene only once the
disruption is allowed, and checks that every stream still decodes and that the
file keeps its comments.

## How `start_offset` behaves

To align rather than de-sync a set of cameras, assign the same `sync_group` to
at least two enabled cameras or replays. Synchronized groups require compatible H.264
constant-frame-rate assets, matching rate/frame count, looping over TCP, and no
offset or audio. A member that transcodes or has a pixel effect is rendered once
into a cached clip that keeps its frame rate and frame count. Configuration is
validated again after CLI overrides. See [Synchronized playback](synchronized-playback.md)
for asset admission, recovery, health reporting and examples. In a
[version 2 file](#version-2-files), scenes replace `sync_group`.

`start_offset` is applied **once, at startup**: the camera skips into the file, and every
later loop replays the file from the beginning. The feed therefore stays permanently
phase-shifted from its peers, which is the point — it stops several cameras fed from the
same clip showing identical frames.

In `copy` mode the seek still has to land on a keyframe, so it snaps to the nearest one.
With a file encoded at the default GOP of 250 frames that quantises the offset to ~10 s
steps. If you need precise offsets, either re-encode the source with frequent keyframes:

```bash
ffmpeg -i source.mp4 -c:v libx264 -g 25 -keyint_min 25 -sc_threshold 0 -c:a copy short-gop.mp4
```

or set `mode: transcode` on that camera, where the seek is frame accurate.

## Ports and paths

Default is **one port, one path per camera**. It keeps firewall rules simple, needs a
single server process, and matches how real NVRs expose channels.

Set `port:` on a camera only when you need to emulate separate physical devices. Cameras
are then grouped by port and one MediaMTX instance is spawned per group, each with its own
loopback API port.

## Authentication

Without `auth`, any client can read. With `auth`, readers must present the credentials.

Either way, anonymous publishing is restricted to loopback, so the `ffmpeg` publishers
spawned by `vcam` need no password. To publish to a camera's path from another machine, set
`auth` and publish with those credentials; for a simulator, use
[the ingest](#live-sources-and-simulator-ingest).

A version 2 file can also give one camera its own login (`cameras[].auth`), in
place of `server.auth` for that camera's streams; see
[Addressing](camera-model.md#addressing).

## Operating the running stack

```bash
uv run vcam run --health-file /tmp/vcam-health.json   # JSON snapshot refreshed every 5s
uv run vcam run --work-dir .vcam                      # keep the generated mediamtx.yml files
uv run vcam run --dry-run                             # print the plan, start nothing
uv run vcam run -v                                    # debug logging
```

Publishers that exit are restarted with exponential backoff (1s → 30s); `--max-restarts`
caps that. Scheduled `flaky` dropouts are exempt — they are planned stops, not crashes.
Live-source outages are also exempt from that budget and retry indefinitely,
with 1s to 30s backoff. Health cameras include `state`: `waiting-for-source`,
`starting`, `running`, `failed`, `suspended` or `stopped`. A source that is
reachable but whose publisher repeatedly fails still respects `--max-restarts`.
`Ctrl-C` stops the publishers and then the servers.

## Changing cameras while running

`vcam run --control` (or `control: {enabled: true}` in the YAML) starts an
authenticated control API next to the engine; see [the control API](control-api.md)
for the server, credentials and REST contract. The YAML stays the source of
truth: granular camera changes (`vcam camera add|edit|remove|enable|disable`) are
written back with comments preserved and applied to that camera only — other
publishers and their readers keep running. `vcam camera start|stop|restart` and
`vcam engine …` are runtime-only. Changes to `server` or `ingest` restart every
stream. A change to a `sync_group` member, or to who belongs to the group,
re-forms that group only: all of its members restart together on a new epoch
and other streams keep running. A changed replay restarts on its own, or with
its group. A change that restarts streams you did not edit goes through an
explicit `vcam config plan FILE` / `vcam config apply FILE --allow-disruption`.
Hand edits are never picked up on their own: `vcam config reload` previews them
and `--apply` applies them.

The client commands find the engine that owns `-c cameras.yaml` through a local
descriptor and check the engine's identity before sending anything. If that engine
is unreachable, or an explicit `--endpoint` fails, the command errors instead of
editing the file behind the engine's back. `--endpoint` takes precedence over
`VCAM_ENDPOINT`, then `VCAM_CONTROL_ENDPOINT`. With an explicit endpoint, media
paths belong to the engine; neither a local YAML nor a local clip is needed.
Do not combine an endpoint with `-c` or `--offline`.

With no engine running, `vcam add`, `list`, `urls` and `show` work offline.
`--offline` reads the file even when a controlled engine is running, but cannot
bypass its lock to write. URLs returned by a running engine never contain
reader credentials (offline `vcam urls` still includes them). `probe` and
`doctor` run locally by default; target an endpoint or explicitly pass `-c`
to run them on an engine. Use `--json` for scripts and `--no-wait` on a live
mutation to receive an operation ID instead of waiting for completion.

If a change is saved but a camera fails to start, the command says so; fix the
cause and retry with `vcam config reload --apply` or `vcam camera start NAME`.
A camera held with `vcam camera stop` stays stopped across `vcam engine restart`,
and when a change to a version 2 file gives it another port or path.

## Version 2 files

A file that starts with `version: 2` uses the [camera model v2](camera-model.md):
cameras with sensors and streams, scenes instead of `sync_group`, and replays
with IDs. A file without `version` is read as v1, as before.

```bash
uv run vcam config migrate --dry-run   # print the v2 document
uv run vcam config migrate             # rewrite cameras.yaml; keep cameras.yaml.v1.bak
```

Migration keeps every RTSP URL and relative source path, and checks that the
result serves exactly the same cameras before writing. YAML comments are not
carried over.

Each stream runs as its own publisher at its path, `<camera>/<stream>` unless
it sets `path:`. A file camera with more than one source (sensors or
pre-encoded renditions) runs them on one clock, and an active scene puts all
its cameras on one clock. Streams on a clock play their file, or a render of it
made once when they transcode or carry effects; they cannot use audio or a
start offset. A pre-encoded rendition gives a frame-locked sub stream without
rendering; set `sync_sensors: false` to run every stream on its own. A camera with one source can mix copy and transcoded streams; they are not
frame-locked.

An active scene can also list capture replays, which play its shared timeline.
Not yet: multi-segment replay paths. `vcam add` and v1 camera changes through
the control API refuse to edit a v2 file; edit it, change it through
`/api/v2`, or run `vcam config reload --apply` instead. The v1 API lists every
stream as a camera named by its path, but its per-camera routes cannot address
a multi-segment path; use `/api/v2`.

```yaml
version: 2
cameras:
  - id: gate                                    # rtsp://host:8554/gate/main, gate/sub, gate/ir
    sensors:
      - {id: visible, source: media/gate-rgb.mp4}
      - {id: thermal, source: media/gate-ir.mp4}
    streams:
      - {name: main, sensor: visible}
      - {name: sub, sensor: visible, source: media/gate-rgb-640.mp4}  # pre-encoded
      - {name: ir, sensor: thermal}
  - id: rear
    sensors: [{id: cam, source: media/lane1-rear.mp4}]
    streams: [{name: main, sensor: cam}]
  - id: lobby                                   # no clock: copy main, transcoded sub
    sensors: [{id: cam, source: media/lobby.mp4}]
    streams:
      - {name: main, sensor: cam}
      - {name: sub, sensor: cam, mode: transcode, video: {resolution: 640x360}}
scenes:
  - {id: lane1, cameras: [gate, rear]}           # one clock for all four streams
```

Every source on a clock needs the same frame rate and frame count.

### Saved inputs

A network camera can be saved once under `inputs` and read by name
(capability `network-inputs`). A sensor names the input with
`input://<id>`, and a stream names one of its renditions with
`input://<id>/<name>`:

```yaml
version: 2
inputs:
  - id: yard-cam
    name: Yard
    url: rtsp://192.0.2.20/stream1                # no user info here
    auth: {username: operator, password: yard-pass}
    renditions:
      - {name: sub, url: rtsp://192.0.2.20/stream2}
cameras:
  - id: yard
    sensors: [{id: cam, source: input://yard-cam}]
    streams:
      - {name: main, sensor: cam}
      - {name: sub, sensor: cam, source: input://yard-cam/sub}   # the device's own sub stream
```

- `url` and the rendition URLs are `rtsp://` or `udp://`. The username and
  password go in `auth`, which applies to the `rtsp://` URLs of the input;
  the password may hold any printable character.
- The password is written in this file, like `server.auth` and a camera's
  `auth`. The API, the logs and the health file never show it.
- A change of `url`, `auth` or a rendition restarts the cameras that read
  the input. A typed `rtsp://` URL in a sensor keeps working; saving an
  input is optional.

On a running engine:

```bash
uv run vcam inputs add yard-cam rtsp://192.0.2.20/stream1 --name Yard \
  --username operator --rendition sub=rtsp://192.0.2.20/stream2
uv run vcam inputs list
uv run vcam camera add input://yard-cam --name yard   # one stream per rendition
uv run vcam inputs remove yard-cam                    # refused while a camera reads it
```

`vcam inputs add` asks for the password, or reads it from
`VCAM_INPUT_PASSWORD`. See [Saved inputs](camera-model.md#saved-inputs) for
the API.

A video file or a capture can be saved by name too (capability
`file-inputs`), with a `path` in place of the `url`:

```yaml
version: 2
inputs:
  - {id: gate-clip, name: "Gate, morning", path: media/gate.mp4}
  - {id: lane-1, path: /srv/vcam/captures/lane-1.pcapng}
cameras:
  - id: gate
    sensors: [{id: cam, source: media/gate.mp4}]   # the path, not input://gate-clip
    streams: [{name: main, sensor: cam}]
```

- `path` is any path a sensor `source` accepts, with a video or capture
  extension. A relative path resolves next to this file. An input with a
  `path` takes no `auth`, `renditions` or `onvif`.
- A camera plays the file by its path, as before; `input://` is for
  network cameras. Saving, renaming or removing a file input restarts
  nothing, and it cannot be removed while a sensor plays its path.

```bash
uv run vcam inputs add gate-clip --path media/gate.mp4 --name "Gate, morning"
uv run vcam inputs list                               # kind, path, and the cameras that play it
```

An ONVIF camera can be found and saved without typing its stream URLs
(capability `onvif-discovery`):

```bash
uv run vcam inputs scan                               # a WS-Discovery probe, 3 s
uv run vcam inputs scan --address 192.0.2.20          # a camera multicast does not reach
uv run vcam inputs describe http://192.0.2.20/onvif/device_service -u operator
uv run vcam inputs describe http://192.0.2.20/onvif/device_service -u operator --save yard-cam
uv run vcam inputs describe --input yard-cam          # again, with the stored password
```

The scan sends a probe only when asked, on the engine's own network
segment: in a Docker bridge network it finds nothing, so use
`--network host` on Linux or `--address`. `--save` keeps the largest
profile as the input's URL and the others as renditions named after their
profiles. The scan's "saved as" column names the saved input each device
is, with any other input saved at its address in parentheses. See
[ONVIF discovery](camera-model.md#onvif-discovery).

### Device cameras

A camera can publish a camera attached to the engine's host, such as a Mac's
built-in camera or a USB camera on Linux. Devices are off until the file
turns them on:

```yaml
version: 2
devices: {enabled: true}
cameras:
  - id: desk
    sensors: [{id: cam, source: device://default}]
    streams:
      - {name: main, sensor: cam}
      - {name: sub, sensor: cam, video: {resolution: 640x360}}
```

```bash
uv run vcam devices                                  # the host's cameras and their device:// IDs
uv run vcam camera add device://default --name desk  # on a running engine
```

Device streams are always encoded, with `encoder: auto` unless they name an
encoder. On macOS the app or terminal that runs the engine needs camera
access. See [Device cameras](device-cameras.md).

## Server binary

Resolution order: `--mediamtx-binary` → `$VCAM_MEDIAMTX_BIN` → `mediamtx` on `PATH` →
local cache → download from GitHub releases (checksum-verified).

```bash
uv run vcam install-server                     # pre-fetch into the cache
uv run vcam run --no-download                  # never reach the network
VCAM_CACHE_DIR=/opt/vcam uv run vcam install-server
```
