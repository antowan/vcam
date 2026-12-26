"""Cameras attached to the engine's host (capability ``device-cameras``).

ffmpeg opens a device with its platform input: ``avfoundation`` on macOS,
``v4l2`` on Linux. A backend lists the host's cameras, probes the formats
one offers, and builds ffmpeg's input options for it; none of that turns a
camera on. ``VCAM_DEVICE_BACKEND=test`` swaps in a backend that serves one
device read from ffmpeg's ``testsrc2``, so the whole path runs without a
camera.

A sensor names a device as ``device://<id>``. The ID is resolved to the
host's current index or path each time the sensor starts, so replugging a
camera does not break the configuration. See ``docs/device-cameras.md``.
"""

from __future__ import annotations

import fcntl
import os
import re
import struct
import subprocess
import sys
import threading
import time
from collections.abc import Callable, Sequence
from dataclasses import dataclass, field, replace
from pathlib import Path
from typing import Any, Protocol

from .encoders import default_bitrate
from .models import SensorFormat, VideoSettings
from .sources import DEVICE_SCHEME, device_id

#: Selects the test backend when set to ``test``.
BACKEND_ENV = "VCAM_DEVICE_BACKEND"
#: ``device://default`` is the first camera the host lists.
DEFAULT_ID = "default"
#: Seconds a listing or a probe may take; ffmpeg is killed after it.
COMMAND_TIMEOUT = 10.0
#: How long a listing is kept, so views and plans do not run ffmpeg each time.
LIST_TTL = 2.0
#: Without a format, the largest the device offers up to this size...
DEFAULT_MAX_SIZE = (1920, 1080)
#: ...at the rate closest to this one.
DEFAULT_FPS = 30.0
#: A stream's default keyframe interval, in seconds.
DEFAULT_GOP_SECONDS = 2

Runner = Callable[..., Any]


class DeviceError(Exception):
    """A device that cannot be resolved; ``code`` is the API's error code."""

    def __init__(self, code: str, message: str) -> None:
        super().__init__(message)
        self.code = code
        self.message = message


@dataclass(frozen=True)
class Device:
    """A camera of the host, as one listing found it."""

    id: str
    name: str
    locator: str
    """What ffmpeg opens: an avfoundation index, a v4l2 node, a test pattern."""

    @property
    def source(self) -> str:
        return f"{DEVICE_SCHEME}{self.id}"

    @property
    def slug(self) -> str:
        return slug(self.name)


@dataclass(frozen=True)
class DeviceFormat:
    """One size a device offers, with its frame rates and pixel formats when known."""

    width: int
    height: int
    min_fps: float | None = None
    max_fps: float | None = None
    pixel_formats: tuple[str, ...] = ()

    @property
    def resolution(self) -> str:
        return f"{self.width}x{self.height}"

    def allows(self, fps: float) -> bool:
        low = self.min_fps if self.min_fps is not None else 0.0
        high = self.max_fps if self.max_fps is not None else float("inf")
        return low - 1e-3 <= fps <= high + 1e-3

    def to_dict(self) -> dict[str, Any]:
        return {
            "resolution": self.resolution,
            "min_fps": self.min_fps,
            "max_fps": self.max_fps,
            "pixel_formats": list(self.pixel_formats) or None,
        }


def unique_ids(found: Sequence[Device]) -> list[Device]:
    """The same devices, a repeated ID numbered from its second use: ``usb-camera-2``.

    Two identical cameras without a unique ID share a slug; numbering them in
    listing order keeps each one addressable.
    """
    seen: dict[str, int] = {}
    unique: list[Device] = []
    for device in found:
        count = seen[device.id] = seen.get(device.id, 0) + 1
        unique.append(device if count == 1 else replace(device, id=f"{device.id}-{count}"))
    return unique


def slug(name: str) -> str:
    """``MacBook Pro Camera`` -> ``macbook-pro-camera``."""
    return re.sub(r"[^a-z0-9]+", "-", name.lower()).strip("-") or "camera"


class Backend(Protocol):
    """Lists, probes and opens the cameras of one platform."""

    name: str

    def list_devices(self) -> list[Device]: ...

    def probe(self, device: Device) -> list[DeviceFormat]: ...

    def input_args(self, device: Device, fmt: SensorFormat) -> list[str]: ...


def _output(run: Runner, argv: list[str]) -> str:
    """What ffmpeg printed, stdout and stderr together; killed after the timeout.

    ``subprocess.run`` kills with ``SIGKILL`` on timeout, which a device
    ffmpeg waiting for camera access needs: it ignores ``SIGTERM``.
    """
    try:
        result = run(
            argv,
            capture_output=True,
            text=True,
            timeout=COMMAND_TIMEOUT,
            check=False,
            stdin=subprocess.DEVNULL,
        )
    except subprocess.TimeoutExpired as exc:
        partial = exc.stderr or exc.output or ""
        return partial.decode(errors="replace") if isinstance(partial, bytes) else partial
    except OSError:
        return ""
    return f"{result.stdout or ''}{result.stderr or ''}"


# ---------------------------------------------------------------------------
# macOS
# ---------------------------------------------------------------------------

_AVF_SECTION = re.compile(r"AVFoundation (video|audio) devices:")
_AVF_DEVICE = re.compile(r"\]\s\[(\d+)\]\s(.+?)(?:\s+\[uid:([^\]]+)\])?\s*$")
_AVF_MODE = re.compile(r"(\d+)x(\d+)@\[([\d.]+)\s+([\d.]+)\]fps")
#: avfoundation lists screens next to cameras; they need another permission.
_AVF_SCREEN = re.compile(r"^Capture screen \d+$")


def parse_avfoundation_devices(text: str) -> list[Device]:
    """The cameras of ``-list_devices true``; screens and audio devices are dropped."""
    devices: list[Device] = []
    section = None
    for line in text.splitlines():
        heading = _AVF_SECTION.search(line)
        if heading:
            section = heading.group(1)
            continue
        match = _AVF_DEVICE.search(line)
        if section != "video" or match is None:
            continue
        index, name, uid = match.groups()
        if _AVF_SCREEN.match(name):
            continue
        devices.append(Device(id=_listed_id(uid, name), name=name, locator=index))
    return devices


def parse_avfoundation_modes(text: str) -> list[DeviceFormat]:
    """The modes avfoundation prints when an open asks for an unsupported size."""
    formats: list[DeviceFormat] = []
    for match in _AVF_MODE.finditer(text):
        width, height, low, high = match.groups()
        found = DeviceFormat(int(width), int(height), float(low), float(high))
        if found not in formats:
            formats.append(found)
    return formats


def _listed_id(unique: str | None, name: str) -> str:
    """The device's unique ID when it is a valid ID, else a slug of its name."""
    if unique:
        try:
            return device_id(f"{DEVICE_SCHEME}{unique}")
        except ValueError:
            pass
    return slug(name)


@dataclass
class AVFoundation:
    ffmpeg: str = "ffmpeg"
    run: Runner = subprocess.run
    name: str = "avfoundation"

    def list_devices(self) -> list[Device]:
        argv = [self.ffmpeg, "-hide_banner", "-nostdin", "-f", "avfoundation"]
        return parse_avfoundation_devices(
            _output(self.run, [*argv, "-list_devices", "true", "-i", ""])
        )

    def probe(self, device: Device) -> list[DeviceFormat]:
        # An unsupported size makes ffmpeg print the modes and exit, without
        # camera access and without turning the camera on.
        argv = [self.ffmpeg, "-hide_banner", "-nostdin", "-f", "avfoundation"]
        argv += ["-video_size", "1x1", "-i", f"{device.locator}:none"]
        return parse_avfoundation_modes(_output(self.run, argv))

    def input_args(self, device: Device, fmt: SensorFormat) -> list[str]:
        args = ["-f", "avfoundation"]
        # Without a rate avfoundation asks for 29.97, which most cameras refuse.
        args += ["-framerate", _number(fmt.fps or DEFAULT_FPS)]
        if fmt.resolution:
            args += ["-video_size", fmt.resolution]
        if fmt.pixel_format:
            args += ["-pixel_format", fmt.pixel_format]
        return [*args, "-i", f"{device.locator}:none"]


# ---------------------------------------------------------------------------
# Linux
# ---------------------------------------------------------------------------

#: ``VIDIOC_QUERYCAP``: ``_IOR('V', 0, struct v4l2_capability)``, 104 bytes.
_VIDIOC_QUERYCAP = 0x80685600
_CAP_VIDEO_CAPTURE = 0x00000001
_CAP_VIDEO_CAPTURE_MPLANE = 0x00001000
_CAP_DEVICE_CAPS = 0x80000000
_V4L2_FORMAT = re.compile(r"(?:Raw|Compressed)\s*:\s*(\S+)\s*:\s*[^:]*:\s*(.*)$")
_SIZE = re.compile(r"(\d+)x(\d+)")


def can_capture(node: Path) -> bool | None:
    """Whether a v4l2 node captures video; None when it cannot be asked.

    A UVC camera also exposes a metadata node, which captures no video.
    Asking opens the node but does not start a stream.
    """
    try:
        fd = os.open(node, os.O_RDONLY | os.O_NONBLOCK)
    except OSError:
        return None
    try:
        buffer = bytearray(104)
        fcntl.ioctl(fd, _VIDIOC_QUERYCAP, buffer)
    except OSError:
        return None
    finally:
        os.close(fd)
    capabilities, device_caps = struct.unpack_from("<II", buffer, 84)
    caps = device_caps if capabilities & _CAP_DEVICE_CAPS else capabilities
    return bool(caps & (_CAP_VIDEO_CAPTURE | _CAP_VIDEO_CAPTURE_MPLANE))


def parse_v4l2_formats(text: str) -> list[DeviceFormat]:
    """The sizes of ``-list_formats all``, each with the pixel formats offering it."""
    by_size: dict[tuple[int, int], list[str]] = {}
    for line in text.splitlines():
        match = _V4L2_FORMAT.search(line)
        if match is None:
            continue
        pixel_format, sizes = match.groups()
        for width, height in _SIZE.findall(sizes):
            found = by_size.setdefault((int(width), int(height)), [])
            if pixel_format not in found:
                found.append(pixel_format)
    return [DeviceFormat(w, h, pixel_formats=tuple(p)) for (w, h), p in by_size.items()]


@dataclass
class V4L2:
    ffmpeg: str = "ffmpeg"
    run: Runner = subprocess.run
    sysfs: Path = Path("/sys/class/video4linux")
    by_id: Path = Path("/dev/v4l/by-id")
    dev: Path = Path("/dev")
    capture: Callable[[Path], bool | None] = can_capture
    name: str = "v4l2"

    def list_devices(self) -> list[Device]:
        try:
            nodes = sorted(self.sysfs.glob("video*"), key=lambda p: _node_number(p.name))
        except OSError:
            return []
        stable = self._stable_names()
        devices: list[Device] = []
        for entry in nodes:
            node = self.dev / entry.name
            captures = self.capture(node)
            if captures is None:
                # Not readable here: the first node of a camera is its capture node.
                captures = _read(entry / "index") in {None, "0"}
            if not captures:
                continue
            name = _read(entry / "name") or entry.name
            devices.append(
                Device(id=stable.get(entry.name) or slug(name), name=name, locator=str(node))
            )
        return devices

    def _stable_names(self) -> dict[str, str]:
        """``videoN`` -> its ``/dev/v4l/by-id`` name, which survives replugging."""
        names: dict[str, str] = {}
        try:
            links = sorted(self.by_id.iterdir())
        except OSError:
            return names
        for link in links:
            try:
                target = link.resolve().name
                names.setdefault(target, device_id(f"{DEVICE_SCHEME}{link.name}"))
            except (OSError, ValueError):
                continue
        return names

    def probe(self, device: Device) -> list[DeviceFormat]:
        argv = [self.ffmpeg, "-hide_banner", "-nostdin", "-f", "v4l2"]
        argv += ["-list_formats", "all", "-i", device.locator]
        return parse_v4l2_formats(_output(self.run, argv))

    def input_args(self, device: Device, fmt: SensorFormat) -> list[str]:
        args = ["-f", "v4l2"]
        if fmt.fps:
            args += ["-framerate", _number(fmt.fps)]
        if fmt.resolution:
            args += ["-video_size", fmt.resolution]
        if fmt.pixel_format:
            args += ["-input_format", fmt.pixel_format]
        return [*args, "-i", device.locator]


def _node_number(name: str) -> int:
    digits = name.removeprefix("video")
    return int(digits) if digits.isdigit() else sys.maxsize


def _read(path: Path) -> str | None:
    try:
        return path.read_text(encoding="utf-8", errors="replace").strip()
    except OSError:
        return None


# ---------------------------------------------------------------------------
# Test backend
# ---------------------------------------------------------------------------

TEST_DEVICE = Device(id="test-pattern", name="Test pattern", locator="testsrc2")
TEST_FORMATS = (
    DeviceFormat(640, 480, 1.0, 30.0, ("yuv420p",)),
    DeviceFormat(1280, 720, 1.0, 30.0, ("yuv420p",)),
    DeviceFormat(1920, 1080, 1.0, 30.0, ("yuv420p",)),
)


@dataclass
class PatternBackend:
    """One device, ``test-pattern``: raw frames from ``testsrc2``, paced in real time."""

    name: str = "test"

    def list_devices(self) -> list[Device]:
        return [TEST_DEVICE]

    def probe(self, device: Device) -> list[DeviceFormat]:
        return list(TEST_FORMATS)

    def input_args(self, device: Device, fmt: SensorFormat) -> list[str]:
        size = fmt.resolution or TEST_FORMATS[1].resolution
        rate = _number(fmt.fps or DEFAULT_FPS)
        return ["-re", "-f", "lavfi", "-i", f"{device.locator}=size={size}:rate={rate}"]


def backend_for(ffmpeg: str, platform: str = sys.platform) -> Backend | None:
    """The backend of the host, or the test backend; None on other platforms."""
    if os.environ.get(BACKEND_ENV) == "test":
        return PatternBackend()
    if platform == "darwin":
        return AVFoundation(ffmpeg)
    if platform.startswith("linux"):
        return V4L2(ffmpeg)
    return None


#: The ffmpeg input each backend needs, as ``ffmpeg -devices`` names it.
_DEVICE_INPUTS = {"avfoundation": "avfoundation", "v4l2": "video4linux2"}


def has_input(ffmpeg: str, backend: Backend, run: Runner = subprocess.run) -> bool:
    """Whether ``ffmpeg`` has the input ``backend`` opens devices with."""
    wanted = _DEVICE_INPUTS.get(backend.name)
    if wanted is None:
        return True
    listing = _output(run, [ffmpeg, "-hide_banner", "-nostdin", "-devices"])
    return any(
        len(parts) > 1 and "D" in parts[0] and wanted in parts[1].split(",")
        for parts in (line.split() for line in listing.splitlines())
    )


# ---------------------------------------------------------------------------
# Formats and stream defaults
# ---------------------------------------------------------------------------


def choose_format(formats: Sequence[DeviceFormat], wanted: SensorFormat | None) -> SensorFormat:
    """The format a sensor opens its device with, every field the engine can fill filled.

    Without a resolution, the largest the device offers up to 1920x1080;
    without a rate, the one closest to 30 fps that the size allows. With no
    known formats the request is passed on as it is.
    """
    wanted = wanted or SensorFormat()
    if not formats:
        return wanted
    size = wanted.size()
    candidates = [f for f in formats if size is None or (f.width, f.height) == size]
    # Only sizes that offer the rate and the pixel format asked for, when known.
    if wanted.fps is not None:
        candidates = [f for f in candidates if f.allows(wanted.fps)] or candidates
    if wanted.pixel_format is not None:
        candidates = [
            f for f in candidates if not f.pixel_formats or wanted.pixel_format in f.pixel_formats
        ] or candidates
    if not candidates:
        return wanted
    if size is None:
        fitting = [f for f in candidates if _fits(f)] or candidates
        best = max(fitting, key=lambda f: (f.width * f.height, f.max_fps or 0))
    else:
        best = candidates[0]
    fps = wanted.fps
    if fps is None and best.max_fps is not None:
        fps = min(max(DEFAULT_FPS, best.min_fps or 0.0), best.max_fps)
    return SensorFormat(resolution=best.resolution, fps=fps, pixel_format=wanted.pixel_format)


def _fits(fmt: DeviceFormat) -> bool:
    return fmt.width <= DEFAULT_MAX_SIZE[0] and fmt.height <= DEFAULT_MAX_SIZE[1]


def format_problem(formats: Sequence[DeviceFormat], wanted: SensorFormat | None) -> str | None:
    """Why the device does not offer ``wanted``; None when it does or nothing is known."""
    if wanted is None or not formats:
        return None
    size = wanted.size()
    sizes = [f for f in formats if size is None or (f.width, f.height) == size]
    if not sizes:
        offered = ", ".join(dict.fromkeys(f.resolution for f in formats))
        return f"the device offers no {wanted.resolution} format (it offers {offered})"
    if wanted.fps is not None and not any(f.allows(wanted.fps) for f in sizes):
        return f"the device offers no {_number(wanted.fps)} fps at that size"
    if wanted.pixel_format is not None:
        known = [f for f in sizes if f.pixel_formats]
        if known and not any(wanted.pixel_format in f.pixel_formats for f in known):
            return f"the device offers no pixel format {wanted.pixel_format} at that size"
    return None


def stream_video(video: VideoSettings, fmt: SensorFormat) -> VideoSettings:
    """A device stream's settings, with the defaults its sensor's format gives.

    A stream is encoded at the sensor's format unless it sets its own size or
    rate, with a keyframe every 2 s and a bitrate that follows its height.
    """
    update: dict[str, Any] = {}
    size = video.scale_size() or fmt.size()
    fps = video.fps or fmt.fps
    if video.bitrate is None and size is not None:
        update["bitrate"] = default_bitrate(size[1])
    if video.gop is None and fps:
        update["gop"] = max(1, round(fps * DEFAULT_GOP_SECONDS))
    return video.model_copy(update=update) if update else video


def _number(value: float) -> str:
    return str(int(value)) if float(value).is_integer() else f"{value:g}"


# ---------------------------------------------------------------------------
# The host's devices
# ---------------------------------------------------------------------------


@dataclass
class Opened:
    """What a sensor's ffmpeg opens: the device, its format, ffmpeg's input options."""

    device: Device
    format: SensorFormat
    input_args: list[str]


@dataclass
class Devices:
    """The host's cameras through one backend: listings kept briefly, probes until unplugged."""

    backend: Backend | None
    ffmpeg: str = "ffmpeg"
    run: Runner = subprocess.run
    clock: Callable[[], float] = time.monotonic
    _lock: threading.Lock = field(default_factory=threading.Lock, repr=False)
    _listed: tuple[float, list[Device]] | None = field(default=None, repr=False)
    _formats: dict[str, list[DeviceFormat]] = field(default_factory=dict, repr=False)
    _available: bool | None = field(default=None, repr=False)

    @property
    def backend_name(self) -> str | None:
        return self.backend.name if self.backend is not None else None

    def available(self) -> bool:
        """Whether this engine can open devices (capability ``device-cameras``)."""
        if self.backend is None:
            return False
        if self._available is None:
            self._available = has_input(self.ffmpeg, self.backend, self.run)
        return self._available

    def list_devices(self, *, fresh: bool = False) -> list[Device]:
        """The host's cameras; a listing younger than :data:`LIST_TTL` is reused."""
        if self.backend is None:
            return []
        with self._lock:
            now = self.clock()
            if fresh or self._listed is None or now - self._listed[0] >= LIST_TTL:
                devices = unique_ids(self.backend.list_devices())
                self._listed = (now, devices)
                # A device that went away may come back as another model.
                present = {device.id for device in devices}
                self._formats = {k: v for k, v in self._formats.items() if k in present}
            return list(self._listed[1])

    def find(self, source: str, *, fresh: bool = False) -> Device | None:
        """The device ``source`` names; None when it is not attached.

        Raises :class:`DeviceError` (``device_not_found``) for a malformed ID
        or a slug that several devices share.
        """
        try:
            wanted = device_id(source)
        except ValueError as exc:
            raise DeviceError("device_not_found", str(exc)) from None
        devices = self.list_devices(fresh=fresh)
        if wanted == DEFAULT_ID:
            return devices[0] if devices else None
        exact = [device for device in devices if device.id == wanted]
        if exact:
            return exact[0]
        named = [device for device in devices if device.slug == wanted]
        if len(named) > 1:
            raise DeviceError(
                "device_not_found",
                f"{len(named)} devices are named {wanted!r}; name one by the id GET /devices gives",
            )
        return named[0] if named else None

    def formats(self, device: Device) -> list[DeviceFormat]:
        """The formats ``device`` offers, probed once and kept until it is unplugged."""
        if self.backend is None:
            return []
        with self._lock:
            known = self._formats.get(device.id)
        if known is not None:
            return known
        probed = self.backend.probe(device)
        with self._lock:
            if probed:
                self._formats[device.id] = probed
        return probed

    def known_formats(self, device: Device) -> list[DeviceFormat] | None:
        """The kept probe of ``device``, without probing."""
        with self._lock:
            return self._formats.get(device.id)

    def open(self, source: str, wanted: SensorFormat | None) -> Opened:
        """Resolve ``source`` now and choose its format, as a sensor does at each start.

        Raises :class:`DeviceError`: ``device_unavailable`` when the device is
        not attached, ``device_not_found`` when the ID is ambiguous or malformed.
        """
        if self.backend is None:
            raise DeviceError("device_unavailable", "this engine's platform has no device input")
        device = self.find(source, fresh=True)
        if device is None:
            raise DeviceError("device_unavailable", "the device is not attached")
        fmt = choose_format(self.formats(device), wanted)
        return Opened(device, fmt, self.backend.input_args(device, fmt))


_devices: Devices | None = None
_devices_lock = threading.Lock()


def configure(ffmpeg: str) -> Devices:
    """The devices of this host as ``ffmpeg`` sees them; kept while the path is the same."""
    global _devices
    with _devices_lock:
        if _devices is None or _devices.ffmpeg != ffmpeg:
            _devices = Devices(backend_for(ffmpeg), ffmpeg)
        return _devices


def use(devices: Devices | None) -> None:
    """Replace the process's devices (tests)."""
    global _devices
    with _devices_lock:
        _devices = devices


def current() -> Devices:
    with _devices_lock:
        found = _devices
    return found if found is not None else configure("ffmpeg")
