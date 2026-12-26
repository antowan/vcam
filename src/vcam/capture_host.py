"""The supervisor's side of the capture server: the process on a port and its programs.

The server itself is :mod:`vcam.capture_server`. A :class:`CaptureHost` owns its
process and the programs file it reads; a :class:`CaptureProgram` is one capture
sensor on it, which the supervisor starts and stops like any replay. A stream's
faulted copy (:class:`~vcam.models.NetworkCopySpec`) is a route of a capture
program or a relay program of its own; the host keeps them apart from the
programs, so a change of faults rewrites the file once and restarts nothing.
"""

from __future__ import annotations

import threading
import time
from collections.abc import Callable, Mapping
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

from .capture_server import read_json, spec_hash, write_json
from .models import AuthSpec, CameraStack, NetworkCopySpec, ReplaySpec
from .netfaults import NetworkFaults, OutageMode, Refusal
from .processes import ManagedProcess

#: What a reader of a faulted copy meets, as the observed state names it.
OUTAGE_STATES = {"up": "up", "stall": "stalled", "reset": "reset"}

#: What the server measured of each reader (:class:`~vcam.reader_stats.ReaderStats`).
READER_MEASURES = ("transport", "connected_at", "packets", "bytes", "report")


def _reader(entry: dict[str, Any]) -> dict[str, Any]:
    return {"peer": entry.get("peer"), **{key: entry.get(key) for key in READER_MEASURES}}


def _at(status: dict[str, Any], key: str, path: str | None) -> list[dict[str, Any]]:
    """The readers of ``path`` alone in a program's ``key`` list."""
    return [e for e in status.get(key, []) if isinstance(e, dict) and e.get("path") == path]


def program_routes(replay: ReplaySpec, auth: AuthSpec | None) -> list[dict[str, Any]]:
    """The routes of a program's spec: its exact stream, and the path derived streams read."""
    routes: list[dict[str, Any]] = []
    if replay.path is not None:
        credentials = {"username": auth.username, "password": auth.password} if auth else {}
        routes.append({"path": replay.path, **credentials})
    if replay.internal:
        routes.append({"path": replay.internal_path, "loopback_only": True, "track": replay.track})
    return routes


@dataclass(frozen=True)
class LinkFault:
    """What a copy's link does for a while, in place of what its configuration says."""

    faults: NetworkFaults | None = None
    down: OutageMode | None = None


def copy_route(
    copy: NetworkCopySpec, auth: AuthSpec | None, link: LinkFault | None = None
) -> dict[str, Any]:
    """The route that serves ``copy``, with the credentials its readers need."""
    credentials = {"username": auth.username, "password": auth.password} if auth else {}
    faults = link.faults if link is not None and link.faults is not None else copy.faults
    route = {
        "path": copy.path,
        **credentials,
        "network": faults.model_dump(mode="json", exclude_defaults=True),
    }
    if link is not None and link.down is not None:
        route["down"] = link.down.value
    return route


def relay_program(
    copy: NetworkCopySpec, route: dict[str, Any], url: str, upstream_auth: AuthSpec | None
) -> dict[str, Any]:
    """The relay program that serves ``copy`` of the MediaMTX stream at ``url``, at ``route``."""
    credentials = (
        {"username": upstream_auth.username, "password": upstream_auth.password}
        if upstream_auth
        else {}
    )
    return {
        "name": copy.name,
        "relay": {"url": url, **credentials},
        "routes": [route],
    }


def served_copies(
    stack: CameraStack, links: Mapping[str, LinkFault] | None = None
) -> dict[int, dict[str, NetworkCopy]]:
    """The faulted copies ``stack`` declares, by capture port and name, as hosts serve them.

    A copy of an exact stream is a route of its capture program; any other
    copy is a relay program that reads its stream as its readers would.
    ``links`` are the faults set for a while, by the name of the copy.
    """
    links = links or {}
    wanted: dict[int, dict[str, NetworkCopy]] = {}
    for copy in stack.enabled_copies:
        auth = stack.copy_auth(copy)
        route = copy_route(copy, auth, links.get(copy.name))
        entry = (
            NetworkCopy(route=route, program=copy.program)
            if copy.program is not None
            else NetworkCopy(
                route=route, relay=relay_program(copy, route, stack.copy_upstream(copy), auth)
            )
        )
        wanted.setdefault(copy.port, {})[copy.name] = entry
    return wanted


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
    copies: dict[str, NetworkCopy] = field(default_factory=dict)
    """The faulted copies it serves, by name: routes of programs, or relays."""
    runs: dict[str, int] = field(default_factory=dict)
    """How many times each program was started again on request, by name."""
    epochs: dict[str, int] = field(default_factory=dict)
    """When the timeline of a program began, if it was given one at that time."""
    refusing: dict[str, Refusal] = field(default_factory=dict)
    """The programs and copies that turn new readers away, by name."""
    _read: tuple[tuple[int, int, int] | None, dict[str, Any] | None] = field(
        default=(None, None), init=False, repr=False
    )

    @property
    def serves(self) -> bool:
        return bool(self.programs or self.copies)

    def spec(self, name: str) -> dict[str, Any] | None:
        """Program ``name`` as the server gets it: with the routes of its copies."""
        relay = self.copies.get(name)
        if relay is not None and relay.relay is not None:
            return {**relay.relay, "routes": [self._door(name, r) for r in relay.relay["routes"]]}
        spec = self.programs.get(name)
        if spec is None:
            return None
        if run := self.runs.get(name):
            spec = {**spec, "run": run}
        if spec.get("epoch_ns") is None and (epoch_ns := self.epochs.get(name)):
            spec = {**spec, "epoch_ns": epoch_ns}  # It joined no scene since.
        copies = [self._door(key, c.route) for key, c in self.copies.items() if c.program == name]
        own = [r if r.get("loopback_only") else self._door(name, r) for r in spec.get("routes", [])]
        return {**spec, "routes": [*own, *copies]} if own or copies else spec

    def _door(self, name: str, route: dict[str, Any]) -> dict[str, Any]:
        """``route``, turning new readers away if ``name`` does now."""
        refusal = self.refusing.get(name)
        return route if refusal is None else {**route, "refusing": refusal.value}

    def refuse(self, refusing: dict[str, Refusal]) -> None:
        """Turn the new readers of these programs and copies away, and of no other."""
        if refusing == self.refusing:
            return
        before, self.refusing = self.refusing, dict(refusing)
        try:
            self.write()
        except OSError:
            self.refusing = before  # Not served: the next call must write again.
            raise

    def write(self) -> None:
        names = [*self.programs, *(n for n, c in self.copies.items() if c.relay is not None)]
        write_json(self.programs_file, {"programs": [self.spec(name) for name in names]})

    def put(self, name: str, spec: dict[str, Any]) -> None:
        self.programs[name] = spec
        self.write()
        self._start()

    def drop(self, name: str) -> None:
        if self.programs.pop(name, None) is not None:
            self.write()

    def renew(self, name: str, epoch_ns: int | None = None) -> None:
        """Make the next :meth:`put` of program ``name`` play it from the start.

        That is as the server has loaded it, or at ``epoch_ns``.

        The server compares programs, and may read the file only after a program
        was dropped and put back as it was: nothing would have changed for it.
        """
        self.runs[name] = self.runs.get(name, 0) + 1
        self.epochs.pop(name, None)
        if epoch_ns is not None:
            self.epochs[name] = epoch_ns

    def set_copies(self, copies: dict[str, NetworkCopy]) -> bool:
        """Serve ``copies`` instead of the current ones, in one rewrite; True if any changed."""
        if copies == self.copies:
            return False
        before, self.copies = self.copies, dict(copies)
        try:
            self.write()
        except OSError:
            self.copies = before  # Not served: the next call must write again.
            raise
        if self.copies:
            self._start()
        return True

    def _start(self) -> None:
        if self.process.process is None:
            self.process.start()

    def _report(self) -> dict[str, Any] | None:
        """The status file, if the running server wrote it; parsed once per version of it."""
        if not self.process.running:
            return None
        try:
            info = self.status_file.stat()
        except OSError:
            return None
        stamp = (info.st_ino, info.st_mtime_ns, info.st_size)
        if stamp != self._read[0]:
            self._read = (stamp, read_json(self.status_file))
        report = self._read[1]
        return report if report is not None and report.get("pid") == self.process.pid else None

    def clients(self, path: str | None) -> list[dict[str, Any]]:
        """Who read ``path`` since the server started, whether it is served now or not."""
        clients = (self._report() or {}).get("clients")
        return clients.get(path, []) if isinstance(clients, dict) else []

    def status(self, name: str) -> dict[str, Any] | None:
        """What the server reported for program ``name``'s current spec, if it has yet."""
        spec = self.spec(name)
        report = self._report() if spec is not None else None
        if spec is None or report is None:
            return None
        program = report.get("programs", {}).get(name)
        if not isinstance(program, dict) or program.get("spec") != spec_hash(spec):
            return None  # Not applied yet: the server still plays the previous spec.
        return program

    def copy_report(self, name: str) -> dict[str, Any]:
        """The observed state of copy ``name``: its readers and what its faults did to each."""
        copy = self.copies.get(name)
        if copy is None:
            return {"state": "stopped"}
        path = copy.route["path"]
        clients = self.clients(path)
        if copy.program is not None and copy.program not in self.programs:
            # Its capture program is stopped: so is the copy.
            return {"state": "stopped", "clients": clients}
        status = self.status(copy.program or name)
        if status is None:
            return {"state": "starting", "clients": clients}
        if status.get("status") != "running":
            return {"state": "failed", "last_error": status.get("error"), "clients": clients}
        readers = [
            {
                **_reader(entry),
                "sent": entry.get("sent", 0),
                "dropped": sum(
                    int(entry.get(key, 0))
                    for key in ("lost", "queue_drops", "outage_drops", "slow_drops")
                ),
                "lost": entry.get("lost", 0),
                "queue_drops": entry.get("queue_drops", 0),
                "outage_drops": entry.get("outage_drops", 0),
                "slow_drops": entry.get("slow_drops", 0),
                "duplicated": entry.get("duplicated", 0),
                "reordered": entry.get("reordered", 0),
                "queued": entry.get("queued", 0),
                "outage": OUTAGE_STATES.get(str(entry.get("outage")), entry.get("outage")),
            }
            for entry in _at(status, "network", path)
        ]
        report: dict[str, Any] = {
            "state": "running",
            "readers": int(status.get("paths", {}).get(path, len(readers))),
            "connections": readers,
            "clients": clients,
        }
        if copy.relay is not None and isinstance(status.get("relay"), dict):
            report["upstream"] = status["relay"].get("upstream")
            report["upstream_error"] = status["relay"].get("error")
        return report

    def unapplied(self, names: set[str]) -> set[str]:
        """The programs and copies of ``names`` that the server does not serve as asked, now."""
        late = set()
        for name in names & (self.copies.keys() | self.programs.keys()):
            copy = self.copies.get(name)
            program = (copy.program if copy is not None else None) or name
            # A copy whose capture is stopped has nothing to serve.
            if self.spec(program) is None:
                continue
            if (self.status(program) or {}).get("status") != "running":
                late.add(name)
        return late

    def wait_applied(self, names: set[str], timeout: float, stop: threading.Event) -> None:
        """Wait until the server serves (or failed to serve) every program in ``names``.

        Readers that connect sooner would get a 404 for a capture still loading.
        """
        deadline = time.monotonic() + timeout
        while names and time.monotonic() < deadline and not stop.is_set():
            names = {name for name in names if self.status(name) is None}
            if names:
                stop.wait(0.1)


@dataclass(frozen=True)
class NetworkCopy:
    """One faulted copy as its host serves it."""

    route: dict[str, Any]
    program: str | None = None
    """The capture program it is a route of, for a copy of an exact stream."""
    relay: dict[str, Any] | None = None
    """Its own relay program, for a copy of a MediaMTX stream."""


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
    path: str | None = None
    """Its exact stream's path, whose readers it reports (not its copies' or derived streams')."""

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

    def renew(self, epoch_ns: int | None = None) -> None:
        """Make the next start a new playback, that no reader of the last one stays on."""
        if self.host is not None:
            self.host.renew(self.name, epoch_ns)

    def stop(self, timeout: float = 5.0) -> None:
        del timeout
        if self.host is not None:
            self.host.drop(self.name)

    def report(self) -> dict[str, Any]:
        """``state`` (as for streams), ``last_error``, and what the server reports of the program.

        Its ``readers``, each one's measures in ``connections``, those who left
        in ``clients``, its ``late_packets`` and ``loops``.
        """
        host = self.host
        clients = host.clients(self.path) if host is not None else []
        if self.held:
            return {"state": "stopped", "clients": clients}
        if host is None or not self.running:
            return {"state": "failed", "clients": clients}
        status = host.status(self.name)
        if status is None:
            # The server is (re)starting, or has not reported this program yet.
            return {"state": "starting", "clients": clients}
        if status.get("status") != "running":
            return {"state": "failed", "last_error": status.get("error"), "clients": clients}
        paths = status.get("paths")
        readers = (
            paths.get(self.path, 0)
            if isinstance(paths, dict) and self.path is not None
            else status.get("readers", 0)
        )
        return {
            "state": "running",
            "readers": readers,
            "connections": [_reader(entry) for entry in _at(status, "connections", self.path)],
            "clients": clients,
            "late_packets": status.get("late_packets", 0),
            "loops": status.get("loops", 0),
        }
