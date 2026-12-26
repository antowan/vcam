"""Faults of the picture of a stream, switched while its ffmpeg runs.

The filters of an effect are in ffmpeg's graph from its start, doing nothing.
:class:`PictureSwitch` turns them on and off through ffmpeg's standard input,
so that no reader loses the stream and no frame is missing (ADR 0017).
"""

from __future__ import annotations

import contextlib
import os
import re
import threading
import time
from collections.abc import Callable, Collection, Mapping, Sequence
from dataclasses import dataclass, field
from enum import Enum
from typing import IO

#: ffmpeg reads one command each time it reports its progress.
PROGRESS_SECONDS = 0.1
#: How far ahead a command is sent: a part for all, and a part for each one before it.
LEAD_SECONDS = 0.7
COMMAND_SECONDS = 0.2

#: Lines of a picture whose size is not known.
DEFAULT_HEIGHT = 720

#: What ffmpeg says on its output because of the switch: its progress, and its prompt.
_PROGRESS_RE = re.compile(
    r"(?:frame|fps|stream_\d+_\d+_\w+|bitrate|total_size|out_time(?:_us|_ms)?"
    r"|dup_frames|drop_frames|speed|progress)=\s*(\S*)"
)
_PROMPT = "Enter command: "


class PictureEffect(str, Enum):
    """What is wrong with the picture; frames keep coming at their rate."""

    BLACK = "black"
    NOISE = "noise"
    FREEZE = "freeze"
    DEGRADE = "degrade"


#: The filters of each effect, off, and the commands that turn it on and off.
#: ``{n}`` tells the outputs of one ffmpeg apart, ``{block}`` is the size of a
#: block. The freeze keeps the brightest of each pixel and what it was: with no
#: decay and a black input, that is the last picture. The grain is the same on
#: every frame: encoders wipe one that moves, or send ten times their bitrate.
_FILTERS: dict[PictureEffect, str] = {
    PictureEffect.NOISE: "noise@noise{n}=c0s=100:enable=0",
    PictureEffect.DEGRADE: "pixelize@degrade{n}=w={block}:h={block}:enable=0",
    PictureEffect.FREEZE: "limiter@input{n}=max=65535,lagfun@freeze{n}=decay=0",
    PictureEffect.BLACK: "drawbox@black{n}=color=black:t=fill:enable=0",
}
_ON: dict[PictureEffect, tuple[str, ...]] = {
    PictureEffect.NOISE: ("noise@noise{n} {t} enable 1",),
    PictureEffect.DEGRADE: ("pixelize@degrade{n} {t} enable 1",),
    PictureEffect.FREEZE: ("limiter@input{n} {t} max 0", "lagfun@freeze{n} {t} decay 1"),
    PictureEffect.BLACK: ("drawbox@black{n} {t} enable 1",),
}
_OFF: dict[PictureEffect, tuple[str, ...]] = {
    PictureEffect.NOISE: ("noise@noise{n} {t} enable 0",),
    PictureEffect.DEGRADE: ("pixelize@degrade{n} {t} enable 0",),
    PictureEffect.FREEZE: ("limiter@input{n} {t} max 65535", "lagfun@freeze{n} {t} decay 0"),
    PictureEffect.BLACK: ("drawbox@black{n} {t} enable 0",),
}


def effect_filters(
    effects: Collection[PictureEffect], output: int, height: int | None = None
) -> list[str]:
    """The filters that make ``effects`` ready on one output, all off.

    A picture ``height`` lines high is cut into about 30 rows of blocks.
    """
    if not effects:
        return []
    block = max(8, (height or DEFAULT_HEIGHT) // 60 * 2)
    ready = [
        text.format(n=output, block=block) for effect, text in _FILTERS.items() if effect in effects
    ]
    # The format every encoder gets: the freeze only holds for limited samples.
    return ["format=yuv420p", *ready]


#: Global options of an ffmpeg that takes commands and says how far it is.
SWITCH_OPTIONS = ["-nostats", "-stats_period", f"{PROGRESS_SECONDS:g}", "-progress", "pipe:1"]


@dataclass
class StreamEffects:
    """The effects a stream can get, and those that are on.

    It belongs to the stream, not to its ffmpeg: a new one takes them over.
    """

    ready: frozenset[PictureEffect]
    on: set[PictureEffect] = field(default_factory=set)


class PictureSwitch:
    """Switches the effects of the streams that one ffmpeg publishes.

    ``names`` are the streams in the order of ffmpeg's outputs, and ``streams``
    the effects of those that can get some.
    """

    def __init__(
        self,
        names: Sequence[str],
        streams: Mapping[str, StreamEffects],
        start_offset: float = 0.0,
    ) -> None:
        self._streams = {names.index(name): stream for name, stream in streams.items()}
        self._names = list(names)
        self._start_offset = start_offset
        self._lock = threading.Lock()
        self._stdin: IO[bytes] | None = None
        self._published: float | None = None
        """The stream time ffmpeg said last."""
        self._origin: float | None = None
        """The monotonic time of the stream's time 0; None until ffmpeg publishes."""
        self._queued = 0.0
        """The stream time of the last command."""
        self._free_at = 0.0

    @property
    def publishing(self) -> bool:
        """Whether frames follow each other since ffmpeg started: its decoder may hold a few."""
        return self._origin is not None

    @property
    def ready(self) -> dict[int, frozenset[PictureEffect]]:
        """The effects that the command of ffmpeg must have, by output."""
        return {output: stream.ready for output, stream in self._streams.items()}

    def ready_on(self, name: str) -> frozenset[PictureEffect]:
        """The effects that the stream ``name`` can get."""
        return self.ready.get(self._names.index(name), frozenset())

    def attach(self, stdin: IO[bytes] | None) -> Callable[[str], bool]:
        """Take over a new ffmpeg, in which every effect is off.

        Gives what takes the lines of its output, on whatever thread reads
        them: it says whether a line was only for the switch.
        """
        with self._lock:
            if self._stdin is not None:
                with contextlib.suppress(OSError):
                    self._stdin.close()
            self._stdin, self._published, self._origin = stdin, None, None
            self._queued = self._free_at = 0.0
            if stdin is not None:
                # A stuck ffmpeg must not hold the supervisor's thread.
                os.set_blocking(stdin.fileno(), False)

        def take(line: str) -> bool:
            if line.startswith(_PROMPT):
                return True
            match = _PROGRESS_RE.fullmatch(line)
            if match is None:
                return False
            if line.startswith("out_time_us=") and match[1].isdigit():
                self._progress(stdin, int(match[1]) / 1e6)
            return True

        return take

    def _progress(self, stdin: IO[bytes] | None, published: float) -> None:
        with self._lock:
            if stdin is not self._stdin:
                return  # The last lines of an ffmpeg that was replaced.
            last, self._published = self._published, published
            if last is None or published <= last:
                return  # Its first frame, or a source that stalls: that says no time.
            # The filters also see the head of the file, which the output skips.
            reached = published + self._start_offset
            origin = time.monotonic() - reached
            if self._origin is None:
                self._origin = origin
                for output, stream in self._streams.items():
                    for effect in tuple(stream.on):
                        self._send(output, _ON[effect])
            elif origin < self._origin or reached >= self._queued:
                # A stream that is late now would get the end of an effect before
                # its start: that waits until it has reached the last command.
                self._origin = origin

    def switch(self, name: str, effect: PictureEffect, on: bool) -> float | None:
        """Turn an effect on or off; the monotonic time at which it changes.

        None when ffmpeg publishes nothing now: it follows as it comes back.
        """
        output = self._names.index(name)
        stream = self._streams[output]
        with self._lock:
            (stream.on.add if on else stream.on.discard)(effect)
            if self._origin is None:
                return None
            return self._send(output, (_ON if on else _OFF)[effect])

    def _send(self, output: int, commands: Sequence[str]) -> float | None:
        """Queue ``commands`` for one frame, far enough ahead for ffmpeg to read them all."""
        if self._stdin is None or self._origin is None:
            return None
        self._free_at = max(time.monotonic(), self._free_at) + COMMAND_SECONDS * len(commands)
        at = self._free_at + LEAD_SECONDS
        self._queued = at - self._origin
        lines = "".join(
            f"C{command.format(n=output, t=f'{at - self._origin:.3f}')}\n" for command in commands
        )
        try:
            # Past the buffer, which would keep what an ffmpeg that is gone did not take.
            os.write(self._stdin.fileno(), lines.encode())
        except (OSError, ValueError):
            return None  # It is going down; the next one takes the effects over.
        return at
