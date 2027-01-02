# Changelog

All notable changes to **vcam** are documented here.

Format follows [Keep a Changelog](https://keepachangelog.com/en/1.1.0/).
Versions follow [Semantic Versioning](https://semver.org/spec/v2.0.0.html).

<!-- ─────────────────────────────────────────────────────────────────────────
  HOW TO ADD A RELEASE ENTRY
  ──────────────────────────
  1. Copy the [Unreleased] block, replace "Unreleased" with the new version and
     today's date: ## [1.2.3] - 2025-06-15
  2. Clear the copied [Unreleased] block, ready for the next cycle.
  3. Add a link at the bottom of the file.
  4. Tag the commit: git tag v1.2.3 && git push --tags
     → the Release workflow fires, extracts this block, and creates the GitHub
       Release with the wheel attached.

  Only include headings that have entries.  Standard headings:
    ### Added        — new features visible to users
    ### Changed      — changes to existing behaviour
    ### Deprecated   — features to be removed in a future version
    ### Removed      — features removed in this version
    ### Fixed        — bug fixes
    ### Security     — vulnerability fixes
──────────────────────────────────────────────────────────────────────────── -->

## [Unreleased]

### Changed

- Without `server.auth`, cameras accept anonymous publishers from the engine's
  own machine only, as they already did with it. Readers see no change. To
  publish to a camera's path from another machine, set `server.auth` and publish
  with those credentials, or use the ingest.

## [0.14.0] - 2026-12-27

A test bench: scenarios of timed faults across cameras, run by the engine under
the same conditions each time, with a record of what every stream sent and what
every reader got.

Before upgrading: the engine now reads every running stream back on its own
machine to measure it. Set `control.stream_metrics: false` to turn that off.

### Added

- **What each reader gets, on the engine's own RTSP port.** The state of a
  capture camera's exact stream and of every faulted copy lists each reader in
  `connections`: its address, transport, connection time, the RTP packets and
  bytes sent, and the loss and jitter of its RTCP receiver reports, which the
  engine now reads over UDP and TCP (`null` for a reader that sends none).
  `clients` counts, by address, the disconnections and reconnections.
  Capability `reader-metrics`; see "Reader measures" in `docs/camera-model.md`.
- **The same for the readers of every other stream**, from MediaMTX, asked once
  a second: `readers`, `connections` and `clients` in the stream's state. It
  gives the packets lost, not the jitter.
- **What each stream really sends**, whatever serves it: codec, profile, size,
  frame rate, bitrate, keyframes and their interval, missing packets and
  timestamp jumps, in the stream's `metrics`. The engine reads every stream
  back on its own machine; `control.stream_metrics: false` turns it off.
  Capability `stream-metrics`; see "Stream measures" in `docs/camera-model.md`.
- **The last hour of these measures**, one sample a second for each stream and
  each reader, in memory: `GET /cameras/{id}/streams/{stream}/samples`, with
  `since` to get only what is new, and `sample` events with
  `GET /events?samples=true`. Capability `metric-samples`; see "Samples over
  time" in `docs/camera-model.md`.
- **Scenario files**: a timeline of faults across cameras (disconnect, restart,
  network faults, stall, reset). `vcam scenario check` and
  `POST /scenarios/check` say what each step would act on and when, and every
  reason why the scenario could not run on the engine.
  Capability `scenarios`; see `docs/scenarios.md`.
- **Scenario runs**: `vcam scenario run`, `status` and `stop`, and `/runs` in the
  v2 API. The engine plays the scenario, with or without its client, one at a
  time, records when each step really started and ended, and brings every stream
  back at the end, on a stop or when the engine stops. Capability
  `scenario-runs`.
- **Picture effects in a scenario**: `black`, `noise`, `freeze` and `degrade`
  change the picture of a stream while it plays. Its readers stay connected and
  lose no frame. The streams concerned are encoded for the time of the run: they
  start again as it starts, and once more as it ends.
- **The record of a run**: its steps as they happened, the measures of every
  stream and reader once a second, what was changed by hand, your notes, the
  configuration and the version of vcam, on disk until you delete it.
  `vcam scenario list`, `note`, `record` and `delete`; `/runs/{id}/record`,
  `/samples` and `/notes` in the v2 API. Capability `run-records`.
- **The same conditions in every run**: as a run starts, every camera that plays a
  file starts again from its beginning, and the time of the run starts 5 s later.
  The random faults of a `network` step repeat from run to run, from the `seed`
  of the scenario. `rewinds` in the run and its check names the streams that
  start again.
- **New readers turned away for a while**, those connected playing on: `refuse`
  (503, on a faulted copy or a stream served as captured) and `fail-auth` (401,
  on any stream). As steps of a scenario, as camera actions with a duration, and
  with `vcam camera refuse`, `fail-auth` and `accept`. Capability
  `reader-faults`; see "New readers turned away" in `docs/camera-model.md`.

### Changed

- **New network faults start their own pattern**: when the faults of a stream
  with a `seed` are edited, the readers already connected now get the pattern of
  the new values from its start, instead of going on with the old one.
- **The engine's own reads are no longer counted as readers** of a capture
  camera's exact stream: a thumbnail or a preview does not show in `readers` or
  `connections`, and what it gets late is not in `late_packets`.

### Fixed

- **`vcam run --port` and `--host` with a version 2 file.** The v2 API showed
  the port of the file, with streams that stayed `starting` although they
  played; thumbnails, measures and scenarios of these streams failed. A
  faulted copy read its stream at the address of the file, and never played. A
  camera sent back as it was read got the command line's port in the file.
- **`restart` on a capture camera restarts its exact stream.** It answered
  `running` and changed nothing: the readers stayed on the old playback. They
  are now disconnected, and the capture is loaded again and played from the
  start. A `stop` followed at once by a `start` had the same defect (#194).
- **A capture that could not be loaded is served once it can be.** When its file
  was missing for a moment (a volume not mounted yet), the stream stayed
  `failed` until someone restarted it. The engine now looks at the file again,
  at least every 30 seconds (#195).
- **MediaMTX killed in the middle of an answer to the engine no longer stops
  the engine**: the engine restarts it, as after any other crash.
- **A reader that vanishes leaves the engine's own RTSP port.** One over UDP
  that lost power or its network stayed connected, and was sent packets, until
  the engine stopped. Its connection is now probed and ended within a minute.
- **Stopping a camera whose source does not answer is immediate.** The engine
  waited for the end of the check of the source, about 5 s, and served no other
  request meanwhile. The same goes for a restart, a change of the camera and
  the stop of the engine.
- **A stopped camera stays stopped when its port or path changes**, as when
  anything else in it changes. It started again by itself.
- **A capture camera changed while it was stopped no longer leaves its server
  behind.** Once started again, its capture server was not watched by the
  engine, and kept `captures.port` after the engine stopped.

## [0.13.0] - 2026-12-23

Network faults: a copy of any version 2 stream with loss, delay, reordering,
a bandwidth cap or timed outages, beside the clean stream.

Before upgrading: vcam now needs Python 3.12 or later, and a reader over UDP
of a capture camera's exact stream gets its packets from ports `8700-8799`.
Publish them from a container, or open them in a firewall.

### Added

- **Network faults on a version 2 stream (`network`).** A stream with a
  `network` block gets a faulted copy on the engine's own RTSP port
  (`captures.port`): loss with bursts, delay and jitter, reordering,
  duplicates, a bandwidth cap with its queue, and timed outages (`stall`,
  `reset`), each reader with its own. The stream itself is untouched: adding,
  changing or removing the block restarts nothing, and a `PATCH` of fault
  values reaches the copy's connected readers without reconnecting them.
  Capability `network-faults`; `GET /urls` lists each copy with `kind:
  network`, `vcam list` shows them, and a stream's state reports the copy's
  readers and, per reader, the packets sent, dropped (those a slow TCP reader
  misses included, #181), duplicated and reordered, the queue and the outage.
  A version 1 file that sets `network` is refused (#162). The guide is
  [Network faults](docs/network-faults.md) (#163).

- **`captures.udp_ports`: a fixed UDP range for the engine's RTSP port.** A
  reader of a capture camera's exact stream that asks for UDP now gets its
  packets from a port of `captures.udp_ports`, `8700-8799` by default, instead
  of any free port, so a container or a firewall can open them. The image
  declares the range; publish it with `-p 8700-8799:8700-8799/udp`. MediaMTX's
  UDP ports never overlap it, and a new range restarts the capture cameras
  (#161).

### Fixed

- **A reader over TCP that pauses gets its stream back.** On the engine's own
  RTSP port, a reader of a capture camera's exact stream, or of a capture
  replay, that took nothing for half a second never got another packet, on a
  connection that stayed open. It now goes on where it was, and one that takes
  nothing for 10 seconds is disconnected, as MediaMTX does by default (#181).

- **Packets over TCP from the engine's own RTSP port leave at once.** On
  Linux, about 5 % of the packets of a capture camera's exact stream, or of a
  capture replay, reached a TCP reader some 40 ms late: the end of a frame
  waited for the reader to acknowledge its start (#163).

### Removed

- **Python 3.11 is no longer supported; vcam requires Python 3.12 or later.**
  A new `uv tool install` picks a suitable Python by itself. One made with
  Python 3.11 keeps it and refuses this version: install again with
  `--python 3.12`. Tests now run on the versions vcam ships with, 3.12 and
  3.14, and on the newest release, 3.15; 3.13 is expected to work and is not
  tested (#175).

## [0.12.1] - 2026-12-22

Two fixes, with no change to the API: a stream with no encoder runs with an
ffmpeg built without x264 or x265, and the default MediaMTX is one without
known HIGH vulnerabilities.

### Fixed

- **A stream with no `encoder` encodes with an ffmpeg that lacks the software
  encoder.** With an ffmpeg that does not list `libx264` or `libx265` (an
  LGPL build), such a stream is encoded as with `encoder: auto`: the usable
  hardware encoder, live and for a render on a clock, instead of failing with
  `render_failed` or when it starts. A plan names that encoder. With an ffmpeg
  that lists the software encoder nothing changes, and no detection runs for
  it (#159).

### Security

- Update the default MediaMTX download from `v1.22.1` to `v1.23.0`, built with
  Go 1.27.5 and `golang.org/x/net` `v0.65.0`. They fix five HIGH
  vulnerabilities the `v1.22.1` binary carries: CVE-2026-97044, CVE-2026-97048,
  CVE-2026-97049, CVE-2026-97050 and CVE-2026-97053 (#173).

## [0.12.0] - 2026-12-13

Two additions to the v2 control API for clients that add inputs by scanning,
each behind a capability of its own. Nothing changes for a client that does
not use them, except that a scan answer has a new `inputs` field and can now
name a camera saved by its address as `input`.

### Added

- **Listings to a depth** (capability `asset-depth`). `GET /assets` takes
  `depth`: `0` (the default) lists one directory as before, a number lists
  that many levels below it as well, and `all` the whole tree, in one
  answer. Paths stay relative to the root, the 1000-entry cap and
  `truncated` apply to the whole answer, and hidden entries and links out
  of the root stay out at every level; links to folders are listed but not
  walked. A deep listing also stops, with `truncated`, after reading 50,000
  names in subdirectories. `depth` without `root` is refused. Python
  client `assets(depth=…)`.
- **A scan names inputs saved by address** (capability `onvif-host-match`).
  `POST /inputs/scan` reports as `input` a saved input whose URL or ONVIF
  service is at the device's address when none has its UUID, so a camera
  saved by typing its address shows as saved. A new `inputs` field lists
  every saved input that is the device, UUID matches first. UUIDs match in
  any case and with or without `urn:uuid:`. When several devices answer
  from one address, a host match is listed in `inputs` only. With several
  inputs of one UUID, `input` is now the first in the file, not the last.
  `vcam inputs scan` shows the other inputs saved at a device's address
  beside the one it names.

## [0.11.0] - 2026-12-13

Upgrading from 0.10: three changes can affect a running setup. A version 2
stream with `video` settings and `mode: auto` is now re-encoded, and uses more
CPU. `vcam config migrate` refuses a v1 camera with such settings until it
picks `mode: transcode` or drops them. A `/api/v2` change that restarts a
scene's replay now needs `allow_disruption=true`. Each is under Changed.

### Added

- **Media paths** (capability `media-paths`). A plan's new `media_paths` list
  names the media path that serves each stream: `ffmpeg` (no clock), `clock`
  (synchronized publishers) or `capture` (the exact stream of a capture
  camera), and `vcam config plan` and `--dry-run` print it under each camera
  they change. `docs/camera-model.md` has one table of what each path
  supports, and a refusal on a clock points to it. Which differences stay
  and which are planned to close is in `docs/proposals/media-paths.md`.
- **Device cameras** (capability `device-cameras`): a sensor can read a
  camera of the engine's host as `source: device://<id>` (`kind: device`),
  opened with `avfoundation` on macOS and `v4l2` on Linux through the shared
  sensor pipeline, so one ffmpeg reads the device for a main and a sub
  stream. Devices are off until `devices: {enabled: true}`, which
  `PUT /devices` sets without sending the whole document. `GET /devices`
  lists the host's cameras without turning one on, `POST /devices/probe`
  lists a device's formats, and a sensor's `format` picks one. Device
  streams are always encoded, with `encoder: auto`, a keyframe every 2 s and
  a bitrate that follows their height. A device that delivers no frame
  within `source_timeout` (on macOS, an app without camera access) is killed
  and its streams wait with the new stream state `reason:
  device_unavailable`, as for a device that is not attached or refused.
  Python client `devices()`, `set_devices()` and `probe_device()`, and
  `vcam devices`.
  `VCAM_DEVICE_BACKEND=test` serves a test-pattern device for machines
  without a camera. See [Device cameras](docs/device-cameras.md).
- **Capture camera admission and loops.** Admission refuses a capture over
  `VCAM_MAX_CAPTURE_BYTES` with `capture_too_large`, and a capture with no
  video track for a camera with derived streams with `capture_no_video`.
  The state of an exact stream gives `loops`, the loops its timeline has
  completed.
- **Capture sensor field `track`.** It picks the track a capture camera's
  derived streams decode, by index or by the `a=control` it was recorded
  with, in place of the first video track. A missing, non-video or empty
  track is refused with `capture_no_video`. `vcam replay --list-tracks` now
  prints each track's recorded control.
- **Capture server settings `captures.host` and `captures.max_memory`.**
  `captures.host` sets the address the capture server listens on (default
  `server.host`); it also listens on loopback, so derived streams keep
  working. `captures.max_memory` (default `2GB`) caps the parsed captures it
  holds: plans report the estimate under `captures`, and admission refuses a
  change over the cap with `capture_memory_exceeded`.
- **`vcam config migrate --replays-to-cameras`** rewrites every `replays:`
  entry of a version 2 file as a capture camera with one exact `main` stream,
  keeping the replay's ID, and moves scene replays to the scene's cameras.
  It first lists what changes for readers (the capture port, the path
  `<id>/main`, one shared timeline, and a dropped `loop: false` or
  `rewrite_on_loop: false`), then writes only with `--yes`. It keeps the
  file's comments and the original as `<file>.replays.bak`. `--capture-port`
  moves the capture port when a camera or server holds it. When a running
  `vcam run --control` owns the file, the change is planned and applied
  through `/api/v2`.
- **Encoder detection** (capability `encoders`). The engine tests which
  encoders its ffmpeg can really use, VideoToolbox on macOS and NVENC on
  Linux included, with a short encode of a test pattern. `GET /api/v2/encoders`
  lists them, `POST /diagnostics/doctor` tests them again, and `vcam doctor`
  prints them, on this machine or on an engine.
- **`encoder: auto`** in a stream's `video` settings picks the usable hardware
  encoder for its codec, or the software one. A stream rendered on a clock
  keeps the software encoder. Plans name what `auto` resolves to (`encoders`)
  and warn with `encoder_unusable` when a named encoder failed its test
  (`warnings`); a stream's state names the encoder it runs (`encoder`).
- `encoders()` in the Python client.
- **Video files and captures as saved inputs (capability `file-inputs`).**
  An entry of `inputs` names either a `url`, as before, or a `path`: a
  video file or a capture, told by its extension. `GET /api/v2/inputs` gives
  every input a `kind` (`network`, `file` or `capture`), and a file or a
  capture also has `path`, `available`, `size` and `modified`; its
  `in_use_by` lists the sensors that play that file. A sensor plays a file
  input by its path, as before: `input://<id>` naming one is refused
  (`input_is_file`). The same four writes save, change and remove it, and
  none restarts anything. An input cannot change between `url` and `path`,
  and one whose path a sensor plays cannot be removed (`409 input_in_use`).
  `vcam inputs add ID --path FILE` saves one, and `vcam inputs list` shows
  the kind. An entry that is a file has `"url": null`, so a client that
  requires a string `url` skips it. See
  [Saved inputs](docs/camera-model.md#saved-inputs).
- **Thumbnails and previews (capability `input-previews`).**
  `GET /api/v2/inputs/{id}/thumbnail` answers with one JPEG frame, at most
  480 pixels wide, and `GET /api/v2/inputs/{id}/preview` with up to 6
  seconds of H.264 in an MP4 file, at most 640 pixels wide and 15 frames a
  second, without audio. `GET /api/v2/assets/thumbnail` and `/preview` do
  the same for a file under a media root, and `GET /api/v2/ingest/thumbnail`
  and `/preview` for an ingest feed. A network camera is read with its
  stored credentials; a capture is decoded from its H.264 or H.265 RTP
  packets. Results are kept in a small cache, with `ETag`, `Cache-Control:
  private` and `304` on `If-None-Match`; `refresh=true` makes them again.
  Requests share the probe workers and get `429 diagnostics_busy` with
  `Retry-After` when none frees. New codes: `feed_not_found`,
  `preview_unsupported` and `preview_failed`. The Python client gains
  `input_thumbnail()`, `input_preview()`, `asset_thumbnail()`,
  `asset_preview()`, `ingest_thumbnail()` and `ingest_preview()`. See
  [Thumbnails and previews](docs/camera-model.md#thumbnails-and-previews).
- **Thumbnails and previews of what a camera publishes (capability
  `camera-previews`).** `GET /api/v2/cameras/{id}/streams/{stream}/thumbnail`
  and `/preview` answer with a JPEG frame and a short MP4 clip, within the
  same limits, of the stream as its clients receive it: the engine reads its
  own published stream over loopback, on the camera port or, for an exact
  stream, the capture port, with the credentials the stream's readers need.
  Effects and the stream's own resolution show. The engine is one more
  reader of the stream while it reads. Results are kept for 30 seconds, as
  a live source's are, with the same `ETag`, `304` and `refresh=true`, and
  share the probe workers (`429 diagnostics_busy`). A stream that is not
  publishing now is `409 stream_not_publishing`, with `camera_status` and
  `stream_status` in `details`; a stream the camera does not have is
  `404 stream_not_found`. A video the engine's FFmpeg cannot decode is
  `422 preview_unsupported`, for every thumbnail and preview. The Python
  client gains `camera_thumbnail()` and `camera_preview()`.
- `scripts/sync_prototype/scale.py` measures how well a synchronized scene
  stays aligned at a given size, camera count and CPU load. The results for
  macOS and the Linux image are in
  [Synchronized playback](docs/synchronized-playback.md#scale-observations).

### Changed

- **`video` settings re-encode a stream without a clock.** In a version 2
  file, a stream with `mode: auto` (the default) and `video` settings is
  transcoded with them, as a clock and a capture camera already did. It used
  to copy an H.264 or H.265 file or a live source and silently ignore its
  `video` settings. Such a stream now uses the CPU of a transcode. A v1 file
  keeps the old behaviour, and `vcam config migrate` refuses such a camera
  until it sets `mode: transcode` or drops its `video` settings (#148).
- **Renders fall back to a hardware encoder.** With `encoder: auto`, a
  stream rendered on a clock (`sync-transcode`) takes the software encoder
  when it is usable, and otherwise the first usable hardware encoder for its
  codec, with the rate control of a live stream (bitrate headroom, no
  B-frames, fixed GOP). An ffmpeg without `libx264`, such as an LGPL build
  with only VideoToolbox, now renders instead of failing. When no encoder is
  usable, the render fails as `render_failed` with a reason that names the
  codec and the encoders tried, and a plan warns with the new code
  `encoder_unavailable`.
- **Behaviour change: a `/api/v2` change that restarts a scene's replay is
  disruptive.** A replay restarts with its scene when the scene forms,
  re-forms or dissolves. The plan now lists it as `restart` with the scene's
  `reason`, such as `scene lane re-forms`, adds that reason to `reasons` and
  is disruptive, as it already was for the scene's cameras. So a change to
  the only running camera of a scene with replays (editing its source,
  enabling, disabling or removing it) now needs `allow_disruption=true`:
  without it a write returns `409 disruption_required`, and
  `POST /config/apply` returns `409 disruption_not_acknowledged`. The
  CLI's `vcam camera` and `vcam config apply` commands ask for
  `--allow-disruption`. Before, the plan reported the replay as `none`, or
  `restart` without a reason, and the change applied without asking. A
  replay the change adds, edits or removes, or one that joins or leaves a
  running scene, still does not make the plan disruptive. When the
  whole engine restarts, a replay the change does not edit carries the
  engine's reason, as a camera does.
- Designs not built yet moved from `docs/` to `docs/proposals/`
  (recordings, destinations, media paths).
- Responses of the control API keep `Cache-Control: no-store`, except
  thumbnails and previews, which set their own. Clients on an allowed
  origin may send `If-None-Match` and read `Retry-After`.
- A stream that names a VideoToolbox encoder encodes with `-realtime 1 -bf 0`,
  and its `-maxrate` and `-bufsize` are 1.5x its bitrate: capped at the
  bitrate, VideoToolbox delivered about 70 % of it.
- Releases smoke-test and scan the Docker image before pushing it, and pull
  requests run lint and the Ubuntu tests; macOS tests run with each release.
  `scripts/preflight.sh` runs CI's checks locally (see
  [CONTRIBUTING](CONTRIBUTING.md)).

### Fixed

- A device camera on macOS sends frames with the times they were captured,
  1/30 s apart at 30 fps. avfoundation gives ffmpeg no frame rate, and the
  rate ffmpeg guessed made every frame's timestamp almost the same, so
  players froze or raced and `ffmpeg -t` never ended (#149).
- A `/api/v2` plan reports a replay the change adds or removes as `add` or
  `remove`, matched by replay ID, instead of `none`; `vcam config plan` prints
  it. A replay that changes its port or path, or is enabled or disabled, is
  `restart`. None of these make the plan disruptive.
- A negative NTP offset of 128 ms or less is applied with the right value.
  `adjtimex(ADJ_SETOFFSET)` was given the wrong nanosecond part, so -0.1 s
  moved the clock by -0.9 s.
- `--ntp-server` reports a small offset as applied, not slewed: it is
  applied at once. The log line no longer doubles the `+` sign of a positive
  offset.
- A media folder or file the engine is not allowed to read, by its
  permissions or by macOS privacy (Files and Folders), is refused with
  `403 asset_access_denied` on listing, probing, thumbnails and previews,
  instead of `404 asset_not_found`. The message points to the permissions and
  to where macOS gives access back. `GET /assets` gives each root `readable`,
  false for a root that is missing or refused.
- `POST /inputs/scan` and `vcam inputs scan` send the probe three times in
  the first second (twice to an address), with the same message ID, as SOAP
  over UDP repeats a datagram, so that one lost datagram no longer hides a
  camera. A camera that answers several probes is listed once.

## [0.10.0] - 2026-12-09

### Added

- **Media roots through the API (capability `asset-roots`).**
  `PUT /api/v2/assets/roots` with `{"roots": [...]}` replaces
  `control.media_roots`, so a client can add or remove a media folder
  without a whole configuration document. It takes `If-Match` and `dry_run`
  like a camera write and restarts nothing; cameras that play files under a
  removed root keep playing. The Python client gains `put_asset_roots()` and
  `assets()`. See [Assets](docs/camera-model.md#assets).
- **Simulator feeds (capability `ingest-feeds`).** `GET /api/v2/ingest`
  describes the ingest and lists the feeds the simulator publishes to it,
  each with the `source` to put in a sensor and the sensors that already
  read it. An `ingest` event says when a feed starts or stops publishing.
  `POST /api/v2/ingest/manifest` turns the simulator's `sim-streams.json`
  into version 2 cameras without creating them. `PUT /api/v2/ingest` turns
  the ingest on or changes its address, port or password, and
  `DELETE /api/v2/ingest` turns it off; both restart the engine, which the
  plan says. The Python client gains `ingest()`, `ingest_manifest()`,
  `put_ingest()` and `delete_ingest()`, and `vcam ingest` lists the feeds of
  a running engine. See
  [Simulator ingest](docs/camera-model.md#simulator-ingest).
- **Saved inputs (capability `network-inputs`).** A version 2 file can save
  network cameras under `inputs`, each with an ID, a URL, a username and
  password, and its other renditions. A sensor reads one with
  `source: input://<id>` and a stream reads a rendition with
  `input://<id>/<name>`, so a camera's address and password are written
  once. `GET`, `POST`, `PUT`, `PATCH` and `DELETE` under `/api/v2/inputs`
  manage them: responses never give the password, each input lists the
  sensors that read it, a change of address or password restarts those
  cameras and the plan names them, and an input a camera reads cannot be
  removed. An `input` event follows each change, and
  `POST /diagnostics/probe` accepts an `input://` source. The Python client
  gains `inputs()`, `input()`, `create_input()`, `replace_input()`,
  `patch_input()` and `delete_input()`, and the CLI gains
  `vcam inputs list`, `add` and `remove`; `vcam camera add input://ID`
  makes a camera with one stream per rendition. See
  [Saved inputs](docs/camera-model.md#saved-inputs).
- **ONVIF discovery (capability `onvif-discovery`).**
  `POST /api/v2/inputs/scan` sends one WS-Discovery probe, on request only,
  and lists the ONVIF cameras that answered, each with the saved input
  that has the same UUID; with an `address` it probes that host alone and
  then tries its usual device service URL. Answers from devices that are
  not ONVIF cameras, such as Windows PCs, are left out. A second scan while
  one runs is refused with `429 scan_busy`, and a probe the system refuses
  to send, as macOS does without local network access, with
  `503 scan_blocked`. `POST /api/v2/inputs/describe` reads a device's
  identity, its video profiles and their RTSP URLs, by service URL with a
  username and password, or by saved input with its stored ones, and
  returns a draft input to save: the largest profile as `url`, the others
  as renditions. Credentials go as a WS-Security password digest, or HTTP
  digest when the device asks for it, and are never stored, logged or
  returned. The Python client gains `scan_inputs()` and `describe_input()`,
  and the CLI gains `vcam inputs scan` and
  `vcam inputs describe SERVICE --username USER --save ID`. See
  [ONVIF discovery](docs/camera-model.md#onvif-discovery).

### Fixed

- A capture camera whose capture server cannot serve its capture is logged
  as `capture failed:` with the server's reason, no longer as `ready at`
  its URL.
- The engine starts its capture server and replays with the vcam it runs
  from, not the first `vcam` on `PATH`. With an older global vcam in
  `~/.local/bin`, an engine run from a venv or a worktree failed with
  `No such command 'capture-server'` and served no exact stream. A frozen
  (PyInstaller) engine now relaunches its own executable too.
  `vcam service install` still prefers the `vcam` on `PATH`.

## [0.9.0] - 2026-12-08

### Added

- **Per-camera credentials (camera model v2, phase 5a).** A v2 camera can set
  `auth: {username, password}`: readers of its streams log in with those
  credentials in place of `server.auth`, and each pair opens only its own
  camera, even on a shared port. Changing them restarts nothing: the media
  server's reader list changes in place, readers of a camera whose credentials
  are set or changed are disconnected, and plans list the camera under
  `credentials_changed`. `/api/v2` shows `auth` without its password and keeps
  the stored password when a client writes back what it read; capability
  `camera-credentials`. `vcam urls` and the run summary embed each camera's
  own credentials. Version 1 files cannot set them.

- **Capture cameras (capability `capture-cameras`).** A network capture
  (`.pcap`, `.pcapng`) is now a v2 sensor source next to video files and live
  URLs, so a recorded camera gets an ID, streams, credentials, actions and a
  place in scenes. Its exact stream replays the capture packet for packet on
  one shared capture port (`captures.port`, default 8600) at
  `rtsp://host:8600/<camera>/<stream>`, with one timeline for all readers.
  Streams with video settings, and every stream when the sensor has effects,
  are re-encoded from it and served on the camera's port. One
  `vcam capture-server` process serves every capture camera; a change to one
  camera restarts only its program, and a change to its credentials alone
  keeps its timeline and disconnects only the readers it locks out. Capture
  sensors take `sdp` and `speed`; `/api/v2` streams show `exact` and `port`.
  Capture cameras with re-encoded streams cannot join a scene yet. The Docker image exposes 8600. `replays:` is unchanged. See
  [Capture cameras](docs/capture-cameras.md).

### Fixed

- `vcam urls` and `GET /api/v1/urls` no longer fail with `internal_error`
  against an engine running a `version: 2` file. v1 names each stream by its
  path, such as `gate/main`, and the links' `name` now accepts such paths.
- The README and the error for a missing `scapy` no longer suggest
  `pip install vcam`: vcam is not on PyPI, and the `vcam` package there is an
  unrelated project. The README shows how to install from a release wheel.

## [0.8.0] - 2026-12-06

### Added

- **Camera model v2.** A `version: 2` configuration file describes
  cameras with several sensors and streams, scenes and replays. See
  [docs/camera-model.md](docs/camera-model.md). Version 1 files keep working
  unchanged.
  - A camera can have several sensors, such as visible and thermal, and several
    streams, such as main and sub. Each stream is published at its own path,
    `<camera>/<stream>` by default.
  - The streams of a file camera with more than one source share one clock and
    stay frame-locked. A scene puts several cameras on one clock.
    `sync_sensors: false` runs every stream independently.
  - `vcam config migrate [--dry-run]` rewrites a version 1 file as version 2.
    It keeps every RTSP URL, keeps the original as `<file>.v1.bak`, and refuses
    to write unless the result serves exactly the same cameras.
- **Control API v2** at `/api/v2`, next to v1. `GET /api/v1/status` lists the
  versions in `api_versions`, and `GET /api/v2/status` lists the capabilities
  the engine supports. `/api/v2` and `version: 2` files are stable: later
  releases only add to them, under new capabilities, and clients follow the
  [compatibility rules](docs/camera-model.md#compatibility).
  - Read cameras, scenes, replays and stream URLs, and follow their changes on
    `/api/v2/events`.
  - Create, edit and delete cameras and scenes. Edits keep the file's comments.
    Every change can be previewed with `dry_run=true`. A change that restarts
    more than it edits needs `allow_disruption=true`. The plan says why each
    camera restarts, such as `scene lane forms`, `re-forms` or `dissolves`.
  - A rejected media file returns `422 admission_failed` with one reason code
    for each camera, sensor and stream that failed.
  - Start, stop or restart one camera's clock, a whole scene, or a single
    camera inside a running scene, while everything else keeps playing. A
    stopped clock or scene member stays stopped across engine restarts until
    it is started again.
  - Browse media without filesystem access (capability `assets`).
    `control.media_roots` names the directories a client may list; a change to
    it needs no restart. `GET /api/v2/assets` lists the roots, or one directory
    of one root with each file's size, modification time and the `source` to
    put in a camera. `POST /api/v2/assets/probe` reports a video file's media
    details and whether it can play on a camera clock or in a scene. Paths
    outside a root, hidden entries and symbolic links leaving the root are
    refused or left out.
  - A scene change on an engine without PyAV fails with
    `501 capability_unavailable` naming `vcam[sync]`.
- **A Python client and CLI for control API v2.**
  - `ControlClientV2` (`vcam.control_client_v2`) has one method per resource
    and action, discovers whether the engine serves v2, and returns dry-run and
    disruption plans. Reads and completed changes record the config revision
    (`seen_revision`), so a change can be made against exactly what was read.
  - Changes are safe to resend: each takes an `idempotency_key`, and resending
    it returns the original operation. A key whose operation the engine no
    longer keeps is refused (`409 idempotency_key_expired`) rather than run
    twice. Writes wait up to 60 s for an answer; a write with no answer fails
    with `outcome_unknown`. A failed operation raises `OperationFailed`.
  - On an engine that serves v2 and owns a `version: 2` config, `vcam camera`
    and `vcam config` use `/api/v2`: cameras by ID, `--dry-run` and
    `--allow-disruption` on changes. A change is sent against the revision the
    command read, so a concurrent edit fails instead of being overwritten.
  - A new `vcam scene` group lists, sets, removes, starts, stops and restarts
    scenes. `vcam status` shows the API versions the engine serves and counts
    v2 cameras and their streams. If the config file on disk cannot be read,
    the CLI warns and falls back to v1 instead of failing.
- `vcam replay --shared-timeline` (with `--loop` and `--rewrite-on-loop`)
  plays one looping timeline for every reader. A reader that joins late starts
  at the next keyframe and gets the same packets as the others.
- A replay can be a member of a scene (or a v1 `sync_group`), playing the
  scene's timeline so it never drifts from the cameras (capability
  `replay-scenes`). Replays join or leave a running scene without re-forming
  it. A scene whose members' loop lengths differ by more than one frame, or
  whose capture is too short, is rejected as `loop_period_mismatch` or
  `loop_too_short`, naming the replay. `POST /api/v2/assets/probe` also
  describes `.pcap` and `.pcapng` captures: tracks, loop length, frame
  interval and the keyframes late readers can join at.
- A stream on a camera clock or in a scene can be transcoded, and its sensor
  can have an effect (capability `sync-transcode`). vcam renders the stream
  once into an H.264 file with the source's frame rate and frame count, and
  plays it on the clock, frame-locked, using no CPU for encoding while it
  plays.
  - Clock streams accept `mode: transcode`, `resolution`, `bitrate`, `gop`
    and an H.264 `encoder`. Sensors accept `noise`, `degraded`, `blackout`
    and custom filters. `video.fps`, H.265 and the effects that change timing
    (`frozen`, `stutter`, `flaky`) are still refused.
  - Renders are cached in the vcam cache directory and shared by streams with
    the same settings. A render unused for 30 days is deleted after the next
    new render. In Docker, a named volume on `/home/vcam/.cache/vcam/renders`
    keeps them across containers ([Docker](docs/docker.md#keeping-renders)).
  - A change is rendered before anything restarts. A failed render is
    rejected as `render_failed`, and a filter that drops frames as
    `frame_count_mismatch`, naming the stream.
- The `vcam` package ships `py.typed`, so type checkers see its annotations.

### Changed

- Applying a configuration change restarts only what it affects. Editing a
  camera with its own clock restarts that camera; changing a scene re-forms
  that scene on a new epoch; changing a replay restarts that replay. Only
  server and ingest settings still restart the whole engine. Plans from v1 and
  v2 report the scoped footprint.
- Version 1 camera writes, `vcam add` and v1 config plans return
  `409 config_version_mismatch` on a version 2 file instead of rewriting it in
  version 1 format.
- The streams of a sensor outside a clock run as one ffmpeg with one output per
  stream: one read, one decode and, for a live source, one upstream session.
  A 1080p25 sensor with a copy main and two transcoded streams used 12–38 %
  less CPU and about half the memory. Editing or stopping one of those streams
  restarts or stops the sensor's other streams.
- Waiting for an operation polls every 0.2 s at first, then backs off to once a
  second.
- The Docker image runs on Python 3.14 instead of 3.12.
- The `sync` and `prototype` extras use PyAV 18.1 (previously 17.1). The other
  locked dependencies are updated to their latest releases.

### Removed

- Support for Python 3.10, which reached end of life on 1 October 2026.
  vcam now requires Python 3.11 or later and is tested on 3.11 through 3.15.

### Fixed

- A YAML key holding a mapping or a list is reported as invalid YAML instead of
  a traceback.
- An action on one camera no longer reports every camera and stream on the same
  server as `unknown` and then reports them again. Only a publisher that was
  replaced is `unknown` until MediaMTX is read again; the others keep their
  state and send no event.

### Security

- Update the default MediaMTX download from `v1.21.4` to `v1.22.1`. It applies
  legacy path credentials to the matched path, so a catch-all path cannot
  override a more specific one, and rejects credentials in RTSP redirect URLs.

## [0.7.0] - 2026-11-25

### Added

- `vcam run --control` starts an authenticated HTTP API for managing cameras
  and watching engine events. The CLI can add, edit, start, or stop an
  individual camera without restarting the other streams. Install `vcam[control]`
  to enable the server; ordinary runs open no control listener.

### Changed

- The `sync` and `prototype` extras now require PyAV 17.1 or later in the
  17.x series (previously 16.x). The `replay` extra now requires Scapy 2.8
  or later. Neither library is required by the base CLI.

### Fixed

- MediaMTX readiness checks no longer route loopback API calls through
  `HTTP_PROXY`/`ALL_PROXY` environment proxies.

### Security

- Update the default MediaMTX download from `v1.20.1` to `v1.21.4`, which
  includes `golang.org/x/net` `v0.62.0`.

## [0.6.0] - 2026-10-09

### Added

- Live RTSP/TCP and UDP sources with low-latency, timeout-bounded input,
  clean-stream copy forwarding, per-camera faults and source-outage recovery.
- `waiting-for-source` health state, credential-redacted live sources, and an
  opt-in synthetic stream contract test covering format, CPU and recovery.

## [0.5.0] - 2026-10-06

### Added

- Synchronized playback application tests now map RTCP Sender Reports and RTP
  timestamps back to decoded fixture frames across baseline and publisher
  recovery, and verify cross-camera scene-start alignment within one frame.

### Changed

- Clarify that native Linux containers share the host kernel clock and that
  granting `CAP_SYS_TIME` can affect the host; clock adjustment is safe only
  in an isolated VM or when changing the host clock is explicitly intended.

---

## [0.4.1] - 2026-10-05

### Changed

- Update the Ruff development dependency from 0.16.8 to 0.16.9 (#24).
- Update the Docker Hub description GitHub Action from v4 to v5 (#21).
- Retain the synchronized H.264 playback integration released in 0.4.0.

---

## [0.4.0] - 2026-10-05

### Added

- Opt-in synchronized H.264 copy playback through `sync_group` in the VCAM
  package, configuration and supervisor. Compatible constant-frame-rate assets
  share a monotonic scene clock across loops and recover isolated publishers at
  admitted IDR points without restarting healthy peers.
- Source admission, bounded indexing, startup barriers, progress watchdogs and
  per-member synchronization health diagnostics. Install `vcam[sync]` for the
  optional Python backend; Docker includes it.
- Controlled 44-second application tests covering ten scene wraps, late joins,
  reconnects, B-frame worker exits and suspended-worker recovery. The decoded
  receipt spread gate remains 33.333 ms; this is not a universal skew SLA.

### Changed

- README reorganized as a landing page with dedicated configuration, Docker,
  service and testing guides.

### Fixed

- Synchronized worker shutdown uses isolated command pipes instead of shared
  stop-event locks that could deadlock after a worker was killed.
- Startup readiness waits continue servicing active synchronization groups.
- Diagnostic telemetry is drained before watchdog evaluation and final evidence
  collection.

Controlled local application tests and Docker runtime smoke passed.
Representative workloads, networks and deployment environments require
separate qualification; these results are not a universal synchronization SLA.

---

## [0.3.1] - 2026-09-24

### Fixed

- Replay now matches UDP RTP packets against the source and destination
  endpoints negotiated in the RTSP handshake, preventing unrelated
  colliding-port traffic from contaminating a track.
- `SETUP` requests for an unknown track URI now return `404` instead of
  silently configuring the first track.

---

## [0.3.0] - 2026-09-15

### Added

- Optional Toxiproxy Docker Compose profile for TCP network chaos testing,
  including runtime latency, bandwidth, timeout, and disconnect scenarios.
- `vcam doctor` reports the optional Toxiproxy CLI or API when available.

---

## [0.2.0] - 2026-08-30

### Added

- `vcam replay` serves a captured RTSP/RTP session back byte for byte, over
  interleaved TCP or UDP, preserving the original payloads and inter-packet
  timing. Captures are recorded with `tcpdump`; see docs/capture-replay.md for the workflow.

### Changed

- The capture size limit is now 256 MB, down from 512 MB. Loading a capture
  costs about 6x the file size in memory at roughly 15 MB/s, so the old limit
  quietly allowed a ~3 GB resident set. The refusal message states the memory a
  load would need.
- Replay warns when the host could not keep pace with the capture. Late packets
  were counted but never reported, and absolute deadlines keep the stream in
  sync regardless, so the operator had no way to see it.

### Fixed

- `--sdp` descriptions were modified in place while a capture was being
  matched, dropping any media block the capture had no stream for.
- `vcam --version` reported the wrong version. It was hardcoded in
  `vcam/__init__.py` and had drifted two releases behind `pyproject.toml`; it is
  now read from the installed distribution.
- `ReplayServer.shutdown()` could return while a reader was still being sent
  RTP. Two separate races: callers of `stop_player` after the first returned
  without waiting, and a connection was unregistered before it was closed, so
  shutdown could not see it.
- A capture played with `--no-loop` never hung up when it ran out, leaving
  clients waiting on a silent connection.
- The MediaMTX API port preflight probed `0.0.0.0` while MediaMTX binds
  `127.0.0.1`, so a taken port looked free and startup failed later with a
  message blaming the RTSP port.

### Security

- Container security updates were being served from a stale build cache, so
  `apt-get upgrade` had frozen at the packages current when the cache was
  written. The layer is now keyed on the build date and refreshes daily.

---

## [0.1.4] - 2026-08-26

### Added

- `vcam generate` — interactive wizard that scans a directory for video files
  and guides the user through building a `cameras.yaml` without writing YAML by
  hand. For each discovered file it asks whether to include it, confirms or
  overrides the camera name (auto-derived from the file stem), probes the file
  with ffprobe to recommend `copy` vs `transcode`, and accepts a start offset.
  Server settings (RTSP port, optional auth) are collected at the end. Supports
  `--scan <dir>` to target a specific folder and `--force` to overwrite an
  existing config.

---

## [0.1.3] - 2026-08-25

### Added

- Repository governance baseline for public collaboration with low maintainer
  overhead:
  - MIT `LICENSE`
  - `CONTRIBUTING.md` with scope boundaries and issue-first policy
  - `CODE_OF_CONDUCT.md` (Contributor Covenant 2.1)
  - GitHub issue templates for bug reports and feature requests
  - pull request template with focused review checklist
  - stale workflow to auto-manage inactive issues/PRs
- README badges and a contribution policy summary to improve discoverability and
  set contribution expectations on the landing page.

---

## [0.1.2] - 2026-08-25

### Added

- Demo entrypoint for zero-config Docker usage:
  `scripts/entrypoint.sh` now auto-generates a ready-to-run `cameras.yaml` from
  mounted sample videos when no config is provided, so container users can start
  streaming with minimal setup.

### Changed

- Bump GitHub Actions to current majors via Dependabot (#5):
  `actions/checkout` v4 -> v7, `actions/upload-artifact` v4 -> v7,
  `actions/download-artifact` v4 -> v8, `astral-sh/setup-uv` v5 -> v7,
  `docker/setup-qemu-action` v3 -> v4, `docker/setup-buildx-action` v3 -> v4,
  `docker/login-action` v3 -> v4, `docker/build-push-action` v6 -> v7,
  `docker/metadata-action` v5 -> v6, `softprops/action-gh-release` v2 -> v3.
- Bump `typer` 0.27.0 -> 0.27.1 via Dependabot (#3). This also raised the
  declared floor from `typer>=0.12` to `typer>=0.27.1`.

---

## [0.1.1] - 2026-08-25

### Security

- Bump the bundled MediaMTX from `v1.19.3` to `v1.20.1`. The v1.19.3 binary was
  built with Go 1.26.5 and carried 9 fixable HIGH advisories in the Go standard
  library (CVE-2026-39821, -33818, -46600, -56853, -56858, -56859, -56860,
  -56862) plus CVE-2026-71556 in `go-git`; v1.20.1 is built with Go 1.26.6.
- Runtime image: `apt-get upgrade` during build so `trixie-security` updates
  published after the base image was cut are picked up.
- Runtime image: remove `perl-base`. Nothing in the image needs it (ffmpeg and
  CPython both verified working without it) and it shipped CVE-2026-12087,
  -13221 and -48959, none of which have a fixed package in Debian trixie.
- Runtime image: uninstall `pip` after the wheel is installed. It is unused at
  runtime and carried 7 known advisories.
- CI: Docker builds now run with `pull: true` so a cached stale base image
  cannot silently reintroduce patched vulnerabilities.

  Net effect: fixable CRITICAL/HIGH findings in the published image drop from
  9 to 0.

  Known accepted risk: `libcjson1` CVE-2026-67215 / -29036 / -67216 remain.
  The package is a hard dependency of `librist4`, which Debian's (and Alpine's)
  `ffmpeg` is linked against, so it cannot be removed without a custom ffmpeg
  build. No fixed version is available upstream.

### Added

- `.github/dependabot.yml` — weekly update checks for uv, Docker and GitHub
  Actions dependencies.
- CI now fails on *fixable* CRITICAL/HIGH image vulnerabilities via Trivy.
  Unfixable findings are ignored so the pipeline is not permanently blocked.
- Publish wheel to GitHub Packages (PyPI registry) on every release.
  (Removed later in this same release — see Fixed.)
- Push `konekuto/vcam:main` to Docker Hub on every merge to `main`.

### Fixed

- CI: pinned the Trivy scan step to `aquasecurity/trivy-action@v0.36.0`; the
  previously referenced `@0.28.0` was missing the `v` prefix and could not be
  resolved, failing every Docker build job.
- CI release pipeline: removed the "Publish to GitHub Packages" job. GitHub
  Packages has no PyPI registry (only npm, RubyGems, Maven, Gradle, Docker and
  NuGet), so `https://pypi.pkg.github.com/...` always returned 404. Because
  `release` declared `needs: [build, publish, docker]`, that failure skipped
  the "Create GitHub Release" job and blocked every release. The wheel and
  sdist are still attached to the GitHub Release as assets.
- CI release pipeline: fixed duplicate workflow content causing YAML parse error.
- CI release pipeline: release body now written via Python to avoid shell
  interpolation of backtick-quoted text in CHANGELOG entries.
- CI: Docker Hub push jobs now reference the `dockerhub` environment so
  `DOCKERHUB_USERNAME` / `DOCKERHUB_TOKEN` secrets are correctly injected.


---

## [0.1.0] - 2026-08-25

### Added

- `vcam run` — start one or more looping RTSP cameras from local video files,
  multiplexed over a single port via MediaMTX (auto-downloaded, SHA-256 verified).
- `vcam init / add / list / urls / show` — configuration file management
  (`cameras.yaml`).
- `vcam probe` — inspect a video file and show which stream mode `auto` would pick.
- `vcam doctor` — check that ffmpeg, ffprobe and MediaMTX are present.
- `vcam install-server` — pre-fetch the MediaMTX binary into the local cache.
- `vcam service install / start / stop / status / uninstall / logs` — register
  the stack as a **systemd user unit** (Linux) or **launchd LaunchAgent** (macOS),
  no root required.
- `python -m vcam` entry-point so service units work even when `vcam` is not on
  the system `PATH`.
- Fault-simulation modes: `noise`, `degraded`, `frozen`, `blackout`, `flaky`,
  `stutter` (useful for testing downstream analytics pipelines).
- Linux `aarch64` support (downloads the `linux_arm64` MediaMTX build).
- macOS Apple Silicon support with Rosetta detection.

---

<!-- version diff links ────────────────────────────────────────────────────── -->
[Unreleased]: https://github.com/antowan/vcam/compare/v0.14.0...HEAD
[0.14.0]: https://github.com/antowan/vcam/compare/v0.13.0...v0.14.0
[0.13.0]: https://github.com/antowan/vcam/compare/v0.12.1...v0.13.0
[0.12.1]: https://github.com/antowan/vcam/compare/v0.12.0...v0.12.1
[0.12.0]: https://github.com/antowan/virtual-rtsp-camera/compare/v0.11.0...v0.12.0
[0.11.0]: https://github.com/antowan/virtual-rtsp-camera/compare/v0.10.0...v0.11.0
[0.10.0]: https://github.com/antowan/virtual-rtsp-camera/compare/v0.9.0...v0.10.0
[0.9.0]: https://github.com/antowan/virtual-rtsp-camera/compare/v0.8.0...v0.9.0
[0.8.0]: https://github.com/antowan/virtual-rtsp-camera/compare/v0.7.0...v0.8.0
[0.7.0]: https://github.com/antowan/virtual-rtsp-camera/compare/v0.6.0...v0.7.0
[0.6.0]: https://github.com/antowan/virtual-rtsp-camera/compare/v0.5.0...v0.6.0
[0.5.0]: https://github.com/antowan/virtual-rtsp-camera/compare/v0.4.1...v0.5.0
[0.4.1]: https://github.com/antowan/virtual-rtsp-camera/compare/v0.4.0...v0.4.1
[0.4.0]: https://github.com/antowan/virtual-rtsp-camera/compare/v0.3.1...v0.4.0
[0.3.1]: https://github.com/antowan/virtual-rtsp-camera/compare/v0.3.0...v0.3.1
[0.3.0]: https://github.com/antowan/virtual-rtsp-camera/compare/v0.2.0...v0.3.0
[0.2.0]: https://github.com/antowan/virtual-rtsp-camera/compare/v0.1.4...v0.2.0
[0.1.4]: https://github.com/antowan/virtual-rtsp-camera/compare/v0.1.3...v0.1.4
[0.1.3]: https://github.com/antowan/virtual-rtsp-camera/compare/v0.1.2...v0.1.3
[0.1.2]: https://github.com/antowan/virtual-rtsp-camera/compare/v0.1.1...v0.1.2
[0.1.1]: https://github.com/antowan/virtual-rtsp-camera/compare/v0.1.0...v0.1.1
[0.1.0]: https://github.com/antowan/virtual-rtsp-camera/releases/tag/v0.1.0
