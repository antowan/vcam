"""The last hour of the measures of every stream and of its readers.

One sample a second, in memory: enough for a client to draw what happened and to
catch up after it was away. A sample is a row of numbers, not an object, so that
an hour of fifty streams and a hundred readers stays small.
"""

from __future__ import annotations

import math
import threading
from array import array
from bisect import bisect_right
from collections.abc import Container, Iterable
from dataclasses import dataclass, field
from typing import Any

HISTORY_SECONDS = 3600
#: The readers' samples kept in all: 56 MB. Past it, those of the readers that
#: left longest ago go first, then the oldest of the others.
MAX_READER_ROWS = 1_000_000
#: Past it, the connections that ended first are forgotten.
MAX_CONNECTIONS = 2000
#: A look can follow the one before at once, after a command: it is no new sample.
MIN_INTERVAL = 0.5
#: The readers' samples in one answer: 3 MB of JSON.
MAX_ANSWER_ROWS = 50_000
#: Between two samples when the host's clock was set back.
_TICK = 0.001
#: Takes between two clean-ups.
_FORGET_EVERY = 60

STREAM_COLUMNS = (
    "time",
    "status",
    "restarts",
    "readers",
    "fps",
    "bitrate",
    "counted_since",
    "frames",
    "keyframes",
    "keyframe_interval",
    "missing_packets",
    "jumps_back",
    "jumps_ahead",
)
READER_COLUMNS = ("time", "packets", "bytes", "dropped", "lost", "loss", "jitter_ms")
#: What is measured, not counted.
_FRACTIONS = frozenset({"time", "fps", "counted_since", "keyframe_interval", "loss", "jitter_ms"})

Row = dict[str, Any]


class _Statuses:
    """Numbers for the statuses, which are few."""

    def __init__(self) -> None:
        self._names: list[str] = []

    def number(self, name: str) -> int:
        if name not in self._names:
            self._names.append(name)
        return self._names.index(name)

    def name(self, number: int) -> str:
        return self._names[number]


class _Series:
    """Rows of the same columns, the first of which is their time, always later."""

    __slots__ = ("_columns", "_values")

    def __init__(self, columns: tuple[str, ...]) -> None:
        self._columns = columns
        self._values = array("d")

    def __len__(self) -> int:
        return len(self._values) // len(self._columns)

    def time(self, row: int) -> float:
        return self._values[row * len(self._columns)]

    def append(self, row: Row, statuses: _Statuses) -> None:
        values = [
            statuses.number(row[column]) if column == "status" else row[column]
            for column in self._columns
        ]
        # As a whole, so that a value that is no number cannot leave half a row.
        self._values += array("d", [math.nan if value is None else value for value in values])

    def forget(self, before: float, limit: int) -> None:
        """Drop the rows older than ``before``, and all but the last ``limit``."""
        first = max(self.position(before), len(self) - limit)
        del self._values[: first * len(self._columns)]

    def position(self, time: float) -> int:
        """The first row after ``time``."""
        return bisect_right(range(len(self)), time, key=self.time)

    def between(self, after: float, until: float) -> array[float]:
        """The rows after ``after``, up to ``until``, end to end."""
        width = len(self._columns)
        return self._values[self.position(after) * width : self.position(until) * width]


def _lists(columns: tuple[str, ...], values: array[float], statuses: _Statuses) -> dict[str, Any]:
    """One list per column, all of one length."""
    lists: dict[str, Any] = {}
    for index, column in enumerate(columns):
        found: Iterable[float] = values[index :: len(columns)]
        if column == "status":
            lists[column] = [statuses.name(int(value)) for value in found]
        elif column in _FRACTIONS:
            lists[column] = [None if math.isnan(value) else value for value in found]
        else:
            lists[column] = [None if math.isnan(value) else int(value) for value in found]
    return lists


#: A connection of a stream: whether it reads the faulted copy, its peer, and since when.
ConnectionKey = tuple[bool, str, float]


@dataclass(slots=True)
class _Connection:
    transport: str | None
    series: _Series = field(default_factory=lambda: _Series(READER_COLUMNS))


@dataclass(slots=True)
class _Stream:
    series: _Series = field(default_factory=lambda: _Series(STREAM_COLUMNS))
    connections: dict[ConnectionKey, _Connection] = field(default_factory=dict)


class SampleHistory:
    """What each stream and each reader measured, second after second.

    The monitor thread takes the samples; any thread may read them.
    """

    def __init__(
        self,
        max_reader_rows: int = MAX_READER_ROWS,
        max_connections: int = MAX_CONNECTIONS,
        max_answer_rows: int = MAX_ANSWER_ROWS,
    ) -> None:
        self._max_rows, self._max_connections = max_reader_rows, max_connections
        self._max_answer = max_answer_rows
        self._lock = threading.Lock()
        self._streams: dict[tuple[str, str], _Stream] = {}
        self._statuses = _Statuses()
        self._latest: tuple[int, list[Row]] = (0, [])
        self._taken_at = -math.inf
        self._last_time = -math.inf

    def take(
        self, streams: Iterable[tuple[str, str, dict[str, Any]]], time: float, now: float
    ) -> None:
        """Keep a sample of every stream: its camera, its name and its v2 state.

        ``time`` is on the wall clock, for clients, and ``now`` on the monotonic
        one. A stream that is no longer there is forgotten. The times kept never
        go back, whatever the wall clock does: clients resume from them.
        """
        looked = {(camera, name): state for camera, name, state in streams}
        if now - self._taken_at < MIN_INTERVAL:
            with self._lock:
                self._keep(looked)
            return
        time = max(time, self._last_time + _TICK)
        # All of it before the history changes: a state that fails costs one sample.
        taken = {
            key: (_stream_row(state, time), list(_reader_rows(state, time)))
            for key, state in looked.items()
        }
        self._taken_at, self._last_time = now, time
        number = self._latest[0] + 1
        with self._lock:
            self._keep(looked)
            for key, (row, readers) in taken.items():
                stream = self._streams.setdefault(key, _Stream())
                stream.series.append(row, self._statuses)
                for connection_key, transport, values in readers:
                    connection = stream.connections.get(connection_key)
                    if connection is None:
                        connection = stream.connections[connection_key] = _Connection(transport)
                    connection.series.append(values, self._statuses)
            if number % _FORGET_EVERY == 0:
                self._forget(time)
        self._latest = (
            number,
            [
                {
                    "camera": camera,
                    "stream": name,
                    **row,
                    "connections": [
                        {**_identity(key, transport), **values}
                        for key, transport, values in readers
                    ],
                }
                for (camera, name), (row, readers) in taken.items()
            ],
        )

    def _keep(self, streams: Container[tuple[str, str]]) -> None:
        """Forget the streams that are not among ``streams``."""
        for key in [key for key in self._streams if key not in streams]:
            del self._streams[key]

    def latest(self) -> tuple[int, list[Row]]:
        """The last sample of every stream, and its number, which tells a new one."""
        return self._latest

    def since(self, camera: str, stream: str, time: float) -> dict[str, Any]:
        """The samples of ``stream`` after ``time``, and those of its readers.

        With many readers, the first ones only: ``more`` then says to ask again
        after the last of them.
        """
        with self._lock:
            found = self._streams.get((camera, stream)) or _Stream()
            until, more = self._answer_end(found, time)
            rows = found.series.between(time, until)
            readers = [
                (key, connection.transport, connection.series.between(time, until))
                for key, connection in found.connections.items()
            ]
        return {
            "more": more,
            "samples": _lists(STREAM_COLUMNS, rows, self._statuses),
            "connections": [
                {
                    **_identity(key, transport),
                    "samples": _lists(READER_COLUMNS, values, self._statuses),
                }
                for key, transport, values in sorted(readers, key=lambda reader: reader[0][2])
                if values
            ],
        }

    def _answer_end(self, stream: _Stream, after: float) -> tuple[float, bool]:
        """The time of the last sample that fits in an answer, and whether there are more."""
        first, count = stream.series.position(after), len(stream.series)
        if first == count:
            return after, False
        end = count
        while True:
            until = stream.series.time(end - 1)
            rows = sum(
                connection.series.position(until) - connection.series.position(after)
                for connection in stream.connections.values()
            )
            if rows <= self._max_answer or end == first + 1:
                return until, end < count
            end = first + max(1, (end - first) // 2)

    def _forget(self, time: float) -> None:
        before = time - HISTORY_SECONDS
        connections: list[tuple[float, _Stream, ConnectionKey, _Connection]] = []
        for stream in self._streams.values():
            stream.series.forget(before, HISTORY_SECONDS)
            for key, connection in list(stream.connections.items()):
                last = connection.series.time(len(connection.series) - 1)
                connection.series.forget(before, HISTORY_SECONDS)
                if len(connection.series):
                    connections.append((last, stream, key, connection))
                else:
                    del stream.connections[key]
        connections.sort(key=lambda entry: entry[0])
        rows = sum(len(connection.series) for *_, connection in connections)
        ended = [entry for entry in connections if entry[0] < time]
        left = len(connections)
        for _, stream, key, connection in ended:
            if rows <= self._max_rows and left <= self._max_connections:
                return
            del stream.connections[key]
            rows -= len(connection.series)
            left -= 1
        if rows > self._max_rows:
            for *_, connection in connections[len(ended) :]:
                connection.series.forget(before, max(1, self._max_rows // left))


def _identity(key: ConnectionKey, transport: str | None) -> Row:
    network, peer, connected_at = key
    return {
        "peer": peer,
        "transport": transport,
        "connected_at": connected_at,
        "network": network,
    }


def _stream_row(state: dict[str, Any], time: float) -> Row:
    metrics = state["metrics"] or {}
    jumps = metrics.get("timestamp_jumps") or {}
    return {
        "time": time,
        "status": state["status"],
        "restarts": state["restarts"],
        "readers": state["readers"],
        "counted_since": metrics.get("since"),
        **{
            name: metrics.get(name)
            for name in (
                "fps",
                "bitrate",
                "frames",
                "keyframes",
                "keyframe_interval",
                "missing_packets",
            )
        },
        "jumps_back": jumps.get("back"),
        "jumps_ahead": jumps.get("ahead"),
    }


def _reader_rows(
    state: dict[str, Any], time: float
) -> Iterable[tuple[ConnectionKey, str | None, Row]]:
    """The readers of the stream, then those of its faulted copy."""
    copy = state["network"] or {}
    for network, connections in ((False, state["connections"]), (True, copy.get("connections"))):
        for connection in connections or []:
            report = connection["report"] or {}
            row = {
                "time": time,
                "packets": connection["packets"],
                "bytes": connection["bytes"],
                # A copy counts what its faults dropped, slow readers included.
                "dropped": connection.get("dropped", connection.get("slow_drops")),
                "lost": report.get("lost"),
                "loss": report.get("loss"),
                "jitter_ms": report.get("jitter_ms"),
            }
            yield (
                (network, connection["peer"], connection["connected_at"]),
                connection["transport"],
                row,
            )


__all__ = ["SampleHistory"]
