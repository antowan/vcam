# Media paths: which differences stay and which close

> **Status: proposed.** The table of what each path supports, and plans that
> name each stream's path, are implemented (capability `media-paths`, see
> [Media paths](../camera-model.md#media-paths)). This page sorts the
> remaining differences into those that are by design and those planned to
> close, each with its own issue. Tracked in #104.

## Problem

A stream lands on one of three media paths: `ffmpeg` (no clock), `clock`
(the synchronized publishers of a camera clock or an active scene) and
`capture` (the exact stream of a capture camera). Each supports a different
set of stream settings. Admission refuses what a path cannot do, so behaviour
is defined, but every new stream feature risks being built up to three times,
or landing on one path and silently missing from the others.

## Differences by design

These follow from what the path is for. Closing them would change what the
path promises, so they stay, and the refusal is the feature.

| Difference | Why it stays |
| --- | --- |
| `capture` serves the capture byte for byte: no transcoding, effects, frame rate or codec change | The exact stream exists to replay what a camera really sent, payloads and order included. Anything that changes the bytes is a derived stream, which `ffmpeg` serves on the camera's port. |
| `clock` keeps the sensor's frame rate and frame count (no `video.fps`) | Members are frame-locked: frame *n* of every member is sent at the same instant, so every member needs the same frame grid. |
| `clock` refuses the timing effects `frozen`, `stutter` and `flaky` | They simulate a stream whose own timing fails (a frame a second, a freeze then a jump, a dropped connection), which is the opposite of a frame-locked timeline. Use them on a camera without a clock, or `sync_sensors: false`. |
| `clock` and `capture` refuse the picture effects of a scenario (`black`, `noise`, `freeze`, `degrade`) | They are switched inside an ffmpeg that encodes the stream as it plays. A clock sends frames rendered before it started, and an exact stream those of the capture. Use them on a camera without a clock, or on a capture's re-encoded stream. |
| `clock` and `capture` always loop in real time, with no `start_offset` | A shared timeline loops at one period from one epoch. An offset or a one-shot play would put the member off it. |
| `clock` publishes to MediaMTX over TCP only | The publish leg is local. Loss on it would break alignment without simulating anything a reader sees; readers still pick UDP, multicast or TCP from MediaMTX. Network faults for readers are a separate feature (#115). |
| Live and device sources never run on a clock | They have no timeline to align: only recorded footage loops. |
| `clock` renders transcoded streams and effects once, software encoder first | The render is made once and checked frame by frame, so encode speed matters little and the bitstream stays the same on every machine. A hardware encoder takes over when no software one is usable, which covers builds without `libx264`. |

## Differences that can close

These come from how a path is built today, not from what it promises. Each is
tracked in its own issue.

| Difference | Why it can close | Issue |
| --- | --- | --- |
| H.265 on a clock, copied and rendered | Admission and the synchronized publishers parse H.264 only; HEVC has the same closed-GOP and frame-grid properties a clock needs | #145 |
| A capture camera with derived streams in a scene | Its derived streams follow the exact stream through a relay that is not frame-locked; rendering them once from the capture, as a clock renders a transcoded file, would put them on the scene's clock | #146 |
| Audio on a clock | Audio is not frame-aligned to video, so a clock needs a rule for how audio loops; that is an open camera model question | #121 |

v1 `replays:` are served like `capture`, by a replay server on their own
port. They go away with version 1 (#102); capture cameras replace them.

## Rule for new stream features

So the paths do not drift further:

1. A change that adds a stream setting adds its row to the
   [Media paths](../camera-model.md#media-paths) table, with every path
   filled in.
2. On a path that cannot do it, admission refuses the setting with a message
   that names it. On a clock that message ends with the pointer to the
   table, like the existing refusals.
3. A path that should do it but does not yet gets an issue, listed above.
