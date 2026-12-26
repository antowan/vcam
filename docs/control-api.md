# Control a running VCAM engine

The optional control server lets clients change the streams owned by a running
`vcam run`. RTSP carries video; the **VCAM** HTTP API carries commands and
observations. Do not use MediaMTX's private `/v3` endpoints as an alternative:
those changes bypass VCAM's configuration, retry logic and process ownership.
An ordinary `vcam run` opens no control listener.

## Start locally

From the source checkout:

```bash
uv sync --extra control
# cameras.yaml can start empty:
# control: {enabled: true}
# cameras: []
uv run --extra control vcam run -c cameras.yaml --control
```

In a second terminal, from the config directory:

```bash
uv run --extra control vcam status
uv run --extra control vcam add ./clip.mp4 --name lobby -c cameras.yaml
uv run --extra control vcam urls -c cameras.yaml
# Stop publishing, not the daemon. Clients can still read status or start it again.
uv run --extra control vcam engine stop --allow-disruption
uv run --extra control vcam engine start
```

`control.enabled: true` in YAML enables the same server for the installed
service (`run -c …`). `--control-port` / `control.port` are distinct from the
private MediaMTX `--api-port`. The default endpoint is `http://127.0.0.1:8765`;
set `control.port: 0` to allocate a free port. Local discovery looks up this
specific config, not the first server on a well-known port.

For a remote engine, pass the endpoint and a protected token file explicitly.
The media path is on the **engine**, not the client. For example:

```bash
vcam add clips/side.mp4 --name side \
  --endpoint https://camera-host.example:8765 \
  --token-file ~/.config/vcam/operator.token --ca-file ./control-ca.pem --json
```

`--no-wait` returns the accepted operation without waiting for its result.
`VCAM_ENDPOINT` (also `VCAM_CONTROL_ENDPOINT`) and `VCAM_CONTROL_TOKEN_FILE`
are alternatives to the command-line options. An explicit endpoint that is
unreachable, incompatible, or rejects the credential is an error, **not**
permission to edit a local file. `--offline` selects local authoring only;
it cannot be combined with an explicit endpoint or override a live owner's lock.

`add`, `list`, `show`, and `urls` discover the engine for the selected local
config. `probe` and `doctor` use local tools by default; pass an endpoint or
`-c cameras.yaml` to run diagnostics on the selected engine. An explicit `-c`
for diagnostics requires a running owner. Select either a config or an explicit
endpoint, not both. Use `--json` for machine-readable output. Online `show`
redacts credentials; online `urls --all` includes disabled streams without
exposing passwords.

For an inline launch such as `vcam run --source ./clip.mp4 --control`, use the
printed endpoint and private token-file path with the client. These changes are
**runtime-only**: `config.persistence` is `ephemeral`, the disk revision and
config path are `null`, and reload is unavailable. The per-process token is
removed on clean exit. A read-only YAML deployment still supports status and
transient actions; a failed file write never changes the running streams.

## Credentials and remote clients

All `/api/v1` and `/api/v2` endpoints, including readiness, OpenAPI and events, require
`Authorization: Bearer <token>`. VCAM generates a private per-config token on
first use. To supply your own, set `control.token_file` to a regular file owned
by the service user with owner-only permissions and one random token on a
single line. Do not store the token in YAML or put it in argv, a URL or a log.
To rotate it, stop the daemon, replace the token file securely and restart.

The live descriptor is separate from the token. It records the actual endpoint,
descriptor version, config path, per-start instance ID, and credential file
locations. Clients verify the API major version against `/status`. The descriptor
disappears on clean shutdown; the private credential survives.
On macOS the directory is `~/Library/Application Support/vcam/control/`; on
Linux it is `${XDG_STATE_HOME:-~/.local/state}/vcam/control/`. `VCAM_STATE_DIR`
overrides the **parent** directory. Processes sharing a writable config must
also share the state directory and OS user; this is not a distributed lock.

Prefer a local connection or an SSH tunnel. An actual LAN listener requires
explicit opt-in, TLS and a certificate valid for the name clients use:

```yaml
control:
  enabled: true
  host: 0.0.0.0
  port: 8765
  allow_remote: true
  allowed_hosts: [camera-host.example]
  tls_cert: certs/control.crt
  tls_key: certs/control.key
  # Only if a separate browser origin should be able to call the API:
  allowed_origins: [https://console.example]
  # Directories clients may browse for sources through /api/v2/assets:
  media_roots: [media]
  # Measure what each stream sends; false on a machine at its limit:
  stream_metrics: true
```

Add any client-facing Host name used with a wildcard bind to `allowed_hosts`;
list exact browser origins (including non-default ports). Neither setting
accepts wildcards. Clients must validate TLS, including the hostname, and
receive their own copy of the bearer credential over a trusted channel.
For local discovery through TLS, include the discovered loopback address/name in
the certificate if the listener binds to a wildcard. Never publish the private
MediaMTX API. The token represents one trusted operator of the service account,
not a multi-tenant authorization system: constrain the service user's filesystem
and network access. [Docker](docker.md#controlling-a-running-container) and
[service](service.md) have deployment examples.

## REST contract

Fetch `GET /api/v1/openapi.json` with the same credentials for the machine
contract; `GET /api/v1/schema/config` returns the Pydantic config schema.
The interactive Swagger/Redoc pages are not enabled. Paths below are relative
to `/api/v1`.

| Endpoint | Use |
| --- | --- |
| `GET /status`, `/health`, `/ready` | Engine identity/revisions and observed state; stream health; control command readiness. `/ready` remains available when orchestration is intentionally stopped or empty. |
| `GET /cameras`, `/cameras/{port}/{name}`, `/urls` | Camera definitions, observed status, and credential-free playback URLs. Names need only be unique **on the same RTSP port**. `/urls` excludes disabled streams unless `include_disabled=true`. |
| `POST /cameras`, `PATCH` or `DELETE /cameras/{port}/{name}` | Create, merge supplied fields, or remove a camera. `PATCH` is an RFC 7396 merge patch: `null` resets a field (including a nested `video` or `simulation` field) to its default. `{"enabled":false}` disables persistently. File paths are interpreted on the engine host, relative to the config (the symlink target when the config is a symlink); files are not uploaded. |
| `POST /cameras/{port}/{name}/actions` | `{"action":"start"}`, `stop` or `restart`: change transient playback without editing YAML. |
| `POST /engine/actions` | Start, stop or restart stream orchestration. Stop/restart require `"allow_disruption":true`. No action launches or terminates the daemon process. |
| `GET /replays`, `/replays/{port}/{name}`, `/sync-groups`, `/sync-groups/{name}` | Read-only views of advanced streams and groups. Use a full configuration plan for disruptive changes. |
| `GET /config` | Redacted declared/effective settings, override provenance and revisions. Not a raw YAML editor/export. Never submit the redacted result as replacement YAML. |
| `POST /config/plan`, `/config/reload`, `/config/apply` | Preview a full proposed YAML document (`{"text":"…"}`) or the edited local file, then apply its `plan_id` using its `base_revision`. Changes are scoped: a clock with a changed member re-forms (`reformed_sync_groups`, `restarted`), changed replays restart alone, a camera whose v2 `auth` alone changed keeps publishing (`credentials_changed`), and only server or ingest edits restart the engine (`engine_restart`). Plans that restart more than they change require explicit confirmation. Reload alone does not write or change streams. |
| `GET /operations/{id}`, `/logs`, `/events` | Poll completion, get recent backend logs, or subscribe to authenticated `text/event-stream` updates. |
| `POST /diagnostics/doctor`, `/diagnostics/probe` | Read-only backend capability check or bounded source inspection. Probe accepts `{"source":"clip.mp4"}` or `{"camera":{"port":8554,"name":"lobby"}}`. No caller-chosen executable or installation. |

**API v2.** `GET /api/v1/status` lists `api_versions`. When it
includes `2`, `/api/v2` serves the [camera model v2](camera-model.md#control-api-v2)
for v1 and v2 files alike: `cameras`, `scenes`, `replays`, `urls`, `config`,
`operations`, `logs`, `diagnostics` and `events`. With capability `v2-writes` it
also creates, replaces, patches and deletes cameras and scenes. These changes
take `If-Match` and `Idempotency-Key` as below, plus the query flags
`dry_run=true` (return the plan, change nothing) and `allow_disruption=true`
(required when the plan restarts more than the change edits; otherwise
`409 disruption_required` returns the plan). Media problems return
`422 admission_failed` with one reason code per camera, sensor and stream. Edits
need a `version: 2` file. With capability `scene-actions`, `POST
/scenes/{id}/actions` and actions on a camera with its own clock stop, start or
restart that clock alone. With capability `camera-rejoin`, actions on a scene
member stop it alone or rejoin it on the scene's running epoch. With capability `scoped-apply`, changes restart
only the cameras, clocks and replays they affect. With capability
`shared-pipeline`, the streams of a sensor outside a clock share one ffmpeg, so
they start, stop and restart together. With capability `assets`, `GET /assets`
lists the media files under `control.media_roots` and `POST /assets/probe`
describes one of them; with capability `asset-roots`, `PUT /assets/roots`
replaces the roots. See [Assets](camera-model.md#assets). With capability
`ingest-feeds`, `GET /ingest` lists the simulator feeds publishing to the
ingest, `POST /ingest/manifest` turns a simulator manifest into cameras
without creating them, `PUT` and `DELETE /ingest` turn the ingest on and
off, and an `ingest` event says when a feed starts or stops. See
[Simulator ingest](camera-model.md#simulator-ingest). With capability
`network-inputs`, `/inputs` saves network cameras by name, with their
password, and a sensor reads one with `source: input://<id>`; an `input`
event follows each change. See
[Saved inputs](camera-model.md#saved-inputs). With capability
`file-inputs`, `/inputs` also saves video files and captures, with a `path`
in place of a `url`; a sensor plays one by its path, and each input has a
`kind`. With capability `input-previews`, `GET /inputs/{id}/thumbnail` and
`/preview`, `GET /assets/thumbnail` and `/preview`, and
`GET /ingest/thumbnail` and `/preview` answer with a JPEG frame and a short
MP4 clip of an input, a media file or an ingest feed; see
[Thumbnails and previews](camera-model.md#thumbnails-and-previews). With
capability `camera-previews`, `GET /cameras/{id}/streams/{stream}/thumbnail`
and `/preview` do the same for what a camera's stream publishes: the engine
reads its own stream over loopback, with the credentials its readers need,
so effects and the stream's resolution show, and it counts as one more
reader for those few seconds. A stream that is not publishing is
`409 stream_not_publishing`, with the camera's and the stream's status in
`details`. With capability
`onvif-discovery`, `POST /inputs/scan` finds ONVIF cameras and
`POST /inputs/describe` reads one's stream URLs; see
[ONVIF discovery](camera-model.md#onvif-discovery). With capability
`encoders`, `GET /encoders` lists the encoders the engine's ffmpeg can use,
hardware ones included, and what `encoder: auto` picks; the doctor tests
them again, plans name what `auto` resolves to, and a stream's state names
its encoder. See [Encoders](camera-model.md#encoders). With capability
`device-cameras`, `GET /devices` lists the cameras of the engine's host,
`POST /devices/probe` the formats one offers, `PUT /devices` turns devices
on or off, and a sensor can read one as `device://<id>`; see
[Device cameras](device-cameras.md#control-api-v2). With capability
`reader-metrics`, the state of a stream and of its faulted copy lists each
reader with the packets and bytes sent to it, the loss it reports (and its
jitter, on the engine's own RTSP port), and who left and came back; see
[Reader measures](camera-model.md#reader-measures). With capability
`stream-metrics`, it also gives what the stream really sends: frame rate,
bitrate, keyframes and timestamp jumps; see
[Stream measures](camera-model.md#stream-measures). With capability
`metric-samples`, `GET /cameras/{id}/streams/{stream}/samples` returns the last
hour of both, one sample a second, and `GET /events?samples=true` adds them to
the events as they are taken; see
[Samples over time](camera-model.md#samples-over-time). With capability
`scenarios`, `POST /scenarios/check` checks a timeline of faults against the
cameras; see [Scenarios](scenarios.md). v2 events (`camera`,
`stream`, `scene`, plus `engine` and `config`) name cameras by ID and have their own cursors; a v1
`Last-Event-ID` returns `409 event_cursor_wrong_instance`.

**Write sequence.** On startup, wait for `GET /ready` to return `200`. Status is
available earlier; a valid camera edit before the first supervisor snapshot
returns `503` (`engine_starting`). Read the current config and retain its `ETag`. Send it in
`If-Match` with camera mutations, document proposals, and plan application. A
missing revision returns `428` and a stale one `412`; refetch instead of
overwriting someone else's edit. Use `Idempotency-Key` to retry the *same*
operation in this daemon's retained window. It is not an exactly-once guarantee
across a restart. Reusing the same key for a different action or payload
returns `422 idempotency_key_reused`. A key whose operation is no longer kept
(the daemon keeps the last 1,000) returns `409 idempotency_key_expired` instead of
running the request again. Configuration previews return a plan; accepted runtime work
returns `202`, an operation object and a `Location` to poll. A terminal `failed`
operation is a failure even if the initial request returned `202`.

```python
from pathlib import Path
from vcam.control import read_descriptor, read_token_file
from vcam.control_client import ControlClient

descriptor = read_descriptor(Path("cameras.yaml").resolve())
if descriptor is None:
    raise RuntimeError("no controlled owner")
# Local plaintext example; supply a verified SSLContext for private TLS.
client = ControlClient(
    descriptor["endpoint"], token=read_token_file(Path(descriptor["token_file"]))
)
assert client.request("GET", "status")["instance_id"] == descriptor["instance_id"]
config = client.request("GET", "config")
op = client.request(
    "POST",
    "cameras",
    {"name": "side", "source": "side.mp4"},
    revision=config["revision"],
    idempotency_key="add-side-once",
)
result = client.wait(op["id"])
```

For [camera model v2](camera-model.md#control-api-v2), `ControlClientV2` wraps
`/api/v2` with one method per resource and action. `connect` reads
`api_versions` from `GET /api/v1/status` and refuses an engine without v2
(`unsupported_api`). Camera and scene changes take `dry_run` (returns the
plan, changes nothing) and `allow_disruption`; without it, a change that
restarts anything else fails with `disruption_required` and the plan in
`details["plan"]`. Pass the `revision` you read to make the change fail with
`revision_mismatch` if the config changed since; `config()`, `cameras()` and
`camera()` leave the revision they read in `client.seen_revision`, and so does
a change the client waited for, so changes can be chained. Without a revision,
the client reads the current one just before writing, so the last writer wins.
Changes wait for their operation unless `wait=False`; an operation that the
engine accepted but could not complete raises `OperationFailed`.

Every change and action sends an `Idempotency-Key`, fresh unless you pass
`idempotency_key=`. A change can probe media before the engine answers, so
writes wait up to 60 s for an answer (reads 5 s). If none comes, the error is
`outcome_unknown`, not `unavailable`: the change may have been made. Resend it
with the same `idempotency_key` and the engine returns the original operation
instead of making the change twice. The package ships `py.typed`, so type
checkers see the client's annotations.

```python
from vcam.control_client_v2 import ControlClientV2

token = read_token_file(Path(descriptor["token_file"]))
client = ControlClientV2.connect(descriptor["endpoint"], token=token)
client.create_camera(
    {
        "id": "door",
        "sensors": [{"id": "cam", "source": "door.mp4"}],
        "streams": [{"name": "main", "sensor": "cam"}],
    }
)
plan = client.put_scene("entrance", {"cameras": ["gate", "door"]}, dry_run=True)
if plan["disruptive"]:
    print("restarts:", [c["id"] for c in plan["cameras"] if c["effect"] != "none"])
client.put_scene("entrance", {"cameras": ["gate", "door"]}, allow_disruption=True)
client.scene_action("entrance", "restart")
client.put_asset_roots(["media", "/srv/vcam/clips"])
for entry in client.assets("media")["entries"]:
    print(entry["kind"], entry.get("source", entry["path"]))
client.create_input({"id": "door-clip", "path": "door.mp4"})  # a file, saved by name
Path("door.jpg").write_bytes(client.input_thumbnail("door-clip"))  # one JPEG frame
Path("gate.mp4").write_bytes(client.camera_preview("gate", "main"))  # what it publishes
print(client.stream_samples("gate", "main")["samples"]["fps"])  # each second of the last hour
```

### The CLI on a v2 config

When the engine serves v2 and its config declares `version: 2`, `vcam camera`,
`vcam config` and the `vcam scene` group use `/api/v2`; `vcam status` says so on
its `api` line. On a v1 config they use v1, as before.

- Cameras are named by ID, or by display name when exactly one camera has it.
- A change is sent against the config revision the command read, so a change
  made by someone else in between fails with `revision_mismatch` (exit 2)
  instead of being overwritten; run the command again.
- If the config file on disk cannot be read (for example while it is being
  edited by hand), the CLI warns and uses v1, so `vcam status` and
  `vcam camera list` keep working; v1 refuses writes to a version 2 file.
- `vcam status` counts cameras, and the streams they publish separately.
- `vcam camera add SOURCE --name ID` creates one sensor (`cam`) and one stream
  (`main`). `--set` keys are camera fields, and `vcam camera edit --set` is a
  merge patch: `sensors` and `streams` are lists and are replaced whole.
- `add`, `edit`, `remove`, `enable` and `disable` accept `--dry-run` to print the
  plan, and `--allow-disruption` to accept restarting other cameras, replays
  or scenes.
  A refused change prints the plan and exits with status 2.
- `vcam scene list|get`, `vcam scene set ID --camera A --camera B [--replay R]`,
  `vcam scene remove ID` and `vcam scene start|stop|restart ID`.
- `vcam scenario check FILE`: what a [scenario](scenarios.md) would do, and why it could not run.
- `vcam scenario run FILE [--detach]`, `status [RUN]`, `stop [RUN]`: run it in the engine, follow it, end it.
- `vcam scenario list`, `note TEXT [--run RUN] [--at TIME]`, `record [RUN] [--samples FILE]`, `delete RUN`: the
  [record](scenarios.md#the-record-of-a-run) of a run.
- `vcam config plan|apply FILE` plans a `version: 2` document through v2.

Errors have the shape `{"error":{"code":"…","message":"…","request_id":"…","details":{}}}`.
Check the operation's `config_persisted`, `applied` and error details:
atomic replacement of the YAML and changing child processes are different
steps. Enabled local files are inspected before replacement; a missing file,
occupied listener, or media change after inspection does not update the YAML.
Changing control or host-clock settings requires a local daemon restart.
If persistence succeeded but runtime application failed, the new desired
configuration remains on disk. Inspect status and correct or reapply; do not
blindly retry the original edit. A successfully applied camera can still be
waiting for its upstream media source; check health or decode the RTSP feed
when playback readiness matters. A camera's runtime `generation` changes
when the publisher is replaced. Path readiness is sampled asynchronously;
`unknown` is not evidence that a newly started stream has decoded a frame.

Granular edits preserve existing YAML comments and relative source paths;
alias-based documents may require an explicit full-document plan. The config
directory must be writable for atomic replacement. Out-of-band edits are not
auto-applied: preview with reload and explicitly apply the plan. Advisory locks
protect cooperating VCAM writers, not external editors that ignore them.

## Client integration

Use the OpenAPI contract and authenticated streaming `fetch` for SSE; native
browser `EventSource` cannot attach a bearer header. Keep tokens out of query
strings and browser-persistent storage. Reconnect with `Last-Event-ID` using
the last dispatched ID. If the history expired, the instance changed, or a
subscriber receives `resync`, fetch fresh snapshots before resubscribing.
For shell clients, `vcam events --json` writes one JSON object per event to
stdout as it arrives, including when piped. Use `--since <id>` to resume.
Browser playback of RTSP is **not** enabled by the control API.

Clients must not infer devices or stream groupings from camera names. The
[camera model v2](camera-model.md) adds cameras with sensors and
streams, scenes, and `/api/v2`; until `GET /api/v1/status` lists `2` in
`api_versions`, treat each v1 camera as one device with one stream.

A client that disconnects should only close its subscriptions, not stop the
backend. Use the local OS service manager or Docker for daemon lifecycle,
independently of every connected client.
