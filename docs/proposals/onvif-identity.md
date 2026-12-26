# ONVIF device emulation (camera model v2)

> **Status: proposed.** This adds an optional ONVIF device endpoint for v2
> cameras. It is the opposite direction from the existing
> [`onvif-discovery`](../camera-model.md#onvif-discovery) capability, which
> finds external cameras and reads their stream URLs. Tracked in #116.
> No ONVIF device-emulation or PTZ server is implemented yet.

## Goal

Let an ONVIF client discover a selected vcam camera, read its device
information and media profiles, and open the camera's existing RTSP streams.
Keep this opt-in: cameras without ONVIF configuration continue to behave as
they do now.

This is a test-camera feature, not a claim of ONVIF conformance or
certification. Compatibility is claimed only for the independent ONVIF
clients it is tested with.

## Terms and scope

Keep these concepts distinct:

| Term | Meaning |
| --- | --- |
| vcam camera | The v2 virtual device, identified by `CameraV2.id`, with its sensors and RTSP streams |
| ONVIF device | The representation of one enabled vcam camera in ONVIF discovery and Device services |
| ONVIF media profile | A Media service profile describing one existing vcam stream; it does not create another publisher |
| PTZ capability | An optional ONVIF service and behavior on an ONVIF device; it is not implied by ONVIF support |

Initial scope:

- ONVIF WS-Discovery and Device service for configured cameras.
- Media1 profiles and credential-free RTSP stream URIs for streams the engine
  can describe truthfully.
- Optional PTZ, with **simulated PTZ first** and **digital crop/zoom only
  after a separate runtime-feasibility gate**.
- Manual service-URL configuration for networks where multicast discovery
  cannot reach the client.

Out of scope:

- Discovering and configuring real cameras. That is already
  `onvif-discovery`; this proposal does not add to it.
- Physical motors, lenses, autofocus, tours, events, audio control, imaging
  controls, recordings, snapshots, device configuration setters, or a full
  Media2 implementation.
- ONVIF Profile S/T certification, or security claims beyond the tested
  implementation.
- Digital PTZ on exact-byte capture/replay streams or synchronized scene
  streams in the first version.

## Existing v2 foundation

The v2 camera is already the appropriate device boundary: `CameraV2.id` is
the camera identity, and its `streams` are published renditions. A stream
has a name and sensor reference; its effective output can depend on its
media path. Do not model an ONVIF device as a saved network input or replace
the current camera model.

The existing ONVIF client only handles the other direction: it probes a
network for devices and reads their identity and stream URLs. It is not a
server implementation that can be reused as-is.

Extend v2 compatibly:

- Add an optional, default-disabled per-camera ONVIF section to the v2
  configuration and camera representation. `CameraV2` currently rejects
  unknown fields, so update schema validation, serialization, OpenAPI and
  `GET /schema/config` together.
- Advertise a new `onvif-emulation` capability in `GET /status`. Clients
  check capabilities instead of probing for a missing route. Do not change
  existing `camera-actions` or RTSP behavior.
- Keep camera CRUD and configuration changes on the existing v2 camera
  endpoints. Do not add a competing API for changing camera definitions.
- Define any new PTZ control/status API separately. ONVIF SOAP remains the
  external device protocol; it must not become an undocumented shortcut
  around v2 admission, configuration or lifecycle rules.
- A new optional field and capability follow the v2 compatibility rules:
  older configuration files retain current behavior, and older clients
  ignore unknown response fields and capabilities.

## Proposed configuration

The exact field names and secret mechanism are to be settled in the
implementation issue. This illustrates the shape, not an accepted schema:

```yaml
version: 2
cameras:
  - id: front-gate
    onvif:
      enabled: true
      uuid: 5f5a69c2-e0ae-504f-829b-00408cdd5ab1 # optional stable override
      ptz:
        mode: simulated # none | simulated | digital (digital is gated)
    sensors:
      - id: main
        source: ./videos/front-gate.mp4
    streams:
      - name: main
        sensor: main
```

Engine-level settings will need an advertised host and an optional
discovery-interface selection. A wildcard bind address is not a usable
advertised address. Require an explicit reachable advertised host when it
cannot be derived safely; never publish credentials in an RTSP URI.

Credentials for ONVIF must be independent from the camera's RTSP `auth`.
Do not add plaintext secrets to configuration output, API responses, logs,
or diagnostic bundles. Resolve runtime secrets through the repository's
approved secret mechanism; the precise storage and rotation contract is an
implementation decision, not settled by this proposal.

The default remains `onvif.enabled: false`. PTZ mode `none` is the only mode
for a camera that exposes ONVIF without movement. Reject an enabled PTZ mode
if the corresponding service cannot actually be served.

## Identity, discovery and endpoints

- Each ONVIF device needs a stable UUID independent of camera list order.
  Prefer the existing stable camera ID as the input to a documented UUID
  derivation, with a persistent installation namespace. Permit an explicit
  UUID override for migrations and cloned deployments. Do not derive
  identity from mutable list indexes, process IDs, or a transient network
  address.
- A copied installation may copy its identity namespace. Document that
  independent clones must choose distinct identities; detect duplicate
  UUIDs within one engine and fail configuration rather than advertising
  ambiguous devices.
- A device is discoverable only while enabled and ONVIF is enabled. Send
  discovery announcements only after its advertised service endpoint is
  ready; withdraw it on disable, removal and orderly shutdown.
- Discovery uses the ONVIF WS-Discovery dialect. Support Probe/ProbeMatches
  and Resolve/ResolveMatches, stable endpoint references and reachable
  XAddrs. Provide manual-XAddr operation for routed/container networks where
  multicast is unavailable. Test actual multicast separately; a manually
  addressed SOAP test does not prove discovery works.
- Serve isolated per-device service paths from a shared listener where
  practical, or document and reserve per-device ports if interoperability
  requires them. The choice must be validated with two devices on one host
  before implementation is committed.
- Advertise Media profiles for existing, usable streams only. Use stable
  profile tokens derived from stable camera and stream identity, not array
  positions. Return the effective RTSP host, port and path for that stream;
  never return a credential-bearing source URL.
- Do not advertise guessed codec, dimensions, frame rate or readiness. For
  an unprobed live source, either delay the relevant profile response or
  represent only facts the engine has established.

## Service behavior

Implement a documented subset with schema-valid SOAP responses and faults.
Advertise only services and operations actually implemented; empty success
stubs are not acceptable.

| Service | Initial behavior |
| --- | --- |
| WS-Discovery | Probe, Resolve and lifecycle announcements for configured devices |
| Device | Device identity, service/capability discovery, scopes, hostname and time needed by tested clients |
| Media1 | Read-only profiles, stream configurations and `GetStreamUri` for existing vcam streams |
| PTZ | Not present when mode is `none`; simulated or digital behavior only when that mode is enabled and ready |

The exact required Device and Media operations are a compatibility gate:
exercise them with at least two independent ONVIF clients and add only
operations demonstrated to be necessary for the supported workflows. Keep
the exposed Media subset read-only unless a separately reviewed use case
requires configuration setters.

## PTZ modes

### Simulated PTZ — first increment

Simulated PTZ accepts the ONVIF movement and status workflow but changes
only control state; it does **not** move or crop pixels. Make this explicit
in configuration, documentation and diagnostics so callers do not mistake
the test double for physical or visual PTZ.

Support normalized pan/tilt/zoom position, relative movement, continuous
movement with a bounded timeout, Stop, status, presets and home only where
the selected ONVIF operations are implemented and independently tested.
Validate finite values and advertised spaces, clamp movement at reported
limits, and stop motion on timeout, disconnect and shutdown. Keep movement
state isolated per camera. Use a controllable clock for deterministic
tests. Do not change stream publishers or their output in simulated mode.

### Digital PTZ — later, gated increment

Digital PTZ changes the decoded image by controlling an aligned crop before
encoding. It is not enabled merely because simulated PTZ works.

Before implementing it, test the exact packaged FFmpeg build for runtime
filter control, crop-update validity, reader continuity, output shape and
latency. If live updates require restarting the publisher, reconnecting
readers, or can produce invalid geometry, stop and revise the design; do
not implement one process restart per move.

Initial digital support should be limited to a stream path that can safely
decode and re-encode. Reject explicit stream-copy, exact-byte capture and
synchronized scene paths unless dedicated feasibility work proves them
safe. Keep output dimensions and frame rate fixed, clamp the crop within
the source frame, and report a position as applied only after the media
control operation succeeds. If the source goes away, stop movement and
restore the last valid crop after the publisher recovers.

## Runtime and failure isolation

Use the existing supervisor and process-management conventions. ONVIF
control/discovery must not take ownership of RTSP media delivery:

- A sidecar/control failure makes ONVIF unavailable and visible in health
  or diagnostics, but does not restart a healthy RTSP publisher.
- A source outage does not erase ONVIF device identity. Media readiness and
  control readiness are distinct.
- Failed discovery binding, duplicate identity, missing runtime secrets or
  an unusable advertised endpoint must produce actionable errors rather
  than silently disabling ONVIF.
- Shutdown withdraws discovery and stops active PTZ motion before closing
  listeners and child processes.

### Reuse candidates

Prototype a pinned adaptation of [`0x524a/onvif-go`](https://github.com/0x524a/onvif-go)
as a candidate server, not a selected dependency. A source review at
revision `70aa86aaa08d2bd19ff89e366000c7c6e71c70cc` found configurable
device identity, a discovery responder and externally supplied stream
URIs, but no PTZ `GetNodes`, `GetConfigurations`, `GetConfigurationOptions`
or `SetPreset` handlers, a `ContinuousMove` that ignores its timeout, and
no demonstrated client interoperability. Verify the current upstream revision and license before
implementation; fill gaps only behind tests and a bounded feasibility gate.

Alternatives to compare during that gate:

- Build a new Python SOAP server: keeps the runtime language uniform but
  adds protocol/WSDL, discovery, security and maintenance work.
- Adapt another ONVIF server: compare actual Media/PTZ behavior,
  authentication, license obligations, endpoint routing and arm64 packaging;
  do not infer suitability from its README or a successful build.
- Use a commercial server: redistribution and per-device licensing must be
  established before considering it.

ONVIF client libraries such as
[`python-onvif-zeep`](https://github.com/FalkTannhaeuser/python-onvif-zeep)
and [`agsh/onvif`](https://github.com/agsh/onvif) are test clients, not
server dependencies. Prefer independent clients for interoperability
checks rather than testing only through the candidate server's own code.

## Validation and release gates

1. **Design and server feasibility (#116):** settle the v2 schema,
   identity, endpoint/port layout, service subset, credential boundary,
   candidate license and packaging. Run two independent clients against
   two ONVIF devices on one host; verify discovery or manual XAddr,
   authentication, Media profile enumeration and RTSP playback. Failure
   blocks implementation until the design is revised.
2. **Static ONVIF:** verify opt-in behavior, stable UUIDs across reorder and
   restart, duplicate-UUID rejection, correct stream URIs, credential
   redaction, disable/removal/shutdown withdrawal, and unchanged RTSP
   behavior. Test native supported Linux amd64 and arm64 artifacts.
3. **Simulated PTZ:** independently exercise status, all supported movement
   types, timeout, Stop, limits, presets/home and invalid arguments. Verify
   simulated motion leaves RTSP output and publisher behavior unchanged.
4. **Digital PTZ feasibility and acceptance:** compare a known grid source
   with requested crop positions while a continuous independent RTSP reader
   is connected. Require at least 60 seconds and 100 moves, stable publisher
   process and output dimensions, no decode errors, and measured
   command-to-observed-frame latency. Record the measured acceptance
   threshold in its implementation issue before coding; no threshold is
   claimed by this proposal.
5. **Compatibility:** test the same workflows with at least one Python and
   one non-Python ONVIF client. Record client versions, commands, results,
   supported network topology and known limitations.

## Follow-up issues

- **Static ONVIF emulation:** the existing #116 design issue covers the
  reviewed identity, profile, configuration and API proposal. After review,
  implementation should be tracked separately from the design spike.
- **Simulated PTZ:** separate issue for an opt-in PTZ service and movement
  state that does not alter pixels.
- **Digital PTZ:** separate issue dependent on simulated PTZ and a passing
  FFmpeg runtime-control feasibility gate.

The latter two issue descriptions are drafts only until explicitly filed.

## References

- [ONVIF specifications](https://www.onvif.org/profiles/specifications/)
- [ONVIF Core specification](https://www.onvif.org/specs/core/ONVIF-Core-Specification.pdf)
- [ONVIF Device WSDL](https://www.onvif.org/ver10/device/wsdl/devicemgmt.wsdl)
- [ONVIF Media1 WSDL](https://www.onvif.org/ver10/media/wsdl/media.wsdl)
- [ONVIF PTZ WSDL](https://www.onvif.org/ver20/ptz/wsdl/ptz.wsdl)
- [ONVIF Profile S](https://www.onvif.org/profiles/profile-s/)
- [ONVIF Profile T](https://www.onvif.org/profiles/profile-t/)
- [FFmpeg documentation](https://ffmpeg.org/ffmpeg-all.html)
- [v2 camera model](../camera-model.md)
- [v2 control API](../control-api.md)
