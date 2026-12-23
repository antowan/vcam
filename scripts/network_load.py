"""What faulted copies cost: CPU per reader, added latency, and captures sent late.

Run with ``uv run --extra control --extra prototype python -m scripts.network_load``.

It starts ``vcam run`` with ``--cameras`` file cameras, each with a ``network``
block (``--network``, ``{}`` by default), and one capture camera on the same
RTSP server. Every copy gets ``--readers`` readers over RTSP/TCP; 0 gives the
baseline, the capture camera alone. All of them are served by one process, so
what the copies cost shows in its CPU time and in the capture's pacing:

- ``cpu_percent``: CPU time of that process over the run, in % of one core.
- ``behind_ms``: how long after the clean stream each packet of the first
  camera's copy arrives, both read side by side. Meaningful when the faults
  add no delay.
- ``capture_late_ms``: how long after its place in the capture each packet of
  the capture camera arrives, from the earliest one.

The JSON report goes to ``--out``.
"""

from __future__ import annotations

import argparse
import hashlib
import json
import multiprocessing as mp
import os
import platform
import selectors
import shutil
import socket
import subprocess
import sys
import tempfile
import threading
import time
from pathlib import Path
from typing import Any

from scripts.sync_prototype.scale import _free_port, _percentiles, bitrate, clip_path, make_clip

SETTLE = 3.0
"""Seconds between the last reader's PLAY and the measurement."""


def record_capture(clip: Path, capture: Path, sdp: Path) -> None:
    """Send ``clip`` as RTP in real time and keep the packets as they arrive."""
    from vcam import rtp
    from vcam.pcap import PcapWriter

    with socket.socket(socket.AF_INET, socket.SOCK_DGRAM) as receiver:
        receiver.setsockopt(socket.SOL_SOCKET, socket.SO_RCVBUF, 4 << 20)
        receiver.bind(("127.0.0.1", 0))
        receiver.settimeout(2)
        port = receiver.getsockname()[1]
        sender = subprocess.Popen(
            ["ffmpeg", "-nostdin", "-v", "error", "-readrate", "1",
             "-readrate_initial_burst", "0.001", "-i", str(clip), "-c", "copy",
             "-bsf:v", "h264_mp4toannexb", "-sdp_file", str(sdp), "-f", "rtp",
             f"rtp://127.0.0.1:{port}?pkt_size=1400"],
        )  # fmt: skip
        packets: list[tuple[float, bytes]] = []
        try:
            while True:
                try:
                    data = receiver.recv(65536)
                except TimeoutError:
                    if sender.poll() is not None:
                        break
                    continue
                if not rtp.is_rtcp(data):
                    packets.append((time.time(), data))
        finally:
            sender.wait(10)
    if sender.returncode or not packets:
        raise RuntimeError(f"ffmpeg did not send {clip.name} as RTP")
    partial = capture.with_name(f".{os.getpid()}.{capture.name}")
    with PcapWriter(partial) as writer:
        for ts, data in packets:
            writer.write_udp(data, ts, src=("192.168.1.10", 40000), dst=("192.168.1.50", 60000))
    os.replace(partial, capture)  # A run cut short leaves no half capture behind.


def cpu_seconds(pid: int) -> float:
    """User and system time ``pid`` has used."""
    stat = Path(f"/proc/{pid}/stat")
    if stat.exists():
        fields = stat.read_text().rpartition(")")[2].split()
        return (int(fields[11]) + int(fields[12])) / os.sysconf("SC_CLK_TCK")
    out = subprocess.run(
        ["ps", "-o", "cputime=", "-p", str(pid)], capture_output=True, text=True, check=True
    ).stdout
    return parse_cputime(out)


def parse_cputime(text: str) -> float:
    """``ps``'s ``[hours:]minutes:seconds`` in seconds."""
    seconds = 0.0
    for part in text.strip().split(":"):
        seconds = seconds * 60 + float(part)
    return seconds


def lateness(
    arrivals: list[tuple[str, float]], offsets: dict[str, float], period: float
) -> list[float]:
    """How late each packet of a looped capture arrived, in ms after the earliest.

    ``offsets`` is each packet's place in the capture, in seconds; ``period``
    is the length of a loop, which is taken out whichever loop a packet is in.
    """
    found = [arrival - offsets[key] for key, arrival in arrivals if key in offsets]
    if not found:
        return []
    base = found[0]
    around = [(value - base + period / 2) % period - period / 2 for value in found]
    first = min(around)
    return [(value - first) * 1000 for value in around]


def _key(packet: bytes) -> str:
    # Without the 12-byte header: a loop rewrites its sequence and timestamp.
    return hashlib.blake2b(packet[12:], digest_size=12).hexdigest()


def _open(url: str) -> Any:
    from vcam.rtsp_client import RtspClient

    client = RtspClient(url, timeout=10)
    client.open()
    return client


def _drain(urls: list[str], ready: Any, stop: Any, out: Any) -> None:
    """Read every URL and throw it away, in one process."""
    clients, ended = [], 0
    try:
        with selectors.DefaultSelector() as selector:
            for url in urls:
                client = _open(url)
                clients.append(client)
                client._socket.setblocking(False)
                selector.register(client._socket, selectors.EVENT_READ)
                # Keep up with the readers already open while the rest connect.
                for item, _ in selector.select(0):
                    item.fileobj.recv(1 << 20)  # type: ignore[union-attr]
            ready.set()
            while not stop.is_set():
                for item, _ in selector.select(0.5):
                    if not item.fileobj.recv(1 << 20):  # type: ignore[union-attr]
                        selector.unregister(item.fileobj)
                        ended += 1
        out.put(("drain", ended))
    except Exception as exc:  # reported, not raised: the run fails with the reason
        out.put(("error", f"{type(exc).__name__}: {exc}"))
        ready.set()


def _probe(urls: dict[str, str], ready: Any, measure: Any, stop: Any, out: Any) -> None:
    """Note when each packet of each URL arrives, while ``measure`` is set."""
    seen: dict[str, list[tuple[str, float]]] = {name: [] for name in urls}

    def read(name: str, client: Any) -> None:
        try:
            for frame in client.frames():
                if stop.is_set():
                    return
                if frame.channel == 0 and measure.is_set():
                    seen[name].append((_key(frame.payload), time.perf_counter()))
        except Exception as exc:  # what it noted would cover a part of the run only
            if not stop.is_set():
                out.put(("error", f"the {name} reader stopped: {exc}"))

    try:
        clients = {name: _open(url) for name, url in urls.items()}
        threads = [
            threading.Thread(target=read, args=item, daemon=True) for item in clients.items()
        ]
        for thread in threads:
            thread.start()
        ready.set()
        stop.wait()
        for thread in threads:
            thread.join(5)
        for client in clients.values():
            client.close()
        out.put(("probe", seen))
    except Exception as exc:
        out.put(("error", f"{type(exc).__name__}: {exc}"))
        ready.set()


def _server_pid(engine: int) -> int:
    """The engine's RTSP server: a child of the engine (or of its launcher)."""
    out = subprocess.run(
        ["ps", "-axo", "pid=,ppid=,command="], capture_output=True, text=True, check=True
    ).stdout
    family = {engine}
    rows = [line.split(None, 2) for line in out.splitlines()]
    for _ in range(3):
        family |= {int(row[0]) for row in rows if int(row[1]) in family}
    found = [int(r[0]) for r in rows if int(r[0]) in family and "capture-server" in r[2]]
    if len(found) != 1:
        raise RuntimeError(f"expected one capture server, found {found}")
    return found[0]


def run(args: argparse.Namespace) -> dict[str, Any]:
    from vcam import replay_source
    from vcam.binaries import resolve_binary
    from vcam.control_client import ControlClientError
    from vcam.control_client_v2 import ControlClientV2

    width, height = (int(v) for v in args.size.split("x"))
    cache = Path(args.cache).expanduser()
    cache.mkdir(parents=True, exist_ok=True)
    clip = clip_path(cache, width, height)
    if not clip.exists():
        make_clip(clip, width, height)
    capture, sdp = clip.with_suffix(".pcap"), clip.with_suffix(".sdp")
    if not capture.exists():
        record_capture(clip, capture, sdp)
    recorded = replay_source.load(capture, sdp_override=sdp)
    period = recorded.loop_period()
    assert period, "a capture of one clip loops"
    offsets: dict[str, float] = {}
    repeated: set[str] = set()
    for entry in recorded.timeline:
        key = _key(entry.data)
        if key in offsets:
            repeated.add(key)
        offsets[key] = entry.offset
    for key in repeated:  # e.g. parameter sets: which one arrived cannot be told
        del offsets[key]

    work = Path(tempfile.mkdtemp(prefix="vcam-load-"))
    rtsp, api, control, captures = (_free_port() for _ in range(4))
    network = json.loads(args.network)
    cameras: list[dict[str, Any]] = [
        {
            "id": f"cam{index}",
            "sensors": [{"id": "s", "source": str(clip)}],
            "streams": [{"name": "main", "sensor": "s", "network": network}],
        }
        for index in range(args.cameras)
    ]
    cameras.append(
        {
            "id": "lobby",
            "sensors": [{"id": "s", "source": str(capture), "sdp": str(sdp)}],
            "streams": [{"name": "main", "sensor": "s"}],
        }
    )
    document = {
        "version": 2,
        "server": {"host": "127.0.0.1", "rtsp_port": rtsp, "api_port": api, "rtp_port": 24000},
        "control": {"port": control},
        "captures": {"port": captures},
        "cameras": cameras,
    }
    config = work / "cameras.yaml"
    config.write_text(json.dumps(document))
    binary = resolve_binary(allow_download=args.download)

    context = mp.get_context("spawn")
    stop, measure, out = context.Event(), context.Event(), context.Queue()
    clean = [f"rtsp://127.0.0.1:{rtsp}/cam{index}/main" for index in range(args.cameras)]
    copies = [f"rtsp://127.0.0.1:{captures}/cam{index}/main" for index in range(args.cameras)]
    probes = {"capture": f"rtsp://127.0.0.1:{captures}/lobby/main"}
    drained = [url for url in copies for _ in range(args.readers)]
    if drained:
        probes |= {"clean": clean[0], "copy": drained.pop(0)}
    log = (work / "run.log").open("w")
    command = [sys.executable, "-m", "vcam", "run", "--config", str(config), "--control"]
    command += ["--mediamtx-binary", str(binary)]
    engine = subprocess.Popen(
        command,
        stdout=log,
        stderr=subprocess.STDOUT,
        env={**os.environ, "VCAM_STATE_DIR": str(work / "state")},
    )
    workers: list[Any] = []
    results: dict[str, Any] = {}

    def check() -> None:
        if engine.poll() is not None:
            raise RuntimeError((work / "run.log").read_text()[-2000:])
        if not out.empty():
            kind, value = out.get()
            raise RuntimeError(f"a reader stopped: {kind} {value}")

    def states() -> dict[str, dict[str, Any]]:
        return {c["id"]: c["state"]["streams"][0] for c in client.cameras()}

    try:
        deadline = time.monotonic() + 120
        while True:
            check()
            tokens = list((work / "state" / "control").glob("*.token"))
            try:
                if tokens:
                    token = tokens[0].read_text().strip()
                    client = ControlClientV2.connect(f"http://127.0.0.1:{control}", token=token)
                    if all(s["status"] == "running" for s in states().values()):
                        break
            except ControlClientError:
                pass
            if time.monotonic() > deadline:
                raise RuntimeError((work / "run.log").read_text()[-2000:])
            time.sleep(0.5)
        for target, arguments in ((_drain, (drained,)), (_probe, (probes,))):
            ready = context.Event()
            extra = (ready, stop, out) if target is _drain else (ready, measure, stop, out)
            workers.append(context.Process(target=target, args=(*arguments, *extra)))
            workers[-1].start()
            if not ready.wait(60):
                raise RuntimeError("the readers did not connect in 60 s")
            check()
        time.sleep(SETTLE)
        check()
        pid = _server_pid(engine.pid)
        measure.set()
        cpu, started = cpu_seconds(pid), time.monotonic()
        time.sleep(args.seconds)
        load = os.getloadavg()[0]
        cpu, elapsed = cpu_seconds(pid) - cpu, time.monotonic() - started
        measure.clear()
        check()
        final = states()
        stop.set()
        for _ in workers:
            kind, value = out.get(timeout=30)
            results[kind] = value
        if "error" in results:
            raise RuntimeError(results["error"])
    finally:
        stop.set()
        for worker in workers:
            worker.join(10)
            if worker.is_alive():
                worker.kill()
        engine.terminate()
        try:
            engine.wait(20)
        except subprocess.TimeoutExpired:
            engine.kill()
        log.close()
        shutil.rmtree(work, ignore_errors=True)

    seen = results["probe"]
    behind: list[float] = []
    if "copy" in seen:
        # A looped clip repeats its packets: compare each with the nearest one.
        clean_at: dict[str, list[float]] = {}
        for key, arrival in seen["clean"]:
            clean_at.setdefault(key, []).append(arrival)
        for key, arrival in seen["copy"]:
            near = min((arrival - at for at in clean_at.get(key, [])), key=abs, default=None)
            if near is not None and abs(near) < period / 2:
                behind.append(near * 1000)
    links = [
        link
        for name, state in final.items()
        if name != "lobby"
        for link in (state.get("network") or {}).get("connections", [])
    ]
    late = lateness(seen["capture"], offsets, period)
    return {
        "host": f"{platform.system()} {platform.machine()}, {os.cpu_count()} CPUs",
        "python": platform.python_version(),
        "size": args.size,
        "bitrate": bitrate(height),
        "cameras": args.cameras,
        "readers": args.cameras * args.readers,
        "network": network,
        "seconds": round(elapsed, 1),
        "load_average": round(load, 1),
        "cpu_percent": round(cpu / elapsed * 100, 1),
        "behind_ms": _percentiles(behind),
        "capture_late_ms": _percentiles(late),
        "readers_ended": results["drain"],
        "links": {
            key: sum(int(link.get(key) or 0) for link in links)
            for key in (
                "sent",
                "dropped",
                "lost",
                "queue_drops",
                "slow_drops",
                "duplicated",
                "reordered",
            )
        },
        "connected": len(links),
    }


def main() -> None:
    parser = argparse.ArgumentParser(description=(__doc__ or "").splitlines()[0])
    parser.add_argument("--size", default="1280x720")
    parser.add_argument("--cameras", type=int, default=4)
    parser.add_argument("--readers", type=int, default=1, help="readers of each copy")
    parser.add_argument("--network", default="{}", help="the network block, as JSON")
    parser.add_argument("--seconds", type=int, default=30)
    parser.add_argument("--cache", default=os.path.join(tempfile.gettempdir(), "vcam-scale"))
    parser.add_argument("--download", action="store_true", help="allow a MediaMTX download")
    parser.add_argument("--out", type=Path)
    args = parser.parse_args()
    report = run(args)
    text = json.dumps(report, indent=2)
    if args.out:
        args.out.write_text(text + "\n")
    print(text)


if __name__ == "__main__":
    main()
