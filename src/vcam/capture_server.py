"""The capture server: the engine's own RTSP port, every capture camera and relay on it.

MediaMTX re-packetizes what it serves, so the exact stream of a capture camera
comes from vcam's own replay server instead (:mod:`vcam.rtsp_replay`). One
process serves all of them on the capture port, one *program* per capture
sensor, told apart by path as MediaMTX tells cameras apart on 8554.

The supervisor describes the programs in a JSON file and rewrites it on every
change; the server re-reads it and adds, replaces or removes only the programs
that changed, so a change to one camera disconnects only that camera's
readers. It reports each program's state in a status file next to it.

Programs file::

    {"programs": [{
        "name": "lobby/cam",
        "source": "/media/lobby.pcap",
        "sdp": null,
        "speed": 1.0,
        "epoch_ns": null,            # a scene's shared timeline, else its own
        "loop_period": null,
        "routes": [
            {"path": "lobby/main", "username": "u", "password": "p"},
            {"path": "lobby/main-net", "username": "u", "password": "p",
             "network": {"loss": 2, "delay_ms": 80}},   # a faulted copy
            {"path": "_vcam/lobby/cam", "loopback_only": true}
        ]
    }, {
        "name": "gate/main",                 # a faulted copy of a MediaMTX stream
        "relay": {"url": "rtsp://127.0.0.1:8554/gate/main",
                  "username": "u", "password": "p"},
        "routes": [{"path": "gate/main", "username": "u", "password": "p",
                    "network": {"delay_ms": 80}}]
    }]}

A ``relay`` program reads its stream from ``url`` while it has readers
(:mod:`vcam.rtsp_relay`); the credentials are the ones its upstream asks for.
"""

from __future__ import annotations

import contextlib
import hashlib
import json
import logging
import os
import tempfile
import threading
import time
from pathlib import Path
from typing import Any

from . import replay_source
from .errors import VcamError
from .netfaults import NetworkFaults, OutageMode
from .rtsp_relay import RelayFeed, RelayProgram, Upstream
from .rtsp_replay import Program, ReplayServer, Route, Served

logger = logging.getLogger("vcam")

#: How often the server checks the programs file for a change.
POLL_INTERVAL = 0.25
#: How often the server rewrites its status file.
STATUS_INTERVAL = 1.0
#: The path prefix of the routes derived streams read, from loopback only.
INTERNAL_PREFIX = "_vcam"


def internal_path(camera: str, sensor: str) -> str:
    """Where the derived streams of ``camera``'s capture ``sensor`` read it."""
    return f"{INTERNAL_PREFIX}/{camera}/{sensor}"


def write_json(path: Path, payload: dict[str, Any]) -> None:
    """Write ``payload`` atomically, readable by its owner only (it holds passwords)."""
    path.parent.mkdir(parents=True, exist_ok=True)
    fd, temporary = tempfile.mkstemp(prefix=f".{path.name}.", dir=path.parent)
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as handle:
            json.dump(payload, handle, indent=2, sort_keys=True)
        os.chmod(temporary, 0o600)
        os.replace(temporary, path)
    except BaseException:
        with contextlib.suppress(OSError):
            os.unlink(temporary)
        raise


def read_json(path: Path) -> dict[str, Any] | None:
    """The JSON object in ``path``, or None while it is missing or being replaced."""
    try:
        payload = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return None
    return payload if isinstance(payload, dict) else None


def spec_hash(spec: dict[str, Any]) -> str:
    """Identifies one version of a program spec, so a reader of the status knows
    whether the server has applied the spec it wrote."""
    return hashlib.sha256(json.dumps(spec, sort_keys=True).encode()).hexdigest()[:16]


def _playback(spec: dict[str, Any]) -> dict[str, Any]:
    """The part of a program spec that decides what it plays: all but its routes."""
    return {key: value for key, value in spec.items() if key != "routes"}


def _routes(spec: dict[str, Any]) -> tuple[Route, ...]:
    return tuple(
        Route.build(
            str(route["path"]),
            route.get("username"),
            route.get("password"),
            loopback_only=bool(route.get("loopback_only", False)),
            track=route.get("track"),
            faults=NetworkFaults.model_validate(route["network"]) if "network" in route else None,
            down=OutageMode(route["down"]) if route.get("down") else None,
        )
        for route in spec.get("routes", [])
    )


class CaptureServer:
    """Keep a :class:`ReplayServer` serving the programs a JSON file describes."""

    def __init__(self, server: ReplayServer, programs_file: Path, status_file: Path | None) -> None:
        self.server = server
        self.programs_file = programs_file
        self.status_file = status_file
        self._specs: dict[str, dict[str, Any]] = {}
        self._errors: dict[str, str] = {}
        self._stamp: tuple[int, int] | None = None

    def reload(self) -> bool:
        """Apply the programs file if it changed since the last call."""
        try:
            info = self.programs_file.stat()
        except OSError:
            return False
        stamp = (info.st_mtime_ns, info.st_size)
        if stamp == self._stamp:
            return False
        payload = read_json(self.programs_file)
        if payload is None:
            return False  # Being replaced; the next poll sees the new file.
        self._stamp = stamp
        self.apply([spec for spec in payload.get("programs", []) if isinstance(spec, dict)])
        return True

    def apply(self, specs: list[dict[str, Any]]) -> None:
        wanted = {str(spec["name"]): spec for spec in specs}
        for name in [name for name in self._specs if name not in wanted]:
            self.server.remove_program(name)
            del self._specs[name]
            self._errors.pop(name, None)
            logger.info("capture %s: removed", name)
        for name, spec in wanted.items():
            if self._specs.get(name) == spec and name not in self._errors:
                continue
            self._serve(name, spec)

    def _serve(self, name: str, spec: dict[str, Any]) -> None:
        old_spec = self._specs.get(name)
        old = self.server.programs.get(name)
        self._specs[name] = spec
        try:
            routes = _routes(spec)
            same = old_spec is not None and _playback(old_spec) == _playback(spec)
            program: Served
            if "relay" in spec:
                program = self._relay(name, spec, routes, old if same else None)
            else:
                program = self._capture(name, spec, routes, old if same else None)
            self.server.add_program(program)
        except (VcamError, OSError, ValueError, KeyError, TypeError) as exc:
            self.server.remove_program(name)
            self._errors[name] = str(exc)
            logger.error("capture %s: cannot serve it: %s", name, exc)
            return
        self._errors.pop(name, None)
        paths = ", ".join(self.server.rtsp_url(path=route.path) for route in routes)
        logger.info("capture %s: serving %s", name, paths)

    @staticmethod
    def _relay(
        name: str, spec: dict[str, Any], routes: tuple[Route, ...], old: Served | None
    ) -> RelayProgram:
        if isinstance(old, RelayProgram):
            feed = old.feed  # Only who may read it, or where, changed: keep reading.
        else:
            relay = spec["relay"]
            upstream = Upstream(str(relay["url"]), relay.get("username"), relay.get("password"))
            feed = RelayFeed(upstream, name=name)
        return RelayProgram(feed, name=name, routes=routes)

    @staticmethod
    def _capture(
        name: str, spec: dict[str, Any], routes: tuple[Route, ...], old: Served | None
    ) -> Program:
        if isinstance(old, Program):
            # Only who may read it, or where, changed: keep the timeline.
            source, epoch_ns = old.source, old.epoch_ns
        else:
            sdp = spec.get("sdp")
            source = replay_source.load(
                Path(spec["source"]), sdp_override=Path(sdp) if sdp else None
            )
            for warning in source.warnings:
                logger.warning("capture %s: %s", name, warning)
            epoch = spec.get("epoch_ns")
            # Outside a scene every program still plays one timeline for all
            # of its readers, like a real camera: this one starts now.
            epoch_ns = int(epoch) if epoch is not None else time.monotonic_ns()
        loop_period = spec.get("loop_period")
        return Program(
            source,
            name=name,
            routes=routes,
            speed=float(spec.get("speed", 1.0)),
            epoch_ns=epoch_ns,
            loop_period=float(loop_period) if loop_period is not None else None,
        )

    def status(self) -> dict[str, Any]:
        programs = self.server.programs
        report: dict[str, Any] = {}
        for name, spec in self._specs.items():
            program = programs.get(name)
            if program is None:
                report[name] = {
                    "status": "failed",
                    "error": self._errors.get(name),
                    "spec": spec_hash(spec),
                }
                continue
            shared = program.shared if isinstance(program, Program) else None
            report[name] = {
                "status": "running",
                "spec": spec_hash(spec),
                "readers": self.server.readers(name),
                "paths": self.server.readers_by_path(name),
                "connections": self.server.clean_readers(name),
                "late_packets": program.late_packets,
                "loops": shared.loops(time.monotonic_ns()) if shared is not None else 0,
            }
            if isinstance(program, RelayProgram):
                report[name]["relay"] = program.feed.state
            faulted = self.server.faulted_readers(name)
            if faulted:
                report[name]["network"] = faulted
        return {
            "pid": os.getpid(),
            "port": self.server.port,
            "programs": report,
            "clients": self.server.history.clients(),
        }

    def write_status(self) -> None:
        if self.status_file is not None:
            write_json(self.status_file, self.status())

    def run(self, stop: threading.Event) -> None:
        """Serve until ``stop`` is set, following the programs file."""
        # Load the programs before answering: the listener is already bound, so
        # a reader that connects meanwhile waits in the backlog instead of
        # getting a 404 for a program that is still loading.
        self.reload()
        self.write_status()
        self.server.start()
        last_status = time.monotonic()
        try:
            while not stop.is_set():
                changed = self.reload()
                now = time.monotonic()
                if changed or now - last_status >= STATUS_INTERVAL:
                    self.write_status()
                    last_status = now
                stop.wait(POLL_INTERVAL)
        finally:
            self.server.shutdown()


__all__ = ["INTERNAL_PREFIX", "CaptureServer", "internal_path", "read_json", "write_json"]
