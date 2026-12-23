"""The supervisor's side of the capture server: the process on a port and its programs.

The server itself is :mod:`vcam.capture_server`. A :class:`CaptureHost` owns its
process and the programs file it reads; a :class:`CaptureProgram` is one capture
sensor on it, which the supervisor starts and stops like any replay.
"""

from __future__ import annotations

import threading
import time
from collections.abc import Callable
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

from .capture_server import read_json, spec_hash, write_json
from .models import AuthSpec, ReplaySpec
from .processes import ManagedProcess


def program_routes(replay: ReplaySpec, auth: AuthSpec | None) -> list[dict[str, Any]]:
    """The routes of a program's spec: its exact stream, and the path derived streams read."""
    routes: list[dict[str, Any]] = []
    if replay.path is not None:
        credentials = {"username": auth.username, "password": auth.password} if auth else {}
        routes.append({"path": replay.path, **credentials})
    if replay.internal:
        routes.append({"path": replay.internal_path, "loopback_only": True, "track": replay.track})
    return routes


@dataclass
class CaptureHost:
    """The capture server on one port: one process, the programs it serves.

    The supervisor never restarts the server to change what it serves: it
    rewrites the programs file, and the server applies the difference.
    """

    port: int
    process: ManagedProcess
    programs_file: Path
    status_file: Path
    bind: str = "0.0.0.0"
    """The address it listens on (``captures.host``); it serves loopback as well."""
    udp_ports: str | None = None
    """Where its readers over UDP get their server ports (``captures.udp_ports``)."""
    programs: dict[str, dict[str, Any]] = field(default_factory=dict)

    def write(self) -> None:
        write_json(self.programs_file, {"programs": list(self.programs.values())})

    def put(self, name: str, spec: dict[str, Any]) -> None:
        self.programs[name] = spec
        self.write()
        if self.process.process is None:
            self.process.start()

    def drop(self, name: str) -> None:
        if self.programs.pop(name, None) is not None:
            self.write()

    def status(self, name: str) -> dict[str, Any] | None:
        """What the server reported for program ``name``'s current spec, if it has yet."""
        spec = self.programs.get(name)
        if spec is None or not self.process.running:
            return None
        report = read_json(self.status_file)
        if report is None or report.get("pid") != self.process.pid:
            return None
        program = report.get("programs", {}).get(name)
        if not isinstance(program, dict) or program.get("spec") != spec_hash(spec):
            return None  # Not applied yet: the server still plays the previous spec.
        return program

    def wait_applied(self, names: set[str], timeout: float, stop: threading.Event) -> None:
        """Wait until the server serves (or failed to serve) every program in ``names``.

        Readers that connect sooner would get a 404 for a capture still loading.
        """
        deadline = time.monotonic() + timeout
        while names and time.monotonic() < deadline and not stop.is_set():
            names = {name for name in names if self.status(name) is None}
            if names:
                stop.wait(0.1)


@dataclass
class CaptureProgram(ManagedProcess):
    """A capture camera's sensor, served as one program of its :class:`CaptureHost`.

    It stands in for a process so the supervisor treats it like any replay:
    starting it adds the program, stopping it removes it. A program is
    "running" while it is declared; the host's own process is what the
    monitor restarts if it fails.
    """

    host: CaptureHost | None = None
    spec: Callable[[], dict[str, Any]] | None = field(default=None, repr=False)

    @property
    def running(self) -> bool:
        return self.host is not None and self.name in self.host.programs

    @property
    def pid(self) -> int | None:
        return self.host.process.pid if self.host is not None else None

    def start(self) -> bool:
        assert self.host is not None and self.spec is not None
        self.host.put(self.name, self.spec())
        self.started_at = time.monotonic()
        return True

    def stop(self, timeout: float = 5.0) -> None:
        del timeout
        if self.host is not None:
            self.host.drop(self.name)

    def report(self) -> dict[str, Any]:
        """``state`` (as for streams), ``last_error``, ``readers``, ``late_packets``, ``loops``."""
        host = self.host
        if self.held:
            return {"state": "stopped"}
        if host is None or not self.running:
            return {"state": "failed"}
        status = host.status(self.name)
        if status is None:
            # The server is (re)starting, or has not reported this program yet.
            return {"state": "starting"}
        if status.get("status") != "running":
            return {"state": "failed", "last_error": status.get("error")}
        return {
            "state": "running",
            "readers": status.get("readers", 0),
            "late_packets": status.get("late_packets", 0),
            "loops": status.get("loops", 0),
        }
