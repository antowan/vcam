"""Media files under configured roots, for clients that pick a source (``/api/v2/assets``).

A root is named by its ``control.media_roots`` entry as written. Paths are
relative to a root, and nothing that resolves outside it, including through a
symbolic link, is listed or probed.

A folder the system refuses to let the engine read, by its permissions or by
macOS privacy (Files and Folders), is reported as refused, not as missing.
"""

from __future__ import annotations

import os
import stat
import threading
from collections import deque
from collections.abc import Iterator
from dataclasses import asdict, dataclass, field
from datetime import UTC, datetime
from pathlib import Path, PurePosixPath
from typing import Any

from .errors import ProbeError, VcamError
from .probe import probe
from .sources import CAPTURE_SUFFIXES, VIDEO_SUFFIXES

MAX_ENTRIES = 1000  # in one listing, whatever its depth
MAX_NAMES = 50_000  # names read in the subdirectories of one listing
MAX_PATH = 1024
KINDS = {
    **dict.fromkeys(VIDEO_SUFFIXES, "video"),
    **dict.fromkeys(CAPTURE_SUFFIXES, "capture"),
}


ACCESS_DENIED = (
    "the engine is not allowed to read this file or folder: check its permissions, or on macOS "
    "allow it in System Settings, Privacy & Security, Files and Folders"
)


class AssetError(VcamError):
    """A request the API answers with ``status`` and ``code``; never names a real path."""

    def __init__(self, status: int, code: str, message: str) -> None:
        super().__init__(message)
        self.status = status
        self.code = code
        self.message = message


def _denied() -> AssetError:
    return AssetError(403, "asset_access_denied", ACCESS_DENIED)


def _mode_permits(info: os.stat_result, wanted: int) -> bool:
    """Whether the mode bits of ``info`` give the engine ``wanted`` (``os.R_OK``, ``os.X_OK``)."""
    if os.geteuid() == 0:
        return True
    if info.st_uid == os.geteuid():
        read, search = stat.S_IRUSR, stat.S_IXUSR
    elif info.st_gid == os.getegid() or info.st_gid in os.getgroups():
        read, search = stat.S_IRGRP, stat.S_IXGRP
    else:
        read, search = stat.S_IROTH, stat.S_IXOTH
    needed = (read if wanted & os.R_OK else 0) | (search if wanted & os.X_OK else 0)
    return info.st_mode & needed == needed


def _permits(path: Path, info: os.stat_result, wanted: int) -> bool:
    """Whether the permissions of ``path`` let the engine read it, without reading it.

    The mode bits of a ``stat`` already made answer most cases; ``access()``
    only settles a refusal by them, which an ACL can lift.
    """
    return _mode_permits(info, wanted) or os.access(path, wanted)


class Refusals:
    """The root folders the system refused to the engine when it last tried to read them.

    macOS answers for a protected folder only when the engine reads it, and
    asking first would show the user a question, so a refusal is known from a
    listing or a probe, and forgotten when a later one under the root works.
    """

    def __init__(self) -> None:
        self._refused: set[Path] = set()
        self._lock = threading.Lock()

    def __contains__(self, directory: Path) -> bool:
        with self._lock:
            return directory in self._refused

    def record(self, directory: Path, refused: bool) -> None:
        with self._lock:
            if refused:
                self._refused.add(directory)
            else:
                self._refused.discard(directory)


@dataclass(frozen=True)
class MediaRoot:
    name: str
    directory: Path
    refusals: Refusals = field(default_factory=Refusals, compare=False, repr=False)

    def _stat(self) -> os.stat_result | None:
        """The root's ``stat``; ``None`` when missing. Raises ``PermissionError``."""
        try:
            info = self.directory.stat()
        except PermissionError:
            raise
        except (OSError, ValueError):
            return None
        return info if stat.S_ISDIR(info.st_mode) else None

    @property
    def available(self) -> bool:
        """False when the root is missing; true when the system refuses to look it up."""
        try:
            return self._stat() is not None
        except PermissionError:
            return True

    @property
    def readable(self) -> bool:
        """False when the root is missing, or known to be refused to the engine.

        Never reads the folder: on macOS, that could ask the user a question.
        """
        try:
            info = self._stat()
        except PermissionError:
            return False
        if info is None or self.directory in self.refusals:
            return False
        return _permits(self.directory, info, os.R_OK | os.X_OK)

    def check_access(self) -> None:
        """Read the root folder itself, after a refusal under it, and remember the answer."""
        try:
            with os.scandir(self.directory):
                pass
        except PermissionError:
            self.refusals.record(self.directory, True)
        except OSError:
            pass
        else:
            self.refusals.record(self.directory, False)


def media_roots(
    names: list[str], base_dir: Path, refusals: Refusals | None = None
) -> list[MediaRoot]:
    """The roots as configured; ``refusals`` is kept between requests to report refused roots."""
    refusals = refusals if refusals is not None else Refusals()
    roots = []
    for name in names:
        directory = Path(name).expanduser()
        if not directory.is_absolute():
            directory = base_dir / directory
        roots.append(MediaRoot(name, directory, refusals))
    return roots


def _find_root(roots: list[MediaRoot], name: str) -> MediaRoot:
    root = next((r for r in roots if r.name == name), None)
    if root is None:
        raise AssetError(404, "asset_root_not_found", f"no media root {name!r}")
    return root


def _relative(path: str) -> PurePosixPath:
    if len(path) > MAX_PATH or "\0" in path or "\\" in path or path.startswith("/"):
        raise AssetError(422, "invalid_asset_path", "expected a path relative to the media root")
    if path in ("", "."):
        return PurePosixPath()
    parts = path.split("/")
    if any(part in ("", ".", "..") or part.startswith(".") for part in parts):
        raise AssetError(
            422, "invalid_asset_path", "asset paths cannot contain empty, hidden or '..' segments"
        )
    return PurePosixPath(*parts)


def _inside(root: Path, candidate: Path) -> Path | None:
    """``candidate`` with links resolved, or ``None`` when missing or outside ``root``.

    Raises ``PermissionError`` when the system refuses to look it up.
    """
    try:
        real = candidate.resolve(strict=True)
    except PermissionError:
        raise
    except (OSError, RuntimeError):
        return None
    return real if real == root or real.is_relative_to(root) else None


@dataclass(frozen=True)
class _Found:
    root: MediaRoot
    base: Path  # the root with links resolved
    relative: PurePosixPath
    path: Path  # the asset with links resolved, inside ``base``


def _refused(root: MediaRoot) -> AssetError:
    root.check_access()
    return _denied()


def _resolve(roots: list[MediaRoot], root_name: str, path: str) -> _Found:
    root = _find_root(roots, root_name)
    relative = _relative(path)
    try:
        base = root.directory.resolve(strict=True)
        found = _inside(base, root.directory / relative)
    except PermissionError:
        raise _refused(root) from None
    except (OSError, RuntimeError):
        found = None
    if found is None:
        raise AssetError(404, "asset_not_found", "no such asset under this media root")
    return _Found(root, base, relative, found)


def _source(root: MediaRoot, relative: PurePosixPath) -> str:
    return str(PurePosixPath(root.name) / relative)


def list_roots(roots: list[MediaRoot]) -> dict[str, Any]:
    for root in roots:
        if root.directory in root.refusals:
            # Refused before, so reading again asks nothing: notice access given back.
            root.check_access()
    return {
        "roots": [{"root": r.name, "available": r.available, "readable": r.readable} for r in roots]
    }


def modified_time(mtime: float) -> str:
    """A file's modification time as the API writes it: RFC 3339, UTC, to the second."""
    return datetime.fromtimestamp(mtime, UTC).isoformat(timespec="seconds").replace("+00:00", "Z")


def _is_text(name: str) -> bool:
    """False for a file name that is not valid UTF-8 (decoded with surrogate escapes)."""
    try:
        name.encode("utf-8")
    except UnicodeEncodeError:
        return False
    return True


def _entry(root: MediaRoot, child: PurePosixPath, real: Path) -> dict[str, Any] | None:
    """One listing entry: a directory or a media file; None for anything else."""
    if real.is_dir():
        return {"name": child.name, "kind": "directory", "path": str(child)}
    kind = KINDS.get(child.suffix.lower())
    if kind is None or not real.is_file():
        return None
    info = real.stat()
    return {
        "name": child.name,
        "kind": kind,
        "path": str(child),
        "size": info.st_size,
        "modified": modified_time(info.st_mtime),
        "source": _source(root, child),
    }


def _listed(directory: Path) -> list[os.DirEntry[str]]:
    """The entries of ``directory`` sorted by name. Raises ``OSError``."""
    with os.scandir(directory) as scanned:
        return sorted(scanned, key=lambda entry: entry.name)


def _items(
    found: _Found, parent: PurePosixPath, listed: list[os.DirEntry[str]]
) -> Iterator[tuple[dict[str, Any], Path, bool]]:
    """The listing entries of one directory, each with its path with links resolved
    and whether it is a symbolic link."""
    for entry in listed:
        if entry.name.startswith(".") or "\\" in entry.name or not _is_text(entry.name):
            continue  # Hidden, or a name an asset path cannot address.
        if KINDS.get(PurePosixPath(entry.name).suffix.lower()) is None:
            try:
                if not entry.is_dir():
                    continue  # Neither media nor a directory: not worth resolving.
            except OSError:
                continue
        try:
            real = _inside(found.base, Path(entry.path))
        except PermissionError:
            continue  # Listed, but cannot be looked up: nothing the user can pick.
        if real is None:
            continue
        try:
            item = _entry(found.root, parent / entry.name, real)
            link = entry.is_symlink()
        except OSError:
            continue  # Removed or made unreadable while listing.
        if item is not None:
            yield item, real, link


def list_directory(
    roots: list[MediaRoot], root_name: str, path: str = "", depth: int | None = 0
) -> dict[str, Any]:
    """One directory, and with ``depth`` the directories below it (``None``: all of them).

    The tree is walked breadth first, so a capped listing keeps the levels
    nearest the directory. A link to a directory is listed but not walked:
    the directory it names is walked where it is, and links cannot make the
    walk loop. ``MAX_NAMES`` bounds the work a deep listing does in folders
    full of other files.
    """
    found = _resolve(roots, root_name, path)
    root, relative, directory = found.root, found.relative, found.path
    if not directory.is_dir():
        raise AssetError(404, "asset_not_found", "no such directory under this media root")
    try:
        listed = _listed(directory)
    except PermissionError:
        raise _refused(root) from None
    except OSError as exc:
        raise AssetError(404, "asset_not_found", "cannot read this directory") from exc
    root.refusals.record(root.directory, False)  # Read under the root: not refused now.
    entries: list[dict[str, Any]] = []
    truncated = False
    names = 0
    read = {directory}  # Also guards against a mount that shows a folder twice.
    pending: deque[tuple[PurePosixPath, Path, int]] = deque()
    level, parent = 0, relative
    while True:
        for item, real, link in _items(found, parent, listed):
            if len(entries) == MAX_ENTRIES:
                truncated = True
                break
            entries.append(item)
            deeper = depth is None or level < depth
            if item["kind"] == "directory" and deeper and not link and real not in read:
                read.add(real)
                pending.append((PurePosixPath(item["path"]), real, level + 1))
        if truncated or not pending:
            break
        parent, below, level = pending.popleft()
        try:
            listed = _listed(below)
        except OSError:
            listed = []  # Refused or gone: listed as a directory, with nothing under it.
        names += len(listed)
        if names > MAX_NAMES:
            truncated = True
            break
    return {
        "root": root.name,
        "path": str(relative) if relative.parts else "",
        "entries": entries,
        "truncated": truncated,
    }


def _media_file(roots: list[MediaRoot], root_name: str, path: str) -> tuple[_Found, str]:
    resolved = _resolve(roots, root_name, path)
    relative, found = resolved.relative, resolved.path
    kind = KINDS.get(relative.suffix.lower()) if found.is_file() else None
    if not relative.parts or kind is None:
        raise AssetError(422, "unsupported_asset", "only media files can be probed")
    try:
        with found.open("rb"):
            pass
    except PermissionError:
        raise _refused(resolved.root) from None
    except OSError:
        pass  # Gone since: the probe or the preview reports it.
    else:
        resolved.root.refusals.record(resolved.root.directory, False)
    return resolved, kind


def media_file(roots: list[MediaRoot], root_name: str, path: str) -> tuple[Path, str]:
    """The file a root and a path name, and its kind, under the rules of a probe."""
    resolved, kind = _media_file(roots, root_name, path)
    return resolved.path, kind


def probe_asset(roots: list[MediaRoot], root_name: str, path: str, ffprobe: str) -> dict[str, Any]:
    """Describe one media file and whether it can play in a scene."""
    resolved, kind = _media_file(roots, root_name, path)
    root, relative, found = resolved.root, resolved.relative, resolved.path
    head = {"root": root.name, "path": str(relative), "source": _source(root, relative)}
    if kind == "capture":
        return {**head, "kind": kind, **probe_capture(found)}
    try:
        info = probe(found, ffprobe=ffprobe, timeout=20)
    except ProbeError:
        # Child stderr can quote the path. Never forward it to clients.
        raise AssetError(422, "probe_failed", "cannot probe this media file") from None
    media = asdict(info)
    del media["path"]
    return {**head, "kind": kind, "media": media, "scene": scene_eligibility(found)}


def probe_capture(path: Path) -> dict[str, Any]:
    """Describe a capture's tracks and whether it can replay in a scene."""
    from .replay_source import load
    from .replay_timeline import frame_interval, keyframes, scene_loop_length

    try:
        source = load(path)
    except (VcamError, OSError, ValueError):
        # Loader errors can quote the path. Never forward them to clients.
        raise AssetError(422, "probe_failed", "cannot read this capture") from None
    loop_period = scene_loop_length(source) if source.loop_period() > 0 else 0.0
    interval = frame_interval(source)
    media = {
        "duration": source.duration,
        "loop_period": loop_period,
        "frame_interval": interval,
        "packets": source.packet_count,
        "handshake": source.handshake_found,
        "tracks": [
            {
                "media": track.media_type,
                "encoding": track.media.encoding(track.payload_type),
                "clock_rate": track.clock_rate,
                "packets": len(track.packets),
            }
            for track in source.tracks
        ],
    }
    scene: dict[str, Any]
    if loop_period <= 0:
        scene = {
            "eligible": False,
            "code": "loop_too_short",
            "reason": "a scene replay needs a capture with at least two packets",
        }
    else:
        scene = {
            "eligible": True,
            "loop_period": loop_period,
            # Late readers join at a keyframe; without one, at the next loop.
            "keyframes": len(keyframes(source)),
        }
    return {"media": media, "scene": scene}


def scene_eligibility(path: Path) -> dict[str, Any] | None:
    """Admission for a camera clock or scene; ``None`` without synchronized playback."""
    from .errors import SupervisorError
    from .synchronized import SourceRejected, admit_source, media_backend

    try:
        media_backend()
    except SupervisorError:
        return None
    try:
        source = admit_source(path)
    except SourceRejected as exc:
        return {"eligible": False, "code": exc.code, "reason": exc.reason}
    return {"eligible": True, "fps": float(source.rate), "frame_count": source.frames}
