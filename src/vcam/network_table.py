"""The faulted copies of a running engine's streams, as `vcam list` shows them."""

from __future__ import annotations

from typing import Any

from rich.markup import escape
from rich.table import Table


def _cell(value: Any) -> str:
    # Table cells are Rich markup; URLs and names can contain brackets.
    return escape("" if value is None else str(value))


def network_rows(cameras: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """The faulted copy of each stream that has one, from the v2 cameras' state."""
    rows: list[dict[str, Any]] = []
    for camera in cameras:
        state = camera.get("state")
        streams = state.get("streams") if isinstance(state, dict) else None
        for stream in streams if isinstance(streams, list) else []:
            network = stream.get("network") if isinstance(stream, dict) else None
            if isinstance(network, dict):
                rows.append({"camera": camera.get("id"), "stream": stream.get("name"), **network})
    return rows


def network_table(rows: list[dict[str, Any]]) -> Table:
    """One row per copy: its readers, and the packets sent and dropped across them."""
    table = Table(title="Network copies", title_justify="left")
    for column in ("camera", "stream", "status", "readers", "sent", "dropped", "url"):
        table.add_column(column, overflow="fold")
    for row in rows:
        links = [link for link in row.get("connections") or [] if isinstance(link, dict)]
        table.add_row(
            _cell(row.get("camera")),
            _cell(row.get("stream")),
            _cell(row.get("status")),
            _cell(row.get("readers")),
            _cell(sum(int(link.get("sent") or 0) for link in links)),
            _cell(sum(int(link.get("dropped") or 0) for link in links)),
            _cell(row.get("url")),
        )
    return table


__all__ = ["network_rows", "network_table"]
