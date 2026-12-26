"""``vcam camera refuse``, ``fail-auth`` and ``accept``: new readers, turned away for a while."""

from __future__ import annotations

from collections.abc import Callable
from typing import Annotated, Any, Literal

import typer

from .control_cli import (
    CaFileOption,
    ConfigOption,
    EndpointOption,
    JsonOption,
    TokenFileOption,
    WaitOption,
    _fail,
    _find_camera_v2,
    _handled,
    _report_change,
    camera_app,
    connect,
)
from .control_client_v2 import ControlClientV2
from .scenario import parse_time, show_time

CameraArgument = Annotated[str, typer.Argument(help="Camera ID or name.")]
StreamOption = Annotated[
    str | None, typer.Option("--stream", help="This stream only; every stream by default.")
]
ForOption = Annotated[str, typer.Option("--for", help="How long: 30s, 5m, 00:05:00.")]


def _act(
    name: str,
    verb: str,
    act: Callable[[ControlClientV2, str], dict[str, Any]],
    options: tuple[Any, Any, Any, Any],
    as_json: bool,
) -> None:
    remote = connect(*options)
    v2 = remote.require_v2("reader-faults")
    camera_id = str(_find_camera_v2(remote, name, None)["id"])
    with _handled():
        result = act(v2, camera_id)
    _report_change(remote, result, f"{verb} {camera_id}", dry_run=False, as_json=as_json)


def _turn_away(how: Literal["refuse", "fail-auth"], summary: str) -> None:
    def command(
        name: CameraArgument,
        duration: ForOption,
        stream: StreamOption = None,
        config: ConfigOption = None,
        endpoint: EndpointOption = None,
        token_file: TokenFileOption = None,
        ca_file: CaFileOption = None,
        wait: WaitOption = True,
        as_json: JsonOption = False,
    ) -> None:
        try:
            seconds = parse_time(duration)
        except ValueError as exc:
            raise _fail(str(exc), 2) from None
        _act(
            name,
            f"for {show_time(seconds)}, {how}",
            lambda v2, camera_id: v2.turn_readers_away(
                camera_id, how, seconds, stream=stream, wait=wait
            ),
            (config, endpoint, token_file, ca_file),
            as_json,
        )

    command.__doc__ = summary
    camera_app.command(how)(command)


_turn_away(
    "refuse",
    "Refuse new readers for a while (503); those connected go on.\n\n"
    "On the faulted copy of a stream, or on a stream served as captured.",
)
_turn_away("fail-auth", "Answer new readers 401 for a while; those connected go on.")


@camera_app.command("accept")
def accept(
    name: CameraArgument,
    stream: StreamOption = None,
    config: ConfigOption = None,
    endpoint: EndpointOption = None,
    token_file: TokenFileOption = None,
    ca_file: CaFileOption = None,
    wait: WaitOption = True,
    as_json: JsonOption = False,
) -> None:
    """Take new readers again: ends `refuse` and `fail-auth` before their time."""
    _act(
        name,
        "accept readers of",
        lambda v2, camera_id: v2.accept_readers(camera_id, stream=stream, wait=wait),
        (config, endpoint, token_file, ca_file),
        as_json,
    )
