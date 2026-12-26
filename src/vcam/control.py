"""Control-plane state shared by the HTTP API: no web framework imported here.

The supervisor's monitor thread owns the runtime. This module only reads the
snapshots it publishes (``Controller.tick`` runs on that thread) and submits
typed commands to it. YAML stays the source of truth: every mutation is a
comment-preserving edit committed against the revision the caller last saw.
"""

from __future__ import annotations

import collections
import contextlib
import fcntl
import hashlib
import json
import logging
import math
import os
import platform
import queue
import secrets
import stat
import tempfile
import threading
import time
import uuid
from collections.abc import Callable, Iterator
from concurrent.futures import Future, ThreadPoolExecutor
from dataclasses import dataclass, field, replace
from pathlib import Path
from typing import Any
from urllib.parse import urlsplit

import yaml
from pydantic import ValidationError
from ruamel.yaml.comments import CommentedMap, CommentedSeq

from . import __version__
from .commands import (
    ApplyCommand,
    CameraCommand,
    ClockCommand,
    ControlCommand,
    EngineCommand,
    StepResult,
)
from .config import (
    V2_READ_ONLY,
    config_version,
    format_validation_error,
    parse_stack_text,
    text_version,
)
from .config_store import (
    ConfigDocument,
    ConfigMigrationRequired,
    ConfigRevisionConflict,
    ConfigStore,
    ConfigWriteError,
    camera_fields,
    camera_nodes,
)
from .control_v2 import (
    READ_ONLY,
    V2Views,
    admission_reasons,
    camera_document,
    changed_inputs,
    declared_v2,
    impact,
    input_document,
    merge_patch,
    plain,
    replace_node,
    stream_places,
    validation_errors,
)
from .errors import ConfigError, SupervisorError, VcamError
from .ingest import ManifestError, feed_source, ingest_view, manifest_cameras, published_feeds
from .mediamtx import MediaMTXAPIError, MediaMTXClient
from .model_v2 import (
    CameraV2,
    InputSpec,
    NotServableError,
    SceneSpec,
    StackV2,
    StreamSpec,
    migrate_v1,
    to_v1,
)
from .models import CameraSpec, CameraStack, ControlSpec, IngestSpec
from .previews import Previews, Subject
from .reconcile import (
    AdmissionFailed,
    CameraKey,
    ChangePlan,
    MediaAdmission,
    Places,
    camera_key,
    check_listeners,
    file_stamp,
    plan_changes,
    preflight,
)
from .refusals import READER_ACTIONS, reader_command
from .samples import SampleHistory
from .session_readers import SessionPoll
from .sources import display_source, is_input_ref, redact_text, resolved_path
from .stream_monitor import StreamMonitor
from .supervisor import (
    ApplyError,
    CameraRuntime,
    CaptureProgram,
    LivePublisher,
    ManagedProcess,
    Supervisor,
)
from .synchronized import MediaBackendUnavailable, SyncMember

logger = logging.getLogger("vcam")

STATE_ENV = "VCAM_STATE_DIR"
DESCRIPTOR_VERSION = 1
MAX_EVENTS = 1000
MAX_OPERATIONS = 1000
MAX_LOG_RECORDS = 2000
MAX_PLANS = 16
MAX_ASSET_ROOTS = 64
MAX_ASSET_ROOT_LENGTH = 1024
"""As long as the ``root`` an ``/assets`` request can name."""
#: Optimistic attempts at a write before it is prepared under the write lock.
WRITE_ATTEMPTS = 3


# -- discovery files ----------------------------------------------------------


def state_dir() -> Path:
    """Private directory holding control tokens and endpoint descriptors."""
    override = os.environ.get(STATE_ENV)
    if override:
        base = Path(override).expanduser()
    elif platform.system() == "Darwin":
        base = Path.home() / "Library" / "Application Support" / "vcam"
    else:
        base = Path(os.environ.get("XDG_STATE_HOME") or Path.home() / ".local" / "state") / "vcam"
    return base.absolute() / "control"


def runs_dir(controller: Controller) -> Path:
    """Where the runs of a configuration are kept, whatever engine played them."""
    if controller.config_path is not None:
        key = config_key(controller.config_path)
    else:
        # An inline stack has no file to go by: the stack itself names it.
        key = f"inline-{controller.expected_revision}"
    return state_dir().parent / "runs" / key


def config_key(config_path: Path) -> str:
    return hashlib.sha256(str(config_path.expanduser().resolve()).encode()).hexdigest()


def descriptor_path(config_path: Path) -> Path:
    return state_dir() / f"{config_key(config_path)}.json"


def token_path(config_path: Path) -> Path:
    return state_dir() / f"{config_key(config_path)}.token"


def lock_path(config_path: Path) -> Path:
    return state_dir() / f"{config_key(config_path)}.lock"


def _private_dir(path: Path, *, create: bool = True) -> None:
    if create:
        path.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
    parent = path.parent.lstat()
    if not stat.S_ISDIR(parent.st_mode) or parent.st_uid != os.getuid() or parent.st_mode & 0o022:
        raise SupervisorError(
            "control state root must be a user-owned, non-writable-by-others directory"
        )
    if create:
        path.mkdir(mode=0o700, exist_ok=True)
    info = path.lstat()
    if not stat.S_ISDIR(info.st_mode) or info.st_uid != os.getuid() or info.st_mode & 0o077:
        raise SupervisorError("control state directory must be owner-only (0700)")


def _private_fd(path: Path, flags: int) -> int:
    fd = os.open(path, flags | os.O_NOFOLLOW | os.O_NONBLOCK, 0o600)
    info = os.fstat(fd)
    if (
        not stat.S_ISREG(info.st_mode)
        or info.st_uid != os.getuid()
        or info.st_nlink != 1
        or info.st_mode & 0o077
    ):
        os.close(fd)
        raise SupervisorError("control state files must be regular owner-only files")
    return fd


def _read_private(path: Path, maximum: int) -> str:
    with os.fdopen(_private_fd(path, os.O_RDONLY), "rb") as stream:
        raw = stream.read(maximum + 1)
    if len(raw) > maximum:
        raise SupervisorError("control state file exceeds size limit")
    return raw.decode("utf-8")


def read_token_file(path: Path) -> str:
    """Read a credential without accepting symlinks, other owners or public permissions."""
    try:
        value = _read_private(path, 4096).removesuffix("\n").removesuffix("\r")
    except (OSError, UnicodeError) as exc:
        raise SupervisorError("cannot read private control token file") from exc
    if (
        not value
        or not value.isascii()
        or not value.isprintable()
        or any(c.isspace() for c in value)
    ):
        raise SupervisorError("control token file must contain a single ASCII bearer token")
    return value


@contextlib.contextmanager
def config_ownership(config_path: Path) -> Iterator[None]:
    """Exclude other controlled owners and offline writers for this config identity."""
    try:
        _private_dir(state_dir())
        fd = _private_fd(lock_path(config_path), os.O_RDWR | os.O_CREAT)
    except OSError as exc:
        raise SupervisorError("cannot open the private control ownership lock") from exc
    try:
        try:
            fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError as exc:
            raise SupervisorError("another vcam process controls this config") from exc
        yield
    finally:
        os.close(fd)


def _write_private(path: Path, text: str) -> None:
    _private_dir(path.parent)
    fd, temporary = tempfile.mkstemp(dir=path.parent, prefix=f".{path.name}.")
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as stream:
            os.fchmod(stream.fileno(), 0o600)
            stream.write(text)
            stream.flush()
            os.fsync(stream.fileno())
        os.replace(temporary, path)
    except BaseException:
        Path(temporary).unlink(missing_ok=True)
        raise


def read_descriptor(config_path: Path) -> dict[str, Any] | None:
    try:
        _private_dir(state_dir(), create=False)
        data = json.loads(_read_private(descriptor_path(config_path), 16384))
    except FileNotFoundError:
        return None
    except (OSError, ValueError) as exc:
        raise SupervisorError("cannot read control discovery descriptor") from exc
    if not isinstance(data, dict) or not all(
        isinstance(data.get(field), str)
        for field in ("instance_id", "endpoint", "config_path", "token_file")
    ):
        raise SupervisorError("invalid control discovery descriptor")
    pid = data.get("pid")
    ca = data.get("ca_file")
    if (
        type(pid) is not int
        or not 0 < pid < 2**31
        or not data["instance_id"]
        or not Path(data["token_file"]).is_absolute()
        or (ca is not None and (not isinstance(ca, str) or not Path(ca).is_absolute()))
    ):
        raise SupervisorError("invalid control discovery identity or credential location")
    if (
        type(data.get("version")) is not int
        or data["version"] != DESCRIPTOR_VERSION
        or data["config_path"] != str(config_path.resolve())
    ):
        raise SupervisorError("incompatible control descriptor or config identity")
    return data


def pid_alive(pid: Any) -> bool:
    if not isinstance(pid, int) or pid <= 0:
        return False
    try:
        os.kill(pid, 0)
    except ProcessLookupError:
        return False
    except PermissionError:
        return True
    return True


# -- errors -------------------------------------------------------------------


class ControlError(Exception):
    """An API-level failure, rendered as the JSON error envelope."""

    def __init__(
        self,
        status: int,
        code: str,
        message: str,
        details: dict[str, Any] | None = None,
        headers: dict[str, str] | None = None,
    ) -> None:
        super().__init__(message)
        self.status = status
        self.code = code
        self.message = message
        self.details = details or {}
        self.headers = headers or {}


def _not_found(port: int, name: str) -> ControlError:
    return ControlError(404, "camera_not_found", f"no camera {name!r} on port {port}")


# -- operations, events, logs ---------------------------------------------------


@dataclass
class Operation:
    id: str
    kind: str
    instance_id: str
    status: str = "queued"
    created_at: float = field(default_factory=time.time)
    finished_at: float | None = None
    result: dict[str, Any] | None = None
    error: dict[str, Any] | None = None
    config_persisted: bool = False
    applied: bool = False
    future: Future | None = field(default=None, repr=False)

    def to_dict(self) -> dict[str, Any]:
        future = self.future  # once: it goes as the operation ends
        return {
            "id": self.id,
            "kind": self.kind,
            "instance_id": self.instance_id,
            "status": (
                "running"
                if self.status == "queued" and future and future.running()
                else self.status
            ),
            "created_at": self.created_at,
            "finished_at": self.finished_at,
            "result": self.result,
            "error": self.error,
            "config_persisted": self.config_persisted,
            "applied": self.applied,
        }


class EventLog:
    """Bounded, sequenced event history; SSE cursors are ``<instance>:<seq>``."""

    def __init__(self, instance_id: str, maxlen: int = MAX_EVENTS) -> None:
        self.instance_id = instance_id
        self._events: collections.deque[dict[str, Any]] = collections.deque(maxlen=maxlen)
        self._seq = 0
        self._cond = threading.Condition()

    def publish(self, kind: str, data: dict[str, Any]) -> None:
        with self._cond:
            self._seq += 1
            self._events.append(
                {
                    "id": f"{self.instance_id}:{self._seq}",
                    "seq": self._seq,
                    "event": kind,
                    "time": time.time(),
                    "data": data,
                }
            )
            self._cond.notify_all()

    @property
    def last_seq(self) -> int:
        with self._cond:
            return self._seq

    def parse_cursor(self, cursor: str | None) -> int:
        """Sequence after which to resume; raises when the cursor cannot resume."""
        if not cursor:
            return self.last_seq
        instance, _, raw = cursor.rpartition(":")
        if not raw.isascii() or not raw.isdigit() or len(raw) > 20:
            raise ControlError(400, "invalid_event_cursor", "invalid event sequence")
        if instance != self.instance_id:
            raise ControlError(
                409,
                "event_cursor_wrong_instance",
                "event cursor belongs to another vcam instance; refetch status",
            )
        seq = int(raw)
        with self._cond:
            oldest = self._events[0]["seq"] if self._events else self._seq + 1
            if seq > self._seq or (seq + 1 < oldest):
                raise ControlError(
                    409, "event_cursor_expired", "event cursor expired; refetch status"
                )
        return seq

    def since(self, seq: int, timeout: float = 0.0) -> list[dict[str, Any]]:
        with self._cond:
            if self._seq <= seq and timeout > 0:
                self._cond.wait(timeout)
            return [event for event in self._events if event["seq"] > seq]


class LogBuffer(logging.Handler):
    """Keeps the latest log records for ``GET /logs``."""

    def __init__(self, maxlen: int = MAX_LOG_RECORDS, redact: tuple[str, ...] = ()) -> None:
        super().__init__(level=logging.INFO)
        self.records: collections.deque[dict[str, Any]] = collections.deque(maxlen=maxlen)
        self._seq = 0
        self._redact = redact
        self._lock_records = threading.Lock()

    def emit(self, record: logging.LogRecord) -> None:
        try:
            message = record.getMessage()
        except Exception:  # a broken log call must not break the caller
            return
        message = redact_text(message)
        for secret in self._redact:
            message = message.replace(secret, "[REDACTED]")
        message = message.encode("utf-8", errors="replace")[:4096].decode("utf-8", errors="ignore")
        with self._lock_records:
            self._seq += 1
            self.records.append(
                {
                    "seq": self._seq,
                    "time": record.created,
                    "level": record.levelname,
                    "logger": record.name,
                    "message": message,
                }
            )

    def tail(self, limit: int, since: int = 0) -> list[dict[str, Any]]:
        return self.page(limit, since)["records"]

    def page(
        self, limit: int, since: int = 0, level: str | None = None, resource: str | None = None
    ) -> dict[str, Any]:
        with self._lock_records:
            if since and (
                since > self._seq or (self.records and since + 1 < self.records[0]["seq"])
            ):
                raise ControlError(409, "log_cursor_expired", "refresh the log tail")
            matches = [
                r
                for r in self.records
                if r["seq"] > since
                and (not level or level == r["level"])
                and (not resource or r["message"].startswith((resource + ":", f"[{resource}] ")))
            ]
            page = matches[:limit] if since else matches[-limit:]
            cursor = page[-1]["seq"] if since and len(matches) > limit else self._seq
            return {"records": page, "cursor": cursor}


@dataclass
class _Plan:
    id: str
    base_revision: str
    owner_revision: str
    text: str | None
    """Proposed full document, committed on apply; None plans the file on disk."""
    target: CameraStack
    plan: ChangePlan
    document: str = ""
    """The full document ``target`` comes from (the file on disk when ``text`` is None)."""
    created_at: float = field(default_factory=time.time)
    v2_disruptive: bool | None = None
    """Whether the v2 rendering restarts more than it edits; None for v1 plans."""
    v2: StackV2 | None = None
    """The v2 document the plan was rendered from; None for v1 plans."""

    @property
    def disruptive(self) -> bool:
        return self.plan.disruptive if self.v2_disruptive is None else self.v2_disruptive


_Publisher = tuple[str, int | None]
_Listener = tuple[str, int | None]
_PathTarget = tuple[str, int | None, tuple[_Publisher, ...]]


class _PathReadiness:
    """Which paths are ready on each listener, for the publishers a read can speak for.

    A read says nothing about a publisher that started after it, so a replaced
    publisher is unknown until a read begun after it lands. The publishers that
    were there before keep what the latest read begun for them found: one
    camera restarting does not make its neighbours on the same listener
    unknown, and an older read landing late does not undo a newer one.
    """

    RETRY_S = 0.5
    """How long a listener that just answered, or failed to, is left alone."""

    def __init__(self) -> None:
        self.pool = ThreadPoolExecutor(max_workers=2, thread_name_prefix="vcam-path-status")
        self.pending: dict[_PathTarget, tuple[float, Future[set[str] | None]]] = {}
        self.answered: dict[_Listener, float] = {}
        # For each publisher: when the read that last spoke for it began, and
        # the ready paths it found (None: the listener did not answer).
        self.observed: dict[_Listener, dict[_Publisher, tuple[float, set[str] | None]]] = {}

    @staticmethod
    def _read(url: str) -> set[str] | None:
        try:
            paths = MediaMTXClient(url, timeout=1.0).list_paths()
        except MediaMTXAPIError:
            return None
        return {name for name, path in paths.items() if path.get("ready")}

    def sample(self, targets: dict[int, _PathTarget]) -> dict[int, dict[_Publisher, set[str]]]:
        """The ready paths of each port, by the publishers they were read for.

        A publisher missing from a port's mapping has not been observed yet.
        """
        now = time.monotonic()
        current = {key[:2]: set(key[2]) for key in targets.values()}
        self.answered = {k: at for k, at in self.answered.items() if k in current}
        self.observed = {
            listener: {p: seen for p, seen in known.items() if p in current[listener]}
            for listener, known in self.observed.items()
            if listener in current
        }
        for key, (started, future) in list(self.pending.items()):
            if not future.done():
                continue
            del self.pending[key]
            listener = key[:2]
            if listener not in current:
                continue
            self.answered[listener] = now
            ready = future.result()
            known = self.observed.setdefault(listener, {})
            # A read speaks for the publishers it began with that are still
            # there, unless a read begun later has already spoken for them.
            for publisher in current[listener].intersection(key[2]):
                if publisher not in known or known[publisher][0] < started:
                    known[publisher] = (started, ready)

        def unseen(key: _PathTarget) -> bool:
            return not current[key[:2]] <= self.observed.get(key[:2], {}).keys()

        def due(key: _PathTarget) -> bool:
            # A listener is read again at once for a publisher it has not
            # spoken for; otherwise, whether it answered or not, after a pause.
            return unseen(key) or now - self.answered.get(key[:2], -math.inf) >= self.RETRY_S

        # New publishers first, then the listener read longest ago.
        waiting = sorted(
            (key for key in set(targets.values()) if key not in self.pending and due(key)),
            key=lambda key: (not unseen(key), self.answered.get(key[:2], -math.inf)),
        )
        for key in waiting[: max(0, 2 - len(self.pending))]:
            self.pending[key] = (now, self.pool.submit(self._read, key[0]))

        result: dict[int, dict[_Publisher, set[str]]] = {}
        for port, key in targets.items():
            known = self.observed.get(key[:2], {})
            result[port] = {
                p: seen[1] for p in key[2] if (seen := known.get(p)) and seen[1] is not None
            }
        return result

    def close(self) -> None:
        self.pool.shutdown(wait=True, cancel_futures=True)


class _IngestPaths:
    """The ingest listener's path list, read off the monitor thread.

    One read at a time, on a worker. A read that fails keeps what the last one
    found; a stopped or replaced ingest server has no publishers.
    """

    RETRY_S = 0.5
    """How long the listener is left alone after it answered, or failed to."""

    def __init__(self) -> None:
        self.pool = ThreadPoolExecutor(max_workers=1, thread_name_prefix="vcam-ingest-paths")
        self.target: _Listener | None = None
        self.pending: Future[dict[str, dict[str, Any]] | None] | None = None
        self.answered = -math.inf
        self.paths: dict[str, dict[str, Any]] = {}

    @staticmethod
    def _read(url: str) -> dict[str, dict[str, Any]] | None:
        try:
            return MediaMTXClient(url, timeout=1.0).list_paths()
        except MediaMTXAPIError:
            return None

    def sample(self, target: _Listener | None) -> dict[str, dict[str, Any]]:
        """The paths of the ingest server ``target``; none without a running one."""
        now = time.monotonic()
        if target != self.target:
            # Whatever is still being read is of another server.
            if self.pending is not None:
                self.pending.cancel()
            self.target, self.pending, self.paths, self.answered = target, None, {}, -math.inf
        if self.pending is not None and self.pending.done():
            found = None if self.pending.cancelled() else self.pending.result()
            self.pending, self.answered = None, now
            if found is not None:
                self.paths = found
        if target is not None and self.pending is None and now - self.answered >= self.RETRY_S:
            self.pending = self.pool.submit(self._read, target[0])
        return self.paths

    def close(self) -> None:
        self.pool.shutdown(wait=True, cancel_futures=True)


# -- the controller -------------------------------------------------------------


class Controller:
    """Everything the HTTP handlers call; thread-safe."""

    def __init__(
        self,
        supervisor: Supervisor,
        config_path: Path | None,
        *,
        effective: Callable[[CameraStack], CameraStack],
        spec: ControlSpec,
        revision: str | None,
        declared: CameraStack | None = None,
    ) -> None:
        self.supervisor = supervisor
        self.config_path = config_path.expanduser().resolve() if config_path is not None else None
        self.store = ConfigStore(self.config_path) if self.config_path is not None else None
        self._declared_text = ""
        if self.store is None:
            if declared is None:
                raise ValueError("inline control requires the declared launch stack")
            self._declared_text = _canonical_stack(declared)
            revision = hashlib.sha256(self._declared_text.encode()).hexdigest()
        if revision is None:
            raise ValueError("file-backed control requires a configuration revision")
        self.effective = effective
        self.spec = spec
        self.instance_id = uuid.uuid4().hex
        self.token = secrets.token_urlsafe(32)
        self.started_at = time.time()
        self.endpoint: str | None = None
        self.events = EventLog(self.instance_id)
        # Separate history and cursors: v2 events name cameras by ID.
        self.events_v2 = EventLog(f"{self.instance_id}-v2")
        self._v2_states: dict[str, dict[Any, Any]] = {}
        self._v2_declared: tuple[tuple[str | None, int], StackV2] | None = None
        self.logs = LogBuffer(redact=(self.token,))
        self._lock = threading.RLock()
        self._mutation = threading.Lock()
        """Serializes the short check-and-submit step of every write.

        Slow media admission runs before it is taken, so an engine stop or a
        camera action never waits for another request's ffprobe or render.
        """
        self.media_slots = threading.BoundedSemaphore(2)
        """Workers for asset and diagnostic probes, thumbnails and clips."""
        self.previews = Previews(self.media_slots)
        self.admission_slots = threading.BoundedSemaphore(2)
        """Workers for configuration admission, apart from probes."""
        self._operations: collections.OrderedDict[str, Operation] = collections.OrderedDict()
        self._idempotency: collections.OrderedDict[str, tuple[str, str]] = collections.OrderedDict()
        self._plans: collections.OrderedDict[str, _Plan] = collections.OrderedDict()
        self.expected_revision = revision
        """Revision of the YAML the runtime was last told to converge to."""
        self.applied_revision: str | None = revision
        self.target_stack = supervisor.stack
        self._desired_text: str | None = self._declared_text or None
        """The document the runtime converges to; v2 views describe it."""
        if self.store is not None:
            with contextlib.suppress(ConfigError):
                document = self.store.read()
                if document.revision == revision:
                    self._desired_text = document.text
        supervisor.places = self._places(self._desired_text, self.target_stack)
        self._launch_declared = declared or self.target_stack
        self._snapshot: dict[str, Any] = {}
        self._readiness = _PathReadiness()
        self._ingest_paths = _IngestPaths()
        self._session_readers = SessionPoll()
        self._streams = StreamMonitor() if spec.stream_metrics else None
        self.samples = SampleHistory()
        self.on_operation: Callable[[Operation, Any], None] | None = None
        """Told of every change a client asks for, with what it asked."""
        self.on_samples: Callable[[list[dict[str, Any]]], None] | None = None
        """Given each new sample of every stream, on the monitor thread."""
        self._feeds: dict[str, dict[str, Any]] = {}
        self._states: dict[str, str] = {}
        self._engine_state = supervisor.engine_state
        self._ownership: contextlib.AbstractContextManager[None] | None = None
        self.token_file = spec.token_file or (
            token_path(self.config_path)
            if self.config_path
            else state_dir() / f"{self.instance_id}.token"
        )

    # -- discovery ------------------------------------------------------------

    def claim_ownership(self) -> None:
        if self._ownership is not None:
            return
        ownership = (
            config_ownership(self.config_path) if self.config_path else contextlib.nullcontext()
        )
        ownership.__enter__()
        try:
            if self.spec.token_file is None and not os.path.lexists(self.token_file):
                _write_private(self.token_file, self.token + "\n")
            self.token = read_token_file(self.token_file)
            self.logs = LogBuffer(redact=(self.token,))
            self._ownership = ownership
        finally:
            if self._ownership is None:
                ownership.__exit__(None, None, None)

    def publish_discovery(self, endpoint: str, ca_file: Path | None = None) -> None:
        """Publish only after binding, authenticating and starting the HTTP listener."""
        self.claim_ownership()
        self.endpoint = endpoint
        if self.config_path is None:
            # No local YAML identity to discover; clients use the printed endpoint/token file.
            return
        descriptor = {
            "version": DESCRIPTOR_VERSION,
            "pid": os.getpid(),
            "instance_id": self.instance_id,
            "endpoint": endpoint,
            "config_path": str(self.config_path),
            "token_file": str(self.token_file),
            "ca_file": str(ca_file) if ca_file is not None else None,
            "started_at": self.started_at,
        }
        _write_private(descriptor_path(self.config_path), json.dumps(descriptor, indent=2))

    def withdraw_discovery(self) -> None:
        self._readiness.close()
        self._ingest_paths.close()
        self._session_readers.close()
        if self._streams is not None:
            self._streams.close()
        if self._ownership is None:
            return
        try:
            if self.config_path is None:
                if self.spec.token_file is None:
                    self.token_file.unlink(missing_ok=True)
                return
            descriptor = read_descriptor(self.config_path)
            if descriptor is not None and descriptor.get("instance_id") == self.instance_id:
                descriptor_path(self.config_path).unlink(missing_ok=True)
        finally:
            self._ownership.__exit__(None, None, None)
            self._ownership = None

    def check_token(self, presented: str) -> bool:
        return secrets.compare_digest(presented.encode(), self.token.encode())

    # -- snapshots (monitor thread) ---------------------------------------------

    def tick(self, supervisor: Supervisor) -> None:
        """Runs on the monitor thread: publish an immutable runtime snapshot."""
        generations: dict[int, list[tuple[str, int | None]]] = collections.defaultdict(list)
        for runtime in supervisor.runtimes:
            generations[runtime.instance.rtsp_port].append(
                (runtime.generation, runtime.process.pid)
            )
        ready = self._readiness.sample(
            {
                instance.rtsp_port: (
                    instance.api_url,
                    server.pid,
                    tuple(generations[instance.rtsp_port]),
                )
                for instance, server in zip(supervisor.instances, supervisor.servers, strict=True)
                # The ingest serves no camera: its paths are the simulator's feeds.
                if server.running and not instance.ingest
            }
        )
        feeds = published_feeds(
            self._ingest_paths.sample(
                next(
                    (
                        (instance.api_url, server.pid)
                        for instance, server in zip(
                            supervisor.instances, supervisor.servers, strict=True
                        )
                        if instance.ingest and server.running
                    ),
                    None,
                )
            )
        )
        readers = self._session_readers.sample(
            {
                instance.rtsp_port: (instance.api_url, server.pid)
                for instance, server in zip(supervisor.instances, supervisor.servers, strict=True)
                if server.running and not instance.ingest
            },
            supervisor.stack.server.host,
        )
        stack = supervisor.stack
        cameras = []
        for runtime in supervisor.runtimes:
            port, name = camera_key(stack, runtime.camera)
            cameras.append(
                {
                    "port": port,
                    "name": name,
                    "state": _camera_state(
                        runtime,
                        ready.get(port, {}).get((runtime.generation, runtime.process.pid)),
                    ),
                    "mode": runtime.mode.value,
                    "encoder": runtime.encoder,
                    "running": runtime.process.running,
                    "generation": runtime.generation,
                    "pid": runtime.process.pid,
                    "restarts": runtime.process.restarts,
                    "run_intent": (
                        "stopped"
                        if (port, name) in supervisor.held_keys
                        or (
                            isinstance(runtime.process, SyncMember)
                            and (runtime.process.held or runtime.process.group.held)
                        )
                        else "running"
                    ),
                    **(
                        {
                            "manual_restarts": runtime.process.manual_restarts,
                            "retry_in": max(0, runtime.process.retry_at - time.monotonic()),
                            "gave_up": runtime.process.gave_up,
                        }
                        if isinstance(runtime.process, ManagedProcess)
                        else {}
                    ),
                    "last_exit_code": runtime.process.last_exit_code,
                    # What MediaMTX says of its readers; none until it answered.
                    "measures": readers[port].get(name, {}) if port in readers else None,
                    **{k: getattr(runtime.process, k, None) for k in ("last_error", "reason")},
                    **(
                        {"simulation_state": runtime.scheduler.state_label}
                        if runtime.scheduler is not None
                        else {}
                    ),
                }
            )
        snapshot = {
            "engine": supervisor.engine_state,
            "stack": stack,
            "servers": [
                {
                    "port": instance.rtsp_port,
                    "running": server.running,
                    "pid": server.pid,
                    "restarts": server.restarts,
                }
                for instance, server in zip(supervisor.instances, supervisor.servers, strict=False)
            ],
            "cameras": cameras,
            # What each stream sends, by port and path.
            "streams": self._streams.measures() if self._streams is not None else {},
            "replays": [
                {
                    "name": replay.replay.name,
                    "port": replay.replay.port,
                    "url": replay.read_url,
                    "state": (
                        "running"
                        if replay.process.running
                        # A scene replay waits, held, while its clock is stopped.
                        else "stopped"
                        if replay.process.held
                        else "failed"
                    ),
                    "pid": replay.process.pid,
                    "restarts": replay.process.restarts,
                    "sync_group": replay.replay.sync_group,
                    # A capture camera's program reports what its server says.
                    **(
                        {"capture": True, **replay.process.report()}
                        if isinstance(replay.process, CaptureProgram)
                        else {}
                    ),
                }
                for replay in supervisor.replays
            ],
            # Faulted copies of streams, by name: their readers and counters.
            "network_copies": {
                copy.name: supervisor.copy_report(copy)
                for copy in supervisor.stack.enabled_copies
                if supervisor.engine_state == "running"
            },
            # Streams that turn new readers away for a while.
            "refusals": supervisor.refusals.to_list(),
            # Scenes of captures and replays alone play on an epoch of their own.
            "scene_epochs": dict(supervisor.scene_epochs),
            "sync_groups": [
                {
                    "name": group.name,
                    "members": [member.name for member in group.members],
                    "epoch_ns": group.epoch_ns or None,
                    "held": group.held,
                    "lead_frames": group.lead,
                    "fps": float(group.members[0].source.rate) if group.members else None,
                    "frame_count": group.members[0].source.frames if group.members else None,
                }
                for group in supervisor.sync_groups
            ]
            + [
                # A scene of replays alone runs no publisher clock, only an epoch.
                {
                    "name": name,
                    "members": [
                        r.replay.name for r in supervisor.replays if r.replay.sync_group == name
                    ],
                    "epoch_ns": epoch,
                    "held": False,
                    "lead_frames": 0,
                    "fps": None,
                    "frame_count": None,
                }
                for name, epoch in supervisor.scene_epochs.items()
                if all(group.name != name for group in supervisor.sync_groups)
            ],
            "updated_at": time.time(),
        }
        with self._lock:
            self._snapshot = snapshot
            previous, self._feeds = self._feeds, feeds
        self._emit_changes(snapshot)
        self._emit_feed_changes(previous, feeds)
        self._measure(snapshot)

    def _measure(self, snapshot: dict[str, Any]) -> None:
        """Tell which streams to measure next, and keep what was measured."""
        try:
            views = V2Views(self._declared_v2(), self.target_stack, snapshot)
            if self._streams is not None:
                self._streams.follow(views.stream_targets())
            known = self.samples.latest()[0]
            self.samples.take(views.stream_states(), snapshot["updated_at"], time.monotonic())
            number, rows = self.samples.latest()
            if number != known and self.on_samples is not None:
                self.on_samples(rows)
        except Exception:
            logger.debug("could not measure the streams", exc_info=True)

    def _emit_feed_changes(
        self, previous: dict[str, dict[str, Any]], feeds: dict[str, dict[str, Any]]
    ) -> None:
        """An ``ingest`` event for each feed that starts or stops publishing."""
        before = {feed_id for feed_id, feed in previous.items() if feed["ready"]}
        after = {feed_id for feed_id, feed in feeds.items() if feed["ready"]}
        for feed_id in sorted(after - before):
            self.events_v2.publish("ingest", {"id": feed_id, "ready": True})
        for feed_id in sorted(before - after):
            self.events_v2.publish("ingest", {"id": feed_id, "ready": False})

    def _emit_changes(self, snapshot: dict[str, Any]) -> None:
        if snapshot["engine"] != self._engine_state:
            self._engine_state = snapshot["engine"]
            self.events.publish("engine", {"state": snapshot["engine"]})
            self.events_v2.publish("engine", {"state": snapshot["engine"]})
        states = {f"{c['port']}/{c['name']}": c["state"] for c in snapshot["cameras"]}
        for key, state in states.items():
            if self._states.get(key) != state:
                port, _, name = key.partition("/")
                self.events.publish("camera", {"port": int(port), "name": name, "state": state})
        for key in self._states.keys() - states.keys():
            port, _, name = key.partition("/")
            self.events.publish("camera", {"port": int(port), "name": name, "state": "removed"})
        self._states = states
        try:
            views = V2Views(self._declared_v2(), self.target_stack, snapshot)
            self._emit_v2_changes(views)
        except Exception:
            logger.debug("could not derive v2 events", exc_info=True)

    def _emit_v2_changes(self, views: V2Views) -> None:
        cameras = views.cameras()
        current: dict[str, dict[Any, Any]] = {
            "camera": {c["id"]: c["state"]["status"] for c in cameras},
            "stream": {
                (c["id"], s["name"]): s["status"] for c in cameras for s in c["state"]["streams"]
            },
            "scene": {
                s["id"]: (s["state"]["status"], s["state"]["epoch_ns"]) for s in views.scenes()
            },
        }

        def data(kind: str, key: Any, value: Any) -> dict[str, Any]:
            if kind == "stream":
                return {"camera": key[0], "stream": key[1], "status": value}
            if kind == "scene":
                return {"id": key, "status": value[0], "epoch_ns": value[1]}
            return {"id": key, "status": value}

        removed = {"camera": "removed", "stream": "removed", "scene": ("removed", None)}
        for kind, states in current.items():
            previous = self._v2_states.get(kind, {})
            for key, value in states.items():
                if previous.get(key) != value:
                    self.events_v2.publish(kind, data(kind, key, value))
            for key in previous.keys() - states.keys():
                self.events_v2.publish(kind, data(kind, key, removed[kind]))
        self._v2_states = current

    def snapshot(self) -> dict[str, Any]:
        with self._lock:
            return self._snapshot

    def _admission_snapshot(self) -> dict[str, Any]:
        snapshot = self.snapshot()
        if not snapshot:
            raise ControlError(503, "engine_starting", "wait for /ready before sending commands")
        return snapshot

    # -- reads --------------------------------------------------------------------

    def status(self) -> dict[str, Any]:
        snap = self.snapshot()
        cameras = snap.get("cameras", [])
        desired = self._desired_revision()
        return {
            "instance_id": self.instance_id,
            "version": __version__,
            "pid": os.getpid(),
            "started_at": self.started_at,
            "engine": {"state": snap.get("engine", self.supervisor.engine_state)},
            "config": {
                **self._persistence(desired),
                "revision": desired,
                "expected_revision": self.expected_revision,
                "applied_revision": self.applied_revision,
                "pending_reload": desired != self.expected_revision,
                "converged": desired == self.applied_revision == self.expected_revision,
            },
            "counts": {
                # Declared totals: a stopped engine still owns its cameras.
                "cameras": len(self.target_stack.cameras),
                "enabled": len(self.target_stack.enabled_cameras),
                "running": sum(c["state"] == "running" for c in cameras),
                # Capture cameras' programs are streams of their cameras, not replays.
                "replays": sum(not r.capture for r in self.target_stack.replays),
                "captures": sum(r.capture for r in self.target_stack.replays),
            },
            "servers": snap.get("servers", []),
            "updated_at": snap.get("updated_at"),
        }

    def ready(self) -> tuple[bool, dict[str, Any]]:
        """Whether the owner loop is alive and accepting commands.

        A stopped engine or an empty stack is still ready: it can take commands.
        """
        snap = self.snapshot()
        updated = snap.get("updated_at")
        fresh = updated is not None and time.time() - updated < 10.0
        accepting = fresh and not self.supervisor.stopping and not self.supervisor.commands.full()
        return accepting, {
            "ready": accepting,
            "engine": snap.get("engine", self.supervisor.engine_state),
        }

    def health(self) -> tuple[bool, dict[str, Any]]:
        """Stream health: engine running and every enabled camera publishing."""
        snap = self.snapshot()
        cameras, _ = self.cameras()
        waiting = [
            {"kind": "camera", "port": c["port"], "name": c["name"], "state": c["state"]}
            for c in cameras
            if c["enabled"] and c["state"] not in {"running", "stopped"}
        ]
        waiting.extend(
            {"kind": "replay", "port": r["port"], "name": r["name"], "state": r["state"]}
            for r in self.replays()
            if r["enabled"] and r["state"] != "running"
        )
        ok = (
            snap.get("engine") == "running"
            and not waiting
            and all(s["running"] for s in snap.get("servers", []))
        )
        return ok, {"ready": ok, "engine": snap.get("engine"), "waiting": waiting}

    def _desired_revision(self) -> str | None:
        if self.store is None:
            return self.expected_revision
        try:
            return self.store.disk_revision()
        except ConfigError:
            return None

    def _persistence(self, revision: str | None) -> dict[str, Any]:
        path = self.config_path
        if path is None:
            return {"path": None, "persistence": "ephemeral", "disk_revision": None}
        try:
            writable = all(
                p.stat().st_mode & 0o222 and os.access(p, os.W_OK) for p in (path, path.parent)
            )
        except OSError:
            writable = False
        return {
            "path": str(path),
            "persistence": "file" if writable else "read-only",
            "disk_revision": revision,
        }

    def _camera_view(self, stack: CameraStack, camera: CameraSpec, live: dict[str, Any] | None):
        port, name = camera_key(stack, camera)
        if not camera.enabled:
            state = "disabled"
        elif live is not None:
            state = live["state"]
        else:
            state = "stopped" if self.snapshot().get("engine") != "running" else "pending"
        view = {
            "port": port,
            "name": name,
            "enabled": camera.enabled,
            "state": state,
            "url": stack.read_url(camera, with_credentials=False),
            "source": display_source(camera.source),
            "live": camera.is_live,
            "sync_group": camera.sync_group,
            "simulation": camera.simulation.mode.value,
            "spec": _redacted_spec(camera),
        }
        if live is not None:
            # The readers' measures are v2's (`reader-metrics`).
            hidden = {"port", "name", "state", "measures"}
            view["runtime"] = {k: v for k, v in live.items() if k not in hidden}
        return view

    def cameras(self) -> tuple[list[dict[str, Any]], str | None]:
        stack = self.target_stack
        live = {(c["port"], c["name"]): c for c in self.snapshot().get("cameras", [])}
        return (
            [
                self._camera_view(stack, camera, live.get(camera_key(stack, camera)))
                for camera in stack.cameras
            ],
            self._desired_revision(),
        )

    def camera(self, port: int, name: str) -> tuple[dict[str, Any], str | None]:
        cameras, revision = self.cameras()
        for camera in cameras:
            if camera["port"] == port and camera["name"] == name:
                return camera, revision
        raise _not_found(port, name)

    def replays(self) -> list[dict[str, Any]]:
        live = {(r["port"], r["name"]): r for r in self.snapshot().get("replays", [])}
        stack = self.target_stack
        return [
            {
                "name": replay.name,
                "port": replay.port,
                "enabled": replay.enabled,
                "url": stack.replay_url(replay, with_credentials=False),
                "state": live.get((replay.port, replay.name), {}).get(
                    "state", "disabled" if not replay.enabled else "stopped"
                ),
            }
            for replay in stack.replays
        ]

    def sync_groups(self) -> list[dict[str, Any]]:
        return list(self.snapshot().get("sync_groups", []))

    def urls(self) -> list[str]:
        stack = self.target_stack
        return [stack.read_url(c, with_credentials=False) for c in stack.enabled_cameras] + [
            stack.replay_url(r, with_credentials=False) for r in stack.enabled_replays
        ]

    def _declared_v2(self) -> StackV2:
        """The v2 document the runtime converges to, parsed once per document."""
        stack, text = self.target_stack, self._desired_text
        key = (hashlib.sha256(text.encode()).hexdigest() if text else None, id(stack))
        cached = self._v2_declared
        if cached is not None and cached[0] == key:
            return cached[1]
        try:
            declared = declared_v2(text, stack) if text else migrate_v1(stack)
        except (ValidationError, yaml.YAMLError):
            # An unreadable document must not hide the running cameras.
            declared = migrate_v1(stack)
        self._v2_declared = (key, declared)
        return declared

    @property
    def base_dir(self) -> Path:
        """Where relative file paths are read: beside the configuration file."""
        return self.config_path.parent if self.config_path else Path.cwd()

    def v2_views(self, host: str | None = None) -> tuple[V2Views, str | None]:
        """The camera model v2 view of the desired configuration and its state."""
        return (
            V2Views(self._declared_v2(), self.target_stack, self.snapshot(), host, self.base_dir),
            self._desired_revision(),
        )

    def config(self) -> dict[str, Any]:
        """Declared (YAML) and effective (with CLI overrides) stacks, redacted.

        The raw document is never returned: it can hold credentials.
        """
        document = self._read()
        try:
            declared_stack = parse_stack_text(document.text, self.config_path, allow_empty=True)
            effective_stack = self.effective(declared_stack.model_copy(deep=True))
        except (ConfigError, ValueError) as exc:
            raise ControlError(422, "invalid_config", str(exc)) from exc
        declared = declared_stack.model_dump(mode="json")
        effective = effective_stack.model_dump(mode="json")
        return {
            **self._persistence(document.revision),
            "revision": document.revision,
            "expected_revision": self.expected_revision,
            "applied_revision": self.applied_revision,
            "pending_reload": document.revision != self.expected_revision,
            "declared": redact(declared),
            "effective": redact(effective),
            "provenance": {
                "declared": "file" if self.store else "inline",
                "overridden": _differences(declared, effective),
            },
        }

    # -- operations ---------------------------------------------------------------

    def operation(self, operation_id: str) -> dict[str, Any]:
        with self._lock:
            operation = self._operations.get(operation_id)
            if operation is None:
                raise ControlError(404, "operation_not_found", "unknown operation")
            return operation.to_dict()

    def _reuse(self, idempotency_key: str | None, kind: str, payload: Any) -> dict[str, Any] | None:
        """The operation an earlier identical request created, if any.

        A key replayed with a different request is an error, never a silent
        reuse: the caller would otherwise believe a change it never made.
        """
        if not idempotency_key:
            return None
        with self._lock:
            entry = self._idempotency.get(idempotency_key)
            operation = self._operations.get(entry[0]) if entry else None
        if entry is None:
            return None
        if entry[1] != _fingerprint(kind, payload):
            raise ControlError(
                422,
                "idempotency_key_reused",
                "Idempotency-Key was already used for a different request",
            )
        if operation is None:
            # The key outlived its operation record. Running the request again
            # would do it twice, which is what the key is there to prevent.
            raise ControlError(
                409,
                "idempotency_key_expired",
                "the operation for this Idempotency-Key is no longer kept; "
                "read the current state before sending the change with a new key",
                {"operation_id": entry[0]},
            )
        return operation.to_dict()

    def _new_operation(self, kind: str) -> Operation:
        return Operation(id=uuid.uuid4().hex, kind=kind, instance_id=self.instance_id)

    def _submit(
        self,
        operation: Operation,
        command: ControlCommand,
        idempotency_key: str | None,
        payload: Any,
        on_success: Callable[[], None] | None = None,
    ) -> dict[str, Any]:
        self._admission_snapshot()
        try:
            future = self.supervisor.submit(command)
        except queue.Full as exc:
            raise ControlError(429, "busy", "too many queued commands; retry later") from exc
        except SupervisorError as exc:
            raise ControlError(503, "shutting_down", str(exc)) from exc
        with self._lock:
            operation.future = future
            self._operations[operation.id] = operation
            if len(self._operations) > MAX_OPERATIONS:
                self._operations.popitem(last=False)
            if idempotency_key:
                self._idempotency[idempotency_key] = (
                    operation.id,
                    _fingerprint(operation.kind, payload),
                )
                if len(self._idempotency) > MAX_OPERATIONS:
                    self._idempotency.popitem(last=False)
        self.events.publish(
            "operation", {"id": operation.id, "kind": operation.kind, "status": "queued"}
        )

        def done(result: Future) -> None:
            if result.cancelled():
                self._finish(operation, error=ControlError(503, "cancelled", "operation cancelled"))
                return
            exc = result.exception()
            found = result.result() if exc is None else None
            if isinstance(found, StepResult):
                exc = SupervisorError("; ".join(found.errors)) if found.errors else None
                found = None
            if exc is None:
                if on_success is not None:
                    on_success()
                self._finish(operation, result=found)
            else:
                self._finish(operation, error=exc)

        future.add_done_callback(done)
        if self.on_operation is not None:
            self.on_operation(operation, payload)
        return operation.to_dict()

    def _finish(
        self,
        operation: Operation,
        *,
        result: dict[str, Any] | None = None,
        error: BaseException | None = None,
    ) -> None:
        with self._lock:
            operation.finished_at = time.time()
            operation.future = None
            if error is None:
                operation.status = "succeeded"
                operation.result = {**(operation.result or {}), **(result or {})}
                operation.applied = True
            else:
                operation.status = (
                    "cancelled"
                    if isinstance(error, ControlError) and error.code == "cancelled"
                    else "failed"
                )
                operation.error = _error_dict(error)
        self.events.publish(
            "operation",
            {"id": operation.id, "kind": operation.kind, "status": operation.status},
        )

    # -- engine and camera actions ----------------------------------------------------

    def engine_action(
        self, action: str, *, allow_disruption: bool, idempotency_key: str | None
    ) -> dict[str, Any]:
        if action not in {"start", "stop", "restart"}:
            raise ControlError(422, "invalid_action", f"unknown engine action {action!r}")
        _require_bool(allow_disruption, "allow_disruption")
        kind = f"engine.{action}"
        payload = {"allow_disruption": allow_disruption}
        with self._mutation:
            if (reused := self._reuse(idempotency_key, kind, payload)) is not None:
                return reused
            if action != "start" and not allow_disruption:
                raise ControlError(
                    409,
                    "disruption_not_acknowledged",
                    f"engine {action} interrupts every stream; set allow_disruption",
                )
            return self._submit(
                self._new_operation(kind), EngineCommand(action), idempotency_key, payload
            )

    def camera_action(
        self, port: int, name: str, action: str, *, idempotency_key: str | None
    ) -> dict[str, Any]:
        if action not in {"start", "stop", "restart"}:
            raise ControlError(422, "invalid_action", f"unknown camera action {action!r}")
        kind = f"camera.{action}"
        payload = {"port": port, "name": name}
        with self._mutation:
            if (reused := self._reuse(idempotency_key, kind, payload)) is not None:
                return reused
            camera, _ = self.camera(port, name)
            if not camera["enabled"]:
                raise ControlError(409, "camera_disabled", "enable the camera before acting on it")
            if camera["sync_group"]:
                raise ControlError(
                    409, "group_action_required", "synchronized cameras run as a group"
                )
            if self.snapshot().get("engine") == "stopped":
                raise ControlError(
                    409, "engine_stopped", "start orchestration before acting on a camera"
                )
            return self._submit(
                self._new_operation(kind),
                CameraCommand((port, name), action),
                idempotency_key,
                payload,
            )

    # -- configuration mutations ----------------------------------------------------

    def _read(self) -> ConfigDocument:
        try:
            return self.store.read() if self.store else ConfigDocument.parse(self._declared_text)
        except ConfigError as exc:
            raise ControlError(500, "config_unreadable", str(exc)) from exc

    def _validate(self, text: str) -> CameraStack:
        try:
            desired = parse_stack_text(text, self.config_path, allow_empty=True)
            return self.effective(desired)
        except ConfigError as exc:
            raise ControlError(422, "invalid_config", str(exc)) from exc
        except ValidationError as exc:
            raise ControlError(422, "invalid_config", format_validation_error(exc)) from exc
        except ValueError as exc:
            raise ControlError(422, "invalid_config", str(exc)) from exc

    def _check_precondition(self, document: ConfigDocument, if_match: str | None) -> None:
        _match(if_match, document.revision)
        if document.revision != self.expected_revision:
            raise ControlError(
                409,
                "reload_required",
                "the config file was edited outside the API; plan and apply it first",
                {"revision": document.revision},
            )

    def _keep_plan(self, plan: _Plan) -> None:
        with self._lock:
            self._plans[plan.id] = plan
            while len(self._plans) > MAX_PLANS:
                self._plans.popitem(last=False)

    def _store_plan(self, plan: _Plan) -> dict[str, Any]:
        if not plan.plan.restart_required:
            self._admit(plan.target, plan.plan)
        self._keep_plan(plan)
        stacks = (self.target_stack, plan.target)
        changes = plan.plan
        affected = set(changes.added + changes.updated + changes.removed + changes.restarted)
        if changes.full:
            affected.update(camera_key(s, c) for s in stacks for c in s.enabled_cameras)
        replays = set(changes.replays_updated)
        if changes.full:
            replays.update((r.port, r.name) for s in stacks for r in s.enabled_replays)
        return {
            "plan_id": plan.id,
            "base_revision": plan.base_revision,
            "proposed": plan.text is not None,
            "affected": [{"port": port, "name": name} for port, name in sorted(affected)],
            "reset_sync_groups": sorted(
                {c.sync_group for s in stacks for c in s.enabled_cameras if c.sync_group}
                if changes.full
                else set(changes.reformed)
            ),
            "restart_replays": [{"port": port, "name": name} for port, name in sorted(replays)],
            **plan.plan.to_dict(),
        }

    def _admit(
        self, target: CameraStack, plan: ChangePlan, v2: StackV2 | None = None
    ) -> MediaAdmission:
        """Check listeners and media; ``v2`` reports per-source reasons by v2 ID."""
        if not self.admission_slots.acquire(blocking=False):
            raise ControlError(429, "admission_busy", "all media inspection workers are busy")
        try:
            snap = self._admission_snapshot()
            owned = {s["port"] for s in snap.get("servers", []) if s["running"]}
            owned.update(r["port"] for r in snap.get("replays", []) if r["pid"])
            try:
                check_listeners(
                    target, owned, urlsplit(self.endpoint).port if self.endpoint else self.spec.port
                )
            except SupervisorError as exc:
                raise ControlError(409, "listener_unavailable", str(exc)) from exc
            return preflight(target, plan, self.supervisor.ffprobe, self.supervisor.ffmpeg)
        except MediaBackendUnavailable as exc:
            # A missing optional dependency, not bad media: say which, so the
            # operator installs it instead of re-checking their files.
            raise ControlError(501, "capability_unavailable", str(exc)) from exc
        except AdmissionFailed as exc:
            if v2 is None:
                raise ControlError(422, "media_preflight_failed", MEDIA_PREFLIGHT_FAILED) from exc
            raise ControlError(
                422,
                "admission_failed",
                "media admission failed",
                {"reasons": admission_reasons(exc.rejections, v2, target.server.rtsp_port)},
            ) from exc
        except (OSError, VcamError, ValueError) as exc:
            if v2 is not None:
                raise ControlError(
                    422,
                    "admission_failed",
                    "media admission failed",
                    {"reasons": [{"code": "unreadable_source", "message": "cannot read media"}]},
                ) from exc
            # Diagnostics from codecs, capture parsers or paths can contain credentials.
            raise ControlError(422, "media_preflight_failed", MEDIA_PREFLIGHT_FAILED) from exc
        finally:
            self.admission_slots.release()

    def _unchanged(self, revision: str, owner_revision: str) -> bool:
        """Whether the file and the runtime's target are still what a change read.

        Called under ``_mutation`` after admission ran without it: a change
        prepared against an older state is prepared again.
        """
        return self.expected_revision == owner_revision and self._read().revision == revision

    def _admitted_write(
        self,
        prepare: Callable[[], tuple[str, str, Callable[[], dict[str, Any]]]],
        reuse: Callable[[], dict[str, Any] | None],
    ) -> dict[str, Any]:
        """Run ``prepare`` (edit, validate, admit) outside the write lock.

        ``prepare`` returns the file and runtime revisions it read and a
        ``finish`` step that submits the change. ``finish`` runs under
        ``_mutation`` only if neither revision moved meanwhile; otherwise the
        change is prepared again, and after a few contended attempts it is
        prepared under the lock, so it always completes or fails on its own
        merits. ``reuse`` replays an earlier request with the same key.
        """
        for _ in range(WRITE_ATTEMPTS):
            if (reused := reuse()) is not None:
                return reused
            revision, owner_revision, finish = prepare()
            with self._mutation:
                if (reused := reuse()) is not None:
                    return reused
                if self._unchanged(revision, owner_revision):
                    return finish()
        with self._mutation:
            if (reused := reuse()) is not None:
                return reused
            return prepare()[2]()

    def _edit_cameras(
        self,
        kind: str,
        payload: Any,
        if_match: str | None,
        idempotency_key: str | None,
        edit: Callable[[CommentedMap, CameraStack], None],
    ) -> dict[str, Any]:
        def prepare() -> tuple[str, str, Callable[[], dict[str, Any]]]:
            owner_revision = self.expected_revision
            document = self._read()
            self._check_precondition(document, if_match)
            if config_version(document.data) == 2:
                raise ControlError(409, "config_version_mismatch", V2_READ_ONLY)
            current = self._validate(document.text)
            try:
                edit(document.data, current)
                text = ConfigStore.preview(document)
            except ConfigMigrationRequired as exc:
                raise ControlError(409, "config_migration_required", str(exc)) from exc
            target = self._validate(text)
            plan = plan_changes(self.target_stack, target)
            if plan.disruptive:
                proposal = _Plan(
                    uuid.uuid4().hex, document.revision, owner_revision, text, target, plan
                )
                raise ControlError(
                    409,
                    "full_apply_required",
                    "this change restarts the engine; review the plan and apply it explicitly",
                    self._store_plan(proposal),
                )
            admission = None if plan.restart_required else self._admit(target, plan)

            def finish() -> dict[str, Any]:
                return self._commit_and_apply(
                    kind,
                    document.revision,
                    text,
                    target,
                    plan,
                    False,
                    idempotency_key,
                    payload,
                    owner_revision=document.revision,
                    document=text,
                    admission=admission,
                )

            return document.revision, owner_revision, finish

        return self._admitted_write(prepare, lambda: self._reuse(idempotency_key, kind, payload))

    @staticmethod
    def _places(text: str | None, target: CameraStack) -> Places:
        """Where ``target`` serves each stream; a version 1 camera is only its port and name."""
        if text is None or text_version(text) != 2:
            return {}
        return stream_places(declared_v2(text, target), target.server.rtsp_port)

    def _commit_and_apply(
        self,
        kind: str,
        base_revision: str,
        text: str | None,
        target: CameraStack,
        plan: ChangePlan,
        full: bool,
        idempotency_key: str | None,
        payload: Any,
        *,
        owner_revision: str,
        document: str,
        admission: MediaAdmission | None = None,
    ) -> dict[str, Any]:
        if plan.restart_required:
            raise ControlError(
                409,
                "restart_required",
                "change startup-only settings locally and restart the daemon",
                {"reasons": list(plan.restart_required)},
            )
        if admission is None:
            admission = self._admit(target, plan)
        if self.store is None and text is not None and text_version(text) != 2:
            text = _canonical_stack(parse_stack_text(text, None, allow_empty=True))
        desired = text if text is not None else document
        revision = hashlib.sha256(text.encode()).hexdigest() if text is not None else base_revision
        operation = self._new_operation(kind)
        operation.result = {"revision": revision, "plan": plan.to_dict()}

        def record_desired() -> None:
            before = self._declared_v2()
            with self._lock:
                self.expected_revision = revision
                self.target_stack = target
                self._desired_text = desired
                operation.config_persisted = self.store is not None and text is not None
            self.events.publish("config", {"revision": revision})
            self.events_v2.publish("config", {"revision": revision})
            # Saved inputs have no runtime state of their own: their changes are told here.
            for input_id, change in changed_inputs(before, self._declared_v2()).items():
                self.events_v2.publish("input", {"id": input_id, "change": change})

        def commit_on_owner() -> None:
            # Queue admission and the final version check precede every durable side effect.
            for path, stamp in admission.stamps.items():
                try:
                    unchanged = file_stamp(path) == stamp
                except (SupervisorError, OSError):
                    unchanged = False
                if not unchanged:
                    raise ControlError(409, "source_changed", "source changed after preflight")
            if self.expected_revision != owner_revision:
                raise ControlError(
                    412, "revision_mismatch", "an earlier operation changed the config"
                )
            if self.store is None:
                _match(base_revision, self.expected_revision)
                if text is not None:
                    self._declared_text = text
            elif text is None:
                _match(base_revision, self.store.disk_revision())
            else:
                try:
                    self.store.commit(text, expected_revision=base_revision)
                except ConfigRevisionConflict as exc:
                    raise ControlError(
                        412,
                        "revision_mismatch",
                        "configuration changed; read it again",
                        {"revision": exc.actual_revision},
                    ) from exc
                except ConfigWriteError as exc:
                    if exc.config_persisted:
                        record_desired()
                    raise ControlError(
                        500 if exc.config_persisted else 409,
                        "config_write_failed",
                        str(exc),
                        {"config_persisted": exc.config_persisted},
                    ) from exc
            record_desired()

        def applied() -> None:
            self.applied_revision = revision

        renamed = None
        if kind == "camera.update" and len(plan.removed) == len(plan.added) == 1:
            renamed = (plan.removed[0], plan.added[0])
        return self._submit(
            operation,
            ApplyCommand(
                target,
                full=full,
                before_apply=commit_on_owner,
                renamed=renamed,
                places=self._places(desired, target),
                admission=admission,
            ),
            idempotency_key,
            payload,
            applied,
        )

    def create_camera(
        self, body: dict[str, Any], *, if_match: str | None, idempotency_key: str | None
    ) -> dict[str, Any]:
        entry = _camera_entry(body)

        def edit(data: CommentedMap, _current: CameraStack) -> None:
            camera_nodes(data).append(camera_fields(data, entry))

        return self._edit_cameras("camera.create", body, if_match, idempotency_key, edit)

    def update_camera(
        self,
        port: int,
        name: str,
        patch: dict[str, Any],
        *,
        if_match: str | None,
        idempotency_key: str | None,
    ) -> dict[str, Any]:
        if not isinstance(patch, dict) or not patch:
            raise ControlError(422, "invalid_request", "send a JSON merge patch object")

        def edit(data: CommentedMap, current: CameraStack) -> None:
            cameras = camera_nodes(data)
            index = _camera_index(current, port, name)
            _merge_patch(cameras[index], camera_fields(data, patch))

        return self._edit_cameras(
            "camera.update",
            {"port": port, "name": name, "patch": patch},
            if_match,
            idempotency_key,
            edit,
        )

    def delete_camera(
        self, port: int, name: str, *, if_match: str | None, idempotency_key: str | None
    ) -> dict[str, Any]:
        def edit(data: CommentedMap, current: CameraStack) -> None:
            del camera_nodes(data)[_camera_index(current, port, name)]

        return self._edit_cameras(
            "camera.delete", {"port": port, "name": name}, if_match, idempotency_key, edit
        )

    def plan(self, text: str | None, *, if_match: str | None) -> dict[str, Any]:
        """Preview converging to the file on disk, or to a proposed ``text``."""
        return self._store_plan(self._new_plan(text, if_match))

    def _new_plan(self, text: str | None, if_match: str | None) -> _Plan:
        document = self._read()
        if text is not None:
            _match(if_match, document.revision)
            if config_version(document.data) == 2 and text_version(text) != 2:
                # A v1 document cannot describe v2-only cameras; applying it would drop them.
                raise ControlError(
                    409,
                    "config_version_mismatch",
                    "the configuration file is version 2; plan a version 2 document",
                )
        owner_revision = self.expected_revision
        source = text if text is not None else document.text
        target, plan = self._document_plan(source)
        return _Plan(
            uuid.uuid4().hex, document.revision, owner_revision, text, target, plan, source
        )

    def _document_plan(self, text: str) -> tuple[CameraStack, ChangePlan]:
        target = self._validate(text)
        plan = plan_changes(self.target_stack, target)
        declared = parse_stack_text(text, self.config_path, allow_empty=True)
        # A CLI override must not mask an unsafe edit to the next daemon invocation.
        # Media roots are read on each /assets request, so they are not startup-only.
        if (
            declared.control.model_copy(update={"media_roots": []})
            != self._launch_declared.control.model_copy(update={"media_roots": []})
            or declared.server.ntp_server != self._launch_declared.server.ntp_server
        ) and not plan.restart_required:
            plan = replace(plan, restart_required=("control and clock settings are startup-only",))
        return target, plan

    def apply(
        self,
        plan_id: str,
        *,
        allow_disruption: bool,
        if_match: str | None,
        idempotency_key: str | None,
        v2: bool = False,
    ) -> dict[str, Any]:
        """Commit (when proposed) and converge to a previously reviewed plan.

        ``v2`` reports admission failures in the v2 shape, per v2 ID.
        """
        _require_bool(allow_disruption, "allow_disruption")
        payload = {"plan_id": plan_id, "allow_disruption": allow_disruption}

        def prepare() -> tuple[str, str, Callable[[], dict[str, Any]]]:
            document = self._read()
            _match(if_match, document.revision)
            with self._lock:
                plan = self._plans.get(plan_id)
            if plan is None:
                raise ControlError(404, "plan_not_found", "unknown or expired plan; plan again")
            if (
                document.revision != plan.base_revision
                or self.expected_revision != plan.owner_revision
            ):
                raise ControlError(
                    409, "plan_stale", "configuration changed since this plan; plan again"
                )
            if plan.disruptive and not allow_disruption:
                raise ControlError(
                    409,
                    "disruption_not_acknowledged",
                    "this plan restarts more than it changes; set allow_disruption",
                    plan.plan.to_dict(),
                )
            admission = (
                None
                if plan.plan.restart_required
                else self._admit(plan.target, plan.plan, self._v2_of(plan) if v2 else None)
            )

            def finish() -> dict[str, Any]:
                accepted = self._commit_and_apply(
                    "config.apply",
                    plan.base_revision,
                    plan.text,
                    plan.target,
                    plan.plan,
                    plan.plan.disruptive,
                    idempotency_key,
                    payload,
                    owner_revision=plan.owner_revision,
                    document=plan.document,
                    admission=admission,
                )
                with self._lock:
                    self._plans.pop(plan_id, None)
                return accepted

            return plan.base_revision, plan.owner_revision, finish

        return self._admitted_write(
            prepare, lambda: self._reuse(idempotency_key, "config.apply", payload)
        )

    def reload(self) -> dict[str, Any]:
        """Preview converging to the file as it is on disk now.

        Reloading never changes the runtime by itself: callers apply the
        returned plan with ``apply(plan_id, if_match=base_revision)``.
        """
        return self._store_plan(self._reload_plan())

    def _reload_plan(self) -> _Plan:
        if self.store is None:
            raise ControlError(
                409, "ephemeral_config", "inline stacks have no configuration file to reload"
            )
        document = self._read()
        target, plan = self._document_plan(document.text)
        return _Plan(
            uuid.uuid4().hex,
            document.revision,
            self.expected_revision,
            None,
            target,
            plan,
            document.text,
        )

    # -- camera model v2 ------------------------------------------------------------

    def config_v2(self) -> dict[str, Any]:
        """As :meth:`config`, with the declared document in the v2 shape."""
        payload = self.config()
        document = self._read()
        version = text_version(document.text)
        try:
            declared = (
                StackV2.model_validate(yaml.safe_load(document.text))
                if version == 2
                else migrate_v1(parse_stack_text(document.text, self.config_path, allow_empty=True))
            )
        except (ConfigError, ValidationError, ValueError) as exc:
            raise ControlError(422, "invalid_config", str(exc)) from exc
        payload.pop("effective", None)
        return {**payload, "version": version, "declared": redact(declared.model_dump(mode="json"))}

    def _render_v2(self, plan: _Plan, after: StackV2) -> dict[str, Any]:
        rendered = impact(
            self._declared_v2(),
            after,
            plan.plan,
            ports=(self.target_stack.server.rtsp_port, plan.target.server.rtsp_port),
            plan_id=plan.id,
            base_revision=plan.base_revision,
            target=plan.target,
        )
        plan.v2_disruptive = rendered["disruptive"]
        plan.v2 = after
        return rendered

    def _check_v2(self, text: str) -> tuple[StackV2, CameraStack]:
        """Validate a v2 document; return it and the stack the engine would serve."""
        try:
            stack = StackV2.model_validate(yaml.safe_load(text))
        except ValidationError as exc:
            raise _invalid(validation_errors(exc)) from exc
        except yaml.YAMLError as exc:
            raise _invalid([{"path": "", "code": "yaml", "message": "invalid YAML"}]) from exc
        try:
            to_v1(stack)
        except NotServableError as exc:
            raise ControlError(501, "capability_unavailable", str(exc)) from exc
        except ValidationError as exc:
            # A rule only the served stack checks; its locations name that stack,
            # not this document, so report the reasons against the whole document.
            raise _invalid([{**error, "path": ""} for error in validation_errors(exc)]) from exc
        try:
            return stack, self._validate(text)
        except ControlError as exc:
            raise _invalid(
                [{"path": "", "code": exc.code, "message": redact_text(exc.message)}]
            ) from exc

    def _v2_of(self, plan: _Plan) -> StackV2:
        """The v2 document a plan converges to, for v2 IDs in its reasons."""
        if plan.v2 is not None:
            return plan.v2
        if text_version(plan.document) == 2:
            return self._check_v2(plan.document)[0]
        return migrate_v1(plan.target)

    def _v2_plan(self, plan: _Plan) -> dict[str, Any]:
        """Admit and keep a configuration plan; render it in the v2 shape."""
        after = self._v2_of(plan)
        if not plan.plan.restart_required:
            self._admit(plan.target, plan.plan, after)
        self._keep_plan(plan)
        return self._render_v2(plan, after)

    def plan_v2(self, text: str | None, *, if_match: str | None) -> dict[str, Any]:
        if text is not None:
            if text_version(text) != 2:
                raise ControlError(
                    409, "config_version_mismatch", "plan a version 2 document through /api/v2"
                )
            _match(if_match, self._read().revision)
            self._check_v2(text)
        return self._v2_plan(self._new_plan(text, if_match))

    def reload_v2(self) -> dict[str, Any]:
        return self._v2_plan(self._reload_plan())

    def edit_v2(
        self,
        kind: str,
        payload: Any,
        edit: Callable[[CommentedMap, StackV2], None],
        *,
        if_match: str | None,
        idempotency_key: str | None,
        dry_run: bool,
        allow_disruption: bool,
    ) -> dict[str, Any]:
        """One v2 configuration change: edit, validate, admit, then plan or apply.

        Returns the plan for a dry run, otherwise the accepted operation.
        """
        _require_bool(dry_run, "dry_run")
        _require_bool(allow_disruption, "allow_disruption")
        payload = {"request": payload, "allow_disruption": allow_disruption}

        def prepare() -> tuple[str, str, Callable[[], dict[str, Any]]]:
            owner_revision = self.expected_revision
            document = self._read()
            self._check_precondition(document, if_match)
            if config_version(document.data) != 2:
                raise ControlError(409, "config_version_mismatch", V1_FILE)
            try:
                edit(document.data, self._declared_v2())
                text = ConfigStore.preview(document)
            except ConfigMigrationRequired as exc:
                raise ControlError(409, "config_migration_required", str(exc)) from exc
            after, target = self._check_v2(text)
            plan = plan_changes(self.target_stack, target)
            admission = None if plan.restart_required else self._admit(target, plan, after)
            proposal = _Plan(
                uuid.uuid4().hex, document.revision, owner_revision, text, target, plan, text
            )
            rendered = self._render_v2(proposal, after)
            if dry_run or (proposal.disruptive and not allow_disruption):
                self._keep_plan(proposal)
            if dry_run:
                return document.revision, owner_revision, lambda: rendered
            if proposal.disruptive and not allow_disruption:
                raise ControlError(
                    409,
                    "disruption_required",
                    "this change restarts more than what it edits; review the plan and "
                    "repeat the request with allow_disruption=true",
                    {"plan": rendered},
                )

            def finish() -> dict[str, Any]:
                return self._commit_and_apply(
                    kind,
                    document.revision,
                    text,
                    target,
                    plan,
                    plan.disruptive,
                    idempotency_key,
                    payload,
                    owner_revision=document.revision,
                    document=text,
                    admission=admission,
                )

            return document.revision, owner_revision, finish

        if dry_run:
            # A preview changes nothing: it needs no lock and replays no key.
            return prepare()[2]()
        return self._admitted_write(prepare, lambda: self._reuse(idempotency_key, kind, payload))

    def _check_camera(
        self, values: dict[str, Any], current: StackV2, replacing: str | None
    ) -> None:
        try:
            camera = CameraV2.model_validate(values)
        except ValidationError as exc:
            raise _invalid(validation_errors(exc)) from exc
        taken = {c.id for c in current.cameras} | {s.id for s in current.scenes}
        taken |= {r.id for r in current.replays}
        if camera.id in taken and camera.id != replacing:
            raise ControlError(409, "id_in_use", f"id {camera.id!r} is already in use")
        # A path is free where the engine serves it, and in the file by itself:
        # the command line may have set another port than the file's.
        for default in dict.fromkeys(
            (self.target_stack.server.rtsp_port, current.server.rtsp_port)
        ):
            used = {
                (other.port or default, other.stream_path(stream)): other.id
                for other in current.cameras
                if other.id != replacing
                for stream in other.streams
            }
            for stream in camera.streams:
                key = (camera.port or default, camera.stream_path(stream))
                if key in used:
                    raise ControlError(
                        409,
                        "path_in_use",
                        f"port {key[0]} path {key[1]!r} is used by camera {used[key]!r}",
                        {"port": key[0], "path": key[1], "camera": used[key]},
                    )

    def create_camera_v2(self, body: dict[str, Any], **options: Any) -> dict[str, Any]:
        camera_id = body.get("id")
        if not isinstance(camera_id, str):
            raise _invalid([{"path": "id", "code": "missing", "message": "a camera needs an id"}])

        def edit(data: CommentedMap, current: StackV2) -> None:
            values = camera_document(body, camera_id, None, self.target_stack.server.rtsp_port)
            self._check_camera(values, current, None)
            _section(data, "cameras").append(CommentedMap(values))

        return self.edit_v2("v2.camera.create", body, edit, **options)

    def _edit_camera(
        self,
        kind: str,
        camera_id: str,
        body: dict[str, Any],
        build: Callable[[dict[str, Any], int], dict[str, Any]],
        **options: Any,
    ) -> dict[str, Any]:
        if body.get("id", camera_id) != camera_id:
            raise _invalid(
                [{"path": "id", "code": "immutable", "message": "create a camera to change its id"}]
            )

        def edit(data: CommentedMap, current: StackV2) -> None:
            nodes = _section(data, "cameras")
            node = nodes[_index(nodes, camera_id, "camera")]
            values = build(plain(node), self.target_stack.server.rtsp_port)
            self._check_camera(values, current, camera_id)
            replace_node(node, values)

        return self.edit_v2(kind, {"id": camera_id, "body": body}, edit, **options)

    def replace_camera_v2(
        self, camera_id: str, body: dict[str, Any], **options: Any
    ) -> dict[str, Any]:
        return self._edit_camera(
            "v2.camera.replace",
            camera_id,
            body,
            lambda stored, port: camera_document(body, camera_id, stored, port),
            **options,
        )

    def patch_camera_v2(
        self, camera_id: str, patch: dict[str, Any], **options: Any
    ) -> dict[str, Any]:
        if not patch:
            raise ControlError(422, "invalid_request", "send a JSON merge patch object")
        changes = {k: v for k, v in patch.items() if k not in READ_ONLY["camera"]}
        return self._edit_camera(
            "v2.camera.patch",
            camera_id,
            patch,
            lambda stored, port: camera_document(
                merge_patch(stored, changes), camera_id, stored, port
            ),
            **options,
        )

    def delete_camera_v2(self, camera_id: str, **options: Any) -> dict[str, Any]:
        def edit(data: CommentedMap, _current: StackV2) -> None:
            nodes = _section(data, "cameras")
            del nodes[_index(nodes, camera_id, "camera")]
            for scene in _section(data, "scenes") if "scenes" in data else ():
                members = scene.get("cameras")
                if isinstance(members, list) and camera_id in members:
                    members.remove(camera_id)

        return self.edit_v2("v2.camera.delete", {"id": camera_id}, edit, **options)

    def put_scene_v2(self, scene_id: str, body: dict[str, Any], **options: Any) -> dict[str, Any]:
        if body.get("id", scene_id) != scene_id:
            raise _invalid(
                [{"path": "id", "code": "immutable", "message": "create a scene to change its id"}]
            )
        unknown = sorted(set(body) - {"id", "cameras", "replays", "state"})
        if unknown:
            raise _invalid(
                [
                    {"path": key, "code": "extra_forbidden", "message": "unknown field"}
                    for key in unknown
                ]
            )
        values: dict[str, Any] = {"id": scene_id, "cameras": body.get("cameras", [])}
        if body.get("replays"):
            values["replays"] = body["replays"]
        try:
            SceneSpec.model_validate(values)
        except ValidationError as exc:
            raise _invalid(validation_errors(exc)) from exc

        def edit(data: CommentedMap, current: StackV2) -> None:
            others = {c.id for c in current.cameras} | {r.id for r in current.replays}
            if scene_id in others:
                raise ControlError(409, "id_in_use", f"id {scene_id!r} is already in use")
            nodes = _section(data, "scenes")
            index = _find(nodes, scene_id)
            if index is None:
                nodes.append(CommentedMap(values))
            else:
                replace_node(nodes[index], values)

        return self.edit_v2("v2.scene.put", {"id": scene_id, "body": body}, edit, **options)

    def delete_scene_v2(self, scene_id: str, **options: Any) -> dict[str, Any]:
        def edit(data: CommentedMap, _current: StackV2) -> None:
            nodes = _section(data, "scenes")
            del nodes[_index(nodes, scene_id, "scene")]

        return self.edit_v2("v2.scene.delete", {"id": scene_id}, edit, **options)

    def put_asset_roots_v2(self, body: dict[str, Any], **options: Any) -> dict[str, Any]:
        """Replace ``control.media_roots`` (capability ``asset-roots``).

        The roots are read on each ``/assets`` request, so the change restarts
        nothing. Sources are paths: cameras that play files under a removed
        root keep playing.
        """
        errors = [
            {"path": key, "code": "extra_forbidden", "message": "unknown field"}
            for key in sorted(set(body) - {"roots"})
        ]
        if "roots" not in body:
            errors.append({"path": "roots", "code": "missing", "message": "send the list of roots"})
        if errors:
            raise _invalid(errors)
        try:
            roots = ControlSpec.model_validate({"media_roots": body["roots"]}).media_roots
        except ValidationError as exc:
            raise _invalid(
                [
                    {**error, "path": "roots" + error["path"].removeprefix("media_roots")}
                    for error in validation_errors(exc)
                ]
            ) from exc
        if len(roots) > MAX_ASSET_ROOTS:
            raise _invalid(
                [
                    {
                        "path": "roots",
                        "code": "too_long",
                        "message": f"at most {MAX_ASSET_ROOTS} media roots",
                    }
                ]
            )
        for index, root in enumerate(roots):
            if len(root) > MAX_ASSET_ROOT_LENGTH:
                raise _invalid(
                    [
                        {
                            "path": f"roots.{index}",
                            "code": "string_too_long",
                            "message": f"a media root has at most {MAX_ASSET_ROOT_LENGTH} "
                            "characters",
                        }
                    ]
                )

        def edit(data: CommentedMap, _current: StackV2) -> None:
            control = data.get("control")
            if control is None:
                if not roots:
                    return
                control = CommentedMap()
                # After the settings that lead a document, before its cameras.
                leading = sum(1 for key in data if key in ("version", "server"))
                data.insert(leading, "control", control)
            if not isinstance(control, CommentedMap):
                raise ConfigMigrationRequired("write control as a mapping before editing")
            if roots or "media_roots" in control:
                control["media_roots"] = roots

        return self.edit_v2("v2.assets.roots", {"roots": roots}, edit, **options)

    def ingest_v2(self, host: str | None = None) -> dict[str, Any]:
        """The ingest and its feeds (capability ``ingest-feeds``).

        ``host`` is the address the caller reaches the engine at, shown in the
        publish address of an ingest that listens on every interface.
        """
        with self._lock:
            feeds = self._feeds
        return ingest_view(self.target_stack.ingest, feeds, self._declared_v2(), host)

    def feed_subject_v2(self, feed_id: str) -> Subject:
        """What a thumbnail or a clip of an ingest feed is read from."""
        ingest = self.target_stack.ingest
        known = {feed["id"] for feed in self.ingest_v2()["feeds"]}
        if ingest is None or feed_id not in known:
            raise ControlError(404, "feed_not_found", f"no feed {feed_id!r}")
        return Subject("live", feed_source(ingest, feed_id))

    def ingest_manifest_v2(self, body: Any) -> dict[str, Any]:
        """The cameras a simulator manifest describes; creates nothing."""
        try:
            return {"cameras": manifest_cameras(body, self.target_stack.ingest)}
        except ManifestError as exc:
            raise _invalid(
                [{**error, "message": redact_text(error["message"])} for error in exc.errors]
            ) from exc

    def put_ingest_v2(self, body: dict[str, Any], **options: Any) -> dict[str, Any]:
        """Turn the ingest on, or change its address, port or password.

        A field left out keeps its value, so a client that never reads the
        password can change the port. The engine restarts to apply it, which
        the plan says.
        """
        fields = ("host", "rtsp_port", "password")
        unknown = sorted(set(body) - set(fields))
        if unknown:
            raise _invalid(
                [
                    {"path": key, "code": "extra_forbidden", "message": "unknown field"}
                    for key in unknown
                ]
            )
        current = self.target_stack.ingest
        values = {**(current.model_dump() if current is not None else {}), **body}
        try:
            ingest = IngestSpec.model_validate(values)
        except ValidationError as exc:
            raise _invalid(validation_errors(exc)) from exc
        defaults = IngestSpec()

        def edit(data: CommentedMap, _current: StackV2) -> None:
            node = data.get("ingest")
            if node is None:
                node = CommentedMap()
                # After the settings that lead a document, before its cameras.
                leading = sum(1 for key in data if key in ("version", "server", "control"))
                data.insert(leading, "ingest", node)
            if not isinstance(node, CommentedMap):
                raise ConfigMigrationRequired("write ingest as a mapping before editing")
            for name in fields:
                value = getattr(ingest, name)
                if name in node or value != getattr(defaults, name):
                    node[name] = value

        return self.edit_v2("v2.ingest.put", body, edit, **options)

    def delete_ingest_v2(self, **options: Any) -> dict[str, Any]:
        """Turn the ingest off. Cameras that read its feeds wait for their source."""

        def edit(data: CommentedMap, _current: StackV2) -> None:
            data.pop("ingest", None)

        return self.edit_v2("v2.ingest.delete", {}, edit, **options)

    def inputs_v2(self) -> tuple[list[dict[str, Any]], str | None]:
        """The saved inputs and the revision they are read at.

        Network cameras (capability ``network-inputs``), and video files and
        captures (capability ``file-inputs``).
        """
        views, revision = self.v2_views()
        return views.inputs(), revision

    def input_v2(self, input_id: str) -> tuple[dict[str, Any], str | None]:
        views, revision = self.v2_views()
        spec = views.stack.input(input_id)
        if spec is None:
            raise ControlError(404, "input_not_found", f"no input {input_id!r}")
        return views.input(spec), revision

    def input_subject_v2(self, input_id: str) -> Subject:
        """What a thumbnail or a clip of a saved input is read from.

        A network camera is read at its URL, with its stored credentials.
        """
        spec = self._declared_v2().input(input_id)
        if spec is None:
            raise ControlError(404, "input_not_found", f"no input {input_id!r}")
        if spec.path is not None:
            file = resolved_path(spec.path, self.base_dir)
            return Subject("capture" if spec.kind == "capture" else "file", file)
        return Subject("live", spec.play_url(None) or "")

    def stream_subject_v2(self, camera_id: str, stream_name: str) -> Subject:
        """What a thumbnail or a clip of a camera's stream is read from (``camera-previews``).

        The stream as a client receives it: the engine reads its own published
        stream over loopback, with the credentials its readers need, so effects
        and the stream's own resolution show. Only a stream that publishes now
        can be read; the error says what the camera and the stream are doing.
        """
        views, _ = self.v2_views()
        camera, stream = _find_stream(views.stack, camera_id, stream_name)
        state = views.camera(camera)["state"]
        status = next(s["status"] for s in state["streams"] if s["name"] == stream_name)
        if status != "running":
            raise ControlError(
                409,
                "stream_not_publishing",
                f"stream {stream_name!r} of camera {camera_id!r} is not publishing ({status})",
                {
                    "camera": camera_id,
                    "stream": stream_name,
                    "camera_status": state["status"],
                    "stream_status": status,
                },
            )
        return Subject("live", views.local_url(camera, stream), own=True)

    def stream_samples_v2(self, camera_id: str, stream_name: str, since: float) -> dict[str, Any]:
        """The last hour of a stream's measures, or what came after ``since``."""
        _find_stream(self.v2_views()[0].stack, camera_id, stream_name)
        return {
            "camera": camera_id,
            "stream": stream_name,
            **self.samples.since(camera_id, stream_name, since),
        }

    def _check_input(self, values: dict[str, Any], current: StackV2 | None = None) -> None:
        """Validate an input; with ``current``, refuse a file another input already names."""
        if values.get("url") is None and values.get("path") is None:
            raise _invalid(
                [{"path": "url", "code": "missing", "message": "an input needs a url or a path"}]
            )
        try:
            spec = InputSpec.model_validate(values)
        except ValidationError as exc:
            raise _invalid(validation_errors(exc)) from exc
        if spec.path is None or current is None:
            return
        # Two spellings of one file, such as a relative and an absolute path.
        file = resolved_path(spec.path, self.base_dir)
        for other in current.inputs:
            if (
                other.id != spec.id
                and other.path is not None
                and resolved_path(other.path, self.base_dir) == file
            ):
                raise _invalid(
                    [
                        {
                            "path": "path",
                            "code": "duplicate_path",
                            "message": f"input {other.id!r} already names this file",
                        }
                    ]
                )

    def create_input_v2(self, body: dict[str, Any], **options: Any) -> dict[str, Any]:
        """Save an input: a network camera by its URL, or a file or capture by its path.

        A sensor reads a network camera as ``input://<id>`` and plays a file
        by its path, so saving either restarts nothing.
        """
        input_id = body.get("id")
        if not isinstance(input_id, str):
            raise _invalid([{"path": "id", "code": "missing", "message": "an input needs an id"}])
        values = input_document(body, input_id, None)
        self._check_input(values)

        def edit(data: CommentedMap, current: StackV2) -> None:
            if current.input(input_id) is not None:
                raise ControlError(409, "id_in_use", f"input {input_id!r} already exists")
            self._check_input(values, current)
            if data.get("inputs") is None and "cameras" in data:
                # Inputs are read by cameras: they come before them, as in a written file.
                data.insert(list(data).index("cameras"), "inputs", CommentedSeq())
            _section(data, "inputs").append(CommentedMap(values))

        return self.edit_v2("v2.input.create", body, edit, **options)

    def _edit_input(
        self,
        kind: str,
        input_id: str,
        body: dict[str, Any],
        build: Callable[[dict[str, Any]], dict[str, Any]],
        **options: Any,
    ) -> dict[str, Any]:
        if body.get("id", input_id) != input_id:
            raise _invalid(
                [{"path": "id", "code": "immutable", "message": "save an input to change its id"}]
            )

        def edit(data: CommentedMap, current: StackV2) -> None:
            nodes = _section(data, "inputs")
            node = nodes[_index(nodes, input_id, "input")]
            stored = plain(node)
            values = build(stored)
            # A network camera is read by reference and a file by its path:
            # turning one into the other would strand the cameras that use it.
            is_file = stored.get("path") is not None
            given = "url" if is_file else "path"
            if values.get(given) is not None:
                raise _invalid(
                    [
                        {
                            "path": given,
                            "code": "immutable",
                            "message": "an input cannot change between url and path; "
                            "save another input",
                        }
                    ]
                )
            self._check_input(values, current)
            replace_node(node, values)

        return self.edit_v2(kind, {"id": input_id, "body": body}, edit, **options)

    def replace_input_v2(
        self, input_id: str, body: dict[str, Any], **options: Any
    ) -> dict[str, Any]:
        """Replace an input. The cameras that read it restart when what they read changes.

        Nothing restarts for a file input: cameras name its path, not the input.
        """
        return self._edit_input(
            "v2.input.replace",
            input_id,
            body,
            lambda stored: input_document(body, input_id, stored),
            **options,
        )

    def patch_input_v2(
        self, input_id: str, patch: dict[str, Any], **options: Any
    ) -> dict[str, Any]:
        if not patch:
            raise ControlError(422, "invalid_request", "send a JSON merge patch object")
        changes = {k: v for k, v in patch.items() if k not in READ_ONLY["input"]}
        return self._edit_input(
            "v2.input.patch",
            input_id,
            patch,
            lambda stored: input_document(merge_patch(stored, changes), input_id, stored),
            **options,
        )

    def delete_input_v2(self, input_id: str, **options: Any) -> dict[str, Any]:
        """Remove an input no camera reads, or a file input no camera plays."""

        def edit(data: CommentedMap, current: StackV2) -> None:
            nodes = _section(data, "inputs")
            index = _index(nodes, input_id, "input")
            users = current.input_users(input_id)
            spec = current.input(input_id)
            if spec is not None and spec.path is not None:
                file = resolved_path(spec.path, self.base_dir)
                users = current.file_users(self.base_dir).get(file, [])
            if users:
                cameras = sorted({user["camera"] for user in users})
                raise ControlError(
                    409,
                    "input_in_use",
                    f"input {input_id!r} is read by {', '.join(cameras)}",
                    {"cameras": cameras, "in_use_by": users},
                )
            del nodes[index]
            if not nodes:
                del data["inputs"]

        return self.edit_v2("v2.input.delete", {"id": input_id}, edit, **options)

    def resolve_source_v2(self, source: Path | str) -> Path | str:
        """What the engine reads for a sensor source: a saved input becomes its URL."""
        if not is_input_ref(source):
            return source
        stack = self._declared_v2()
        try:
            found, resolved = stack.input_of(source), stack.resolve(source)
        except ValueError:
            # Not a reference at all: no input can answer to it.
            found, resolved = None, source
        if found is not None and found.path is not None:
            raise ControlError(
                422, "input_is_file", f"input {found.id!r} is a file; name it by its path"
            )
        if is_input_ref(resolved):
            raise ControlError(404, "input_not_found", "no saved input or rendition by that name")
        return resolved

    def camera_action_v2(
        self,
        camera_id: str,
        action: str,
        *,
        stream: str | None = None,
        seconds: float | None = None,
        idempotency_key: str | None,
    ) -> dict[str, Any]:
        """``stream`` and ``seconds`` are for the actions on new readers."""
        if action not in {"start", "stop", "restart", *READER_ACTIONS}:
            raise ControlError(422, "invalid_action", f"unknown camera action {action!r}")
        kind = f"v2.camera.{action}"
        payload: dict[str, Any] = {"id": camera_id}
        if action in READER_ACTIONS:
            payload |= {"stream": stream, "seconds": seconds}
        with self._mutation:
            if (reused := self._reuse(idempotency_key, kind, payload)) is not None:
                return reused
            stack = self._declared_v2()
            camera = next((c for c in stack.cameras if c.id == camera_id), None)
            if camera is None:
                raise ControlError(404, "camera_not_found", f"no camera {camera_id!r}")
            if not camera.enabled:
                raise ControlError(409, "camera_disabled", "enable the camera before acting on it")
            # A scene member acts on its own streams; the scene keeps its epoch.
            self._require_engine("acting on a camera")
            command: ControlCommand
            if action in READER_ACTIONS:
                rtsp_port = self.target_stack.server.rtsp_port
                try:
                    command = reader_command(stack, camera, action, stream, seconds, rtsp_port)
                except LookupError as exc:
                    raise ControlError(404, "stream_not_found", str(exc.args[0])) from exc
                except ValueError as exc:
                    raise ControlError(409, "no_network_copy", str(exc)) from exc
            else:
                command = self._clock_command([camera], stack, action)
            return self._submit(
                self._new_operation(kind),
                command,
                idempotency_key,
                payload,
            )

    def scene_action_v2(
        self, scene_id: str, action: str, *, idempotency_key: str | None
    ) -> dict[str, Any]:
        """Act on a scene's clock; a dormant scene acts on its one enabled camera."""
        if action not in {"start", "stop", "restart"}:
            raise ControlError(422, "invalid_action", f"unknown scene action {action!r}")
        kind = f"v2.scene.{action}"
        payload = {"id": scene_id}
        with self._mutation:
            if (reused := self._reuse(idempotency_key, kind, payload)) is not None:
                return reused
            stack = self._declared_v2()
            scene = next((s for s in stack.scenes if s.id == scene_id), None)
            if scene is None:
                raise ControlError(404, "scene_not_found", f"no scene {scene_id!r}")
            members = [c for c in stack.cameras if c.id in scene.cameras and c.enabled]
            if not members:
                raise ControlError(
                    409, "camera_disabled", "enable a camera of the scene before acting on it"
                )
            self._require_engine("acting on a scene")
            command = (
                ClockCommand((scene.id,), action)
                if stack.is_active(scene)
                else self._clock_command(members, stack, action)
            )
            return self._submit(self._new_operation(kind), command, idempotency_key, payload)

    def _require_engine(self, doing: str) -> None:
        if self.snapshot().get("engine") == "stopped":
            raise ControlError(409, "engine_stopped", f"start orchestration before {doing}")

    def _clock_command(self, cameras: list[CameraV2], stack: StackV2, action: str) -> ClockCommand:
        """A camera with its own clock acts on that clock; others act on each stream.

        Streams of a scene member leave and rejoin the scene's running epoch.
        """
        groups: list[str] = []
        streams: list[tuple[int, str]] = []
        captures: list[tuple[int, str]] = []
        for camera in cameras:
            if stack.clock_of(camera) == "camera":
                groups.append(camera.id)
                continue
            port = camera.port or self.target_stack.server.rtsp_port
            if camera.kind == "capture":
                # Each capture sensor is a program of the capture server; its
                # derived streams are relays like any other.
                captures.extend(
                    (stack.captures.port, f"{camera.id}/{sensor}")
                    for sensor in dict.fromkeys(stream.sensor for stream in camera.streams)
                )
                streams.extend(
                    (port, camera.stream_path(stream)) for stream in camera.derived_streams()
                )
                continue
            streams.extend((port, camera.stream_path(stream)) for stream in camera.streams)
        return ClockCommand(tuple(groups), action, tuple(streams), tuple(captures))


# -- helpers ----------------------------------------------------------------------


V1_FILE = (
    "the configuration file is version 1; migrate it with `vcam config migrate`, "
    "or plan a version 2 document"
)


def _invalid(errors: list[dict[str, str]]) -> ControlError:
    return ControlError(422, "validation_failed", "the change is invalid", {"errors": errors})


def _section(data: CommentedMap, key: str) -> Any:
    """A top-level list of mappings in a v2 document, created when missing."""
    if data.get(key) is None:
        data[key] = CommentedSeq()
    nodes = data[key]
    if not isinstance(nodes, CommentedSeq) or any(not isinstance(n, CommentedMap) for n in nodes):
        raise ConfigMigrationRequired(f"write {key} as a list of mappings before editing")
    return nodes


def _find(nodes: Any, item_id: str) -> int | None:
    return next((i for i, node in enumerate(nodes) if node.get("id") == item_id), None)


def _index(nodes: Any, item_id: str, kind: str) -> int:
    index = _find(nodes, item_id)
    if index is None:
        raise ControlError(404, f"{kind}_not_found", f"no {kind} {item_id!r}")
    return index


MEDIA_PREFLIGHT_FAILED = (
    "media admission failed; check that enabled sources exist on the engine host "
    "and contain a supported video track or replay"
)


def _canonical_stack(stack: CameraStack) -> str:
    return json.dumps(stack.model_dump(mode="json"), sort_keys=True, separators=(",", ":"))


def _fingerprint(kind: str, payload: Any) -> str:
    raw = json.dumps([kind, payload], sort_keys=True, separators=(",", ":"), default=str)
    return hashlib.sha256(raw.encode()).hexdigest()


def _require_bool(value: Any, name: str) -> None:
    if not isinstance(value, bool):
        raise ControlError(422, "invalid_request", f"`{name}` must be a JSON boolean")


def _match(if_match: str | None, revision: str) -> None:
    """Enforce ``If-Match`` against the current config revision."""
    if if_match is None:
        raise ControlError(
            428,
            "precondition_required",
            "send If-Match with the config revision",
            {"revision": revision},
        )
    if if_match.strip().strip('"') != revision:
        raise ControlError(
            412,
            "revision_mismatch",
            "configuration changed; read it again",
            {"revision": revision},
        )


def redact(value: Any, key: str = "") -> Any:
    """Copy of a dumped model with secrets masked (passwords, URL credentials)."""
    if isinstance(value, dict):
        return {k: redact(v, k) for k, v in value.items()}
    if isinstance(value, list):
        return [redact(v, key) for v in value]
    if key in {"password", "secret", "token"} and value:
        return "[REDACTED]"
    if isinstance(value, str):
        return redact_text(value)
    return value


def _differences(a: Any, b: Any, prefix: str = "") -> list[str]:
    if isinstance(a, dict) and isinstance(b, dict):
        out: list[str] = []
        for key in sorted(a.keys() | b.keys(), key=str):
            out += _differences(a.get(key), b.get(key), f"{prefix}.{key}" if prefix else key)
        return out
    if isinstance(a, list) and isinstance(b, list) and len(a) == len(b):
        out = []
        for index, (x, y) in enumerate(zip(a, b, strict=True)):
            out += _differences(x, y, f"{prefix}[{index}]")
        return out
    return [] if a == b else [prefix]


def _find_stream(stack: StackV2, camera_id: str, name: str) -> tuple[CameraV2, StreamSpec]:
    camera = next((c for c in stack.cameras if c.id == camera_id), None)
    if camera is None:
        raise ControlError(404, "camera_not_found", f"no camera {camera_id!r}")
    stream = next((s for s in camera.streams if s.name == name), None)
    if stream is None:
        raise ControlError(404, "stream_not_found", f"camera {camera_id!r} has no stream {name!r}")
    return camera, stream


def _camera_state(runtime: CameraRuntime, ready: set[str] | None) -> str:
    process = runtime.process
    if isinstance(process, ManagedProcess):
        if process.held:
            return "stopped"
        if process.suspended:
            return "suspended"
    if isinstance(process, SyncMember) and (process.held or process.group.held):
        return "stopped"
    if isinstance(process, LivePublisher) and not process.running:
        return process.state
    if process.running:
        if ready is None:
            return "unknown"
        return "running" if runtime.camera.path_suffix() in ready else "starting"
    if isinstance(process, SyncMember):
        return "failed"
    return "failed" if process.gave_up else "restarting"


def _redacted_spec(camera: CameraSpec) -> dict[str, Any]:
    spec = camera.model_dump(mode="json", exclude_defaults=True)
    spec["name"] = camera.name
    spec["source"] = display_source(camera.source)
    if "auth" in spec:
        spec["auth"] = redact(spec["auth"])
    return spec


def _error_dict(error: BaseException) -> dict[str, Any]:
    if isinstance(error, ControlError):
        return {"code": error.code, "message": error.message, "details": error.details}
    if isinstance(error, ApplyError):
        return {
            "code": "apply_failed",
            "message": redact_text(str(error)),
            "details": redact(error.failures),
        }
    if isinstance(error, LookupError):
        return {"code": "not_found", "message": str(error.args[0] if error.args else error)}
    return {"code": "failed", "message": redact_text(str(error))}


def _camera_entry(body: Any) -> dict[str, Any]:
    if not isinstance(body, dict):
        raise ControlError(422, "invalid_request", "send a camera object")
    try:
        camera = CameraSpec.model_validate(body)
    except ValidationError as exc:
        raise ControlError(422, "invalid_camera", format_validation_error(exc)) from exc
    entry = camera.model_dump(mode="json", exclude_defaults=True, exclude_none=True)
    return {"name": camera.name, "source": str(camera.source), **entry}


def _camera_index(stack: CameraStack, port: int, name: str) -> int:
    key: CameraKey = (port, name)
    for index, camera in enumerate(stack.cameras):
        if camera_key(stack, camera) == key:
            return index
    raise _not_found(port, name)


def _merge_patch(target: CommentedMap, patch: dict[str, Any]) -> None:
    """RFC 7396 merge patch, preserving the YAML nodes (and comments) it keeps."""
    for key, value in patch.items():
        if value is None:
            target.pop(key, None)
        elif isinstance(value, dict):
            # A non-mapping target is patched as an empty object, so nested nulls drop out.
            if not isinstance(target.get(key), CommentedMap):
                target[key] = CommentedMap()
            _merge_patch(target[key], value)
        else:
            target[key] = value


@contextlib.contextmanager
def capture_logs(controller: Controller) -> Iterator[None]:
    target = logging.getLogger("vcam")
    target.addHandler(controller.logs)
    try:
        yield
    finally:
        target.removeHandler(controller.logs)
