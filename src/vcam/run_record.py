"""What is kept of a run, on disk, until it is deleted.

A run has a folder of its own: ``run.json``, replaced as the run goes on, and
``samples.jsonl.gz``, to which the measures are added as they are taken. Both can
be read after an engine that was killed.
"""

from __future__ import annotations

import fcntl
import gzip
import json
import logging
import os
import re
import shutil
import tempfile
import threading
import time
import zlib
from collections.abc import Callable, Iterator
from pathlib import Path
from typing import Any

from .errors import VcamError

logger = logging.getLogger("vcam")

FORMAT = 1
#: How often what is new goes to the disk: what a killed engine loses.
SAVE_SECONDS = 5.0
#: How often there is something to write; a sample comes every second.
POLL_SECONDS = 0.25
#: The samples that wait for a slow disk, in memory: ten minutes.
MAX_WAITING = 600
#: How long the record of a run that is over waits for what was done by hand.
SETTLE_SECONDS = 60.0
UNSETTLED = frozenset({"queued", "running"})

_ID = re.compile(r"[0-9a-f]{32}")
_DOCUMENT, _SAMPLES = "run.json", "samples.jsonl.gz"

Document = dict[str, Any]


class RunRecordError(VcamError):
    """A run's record cannot be written or read."""


class RunStore:
    """The records of one engine, a folder each. Any thread may use it."""

    def __init__(self, root: Path) -> None:
        self.root = root
        self._lock = threading.Lock()
        self._read: dict[str, tuple[int, Document]] = {}
        """What was read of each document, and when it was written."""

    def create(self, run_id: str, document: Document) -> None:
        try:
            self.root.mkdir(mode=0o700, parents=True, exist_ok=True)
            self._folder(run_id).mkdir(mode=0o700)
            self.save(run_id, document)
        except OSError as exc:
            raise RunRecordError(f"cannot write the record of the run: {exc.strerror}") from exc

    def save(self, run_id: str, document: Document) -> None:
        """Replace the document as a whole; raises ``OSError``."""
        folder = self._folder(run_id)
        fd, temporary = tempfile.mkstemp(dir=folder, prefix=".run.")  # owner-only
        try:
            with os.fdopen(fd, "w", encoding="utf-8") as stream:
                json.dump(document, stream, separators=(",", ":"))
                stream.flush()
                os.fsync(stream.fileno())
            os.replace(temporary, folder / _DOCUMENT)
        except BaseException:
            Path(temporary).unlink(missing_ok=True)
            raise

    def load(self, run_id: str) -> Document | None:
        """The document of a run; None when there is none that can be read."""
        if not _ID.fullmatch(run_id):
            return None
        path = self._folder(run_id) / _DOCUMENT
        try:
            # Asked first: a run that ends meanwhile is then read complete.
            played = self._held(run_id)
            written = path.stat().st_mtime_ns
            with self._lock:
                known = self._read.get(run_id)
            if known is None or known[0] != written:
                document = json.loads(path.read_text(encoding="utf-8"))
                if not isinstance(document, dict) or document.get("format") != FORMAT:
                    return None
                known = (written, document)
                with self._lock:
                    self._read[run_id] = known
        except FileNotFoundError:
            return None
        except (OSError, ValueError) as exc:
            logger.warning("cannot read the record of run %s: %s", run_id, exc)
            return None
        return known[1] if played else _closed(known[1], written / 1e9)

    def hold(self, run_id: str) -> int:
        """Tell the other engines that this run is played, until what is returned is closed."""
        held = os.open(self._folder(run_id), os.O_RDONLY)
        fcntl.flock(held, fcntl.LOCK_EX)
        return held

    def _held(self, run_id: str) -> bool:
        """Whether an engine plays this run; two can share an inline stack."""
        probe = os.open(self._folder(run_id), os.O_RDONLY)
        try:
            fcntl.flock(probe, fcntl.LOCK_SH | fcntl.LOCK_NB)
        except BlockingIOError:
            return True
        finally:
            os.close(probe)
        return False

    def exists(self, run_id: str) -> bool:
        return self._folder(run_id).is_dir()

    def ids(self) -> list[str]:
        try:
            return [path.name for path in self.root.iterdir() if _ID.fullmatch(path.name)]
        except OSError:
            return []

    def delete(self, run_id: str) -> None:
        try:
            shutil.rmtree(self._folder(run_id))
        except OSError as exc:
            raise RunRecordError(f"cannot delete the run: {exc.strerror}") from exc
        with self._lock:
            self._read.pop(run_id, None)

    def open_samples(self, run_id: str) -> gzip.GzipFile:
        return gzip.open(self._folder(run_id) / _SAMPLES, "ab", compresslevel=6)

    def samples(self, run_id: str) -> Iterator[bytes]:
        """The samples written so far, a line of JSON each."""
        try:
            with gzip.open(self._folder(run_id) / _SAMPLES, "rb") as stream:
                for line in stream:
                    if line.endswith(b"\n"):
                        yield line
        except (FileNotFoundError, EOFError):
            return  # The end is missing while the run goes on, and after a killed engine.
        except (OSError, zlib.error) as exc:
            logger.warning("cannot read the samples of run %s: %s", run_id, exc)

    def _folder(self, run_id: str) -> Path:
        return self.root / run_id


def _closed(document: Document, written: float) -> Document:
    """``document`` of a run that no engine plays any more."""
    run = document["run"]
    if run["finished_at"] is not None:
        return document
    # The engine was killed: the last it wrote is the last that is known.
    return {**document, "run": {**run, "status": "interrupted", "finished_at": written}}


class RunRecorder:
    """Writes the record of one run while it is played, on a thread of its own.

    ``run`` gives the run as it is now. The disk never holds up a step.
    """

    def __init__(
        self, store: RunStore, run_id: str, run: Callable[[], Document], about: Document
    ) -> None:
        self._store, self._id, self._run, self._about = store, run_id, run, about
        self._actions: list[Callable[[], Document]] = []
        self._notes: list[Document] = []
        self._samples: list[list[Document]] = []
        """Those that are not on the disk yet."""
        self._error: str | None = None
        self._lock = threading.Lock()
        self._discarded = threading.Event()
        self.closed = False
        """Whether the record is complete on the disk, for good."""
        store.create(run_id, self.document())
        self._held = store.hold(run_id)
        self._thread = threading.Thread(target=self._write, name="vcam-run-record", daemon=True)

    def start(self) -> None:
        self._thread.start()

    def wait(self, timeout: float) -> None:
        """Wait for the record to be complete, ``timeout`` seconds at most."""
        self._thread.join(timeout)

    def discard(self) -> None:
        """Write nothing more: the run is being deleted."""
        self._discarded.set()
        self._thread.join()

    def document(self) -> Document:
        run = self._run()
        with self._lock:
            return {
                "format": FORMAT,
                **self._about,
                "run": run,
                "actions": [action() for action in self._actions],
                "notes": list(self._notes),
                "record_error": self._error,
            }

    def add_action(self, action: Callable[[], Document]) -> None:
        """Keep something done by hand; ``action`` says how it went, now or later."""
        with self._lock:
            self._actions.append(action)

    def add_samples(self, rows: list[Document]) -> None:
        """Keep a sample of every stream; it never waits for the disk."""
        with self._lock:
            full = len(self._samples) >= MAX_WAITING
            if not full:
                self._samples.append(rows)
        if full:
            self._failed("the disk is too slow for the measures")

    def add_note(self, note: Document) -> bool:
        """Keep ``note``; False once the record is on the disk for good."""
        with self._lock:
            if self.closed:
                return False
            self._notes.append(note)
            return True

    # -- the thread -----------------------------------------------------------

    def _write(self) -> None:
        try:
            self._write_samples()
            self._save()
            # What was done by hand can take longer than the run, such as an engine stop.
            deadline = time.monotonic() + SETTLE_SECONDS
            while self._unsettled() and time.monotonic() < deadline and not self._pause():
                pass
            while not self._save(last=True) and not self._discarded.wait(SAVE_SECONDS):
                pass
        except Exception as exc:  # it is then served from memory, with the reason
            logger.exception("run %s: the record failed", self._id)
            self._failed(str(exc) or type(exc).__name__)
        finally:
            os.close(self._held)

    def _pause(self) -> bool:
        """Wait a moment; whether the run was deleted meanwhile."""
        return self._discarded.wait(POLL_SECONDS)

    def _unsettled(self) -> bool:
        return any(action["status"] in UNSETTLED for action in self.document()["actions"])

    def _write_samples(self) -> None:
        """Add each new sample until the run is over."""
        saved = time.monotonic()
        stream: gzip.GzipFile | None = None
        try:
            stream = self._store.open_samples(self._id)
        except OSError as exc:
            self._failed(_reason(exc))
        over = False
        while not over and not self._pause():
            over = self._run()["finished_at"] is not None
            due = time.monotonic() - saved >= SAVE_SECONDS
            with self._lock:
                taken, self._samples = self._samples, []
            try:
                if stream is not None:
                    rows = (row for sample in taken for row in sample)
                    lines = (json.dumps(row, separators=(",", ":")) + "\n" for row in rows)
                    stream.write("".join(lines).encode())
                    if due:
                        stream.flush()
            except (OSError, ValueError) as exc:
                self._failed(_reason(exc))
                _close(stream)
                stream = None
            if due:
                self._save()
                saved = time.monotonic()
        if (failure := _close(stream)) is not None:
            self._failed(_reason(failure))

    def _save(self, *, last: bool = False) -> bool:
        while True:
            document = self.document()
            try:
                self._store.save(self._id, document)
            except OSError as exc:
                if not self._store.exists(self._id):
                    self.closed = last  # Removed by hand: there is nothing to complete.
                    return last
                self._failed(_reason(exc))
                return False
            with self._lock:
                # A note can come while the last save is written: save it too.
                if not last or len(document["notes"]) == len(self._notes):
                    self.closed = last
                    return True

    def _failed(self, reason: str) -> None:
        with self._lock:
            known, self._error = self._error, self._error or reason
        if known is None:
            logger.error("the record of run %s is not complete: %s", self._id, reason)


def _reason(exc: Exception) -> str:
    return getattr(exc, "strerror", None) or str(exc) or type(exc).__name__


def _close(stream: gzip.GzipFile | None) -> OSError | None:
    """Close ``stream``; what failed as its end was written."""
    try:
        if stream is not None:
            stream.close()
    except OSError as exc:
        return exc
    return None


__all__ = ["RunRecordError", "RunRecorder", "RunStore"]
