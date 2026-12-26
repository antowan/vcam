# Network faults

A camera on a real network loses packets, arrives late, stalls and gets
disconnected. A stream with a `network` block shows a reader all of that, on
purpose and repeatably, without root, a proxy or a second machine.

The faults never touch the stream itself. The engine serves a **faulted copy**
beside it, so you can compare the two views of the same picture:

```
rtsp://host:8554/gate/main    the stream, clean, from MediaMTX
rtsp://host:8600/gate/main    its faulted copy, from the engine's own RTSP port
```

Port 8600 is the engine's own RTSP port. It also serves
[capture cameras](capture-cameras.md), which is why its setting is called
`captures.port`.

## Start

`network` belongs to a stream of a version 2 file
(`vcam config migrate` converts a version 1 file):

```yaml
version: 2
cameras:
  - id: gate
    sensors: [{id: cam, source: videos/gate.mp4}]
    streams:
      - name: main
        sensor: cam
        network:
          loss: 2          # 2 % of the packets
          loss_burst: 3    # lost about three at a time
          delay_ms: 80
          jitter_ms: 30
```

```bash
uv run --extra control vcam run -c cameras.yaml --control
ffplay -rtsp_transport udp rtsp://127.0.0.1:8600/gate/main   # faulted
ffplay -rtsp_transport udp rtsp://127.0.0.1:8554/gate/main   # clean
```

`network: {}` serves a copy with no fault. It costs little and gives a reader
a URL that stays the same while you turn faults on and off.

The copy is at the stream's own path. Two cases differ: the exact stream of a
capture camera is already on that port, so its copy is at `<path>-net`, and
`network.path` sets any other path. `GET /urls` and `vcam list` show every
copy. It takes the same credentials as the camera.

## The faults

Each reader of a copy has its own faults, as if each had its own link: without a
`seed`, two readers lose different packets. Every field is optional, and they combine.

| Field | Range | What it does to a reader's packets |
| --- | --- | --- |
| `loss` | 0-100 % | Drops that share of the RTP packets |
| `loss_burst` | 1-1000 | Mean length of a run of lost packets. `1` loses each packet on its own; the share lost stays `loss` |
| `delay_ms` | 0-10000 | Sends everything that much later |
| `jitter_ms` | 0-`delay_ms` | Makes the delay wander by up to that much either way. Packets stay in order |
| `reorder` | 0-100 % | Holds that share of the packets back, behind the next `reorder_gap` packets (3 by default) |
| `duplicate` | 0-100 % | Sends that share of the packets twice |
| `rate` | bit/s, `800k`, `2M` | Caps the bandwidth. Packets queue, and once the queue holds `queue_ms` (300 by default) of delay, new ones are dropped |
| `outage` | see below | Takes the link down from time to time |
| `seed` | integer | Makes the pattern of faults repeat. Without it, it is random |

RTCP is delayed with the rest but never lost, reordered or capped, so tools
that read sender reports keep working.

With a `seed`, the pattern is the same for every reader and every run, counted
from the reader's first packet, or from the moment its faults change: for
example its 12th, 13th and 57th packets are lost. Which pictures that breaks depends on where in the stream the reader
joined.

### Over UDP and over TCP

A reader chooses its transport, and the same faults look different on each:

| | UDP (`-rtsp_transport udp`) | TCP (`-rtsp_transport tcp`) |
| --- | --- | --- |
| `loss`, a full `rate` queue | A lossy network: gaps in the RTP sequence, broken pictures until the next keyframe | The same gaps. TCP itself never loses data, so this is a camera that throws packets away when its send queue is full, as many do |
| `reorder`, `duplicate` | What a reader's jitter buffer is there for | The same packets, out of order or twice, on the connection. Real cameras do not do this; a strict reader may complain |
| `delay_ms`, `jitter_ms`, `rate` | Late and uneven packets | Late and uneven packets, as on a slow link |
| `outage: stall` | Silence, and no answer to RTSP requests | The same, on a connection that stays open |
| `outage: reset` | The RTSP connection is reset, and the packets stop | The connection is reset |

To test a decoder or a jitter buffer, read over UDP. To test timeouts and
reconnection, either will do.

In Docker, a UDP reader needs the ports of `captures.udp_ports`; see
[Docker](docker.md).

### Outages

```yaml
network:
  outage: {mode: stall, interval: 60, duration: 5}
```

The link is healthy for `interval` seconds, then down for `duration` seconds,
again and again, for all readers of the copy at once.

- **`stall`**: every connection stays open and nothing is sent, not even an
  answer to an RTSP request. Does the reader notice, and how fast?
- **`reset`**: every connection is reset, and so is each new one until the outage
  ends. Does the reader come back, and how hard does it retry?

The `flaky` [simulation mode](simulation-modes.md) is a third case: the
**camera** goes away rather than the link. Its readers are disconnected, and
the server answers that the stream does not exist (`404`) until it returns.

| | `outage: stall` | `outage: reset` | `flaky` |
| --- | --- | --- | --- |
| Models | A dead link nobody reports | A switch or a firewall that fails | A camera that reboots |
| Open connections | Stay open, silent | Reset | Closed |
| A new connection meanwhile | Accepted, not answered | Reset | Answered `404` |
| The clean stream | Untouched | Untouched | Gone too |

## Change faults while a reader is connected

With `--control`, a `PATCH` of the camera changes the faults of the readers
that are connected, without disconnecting them:

```python
from vcam.control_client_v2 import ControlClientV2

client = ControlClientV2.connect("http://127.0.0.1:8765", token=token)


def faults(**network):
    streams = [{"name": "main", "sensor": "cam", "network": network}]
    client.patch_camera("gate", {"streams": streams})


faults()  # a clean copy
faults(loss=10, loss_burst=5)  # a bad minute
faults()  # clean again, same connection
```

`streams` is a list, and a `PATCH` replaces a list whole: send every stream of
the camera, not only the one you change. Adding or removing a `network` block
does not restart the stream or disconnect its readers either. Removing it ends
the copy and disconnects the copy's readers.

## See what was done

`GET /cameras/{id}` reports each copy in `state.streams[].network`:

```json
{
  "status": "running",
  "url": "rtsp://127.0.0.1:8600/gate/main",
  "readers": 1,
  "upstream": "reading",
  "last_error": null,
  "connections": [
    {"peer": "127.0.0.1:57543", "transport": "udp",
     "connected_at": 1782380471.52, "packets": 1461, "bytes": 1602300,
     "report": {"at": 1782380480.02, "lost": 14, "loss": 0.78, "jitter_ms": 4.1},
     "sent": 1463, "dropped": 14, "lost": 14,
     "queue_drops": 0, "outage_drops": 0, "slow_drops": 0, "duplicated": 9,
     "reordered": 13, "queued": 0, "outage": "up"}
  ],
  "clients": [
    {"address": "127.0.0.1", "connected": 1, "disconnections": 0,
     "reconnections": 0, "last_disconnected_at": null}
  ]
}
```

`connections` has one entry per reader, so a test can compare what the engine
dropped with what the reader noticed: `report` is the reader's own count of
what it missed, when it sends one, and `clients` says who left and came back
([Reader measures](camera-model.md#reader-measures)). `dropped` is the sum of `lost` (by
`loss`), `queue_drops` (behind `rate`), `outage_drops` and `slow_drops`.
`queued` is the number of packets waiting now, and `outage` is `up`, `stalled`
or `reset`.

`slow_drops` is not a fault you set: it counts what a reader over TCP missed
because it reads more slowly than the stream runs. The engine keeps up to 2048
packets for each reader of a copy, then drops the oldest, so one slow reader
holds back nobody else. An engine over its [budget](#cost) loses packets the
same way, for readers over UDP too. A copy of a capture camera waits for its
reader instead, and its `slow_drops` stays 0. A reader that takes nothing at
all for 10 seconds is disconnected (`server.write_timeout` applies to port
8554 only).

`upstream` is the copy's own read of the stream: `reading`, `connecting`, or
`idle` while the copy has no reader. It is `null` for a capture camera, whose
copy has no upstream.

`vcam list` prints the totals per copy.

## Good to know

- **Scenes.** The engine keeps a [scene](camera-model.md#synchronization) in
  step where it publishes. A copy's delay moves that stream against the others
  for its readers: that is the fault doing its job.
- **Simulation modes combine.** A `noise` camera with a lossy link is a valid
  camera; the mode shows on both URLs, the faults on the copy only.
- **Not covered:** slow or failing RTSP answers, corrupted payloads, RTCP
  loss, and one outage shared by several cameras.
- [Toxiproxy](network-chaos.md) still works in front of port 8554, for TCP
  readers.

## Cost

A copy costs one read of the stream, then work for every packet sent to every
reader. All of it, and the pacing of capture cameras, runs in one engine
process. What counts is the total number of packets it sends per second.

**Budget: stay under 35,000 packets per second to all readers together**, about
one CPU core. That is some 90 readers of a 720p stream of 400 packets/s, or 40
of a 1080p stream of 820 packets/s. Within it, a copy adds less than 5 ms
(median), and capture cameras on the same port are not sent later than without
any copy. The [stream measures](camera-model.md#stream-measures) read every
exact stream once, clients or not: count one more reader for each, or turn them
off with `control.stream_metrics: false`. Past the budget, copies and captures
both get late: spread the readers over several engines.

`scripts/network_load.py` measures it. It starts an engine with N file cameras
that each have a copy, plus one capture camera, and reads everything over TCP
on the same machine for 15 s:

| Host | Copies | Readers | Packets/s | CPU, % of a core | Added delay p50 / p95 | Capture lateness p95 / p99 |
| --- | --- | --- | --- | --- | --- | --- |
| Linux VM | none | 0 | 0 | 1 | - | 4.7 / 6.1 ms |
| Linux VM | 8 × 720p | 24 | 8,700 | 34 | 1.8 / 4.9 ms | 3.1 / 4.8 ms |
| Linux VM | 8 × 720p, faults | 24 | 8,600 | 32 | 87.6 / 115.5 ms | 0.6 / 1.0 ms |
| Linux VM | 8 × 1080p | 24 | 15,100 | 44 | 0.6 / 1.4 ms | 1.8 / 3.1 ms |
| Linux VM | 16 × 720p | 48 | 17,500 | 45 | 0.4 / 2.3 ms | 1.1 / 2.3 ms |
| Linux VM | 16 × 720p | 96 | 34,800 | 83 | 0.7 / 3.4 ms | 1.7 / 3.1 ms |
| Linux VM | 16 × 720p | 160 | 58,400 | 128 | 2.9 / 95.9 ms | 53.0 / 148.5 ms |
| macOS | none | 0 | 0 | 1 | - | 9.9 / 10.0 ms |
| macOS | 4 × 720p | 12 | 4,500 | 18 | 1.0 / 2.6 ms | 10.0 / 10.1 ms |
| macOS | 8 × 720p | 24 | 9,500 | 31 | 0.6 / 2.0 ms | 9.9 / 10.2 ms |
| macOS | 16 × 720p | 48 | 18,800 | 59 | 0.8 / 3.0 ms | 9.8 / 10.8 ms |
| macOS | 8 × 1080p | 24 | 18,800 | 65 | 2.5 / 8.2 ms | 10.0 / 11.3 ms |
| macOS | 16 × 1080p | 48 | 39,400 | 108 | 2.4 / 6.8 ms | 9.9 / 12.8 ms |
| macOS | 16 × 1080p, faults | 48 | 38,300 | 102 | 89.3 / 114.9 ms | 9.9 / 13.2 ms |
| macOS | 16 × 720p | 96 | 38,700 | 104 | 1.4 / 3.9 ms | 9.7 / 10.8 ms |
| macOS | 16 × 720p | 192 | 73,800 | 199 | 3.7 / 89.3 ms | 46.0 / 66.0 ms |

"Added delay" is how long after the clean stream each packet of a copy arrives.
"Capture lateness" is how long after its place in the capture each packet of
the capture camera arrives; the rows with no reader are the baseline. On macOS
that baseline is already 10 ms, because the system groups the timers the
engine waits on. The rows marked "faults" set `loss`, `delay_ms: 80`,
`jitter_ms: 30`, `reorder`, `duplicate` and `rate` together: they cost no more
than a copy without faults, and their delay is the one asked for.

macOS 26.6 on arm64 with 18 CPUs, and the Linux image in Docker Desktop's VM on
the same machine (4 CPUs, readers in the VM too). Not measured: a dedicated
Linux host, UDP readers, and readers across a real network.
