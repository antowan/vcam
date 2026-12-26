# Capture cameras (camera model v2, 0.9.0)

> **Status: shipped in vcam 0.9.0** (engine and schema); some parts below
> are still to come (see [Implementation status](#implementation-status)).
> It adds to the [camera model v2](camera-model.md) under the new capability
> `capture-cameras`, following its [compatibility rules](camera-model.md#compatibility):
> a new `kind` value, new optional fields, no change to existing behaviour.
> It shipped with per-camera credentials (5a); [recordings](proposals/recordings.md)
> (5b) are still proposed.

## Implementation status

Implemented, with capability `capture-cameras`:

- Capture sensors (`kind: "capture"`, from a `.pcap` or `.pcapng` source)
  with `sdp` and `speed`, the stream rules, `captures.port`, `captures.host`,
  `captures.max_memory`, and scenes of exact-only capture cameras.
- One `vcam capture-server` process per capture port, following a programs
  file the supervisor rewrites; a change to one camera touches only its
  program. A change to credentials alone keeps the program's timeline and its
  readers.
- Derived streams relayed from the loopback-only internal path, programs
  started before the publishers that read them, and camera actions on
  programs.
- `/api/v2`: `exact` and `port` on streams, capture URLs, exact-stream state
  (`status`, `readers`, `late_packets`, `loops`), plans and admission
  rejections mapped to the camera. Captures are refused when unreadable
  (`unreadable_source`), over the capture size limit (`capture_too_large`), or
  without a video track for derived streams (`capture_no_video`). Plans give the capture server's memory estimate (`captures`), and
  admission refuses a change over `captures.max_memory`
  (`capture_memory_exceeded`).
- `vcam config migrate --replays-to-cameras`, which rewrites `replays:`
  entries as capture cameras (see [Converting replays](#converting-replays)).
- The sensor field `track`, the track derived streams decode (see
  [Sensor fields](#sensor-fields)).

Changed from the proposal:

- **Internal paths have no generated credential.** They answer loopback
  readers only and return `404` to anyone else, as MediaMTX does for its own
  publishers. A process on the host can read them, as it can read the
  capture file itself.

## Goal

A camera has three kinds of input, and all three attach the same way:

| Input | Sensor `source` | Sensor `kind` | What the camera plays |
| --- | --- | --- | --- |
| Video file | `media/gate.mp4` | `file` | The file, looped, on its own clock or a scene's |
| Live URL | `rtsp://…`, `udp://…` | `rtsp` or `udp` | An upstream device, relayed |
| Network capture | `media/lobby.pcap` | `capture` | A recorded camera, replayed packet for packet |

Today a capture is not an input. It is a separate `replays:` entry with its own
port, no streams, no effects and no place in the camera list or
`vcam camera add`. With this proposal a capture is a sensor
source like the other two. The camera keeps everything a camera has: an ID,
streams, a sub stream, effects, credentials, actions and a place in scenes.

Out of scope for 0.9.0:

- Removing `replays:`. It keeps working (see [Compatibility](#compatibility)).
- Derived streams of a capture camera in a scene (see [Scenes](#scenes)).
- Audio in derived streams, and multi-track sync (see [Limits](#limits)).

## How it works

A capture sensor has two kinds of stream:

- **The exact stream** (`main` by default) is the capture as recorded: the same
  RTP payloads, SSRC, sequence numbers and fragmentation, re-timed to the wall
  clock. vcam's own RTSP replay server sends it, because MediaMTX re-packetizes
  everything it serves: new sequence numbers and SSRC, new fragmentation, and
  malformed packets dropped. The point of a capture is to keep exactly those.
- **Derived streams** (a `sub`, a stream with effects) are re-encoded. ffmpeg
  reads the exact stream over loopback and publishes the result through
  MediaMTX on the camera's port, like any transcoded stream of a file or relay.

Only one process can own a port, so exact streams cannot share 8554 with
MediaMTX. They share one engine-wide **capture port**, 8600 by default, and are
told apart by path, as on 8554:

```text
rtsp://host:8600/lobby/main    exact, from the capture server
rtsp://host:8554/lobby/sub     derived, from MediaMTX
```

### Feasibility

The model was checked on a 0.8.0 engine in Docker, using what exists today. A
12.2 s capture of a 720p H.264 camera (378 RTP packets, one track, 15 MB) was
replayed on its own port. A camera then relayed it, with a `copy` main and a
640x360 `transcode` sub.

- The relay started as `waiting-for-source` before the replay was up, then
  connected on its own.
- `main` and `sub` each decoded 100 frames. `main` was h264 1280x720.
- The replay warned that 15 packets were sent late. That is the pacing of
  the existing server, and it is reported in [state](#control-api-v2).
- `vcam config plan` listed the new camera but not the new replay. That is a
  planning gap in 0.8.0, fixed as part of this work.

## Configuration

A capture camera is written like any other camera. The kind comes from the
source: a `.pcap` or `.pcapng` file is a capture.

```yaml
version: 2
captures:
  port: 8600                  # the capture port; default shown
  # host: 192.168.1.20        # listen address; default server.host
  # max_memory: 2GB           # cap on the parsed captures held in memory
  # udp_ports: 8700-8799      # where readers over UDP get their packets from
cameras:
  - id: lobby
    sensors: [{id: cam, source: media/lobby.pcap}]
    streams:
      - {name: main, sensor: cam}                          # exact, on 8600
      - {name: sub, sensor: cam, video: {resolution: 640x360}}  # derived, on 8554
```

The shortest form, `sensors: [{id: cam, source: media/lobby.pcap}]` with one
`main` stream, is what `vcam camera add media/lobby.pcap --name lobby` writes.

### Sensor fields

Capture sensors keep the common fields `id`, `source` and `simulation`, and
add three optional fields that only a capture sensor accepts:

| Field | Default | Notes |
| --- | --- | --- |
| `sdp` | none | SDP file describing the tracks when the capture has no RTSP `DESCRIBE` |
| `speed` | `1` | Playback rate. Must be `1` when the camera has derived streams or is in a scene |
| `track` | first video track | The track derived streams decode: its index from 0, or the `a=control` it was recorded with |

`vcam replay CAPTURE --list-tracks` lists the tracks with their index and
recorded control. A control recorded as a URL also matches by its last segment,
so `track: streamid=1` names `rtsp://camera/live/streamid=1`. The controls the
capture server serves are not the recorded ones: it numbers tracks
`trackID=0`, `trackID=1`, … in order, so a camera that recorded `trackID=1`
for its first track serves it as `trackID=0`. Use the index to avoid the
doubt.

`track` is for sensors with derived streams. The exact stream still serves
every track. Derived streams read the one `track` names from the internal
path, which serves that track alone. A change of `track` restarts the
derived streams. A sensor with no derived stream refuses `track`.

The file-sensor timeline fields do not apply: `loop` is always `true`,
`realtime` always `true`, and `start_offset` and `source_timeout` are refused.
Captures are always replayed with `rewrite_on_loop` on, which keeps sequence
numbers and timestamps increasing across the loop; it is not a sensor field.

### Stream rules

The exact stream is the `capture` media path and derived streams are the
`ffmpeg` one; [Media paths](camera-model.md#media-paths) compares what each
supports.

- **Exact streams.** A `copy` stream, or an `auto` stream that resolves to copy,
  is the exact stream. A capture sensor has at most one. It cannot set `video`,
  `audio` or `source`: it is the capture.
- **Derived streams.** Any stream with `video` settings, or any stream when the
  sensor has effects, is derived and served on the camera's `port`.
- **Effects.** `simulation` modes and filters force every stream of the sensor to
  `transcode`, as for files and relays. A capture camera with effects therefore
  has no exact stream, and the plan shows `main` changing from exact to
  transcode. Keeping an exact `main` next to a noisy `sub` needs stream-level
  effects.
- **One kind per camera.** A capture sensor cannot share its camera with file
  or live sensors. Mixing kinds is already an open question
  of the model (#121).

### Ports

Rule 6 of the model, "A camera has one RTSP port", becomes:

> A camera's streams share its `port`, except exact streams, which are served on
> the engine's capture port. Paths are unique per port.

| Field | Default | Notes |
| --- | --- | --- |
| `captures.port` | `8600` | Must differ from every camera, server and replay port |
| `captures.host` | `server.host` | The address the capture server listens on: an IPv4 address of this machine or a host name. Unless it is `0.0.0.0` or `127.0.0.1`, the server also listens on `127.0.0.1` at the same port, for derived streams. Exact-stream URLs name it |
| `captures.max_memory` | `2GB` | Cap on the parsed captures the capture server holds, as bytes or with a unit (`512MB`, `1GiB`) |
| `captures.udp_ports` | `8700-8799` | UDP ports, `FIRST-LAST`, the capture server sends from to readers that ask for UDP: two per track and reader, so the default serves 50 at once. A container or a firewall opens this range; MediaMTX's UDP ports never overlap it. A reader that finds every pair taken gets `500` to its `SETUP` and can read over TCP |

A new `captures.host` or `captures.udp_ports` restarts every capture camera,
derived streams included, like a new `captures.port`; the plan gives them the
reason `the capture server's settings change`. A plan whose `captures.host` is not an
address of this machine is refused with `409 listener_unavailable`. A new
`captures.max_memory` restarts nothing: admission checks the next plans
against it.

`captures` is a top-level section, not part of `server`, so changing it
restarts only the capture cameras and never the engine. The capture server
starts only when an enabled capture camera exists. Exact stream paths follow
the usual default, `<camera-id>/<stream-name>`, and may set `path` with any
number of segments.

### Scenes

A capture camera with only an exact stream can join a scene's `cameras`. It
plays on the scene's timeline, like a scene replay today (`replay-scenes`),
and so needs `speed: 1`.

A capture camera with derived streams is refused in a scene with
`422 validation_failed` for 0.9.0. Its derived streams would follow the exact
stream through a relay, which adds a delay that is not frame-locked. Whether
to align them is left for later.

## Engine

- **One capture server.** The supervisor runs one `vcam capture-server`
  process for all capture cameras, listening on the capture port. It holds
  one *program* per capture sensor: the parsed capture, its shared timeline,
  and the path of its exact stream. The supervisor adds, replaces and removes
  programs by rewriting a programs file (mode `0600`) that the server follows,
  and waits for the server's status file to report each change applied, so a
  change to one capture camera disconnects only that camera's readers. The server dispatches each
  request by its URL path. Before 0.9.0, the `ReplayServer` served one path
  per process (`rtsp_replay.py`); the per-program state moved into a program
  object, and the listener and dispatch are shared.
- **Shared timeline, always.** Every program plays one timeline for all of
  its readers, like a real camera: a reader that connects late joins at
  "now", not at the start of the capture. The server already does this for
  scene replays (`epoch_ns`). Outside a scene, each program gets its own epoch
  when it starts.
- **Derived streams** read their program at an internal path,
  `rtsp://127.0.0.1:<captures.port>/_vcam/<camera>/<sensor>`, which the server
  accepts from loopback only. The program exists even when the camera has no
  exact stream, for example with effects.
- **Start order.** Capture programs start before the publishers that read
  them. Before 0.9.0 replays started last (`supervisor.py`), and a relay that
  found no source backed off for up to 30 s. A program that restarts also restarts its
  derived streams, which get a fresh session instead of a timeout.
- **Admission** probes the capture with `probe_capture`, as `/api/v2/assets`
  already does. It refuses a file that cannot be parsed (`unreadable_source`),
  a file over the capture size limit, `VCAM_MAX_CAPTURE_BYTES` (256 MiB by
  default; `capture_too_large`), and a capture with no video track when the
  camera has derived streams (`capture_no_video`, which names the camera and
  the sensor but no stream). With `track` set, the same code refuses a track
  the capture does not have, one that is not video, or one with no packets
  (listed by the camera's `DESCRIBE` but never recorded). A camera with only an
  exact stream relays every track as recorded, so an audio-only capture is
  admitted. Replays keep `unreadable_source` for a file over the limit.
- **Memory.** The server keeps every capture parsed in RAM, about six times
  its file size. Plans report the estimate (see [Control API v2](#control-api-v2)),
  and admission refuses a stack that would take the capture server over
  `captures.max_memory` with `capture_memory_exceeded`. The rejection names
  the capture cameras the change adds or edits, or every capture camera when
  the change edits none (a lowered cap, a capture file that grew). An engine
  started over the cap does not start, and `vcam config migrate
  --replays-to-cameras` refuses a conversion that would be over it.
- **Failure.** If the capture server crashes, every exact stream drops and
  every program restarts with the server. The supervisor restarts it with the
  same backoff as MediaMTX. A derived stream that fails `max_restarts` times
  ends `failed`, as today.
- **A capture that cannot be loaded** when its program starts (its volume is
  not mounted, its file is unreadable or not a capture) gives its exact stream
  the status `failed`, with the reason in `last_error`. The capture server looks
  at the file again after 1 s, then less and less often, at least every 30 s,
  and serves the capture once it loads. A file it read and refused is read again
  only when it changes, and a file that changed once it has stayed the same for
  5 s, so that a copy in progress is not served half done. A program already
  served keeps playing from memory when its file goes away.
  `captures.max_memory` is not checked again then; the size limit per file is.

### Credentials

A capture camera's `auth` (5a) protects its exact streams on the capture port
and its derived streams on its own port. The capture server checks
credentials per path, with Basic authentication like today's replay server,
and changes them in place: readers of a camera whose credentials change are
disconnected, as on MediaMTX. Without camera `auth`, `server.auth` applies.
The internal loopback paths answer loopback readers only (see
[Implementation status](#implementation-status)).

## Control API v2

Capability `capture-cameras`. Engines without it keep the 0.8.0 behaviour: a
`.pcap` sensor source is read as a video file and refused at admission with
`unreadable_source`.

- **Sensors.** `kind` gains the value `capture`. It stays read-only and derived
  from `source`. Capture sensors carry `sdp`, `speed` and `track`.
- **Streams.** A read-only `exact: true` marks the exact stream. Its `port` is
  the capture port, and `GET /urls` lists it with that port.
- **State.** `state.streams[]` of an exact stream gives the program's
  `status`, `readers` (of the exact stream: its [faulted copy](camera-model.md#network-faults)
  and the derived streams' loopback read are not counted), what each was sent
  and reports in `connections` and `clients`
  ([Reader measures](camera-model.md#reader-measures)), `late_packets` (the count the replay server already
  logs as a warning) and `loops`, the loops its timeline has completed since
  the program started (or since its scene's epoch), whether read or not. The
  capture server reports them every second, so they can lag a little.
- **Actions.** `start`, `stop` and `restart` on a capture camera act on its
  program and its derived streams. They still affect only their target camera.
  `restart` disconnects its readers, loads the capture again and plays it from
  the start, or on a scene from the scene's current position. `start` leaves a
  program that is served as it is.
- **Plans** list the program of each capture camera that is added, changed or
  removed, and a change of `captures.port` or `captures.host` as a restart
  of every capture camera. A stream changing between exact and derived is an
  `update` with a `restart`, and the plan says why. While the stack has
  enabled capture cameras, `captures` gives the memory the capture server would hold,
  in bytes:

  ```json
  "captures": {
    "port": 8600,
    "memory": 1200000000,
    "max_memory": 2000000000,
    "programs": [{"camera": "lobby", "sensor": "cam", "memory": 1200000000}]
  }
  ```
- **Assets.** `/api/v2/assets` already lists captures with `kind: "capture"`
  and probes their tracks. Nothing changes.
- **Replays.** `GET /replays` stays read-only and keeps listing `replays:`
  entries.

## Python client and CLI

- **Client.** No new method: a capture camera is created with
  `create_camera()` and a capture `source`. `urls()` returns each
  stream's real port. Scripts check `"capture-cameras" in status["capabilities"]`.
- **CLI.** `vcam camera add SOURCE` accepts a capture and reports both URLs
  when the camera has an exact and a derived stream. `vcam camera list`
  shows the exact stream's URL on the capture port. `vcam replay` stays for standalone use, without an engine.
- **Conversion.** `vcam config migrate --replays-to-cameras` rewrites every
  `replays:` entry as a capture camera with one exact `main`, and lists what
  changes for readers: the port becomes the capture port, the path becomes
  `<id>/main`, and readers share one timeline. See
  [Converting replays](#converting-replays).

## Converting replays

`replays:` entries stay read-only in the API: `GET /replays` lists them and
no endpoint changes them. `vcam config migrate --replays-to-cameras` rewrites
them in the file in one step:

```bash
vcam config migrate --replays-to-cameras             # list what changes; write nothing
vcam config migrate --replays-to-cameras --dry-run   # also print the new document
vcam config migrate --replays-to-cameras --yes       # make the change
```

Each replay becomes a capture camera with the replay's ID, one sensor `cam`
that reads the same capture, and one exact `main` stream, the shortest form
that `vcam camera add` writes:

```yaml
# before
replays:
  - {id: lobby, source: media/lobby.pcap, port: 8555}

# after
cameras:
  - id: lobby
    sensors: [{id: cam, source: media/lobby.pcap}]
    streams: [{name: main, sensor: cam}]   # rtsp://host:8600/lobby/main
```

- **What changes for readers** is listed before anything is written, one
  row per replay: the port becomes the capture port (`captures.port`, 8600
  by default), the path becomes `<id>/main`, and readers share one timeline,
  so a reader that connects late joins mid-playback instead of at the start.
  A replay in an active scene stays on the scene's timeline.
- **IDs.** The camera keeps the replay's ID. IDs are already unique across
  cameras, scenes and replays, so it cannot clash. A replay that the v1
  migration renamed (ID `dock-8601`, path `dock`) keeps that ID, and its
  path becomes `dock-8601/main`.
- **Kept.** `enabled` moves to the camera, `sdp` and `speed` to its sensor,
  and a replay in a scene joins the scene's `cameras`.
- **Dropped.** A capture camera always loops and always rewrites sequence
  numbers and timestamps across loops. `loop: false` and
  `rewrite_on_loop: false` are dropped, and the list says so for each
  replay that set them.
- **The capture port.** A converted replay frees its own port, so a replay
  that held 8600 no longer blocks capture cameras, and its readers keep the
  port. When a camera, `server.rtsp_port`, `server.api_port` or
  `ingest.rtsp_port` holds the capture port, the command names it and
  writes nothing; `--capture-port N` sets `captures.port` in the same
  rewrite. Existing capture cameras move with it, and the list shows them.
- **Refused**, with nothing written: a version 1 file (run
  `vcam config migrate` first), a replay whose source is not a `.pcap` or
  `.pcapng` file, a document that uses YAML aliases, and a result that would
  not validate, such as a camera that already sets the path `<id>/main` on
  the capture port.
- **The file.** The rest of the file keeps its comments; comments inside the
  removed entries are not carried over. The original is kept beside it as
  `<file>.replays.bak` (`.replays.bak.2`, `.3`… when an older, different
  backup is there).
- **A running engine.** When a `vcam run --control` instance owns the file,
  the command plans the new document through `POST /api/v2/config/plan`
  against the file's revision, prints the plan, and applies it with `--yes`,
  as `vcam config apply FILE` does. The engine needs capability
  `capture-cameras`. The command runs on the engine's host: it reads the
  file itself, since the API returns the document with secrets redacted.

## Clients

What a client gets from the engine to offer capture cameras, when the
engine lists `capture-cameras`:

- **Picking a capture.** `GET /assets` lists `.pcap` and `.pcapng` files
  next to video files, and `POST /assets/probe` gives their tracks. A
  client that lists only video files as sources lists captures too once
  the capability is there.
- **Kinds.** `kind: capture` is neither `file` nor `rtsp`/`udp`. A client that
  tells live cameras by "not a file" would class a capture as live, so it
  checks `kind`.
- **The exact stream** has `exact: true` and its own `port`, the capture
  port, in its URL. Its video settings cannot be set. A derived stream is
  re-encoded and served on the camera's port.
- **Effects.** Turning on an effect for a capture camera makes `main`
  derived, and the plan says so.
- **Scenes.** Capture cameras with only an exact stream can join a scene;
  the others are refused with a reason a client can show.
- **Replays.** `replays:` entries stay read-only in the API.
  `vcam config migrate --replays-to-cameras` converts them on the engine's
  host (see [Converting replays](#converting-replays)); after the plan is
  applied, they are listed as capture cameras.

## Docker

Publish the capture port next to RTSP, for example `-p 8600:8600`. The image
adds `EXPOSE 8600`.

## Compatibility

- **Files.** Every 0.8.0 file means the same in 0.9.0. `replays:` keeps its
  per-reader timelines, its own ports and its `loop`, `speed` and
  `rewrite_on_loop` fields. It is deprecated in the docs and stays until a
  new file format version. `vcam config migrate --replays-to-cameras`
  converts it.
- **API.** `kind: "capture"`, `exact`, the new sensor fields and the new
  reason codes are additions allowed within v2. A client that does not know
  them follows the compatibility rules: an unknown `kind` is shown as such,
  and a camera it cannot edit is left alone.
- **Ports.** The capture port must not collide with existing ports. A 0.8.0
  file whose replays or cameras already use 8600 keeps working until it adds
  a capture camera; then validation asks for another `captures.port`.

## Limits

- **Pacing.** The replay server sends some packets late under load (15 of 378
  in the test above). The exact stream keeps payloads and order; timing is as
  good as the server's pacing.
- **Audio and multiple tracks.** The exact stream serves every track of the
  capture. Derived streams are video only: captures carry no RTCP Sender
  Reports to align audio with video.
- **Corrupt captures** that parse but decode badly pass admission. Their
  derived streams then fail and end `failed`; the exact stream still plays.

## Testing

- **Unit.** Kind inference from `source`. Validation: one exact stream per
  sensor, capture-only fields, refused timeline fields, no mixed kinds,
  derived streams refused in scenes, `speed: 1` rules, capture-port
  collisions. Planning: exact ↔ derived, effects turning off the exact stream,
  `captures.port` changes, memory estimates. The capture server's dispatch by
  path, loopback-only internal paths, and per-path credentials.
- **Live.** Two capture cameras on the capture port with different paths,
  each read by two clients: payloads, SSRC and sequence numbers equal to the
  capture's, one timeline per camera. A derived 640x360 `sub` decodes. Stopping
  one camera leaves the other's readers connected. A capture camera with only
  an exact stream in a scene with a file camera loops frame-locked with it.
  Credentials changed in place.
- **Docker.** The same live check in the arm64 image with port 8600 published.

## Alternatives considered

- **A port per capture camera** (today's replays). No new server, but every
  capture needs its own port published and forwarded, and a camera's URLs
  depend on which ports were free. Rejected for the user experience.
- **A front proxy on 8554** that routes capture paths to the capture server and
  the rest to MediaMTX. One port for everything, but it puts vcam's code in
  the path of every stream, adds a hop and a failure point to all of them, and
  must understand RTSP interleaving and UDP setup for both back ends.
  Rejected for the risk to the streams that work today.
- **Publishing the capture through MediaMTX.** One port, but MediaMTX
  re-packetizes, which defeats the point of a capture.
- **Running the capture server inside the supervisor.** Saves a process, but
  packet pacing would share the supervisor's interpreter and a crash would
  take the engine down.
