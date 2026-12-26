# Camera model (v2)

> **Status: stable since 0.8.0.** The engine serves `version: 2` files and
> `/api/v2` next to v1: cameras with several sensors and streams, camera clocks
> and scenes, pre-encoded and rendered renditions, capture replays in scenes,
> media assets, and changes that restart only what they affect. `/api/v2` and
> the `version: 2` file format follow the [compatibility rules](#compatibility):
> later releases only add to them, behind new [capabilities](#capabilities).
> v1 configurations keep loading; see [Migration from v1](#migration-from-v1).

## Why a new model

v1 has one entity: a camera entry is one RTSP path fed by one source. A client
that wants to show a device with main and sub streams, or a device with several
channels, has to guess the grouping from names. `sync_group` also mixes two
ideas: keeping renditions of one camera aligned, and keeping different cameras
that film one scene aligned.

v2 models what VCAM emulates: IP cameras.

```mermaid
flowchart LR
  F["File"] --> S1
  L["Live RTSP/UDP"] --> S2
  subgraph C["Camera (device)"]
    S1["Sensor: visible"] --> M1["Stream: main"]
    S1 --> U1["Stream: sub"]
    S2["Sensor: thermal"] --> M2["Stream: main"]
  end
  SC["Scene"] -. shared clock .-> C
```

## Concepts

| Concept | Represents | Real-world equivalent |
| --- | --- | --- |
| **Camera** | A virtual device: identity, RTSP port, enablement, its sensors and streams | An IP camera or a video encoder |
| **Sensor** | One video input with its timeline (loop, offset, pacing) and image effects | An image sensor, lens or encoder input (ONVIF video source) |
| **Stream** | One published rendition of one sensor at one RTSP path | A stream profile such as main or sub (ONVIF media profile) |
| **Scene** | A shared looping timeline across file cameras and capture replays | Cameras filming the same space, recorded together and replayed in step |
| **Replay** | A byte-for-byte RTSP replay of a capture on its own listener | A recorded camera, wire-exact |

A sensor source is a file on the engine host or a live `rtsp://` / `udp://` URL.
A sensor with a live source is a **relay**.

## Sensors and streams in practice

A **sensor** is one piece of footage. A **stream** is one way of publishing it.
Streams of one sensor always show the same picture; different footage is
always a different sensor.

**Real devices.** A typical dome or bullet camera has one image sensor and
publishes the same picture twice: a *main* stream (for example 1920×1080 at a
high bitrate, for recording) and a *sub* stream (640×360 at a low bitrate, for
live grids and analytics). That is one sensor with two streams. A
dual-spectrum camera has a colour lens and a thermal lens in one housing, with
one IP address and one RTSP port, and each lens has its own main and sub
streams: one camera, two sensors. Multi-lens panoramic cameras and video
encoders with several analogue inputs follow the same pattern.

**Sensor IDs are free names.** VCAM does not inspect what the footage shows.
`visible` and `thermal` in the examples mean "first and second video input of
this device"; `lens2` or `channel-2` work just as well.

**What a stream can be.** Every kind shows its sensor's footage:

| Stream | Produced by | Example |
| --- | --- | --- |
| Copy | The sensor's file or feed, republished unchanged | `main` = `gate-rgb.mp4` as is |
| Transcoded | VCAM re-encodes the sensor's footage (resolution, fps, bitrate, codec) | `sub` = the same file at 640×360, 800 kbit/s |
| Pre-encoded rendition | A second file holding the same footage already encoded differently, published unchanged and kept in step with the sensor | `sub` from `gate-rgb-640.mp4` |
| Upstream rendition | A relayed real camera's own rendition | `sub` from `rtsp://192.0.2.10/stream2` |

Image effects such as noise or freeze belong to the sensor, so every stream of
that sensor shows them.

In the [configuration example](#configuration), camera `gate` publishes three
URLs on one device: `rtsp://host:8554/gate/main` and `gate/sub` show the
colour picture, and `gate/main-ir` shows the thermal picture.

**Sensor or separate camera?**

- Inputs of one physical device: several sensors in one camera. VCAM keeps them
  in step automatically.
- Separate devices, such as the front and rear cameras of a toll lane: separate
  cameras, joined by a [scene](#scenes) when they must stay in step.
- Unrelated footage that should not be kept in step: separate cameras, or one
  camera with `sync_sensors: false`.

## Rules

1. **A stream renders exactly one sensor.** It never carries different footage.
   Different footage is a different sensor or a different camera.
2. **Device identity decides sensors versus cameras.** One physical multi-sensor
   device (visible + thermal, multi-lens, multi-channel encoder) is one camera
   with several sensors. Viewpoints that a consumer registers as separate devices
   are separate cameras, joined by a scene when they must stay aligned.
3. **Synchronization is never configured per stream.** Streams and sensors of
   one camera are aligned by the camera (see [Synchronization](#synchronization))
   unless it sets `sync_sensors: false`, and cameras are aligned only through a
   scene.
4. **A camera or replay belongs to at most one scene**, because it has only one
   timeline (see [Scenes](#scenes)). A scene with fewer than two enabled
   members is dormant: it is kept but runs no clock. Unlike v1, which
   rejects a group with exactly one enabled camera, disabling a member never
   requires editing the scene first.
5. **Live sources have no timeline.** A camera's sensors are either all files or
   all live. Live cameras cannot join a scene, loop, or start at an offset:
   only looping recorded footage (files and capture replays) is synchronized.
6. **A camera has one RTSP port.** All its streams use it, except the exact
   streams of [capture cameras](capture-cameras.md), which are served on the
   engine's capture port. Paths are unique per port.
7. **Identifiers are stable.** Camera, scene and replay IDs share one
   engine-wide namespace: no two of them are equal, whatever their kind.
   Sensor IDs and stream names are unique within their camera. Display names are
   free text and never change URLs.
8. **Every configuration change goes through one plan:** validation, media
   admission, impact, then apply. No endpoint bypasses it. Actions (start,
   stop, restart) are transient: they never change the configuration and
   affect only their target camera or the members of their target scene.

## Synchronization

All levels use one mechanism, the existing
[synchronized playback](synchronized-playback.md) engine: one scene epoch,
frame-locked loop wrap, and rejoin at a future IDR after a failure.

| Level | Aligned by | Configured by the user |
| --- | --- | --- |
| Streams of one sensor | The camera clock for pre-encoded and rendered streams; the shared sensor pipeline (capability `shared-pipeline`) for transcoded ones | Never |
| Sensors of one camera | The camera clock | Automatic for file cameras with more than one source; opt out with `sync_sensors: false` |
| Cameras | The scene clock | Yes, with `scenes:` |

A camera has a clock when it has more than one file source (sensors or
pre-encoded renditions) or belongs to an active scene. A scene merges its
members' clocks into one.

With `shared-pipeline`, the streams of a sensor outside a clock come from one
ffmpeg that reads the sensor's source once: copy streams pass it through, and
transcoded streams share one decode and the sensor's effects before each
scales and encodes its own picture. They start, loop and restart together on
one timeline. A change to one of them, or an action on one of them, restarts
the sensor's other streams too. On a clock, each stream is a member of the
clock instead.

A camera with `sync_sensors: false` has no clock: each sensor runs as its own
publisher, independent of the others, so sources may differ in length, frame
rate and codec, and effects, transcoding, audio and start offsets are allowed.
Such a camera cannot join a scene and cannot use pre-encoded renditions, since
nothing would keep them aligned. Use it for devices whose inputs do not need
frame alignment, such as a visible and thermal pair cut from unrelated clips.

### Scenes

A scene replays footage that was recorded together, such as the front and rear
cameras of one toll lane, so that every reader sees the same instant on every
member. It runs one looping timeline: every member starts at the same epoch and
wraps at the same moment, and a reader that connects late joins the running
timeline instead of starting from the beginning.

**Only looping recorded footage can join a scene.**

| Member | In a scene | Why |
| --- | --- | --- |
| File camera (`loop: true`, real time) | Yes | VCAM owns its timeline |
| Capture replay (`loop: true`, `speed: 1`) | Yes, capability `replay-scenes` | VCAM owns its timeline; readers share it |
| Capture camera with only its exact stream | Yes, capability `capture-cameras` | As a replay; see [Capture cameras](capture-cameras.md) |
| Live camera (`rtsp://`, `udp://`) | Never | The upstream owns the timeline; VCAM relays it as it arrives. Cameras filming live are already aligned by real time |
| Camera with `sync_sensors: false` | Never | It has no clock to share |
| Non-looping file camera or replay | Never | No loop to align |

Members must have the **same loop length**. File cameras need the same frame
rate and frame count. Replays need loop periods within one frame interval of
each other and of any file members; trim captures recorded together to the
same time window, for example with `editcap -A/-B`. A capture's loop length is
its video frame count times its frame interval, both read from its RTP clock;
without video timing it is the capture's duration plus its mean packet gap. VCAM aligns the start of
each loop; it cannot correct footage that was cut at different moments.

**A member belongs to at most one scene.** A member has one timeline, with one
epoch and one loop length, so two scenes would give it two conflicting clocks.
Membership is also transitive: if A must align with B and A with C, then B is
aligned with C, which is one scene of three. Configure that as one scene. To
show the same footage in two unrelated groupings, declare a second camera or
replay with the same source and its own ID and path; each copy joins one scene.

**Replays in a scene** (capability `replay-scenes`). A scene replay plays one
shared timeline anchored to the scene epoch instead of one timeline per
reader. A reader that connects mid-loop starts at the next keyframe on that
timeline (an H.264 IDR or H.265 IRAP access unit, with the parameter sets
before it), and the `PLAY` response's `RTP-Info` gives its first sequence
number and timestamp. Packets stay byte-identical, as in a standalone replay;
looping rewrites headers as with `rewrite_on_loop: true`, which a scene replay
requires.

- With file cameras in the scene, loop 0 of each replay starts with frame 0
  of their clock, and every loop lasts the clip's length, so a replay never
  drifts from the cameras by the small difference in loop lengths.
- A scene of replays alone takes its epoch when the engine starts and loops
  at the length of its first listed replay.
- A replay joins, leaves or changes on a running scene without re-forming it:
  it restarts alone, on the running epoch. When the scene re-forms, its
  replays restart with it on the new epoch.
- Stopping a scene stops its replays, which start again with the scene.
  Scene and camera actions do not address replays individually yet.

Every file a clock plays must pass today's admission rules (replays are
checked for loop length only, as described above). For a rendered stream (see
below) that file is its render, so its source needs only a constant frame rate
from 1 to 120 fps that ffmpeg can decode:

- exactly one video track: H.264 with MP4-style four-byte AVCC NAL lengths;
- constant, integral one-frame timing between 1 and 120 fps, every access unit
  timestamped, presentation starting at PTS 0, DTS advancing one frame per
  access unit, and limited decode reordering;
- closed GOPs starting with an IDR, with IDR spacing of at most 10 s;
- the **same frame rate and frame count as every other source on the clock**;
- at most 108,000 frames and 64 MiB of compressed video per source, and
  256 MiB per clock;
- sensor and stream settings: loop, real time, no start offset, no audio and
  TCP transport; transcoding and effects as described below.

**Pre-encoded renditions.** A stream can set its own `source`: the same footage
already encoded at another resolution or bitrate. VCAM publishes it unchanged
and locks it to the sensor's clock. VCAM checks timing, not content. This is
the main way to get frame-locked main and sub streams from files without
transcoding.

**Transcoded streams and effects on a clock** (capability `sync-transcode`). A
stream on a clock that sets `mode: transcode` or `video` settings, or whose
sensor has effects, is rendered once: ffmpeg decodes the stream's file,
applies the sensor's effects and the stream's scale, encoder, bitrate and GOP,
and writes an H.264 MP4 with the same frame rate and frame count. The clock
plays the render as it plays a pre-encoded rendition, so the stream stays
frame-locked and costs no CPU while it plays. Effects are computed once and
repeat on every loop.

- Renders are cached in `renders/` under VCAM's cache directory
  (`$VCAM_CACHE_DIR`, by default `~/Library/Caches/vcam` on macOS and
  `~/.cache/vcam` elsewhere), keyed by the source file and the full ffmpeg
  recipe. Restarts and unrelated changes reuse them, and streams with the same
  file and settings share one. A render unused for 30 days is removed when
  another render finishes.
- A change through the API renders before anything restarts, so the request
  takes as long as the render. Other changes and actions, such as an engine
  stop, do not wait for it; a change that lands meanwhile makes the rendering
  request fail with `412` if it no longer matches the file. A render that fails is rejected as
  `render_failed`; one whose frame count differs from the clock's, for example
  through a filter that drops frames, as `frame_count_mismatch`. `vcam run`
  renders while the clock starts.
- Without `gop`, a render has a keyframe every two seconds (every ten seconds
  for `degraded`), so late readers and a rejoining member start within two
  seconds.
- A stream on a clock cannot change the frame rate (`video.fps`), use H.265 or
  an encoder other than H.264, or use the timing effects `frozen`, `stutter`
  and `flaky`: these are rejected as `422 validation_failed`. A camera that
  needs them sets `sync_sensors: false` and leaves any scene.

Pre-encoded renditions stay the cheapest choice when the files exist.

**Actions and recovery.** Starting, stopping or
restarting one camera in a scene keeps the scene epoch: the rest of the scene
keeps playing, and the camera rejoins the running timeline at its next IDR. A
stopped member stays stopped, across scene and engine restarts and
configuration changes that keep it, until it is started again; starting a
member of a stopped scene marks it to start with the scene. Changing a scene's
membership or a member's media re-forms the scene: every member restarts with
a new epoch.

Scene actions, and camera actions on a camera with its own clock, act on that
one clock; every other camera, scene and server keeps playing. `stop` stops
every stream on the clock. `start` starts them behind one barrier and releases
them on a new epoch, except members stopped on request, and `restart` does both. A start or restart holds other
control requests until the clock's streams line up (up to about 16 s). A
stopped clock stays stopped, across engine restarts and configuration changes
that keep it, until it is started again; changing its membership does not
start it. An action on a dormant scene acts on its one enabled camera as a
camera action would.

## Media paths

Capability `media-paths`. Every stream is served by one of three media paths,
and the path decides which stream settings it can use. The engine picks it
from the configuration; nothing sets it directly:

| Path | Serves | Published by |
| --- | --- | --- |
| `ffmpeg` | Every stream of a camera without a clock: files, live sources, device cameras, and the derived streams of capture cameras | One ffmpeg per sensor into MediaMTX, on the camera's port |
| `clock` | Every stream of a camera with a clock: its own (more than one file source) or an active scene's | The clock's synchronized publishers into MediaMTX, on the camera's port |
| `capture` | The exact stream of a capture camera | The capture server, on the capture port (`captures.port`, 8600) |

v1 `replays:` are served like `capture`, by a replay server on their own port.

What each path supports:

| Stream setting | `ffmpeg` | `clock` | `capture` |
| --- | --- | --- | --- |
| Copy of the source (`mode: copy`) | Yes | H.264 files that pass [admission](synchronized-playback.md#supported-source-profile) | The capture byte for byte |
| Transcode (`mode: transcode`, `video` resolution, bitrate, GOP) | Yes, live. With `mode: auto`, `video` settings transcode the stream too | Any `video` setting renders the stream once into a cache, which is then copied | No: any `video` setting makes the stream derived, on `ffmpeg` |
| Frame rate (`video.fps`) | Yes | No: the stream keeps its sensor's rate | No |
| H.265 (`codec: h265`, an H.265 encoder) | Yes | No: clocks publish H.264 | What the capture carries |
| `encoder: auto` | First usable hardware encoder, else software | Software encoder, else the first usable hardware one ([Encoders](#encoders)) | No encoding |
| Pixel effects (`noise`, `degraded`, `blackout`, `filters`) | Yes, live | Rendered once into a cache | No: effects make every stream of the sensor derived |
| Timing effects (`frozen`, `stutter`, `flaky`) | Yes | No | No |
| Picture effects during a [scenario](scenarios.md#picture-effects) | Yes, encoded for the run | No | No |
| Audio (`audio: true`) | Yes | No | Every track of the capture, as recorded |
| Publish over UDP (`transport: udp`) | Yes | No: TCP only | Not applicable: no publish leg |
| `loop: false`, `realtime: false`, `start_offset` | Yes, for files | No | No: a capture always loops in real time |
| Live and device sources | Yes | No: only recorded footage has a timeline | No |
| One read per sensor (`shared-pipeline`) | Yes | Each stream is a member of the clock | One program per sensor |
| Camera `auth` | Yes | Yes | Yes, per path |
| Network faults (`network`) | Yes: a relay on the capture port reads the stream from MediaMTX and faults each reader's copy | Yes, as `ffmpeg` | Yes, in-process: the capture program serves the copy at `<path>-net` |
| `fail-auth` for new readers (`reader-faults`) | Yes, and on its faulted copy | Yes, as `ffmpeg` | Yes, for the exact stream and its copy |
| `refuse` for new readers (`reader-faults`) | On its faulted copy only: MediaMTX cannot refuse a reader and keep the others | As `ffmpeg` | Yes: on its copy, or on the exact stream without one |
| Stream measures (`stream-metrics`) | Yes | Yes | Yes, for the exact stream |
| Reader measures (`reader-metrics`) | Yes; without jitter and loss in %, except on its faulted copy | Yes; without jitter and loss in %, except on its faulted copy | Yes, for the exact stream and its copy |
| Samples over time (`metric-samples`) | Yes | Yes | Yes, for the exact stream |

A setting the stream's path cannot use is refused when the configuration is
validated, with `422 validation_failed` on `/api/v2` and the same message from
`vcam run`. On a clock the message names every refused setting and ends with
`(see Media paths in docs/camera-model.md)`; a camera with its own clock can
leave it with `sync_sensors: false`, which moves its streams to `ffmpeg`. A
member of a dormant scene is served by `ffmpeg` but already follows the
`clock` column, since it joins the clock as soon as the scene has two enabled
members; its refusal names the scene. A
plan names the path of every stream it would serve (`media_paths`, see [Impact
and confirmation](#impact-and-confirmation)), so a client can show it before
anything changes. Which differences are by design and which are planned to
close is in [the media paths proposal](proposals/media-paths.md).

## Relay

A relay sensor consumes an upstream camera, optionally transforms it, and
re-serves it.

- **Passthrough:** a `copy` stream republishes the upstream video unchanged.
- **Transform:** image effects, or a stream with `transcode` video settings
  (resolution, fps, bitrate, codec, GOP), decode and re-encode the feed.
- **Upstream renditions:** a stream can relay the upstream device's own
  rendition, such as its sub stream, by setting `source`. VCAM does not align it
  beyond what the upstream device provides.
- **Sessions:** with `shared-pipeline`, a sensor opens its upstream URL once
  and shares the session with all of its streams. A stream with its own
  upstream `source` owns a separate session, and two sensors relaying the same
  URL open one each. Without it, each stream opens its own.
- **Credentials:** API responses and logs show the URL without user info and
  with any query replaced by `[REDACTED]`; the read-only sensor field
  `credentials` tells whether user info is stored. A submitted URL replaces
  the stored one completely; submit a URL without user info to clear
  credentials. A value containing `[REDACTED]` is rejected with
  `422 redacted_input`, as in v1.
- **Saved inputs:** a sensor can name an upstream camera saved in the
  configuration instead of its URL, with `source: input://<id>`
  (capability `network-inputs`; see [Saved inputs](#saved-inputs)). The
  camera's password is then stored once, under the input.
- **Keeping a stored source:** in `PUT` and `PATCH`, `sensors` and `streams`
  arrays replace the stored arrays whole, with one exception: a submitted
  sensor that matches a stored sensor by `id`, or a stream that matches by
  `name`, keeps the stored `source` when it omits `source`. This keeps user
  info and query options such as UDP `fifo_size` when a client round-trips a
  `GET` response with `source` removed.

## Configuration

A v2 document declares `version: 2`. Without it, the file is read as v1.

```yaml
version: 2
server:
  rtsp_port: 8554

cameras:
  - id: gate                           # multi-sensor device, aligned by its own clock
    name: North gate
    sensors:
      - id: visible
        source: media/gate-rgb.mp4
      - id: thermal
        source: media/gate-ir.mp4
    streams:
      - {name: main, sensor: visible}
      - {name: sub, sensor: visible, source: media/gate-rgb-640.mp4}   # pre-encoded rendition
      - {name: main-ir, sensor: thermal}

  - id: door
    auth: {username: operator, password: door-pass}   # readers log in like on the device
    sensors: [{id: cam, source: media/door.mp4}]
    streams: [{name: main, sensor: cam}]

  - id: lobby                          # relay with an effect and a transcoded sub stream
    port: 8555
    sensors:
      - id: cam
        source: rtsp://user:pass@192.0.2.10/stream1
        simulation: {mode: noise, noise_level: 20}
    streams:
      - {name: main, sensor: cam}
      - {name: sub, sensor: cam, mode: transcode, video: {resolution: 640x360, bitrate: 800k, encoder: auto}}

  - id: yard                           # relay of a saved input and of its sub stream
    sensors: [{id: cam, source: input://yard-cam}]
    streams:
      - {name: main, sensor: cam}
      - {name: sub, sensor: cam, source: input://yard-cam/sub}

inputs:                                # needs capability network-inputs
  - id: yard-cam
    name: Yard
    url: rtsp://192.0.2.20/stream1
    auth: {username: operator, password: yard-pass}
    renditions:
      - {name: sub, url: rtsp://192.0.2.20/stream2}

scenes:
  - id: entrance
    cameras: [gate, door]
  - id: toll-lane-1                    # captures of one lane, recorded together
    replays: [lane1-front, lane1-rear]  # needs capability replay-scenes

replays:
  - {id: cam1-capture, source: captures/cam1.pcapng, port: 8600}
  - {id: lane1-front, source: captures/lane1-front.pcapng, port: 8601}
  - {id: lane1-rear, source: captures/lane1-rear.pcapng, port: 8602}
```

`server`, `ingest` and `control` keep their v1 meaning.

### Camera

| Field | Default | Notes |
| --- | --- | --- |
| `id` | required | Stable, engine-wide unique, `[A-Za-z0-9][A-Za-z0-9_.-]*` |
| `name` | `id` | Display name |
| `enabled` | `true` | Disabled cameras publish nothing |
| `port` | `server.rtsp_port` | RTSP port for every stream of the camera |
| `auth` | none | `{username, password}` readers of every stream of the camera need, in place of `server.auth`; see [Addressing](#addressing) |
| `sync_sensors` | `true` | `false` runs sensors and streams independently; see [Synchronization](#synchronization) |
| `sensors` | required | One or more |
| `streams` | required | One or more |

### Sensor

| Field | Default | Notes |
| --- | --- | --- |
| `id` | required | Unique within the camera |
| `source` | required on create | File path (relative to the config), `rtsp://` / `udp://` URL, `input://<id>` for a [saved input](#input), or `device://<id>` for a camera of the engine's host ([Device cameras](device-cameras.md)); see [keeping a stored source](#relay) |
| `loop` | `true` | Files only |
| `realtime` | `true` | Pace files at their native rate; files only |
| `start_offset` | `0` | Seconds; files only, not on a clock |
| `source_timeout` | `5` | Live read timeout in seconds |
| `simulation` | `normal` | v1 [simulation modes](simulation-modes.md), applied to every stream of the sensor |
| `sdp`, `speed`, `track` | none, `1`, first video track | Capture sensors only; see [Capture cameras](capture-cameras.md#sensor-fields) |
| `format` | chosen by the engine | Device sensors only: `{resolution, fps, pixel_format}`; see [Device cameras](device-cameras.md#sensor-fields) |

### Stream

| Field | Default | Notes |
| --- | --- | --- |
| `name` | required | Unique within the camera; for example `main`, `sub` |
| `sensor` | required | Sensor ID in the same camera |
| `path` | `<camera-id>/<name>` | RTSP path; one or more ID segments joined by `/` |
| `source` | none | Pre-encoded or upstream rendition of the sensor (see above); `input://<id>/<rendition>` for a rendition of a [saved input](#input) |
| `mode` | `auto` | `auto`, `copy` or `transcode`; effects force `transcode`. With `auto`, `video` settings transcode too, on every path; without them `auto` copies a source ffmpeg can pass through (an H.264 or H.265 file, a live URL) and transcodes the rest, devices included. `copy` keeps the source and ignores `video` settings off a clock |
| `video` | none | v1 video settings: codec, encoder, resolution, fps, bitrate, gop, preset; `encoder: auto` picks a hardware encoder (capability `encoders`; see [Encoders](#encoders)) |
| `audio` | `false` | Publish the audio track; not on a clock |
| `transport` | `tcp` | Transport from the publisher to the media server |
| `network` | none | A faulted copy of the stream on the engine's own RTSP port, beside it (capability `network-faults`; see [Network faults](#network-faults)) |

### Scene

| Field | Notes |
| --- | --- |
| `id` | Engine-wide unique |
| `cameras` | File camera IDs, or capture cameras with only their exact stream |
| `replays` | Capture replay IDs (capability `replay-scenes`) |

Each camera or replay is in at most one scene. A scene is active with two or
more enabled members in total, and dormant otherwise.

### Replay

v1 `ReplaySpec` fields, with `id` in place of `name` and an optional `path`
(default `id`). A replay serves `rtsp://<host>:<port>/<path>` on its own
listener and has no sensors, streams or effects. A replay in a scene must keep
`loop: true`, `speed: 1` and `rewrite_on_loop: true`.
`vcam config migrate --replays-to-cameras` rewrites replays as
[capture cameras](capture-cameras.md#converting-replays).

### Input

Something a camera can play, saved by name: a network camera (capability
`network-inputs`), or a video file or a capture (capability `file-inputs`).
An input names either a `url` or a `path`, never both. Sensors and streams
read a network camera through an `input://` source, and play a file or a
capture by its path; see [Saved inputs](#saved-inputs).

| Field | Default | Notes |
| --- | --- | --- |
| `id` | required | Unique among inputs, `[A-Za-z0-9][A-Za-z0-9_.-]*` |
| `name` | `id` | Display name |
| `url` | none | A network camera: `rtsp://` or `udp://`, without user info |
| `path` | none | A video file or a capture: any path a sensor `source` accepts, with a video or capture extension ([Assets](#assets) lists them). Unique among inputs. A relative path resolves next to the config file |
| `auth` | none | `{username, password}` for `url` and for every `rtsp://` rendition; needs an `rtsp://` `url` |
| `renditions` | none | `[{name, url}]`, at most 16: the device's other renditions, such as its sub stream |
| `onvif` | none | `{service, uuid}`: the device service the camera was found at. Kept for display |

`auth`, `renditions` and `onvif` belong to a network camera: an input with a
`path` refuses them. A version 1 file has no inputs and refuses `input://`
sources.

## Addressing

A stream is served at `rtsp://<host>:<camera.port>/<path>`. The default path is
`<camera-id>/<stream-name>`, for example `rtsp://host:8554/gate/main`. Server
authentication (`server.auth`) applies to every stream, except the streams of a
camera with its own credentials.

**Credentials** (capability `camera-credentials`). A camera with `auth` is
read with its own username and password, like a device with its own login;
the other cameras keep `server.auth`, or stay anonymous without it. Each pair
opens only its own camera's streams, even on a shared port. Once any camera
on a port has credentials, that port accepts publishers from loopback only,
as it does with `server.auth`. Replays keep `server.auth`. Credentials use
the characters `server.auth` accepts, and a version 1 file cannot set them.

A credentials change restarts nothing: the media server's reader list changes
in place and the camera's streams keep publishing. Readers connected to a
camera whose credentials are set or changed are disconnected and must
reconnect with the new ones; removing `auth` disconnects nobody.

## Network faults

Capability `network-faults`. A stream with a `network` block gets a faulted
copy: the same stream, served by the engine's own RTSP port (`captures.port`,
8600), whose readers each get their packets through their own faults, as over
a bad link. The stream itself is untouched: adding, changing or removing the
block never restarts it, never moves its URL and never disconnects its
readers. This section is the reference;
[Network faults](network-faults.md) is the guide: what a reader sees over UDP
and TCP, outages compared with `flaky`, and what copies cost.

```yaml
streams:
  - name: main
    sensor: cam
    network:
      loss: 2            # % of RTP packets dropped, 0-100
      loss_burst: 3      # mean length of a run of lost packets; 1 = independent losses
      delay_ms: 80       # added one-way delay, up to 10000
      jitter_ms: 30      # random spread on the delay, up to delay_ms
      reorder: 1         # % of packets sent late, held behind reorder_gap packets
      reorder_gap: 3
      duplicate: 0.5     # % of packets sent twice
      rate: 2M           # bandwidth cap in bit/s, as video.bitrate is written
      queue_ms: 300      # queue behind the cap, up to 10000
      outage: {mode: stall, interval: 60, duration: 5}   # stall | reset
      seed: 42           # same seed, same faults for the same packets
      path: gate/faulty  # where the copy is served on the capture port
```

- Every field is optional, and a value out of range is refused with
  `422 validation_failed`. `network: {}` serves a copy with no fault yet, so
  faults can be turned on later without a new URL.
- The copy is served at the stream's own path on the capture port, for example
  `rtsp://host:8600/gate/main` beside `rtsp://host:8554/gate/main`. An exact
  stream, already on that port, has its copy at `<path>-net`. `path` sets
  another; a path already served there is refused.
- A copy is read with the camera's credentials, as the stream is. A copy of
  a MediaMTX stream reads it with them too, so a new camera `port` or `auth`
  reconnects the copy's readers, as new credentials do for the stream's; a
  plan lists it as an `update`.
- `PATCH /cameras/{id}` with new fault values applies them to the copy's
  connected readers, without reconnecting them.
- `outage: stall` keeps every connection open and sends nothing, RTSP replies
  included; `reset` resets every connection, new ones included. Each outage
  lasts `duration` seconds, after `interval` seconds of healthy link.
- RTCP takes the delay but is never lost, reordered or capped.
- A version 1 file that sets `network` is refused: migrate it with
  `vcam config migrate`.

`GET /urls` lists each copy as a row of its own, `{"camera", "stream", "kind":
"network", "url"}`, after the stream's row; `vcam list` shows them in a
"Network copies" table. The stream's `state` carries the copy's observed state
in `network` (see [Resources](#resources)).

## New readers turned away

Capability `reader-faults`. For a while, a camera takes no new reader, and those connected play on:

- **`refuse`**: `503 Service Unavailable`, as from a camera at its limit of connections. Only the engine's own RTSP
  server can: it acts on a stream's [faulted copy](#network-faults), or on an exact stream without one. For a camera
  that has neither, the answer is `409 no_network_copy`.
- **`fail-auth`**: `401 Unauthorized`, whatever the credentials, on every URL of the stream.

```http
POST /api/v2/cameras/gate/actions
{"action": "fail-auth", "for": 30, "stream": "main"}
```

`for` is in seconds, 1 to 604,800, and required. Without `stream`, the action is on every stream of the camera that can
do it. It ends by itself, or with `{"action": "accept"}`. The operation succeeds once new readers are turned away; one
that fails changes nothing. The configuration does not change. The action outlasts a restart of the camera or of its
servers, not of the engine's process, and ends when the stream is removed, disabled, or gets another path or port.
`refusing` in a stream's state, and in its `network`, is `refuse`, `fail-auth` or `null`.

In `vcam`: `vcam camera refuse gate --for 30s`, `vcam camera fail-auth gate --for 5m --stream main` and
`vcam camera accept gate`. A [scenario](scenarios.md#new-readers-turned-away) has both as actions of its steps, which
end apart from these.

## Reader measures

Capability `reader-metrics`. For each reader, a stream's state says what was
sent to it and what it reports it received: in the stream's own state, and in
its `network` for a faulted copy. Exact streams and faulted copies are served
by the engine itself, on its own RTSP port (`captures.port`, 8600), and the
other streams by MediaMTX, on the camera port, which tells
[a little less](#readers-of-the-camera-port). v1 `replays:` are not measured.

```json
"connections": [
  {"peer": "10.0.0.9:51234", "transport": "udp", "connected_at": 1782380471.52,
   "packets": 4890, "bytes": 5312400,
   "report": {"at": 1782380598.1, "lost": 12, "loss": 0.39, "jitter_ms": 1.84}}
],
"clients": [
  {"address": "10.0.0.9", "connected": 1, "disconnections": 2,
   "reconnections": 2, "last_disconnected_at": 1782380470.9}
]
```

`connections` has one entry per reader that plays now:

- `peer` is its address and port, and `transport` is `tcp` (RTP interleaved in
  the RTSP connection) or `udp`. The protocol is always RTSP.
- `connected_at` is when it connected. Times are in seconds since the epoch.
- `packets` and `bytes` count the RTP packets sent to it since then, headers
  included, without RTCP. On a faulted copy, that is after the faults: a lost
  packet is not counted, a duplicated one counts twice. Over UDP, sent does not
  mean received.
- `report` is the reader's last RTCP receiver report: packets `lost` since it
  started, `loss` in % since its report before, and `jitter_ms`. With several
  tracks, `lost` is their sum and the other two are the worst track's. `report`
  is `null` when the reader has sent none, which means unknown and not zero:
  ffmpeg sends none over TCP, for one.

`clients` counts by address, since a reader comes back on a new port: how many
connections play now, how often one ended, and how many `reconnections` made up
for one that ended. Two readers side by side on one host are not a
reconnection, and readers behind one NAT count as one client. A client that
vanishes without closing its connection, as when it loses power or its network,
counts as disconnected after about a minute; if it is back sooner, both
connections show until then, and its return is counted when the old one ends.
The engine's own reads, for [thumbnails and previews](#thumbnails-and-previews)
and for the [stream measures](#stream-measures), are left out of `readers`,
`connections` and `clients`.

Stopping a camera with an action keeps its counts, and its state still shows
them. The server behind the port keeps them, by path, for the last 1000
clients. They start again when that server does: with the engine, after a
change of the `captures` settings, or when a configuration change is applied
while the port has nothing to serve (its last stream stopped, disabled or
removed). A stream moved to another path starts from zero.

The values are refreshed about once a second, and a reader over UDP can have
its report taken up to half a second after it came.

### Readers of the camera port

The engine asks MediaMTX for its readers once a second. The fields are the same,
with these differences:

- A stream's `readers` is `null` until MediaMTX has answered once.
- `packets` leaves out those MediaMTX dropped because the reader was too slow:
  they are in `slow_drops`. `bytes` is MediaMTX's own count.
- `report` has `lost`; `loss` and `jitter_ms` are always `null`, since MediaMTX
  does not pass them on. `at` is when the engine saw the report, to the second.
  `report` is `null` while the reader has sent none. MediaMTX says that RTCP
  came, not what it held, so the engine takes a reader's first packet as its
  greeting and shows a report from the second on.
- A connection shorter than a second can be missed, and the time of a
  disconnection is known to the second.
- MediaMTX ends the connection of a client that vanished after about 15 seconds
  over TCP and a minute over UDP. If the client is back before, both connections
  show until then, and its return is not counted.
- The counts are kept by the engine, for the last 1000 clients of each port,
  and start again with it only. When MediaMTX restarts, every reader counts as
  disconnected.

## Stream measures

Capability `stream-metrics`. A stream's state says in `metrics` what the stream
really sends. The engine reads every running stream back on its own machine, as
a client would, so the measures are the same for every [media
path](#media-paths). v1 `replays:` and faulted copies are not measured: a copy
is its stream with the faults that each reader's `connections` entry counts.

```json
"metrics": {
  "since": 1782380471.52,
  "codec": "H264", "profile": "High", "width": 1280, "height": 720,
  "fps": 29.98, "bitrate": 2753730,
  "frames": 18210, "keyframes": 607, "keyframe_interval": 1.0,
  "missing_packets": 0, "timestamp_jumps": {"back": 0, "ahead": 0}
}
```

- `codec`, `profile`, `width` and `height` are what the stream declares when it
  is opened. A size or profile it does not declare is `null`.
- `fps` and `bitrate` (bits per second, the video's payload without RTP
  headers) are those of the last 5 seconds, so `fps` can be off by 0.2. With
  long keyframe intervals the bitrate moves with each keyframe. What was asked
  for is in the stream's definition (`video.fps`, `video.bitrate`). They show
  what was sent, ffmpeg's habits included: FFmpeg 8.0 sends a file 5 % too fast
  for its first ten seconds, and a transcode can send a few frames early where
  its file loops.
- `frames` and `keyframes` count since `since`, when the stream was first read.
  `keyframe_interval` is the time between the last two keyframes, in seconds.
- `missing_packets` counts the holes in the RTP sequence numbers, of up to 3000
  packets each; after a longer one, the sender is taken to number again. An
  exact stream keeps the holes of its capture. On another stream, they can also
  mean that this machine is too slow to read it back.
- `timestamp_jumps` counts the RTP timestamps that went `back`, or `ahead` of
  the time that passed, by more than a second and more than 16 frames. B-frames
  are sent out of order by less than that, and are not jumps.

`fps` and `bitrate` are `null` while the engine is not reading the stream, as
when it is stopped or restarting: unknown, which is not `0`, a stream that is
open and sends nothing. The counts go on when the stream is back, and start
again with the engine, or when the stream is removed, disabled or moved to
another path. `metrics` is `null` until the stream was read once.

Only the first video track is measured. `keyframes` and `keyframe_interval` are
`null` for codecs other than H.264 and H.265.

The measures are refreshed once a second. For 50 streams of 2.7 Mbit/s on an
Apple silicon Mac, they take about 5 % of a core in the engine, and 17 % in
MediaMTX. An exact stream is read from the capture port instead, where it takes
as much as any reader does: 45 % of a core for 50 of them, within that port's
[budget](network-faults.md#cost). Turn the measures off on a machine at its
limit; `metrics` is then always `null`. Like the other `control` settings, this takes effect at the next
`vcam run`:

```yaml
control:
  stream_metrics: false
```

## Samples over time

Capability `metric-samples`. Once a second, the engine keeps a sample of every
stream and of each of its readers, for the last hour, in memory. They are lost
when the engine stops.

`GET /cameras/{id}/streams/{stream}/samples` returns them, one list per
measure, all of the same length:

```json
{
  "camera": "gate", "stream": "main", "more": false,
  "samples": {
    "time": [1782380471.5, 1782380472.5],
    "status": ["running", "running"], "restarts": [0, 0], "readers": [1, 1],
    "fps": [29.98, 30.01], "bitrate": [2753730, 2748112],
    "counted_since": [1782379864.1, 1782379864.1],
    "frames": [18210, 18240], "keyframes": [607, 608],
    "keyframe_interval": [1.0, 1.0],
    "missing_packets": [0, 0], "jumps_back": [0, 0], "jumps_ahead": [0, 0]
  },
  "connections": [
    {"peer": "10.0.0.9:51234", "transport": "udp",
     "connected_at": 1782380470.52, "network": false,
     "samples": {
       "time": [1782380471.5, 1782380472.5],
       "packets": [230, 491], "bytes": [312400, 660120], "dropped": [0, 0],
       "lost": [null, 0], "loss": [null, null], "jitter_ms": [null, null]
     }}
  ]
}
```

- The values are those of the stream's state at that time: its `status`,
  `restarts` and `readers`, its [stream measures](#stream-measures)
  (`jumps_back` and `jumps_ahead` are the `timestamp_jumps`), and its [reader
  measures](#reader-measures). `null` is unknown, as there. The counts are
  totals: subtract two samples to know what happened in between, as long as
  `counted_since` is the same. It changes when the counts of the stream start
  again, as after it was disabled. `restarts` starts again on its own, when a
  change of the configuration or a restart of the engine's streams replaces the
  stream: a lower value than before says so.
- `connections` has every connection of the hour, those that ended included:
  its last sample is when it was last seen. One that came and left between two
  samples is not there; `clients` in the stream's state counts it. `network` tells the readers of the
  stream's [faulted copy](#network-faults) from its own.
- `dropped` counts the packets the server did not send to that reader: on a
  copy, those its faults took and those a slow reader missed; on the camera
  port, the latter. It is `null` for a reader of an exact stream.
- `lost`, `loss` and `jitter_ms` are those of the reader's last report, and
  stay the same until the next one.
- `since`, in seconds since the epoch, returns only what came after it. Pass
  the last `time` you have to get the rest.
- `more` is `true` when the answer stops before the last sample, because of its
  many readers: it holds at most 50,000 of their samples, about 13 readers for
  an hour. Ask again with `since` for what follows.

To follow the samples as they are taken, ask for them on the event stream with
`GET /events?samples=true`. Each second brings one [`sample`
event](#events) per stream, with the same names and a single value for each:

```json
{"time": 1782380472.5, "camera": "gate", "stream": "main",
 "status": "running", "restarts": 0, "readers": 1,
 "fps": 30.01, "bitrate": 2748112, "counted_since": 1782379864.1,
 "frames": 18240, "keyframes": 608, "keyframe_interval": 1.0,
 "missing_packets": 0, "jumps_back": 0, "jumps_ahead": 0,
 "connections": [
   {"peer": "10.0.0.9:51234", "transport": "udp",
    "connected_at": 1782380470.52, "network": false, "time": 1782380472.5,
    "packets": 491, "bytes": 660120, "dropped": 0,
    "lost": 0, "loss": null, "jitter_ms": null}
 ]}
```

These events have no ID and are not kept with the
others: after a reconnection, resume the events with `Last-Event-ID`, and the
samples with `since`. The stream starts with the ID to resume from.

The samples are taken about a second apart, on the clock of the engine's host:
use `time` rather than a count. While the engine runs, `time` never goes back: when that clock is set
back, the samples are stamped a millisecond apart until it caught up. A camera or a stream that is removed is
forgotten with its samples; one that is stopped or disabled goes on, with its
status. An hour takes 0.4 MB per stream and 0.2 MB per reader. Once a
minute, the engine keeps the readers' samples to 56 MB, about 270 readers at
once, and to 2000 connections: it forgets first the connections that ended
first, then, for the size, keeps less than an hour of those that are left. A
reader that is connected is never forgotten.

## Control API v2

Paths are relative to `/api/v2`. Authentication, `ETag` / `If-Match` revisions
(`428` when missing, `412` when stale), `Idempotency-Key`, `202` operations,
the error envelope and authenticated SSE work as in
[v1](control-api.md#rest-contract). `/api/v1` keeps working next to v2;
[Changes from v1](#changes-from-v1) lists what differs.

**Discovery.** An engine that serves v2 also reports `api_versions: [1, 2]` in
`GET /api/v1/status`. Clients read it there instead of probing `/api/v2`; an
engine without the field serves v1 only.

| Endpoint | Use |
| --- | --- |
| `GET /status` | As v1, with `api_version: 2`, `api_versions` and `capabilities` |
| `GET /health`, `GET /ready`, `GET /schema/config` | As v1; the schema describes v2 documents |
| `POST /engine/actions` | As v1 |
| `GET /cameras`, `GET /cameras/{id}` | Definitions with observed state |
| `POST /cameras`, `PUT /cameras/{id}`, `PATCH /cameras/{id}`, `DELETE /cameras/{id}` | Create, replace, merge-patch (RFC 7396; arrays replace whole, except [stored sources](#relay)) or remove a camera. Removing a camera also removes it from its scene |
| `POST /cameras/{id}/actions` | `{"action":"start"\|"stop"\|"restart"}`, transient; `refuse`, `fail-auth` and `accept` act on its [new readers](#new-readers-turned-away) |
| `GET /cameras/{id}/streams/{stream}/thumbnail`, `GET /cameras/{id}/streams/{stream}/preview` | A picture and a short clip of what a stream publishes now (capability `camera-previews`; see [Thumbnails and previews](#thumbnails-and-previews)) |
| `GET /scenes`, `GET /scenes/{id}` | Membership and clock state |
| `PUT /scenes/{id}`, `DELETE /scenes/{id}` | Create or replace membership; dissolve a scene |
| `POST /scenes/{id}/actions` | Start, stop or restart every member together (capability `scene-actions`) |
| `POST /scenarios/check` | What a scenario would do on the cameras, and why it could not run; changes nothing (capability `scenarios`) |
| `GET`, `POST /runs`, `GET /runs/{id}`, `POST /runs/{id}/stop` | Run a scenario, follow it and stop it (capability `scenario-runs`) |
| `GET /runs/{id}/record`, `GET /runs/{id}/samples`, `POST /runs/{id}/notes`, `DELETE /runs/{id}` | What is kept of a run, notes on it, and its deletion (capability `run-records`) |
| `GET /replays`, `GET /replays/{id}` | Read-only; change replays with a configuration plan |
| `GET /urls` | `[{camera, stream, kind, url}]` and `[{replay, kind, url}]`, without credentials; `kind` is `camera`, `network` for a stream's [faulted copy](#network-faults), or `replay` |
| `GET /config`, `POST /config/plan`, `/config/reload`, `/config/apply` | As v1, with v2 documents |
| `GET /operations/{id}`, `/logs`, `/events` | As v1 |
| `POST /diagnostics/doctor`, `/diagnostics/probe` | Probe accepts `{"source":…}` or `{"camera":id,"sensor":id}`; the doctor tests the encoders again (capability `encoders`) |
| `GET /assets`, `POST /assets/probe` | Files under configured media roots (capability `assets`; see [Assets](#assets)) |
| `GET /assets/thumbnail`, `GET /assets/preview` | A picture and a short clip of one media file (capability `input-previews`; see [Thumbnails and previews](#thumbnails-and-previews)) |
| `PUT /assets/roots` | Replace the media roots (capability `asset-roots`; see [Assets](#assets)) |
| `GET /ingest`, `POST /ingest/manifest` | The simulator ingest, the feeds publishing to it, and the cameras a simulator manifest describes (capability `ingest-feeds`; see [Simulator ingest](#simulator-ingest)) |
| `PUT /ingest`, `DELETE /ingest` | Turn the ingest on, change it, or turn it off (capability `ingest-feeds`) |
| `GET /ingest/thumbnail`, `GET /ingest/preview` | A picture and a short clip of one feed (capability `input-previews`) |
| `GET /inputs`, `GET /inputs/{id}` | Saved inputs, each with its `kind` and `in_use_by` (capabilities `network-inputs` and `file-inputs`; see [Saved inputs](#saved-inputs)) |
| `POST /inputs`, `PUT /inputs/{id}`, `PATCH /inputs/{id}`, `DELETE /inputs/{id}` | Save, replace, change or remove an input (capabilities `network-inputs` and `file-inputs`) |
| `GET /inputs/{id}/thumbnail`, `GET /inputs/{id}/preview` | A picture and a short clip of one input (capability `input-previews`) |
| `POST /inputs/scan` | ONVIF devices on the network or at an address (capability `onvif-discovery`; see [ONVIF discovery](#onvif-discovery)) |
| `POST /inputs/describe` | A device's identity, stream URLs and a draft input (capability `onvif-discovery`) |
| `GET /encoders` | The encoders the engine's ffmpeg can use, and what `encoder: auto` picks (capability `encoders`; see [Encoders](#encoders)) |
| `GET /devices`, `POST /devices/probe` | The cameras of the engine's host, and the formats one offers (capability `device-cameras`; see [Device cameras](device-cameras.md#control-api-v2)) |
| `PUT /devices` | Turn devices on or off (capability `device-cameras`) |

### Compatibility

`/api/v2` and the `version: 2` file format are stable from 0.8.0. Within v2,
releases only **add**:

- endpoints, query flags, and optional request and file fields whose default
  keeps today's behaviour;
- response fields, event types, and values of `status`, `effect`, `kind` and
  other enumerations;
- error codes, admission reason codes and capabilities.

Removing or renaming a field, changing its type, meaning or default, or making
an optional field required needs a new API version, served next to v2 so that
clients can move at their own pace.

Clients stay compatible by following four rules:

1. **Ignore what you do not know:** unknown response fields and event types;
   treat an unknown `status` as `unknown`, and an unknown error code by its HTTP
   status.
2. **Check `capabilities`** in `GET /status` before offering a feature, instead
   of probing for `404`.
3. **Edit with `PATCH`**, or `PUT` a representation read from `GET` and changed
   in place. `PUT` replaces the whole camera: a client that rebuilds a camera
   from its own model drops the fields that model does not know, including
   fields added by a later release.
4. **Send back what you read** as described in
   [Writing back what you read](#impact-and-confirmation): read-only fields are
   ignored, so a round trip never fails because of them.

One addition changes a field that older clients may rely on. With `file-inputs`,
an entry of `GET /inputs` that is a file or a capture has `"url": null`. A
client written before `file-inputs` that requires a string `url` skips these
entries: it shows the network cameras it knows, and nothing breaks.

### Changes from v1

Everything not listed here behaves as in v1.

| v1 | v2 |
| --- | --- |
| Cameras addressed as `/cameras/{port}/{name}` | `/cameras/{id}` |
| `/sync-groups`, `/sync-groups/{name}` | `/scenes`, `/scenes/{id}`, writable |
| Path-style actions `/cameras/{port}/{name}/{action}`, `/engine/{action}` | Only the `/actions` form |
| Disruptive camera changes refused with `409 full_apply_required`; the client re-plans through `/config/plan` and `/config/apply` | `409 disruption_required` with the plan in `error.details.plan`; repeat the request with the `allow_disruption=true` query flag |
| Camera changes have no dry run | `dry_run=true` query flag |
| `allow_disruption` in the body of `/config/apply` and `/engine/actions`, `409 disruption_not_acknowledged` without it | Unchanged; the query flag applies only to camera and scene changes |
| `409 group_action_required` | None: a camera action on a scene member acts on that camera alone |
| `422 invalid_config`, `422 invalid_camera` | `422 validation_failed`, with `details.errors` |
| `404 sync_group_not_found` | `404 scene_not_found` |
| `422 media_preflight_failed`, one generic message | `422 admission_failed`, with per-source reason codes |
| Capabilities `camera-crud`, `camera-actions` | `cameras` |

### Assets

Assets are the media files a client can pick as a source without typing a
path (capability `assets`). They live under media roots, a list of
directories in the `control` section:

```yaml
control:
  enabled: true
  media_roots: [media, /srv/vcam/clips]   # relative roots resolve next to the config file
```

A root is named by its entry exactly as written (`media`, `/srv/vcam/clips`).
Roots take effect on the next request, without restarting anything. With no
roots, `GET /assets` returns an empty list.

- `GET /assets` lists the roots:
  `{"roots": [{"root": "media", "available": true, "readable": true}]}`.
  `available` is false when the directory is missing. `readable` is false
  when the engine cannot read the root folder itself: it is missing, its
  permissions or those of a folder above it refuse it, or macOS refuses it
  since a listing or probe under it was refused (see
  [Media roots in protected folders on macOS](#media-roots-in-protected-folders-on-macos)).
  A refused folder or file deeper down leaves the root `readable` and shows
  only as `403 asset_access_denied`. The engine never reads a root to fill
  `readable`.
- `PUT /assets/roots` with `{"roots": ["media", "/srv/vcam/clips"]}` replaces
  the list (capability `asset-roots`). It is a configuration change like a
  camera write: it takes `If-Match` and `dry_run`, answers with a plan or an
  operation, and restarts nothing.
  - Roots are checked as in the file. An invalid list is refused with
    `422 validation_failed`: an empty or repeated root, a backslash, more
    than 64 roots, or a root longer than 1024 characters.
  - A root that does not exist yet is accepted and listed with
    `available: false`.
  - Removing a root changes what is listed, not what plays: a source is a
    path, so cameras that use files under it keep playing.
  - It needs a `version: 2` file, like every v2 write.
- `GET /assets?root=media&path=day1` lists one directory, without recursing:
  `{"root", "path", "entries": [...], "truncated"}`. `path` defaults to the
  root itself. Entries are sorted by name, at most 1000 per directory.
- `GET /assets?root=media&path=site-a&depth=all` also lists what is under
  that directory's subdirectories, in one answer (capability `asset-depth`).
  `depth` is the number of levels below `path` to list as well: `0` (the
  default) is the directory alone, `1` adds the contents of its
  subdirectories, and `all` lists the whole tree. Any other value, or a
  `depth` without `root`, is `422 invalid_request`.
  - Entries have the same fields as above, with `path` relative to the root,
    so `site-a/north/dawn.mov` says which subdirectory a file is in. Every
    directory is an entry, also one whose contents are below the depth asked.
  - The tree is listed breadth first: the directory's entries sorted by name,
    then those of each subdirectory in that order, then the next level. At
    most 1000 entries in all: past that, `truncated` is true and the levels
    nearest `path` are the ones kept. A listing also stops, with `truncated`,
    after reading 50,000 names in subdirectories, so folders full of other
    files cannot make one request read a whole disk.
  - The rules of a one-directory listing hold at every level: hidden entries
    and links that resolve outside the root are left out. A link to a
    directory inside the root is listed, but what is under it is listed only
    where that directory is, not again under the link, so links cannot make
    the listing loop. Listing the link's own path shows its contents.
  - A subdirectory the engine may not read is listed, with nothing under it;
    listing it alone answers `403 asset_access_denied`.
  - A directory: `{"name", "kind": "directory", "path"}`.
  - A media file: `{"name", "kind", "path", "size", "modified", "source"}`,
    where `kind` is `video` (`.mp4`, `.m4v`, `.mov`, `.mkv`, `.ts`, `.mts`,
    `.avi`, `.webm`, `.h264`, `.264`) or `capture` (`.pcap`, `.pcapng`),
    `modified` is RFC 3339 UTC and `source` is the value to put in a sensor,
    stream or replay `source`: the root as written joined with `path`.
  - Other files and hidden entries (names starting with `.`) are left out.
- `POST /assets/probe` with `{"root": "media", "path": "day1/gate.mp4"}`
  describes one video file or capture: `{"root", "path", "source", "kind",
  "media", "scene"}`. For a video file:
  - `media`: `codec`, `width`, `height`, `fps`, `duration`, `bitrate`,
    `pix_fmt`, `has_audio`, as `/diagnostics/probe` reports them.
  - `scene`: whether the file can play on a clock (a camera clock or a scene),
    by the same admission rules: `{"eligible": true, "fps", "frame_count"}` or
    `{"eligible": false, "code", "reason"}` with an admission reason code, or
    `null` when the engine has no synchronized playback (PyAV) installed.
    Scene members must also agree with each other on `fps` and `frame_count`.
- For a capture (`kind: "capture"`):
  - `media`: `duration`, `loop_period` (the loop length a scene compares),
    `frame_interval` (seconds per video frame, or `null`), `packets`,
    `handshake` (whether the capture holds the RTSP session setup) and
    `tracks: [{media, encoding, clock_rate, packets}]`.
  - `scene`: `{"eligible": true, "loop_period", "keyframes"}`, where
    `keyframes` counts the access points late readers can join at (with
    none, they join at the next loop), or `{"eligible": false, "code":
    "loop_too_short", "reason"}` for a capture with fewer than two packets.
    Scene members must also agree with each other on the loop length.
- `GET /assets/thumbnail?root=media&path=day1/gate.mp4` and
  `GET /assets/preview?root=…&path=…` answer with a picture and a short clip
  of one video file or capture (capability `input-previews`). `root` and
  `path` follow the rules of the probe and fail with the same errors;
  [Thumbnails and previews](#thumbnails-and-previews) describes the answer.

`path` is relative to the root, uses `/` and must not contain `..`, empty or
hidden segments. A path that resolves outside its root, including through a
symbolic link, is reported as not found, and listings leave such links out.

A folder or a file the system does not let the engine read, by its
permissions or by macOS privacy, is refused with `403 asset_access_denied`
on listing, probing, thumbnails and previews, not reported as missing. The
message points to the permissions and to where macOS gives access back, and
names no path.

#### Media roots in protected folders on macOS

macOS asks before a process reads the Documents, Desktop or Downloads folder
(Files and Folders privacy). The engine reads a media root only when it lists
or probes it, so the question comes on the first `GET /assets?root=…` under
such a folder, not when the root is set. Checked on macOS 26.6, from the TCC
log (`log show`, process `tccd`):

- **Who is asked about** is the app responsible for the engine's process
  tree, and an answer is kept for that app:
  - Started from a terminal, the engine has the terminal's access (Terminal,
    iTerm, or the app that runs the shell). A folder the terminal was already
    allowed or refused is not asked about again.
  - Started by `launchd`, the engine is its own responsible process: the
    question names the program the job starts (`python3.14` for
    [`vcam service install`](service.md), or `uv` for a job that runs
    `uv run vcam …`), and an answer applies to everything that program runs.
  - Started by an app (signed, even ad hoc), the question names the app, as
    long as the app's own executable starts the engine as a child. An app
    whose executable is a script that `exec`s the engine is not the
    responsible process: the question names the program the script became.
    An app declares `NSDocumentsFolderUsageDescription`,
    `NSDesktopFolderUsageDescription` and `NSDownloadsFolderUsageDescription`
    to explain the question.
- **A listing waits for the answer.** The request does not return until
  the question is answered, with no time limit (5 to 7 s with a user at the
  Mac). Each protected folder is asked about separately, and macOS shows one
  question at a time for the whole Mac, so a listing can also wait behind
  another app's open question (49 s in one run). Other requests are served
  meanwhile. Once allowed, the root lists as anywhere else.
- **A refused folder** (Don't Allow, or access turned off in System Settings)
  answers at once, in under 30 ms, with no question, on that run and the
  next ones. Listing or probing under it fails with
  `403 asset_access_denied`, whose message says that access is given back in
  System Settings, Privacy & Security, Files and Folders. From then on
  `GET /assets` lists the root with `available: true` (the folder exists)
  and `readable: false`. The engine learns of a refusal only by reading the
  folder, since reading it earlier would ask the question: a protected root
  not read yet lists as `readable: true`. `GET /assets` reads a root refused
  before again, which asks nothing, so the root is `readable: true` as soon
  as access is given back.
- **External volumes:** a disk image attached under `/Volumes` was listed in
  every case without a question. A USB drive or a network volume was not
  checked; macOS can ask about those as well (Removable Volumes, Network
  Volumes).

### Simulator ingest

Capability `ingest-feeds`. The [ingest](configuration.md#live-sources-and-simulator-ingest)
is a separate RTSP listener the simulator publishes its cameras to, each at
`sim/<camera-id>`. A **feed** is one of those paths. A camera plays a feed
by naming it as a sensor `source`, like any live URL.

- `GET /ingest` describes the ingest and its feeds:

  ```json
  {
    "enabled": true,
    "host": "127.0.0.1",
    "rtsp_port": 8654,
    "publish_url": "rtsp://sim@127.0.0.1:8654/sim/<camera-id>",
    "password_set": false,
    "feeds": [
      {
        "id": "anpr-front",
        "path": "sim/anpr-front",
        "source": "rtsp://127.0.0.1:8654/sim/anpr-front",
        "ready": true,
        "tracks": ["H264"],
        "in_use_by": [{"camera": "anpr-front", "sensor": "cam"}]
      }
    ]
  }
  ```

  - Without an `ingest` section the answer is `{"enabled": false, "feeds": []}`.
  - `publish_url` is where the simulator publishes, as user `sim`. The
    password is never returned; `password_set` says whether there is one.
    An ingest that listens on every interface (`host: 0.0.0.0`) has no
    address of its own: pass `?host=` with the address the simulator reaches
    the engine at, as for `GET /urls`.
  - `feeds` lists the paths that publish now, read from the ingest server
    about once a second, and the feeds a camera reads even while they do
    not publish (`ready: false`). A feed nobody reads leaves the list when
    its publisher stops.
  - `source` is the value to put in a sensor. It is the address the engine
    itself reads the feed at, without credentials.
  - `tracks` names the codecs the publisher announced. Resolution and frame
    rate come from `POST /diagnostics/probe` with the `source`.
  - `in_use_by` lists the sensors whose source is this feed.
- `POST /ingest/manifest` takes the content of the simulator's
  `sim-streams.json` (schema `eais-sim-streams/1`) and answers
  `{"cameras": [...]}`: one version 2 camera for each camera of the
  manifest, with one sensor `cam`, one stream `main`, and the manifest's
  resolution, frame rate and codec as the stream's `video` settings.
  - It creates nothing. Send the cameras to keep to `POST /cameras`.
  - A manifest camera that publishes to `sim/<id>` on this engine's ingest
    port gets the feed's `source`, whatever host the manifest names: the
    simulator's address for the engine is not the one the engine reads at.
    Other URLs are kept as written.
  - The manifest is checked as `vcam import-sim` checks it, and camera IDs
    must be valid and unique. Errors are `422 validation_failed` with paths
    into the manifest (`cameras.0.width`). At most 256 cameras.
- `PUT /ingest` with any of `{"host", "rtsp_port", "password"}` turns the
  ingest on or changes it. A field left out keeps its value (or its default
  when the ingest was off), so `{}` turns the ingest on with its defaults,
  and a client that never reads the password can change the port. It is a
  configuration change: it takes `If-Match` and `dry_run`. **Adding,
  changing or removing the ingest restarts the engine**, so the plan is
  disruptive and the write needs `allow_disruption=true`
  ([Impact and confirmation](#impact-and-confirmation)).
- `DELETE /ingest` turns the ingest off, with the same plan. Cameras that
  read its feeds stay configured and wait for their source.
- A feed that does not publish can be used: the stream is
  `waiting-for-source` (its camera shows `starting`) and connects when the
  simulator starts.
- `GET /ingest/thumbnail?feed=<id>` and `GET /ingest/preview?feed=<id>`
  answer with a picture and a short clip of one feed of the list
  (capability `input-previews`; see
  [Thumbnails and previews](#thumbnails-and-previews)). A feed that is not
  in the list is `404 feed_not_found`; one that does not publish is
  `502 preview_failed`.

### Saved inputs

Capabilities `network-inputs` and `file-inputs`. A saved [input](#input) is
something a camera can play that the engine knows by name: a network
camera, a video file or a capture. A camera relays a network camera by
naming the input, so its address and password are written once and changed
in one place. A camera plays a file or a capture by its path, as it always
did; saving the file as an input gives it a name, in the same list.

- `GET /inputs` answers `{"inputs": [...], "revision"}`, and
  `GET /inputs/{id}` answers `{"input": {...}, "revision"}`. A network
  camera, then a video file:

  ```json
  {
    "id": "yard-cam",
    "name": "Yard",
    "kind": "network",
    "url": "rtsp://192.0.2.20/stream1",
    "path": null,
    "auth": {"username": "operator"},
    "renditions": [{"name": "sub", "url": "rtsp://192.0.2.20/stream2"}],
    "onvif": null,
    "in_use_by": [{"camera": "yard", "sensor": "cam"}]
  }
  ```

  ```json
  {
    "id": "gate-clip",
    "name": "Gate, morning",
    "kind": "file",
    "url": null,
    "path": "media/gate.mp4",
    "auth": null,
    "renditions": [],
    "onvif": null,
    "in_use_by": [{"camera": "gate", "sensor": "cam"}],
    "available": true,
    "size": 48211457,
    "modified": "2026-11-30T08:15:02Z"
  }
  ```

  - `kind` is `network` for an input with a `url`. For an input with a
    `path` it is `capture` (`.pcap`, `.pcapng`) or `file` (a video file),
    from the extension, as for a sensor. It is read-only. An engine without
    `file-inputs` has no `kind` and no `path`: its inputs are network
    cameras.
  - `auth` gives the username and never the password.
  - `in_use_by` is read-only. For a network camera it lists the sensors
    that read the input or one of its renditions. For a file or a capture
    it lists the sensors that play that file: a sensor, or a stream with a
    pre-encoded rendition, whose `source` is the file the input's `path`
    names, whether each is written as a relative or an absolute path.
  - A file or a capture also has `available` (the file is there now),
    `size` in bytes and `modified` (RFC 3339 UTC). They are read-only, and
    `size` and `modified` are `null` while the file is missing. A network
    camera has none of the three.
- **Reference.** A sensor reads an input with `source: input://<id>`, and a
  stream reads one of its renditions with `source: input://<id>/<name>`,
  the [upstream rendition](#relay) of the model. A sensor names the input
  itself and a stream names a rendition, not the reverse. A reference to an
  input or a rendition that does not exist is refused with
  `422 validation_failed` and the code `input_not_found`.
- **In responses**, the sensor keeps the reference as its `source`. Its
  `kind` is `rtsp` or `udp`, from the input's URL, its `credentials` tells
  whether the input has `auth`, and the read-only field `input` gives the
  input's ID. Sensors that read no input have no `input` field.
- **Files and captures** (capability `file-inputs`). A sensor plays a file
  input by its path, `source: media/gate.mp4`: nothing changes in how a
  sensor is written, read or played, and a camera needs no input to play a
  file. An `input://` reference that names a file input is refused with
  `422 validation_failed` and the code `input_is_file`; the message gives
  the path to write instead.
- **What the engine reads** is the input's URL with its username and
  password, percent-encoded, so a password may hold any printable
  character. Logs and states show the URL without them.
- **Writes** are configuration changes: `POST /inputs` with the fields of an
  [input](#input), `PUT /inputs/{id}` to replace one, `PATCH /inputs/{id}`
  with the fields to change, and `DELETE /inputs/{id}`. They take
  `If-Match`, `dry_run`, `allow_disruption` and `Idempotency-Key` like
  camera writes, and need a `version: 2` file.
  - `POST /inputs` with `{"id", "path"}`, and `name` if any, saves a video
    file or a capture. The file need not be there yet: the input is saved
    and listed with `available: false`. The path must have a video or
    capture extension, and no other input may name the same file
    (`422 validation_failed`, with the code `duplicate_path` when the two
    paths are written differently).
  - Saving, renaming, moving (a new `path`) or removing a file input
    restarts nothing: cameras name the path, not the input. A camera that
    plays the old path keeps playing it.
  - An input keeps its kind. A write that gives a `url` to a file input,
    or a `path` to a network camera, is refused with
    `422 validation_failed` (code `immutable`); save another input.
  - An `auth` without `password` keeps the stored one, as for
    [camera credentials](#addressing). `"auth": null` removes it.
  - A change of `url`, `auth` or a rendition restarts the cameras that read
    the input. They are not the resource being edited, so the plan is
    disruptive, lists them with the reason `input <id> changes`, and the
    write needs `allow_disruption=true`
    ([Impact and confirmation](#impact-and-confirmation)). A change of
    `name` or `onvif` restarts nothing, and neither does saving an input.
  - Removing an input that a camera reads, or a file input whose path a
    sensor plays, is refused with `409 input_in_use`; `details` holds
    `cameras` and `in_use_by`.
    Removing a rendition that a stream reads leaves that stream with an
    unknown reference, so it is refused with `422 validation_failed`
    (`input_not_found`).
- `POST /diagnostics/probe` accepts an `input://` source and probes it with
  the stored password; an unknown one is `404 input_not_found`, and one
  that names a file input is `422 input_is_file` (probe the path).
- An `input` event, `{id, change}` with `added`, `changed` or `removed`,
  follows each change to a saved input.
- A typed `rtsp://` or `udp://` source keeps working as before. Saving an
  input is optional, and nothing converts a typed URL into one.

### Thumbnails and previews

Capabilities `input-previews` and `camera-previews`. The engine makes one
picture and one short clip of anything it can read, for a client that cannot
play RTSP or decode the file itself. Eight `GET` endpoints, in four pairs:

| Endpoint | What it shows |
| --- | --- |
| `GET /inputs/{id}/thumbnail`, `GET /inputs/{id}/preview` | A [saved input](#saved-inputs) of any kind. A network camera is read with its stored credentials |
| `GET /assets/thumbnail?root=&path=`, `GET /assets/preview?root=&path=` | A video file or a capture under a media root, named as for `POST /assets/probe` ([Assets](#assets)) |
| `GET /ingest/thumbnail?feed=`, `GET /ingest/preview?feed=` | A feed of `GET /ingest`, by its `id` ([Simulator ingest](#simulator-ingest)) |
| `GET /cameras/{id}/streams/{stream}/thumbnail`, `GET /cameras/{id}/streams/{stream}/preview` | What a camera's stream publishes now, as its readers receive it (capability `camera-previews`; see below) |

They need the bearer token, like every endpoint.

- **Thumbnail.** `200` with `Content-Type: image/jpeg`: one frame, at most
  480 pixels wide. The aspect ratio is kept, both sides are even, and a
  smaller picture is not enlarged.
- **Preview.** `200` with `Content-Type: video/mp4`: H.264 `yuv420p`,
  without audio, at most 640 pixels wide, 15 frames a second and 6 seconds.
  The index is at the start of the file (`+faststart`), so it plays while it
  downloads. The engine encodes it in software, or with a working hardware
  encoder when its FFmpeg has no software H.264 encoder
  ([Encoders](#encoders)). With neither, a preview is
  `422 preview_unsupported`; thumbnails still work.
- **A video file** is shown one tenth into its duration, and at most 5
  seconds in: the thumbnail is the frame there and the clip starts there.
  When nothing decodes that far in, the thumbnail is the first frame.
- **A live source**, a network camera or a feed, is read over TCP when it
  is RTSP. The thumbnail is the first frame that decodes, within about 10
  seconds. The clip is the next seconds of the stream, within about 20
  seconds in all.
- **A capture** is shown from its first H.264 or H.265 video track. The
  engine rebuilds the video from the RTP packets, from the last keyframe at
  or before one tenth of the capture (at most 5 seconds in), or from the
  first keyframe. A capture without such a track, or without a keyframe,
  is `422 preview_unsupported`.
- **A camera's stream** (capability `camera-previews`) is what a client of
  that stream receives: the engine reads its own published stream, over
  RTSP and TCP, on the stream's `port` (the camera's port, or the capture
  port for an exact stream) and at its path. It connects over loopback when
  the RTSP server listens on every interface, else at the server's address,
  and gives the credentials the stream's readers need (the camera's `auth`,
  else `server.auth`). The picture therefore shows the stream's own
  resolution and its effects, such as a fault, noise or a drop-out, and an
  exact stream shows the capture as it is replayed. It is read as a live
  source: the first frame that decodes, and the next seconds for the clip.
  The engine then reads the stream for those few seconds, which the stream's
  state does not count: not in `readers`, `connections` or `clients`
  ([Reader measures](#reader-measures)), nor in `late_packets`. Like any reader
  of an exact stream, it joins the shared timeline at its next keyframe and is
  paced on its own, so the timeline and the stream's other readers are
  unchanged. Only a stream whose
  `state.status` is `running` can be read; otherwise the answer is
  `409 stream_not_publishing`, with the camera's and the stream's status in
  `details` (a stopped or disabled camera, a stream that is starting,
  restarting, waiting for its source, suspended by an effect or failed).
  This is checked on every request, so a kept picture is not served once
  the stream stops.
- **`refresh=true`** makes the picture or the clip again instead of
  serving a kept one.
- **Caching.** The engine keeps the recent results in memory, in a small
  bounded cache. A file's result is kept until the file's size or
  modification time changes; a live source's, and a camera stream's, for
  30 seconds. Each answer
  has an `ETag` and `Cache-Control: private, max-age=<seconds>`: 60 for a
  file, and what is left of the 30 seconds for a live source. A request
  whose `If-None-Match` names the current `ETag` gets `304` without a
  body. Other answers of the API keep `Cache-Control: no-store`.
- **Limits.** Thumbnails and clips share the probe workers. A request
  waits up to 5 seconds for a free worker, then fails with
  `429 diagnostics_busy` and a `Retry-After` header, in seconds.
- **Errors** use the usual envelope:
  - `404 input_not_found`, `404 feed_not_found`, and for a media file the
    errors of the probe (`404 asset_root_not_found`, `404 asset_not_found`,
    `403 asset_access_denied`, `422 invalid_asset_path`,
    `422 unsupported_asset`).
  - `404 camera_not_found`, `404 stream_not_found`, and
    `409 stream_not_publishing` with `details: {camera, stream,
    camera_status, stream_status}`, for a camera's stream.
  - `422 preview_unsupported`: this engine or this source cannot give
    one, such as a video this engine's FFmpeg cannot decode. The message
    says why.
  - `502 preview_failed`: the source could not be read, or did not answer
    in time. The message is a short reason, such as
    `the source refused the credentials` or `the file is not there`. It
    never holds an address, a path or what FFmpeg printed.

### ONVIF discovery

Capability `onvif-discovery`. The engine finds ONVIF cameras on its own
network and reads their stream URLs, so a client saves a camera as an
[input](#saved-inputs) without typing them.

- `POST /inputs/scan` with `{"timeout": 3}` (1 to 10 s, default 3) sends
  a WS-Discovery probe for network video transmitters to
  `239.255.255.250:3702` and answers with the devices that replied:

  ```json
  {"devices": [{"uuid": "5f5a69c2-e0ae-504f-829b-00408cdd5ab1",
                "name": "AXIS P1375", "hardware": "P1375",
                "address": "192.0.2.10",
                "service": "http://192.0.2.10/onvif/device_service",
                "input": "north-gate", "inputs": ["north-gate"]}]}
  ```

  - `name` and `hardware` come from the device's scopes and may be `null`.
    `uuid` is the device's endpoint reference without `urn:uuid:`.
    `service` is the device service URL at the address that answered.
    `input` is the saved input that is this device, or `null`, and
    `inputs` lists every saved input that is (capability
    `onvif-host-match`; before it, only `input`, by UUID alone). A saved
    input is this device when:
    1. its `onvif.uuid` is the device's `uuid`, in any case and with or
       without `urn:uuid:`; such inputs come first, in the file's order;
    2. otherwise, the host of its `url` or of its `onvif.service` is the
       device's `address`, for a camera saved by typing its address. These
       follow in the file's order, so with several inputs on one host,
       `input` is the first. An input whose `onvif.uuid` names another
       device is not matched by host.

    When several devices of one scan answer from the same address, as the
    channels of a recorder can, a match by host cannot say which device an
    input is: it is listed in each device's `inputs`, and `input` names only
    a UUID match. With several inputs of one UUID, `input` is the first in
    the file (it was the last before `onvif-host-match`).

    Hosts are compared as written, without a DNS lookup: an IP address
    matches the same address in any notation (an IPv4-mapped IPv6 address
    included), a host name the same name in any case, and a camera saved by
    name is not matched by its IP address.
  - Answers from devices that are not ONVIF cameras, such as a Windows PC's
    own WS-Discovery service, are left out.
  - The probe is sent three times, as SOAP over UDP 1.1 repeats a multicast
    message: at once, then after a random 50 to 250 ms, then after twice
    that delay, so all within the first second. Each send carries the same
    message ID. A camera that answers more than one of them is listed once,
    by its endpoint reference, so one lost datagram does not hide it.
  - With `{"address": "192.0.2.10"}` the probe goes to that host alone, and
    is sent twice (SOAP over UDP repeats a unicast message once). When
    it does not answer, the engine tries `http://<address>/onvif/device_service`
    and lists the device without `uuid`, `name` or `hardware` if a SOAP
    service answers there. This is the way for a camera that multicast does
    not reach: across a router, or from a Docker bridge network.
  - The engine scans only on request and keeps no list. One scan runs at a
    time: another is refused with `429 scan_busy`. A probe the system
    refuses to send, as macOS does for an app without local network access,
    is `503 scan_blocked`.
- `POST /inputs/describe` reads a device:

  ```json
  {"service": "http://192.0.2.10/onvif/device_service",
   "username": "operator", "password": "gate-pass",
   "uuid": "5f5a69c2-e0ae-504f-829b-00408cdd5ab1"}
  ```

  or `{"input": "north-gate"}` for a saved input with an `onvif` service,
  read with its stored credentials. The answer:

  ```json
  {"device": {"manufacturer": "AXIS", "model": "P1375",
              "serial": "00408CDD5AB1", "firmware": "10.12"},
   "profiles": [
     {"token": "profile_1", "name": "main", "codec": "h264",
      "resolution": "1920x1080", "fps": 30, "url": "rtsp://192.0.2.10/stream1"},
     {"token": "profile_2", "name": "sub", "codec": "h264",
      "resolution": "640x360", "fps": 15, "url": "rtsp://192.0.2.10/stream2"}],
   "input": {"name": "AXIS P1375", "url": "rtsp://192.0.2.10/stream1",
             "renditions": [{"name": "sub", "url": "rtsp://192.0.2.10/stream2"}],
             "onvif": {"service": "http://192.0.2.10/onvif/device_service",
                       "uuid": "5f5a69c2-e0ae-504f-829b-00408cdd5ab1"}}}
  ```

  - `profiles` are the device's video profiles, read from its Media2
    service when it has one (H.265 profiles appear only there), from its
    Media service otherwise. URLs carry no user info.
  - `input` is a draft for `POST /inputs`: the profile with the largest
    picture as `url`, the others with distinct RTSP URLs as renditions
    named after their profiles. A client adds an `id` and the `auth` it
    just used. It is `null` when no profile has an `rtsp://` URL. Described
    by `input`, the draft carries that input's `id`: send it as a `PATCH`
    to refresh the input and keep its stored password.
  - Credentials are sent as a WS-Security password digest, and as HTTP
    digest when the device asks for it. They are neither stored nor logged,
    and the answer never contains them.
  - Errors: `502 onvif_unreachable` (no answer, or not in time),
    `422 onvif_unauthorized` (credentials missing or refused),
    `422 onvif_unsupported` (not a SOAP service, no media service, an
    answer over 1 MiB, or a saved input without `onvif`), and
    `404 input_not_found`.
- Each request to the device has 5 s and a lookup 20 s. Redirects and
  proxies are not followed, only `http://` and `https://` URLs are called,
  and certificates are not checked, as for a relay. The XML parser refuses
  DTDs and entities.

### Encoders

Capability `encoders`. A transcoded stream uses `libx264` or `libx265` unless
`video.encoder` names another ffmpeg encoder. The engine tests which encoders
its ffmpeg can really use, hardware ones included, and `encoder: auto` picks
one:

| Platform | H.264 | H.265 |
| --- | --- | --- |
| macOS | `h264_videotoolbox` | `hevc_videotoolbox` |
| Linux | `h264_nvenc` | `hevc_nvenc` |
| Any | `libx264` | `libx265` |

- **Detection.** Each candidate that `ffmpeg -encoders` lists is tested with
  a 30-frame encode of a 640x360 test pattern, with the options the engine
  would use, and has 10 s to finish. Being listed is not enough: an NVENC
  build without a GPU lists `h264_nvenc` and fails to open it. Detection runs
  on first need (`GET /encoders`, a stream with `encoder: auto`), its result
  is kept while the engine runs, and `POST /diagnostics/doctor` runs it
  again.
- **`auto`** is the first usable hardware encoder for the stream's `codec`,
  or the software one when there is none. A stream rendered on a clock
  (`sync-transcode`) gets the software encoder when it is usable, and
  otherwise the first usable hardware encoder, with the same options as a
  live stream; admission checks its render frame by frame either way. An
  ffmpeg without `libx264`, such as an LGPL build with only VideoToolbox,
  therefore still renders. When ffmpeg lists its encoders but none of the
  codec is usable, the render is rejected as `render_failed`, with a reason
  that names the codec and the encoders tried, and a plan warns with
  `encoder_unavailable`.
- **No `encoder`** means the software encoder of the stream's `codec`
  whenever ffmpeg lists it, so existing files produce the same bitstream; the
  engine only reads `ffmpeg -encoders` once and runs no detection for it. An
  ffmpeg that does not list it (an LGPL build without `libx264` or
  `libx265`) gets the stream encoded as with `auto`, live or rendered,
  instead of failing on an encoder that is not there, and a plan names that
  encoder under `encoders`. A named `encoder` is never replaced.
- **Failure.** A hardware encoder that fails while running fails its stream
  like any publisher error; the engine does not switch encoder on its own.
- **Options.** The software encoders get `-preset` and `-tune zerolatency`
  as before. VideoToolbox gets `-realtime 1 -bf 0` and no preset, and its
  `-maxrate` and `-bufsize` are 1.5x `bitrate`: capped at `bitrate`, it
  lands at about 70 % of it. Other encoders get `bitrate` and `gop` only.

`GET /encoders`:

```json
{
  "encoders": [
    {"name": "h264_videotoolbox", "codec": "h264", "hardware": true, "usable": true},
    {"name": "hevc_videotoolbox", "codec": "h265", "hardware": true, "usable": true},
    {"name": "libx264", "codec": "h264", "hardware": false, "usable": true},
    {"name": "libx265", "codec": "h265", "hardware": false, "usable": true}
  ],
  "auto": {"h264": "h264_videotoolbox", "h265": "hevc_videotoolbox"}
}
```

`encoders` lists the candidates of the engine's platform; one its ffmpeg does
not list is `usable: false`. The doctor's report carries the same object
under `encoders`, or `null` without ffmpeg. A plan names what `auto`
resolves to for each stream that asks for it (`encoders`), and warns with
`encoder_unusable` when a named encoder failed detection, or
`encoder_unavailable` when `auto` on a clock has no usable encoder
(`warnings`); see
[Impact and confirmation](#impact-and-confirmation). A running stream reports
the encoder it uses in its state.

### Impact and confirmation

Every configuration change (`POST`, `PUT`, `PATCH`, `DELETE` on cameras,
scenes, saved inputs, the ingest and media roots) accepts two query flags:

- `dry_run=true` validates, runs media admission, and returns `200` with the
  plan. Nothing changes.
- `allow_disruption=true` is required when the plan is disruptive. Without it a
  disruptive change returns `409 disruption_required` with the plan in
  `error.details.plan`.

A change is **disruptive** when it restarts anything other than the cameras and
replays it creates, edits or removes: another camera, a scene, a media server,
or another replay.

The plan reports the real footprint. A changed
camera restarts alone; a clock that a camera joins, leaves or changes on
re-forms, restarting all its members behind one barrier on a new epoch, and
its replays with them; a changed replay restarts alone, and joins or leaves a
running scene without re-forming it; and only server or ingest settings restart the
whole engine. A held clock that re-forms stays stopped. So does a stopped
camera whose `port`, or the `path` of a stream, changes, and a stopped capture
camera when `captures.port` does: the stop follows the camera's ID and the
stream's name, until the camera is started or disabled. A changed stream of a
sensor outside a clock restarts the sensor's other streams with it (capability
`shared-pipeline`), which is not disruptive: they belong to the edited camera.
So editing a camera
with its own clock is not disruptive, while forming a scene, or changing one of
its members, is: the other members, its replays included, restart with it.

Changing a camera's `auth` alone is an `update` that restarts nothing (see
[Addressing](#addressing)); in v1-shaped plans the camera's streams are listed
under `credentials_changed`, not `updated`.

Actions have no plan and no `dry_run`. A camera action affects only that
camera; a scene action affects exactly the scene's members, which clients list
from `GET /scenes/{id}` when asking for confirmation.

```json
{
  "plan_id": "c1f…",
  "base_revision": "rev-41",
  "disruptive": true,
  "reasons": ["scene entrance re-forms"],
  "cameras": [
    {"id": "gate", "effect": "restart"},
    {"id": "door", "effect": "restart", "reason": "scene entrance re-forms"}
  ],
  "scenes": [{"id": "entrance", "effect": "reform"}],
  "servers": [{"port": 8554, "effect": "none"}, {"port": 8555, "effect": "none"}],
  "replays": [{"id": "porch", "effect": "restart", "reason": "scene entrance re-forms"}],
  "network": [{"camera": "lobby", "stream": "main", "effect": "add"}],
  "restart_required": [],
  "media_paths": [
    {"camera": "gate", "stream": "main", "media_path": "clock"},
    {"camera": "door", "stream": "main", "media_path": "clock"},
    {"camera": "lobby", "stream": "main", "media_path": "ffmpeg"},
    {"camera": "lobby", "stream": "sub", "media_path": "ffmpeg"}
  ],
  "encoders": [{"camera": "lobby", "stream": "sub", "encoder": "h264_videotoolbox"}],
  "warnings": []
}
```

Camera effects: `add`, `remove`, `restart`, `update` (no restart), `none`.
Scene effects: `form`, `reform`, `dissolve`, `none`. Server effects: `restart`,
`none`. Replay effects: `add`, `remove`, `restart`, `none`. Cameras and
replays are matched by ID: one that changes its port or path, or is enabled or
disabled, restarts. Engines up to 0.10.0 report an added or removed replay as
`none`. `reasons` lists why the plan is disruptive. A camera or replay that
restarts only because of something else carries a `reason`. For a scene, the
reason follows the scene's effect: `scene entrance forms`, `scene entrance
re-forms` or `scene entrance dissolves`. A replay that joins or leaves a
running scene restarts alone and has no `reason`. Engines up to 0.10.0 give no
replay a `reason`: one that restarts with its scene is `none` or `restart`, and
does not make the plan disruptive.

With capability `network-faults`, `network` lists each stream whose
[faulted copy](#network-faults) the change adds, updates or removes. None of
these restarts anything: the camera's effect is `update`, and the plan is not
disruptive for it.

With capability `media-paths`, `media_paths` lists every stream of the enabled
cameras of the configuration the plan would serve, in file order, with the
[media path](#media-paths) that serves it: `ffmpeg`, `clock` or `capture`. A client
treats an unknown value as a path it cannot describe. `vcam config plan` and
`--dry-run` print the paths of the cameras a plan adds, updates or restarts.

With capability `encoders`, `encoders` names what `encoder: auto` resolves
to for each stream that sets it, and `warnings` lists
`{camera, stream, code, message}` entries; `encoder_unusable` says that a
named encoder failed its test, and `encoder_unavailable` that a stream on a
clock asks for `auto` and no encoder of its codec is usable, so its render
will fail. A warning does not refuse the change. See
[Encoders](#encoders).

A dry run and a refused disruptive change both keep their plan: apply it with
`POST /config/apply` (`plan_id`, `allow_disruption`) instead of repeating the
request. Configuration changes through `/api/v2` need a `version: 2` file; on a v1 file they
return `409 config_version_mismatch`. Migrate the file, or plan a v2 document
through `POST /config/plan`.

**Writing back what you read.** A request body may include the read-only
fields of a response (`scene`, `clock`, `state`, sensor `kind`,
`credentials` and `input`, stream `port` and `exact`, and an input's
`kind`, `in_use_by`, `available`, `size` and `modified`); they are ignored. Responses show `auth` without its
password; an `auth` without `password` keeps the stored password, so a
round-tripped `GET` keeps the camera's credentials. Send `"auth": null` (or a
`PUT` without `auth`) to remove them. A reported `port` equal to the server default
and a stream `path` equal to `<camera>/<stream>` stay implicit, so the camera
keeps following those defaults. Edits keep the YAML comments on every node they
keep.

### Resources

```json
{
  "id": "gate",
  "name": "North gate",
  "enabled": true,
  "port": 8554,
  "auth": {"username": "operator"},
  "sync_sensors": true,
  "scene": "entrance",
  "clock": "scene",
  "sensors": [
    {"id": "visible", "kind": "file", "source": "media/gate-rgb.mp4",
     "credentials": false, "loop": true, "realtime": true, "start_offset": 0, "source_timeout": 5,
     "simulation": {"mode": "normal"}}
  ],
  "streams": [
    {"name": "main", "sensor": "visible", "path": "gate/main", "source": null,
     "port": 8554, "exact": false, "mode": "auto", "video": null,
     "audio": false, "transport": "tcp", "network": {"loss": 2}}
  ],
  "state": {
    "status": "running",
    "streams": [
      {"name": "main", "status": "running", "effective_mode": "copy",
       "encoder": null, "url": "rtsp://host:8554/gate/main", "generation": 3,
       "restarts": 0, "last_error": null, "reason": null,
       "readers": 0, "connections": [], "clients": [],
       "metrics": {"since": 1782380471.52, "codec": "H264", "profile": "High",
                   "width": 1280, "height": 720, "fps": 29.98,
                   "bitrate": 2753730, "frames": 18210, "keyframes": 607,
                   "keyframe_interval": 1.0, "missing_packets": 0,
                   "timestamp_jumps": {"back": 0, "ahead": 0}},
       "network": {"status": "running", "url": "rtsp://host:8600/gate/main",
                   "readers": 1, "upstream": "reading", "last_error": null,
                   "connections": [
                     {"peer": "10.0.0.9:51234", "transport": "udp",
                      "connected_at": 1782380471.52, "packets": 4870,
                      "bytes": 5312400, "report": null,
                      "sent": 4890, "dropped": 102,
                      "lost": 102, "queue_drops": 0, "outage_drops": 0,
                      "slow_drops": 0, "duplicated": 0, "reordered": 0,
                      "queued": 0, "outage": "up"}
                   ],
                   "clients": [
                     {"address": "10.0.0.9", "connected": 1,
                      "disconnections": 0, "reconnections": 0,
                      "last_disconnected_at": null}
                   ]}}
    ]
  }
}
```

`scene`, `clock` (`none`, `camera` or `scene`; always `none` with
`sync_sensors: false`), `kind` (`file`, `capture`, `rtsp`, `udp` or `device`),
`credentials` and `state` are read-only, as are a sensor's `input`, present
when its source is a [saved input](#saved-inputs), and a stream's `port` and
`exact`. Scene membership is edited
through `/scenes`. A stream's `encoder` in `state` is the encoder its running
publisher uses, with `auto` resolved, and `null` when it copies its source
(capability `encoders`). A stream's `reason` says why it waits for its
source: `device_unavailable` for a [device camera](device-cameras.md) whose
device is not attached, refused access or delivered no frame in time, with
ffmpeg's last lines in `last_error`; otherwise `null`. A device sensor also
carries a read-only `device: {name, present}`.

A stream's `network` is its [faulted copy](#network-faults) (`null` without
one): `status` as for a stream, its `url`, the copy's `readers` (which the
stream's own count leaves out), and per reader, in `connections`, the packets
`sent` and `dropped` (`lost` to `loss`, `queue_drops` behind `rate`,
`outage_drops` during an outage, `slow_drops` when the reader reads too slowly
over TCP), `duplicated` and `reordered`, the `queued` depth, and its `outage`:
`up`, `stalled` or `reset`. `sent` includes the RTCP that `packets` leaves
out. The other fields, and `clients`, are the [reader
measures](#reader-measures). A copy of a MediaMTX
stream reads it only while it has readers: `upstream` is `reading`,
`connecting` or `idle` (`null` for a copy of an exact stream).

Stream `status` is `starting`, `running`, `restarting`, `stopped`, `suspended`,
`waiting-for-source`, `failed` or `unknown`. Only a `running` stream can be
shown as a [thumbnail or a preview](#thumbnails-and-previews). Its `metrics` are
the [stream measures](#stream-measures). The engine normalizes runtime
states: a synchronized publisher that is `waiting` is `starting`, `publishing`
is `running`, and `recovering` is `restarting`. `unknown` is not evidence of a
decoded frame.

Camera `status` is derived from its streams, first match wins:

| Camera status | Condition |
| --- | --- |
| `disabled` | The camera is disabled |
| `running` | Every stream is `running` |
| `degraded` | At least one stream is `running` |
| `failed` | Any stream is `failed` |
| `starting` | Any stream is `starting`, `restarting` or `waiting-for-source` |
| `stopped` | Every stream is `stopped` or `suspended` |
| `unknown` | Otherwise |

```json
{
  "id": "entrance",
  "cameras": ["gate", "door"],
  "replays": [],
  "state": {
    "status": "running",
    "epoch_ns": 1764470000000000000,
    "fps": 25,
    "frame_count": 7500,
    "lead_frames": 2,
    "members": [
      {"camera": "gate", "sensor": "visible", "stream": "main", "status": "running"}
    ]
  }
}
```

A replay member is reported as `{"replay": id, "status": …}`.

Scene `status`, first match wins: `dormant` (fewer than two enabled members),
`failed` (any member failed), `stopped` (every member stopped or suspended),
`forming` (no epoch yet), `running` (every member running or stopped on
request), otherwise `rejoining`.

```json
{
  "id": "cam1-capture",
  "path": "cam1-capture",
  "port": 8600,
  "enabled": true,
  "source": "captures/cam1.pcapng",
  "loop": true,
  "speed": 1.0,
  "scene": null,
  "url": "rtsp://host:8600/cam1-capture",
  "state": {"status": "running", "restarts": 0}
}
```

A replay's `scene`, `url` and `state` are read-only; replay `status` takes the
stream values.

### Errors

Errors use the v1 envelope: `{"error": {"code", "message", "request_id",
"details"}}`. Clients act on `code` and treat an unknown code by its HTTP
status (see [Compatibility](#compatibility)).

| HTTP | Code | When |
| --- | --- | --- |
| 400 | `invalid_event_cursor` | Malformed `Last-Event-ID` |
| 401 / 403 | `unauthorized` / `host_forbidden`, `origin_forbidden` | Missing or wrong token; unexpected `Host` or `Origin` |
| 404 | `camera_not_found`, `scene_not_found`, `replay_not_found`, `sensor_not_found` | Unknown ID |
| 404 | `operation_not_found`, `plan_not_found` | Unknown or expired operation or plan |
| 404 | `asset_root_not_found`, `asset_not_found` | Unknown media root; missing asset, or one outside its root |
| 403 | `asset_access_denied` | A media folder or file the engine is not allowed to read: its permissions, or macOS privacy ([Media roots in protected folders on macOS](#media-roots-in-protected-folders-on-macos)) |
| 404 | `input_not_found` | Unknown saved input, or a probe of an unknown input or rendition |
| 404 | `feed_not_found` | A thumbnail or a preview of a feed that `GET /ingest` does not list |
| 404 | `stream_not_found` | A thumbnail, a preview or the samples of a stream the camera does not have |
| 409 | `stream_not_publishing` | A thumbnail or a preview of a stream that is not publishing now (`details.camera_status`, `details.stream_status`) |
| 409 | `input_in_use` | Removing a saved input that a camera reads, or a file input whose path a sensor plays (`details.cameras`, `details.in_use_by`) |
| 422 | `input_is_file` | A probe of an `input://` source that names a file input; as a `validation_failed` code, a sensor or stream that does |
| 422 / 502 | `preview_unsupported` / `preview_failed` | A thumbnail or a preview this engine or this source cannot give; the source could not be read or did not answer in time ([Thumbnails and previews](#thumbnails-and-previews)) |
| 422 / 502 | `onvif_unauthorized`, `onvif_unsupported` / `onvif_unreachable` | An ONVIF lookup failed ([ONVIF discovery](#onvif-discovery)) |
| 404 | `run_not_found` | Unknown run, or one no longer kept ([Scenarios](scenarios.md)) |
| 409 | `scenario_refused` | A scenario that could not run on the engine as it is (`details.problems`) |
| 409 | `run_active` | Another scenario is running (`details.id`) |
| 409 | `disruption_required` | Disruptive configuration change without `allow_disruption=true` |
| 409 | `disruption_not_acknowledged` | Disruptive `/config/apply` or engine action without `allow_disruption: true` in the body |
| 409 | `path_in_use`, `listener_unavailable`, `id_in_use` | Address or ID conflict |
| 409 | `config_version_mismatch` | A configuration change on a v1 file; a v1 document planned while the file is v2 |
| 409 | `source_changed` | A source file changed between admission and apply; repeat the request |
| 409 | `config_migration_required` | The file's layout cannot take a granular edit (YAML aliases, or `cameras` not a list of mappings); send a full document through `/config/plan` |
| 409 | `reload_required`, `plan_stale` | The file changed outside the API, or since the plan; plan again |
| 409 | `restart_required` | The change touches settings only a new `vcam run` applies (`details.reasons`) |
| 409 | `preview_required`, `ephemeral_config` | `/config/reload` without `preview`; an engine started without a configuration file |
| 409 | `camera_disabled`, `engine_stopped` | Action on a disabled camera or scene, or while the engine is stopped |
| 409 | `event_cursor_expired`, `event_cursor_wrong_instance`, `log_cursor_expired` | Resume point no longer kept, or from another engine; refetch |
| 412 / 428 | `revision_mismatch` / `precondition_required` | Stale or missing `If-Match` |
| 413 / 415 | `body_too_large` / `unsupported_media_type` | A write body over 1 MiB; a write body that is not JSON |
| 422 / 409 | `idempotency_key_reused` / `idempotency_key_expired` | `Idempotency-Key` sent with a different request; its operation is no longer kept |
| 422 | `invalid_request`, `invalid_action`, `invalid_display_host` | Malformed body, unknown action, bad `host` query |
| 422 | `validation_failed` | `details.errors: [{path, code, message}]` |
| 422 | `redacted_input` | A submitted value contains `[REDACTED]` |
| 422 | `admission_failed` | `details.reasons: [{camera, sensor, stream, code, message}]`, or `{replay, code, message}` for a replay |
| 422 | `invalid_asset_path`, `unsupported_asset`, `probe_failed` | Malformed asset path; probing anything but a video file or capture; the file cannot be probed |
| 429 | `admission_busy`, `diagnostics_busy`, `busy`, `too_many_subscribers` | All admission or probe workers, the command queue, or event subscriptions are busy; retry later. A thumbnail or a preview adds a `Retry-After` header |
| 429 | `scan_busy` | An ONVIF scan is already running |
| 500 | `config_unreadable` | The configuration file cannot be read |
| 501 | `capability_unavailable` | Feature not offered by this engine |
| 503 | `engine_starting`, `shutting_down`, `cancelled` | Before the first snapshot; the engine is stopping; an operation cancelled by shutdown |
| 503 | `scan_blocked` | The system refused to send the scan's probe, such as macOS without local network access |

Admission reason codes: `unreadable_source`, `video_track_count`, `not_h264`,
`not_avcc`, `missing_timestamps`, `variable_frame_rate`, `fps_out_of_range`,
`not_starting_at_zero`, `irregular_dts`, `unsupported_reordering`,
`not_idr_start`, `open_gop`, `idr_interval_too_long`, `source_too_large`,
`clock_too_large`, `fps_mismatch`, `frame_count_mismatch`, `source_changed`,
`loop_period_mismatch`, `loop_too_short`, `render_failed`,
`capture_memory_exceeded`, `capture_too_large`, `capture_no_video` (see
[Capture cameras](capture-cameras.md)).
Messages never contain credentials.

### Events

| Event | Data |
| --- | --- |
| `engine` | `{state}` |
| `config` | `{revision}` |
| `camera` | `{id, status}`; `removed` when deleted |
| `stream` | `{camera, stream, status}` |
| `scene` | `{id, status, epoch_ns}` |
| `ingest` | `{id, ready}`: a simulator feed started or stopped publishing (capability `ingest-feeds`) |
| `sample` | `{time, camera, stream, status, …, connections}`: the [samples](#samples-over-time) of one stream, each second, only with `?samples=true` (capability `metric-samples`) |
| `input` | `{id, change}`: a saved input was `added`, `changed` or `removed` (capabilities `network-inputs` and `file-inputs`) |
| `run` | `{id, scenario, status}` when a run ends; with `phase`, `action`, `targets` and the firing when a step starts, ends or fails (capability `scenario-runs`, [Scenarios](scenarios.md)) |
| `resync` | Refetch snapshots, then resubscribe |

### Capabilities

`GET /status` lists the features this engine offers. Clients hide or disable a
feature whose capability is missing; they do not probe for `404`.

| Capability | Feature |
| --- | --- |
| `cameras` | v2 cameras, sensors and streams |
| `v2-writes` | `POST`, `PUT`, `PATCH`, `DELETE` and actions on `/api/v2` resources |
| `scenes` | Scene resources |
| `scene-actions` | Scene actions, and actions on cameras with their own clock, without restarting anything else |
| `camera-rejoin` | Per-camera actions on scene members |
| `scoped-apply` | Changes restart only the affected cameras, scenes, servers and replays |
| `shared-pipeline` | One ffmpeg per sensor outside a clock: one read, one decode and one upstream session shared by the sensor's streams, which start and restart together |
| `sync-transcode` | Transcoded renditions and effects on synchronized sensors |
| `assets` | Media roots, file listing and asset probe |
| `asset-depth` | A listing of a directory and its subdirectories to a given depth (`GET /assets?depth=`) ([Assets](#assets)) |
| `asset-roots` | Media roots set through the API (`PUT /assets/roots`) |
| `ingest-feeds` | The simulator ingest and its feeds (`/ingest`), and the `ingest` event ([Simulator ingest](#simulator-ingest)) |
| `network-inputs` | Saved inputs (`/inputs`), `input://` sources and the `input` event ([Saved inputs](#saved-inputs)) |
| `file-inputs` | Video files and captures as saved inputs: `path` in place of `url`, and the fields `kind`, `available`, `size` and `modified` ([Saved inputs](#saved-inputs)) |
| `input-previews` | A thumbnail and a short clip of an input, a media file or an ingest feed ([Thumbnails and previews](#thumbnails-and-previews)) |
| `camera-previews` | A thumbnail and a short clip of what a camera's stream publishes, read as its clients receive it ([Thumbnails and previews](#thumbnails-and-previews)) |
| `onvif-discovery` | Finding ONVIF cameras and reading their stream URLs (`/inputs/scan`, `/inputs/describe`) ([ONVIF discovery](#onvif-discovery)) |
| `onvif-host-match` | A scan names the saved inputs at a device's address, not only those with its UUID, in `input` and `inputs` ([ONVIF discovery](#onvif-discovery)) |
| `encoders` | Encoder detection (`GET /encoders`), `encoder: auto`, and the encoders in the doctor, plans and stream state ([Encoders](#encoders)) |
| `media-paths` | The media path of each stream in plans (`media_paths`) ([Media paths](#media-paths)) |
| `config-plan`, `diagnostics`, `sse` | As v1 |
| `replay-scenes` | Capture replays as scene members, on one shared timeline |
| `camera-credentials` | Per-camera `auth`, changed without restarting streams |
| `capture-cameras` | Network captures as sensor sources, with an exact stream on the capture port ([Capture cameras](capture-cameras.md)) |
| `device-cameras` | Cameras of the engine's host as sensor sources (`device://`, `/devices`), listed only when the engine's ffmpeg can open them ([Device cameras](device-cameras.md)) |
| `network-faults` | A faulted copy of a stream on the engine's own RTSP port (`network`), its `kind: network` URL and its observed state ([Network faults](#network-faults)) |
| `reader-faults` | New readers refused, or failing to authenticate, for a while: `refuse`, `fail-auth` and `accept` camera actions, and `refusing` in the state ([New readers turned away](#new-readers-turned-away)) |
| `reader-metrics` | What each reader of a stream was sent and reports, and who left and came back: `connections` and `clients` ([Reader measures](#reader-measures)) |
| `stream-metrics` | What each stream really sends: frame rate, bitrate, keyframes, missing packets and timestamp jumps, in `metrics` ([Stream measures](#stream-measures)) |
| `metric-samples` | The last hour of these measures, one sample a second: `GET /cameras/{id}/streams/{stream}/samples`, and `sample` events ([Samples over time](#samples-over-time)) |
| `scenarios` | Checking a scenario, a timeline of faults in a file, against the cameras: `POST /scenarios/check` ([Scenarios](scenarios.md)) |
| `run-records` | The record of a run, on disk until it is deleted ([Scenarios](scenarios.md#the-record-of-a-run)) |
| `scenario-runs` | Running a scenario in the engine: `/runs` ([Scenarios](scenarios.md)) |
| `recordings`, `destinations`, `metrics` | Reserved for later phases |

Capabilities are offered from 0.8.0, the first release with `/api/v2`, except
the reserved ones and these: `camera-credentials` and `capture-cameras` come
in 0.9.0, `asset-roots`, `ingest-feeds`, `network-inputs` and
`onvif-discovery` in 0.10.0, `device-cameras`, `encoders`, `file-inputs`,
`input-previews`, `camera-previews` and `media-paths` in 0.11.0, and
`asset-depth` and `onvif-host-match` in 0.12.0, `network-faults` in 0.13.0,
and `reader-faults`, `reader-metrics`, `stream-metrics`, `metric-samples`, `scenarios`, `scenario-runs` and `run-records` in 0.14.0.
A feature
added later comes with a new capability; a client hides it on engines that do
not list it.

## Migration from v1

A v1 file loads unchanged and is converted in memory. `vcam config migrate`
writes the v2 document and keeps the original as a backup. Conversion is
lossless and keeps every existing RTSP URL. It refuses a camera outside a
`sync_group` that sets `video` settings with `mode: auto`: v1 applies them
only when the source must be transcoded and copies an H.264 or H.265 file or
a live source as is, while v2 always applies them. Set `mode: transcode` to
keep them, or remove them to keep copying, then migrate again.

| v1 | v2 |
| --- | --- |
| Camera entry `name` | Camera `id` (allocation below) |
| `port`, `enabled` | Camera `port`, `enabled` |
| `source`, `loop`, `realtime`, `start_offset`, `source_timeout`, `simulation` | Sensor `main` |
| `mode`, `video`, `audio`, `transport` | Stream `main`, with `path: <name>` to keep the URL |
| `sync_group: X` | Scene `X` listing those cameras, dormant with fewer than two enabled members |
| Replay `name` | Replay `id` (allocation below), with `path: <name>` to keep the URL |
| Legacy top-level `streams:` list (an alias of `cameras:` in v1) | Read as v1 `cameras:`; in a `version: 2` document, `streams` exists only inside a camera |

IDs are allocated over scenes first, so a scene keeps its `sync_group` name,
then cameras in file order, then replays in file order: the v1 name if still
free, otherwise `<name>-<port>`, otherwise that value with `-2`, `-3` and so
on. A camera or replay that moves to a fallback ID keeps its URL through its
`path`.

On a v2 file, `/api/v1` lists every stream as a v1 camera named by its path;
its per-camera routes cannot address a multi-segment path, so use `/api/v2`
for those. `/api/v1/sync-groups` lists every running clock: a scene under its
scene ID and a camera clock under its camera ID. v1 camera changes and
`vcam add` refuse to edit a v2 file with `409 config_version_mismatch`; change
it through `/api/v2` or edit it and reload.

While the configuration file is v2, v1 `/config/plan` accepts only v2
documents and rejects a v1 document with `409 config_version_mismatch`. A v1
document cannot describe the cameras v1 hides, so applying one would silently
remove them.

## Phases

The model shipped in 0.8.0 in four phases; the capability that marks each
feature is in parentheses.

1. **Model and API.** `version: 2` files, `vcam config migrate`, `/api/v2`
   reads and writes with plans and admission reason codes (`cameras`,
   `scenes`, `v2-writes`, `config-plan`), camera clocks with pre-encoded and
   upstream renditions, and actions on one clock (`scene-actions`).
2. **Scoped apply, rejoin and the shared sensor pipeline.** Changes restart
   only what they affect (`scoped-apply`); one scene member stops or rejoins
   the running epoch (`camera-rejoin`); the streams of a sensor outside a
   clock share one ffmpeg and one upstream session (`shared-pipeline`).
3. **Assets and scene replays.** Media roots with listing and probe
   (`assets`); capture replays on a scene's shared timeline (`replay-scenes`).
4. **Synchronized transcoding.** Transcoded renditions and effects on a clock,
   rendered once and cached (`sync-transcode`).

**5. Device features**, as additions under new capabilities:

- **5a. Per-camera credentials** (`camera-credentials`), in 0.9.0. A
  camera's `auth` replaces `server.auth` for its streams through
  path-scoped MediaMTX reader permissions, changed in place without restarting
  publishers.
- **5b. Recordings** (`recordings`), proposed in [Recordings](proposals/recordings.md).
- **Capture cameras** (`capture-cameras`), in 0.9.0, described in
  [Capture cameras](capture-cameras.md): a network capture becomes a
  sensor source next to files and live URLs, with an exact stream on a shared
  capture port and derived streams on the camera's port.
- **Device cameras and encoder detection** (`device-cameras`, `encoders`),
  described in [Device cameras](device-cameras.md), in 0.11.0: the engine
  detects the encoders its ffmpeg can use, hardware ones included
  (`encoders`; see [Encoders](#encoders)), and a camera attached to the
  engine's host becomes a sensor source (`device-cameras`).
- **Destinations** (`destinations`), proposed in
  [Destinations](proposals/destinations.md): the engine sends a stream to a service
  outside it, such as a YouTube live stream or an RTMP server, started and
  stopped by an action.
- **Input catalog** (`asset-roots`, `ingest-feeds`, `network-inputs`,
  `onvif-discovery`, `file-inputs`, `input-previews`),
  described in [Input catalog](input-catalog.md): the engine lists the inputs
  a camera can use, so a client picks a source instead of typing it. Media
  roots are set through the API (`asset-roots`), simulator feeds are
  listed from the ingest (`ingest-feeds`), and network cameras are saved by
  name (`network-inputs`) and found with ONVIF (`onvif-discovery`). Video
  files and captures are saved by name too (`file-inputs`), and the engine
  gives a thumbnail and a short clip of each input (`input-previews`). All
  six are implemented. The engine also shows what each camera stream
  publishes the same way (`camera-previews`).
- Network faults (#115) and ONVIF identity (#116) are next to be designed.
