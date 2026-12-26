"""What the monitor loop of the supervisor can be asked to do (see ``Supervisor.submit``)."""

from __future__ import annotations

from collections.abc import Callable
from concurrent.futures import Future
from dataclasses import dataclass, field

from .capture_host import LinkFault
from .models import CameraStack
from .picture import PictureEffect
from .reconcile import CameraKey, MediaAdmission, Places
from .refusals import RefuseCommand


@dataclass
class EngineCommand:
    action: str  # "start" | "stop" | "restart"
    future: Future = field(default_factory=Future)


@dataclass
class CameraCommand:
    key: CameraKey
    action: str  # "start" | "stop" | "restart"
    future: Future = field(default_factory=Future)


@dataclass
class ClockCommand:
    """One action on whole clocks (sync groups) and on free-running streams.

    A clock stops, starts or restarts as a unit: a restart re-forms it on a new
    epoch without touching anything else the engine serves.
    """

    groups: tuple[str, ...]
    action: str  # "start" | "stop" | "restart"
    streams: tuple[CameraKey, ...] = ()
    captures: tuple[CameraKey, ...] = ()
    """Capture programs, by port and name, that the action also reaches."""
    future: Future = field(default_factory=Future)


@dataclass
class ApplyCommand:
    """Make ``stack`` the running stack.

    Granular unless ``full``: a full apply restarts the whole engine and is
    the only way to apply a disruptive change.
    """

    stack: CameraStack
    full: bool = False
    before_apply: Callable[[], None] | None = None
    renamed: tuple[CameraKey, CameraKey] | None = None
    places: Places = field(default_factory=dict)
    """Where ``stack`` serves each stream, when streams have an identity of their
    own (version 2): what is stopped stays stopped where it moves to."""
    admission: MediaAdmission | None = None
    future: Future = field(default_factory=Future)


@dataclass(frozen=True)
class StepResult:
    """What a step of a scenario did: it acts on all it can, whatever fails."""

    began: float
    """When the engine began to act, on the monotonic clock."""
    errors: list[str]


@dataclass
class StreamsCommand:
    """One action on each of some streams and capture programs; a :class:`StepResult`."""

    action: str  # "start" | "stop" | "restart"
    streams: tuple[CameraKey, ...] = ()
    captures: tuple[CameraKey, ...] = ()
    future: Future = field(default_factory=Future)


@dataclass
class LinkCommand:
    """Fault the links of some copies for a while; None gives a copy its own faults back.

    Nothing restarts, and the configuration does not change: readers stay
    connected, unless their link is reset. Its result is a :class:`StepResult`.
    """

    links: dict[str, LinkFault | None]
    """By the name of the copy."""
    future: Future = field(default_factory=Future)


@dataclass
class ReadyCommand:
    """Make picture effects ready on these streams, and on no other; a :class:`StepResult`.

    The publisher of a stream that gains or loses some starts again, once. So
    do ``streams`` and ``captures``, which play files, from their beginning;
    ``began`` is when they did. The configuration does not change.
    """

    effects: dict[CameraKey, frozenset[PictureEffect]]
    streams: tuple[CameraKey, ...] = ()
    """One that is on a clock starts again with its whole clock."""
    captures: tuple[CameraKey, ...] = ()
    future: Future = field(default_factory=Future)


@dataclass
class PictureCommand:
    """Turn an effect that is ready on some streams on or off; a :class:`StepResult`.

    Nothing restarts, and no reader loses its stream, unless ``ready`` has one
    that no :class:`ReadyCommand` named: a stream can have a new path since.
    """

    streams: tuple[CameraKey, ...]
    effect: PictureEffect
    on: bool
    ready: dict[CameraKey, frozenset[PictureEffect]] = field(default_factory=dict)
    """What the effects of the run are, for each of ``streams``."""
    future: Future = field(default_factory=Future)


ControlCommand = (
    EngineCommand
    | CameraCommand
    | ClockCommand
    | ApplyCommand
    | StreamsCommand
    | LinkCommand
    | RefuseCommand
    | ReadyCommand
    | PictureCommand
)
