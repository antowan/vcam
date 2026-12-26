# Scenarios

A scenario is a stress test written once, as a timeline of faults across cameras, so that it can be repeated under
the same conditions. It is a file of its own, apart from the configuration of the engine: keep it with the tests it
belongs to. It names cameras that the engine already has.

The engine needs a version 2 configuration ([Camera model v2](camera-model.md)); `vcam config migrate` turns a
version 1 file into one.

The engine checks a scenario against its cameras (capability `scenarios`) and runs it (capability `scenario-runs`).

```yaml
scenario: nightly-recovery
duration: 02:00:00
steps:
  - at: 00:05:00
    targets: [gate, door]
    action: disconnect
    for: 30s
  - at: 00:10:00
    targets: [lobby/main]
    action: network
    faults: {loss: 5, delay_ms: 80, jitter_ms: 40}
    for: 2m
    repeat: {every: 15m, times: 6}
  - at: 01:55:00
    targets: all
    action: restart
```

## The file

| Field | Meaning |
| --- | --- |
| `scenario` | The name: letters, digits, `_`, `.` and `-` |
| `duration` | How long a run lasts, up to 7 days |
| `seed` | A whole number that the random faults of the steps are drawn from ([Same conditions](#the-same-conditions-every-time)); 0 when left out |
| `steps` | 1 to 1,000 steps, in any order |

Each step has:

| Field | Meaning |
| --- | --- |
| `at` | When it fires, from the start of the run |
| `targets` | `all`, or a list of up to 1,000 cameras (`gate`), streams (`gate/main`) and scenes. A camera stands for all its streams. A scene and `all` stand for the cameras that are enabled |
| `action` | One of the [actions](#actions) below |
| `for` | How long the action lasts, at least 1 s. Until the end of the scenario when left out |
| `repeat` | `every`: the time from one start to the next, longer than `for`. `times`: how often the step fires in all, 2 or more; as often as fits when left out |
| `faults` | For the `network` action only: the faults, as in a stream's `network` ([Network faults](network-faults.md)), without `outage`: use `stall` or `reset` |

A time is `01:30:00`, `05:00` (five minutes), `1h30m`, `30s`, or a number of seconds, kept to the millisecond.
Quote an ID that YAML reads as something else, such as `"off"` or `"12"`.

A step must start and end within the scenario. All steps together can fire 5,000 times and name 5,000 targets. A key
given twice in one step is refused: most often, the `-` of the next step is missing.

## Actions

| Action | What a reader sees | Acts on |
| --- | --- | --- |
| `disconnect` | The stream ends, and comes back after `for` | The stream |
| `restart` | The stream ends and comes back at once. Takes no `for` | The stream |
| `network` | Lost, late, reordered or duplicated packets, or a bandwidth cap: what `faults` says | The faulted copy |
| `stall` | Nothing comes any more, and connections stay open | The faulted copy |
| `reset` | Connections are reset, and new ones refused | The faulted copy |
| `refuse` | New readers get `503 Service Unavailable`; those connected play on | The new readers of the faulted copy, or of a stream served as captured |
| `fail-auth` | New readers get `401 Unauthorized`, whatever their password; those connected play on | The new readers of the stream, and of its faulted copy |
| `black` | A black picture | The picture of the stream |
| `noise` | A strong grain over the picture, the same on every frame | The picture of the stream |
| `freeze` | The last picture, held | The picture of the stream |
| `degrade` | A picture made of large blocks | The picture of the stream |

`network`, `stall` and `reset` act on the stream's [faulted copy](network-faults.md), never on the stream itself. The
stream needs one before the run, so that readers are already on it: `network: {}` in its configuration serves a copy
with no fault.

### New readers turned away

`refuse` is a camera at its limit of connections, and `fail-auth` one whose password changed. Neither ends a connection:
a device under test meets them when it connects again, so give it a reason to, such as a `disconnect` that ends while
they last. They can act on a stream at the same time as any other action, but not both at once.

- `refuse` needs the engine's own RTSP server, as `network` does: MediaMTX, which serves the other URLs, cannot refuse a
  reader and keep the others. It acts on the faulted copy of a stream, or on the exact stream of a capture without one.
- `fail-auth` acts on every URL of the stream. It works without credentials in the configuration too.
- During a `stall` or a `reset`, new readers of the copy meet that instead.
- The engine reads its streams back to measure them. When a stream that fails to authenticate also stops, its measures
  come back only once `fail-auth` ends. A thumbnail or a preview of it can fail meanwhile.

Without a scenario, for one camera: `vcam camera refuse gate --for 30s`, `vcam camera fail-auth gate --for 5m`, and
`vcam camera accept gate` to end them early. See [Camera model](camera-model.md#new-readers-turned-away) for the API.

### Picture effects

`black`, `noise`, `freeze` and `degrade` change the picture only: readers stay connected, and frames keep coming at
their rate, with their sound. The faulted copy of the stream shows them too.

- **The streams start again once as the run starts, and once more as it ends.** A stream with a picture effect somewhere
  in the scenario is encoded for the time of the run, even one that passes its source through otherwise. `vcam scenario
  check` names the streams that start again, those of the same sensor included. The run is `preparing` until all of them
  publish, and its time starts after that. When one does not publish within 30 s, the run ends as `failed`.
- A stream that passes its source through keeps its codec, size and frame times. It keeps its bitrate when the source
  gives it, and otherwise gets one that follows its height: 4 Mbit/s at 1080p, 2 Mbit/s at 720p, 800 kbit/s below. It
  gets a keyframe every 2 s and the hardware encoder when one works. With `noise`, its bitrate is at least 4 Mbit/s:
  any lower, and the encoder smooths the noise away. A stream with settings of its own (`video`) keeps them.
- A file with a rotation tag, such as a phone video, keeps the orientation it is served with, unless another stream of
  its sensor is encoded already: it is then turned as that one is.
- Encoding takes processor time: name the streams that need an effect rather than `all`.
- An effect starts and ends about a second after its step is due, on one frame, and lasts as long as `for` says. The
  run gives the time of that frame. A stream that a `disconnect` or a `restart` has just given back gets the effect as
  soon as it publishes, and one whose source is down as it comes back, with an `error` in the run. A `disconnect` that
  starts as an effect ends cuts its last second.
- A stream has one effect at a time. When one starts as another ends, a few clean frames come between them.
- When a source stalls, stream time stops with it: an effect that is due meanwhile comes with the next frames, later
  than the run says.
- They need a stream that ffmpeg publishes in real time. A camera on a clock, a capture served as it is and a source
  with `realtime: false` are refused (`fixed_picture`); a capture's re-encoded stream is accepted.
- They need these filters in ffmpeg: `format`, `noise`, `pixelize`, `limiter`, `lagfun` and `drawbox`. The usual builds
  have them (`ffmpeg -filters` lists them). Without one, the run ends as `failed` and says which.

To give a camera such a fault for good, use a [simulation mode](simulation-modes.md).

## Check a scenario

```bash
vcam scenario check nightly.yaml -c cameras.yaml
```

It prints the streams each step acts on, when it first fires and how often. Nothing is changed. When the scenario
could not run on the engine as it is now, it gives every reason and exits with 1. A file that is not a scenario also
exits with 1, with the step and the field, or the line, that is wrong. An engine with a version 1 configuration exits
with 2.

| Code | Reason |
| --- | --- |
| `unknown_target` | No camera, stream or scene has this name |
| `camera_disabled` | The camera is disabled |
| `no_target` | `all` or a scene has no enabled camera |
| `not_running` | A stream is not running, or its faulted copy is not |
| `no_network_copy` | A `network`, `stall`, `reset` or `refuse` step targets a stream without a faulted copy |
| `fixed_picture` | A picture effect targets a stream on a clock, a capture served as it is, or a source with `realtime: false`; the message says which |
| `published_together` | Another stream would stop too, because both come from one program (a main and a sub stream of one sensor, for example). Target both, or the camera |
| `too_late` | A step starts or ends after the scenario does |
| `overlap` | Two steps act on one stream at the same time, its picture included. A step may start as another ends. A stream, its faulted copy and its new readers are apart |

## Run a scenario

```bash
vcam scenario run nightly.yaml -c cameras.yaml
```

The engine checks the scenario again, refuses it with every reason when it could not run, and otherwise plays it. The
command prints each step as it starts and ends, and exits with 1 when the run did not reach its end or a step failed.

- Every camera that plays a file starts again as the run starts, so its readers are cut once
  ([Same conditions](#the-same-conditions-every-time)).
- The engine runs the scenario, not the command. Ctrl-C, or a client that goes away, stops nothing. `--detach` starts
  the run and returns at once.
- One scenario runs at a time on an engine.
- `vcam scenario status` shows the latest run, and `vcam scenario stop` ends it. Both take the ID of a run.
  `stop` exits with 1 when the engine is too busy to have brought every stream back within 20 s; it still does.
- At the end of a run, on a stop, and when the engine stops, every stream a step acted on comes back: it starts again,
  its faulted copy gets the faults of its configuration back, its new readers are taken again, and its picture is
  served as before. The configuration never changes.
- A step that fails on one stream still acts on the others, and the run goes on. The run says what failed.
- A camera can be changed, stopped or started by hand during a run: the steps still act on it, and the end of a
  `disconnect` starts it. Changing the path or the port of a stream while a step holds it brings it back at once, and
  has the stream start again once more at its next picture effect. A step whose camera was removed or disabled fails,
  and the run says so.

A step starts when it is due, or a little later: the engine carries out one change at a time. A faulted copy takes up to
half a second to follow. The run gives the time at which the engine began each step, and the time at which it had undone
it.

A run is `preparing` until its files play from their start and its streams are ready for its picture effects, then
`running`.
It is over once `finished_at` is set, as:

| Status | Meaning |
| --- | --- |
| `completed` | It reached its duration |
| `failed` | A stream did not come back as the run started; no step fired. `error` says which and why |
| `stopped` | It was stopped |
| `interrupted` | The engine stopped during the run |

### The same conditions every time

Two runs of one scenario, on one configuration and one version of vcam, differ by what their readers do:

- **Files play from their start.** As a run starts, every enabled camera that plays a file or a capture starts again
  from its `start_offset`, targeted or not: a reader may play them all. They start together, scenes included. A
  stream that is stopped or failing is left as it is, and live sources and devices go on. The run says which streams
  started again (`rewinds`), and ends as `failed` if one of them does not come back.
- **The time of a run starts 5 s later**, or once every stream publishes if that takes longer, so that each file is
  at the same place at 00:00:00, within a few hundredths of a second on an engine that is not overloaded. Readers
  have these 5 s to connect again: give the first step a later `at` when yours need more.
- **Steps fire at the same times**, within half a second on an engine that is not overloaded.
- **Random faults repeat.** A `network` step whose `faults` have no `seed` gets one, made from the `seed` of the
  scenario, the `at` of the step and the stream. The same packets are lost in every run, counted from the start of
  the step, or from the first packet of a reader that comes later. Give the scenario another `seed` for another
  draw.
- A camera with the `flaky` [simulation mode](simulation-modes.md) begins its cycle again, with its stream up.

Some things are not repeated: what a live source or a device sends, the random faults that the configuration gives a
faulted copy without a `seed` of its own, and the cycle of its `outage`.

## The record of a run

The engine writes down each run on its own disk as it goes, and keeps it until you delete it:

- the scenario, every step as planned and as it happened, and how the run ended;
- the measures of every stream of the enabled cameras and of its readers, once a second;
- what was changed through the control API or the `vcam` commands during the run: the action, the camera, when, and
  how it went, not the values sent;
- your notes;
- the version of vcam, and the configuration the engine had as the run started, without its passwords.

```bash
vcam scenario note "camera 3 shown offline" -c cameras.yaml
vcam scenario list -c cameras.yaml
vcam scenario record --samples samples.jsonl -c cameras.yaml > run.json
vcam scenario delete <run> -c cameras.yaml
```

- `note` and `record` take the latest run, unless you give another one. `note --at 00:05:00` gives the time in the run;
  without it, the note is for now, so a run that is over needs it. A run takes 1000 notes.
- The measures of 8 hours take about 5 MB for 5 streams with a reader each, and 70 MB for 50 streams with two each.
- What is new goes to the disk every 5 s. An engine that is killed loses about that much: its run is then shown as
  `interrupted`.
- When the disk is full or too slow, the run goes on and its `record_error` says so: some of its measures are
  missing. A run whose record cannot be created at all is refused (`record_failed`).
- Records are in the `runs` folder beside that of the control token, readable by the user of the engine only. They
  belong to the configuration file: an engine started on it later has them too.

## Control API

`POST /api/v2/scenarios/check` with `{"text": "<the file>"}` changes nothing and returns:

```json
{
  "scenario": "nightly-recovery",
  "duration": 7200.0,
  "ok": false,
  "problems": [
    {"path": "steps.0.targets.1", "code": "unknown_target", "message": "no camera or scene 'door'"}
  ],
  "restarts": [],
  "rewinds": ["gate/main"],
  "steps": [
    {"action": "disconnect", "targets": ["gate/main"], "firings": [{"at": 300.0, "until": 330.0}]}
  ]
}
```

`restarts` has the streams that start again as a run starts, and once more as it ends, for its picture effects.
`rewinds` has those that start again as a run starts, from the start of their file. `steps` has one entry per step
of the file, in its order, with every time it fires, in seconds from the start of the run. `path` counts steps from
0; messages and the command count them from 1. A text that is not a scenario returns `422 validation_failed`, with
its `errors`.

| Request | What it does |
| --- | --- |
| `POST /api/v2/runs` | Runs the scenario in `{"text": "<the file>"}` and returns the run, `201`. `409 scenario_refused` has the `problems`, `409 run_active` the `id` of the run in progress |
| `GET /api/v2/runs` | The runs that are kept, the one in progress first, then the latest, without their `steps` and `firings` |
| `GET /api/v2/runs/{id}` | One run |
| `GET /api/v2/runs/{id}/record` | All that is kept of it but the measures: `run`, `actions`, `notes`, the scenario (`text`), `configuration`, `vcam_version` and `record_error` |
| `GET /api/v2/runs/{id}/samples` | Its measures, a line of JSON each (`application/x-ndjson`), in the order they were taken, up to now for a run in progress. A line has the fields of a [`sample` event](camera-model.md#events) |
| `POST /api/v2/runs/{id}/notes` | Adds the note `{"text": "…", "at": 312.5}` and returns it, `201`. `at` is in seconds from the start of the run; now if left out |
| `DELETE /api/v2/runs/{id}` | Deletes a run that is over |
| `POST /api/v2/runs/{id}/stop` | Ends a run. It answers when every stream is back, or after 20 s with a run whose `finished_at` is still `null` |

```json
{
  "id": "0f3c…", "scenario": "nightly-recovery", "status": "running", "error": null, "duration": 7200.0,
  "started_at": 1790000000.0, "finished_at": null, "elapsed": 312.5, "restarts": [], "rewinds": ["gate/main"],
  "steps": [{"action": "disconnect", "targets": ["gate/main"], "firings": [{"at": 300.0, "until": 330.0}]}],
  "firings": [
    {"step": 0, "at": 300.0, "until": 330.0, "started_at": 300.004, "ended_at": null,
     "error": null, "end_error": null}
  ],
  "actions": [
    {"at": 120.2, "kind": "camera.restart", "target": "door", "status": "succeeded", "error": null, "revision": null}
  ],
  "notes": [{"at": 310.0, "text": "gate shown offline"}],
  "vcam_version": "0.14.0", "record_error": null
}
```

`restarts` and `rewinds` are those of the check. `firings` has every firing of every step, by time: `at` and `until`
as planned, `started_at` and `ended_at` as they happened, all in seconds from the start of the run. Both stay `null`
for a step that never fired. `error` is what failed as the step fired, `end_error` what failed as its streams came
back; either can concern some of its streams only. The run's own `started_at` and `finished_at` are clock times;
until the run is `running`, `started_at` is when it was asked for and `elapsed` is 0. The run's own `error` is what
kept its streams from being ready, or from coming back at the end. `actions` has what was changed by hand, with the
`revision` of the configuration it made, if any.

The v2 event stream sends a `run` event with the fields of a firing, its `action` and its `targets`, when a step
`started`, `ended` or `failed` to fire (`phase`), and one without `phase` when the run ends.

In Python: `ControlClientV2.check_scenario(text)`, `start_run(text)`, `runs()`, `run(id)`, `stop_run(id)`,
`run_record(id)`, `run_samples(id)`, `add_note(id, text, at=None)` and `delete_run(id)`. The record needs the
capability `run-records`.
