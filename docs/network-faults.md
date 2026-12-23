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
from the reader's first packet: for example its 12th, 13th and 57th packets are
lost. Which pictures that breaks depends on where in the stream the reader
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

faults()                             # a clean copy
faults(loss=10, loss_burst=5)        # a bad minute
faults()                             # clean again, same connection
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
    {"peer": "127.0.0.1:57543", "sent": 1463, "dropped": 14, "lost": 14,
     "queue_drops": 0, "outage_drops": 0, "duplicated": 9, "reordered": 13,
     "queued": 0, "outage": "up"}
  ]
}
```

`connections` has one entry per reader, so a test can compare what the engine
dropped with what the reader noticed. `dropped` is the sum of `lost` (by
`loss`), `queue_drops` (behind `rate`) and `outage_drops`. `queued` is the
number of packets waiting now, and `outage` is `up`, `stalled` or `reset`.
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

@@COST@@
