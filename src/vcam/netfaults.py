"""Network faults on the way to one reader.

A :class:`FaultStage` sits between a server and one reader. It takes the
packets bound for that reader and decides the fate of each one: dropped,
duplicated, held back behind later packets, delayed, or queued behind a
bandwidth cap. It owns no socket and no thread. The caller pushes packets with
the time they would have gone out, asks when the next one is due, and sends
what is due. Every random choice comes from one ``random.Random``, so a seeded
stage gives the same result for the same packets.

RTCP is never lost, duplicated, held back or queued behind the bandwidth cap:
sender reports are what clock-sync tooling reads. It takes the link's delay,
so it keeps its place among the RTP packets around it.

:class:`NetworkFaults` holds the values, :func:`outage_down` the timed outages,
which apply to every reader of a stream at once and are acted on by the server.
"""

from __future__ import annotations

import heapq
import itertools
import random
import re
from dataclasses import dataclass, field
from enum import Enum

from pydantic import BaseModel, ConfigDict, Field, field_validator, model_validator

#: Upper bound of every delay-like value, in milliseconds.
MAX_MILLISECONDS = 10_000

_RATE_RE = re.compile(r"^(\d+(?:\.\d+)?)\s*([kKmMgG]?)$")
_RATE_UNITS = {"": 1, "k": 1_000, "m": 1_000_000, "g": 1_000_000_000}


class OutageMode(str, Enum):
    """What a reader meets while the link is down."""

    STALL = "stall"
    """Every socket stays open and nothing is sent, RTSP replies included."""
    RESET = "reset"
    """Every reader's connection is reset, and new ones are refused."""


class Refusal(str, Enum):
    """What a new reader gets."""

    REFUSE = "refuse"
    """``503 Service Unavailable``."""
    FAIL_AUTH = "fail-auth"
    """``401 Unauthorized``, whatever its credentials."""


class Outage(BaseModel):
    """A link that goes down for ``duration`` seconds every ``interval`` seconds."""

    model_config = ConfigDict(extra="forbid", frozen=True)

    mode: OutageMode
    interval: float = Field(gt=0, le=86_400, description="Seconds of healthy link between outages")
    duration: float = Field(gt=0, le=86_400, description="How long each outage lasts")


class NetworkFaults(BaseModel):
    """The faults of one link. Every field left out is a fault that does not happen."""

    model_config = ConfigDict(extra="forbid", frozen=True)

    loss: float = Field(default=0.0, ge=0, le=100, description="% of RTP packets dropped")
    loss_burst: float = Field(
        default=1.0, ge=1, le=1_000, description="Mean length of a run of lost packets"
    )
    delay_ms: float = Field(default=0.0, ge=0, le=MAX_MILLISECONDS)
    jitter_ms: float = Field(default=0.0, ge=0, le=MAX_MILLISECONDS)
    reorder: float = Field(default=0.0, ge=0, le=100, description="% of packets sent late")
    reorder_gap: int = Field(
        default=3, ge=1, le=100, description="Packets a late one is held behind"
    )
    duplicate: float = Field(default=0.0, ge=0, le=100, description="% of packets sent twice")
    rate: int | None = Field(default=None, gt=0, description="Bandwidth cap in bit/s")
    queue_ms: float = Field(default=300.0, ge=0, le=MAX_MILLISECONDS)
    outage: Outage | None = None
    seed: int | None = None

    @field_validator("rate", mode="before")
    @classmethod
    def _parse_rate(cls, value: object) -> object:
        """Accept ``2M`` or ``800k`` as a bitrate is written, as well as a number."""
        if not isinstance(value, str):
            return value
        match = _RATE_RE.match(value.strip())
        if match is None:
            raise ValueError("rate must be bit/s, for example 2000000, 800k or 2M")
        try:
            return round(float(match.group(1)) * _RATE_UNITS[match.group(2).lower()])
        except OverflowError as exc:
            raise ValueError("rate is too large") from exc

    @model_validator(mode="after")
    def _jitter_within_delay(self) -> NetworkFaults:
        if self.jitter_ms > self.delay_ms:
            raise ValueError("jitter_ms cannot be more than delay_ms: a packet cannot leave early")
        return self

    @property
    def shapes_packets(self) -> bool:
        """Whether any per-packet fault is set (outages aside)."""
        return bool(
            self.loss or self.delay_ms or self.reorder or self.duplicate or self.rate is not None
        )


def outage_down(outage: Outage | None, elapsed: float) -> bool:
    """Whether the link is down ``elapsed`` seconds after the stream started.

    The healthy part comes first, so a reader that connects at the start
    always gets ``interval`` seconds of stream before the first outage.
    """
    if outage is None or elapsed < 0:
        return False
    return elapsed % (outage.interval + outage.duration) >= outage.interval


@dataclass
class FaultCounters:
    """What a stage did to the packets it was given."""

    received: int = 0
    sent: int = 0
    lost: int = 0
    """Dropped by ``loss``."""
    queue_drops: int = 0
    """Dropped because the queue behind ``rate`` was full."""
    outage_drops: int = 0
    """Dropped while the link was down."""
    duplicated: int = 0
    reordered: int = 0

    def as_dict(self) -> dict[str, int]:
        return dict(self.__dict__)


@dataclass
class _Held[T]:
    item: T
    size: int
    remaining: int


@dataclass
class FaultStage[T]:
    """The faults between a server and one reader.

    ``item`` is whatever the caller needs to send a packet later (here, the
    track and the bytes); the stage only needs its ``size`` in bytes. Times are
    seconds on the caller's clock.
    """

    faults: NetworkFaults
    rng: random.Random = field(default_factory=random.Random)
    counters: FaultCounters = field(default_factory=FaultCounters)
    _due: list[tuple[float, int, T]] = field(default_factory=list, init=False, repr=False)
    _order: itertools.count[int] = field(default_factory=itertools.count, init=False, repr=False)
    _held: list[_Held[T]] = field(default_factory=list, init=False, repr=False)
    _in_burst: bool = field(default=False, init=False, repr=False)
    _next: NetworkFaults = field(init=False, repr=False)
    """The faults of the packets to come, until :meth:`push` takes them up."""
    _last_at: float = field(default=0.0, init=False, repr=False)
    _jitter: float | None = field(default=None, init=False, repr=False)
    _jitter_at: float = field(default=0.0, init=False, repr=False)
    _last_arrival: float = field(default=float("-inf"), init=False, repr=False)
    _last_due: float = field(default=float("-inf"), init=False, repr=False)
    _link_free: float = field(default=float("-inf"), init=False, repr=False)

    def __post_init__(self) -> None:
        self._next = self.faults

    @classmethod
    def build(cls, faults: NetworkFaults) -> FaultStage[T]:
        """A stage with its own random source, seeded when ``faults.seed`` is set."""
        return cls(faults, random.Random(faults.seed))

    def update(self, faults: NetworkFaults) -> None:
        """Take new values for the packets to come; what is already queued keeps its time.

        They start their own pattern: with a seed, the same one each time. Safe
        from another thread than the one that sends: that one takes them up
        with its next packet.
        """
        self._next = faults

    def _take_up(self, faults: NetworkFaults) -> None:
        if faults != self.faults:
            self.rng = random.Random(faults.seed)
            self._in_burst, self._jitter = False, None
        self.faults = faults

    # -- in ----------------------------------------------------------------

    def push(self, item: T, size: int, now: float, *, faulted: bool = True) -> None:
        """Hand the stage one packet that would go out at ``now``.

        ``faulted=False`` (RTCP) is neither lost, duplicated, held back nor
        queued behind ``rate``: it takes the link's delay and keeps its place
        among the packets around it.
        """
        if (faults := self._next) is not self.faults:
            self._take_up(faults)
        self.counters.received += 1
        self._last_at = now
        if not faulted:
            due = now + self.faults.delay_ms / 1000
            if self.faults.jitter_ms and self._jitter is not None:
                due += self._jitter
            self._queue(item, max(due, self._last_due, now))
            return
        released = self._release_held()
        if self._lose():
            self.counters.lost += 1
        else:
            copies = 1
            if self._chance(self.faults.duplicate):
                copies = 2
                self.counters.duplicated += 1
            for _ in range(copies):
                if self._chance(self.faults.reorder):
                    self.counters.reordered += 1
                    self._held.append(_Held(item, size, self.faults.reorder_gap))
                else:
                    self._shape(item, size, now)
        for held in released:
            self._shape(held.item, held.size, now)

    def drop(self, count: int = 1) -> None:
        """Count packets the server did not offer because the link was down."""
        self.counters.received += count
        self.counters.outage_drops += count

    # -- out ---------------------------------------------------------------

    def next_due(self) -> float | None:
        """When the next packet is due, or None when nothing is queued."""
        return self._due[0][0] if self._due else None

    def pop_due(self, now: float) -> list[T]:
        """Every packet due at or before ``now``, in the order they go out."""
        out: list[T] = []
        while self._due and self._due[0][0] <= now:
            out.append(heapq.heappop(self._due)[2])
        self.counters.sent += len(out)
        return out

    def clear(self) -> int:
        """Forget every queued and held packet (the link went down); return how many."""
        count = len(self._due) + len(self._held)
        self._due.clear()
        self._held.clear()
        self.counters.outage_drops += count
        return count

    @property
    def queued(self) -> int:
        return len(self._due) + len(self._held)

    # -- the faults ----------------------------------------------------------

    def _chance(self, percent: float) -> bool:
        return percent > 0 and self.rng.random() * 100 < percent

    def _lose(self) -> bool:
        """Gilbert-Elliott loss: a bad state that loses every packet, a good one that loses none.

        The bad state is entered with the probability that makes the long-run
        loss ``loss`` percent and left with ``1 / loss_burst``, so runs of lost
        packets average ``loss_burst``. With bursts of 1 every packet is lost
        on its own, with probability ``loss``.
        """
        loss = self.faults.loss / 100
        if loss <= 0:
            self._in_burst = False
            return False
        if loss >= 1:
            return True
        burst = self.faults.loss_burst
        if burst <= 1:
            return self.rng.random() < loss
        leave = 1 / burst
        if self._in_burst:
            self._in_burst = self.rng.random() >= leave
        else:
            enter = min(1.0, loss * leave / (1 - loss))
            self._in_burst = self.rng.random() < enter
        return self._in_burst

    def _wander(self, bound: float, now: float) -> float:
        """The jitter of a packet sent at ``now``: a walk within ``±bound``.

        Drawing each packet's jitter on its own would put most packets out of
        order once the jitter is larger than the gap between them, and keeping
        them in order would then push nearly all of them to the top of the
        range. A path that keeps its packets in order varies its delay through
        its queues, which fill and drain over time: here the jitter moves by at
        most the time since the last packet, either way, and bounces off the
        bounds. The order holds, the gaps between packets stretch and shrink,
        and over time the delay covers the whole range evenly.
        """
        if self._jitter is None:
            self._jitter = self.rng.uniform(-bound, bound)
        else:
            step = max(0.0, now - self._jitter_at)
            value = self._jitter + self.rng.uniform(-step, step)
            if value > bound:
                value = 2 * bound - value
            if value < -bound:
                value = -2 * bound - value
            self._jitter = min(bound, max(-bound, value))
        self._jitter_at = now
        return self._jitter

    def release_held(self) -> None:
        """Send every held-back packet now (nothing follows them: the stream ended)."""
        held, self._held = self._held, []
        for packet in held:
            self._shape(packet.item, packet.size, self._last_at)

    def _release_held(self) -> list[_Held[T]]:
        """Count one more packet past each held one; return those whose gap is done."""
        released: list[_Held[T]] = []
        kept: list[_Held[T]] = []
        for held in self._held:
            held.remaining -= 1
            (released if held.remaining <= 0 else kept).append(held)
        self._held = kept
        return released

    def _shape(self, item: T, size: int, now: float) -> None:
        """Delay, then the bandwidth cap and its queue."""
        faults = self.faults
        due = now + faults.delay_ms / 1000
        if faults.jitter_ms:
            due += self._wander(faults.jitter_ms / 1000, now)
        # Jitter spreads arrival times but keeps packets in order: only
        # `reorder` sends one out of turn, as the docs promise.
        due = max(due, self._last_arrival, now)
        self._last_arrival = due
        if faults.rate is not None:
            start = max(due, self._link_free)
            if start - due > faults.queue_ms / 1000:
                # The queue in front of the link is full: the newest packet goes,
                # as a router's tail drop (or a camera's full send buffer) does.
                self.counters.queue_drops += 1
                return
            due = start + size * 8 / faults.rate
            self._link_free = due
        # Still in order when the values change under queued packets.
        self._queue(item, max(due, self._last_due))

    def _queue(self, item: T, due: float) -> None:
        self._last_due = max(self._last_due, due)
        heapq.heappush(self._due, (due, next(self._order), item))


__all__ = [
    "FaultCounters",
    "FaultStage",
    "NetworkFaults",
    "Outage",
    "OutageMode",
    "Refusal",
    "outage_down",
]
