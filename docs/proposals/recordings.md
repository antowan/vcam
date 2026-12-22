# Recordings (camera model v2, phase 5b)

> **Status: proposed.** Nothing here is implemented yet. It adds to the
> [camera model v2](../camera-model.md) under the reserved capability
> `recordings`, following its [compatibility rules](../camera-model.md#compatibility):
> new optional fields, new endpoints, no change to existing behaviour.
> Tracked in #108.

## Goal

A real IP camera or NVR keeps an archive, and the systems under test fetch
footage from it: the clip around an analytics event, the last minutes before an
alarm, an export for evidence. vcam should let those systems run against a
virtual camera, so a stream can record continuously to disk and clients can
list what was recorded and download any time range as an MP4.

Out of scope for 5b:

- RTSP replay of recordings (ONVIF Profile G, `Range` and `Rate-Control`
  headers). That belongs with ONVIF identity, planned next (see
  [Phases](../camera-model.md#phases)).
- Event- or motion-triggered recording. 5b records continuously.
- Recording capture replays. They run their own RTSP server, not MediaMTX.

## How it works

MediaMTX, the server vcam downloads, already records and plays back. vcam turns
it on per path and manages the disk. A probe against its v1.22.1 binary showed
that:

- `record: true` on a path writes fragmented MP4 segments
  (`recordFormat: fmp4`) with no re-encoding, so recording costs disk, not CPU.
- Turning `record` on or off through `PATCH /v3/config/paths/patch/{path}`
  takes effect at once, and the path's publisher and readers stay connected.
  Since v1.22, `GET /v3/paths/get/{path}` reports whether a recorder is active
  in its `recording` field.
- `GET /v3/recordings/list` and `/v3/recordings/get/{path}` list segments with
  start time and duration, and `DELETE /v3/recordings/deletesegment` removes one.
- The playback server (`playback: true`) returns any time range as a decodable
  MP4 through `GET /get?path&start&duration&format=mp4`, and `GET /list` merges
  contiguous segments into spans.
- A `recordPath` without `%z` (the UTC offset) can overwrite segments or misplace
  them when daylight saving time changes, and MediaMTX warns about it.

Every published stream goes through MediaMTX, so anything it serves can be
recorded: copy, transcoded and rendered streams, streams with effects, and
relays. The archive holds what readers saw. A `flaky` camera's dropouts and a
relay's upstream outages become gaps between spans, as on a real camera.

## Configuration

Recording is opt-in per stream. A new top-level `recordings` section holds the
storage settings, so changing them never touches `server`, which restarts the
engine.

```yaml
version: 2
recordings:
  directory: recordings        # relative to the config file; default shown
  retention: 24h               # delete segments older than this; default 24h
  max_size: 20GB               # optional cap on the whole directory
cameras:
  - id: gate
    sensors: [{id: visible, source: media/gate.mp4}]
    streams:
      - {name: main, sensor: visible, record: true}
      - {name: sub, sensor: visible, source: media/gate-640.mp4}
```

| Field | Default | Notes |
| --- | --- | --- |
| `stream.record` | `false` | Record this stream continuously |
| `recordings.directory` | `recordings` | Relative to the config file. Created with mode `0700` |
| `recordings.retention` | `24h` | Duration such as `90m`, `24h`, `7d`; at least `1m` |
| `recordings.max_size` | none | Bytes or a size such as `500MB`, `20GB`; at least `100MB` |

Version 1 files cannot record, as with per-camera credentials.

**Layout.** Each stream records to
`<directory>/<camera-id>/<stream-name>/%Y-%m-%d_%H-%M-%S-%f_%z.mp4`. It is keyed
by camera ID and stream name, not by RTSP path. Paths repeat across ports, and
IDs are engine-wide unique and stable, so a stream that changes `path` or
`port` keeps its archive.

**Disk use** is the stream's bitrate times the retention: a 4 Mbit/s main
stream kept 24 hours needs about 43 GB. `max_size` keeps a busy engine,
for example on a Jetson, from filling its disk.

## Engine

- **Generated config.** Each recorded path gets `record: true` and its own
  `recordPath`. `pathDefaults` set `recordFormat: fmp4`, `recordPartDuration: 1s`,
  `recordSegmentDuration: 10m` and `recordDeleteAfter` equal to `retention`.
  Each MediaMTX instance with a recorded path also starts its playback server
  on a free loopback port. Like the MediaMTX API, it is never exposed.
- **Live changes.** Turning `record` on or off is a change in place, the way
  credentials are in 5a. The planner leaves `record` out of what a stream
  publishes, so the change is not an `updated` stream and restarts nothing. It
  is listed under `recording_changed`. The engine patches the path through the
  MediaMTX API, and a server that refuses gets no new publishers in that apply.
  A server started later reads the setting from its generated config.
- **Retention and size.** MediaMTX deletes old segments only for paths it still
  serves. A removed stream's archive is never cleaned, so vcam prunes the whole
  directory itself, every 60 s and at start:
  - delete segments older than `retention`;
  - while the directory exceeds `max_size`, delete the oldest complete segment
    of any stream, keeping each stream's segment being written;
  - remove empty stream and camera directories.

  Segments of served paths are deleted through `deletesegment`, and orphaned
  ones by unlinking. A segment is complete once a newer one exists for its stream.
- **Clocks.** Scene members record independently. Segment times come from the
  wall clock when MediaMTX receives frames, so the same time range across
  members lines up within network jitter, not to the frame. That is what an
  NVR recording several cameras gets too.

## Control API v2

Capability `recordings`. Paths are relative to `/api/v2`.

| Endpoint | Use |
| --- | --- |
| `GET /recordings` | Storage summary: `{directory, retention, max_size, bytes, streams: [{camera, stream, recording, bytes, first, last}]}` |
| `GET /cameras/{id}/recordings` | Per stream: `{stream, recording, bytes, spans: [{start, end}]}` |
| `GET /cameras/{id}/streams/{name}/recording?start=…&duration=…` | The range as an MP4 download (`video/mp4`) |
| `DELETE /cameras/{id}/recordings?before=…` | Delete a camera's segments, all or older than `before`; `202` operation |

- **Times** are RFC 3339 with an offset. `duration` is in seconds, at most
  3600 per request. A range that is partly recorded returns the recorded part,
  with its actual bounds in the `X-Recording-Start` and `X-Recording-Duration`
  headers. A range with nothing recorded returns `404 recording_not_found`.
- **Downloads** are proxied from the loopback playback server and streamed. They
  need the same bearer token as every other request. The response is never
  cached.
- **Stream state** gains a `recording` object in `state.streams[]`:
  `{"enabled": true, "active": true, "since": "…", "bytes": 1234, "last_error": null}`.
  `enabled` follows the configuration. `active` is MediaMTX's own `recording`
  flag for the path, so a stream that is enabled but not publishing reads
  `active: false`. The rest comes from disk.
- **Events.** A `recording` event (`{camera, stream, status}`) reports
  `recording`, `stopped` or `failed`, for example when the disk is full.
- **Plans.** A change to `record` alone is an `update` with no restart. Changes
  to `recordings` settings apply without a restart, except `directory`, which
  is reported in `restart_required` and used from the next `vcam run`.
- **Errors.** `404 recording_not_found`, and `422 validation_failed` for a bad
  range or a duration over 3600 s.

## Docker

Mount a writable volume at the directory, for example
`-v "$PWD/recordings:/vcam/config/recordings:rw"`, and size it for the
retention. The image runs as a non-root user; the volume must be writable by it.

## Testing

- **Unit.** Config validation and defaults. Planning (`record` alone is
  `recording_changed`, not a restart). The generated MediaMTX config:
  `recordPath` per stream, `%z`, and one playback port per instance. The pruner
  on a synthetic directory: age, size, orphans, the segment being written.
  API shapes, range validation and redaction.
- **Live.** Record a stream for 30 s with short segments. List spans. Download
  a 4 s range and check its duration and frame rate with `ffprobe`. Turn
  recording off and on while a reader stays connected and the stream's
  generation is unchanged. Remove the camera and check the pruner deletes its
  archive after `retention`. Check that a `flaky` camera's dropout appears as
  a gap.
- **Docker.** The same live check in the arm64 image with a mounted volume.

## Alternatives considered

- **A virtual archive computed from the source file.** A looping file on a
  clock is deterministic, so the footage at any past time could be cut from the
  file with no disk use. It is rejected for 5b: it cannot cover relays,
  restarts, dropouts or effects as readers saw them. It could still return
  later as an option for clocked file cameras.
- **Exposing MediaMTX's playback server directly.** Every MediaMTX instance
  has its own port, and its listing does not use camera IDs. Clients under
  test that need device-side access will get it from ONVIF Profile G, with ONVIF identity,
  which can reuse the same archive.
- **Recording in vcam with a second ffmpeg per stream.** That doubles reads and
  processes; MediaMTX records from the stream it already serves.
