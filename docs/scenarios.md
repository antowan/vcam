# Scenarios

A scenario is a stress test written once, as a timeline of faults across cameras, so that it can be repeated under
the same conditions. It is a file of its own, apart from the configuration of the engine: keep it with the tests it
belongs to. It names cameras that the engine already has.

The engine needs a version 2 configuration ([Camera model v2](camera-model.md)); `vcam config migrate` turns a
version 1 file into one.

This version reads a scenario and checks it against the cameras of a running engine (capability `scenarios`). It does
not run it yet.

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

The last three act on the stream's [faulted copy](network-faults.md), never on the stream itself. The stream needs one
before the run, so that readers are already on it: `network: {}` in its configuration serves a copy with no fault.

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
| `no_network_copy` | A `network`, `stall` or `reset` step targets a stream without a faulted copy |
| `published_together` | Another stream would stop too, because both come from one program (a main and a sub stream of one sensor, for example). Target both, or the camera |
| `too_late` | A step starts or ends after the scenario does |
| `overlap` | Two steps act on one stream at the same time. A step may start as another ends. A stream and its faulted copy are apart |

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
  "steps": [
    {"action": "disconnect", "targets": ["gate/main"], "firings": [{"at": 300.0, "until": 330.0}]}
  ]
}
```

`steps` has one entry per step of the file, in its order, with every time it fires, in seconds from the start of the
run. `path` counts steps from 0; messages and the command count them from 1. A text that is not a scenario returns
`422 validation_failed`, with its `errors`.

In Python: `ControlClientV2.check_scenario(text)`.
