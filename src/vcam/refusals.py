"""Streams that turn new readers away for a while, and keep the readers they have.

Two faults of real cameras: one at its limit of connections (``refuse``), and
one whose password changed (``fail-auth``). A step of a scenario or a camera
action sets them; the configuration does not change.

A stream is served at one or two doors, each named by its port and its name
there: its own path, on MediaMTX or on the engine's RTSP server for an exact
stream, and its faulted copy, always on the engine's server. MediaMTX can only
fail to authenticate: whatever else would refuse a reader there restarts the
path, which disconnects those it has.
"""

from __future__ import annotations

from collections.abc import Container, Iterable, Mapping
from concurrent.futures import Future
from dataclasses import dataclass, field

from .model_v2 import CameraV2, StackV2, StreamSpec
from .netfaults import Refusal
from .reconcile import CameraKey


def doors(
    stack: StackV2, camera: CameraV2, stream: StreamSpec, refusal: Refusal, rtsp_port: int
) -> tuple[CameraKey, ...]:
    """Where ``refusal`` turns the readers of ``stream`` away; nowhere if it cannot.

    ``rtsp_port`` is the port of the cameras that have none of their own.
    """
    exact = camera.is_exact(stream)
    own = (
        (stack.captures.port, f"{camera.id}/{stream.sensor}")
        if exact
        else (camera.port or rtsp_port, camera.stream_path(stream))
    )
    copy = (stack.captures.port, f"{camera.id}/{stream.name}@network")
    if refusal is Refusal.FAIL_AUTH:
        return (own,) if stream.network is None else (own, copy)
    if stream.network is not None:
        return (copy,)
    return (own,) if exact else ()


#: The actions of a camera on its new readers; ``accept`` ends the two others.
READER_ACTIONS = frozenset({*(refusal.value for refusal in Refusal), "accept"})


@dataclass
class RefuseCommand:
    """Turn the new readers of some doors away, or take them again; a ``StepResult``."""

    holder: str
    """Who asks: what one sets, another does not end."""
    doors: tuple[CameraKey, ...]
    refusal: Refusal | None
    """None takes new readers again, whatever the holder had set."""
    on: bool = True
    seconds: float | None = None
    """How long; until it is ended when unset."""
    future: Future = field(default_factory=Future)


def reader_command(
    stack: StackV2,
    camera: CameraV2,
    action: str,
    stream: str | None,
    seconds: float | None,
    rtsp_port: int,
) -> RefuseCommand:
    """One of ``READER_ACTIONS`` on ``stream``, or on every stream of ``camera``.

    Raises ``LookupError`` without such a stream, ``ValueError`` if no stream
    can do it.
    """
    streams = [item for item in camera.streams if stream in (None, item.name)]
    if not streams:
        raise LookupError(f"camera {camera.id!r} has no stream {stream!r}")
    refusal = None if action == "accept" else Refusal(action)
    # Every door has what the camera action could have set.
    found = [
        door
        for item in streams
        for kind in (Refusal if refusal is None else (refusal,))
        for door in doors(stack, camera, item, kind, rtsp_port)
    ]
    if not found:
        raise ValueError(
            "only the engine's own RTSP server can refuse a reader and keep the others: "
            "add `network: {}` to the stream, and read its faulted copy"
        )
    return RefuseCommand(
        "action", tuple(dict.fromkeys(found)), refusal, refusal is not None, seconds
    )


Hold = tuple[str, CameraKey, Refusal]
"""Who, at which door, and what a new reader gets there."""


class Refusals:
    """Who turns readers away at which door, and until when; a change makes a new one."""

    def __init__(self, held: Mapping[Hold, float | None] | None = None) -> None:
        self._held = dict(held or {})

    def updated(self, command: RefuseCommand, now: float) -> Refusals:
        held = dict(self._held)
        for door in command.doors:
            for refusal in Refusal if command.refusal is None else (command.refusal,):
                held.pop((command.holder, door, refusal), None)
            if command.on and command.refusal is not None:
                until = None if command.seconds is None else now + command.seconds
                held[command.holder, door, command.refusal] = until
        return Refusals(held)

    def over(self, now: float) -> set[CameraKey]:
        """The doors where one is over at ``now``."""
        return {
            door for (_, door, _), until in self._held.items() if until is not None and until <= now
        }

    def left(self, now: float) -> Refusals:
        """Without those that are over at ``now``."""
        return Refusals({k: until for k, until in self._held.items() if not until or until > now})

    def among(self, doors: Container[CameraKey]) -> Refusals:
        """Those of ``doors`` alone: one ends with its door."""
        return Refusals({key: until for key, until in self._held.items() if key[1] in doors})

    def wait(self, now: float, longest: float) -> float:
        """How long until the next one is over, ``longest`` at most."""
        ends = [until - now for until in self._held.values() if until is not None]
        return max(0.0, min([longest, *ends]))

    def at(self, port: int) -> dict[str, Refusal]:
        """What the doors of ``port`` do, by name. A camera at its limit asks no password."""
        found: dict[str, Refusal] = {}
        for _, (door_port, name), refusal in self._held:
            if door_port == port and found.get(name) is not Refusal.REFUSE:
                found[name] = refusal
        return found

    def to_list(self) -> list[dict[str, object]]:
        ports: Iterable[int] = sorted({door[0] for _, door, _ in self._held})
        return [
            {"port": port, "name": name, "refusing": refusal.value}
            for port in ports
            for name, refusal in sorted(self.at(port).items())
        ]
