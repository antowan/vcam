# Input catalog (camera model v2)

> **Status: partly implemented.** Setting the media roots through the API
> (`asset-roots`), simulator feeds (`ingest-feeds`), saved inputs
> (`network-inputs`), ONVIF discovery (`onvif-discovery`), files and
> captures as saved inputs (`file-inputs`) and thumbnails and previews
> (`input-previews`) are implemented in the engine; the rest is proposed
> (see [Implementation status](#implementation-status)). It adds to the
> [camera model v2](camera-model.md) under six new capabilities,
> `asset-roots`, `ingest-feeds`, `network-inputs`, `onvif-discovery`,
> `file-inputs` and `input-previews`, following its
> [compatibility rules](camera-model.md#compatibility): new optional fields,
> new endpoints, a new source scheme, no change to existing behaviour. It also
> places two designs that each cover one input,
> [capture cameras](capture-cameras.md) and
> [device cameras](device-cameras.md), in one plan.

## Implementation status

Implemented:

- **`asset-roots`.** `PUT /assets/roots`, described in
  [Assets](camera-model.md#assets), and `put_asset_roots()` and `assets()`
  in the Python client.
- **`ingest-feeds`.** `GET /ingest`, `POST /ingest/manifest`, `PUT /ingest`,
  `DELETE /ingest` and the `ingest` event, described in
  [Simulator ingest](camera-model.md#simulator-ingest); `ingest()`,
  `ingest_manifest()`, `put_ingest()` and `delete_ingest()` in the Python
  client; and `vcam ingest`. Four points differ from the first proposal
  and are marked below: the two writes, feeds listed while a camera reads
  them, the address a manifest camera reads, and the `host` query of an
  ingest that listens on every interface.

- **`network-inputs`.** The `inputs` section of a version 2 file, the
  `input://` source, the six `/inputs` endpoints and the `input` event,
  described in [Saved inputs](camera-model.md#saved-inputs); `inputs()`,
  `input()`, `create_input()`, `replace_input()`, `patch_input()` and
  `delete_input()` in the Python client; and `vcam inputs list`, `add` and
  `remove`. The points that differ from the first proposal are marked
  below, the main one being that the scan and the lookup moved to a
  capability of their own.
- **`onvif-discovery`.** `POST /inputs/scan`, `POST /inputs/describe` and
  the `scan_busy`, `scan_blocked` and three `onvif_` codes, described in
  [ONVIF discovery](camera-model.md#onvif-discovery); `scan_inputs()` and
  `describe_input()` in the Python client; and `vcam inputs scan` and
  `describe`. It is tested against a fake device on loopback, and the scan
  against one real camera (see [Findings](#findings)); the lookup against
  real cameras is not finished (#113).
  The points that differ from the first proposal are marked below.
- **`file-inputs`.** An entry of the `inputs` section with a `path` in
  place of a `url`, for a video file or a capture, and the read-only
  fields `kind`, `available`, `size` and `modified`, described in
  [Saved inputs](camera-model.md#saved-inputs); the same Python client
  methods; and `vcam inputs add ID --path FILE`. It was not in the first
  proposal (see [Saved files and captures](#saved-files-and-captures)).
- **`input-previews`.** A thumbnail and a short clip of an input, a media
  file and an ingest feed, six `GET` endpoints described in
  [Thumbnails and previews](camera-model.md#thumbnails-and-previews), and
  six methods of the Python client that return bytes. It was not in the
  first proposal either (see [Thumbnails and previews](#thumbnails-and-previews)).

Not implemented yet:

- **The hardware check**: the scan and the lookup against real cameras of
  two vendors (#113).

Clients follow each engine release. This document describes what they
get from the API ([Clients](#clients)), not how they show it.

## Goal

A user who creates a virtual camera picks its input from what the engine can
reach, instead of typing a path or a URL. Each kind of input is found in its
own way, and all of them end as a sensor `source`:

| Input | Found by | Sensor `source` | Engine support in 0.8.0 |
| --- | --- | --- | --- |
| Video file | Listing the engine's media roots | `media/gate.mp4` | Plays and is listed; roots are set by hand |
| Network capture | Listing the engine's media roots | `media/lobby.pcap` | Listed and probed; plays only as a `replays:` entry. A sensor source from 0.9.0 |
| Simulator feed | Listing what publishes to the engine's ingest | `rtsp://127.0.0.1:8654/sim/…` | Plays as a relay; nothing lists the feeds |
| Network camera | ONVIF discovery, or an address | `input://north-gate` | Plays as a relay from a typed URL; no discovery |
| Local device | Listing the cameras of the engine's host | `device://…` | Not supported |

The catalog gives a client every input the engine can reach, so that it can
list them in one place and offer them as sources in a camera editor.

Out of scope:

- Uploading files through the API. It stays an
  open question of the model (#121).
- ONVIF device emulation, where vcam answers as an ONVIF camera. That is the
  opposite direction (see [Alternatives considered](#alternatives-considered)).
- PTZ, events and audio of discovered cameras. Discovery reads stream URLs
  only.
- Ground truth and timing metadata of the simulator. vcam relays its video.

## How it works

- **The engine finds inputs, clients show them.** An input must be
  reachable from the engine's host: a file on its disk, a camera on its
  network, a device on its USB bus. A client may run on another machine,
  in a browser that can do none of this. So every listing is an engine
  endpoint, and a client connected to a remote engine shows that engine's
  inputs.
- **One endpoint per kind, each behind a capability.** Files, feeds, network
  cameras and devices are found by different means and fail in different
  ways. A client may merge them into one list and hides a kind whose
  capability is missing.
- **Nothing is found in the background.** The engine lists files and feeds
  when asked, scans the network only on a request, and opens a device only
  for a running camera.
- **A listed input gives the value to put in `source`.** The camera, sensor
  and stream model does not change. Only saved network cameras are
  referenced by ID, because they hold credentials
  (see [Network cameras](#network-cameras)).
  - *As implemented:* a video file or a capture can be saved by name too
    (`file-inputs`), so one list holds every registered input. A camera
    still plays it by its path.

## What existed before this proposal (0.8.0)

Checked on the 0.8.0 release, on `main`, and on the unmerged branches named
below, before any part of this proposal was implemented.

| Input | Engine | Catalog |
| --- | --- | --- |
| Video file | `file` sensor | `GET /assets` and `POST /assets/probe` over `control.media_roots` (capability `assets`) |
| Network capture | `replays:` entries, read-only in the API. As a sensor source: shipped in 0.9.0 (capability `capture-cameras`) | `/assets` lists and probes `.pcap` and `.pcapng` |
| Simulator feed | `ingest` section: a separate MediaMTX the simulator publishes to, and cameras that relay it | `vcam import-sim` reads the simulator's manifest; CLI only, writes a version 1 file |
| Network camera | Relay of `rtsp://` and `udp://` URLs | None |
| Local device | None before 0.11.0. Now a `device` sensor ([Device cameras](device-cameras.md), capability `device-cameras`) | `GET /devices`, `POST /devices/probe` |

Two findings shape the plan:

- **Files need no scanner.** The engine reads its media roots on each
  request, so a file copied into a root is listed at once, and a change of
  roots needs no restart. What is missing is a way to set the roots
  through the API.
- **The simulator's protocol is already fixed.** It publishes RTSP over TCP
  to the engine's ingest and describes its cameras in `sim-streams.json`
  (schema `eais-sim-streams/1`); see
  [Live sources and simulator ingest](configuration.md#live-sources-and-simulator-ingest).
  The engine tests this with a synthetic publisher, not with the Unity
  build.

## Video files

Capability `asset-roots`. Listing and probing stay as they are
([Assets](camera-model.md#assets)).

- **Setting the roots.** `PUT /assets/roots` with `{"roots": ["media",
  "/srv/vcam/clips"]}` replaces `control.media_roots`. It is a configuration
  change: it takes `If-Match` and `dry_run`, goes through the plan and
  restarts nothing. The roots are validated as in the file, with at most 64
  roots of at most 1024 characters each.
- **A root that does not exist** is accepted, and listed as unavailable. The
  folder can be created or mounted afterwards.
- **Removing a root** changes what is listed, not what plays. A sensor
  source is a path, so cameras that use files under a removed root keep
  playing.
- **Access.** A client that holds the control token can already apply a
  configuration with any root, so the endpoint gives it nothing new. Roots
  stay the only directories the API lists or probes.

Before `asset-roots`, the roots change only through a whole configuration
document (`/config/plan` and `/config/apply`) or by editing the file.

## Network captures

Nothing to add. [Capture cameras](capture-cameras.md) makes a capture a
sensor source (capability `capture-cameras`), and `/assets` already lists
and probes captures. The engine part shipped in 0.9.0; its
[implementation status](capture-cameras.md#implementation-status) lists
what is still to come.

## Simulator feeds

Capability `ingest-feeds`. The tollgate simulator (a Unity real-time 3D
engine) publishes each of its cameras to the engine's ingest:

```text
simulator ── RTSP/TCP ──▶ rtsp://sim:<password>@host:8654/sim/<camera-id>   ingest (MediaMTX)
camera sensor source      rtsp://127.0.0.1:8654/sim/<camera-id>             relayed like any live URL
```

- **`GET /ingest`** describes the ingest and what publishes to it now:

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

  `feeds` comes from the ingest server's path list, which the engine
  already reads for its own cameras (`MediaMTXClient.list_paths`). `source` is
  the value to put in a sensor. The password is never returned. Without an
  `ingest` section the answer is `{"enabled": false, "feeds": []}`.
  - *As implemented:* a feed that a camera reads is listed even while it
    does not publish, with `ready: false`, so a client can show which feed
    a waiting camera is waiting for.
  - *As implemented:* an ingest that listens on every interface has no
    address of its own. `GET /ingest?host=` takes the address the simulator
    reaches the engine at, as `GET /urls` does, and uses it in `publish_url`.
- **Resolution and frame rate** of a feed come from
  `POST /diagnostics/probe` with its `source`, as for any live URL.
- **Events.** An `ingest` event, `{id, ready}`, says when a feed starts or
  stops publishing.
- **Manifest.** `POST /ingest/manifest` takes the content of
  `sim-streams.json` and returns the version 2 cameras it describes, one
  sensor and one `main` stream each, with the manifest's resolution, frame
  rate and codec as `video` settings. It creates nothing: the client sends
  the cameras it keeps to `POST /cameras`. It uses the validation of
  `vcam import-sim`.
  - *As implemented:* the manifest's `ingest_url` is the address the
    simulator publishes to, which the engine cannot always read (a
    container name, or the engine's address on the network, where only
    loopback may read without a password). A camera whose `ingest_url` is
    `sim/<id>` on this engine's ingest port gets the feed's `source`
    instead. Other URLs are kept.
- **A feed that is not publishing** can be used. Its camera is
  `waiting-for-source` and connects when the simulator starts, as a relay
  does today.
- **Turning the ingest on** is a configuration change (`ingest: {}`). Today
  it restarts every camera, and the plan says so.
  - *As implemented:* `PUT /ingest` makes that change, and `DELETE /ingest`
    undoes it. The first proposal had no write: a client would send a whole
    configuration document. It cannot, because the document it reads has
    its passwords redacted. `PUT /ingest?dry_run=true` with `{}` is the
    plan a client shows before turning the ingest on.

A simulator camera is a live relay: it has no timeline and cannot join a
scene. The simulator keeps its own cameras in step.

## Network cameras

Three parts: inputs saved in the configuration (capability
`network-inputs`), then a scan that finds ONVIF devices and a lookup that
reads a device's stream URLs (capability `onvif-discovery`).

*As implemented:* the first proposal had one capability for the three. A
client shows a feature when its capability is listed, and saved inputs
need no network code, so they came first under `network-inputs`. An engine
that lists it without `onvif-discovery` saves cameras from a typed URL
only.

### Saved inputs

A saved input is a network camera the engine knows by name:

```yaml
version: 2
inputs:
  - id: north-gate
    name: North gate
    url: rtsp://192.0.2.10/stream1
    auth: {username: operator, password: gate-pass}
    renditions:
      - {name: sub, url: rtsp://192.0.2.10/stream2}
    onvif: {service: "http://192.0.2.10/onvif/device_service", uuid: 5f5a69c2-e0ae-504f-829b-00408cdd5ab1}
cameras:
  - id: gate
    sensors: [{id: cam, source: input://north-gate}]
    streams:
      - {name: main, sensor: cam}
      - {name: sub, sensor: cam, source: input://north-gate/sub}
```

| Field | Default | Notes |
| --- | --- | --- |
| `id` | required | Unique among inputs, `[A-Za-z0-9][A-Za-z0-9_.-]*` |
| `name` | `id` | Display name |
| `url` | required | `rtsp://` or `udp://`, without user info |
| `auth` | none | `{username, password}` for `url` and every rendition |
| `renditions` | none | `[{name, url}]`: the device's other renditions, such as its sub stream |
| `onvif` | none | `{service, uuid}`: where the device was found. Kept for display and for a later lookup |

*As implemented:* `auth` needs an `rtsp://` `url` and is sent to the
`rtsp://` URLs of the input only; a UDP stream has no login. A username
and a password may hold any printable character, unlike a camera's own
`auth`, which is limited to what the media server accepts: these are
another device's credentials. An input has at most 16 renditions.

- **Reference.** A sensor names an input with `source: input://<id>`, and a
  stream names one of its renditions with `source: input://<id>/<name>`.
  This is the [upstream rendition](camera-model.md#relay) of the model, so a
  device with a main and a sub stream becomes one camera with one sensor.
- **Kind.** The sensor's `kind` stays `rtsp` or `udp`, from the input's URL.
  A read-only sensor field `input` gives the input's ID.
  - *As implemented:* only sensors that read an input have the field, and
    their `credentials` tells whether the input has `auth`.
- **Credentials** are stored once. Responses give `auth.username` and never
  the password; an `auth` without `password` keeps the stored one, as for
  [camera credentials](camera-model.md#addressing).
- **Changing an input.** A change of `url`, `auth` or a rendition restarts
  the cameras that use it, and the plan lists them. A change of `name`
  restarts nothing.
  - *As implemented:* those cameras are not the resource being edited, so
    the plan is disruptive and the write needs `allow_disruption=true`.
    Each carries the reason `input <id> changes`.
- **Removing an input** that a camera uses is refused with
  `409 input_in_use` and the list of cameras.
  - *As implemented:* `details` holds `cameras`, the IDs, and `in_use_by`,
    the `{camera, sensor}` pairs. Removing a rendition that a stream reads
    is refused as an unknown reference (`422 validation_failed`,
    `input_not_found`).
- **Typed URLs keep working.** A sensor with an `rtsp://` or `udp://`
  source behaves as today. Saving an input is optional.

A reference, not a copy, because the API never returns a stored password: a
client could not copy a saved URL into a sensor later. It also means a
camera's password is changed in one place.

### Discovery

`POST /inputs/scan` looks for ONVIF devices and returns what answered:

```json
{"devices": [{"uuid": "5f5a69c2-…", "name": "AXIS P1375", "hardware": "P1375",
              "address": "192.0.2.10",
              "service": "http://192.0.2.10/onvif/device_service",
              "input": null, "inputs": []}]}
```

- **On the network.** With `{"timeout": 3}` (1 to 10 s) the engine sends a
  WS-Discovery probe for network video transmitters to `239.255.255.250:3702`
  and collects the answers. The probe is sent three times in the first
  second, as SOAP over UDP repeats a multicast message, so that one lost
  datagram does not hide a camera. `name` and `hardware` come from the device's
  scopes. `input` is the saved input that is this device, if any: the one
  with the same `uuid`, or else the first whose URL or ONVIF service is at
  the device's address. `inputs` lists them all
  ([ONVIF discovery](camera-model.md#onvif-discovery) has the rules).
- **By address.** With `{"address": "192.0.2.10"}` the engine probes that
  host alone (twice, as SOAP over UDP repeats a unicast message), then tries
  its usual device service URL. This is the way when
  multicast does not reach the device: a routed network, or an engine in a
  Docker bridge network (see [Docker](#docker)).
- **On request only.** The engine never scans on its own and keeps no list.
  One scan runs at a time; a second one is refused with `429 scan_busy`, as
  a probe is when its workers are busy.

*As implemented:* the spike showed that a Windows PC answers a probe for
network video transmitters with its own WS-Discovery service, so answers
without that type and without ONVIF scopes are left out. `uuid` drops the
`urn:uuid:` prefix, as saved inputs keep it. A device listing several
service URLs, link-local IPv6 ones among them, is given the one at the
address that answered. A probe the system refuses to send is
`503 scan_blocked`, which is how a macOS denial of local network access
shows, so a client can explain it instead of showing an empty list. A
device found by address through its usual URL has no `uuid`, `name` or
`hardware`.

### Lookup

`POST /inputs/describe` with `{"service": "http://…/onvif/device_service",
"username": …, "password": …}` reads the device and returns its stream
URLs:

```json
{"device": {"manufacturer": "AXIS", "model": "P1375", "serial": "00408CDD5AB1"},
 "profiles": [
   {"token": "profile_1", "name": "main", "codec": "h264", "resolution": "1920x1080",
    "fps": 30, "url": "rtsp://192.0.2.10/stream1"},
   {"token": "profile_2", "name": "sub", "codec": "h264", "resolution": "640x360",
    "fps": 15, "url": "rtsp://192.0.2.10/stream2"}]}
```

- **Calls.** `GetSystemDateAndTime`, `GetDeviceInformation`,
  `GetCapabilities`, then `GetProfiles` and `GetStreamUri` on the media
  service. The Media2 service is used when the device has one, for H.265
  profiles.
- **Authentication.** WS-Security username token with a password digest,
  and HTTP digest when the device asks for it.
- **Credentials** are used for the call and are neither stored nor logged.
  Returned URLs carry no user info.
- **Errors.** `onvif_unreachable`, `onvif_unauthorized`, and
  `onvif_unsupported` for a device without a media service.

The client then saves an input with `POST /inputs`: the profile with the
largest picture as `url`, the others as `renditions`, and the credentials
it just used as `auth`. Cameras that do not speak ONVIF are saved the same
way from a typed URL.

*As implemented:*

- **Draft input.** The answer carries `input`, the input described above
  without `id` and `auth`, so clients and the CLI do not each build it.
  Renditions are named after their profiles and keep distinct RTSP URLs
  only. A `uuid` in the request, from the scan, is copied into its `onvif`.
- **Saved inputs.** `{"input": "north-gate"}` describes a saved input's
  device with its stored credentials, and the draft then carries the
  input's `id`, ready for a `PATCH`. This is the start of refreshing an
  input by `uuid`.
- **Calls.** GetServices finds the media services, with GetCapabilities
  for devices without it. Media2 is used alone when it answers, the Media
  service otherwise, so no profile is listed twice. `device` also gives
  `firmware`.
- **Status codes.** `onvif_unreachable` is `502`; `onvif_unauthorized` and
  `onvif_unsupported` are `422`, so that a client never takes a device's
  refusal for its own token being refused.
- **Transport.** Redirects and proxies are not followed, the whole lookup
  has 20 s, and certificates are not checked, as for a relay.

### Engine

- **Modules.** `discovery.py` sends the probe and parses the answers.
  `onvif_client.py` makes the calls above from fixed SOAP templates. Both
  run in the control process and need the `control` extra.
- **No SOAP library.** The lookup is five calls. A WSDL-based client would
  add its WSDL files and a large dependency to every install and to the
  frozen (PyInstaller) engine.
- **Parsing.** Answers come from the network, so the XML parser refuses
  DTDs and entities, a response is read up to 1 MiB, each request has 5 s,
  and only `http://` and `https://` service URLs are called.
- **Resolving.** The supervisor replaces `input://` references with the
  input's URL and credentials when it builds a sensor's command. Logs and
  states show the reference, never the resolved URL.
  - *As implemented:* references are replaced earlier, when the version 2
    document becomes the stack the engine serves, so the supervisor, the
    plan and the probe need no knowledge of inputs: a changed input is a
    changed source. The password is percent-encoded into the URL. The API
    shows the reference; logs, states and the health file show the URL
    without its user info, as for a typed URL.

## Saved files and captures

Capability `file-inputs`. Not in the first proposal, where only network
cameras were saved. A media root is a folder the engine lists; it says
nothing about which of its files someone means to use. A saved input does,
so the `inputs` section now takes video files and captures as well:

```yaml
version: 2
inputs:
  - {id: gate-clip, name: "Gate, morning", path: media/gate.mp4}
  - {id: lane-1, path: /srv/vcam/captures/lane-1.pcapng}
cameras:
  - id: gate
    sensors: [{id: cam, source: media/gate.mp4}]
    streams: [{name: main, sensor: cam}]
```

- **One of `url` or `path`.** An input with a `path` is a video file or a
  capture, told by its extension as a sensor source is. It takes `id` and
  `name` only: `auth`, `renditions` and `onvif` belong to a network camera.
- **The path** is any path a sensor `source` accepts, in a media root or
  not. A relative path resolves next to the config file. Two inputs cannot
  name the same file.
- **Played by path.** A sensor that plays the file names the path, as
  before. `input://<id>` is for network cameras: one that names a file
  input is refused with the code `input_is_file`. A file holds no secret,
  so nothing is gained by a reference, and every existing camera stays
  valid.
- **`kind`** is `network`, `file` or `capture`, on every input.
- **`in_use_by`** of a file input lists the sensors whose source is that
  file, however the two paths are written.
- **`available`, `size`, `modified`** say whether the file is there now. A
  path whose file is missing can be saved, and is listed as unavailable.
- **Writes** go through the same four endpoints and the same plans. None
  restarts anything for a file input. An input cannot change between `url`
  and `path`, and a file input whose path a sensor plays cannot be removed
  (`409 input_in_use`).

## Thumbnails and previews

Capability `input-previews`. Not in the first proposal. A client often
cannot show an input itself: a browser plays no RTSP and reads no capture,
and it sends its token in a header, which a media element cannot do. So the
engine gives two small things for each input, a JPEG frame and a few
seconds of H.264 in an MP4 file, as ordinary `GET` answers.

- **Three pairs of endpoints**, one implementation: a saved input of any
  kind (`/inputs/{id}/thumbnail` and `/preview`), a file under a media root
  that is not saved (`/assets/thumbnail` and `/preview`), and an ingest
  feed (`/ingest/thumbnail` and `/preview`).
- **A network camera** is read with its stored credentials, which never
  leave the engine.
- **A capture** has no container a decoder reads. The engine rebuilds its
  H.264 or H.265 video track from the RTP packets, from a keyframe on, and
  decodes that.
- **Cost.** Results are kept in a small cache in memory, a file's until
  the file changes and a live source's for 30 seconds. Requests share the
  probe workers and wait a few seconds for one before `429
  diagnostics_busy`.

[Thumbnails and previews](camera-model.md#thumbnails-and-previews) in the
camera model has the sizes, the headers and the errors.

## Local devices

Nothing to add. [Device cameras](device-cameras.md) adds `GET /devices`,
`POST /devices/probe` and the `device://` source (capability
`device-cameras`, with encoder detection, `encoders`). It rests on the same rule as this proposal: a device
belongs to the engine's host. A client on a laptop connected to a remote
engine lists that engine's devices, not the laptop's webcam.

## Control API v2

Paths are relative to `/api/v2`. Writes take `If-Match`, `dry_run` and
`allow_disruption` like camera writes.

| Capability | Endpoint | Use |
| --- | --- | --- |
| `asset-roots` | `PUT /assets/roots` | Replace the media roots |
| `ingest-feeds` | `GET /ingest` | The ingest and the feeds publishing to it |
| `ingest-feeds` | `POST /ingest/manifest` | Cameras described by a simulator manifest; creates nothing |
| `ingest-feeds` | `PUT /ingest`, `DELETE /ingest` | Turn the ingest on, change it, or turn it off |
| `network-inputs` | `GET /inputs`, `GET /inputs/{id}` | Saved inputs, each with `in_use_by` |
| `network-inputs` | `POST /inputs`, `PUT /inputs/{id}`, `PATCH /inputs/{id}`, `DELETE /inputs/{id}` | Save, replace, change or remove an input |
| `file-inputs` | The six `/inputs` endpoints above | The same, for a video file or a capture: `path` in place of `url` |
| `input-previews` | `GET /inputs/{id}/thumbnail`, `GET /inputs/{id}/preview` | A picture and a short clip of a saved input |
| `input-previews` | `GET /assets/thumbnail`, `GET /assets/preview` | The same, of a file under a media root |
| `input-previews` | `GET /ingest/thumbnail`, `GET /ingest/preview` | The same, of an ingest feed |
| `onvif-discovery` | `POST /inputs/scan` | Find ONVIF devices on the network or at an address |
| `onvif-discovery` | `POST /inputs/describe` | A device's identity and stream URLs |

Additions to existing resources:

- **Sensors and streams** accept `input://` sources. Sensors gain the
  read-only field `input`.
- **Codes:** `input_not_found` for a reference to an unknown input or
  rendition, `input_in_use`, `scan_busy`, `scan_blocked`, and the three
  `onvif_` errors of the lookup.
  - *As implemented:* `file-inputs` adds `input_is_file`, and
    `input-previews` adds `feed_not_found`, `preview_unsupported` and
    `preview_failed`.
- **Plans** list the cameras restarted by a change to an input.
- **Events:** `ingest`, and `input` when a saved input is added, changed or
  removed.
  - *As implemented:* the `input` event carries `{id, change}`, with
    `added`, `changed` or `removed`.
- **Probe.** *As implemented:* `POST /diagnostics/probe` accepts an
  `input://` source and reads it with the stored password, so a client can
  check a saved input, or show its resolution, without knowing the password.

Engines without a capability keep the 0.8.0 behaviour: an `input://` source
is refused as an invalid source, and the endpoints answer `404`.

## Python client and CLI

- **Client.** `assets()`, `put_asset_roots(roots)`, `ingest()`,
  `ingest_manifest(data)`, `put_ingest()`, `delete_ingest()`, `inputs()`, `put_input()`, `delete_input()`,
  `scan_inputs()` and `describe_input()`.
  - *As implemented:* the writes are named as the camera writes are:
    `create_input()`, `replace_input()`, `patch_input()` and
    `delete_input()`, with `input()` for one input. There is no
    `put_input()`.
  - *As implemented:* the same methods save a file or a capture, from
    `{"id", "path"}`. `input_thumbnail()`, `input_preview()`,
    `asset_thumbnail()`, `asset_preview()`, `ingest_thumbnail()` and
    `ingest_preview()` return the bytes of a picture or a clip.
- **CLI.** `vcam inputs scan`, `vcam inputs describe SERVICE --username …`
  (the password is read from a prompt or an environment variable),
  `vcam inputs add` and `vcam inputs list`. `vcam ingest` lists the feeds.
  `vcam camera add input://north-gate` creates a camera with one stream
  per rendition. `vcam import-sim` keeps working.
  - *As implemented:* `vcam inputs describe SERVICE --username USER
    --save ID` saves the draft with those credentials, and
    `vcam inputs describe --input ID` describes a saved input.
  - *As implemented:* `vcam inputs list`, `add` and `remove`.
    `vcam inputs add ID URL --username … --rendition NAME=URL` reads the
    password from a prompt or from `VCAM_INPUT_PASSWORD`. `scan` and
    `describe` come with `onvif-discovery`.
  - *As implemented:* `vcam inputs add ID --path FILE` saves a video file
    or a capture, and `vcam inputs list` shows each input's kind, and
    whether a file is missing. Thumbnails and previews have no command.

## Clients

What a client, such as a web console or a desktop app, gets from the
engine to offer each kind of input. Each part applies only when the engine
lists its capability, and a client hides a kind whose capability is
missing.

- **Video files and captures.** `GET /assets` lists the files under each
  media root, and `POST /assets/probe` reads their tracks. `PUT
  /assets/roots` adds or removes a root, so a client needs no file edit to
  add a folder. Captures are listed with the video files; they become a
  sensor source with [capture cameras](capture-cameras.md#clients).
- **Network cameras.** `POST /inputs/scan` finds devices, on the network or
  at an address. `POST /inputs/describe` with the device's username and
  password returns its profiles and a draft input, which `POST /inputs`
  saves. A camera that does not speak ONVIF is saved from a typed URL. A
  saved input is renamed or given new credentials with `PATCH`, and removed
  when its `in_use_by` is empty.
- **One list.** `GET /inputs` holds every saved input, with its `kind`:
  network cameras, video files and captures. A file found under a media
  root is saved with `POST /inputs` and its `source` as `path`. A camera
  that plays a file input names the path; `in_use_by` tells which cameras
  do.
- **Pictures.** The thumbnail and preview endpoints answer with a JPEG and
  an MP4 file. A client fetches them with its token, as any other answer,
  keeps them as long as `Cache-Control` allows, and asks again with
  `If-None-Match`.
- **Simulator.** `GET /ingest` lists the feeds and the `publish_url` the
  simulator must publish to. `POST /ingest/manifest` turns a
  `sim-streams.json` into cameras, which the client sends to
  `POST /cameras`. While the ingest is off, `PUT /ingest?dry_run=true` with
  `{}` is the plan of turning it on.
- **Sources.** Every listed input carries the value to put in a sensor's
  `source`. A saved input is `input://<id>`, and a stream that relays one of
  its renditions sets `source: input://<id>/<name>`. A client that tells
  live cameras from file cameras counts `input://` sources as live, and
  matches a camera to an input by its sensors' `input` field.
- **Changes.** The `ingest` and `input` events say when a feed or a saved
  input changes, so a client does not poll.

## Apps that run the engine

An app that starts the engine on its own host, such as a desktop app that
bundles a frozen engine, has a few things to arrange that the engine cannot
do itself.

- **Media roots.** The engine lists only its roots. A configuration without
  one lists nothing until a root is added, so an app may name a default
  folder, and create it, in the configuration it writes. The engine accepts
  a root that does not exist yet and lists it as unavailable.
- **Local network.** macOS asks before an app reaches devices on the local
  network, and the engine's scan and its relays of local cameras run as the
  app that started it. That app declares
  `NSLocalNetworkUsageDescription` in its `Info.plist`. A probe the system
  refuses to send is `503 scan_blocked`.
- **Camera.** As the [device cameras](device-cameras.md#apps-that-run-the-engine)
  proposal describes: the camera usage string, the camera entitlement, and
  asking for access before devices are turned on.

## Docker

- **Media roots** are folders mounted into the container, as today.
- **Ingest.** Publish its port and set a password when the simulator runs
  on another host, for example `-p 8654:8654`.
- **Discovery.** Multicast does not cross a bridge network, so a scan finds
  nothing there. On Linux, run the container with `--network host`.
  Elsewhere, add cameras by address: the lookup and the relay use ordinary
  outgoing connections.

## Compatibility

- **Files.** Every 0.8.0 file means the same. `inputs` is a new optional
  section, and `input://` a new source scheme that no earlier file can
  contain.
- **API.** The endpoints, fields, codes and events are additions allowed
  within v2. A client that does not know `input://` shows the source as
  text and, following the compatibility rules, edits the camera with
  `PATCH` and leaves the source alone.
- **Typed URLs** with user info stay valid in sensors. Nothing converts
  them to saved inputs.
- **File inputs.** An entry of `GET /inputs` that is a file or a capture
  has `"url": null`. A client written for `network-inputs` alone, which
  requires a string `url`, skips these entries and keeps working. Paths
  typed in sensors stay valid, and nothing converts them to saved inputs.

## Limits

- **Discovery finds ONVIF devices only**, on the engine's own network
  segment. Other cameras are added by address or URL.
- **Stream URLs can change.** A device that gets a new address, or whose
  profiles are edited, keeps its saved input until someone looks it up
  again. The `uuid` lets a client match it after a new scan.
- **Simulator feeds are listed while they publish**, or while a camera
  reads them. A feed that never published is known only through the
  manifest.
- **Previews show video only**, without audio, and a capture only when
  its video track is H.264 or H.265 and holds a keyframe. A live clip
  takes as long as it lasts, a few seconds, plus the time the source needs
  to answer. Results are kept in memory and are made again after a
  restart.
- **Asset listings are bounded**: at most 1000 entries in one answer,
  whatever its `depth`, and a deep listing stops after reading 50,000
  names in subdirectories. Both set `truncated`. A client that shows a
  larger library lists its folders one by one; beyond that a path is
  typed. Links to folders are listed but not walked.

## Testing

- **Unit.** Roots replaced through the plan without a restart. `input://`
  resolution, unknown inputs and renditions, `input_in_use`, restarts
  planned for a changed input, passwords absent from responses, logs and
  states. Probe answers parsed, with malformed and oversized XML. SOAP
  calls against recorded answers of two vendors. Manifest conversion to
  version 2 cameras. Feeds listed from a path list. File inputs: one of
  `url` and `path`, `in_use_by` by path, no restart on a change. Thumbnails
  and clips of a file and of a capture made with FFmpeg in the test, the
  cache, `304`, `429` and the errors.
- **Live.** A fake ONVIF device (a WS-Discovery responder and a device
  service with two profiles, each served by a test RTSP source) is found by
  a scan, described, saved, and played as a camera with `main` and `sub`.
  A synthetic publisher appears in `GET /ingest` and as an `ingest` event,
  then plays through a camera created from the feed.
- **Hardware.** The same scan and lookup against real cameras of at least
  two vendors, once, before release.

## Findings

What was checked while building the catalog. Open checks are issues: the
scan and the lookup against two real cameras (#113), and whether macOS asks
for access when the engine lists a media root under Documents, Desktop,
Downloads or an external volume (#114).

- **Simulator feeds.** The simulator publishes H.264 over RTSP/TCP to
  `sim/<camera-id>` as user `sim`, only when it is given a stream URL, and
  writes `sim-streams.json` with schema `eais-sim-streams/1` and an
  `ingest_url` without credentials. It needs no other protocol today. A
  camera started after the manifest was written may be missing from it;
  `GET /ingest` lists it once it publishes.
- **ONVIF discovery.** One probe on a network without ONVIF cameras found
  none, and a Windows PC answered it (hence the filter above). A signed app
  that runs the engine raised the macOS local network prompt in its own name
  when it scanned, and once allowed, the scan ran; an ad-hoc signed build may
  be asked again after each rebuild. The engine was built against a fake
  device.
- **ONVIF against a real camera** (macOS 26.6, one camera so far). A TP-Link
  Tapo C320WS on the same Wi-Fi network was found by `vcam inputs scan` in
  10 of 12 scans (6 of 7 with the default 3 s, 4 of 5 with 8 s): name and
  hardware `C320WS`, its address, and the device service on port 2020
  (`http://<address>:2020/onvif/device_service`), not 80. The misses look
  like a lost UDP datagram: the scan then sent one probe, where SOAP over UDP
  repeats multicast messages. It now repeats the probe (#135). `vcam inputs
  describe` on that service without credentials answered
  `onvif_unauthorized`, as the camera asks for a login for every call; Tapo
  cameras take the "Camera Account" set in the Tapo app, not the TP-Link
  cloud account. Still open (#113): the lookup with that account, and a
  camera of a second vendor.

## Alternatives considered

- **One `/catalog` endpoint for every kind.** One call for a client, but
  the kinds differ in how they are found, what they cost and how they
  fail: a directory listing, a three-second network scan, a device that may
  raise an OS prompt. One capability per kind lets each ship and be hidden
  on its own. Rejected.
- **Discovery in the client.** A browser cannot send multicast, and a
  client often runs on another network than the engine. A camera found
  from the client's machine may be unreachable from the engine that must
  relay it. Rejected.
- **Copying a saved URL into the sensor**, as assets do. The API never
  returns a stored password, so the copy would lack it, and a password
  change would mean editing every camera. Rejected for saved inputs; kept
  for files, captures, feeds and devices, which hold no secret.
- **Scanning in the background** to keep the list fresh. It sends traffic
  nobody asked for on a network the engine may only be a guest on.
  Rejected.
- **Sharing code with ONVIF device emulation.**
  [ONVIF device emulation](proposals/onvif-identity.md) makes vcam answer as an ONVIF device,
  through a separate sidecar. It serves the calls this proposal makes, so
  it is a good test peer once it exists, but the two share no code.
