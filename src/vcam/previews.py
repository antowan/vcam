"""A picture and a short clip of anything the engine can read.

A client that cannot play RTSP or decode a file asks the engine for one JPEG
frame, or for a few seconds of H.264 in an MP4 file. FFmpeg makes both, from a
video file, from a live address, or from a capture: a capture's video track is
first rebuilt as an elementary stream (:mod:`vcam.annexb`) and fed to FFmpeg
on standard input.

Inputs, media files and ingest feeds are shown this way (capability
``input-previews``), and so is what a camera publishes (``camera-previews``):
the engine reads its own stream over loopback, a live address like any other.

Results are kept in a small cache. A file's are good for as long as the file
does not change; a live source's for :data:`LIVE_LIFETIME` seconds.
"""

from __future__ import annotations

import hashlib
import logging
import math
import subprocess
import tempfile
import threading
import time
from collections import OrderedDict
from collections.abc import Hashable
from dataclasses import dataclass, field
from pathlib import Path
from typing import Literal

from . import __version__, encoders
from .errors import ProbeError, VcamError
from .models import ENCODER_BY_CODEC, VideoCodec
from .probe import probe
from .rtsp_messages import ENGINE_USER_AGENT
from .sources import display_source, live_input_options, redact_text

logger = logging.getLogger("vcam")

Variant = Literal["thumbnail", "preview"]
SubjectKind = Literal["file", "capture", "live"]

THUMBNAIL_WIDTH = 480
PREVIEW_WIDTH = 640
PREVIEW_FPS = 15
PREVIEW_SECONDS = 6.0
PREVIEW_BITRATE = "600k"
#: Seconds FFmpeg may take for a thumbnail, and for a clip.
THUMBNAIL_TIMEOUT = 10.0
PREVIEW_TIMEOUT = 20.0
#: A file's thumbnail is taken this far into it, and its clip starts there.
FILE_OFFSET_SHARE = 0.10
FILE_OFFSET_LIMIT = 5.0
#: Seconds a request waits for a free worker before it is turned away.
SLOT_WAIT = 5.0
#: Seconds a picture or a clip of a live source is served again.
LIVE_LIFETIME = 30.0
#: Seconds a client may keep a file's picture or clip before asking again.
FILE_MAX_AGE = 60
CACHE_ENTRIES = 48
CACHE_BYTES = 24 * 1024 * 1024
MEDIA_TYPES: dict[Variant, str] = {"thumbnail": "image/jpeg", "preview": "video/mp4"}

#: What FFmpeg says, and what a client is told. FFmpeg's own words can quote
#: the address with its password, so they are never passed on.
_REASONS = (
    ("401 unauthorized", "the source refused the credentials"),
    ("403 forbidden", "the source refused the credentials"),
    ("404 not found", "the source has no such stream"),
    ("400 bad request", "the source refused the request"),
    ("connection refused", "the connection was refused"),
    ("timed out", "the source did not answer in time"),
    ("no route to host", "the address could not be reached"),
    ("network is unreachable", "the address could not be reached"),
    ("failed to resolve", "the address could not be reached"),
    ("name or service not known", "the address could not be reached"),
    ("invalid data found", "this is not a video the engine can read"),
    ("moov atom not found", "this is not a video the engine can read"),
    ("does not contain any stream", "the source has no video"),
    ("matches no streams", "the source has no video"),
)
#: What FFmpeg says when it reads the source but cannot decode its video.
_UNDECODABLE = (
    "decoder (codec",
    "no decoder for",
    "unsupported codec",
    "codec not currently supported",
)


class PreviewError(Exception):
    """A thumbnail or a clip that could not be made, as the API reports it."""

    def __init__(
        self, status: int, code: str, message: str, retry_after: int | None = None
    ) -> None:
        super().__init__(message)
        self.status, self.code, self.message = status, code, message
        self.retry_after = retry_after


@dataclass(frozen=True)
class Subject:
    """What a picture or a clip is made of: a file, a capture or a live address."""

    kind: SubjectKind
    source: Path | str
    """The file, or the address with its credentials."""
    own: bool = field(default=False, compare=False)
    """A stream this engine serves: it is told its reader is the engine, not a client."""


@dataclass(frozen=True)
class Media:
    """A response: ``body`` is None when the caller's copy is still current."""

    body: bytes | None
    media_type: str
    etag: str
    max_age: int


@dataclass(frozen=True)
class _Entry:
    body: bytes
    etag: str
    made: float


def file_offset(duration: float | None) -> float:
    """Where a file's thumbnail is taken, in seconds: 10 % in, at most 5 s."""
    if duration is None or not math.isfinite(duration) or duration <= 0:
        return 0.0
    return min(duration * FILE_OFFSET_SHARE, FILE_OFFSET_LIMIT)


def clip_encoder(ffmpeg: str) -> str:
    """The H.264 encoder a clip is made with: the software one, else a working hardware one."""
    detection = encoders.configure(ffmpeg).detection()
    software = ENCODER_BY_CODEC[VideoCodec.H264]
    hardware = [r.name for r in detection.results if r.codec is VideoCodec.H264 and r.hardware]
    for name in (software, *hardware):
        if detection.usable(name):
            return name
    raise PreviewError(
        422, "preview_unsupported", "this engine's FFmpeg has no working H.264 encoder"
    )


def _scale(width: int) -> str:
    # Never wider than `width`, never enlarged, aspect kept, both sides even.
    return f"scale='trunc(min({width},iw)/2)*2':-2"


def thumbnail_command(ffmpeg: str, reading: list[str]) -> list[str]:
    """One JPEG frame on standard output."""
    return [
        ffmpeg,
        "-hide_banner",
        "-nostdin",
        "-loglevel",
        "error",
        *reading,
        "-map",
        "0:v:0",
        "-frames:v",
        "1",
        "-vf",
        _scale(THUMBNAIL_WIDTH),
        "-q:v",
        "5",
        "-f",
        "mjpeg",
        "pipe:1",
    ]


def preview_command(ffmpeg: str, reading: list[str], encoder: str, output: Path) -> list[str]:
    """A few seconds of H.264 in an MP4 file that plays as it downloads."""
    filters = [
        "setpts=PTS-STARTPTS",
        f"fps='min({PREVIEW_FPS},source_fps)'",
        _scale(PREVIEW_WIDTH),
        "format=yuv420p",
    ]
    return [
        ffmpeg,
        "-hide_banner",
        "-nostdin",
        "-loglevel",
        "error",
        "-y",
        *reading,
        "-map",
        "0:v:0",
        "-an",
        "-t",
        f"{PREVIEW_SECONDS:g}",
        "-vf",
        ",".join(filters),
        *encoders.encoder_args(
            encoder, preset="veryfast", bitrate=PREVIEW_BITRATE, gop=PREVIEW_FPS * 2
        ),
        "-movflags",
        "+faststart",
        "-f",
        "mp4",
        str(output),
    ]


def _reason(detail: str) -> str:
    lowered = detail.lower()
    return next(
        (told for said, told in _REASONS if said in lowered), "the engine could not read the source"
    )


def _run(
    command: list[str], subject: Subject, *, timeout: float, stdin: bytes | None = None
) -> bytes:
    """Run FFmpeg and give its standard output; a failure becomes ``preview_failed``."""
    try:
        if stdin is None:
            done = subprocess.run(
                command,
                stdin=subprocess.DEVNULL,
                capture_output=True,
                timeout=timeout,
                check=False,
            )
        else:
            done = subprocess.run(
                command, input=stdin, capture_output=True, timeout=timeout, check=False
            )
    except subprocess.TimeoutExpired:
        raise PreviewError(502, "preview_failed", "the source did not answer in time") from None
    except OSError:
        raise PreviewError(502, "preview_failed", "FFmpeg could not be run") from None
    if done.returncode != 0:
        detail = done.stderr.decode("utf-8", errors="replace").strip()
        shown = redact_text(detail.replace(str(subject.source), display_source(subject.source)))
        logger.debug("no preview of %s: %s", display_source(subject.source), shown[-500:])
        if any(said in detail.lower() for said in _UNDECODABLE):
            raise PreviewError(
                422, "preview_unsupported", "the engine's FFmpeg cannot decode this video"
            )
        raise PreviewError(502, "preview_failed", _reason(detail))
    return bytes(done.stdout)


def _reading(subject: Subject, ffprobe: str, variant: Variant) -> tuple[list[str], bytes | None]:
    """FFmpeg's input options for ``subject``, and what to feed it on standard input."""
    source = subject.source
    if subject.kind == "live":
        agent = ["-user_agent", ENGINE_USER_AGENT] if subject.own else []
        return [*live_input_options(source), *agent, "-i", str(source)], None
    path = Path(source)
    if not path.is_file():
        raise PreviewError(502, "preview_failed", "the file is not there")
    if subject.kind == "capture":
        return _capture(path, variant)
    try:
        duration = probe(path, ffprobe=ffprobe, timeout=THUMBNAIL_TIMEOUT).duration
    except ProbeError:
        duration = None
    offset = file_offset(duration)
    return [*(["-ss", f"{offset:.3f}"] if offset else []), "-i", str(path)], None


def _capture(path: Path, variant: Variant) -> tuple[list[str], bytes]:
    # Imported on first use, as every reader of captures is.
    from . import annexb
    from .replay_source import load

    try:
        source = load(path)
    except (VcamError, OSError, ValueError):
        # Loader errors can quote the path. Never forward them to clients.
        raise PreviewError(502, "preview_failed", "this capture could not be read") from None
    # A second past the clip, so that its last frames are complete.
    seconds = PREVIEW_SECONDS + 1 if variant == "preview" else 1.0
    try:
        stream = annexb.rebuild(source, start=file_offset(source.duration), seconds=seconds)
    except annexb.AnnexBError as exc:
        raise PreviewError(422, "preview_unsupported", str(exc)) from None
    return ["-f", stream.format, "-framerate", f"{stream.fps:.3f}", "-i", "pipe:0"], stream.data


def _thumbnail(ffmpeg: str, reading: list[str], subject: Subject, stdin: bytes | None) -> bytes:
    def frame(options: list[str]) -> bytes:
        command = thumbnail_command(ffmpeg, options)
        return _run(command, subject, timeout=THUMBNAIL_TIMEOUT, stdin=stdin)

    if "-ss" not in reading:
        return frame(reading)
    try:
        body = frame(reading)
    except PreviewError:
        body = b""
    # Nothing decodes that far in: take the first frame.
    return body or frame(reading[reading.index("-i") :])


def make(variant: Variant, subject: Subject, ffmpeg: str, ffprobe: str) -> bytes:
    """Make the thumbnail or the clip of ``subject`` now."""
    # Before the source is opened: a missing encoder is told without reading it.
    encoder = clip_encoder(ffmpeg) if variant == "preview" else ""
    reading, stdin = _reading(subject, ffprobe, variant)
    if variant == "thumbnail":
        body = _thumbnail(ffmpeg, reading, subject, stdin)
    else:
        with tempfile.TemporaryDirectory(prefix="vcam-preview-") as directory:
            output = Path(directory) / "clip.mp4"
            command = preview_command(ffmpeg, reading, encoder, output)
            _run(command, subject, timeout=PREVIEW_TIMEOUT, stdin=stdin)
            body = output.read_bytes() if output.is_file() else b""
    if not body:
        raise PreviewError(502, "preview_failed", "the source gave no picture")
    return body


def _matches(known: str | None, etag: str) -> bool:
    """Whether an ``If-None-Match`` header names ``etag``."""
    if known is None:
        return False
    tags = [tag.strip().removeprefix("W/") for tag in known.split(",")]
    return "*" in tags or etag in tags


class Previews:
    """Makes thumbnails and clips, a few at a time, and keeps the recent ones."""

    def __init__(
        self,
        slots: threading.BoundedSemaphore,
        *,
        entries: int = CACHE_ENTRIES,
        size: int = CACHE_BYTES,
    ) -> None:
        self.slots = slots
        self.entries, self.size = entries, size
        self._lock = threading.Lock()
        self._cache: OrderedDict[Hashable, _Entry] = OrderedDict()

    def fetch(
        self,
        variant: Variant,
        subject: Subject,
        *,
        ffmpeg: str,
        ffprobe: str,
        refresh: bool = False,
        known: str | None = None,
    ) -> Media:
        """The thumbnail or the clip of ``subject``, from the cache when it has it.

        ``known`` is the caller's ``If-None-Match``: when it names the current
        result, the answer has no body. ``refresh`` makes the result again.
        """
        key, file_tag = self._identity(variant, subject)
        if not refresh:
            if file_tag is not None and _matches(known, file_tag):
                # A file's tag is its path, size and time: nothing to decode.
                return Media(None, MEDIA_TYPES[variant], file_tag, FILE_MAX_AGE)
            found = self._cached(key, file_tag)
            if found is not None:
                return self._media(variant, found, file_tag, known)
        if not self.slots.acquire(timeout=SLOT_WAIT):
            raise PreviewError(
                429,
                "diagnostics_busy",
                "all probe workers are busy",
                retry_after=max(1, math.ceil(SLOT_WAIT)),
            )
        try:
            # Another request may have made it while this one waited.
            found = None if refresh else self._cached(key, file_tag)
            if found is None:
                body = make(variant, subject, ffmpeg, ffprobe)
                tag = file_tag or f'"{hashlib.sha256(body).hexdigest()[:32]}"'
                found = _Entry(body, tag, time.monotonic())
                self._store(key, found)
        finally:
            self.slots.release()
        return self._media(variant, found, file_tag, None if refresh else known)

    @staticmethod
    def _identity(variant: Variant, subject: Subject) -> tuple[Hashable, str | None]:
        """The cache key, and for a file the tag that names its current content."""
        if subject.kind == "live":
            return (variant, "live", str(subject.source)), None
        try:
            info = Path(subject.source).stat()
        except OSError:
            raise PreviewError(502, "preview_failed", "the file is not there") from None
        key = (variant, str(subject.source), info.st_size, info.st_mtime_ns)
        # The engine's version too: another version may make another picture.
        named = repr((__version__, *key)).encode()
        return key, f'"{hashlib.sha256(named).hexdigest()[:32]}"'

    def _cached(self, key: Hashable, file_tag: str | None) -> _Entry | None:
        with self._lock:
            found = self._cache.get(key)
            if found is None:
                return None
            if file_tag is None and time.monotonic() - found.made >= LIVE_LIFETIME:
                del self._cache[key]
                return None
            self._cache.move_to_end(key)
            return found

    def _store(self, key: Hashable, entry: _Entry) -> None:
        with self._lock:
            self._cache[key] = entry
            self._cache.move_to_end(key)
            # The entry just made is always kept, whatever its size.
            while len(self._cache) > 1 and (
                len(self._cache) > self.entries
                or sum(len(item.body) for item in self._cache.values()) > self.size
            ):
                self._cache.popitem(last=False)

    @staticmethod
    def _media(variant: Variant, entry: _Entry, file_tag: str | None, known: str | None) -> Media:
        if file_tag is not None:
            max_age = FILE_MAX_AGE
        else:
            max_age = max(1, math.ceil(LIVE_LIFETIME - (time.monotonic() - entry.made)))
        body = None if _matches(known, entry.etag) else entry.body
        return Media(body, MEDIA_TYPES[variant], entry.etag, max_age)
