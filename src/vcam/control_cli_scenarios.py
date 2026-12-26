"""``vcam scenario``: scenarios on a running engine (capability ``scenarios``)."""

from __future__ import annotations

from pathlib import Path
from typing import Annotated, Any

import typer
from rich.markup import escape
from rich.table import Table

from .control_cli import (
    CaFileOption,
    ConfigOption,
    EndpointOption,
    JsonOption,
    TokenFileOption,
    _emit,
    _fail,
    _handled,
    _rows,
    connect,
    console,
)
from .control_client import ControlClientError
from .scenario import show_time

scenario_app = typer.Typer(
    no_args_is_help=True,
    help="Work with scenarios: a timeline of faults across the cameras of a running instance.",
)


@scenario_app.command("check")
def scenario_check(
    file: Annotated[Path, typer.Argument(help="The scenario file (YAML).")],
    config: ConfigOption = None,
    endpoint: EndpointOption = None,
    token_file: TokenFileOption = None,
    ca_file: CaFileOption = None,
    as_json: JsonOption = False,
) -> None:
    """Check a scenario against the cameras of the engine; nothing is changed.

    Prints what each step acts on and when. Exits with 1 when the scenario
    could not run, with every reason.
    """
    try:
        text = file.read_text(encoding="utf-8")
    except (OSError, UnicodeDecodeError) as exc:
        raise _fail(f"cannot read {file}: {getattr(exc, 'strerror', None) or exc}") from exc
    v2 = connect(config, endpoint, token_file, ca_file).require_v2("scenarios")
    with _handled():
        v2.require("scenarios")
        try:
            found = v2.check_scenario(text)
        except ControlClientError as exc:
            if exc.code != "validation_failed":
                raise
            raise _fail(_refusal(exc)) from exc
    if as_json:
        _emit(found)
    else:
        print_check(found)
    if not found.get("ok"):
        raise typer.Exit(1)


def print_check(found: dict[str, Any]) -> None:
    table = Table("step", "at", "action", "for", "times", "streams", box=None)
    for number, step in enumerate(_rows(found.get("steps")), 1):
        firings = _rows(step.get("firings"))
        first = firings[0]
        length = first["until"] - first["at"]
        table.add_row(
            str(number),
            show_time(first["at"]),
            escape(str(step["action"])),
            show_time(length) if length else "-",
            str(len(firings)),
            escape(", ".join(step["targets"])) or "-",
        )
    console.print(table)
    name, duration = escape(str(found["scenario"])), show_time(found["duration"])
    problems = _rows(found.get("problems"))
    if not problems:
        console.print(f"{name} ({duration}) can run on this engine")
        return
    console.print(f"{name} ({duration}) cannot run on this engine:")
    for problem in problems:
        console.print(f"  - {escape(_where(problem))}: {escape(problem['message'])}")


def _refusal(exc: ControlClientError) -> str:
    """Every reason why the file is not a scenario, one a line."""
    lines = [str(exc)]
    for error in _rows(exc.details.get("errors")):
        where = _where(error, field=True)
        message = str(error["message"]).removeprefix("Value error, ")
        lines.append(f"  - {where}: {message}" if where else f"  - {message}")
    return "\n".join(lines)


def _where(problem: dict[str, Any], *, field: bool = False) -> str:
    """``step 2`` for ``steps.1.for``, or ``step 2, for``: a person counts from one."""
    parts = str(problem["path"]).split(".")
    if parts[0] != "steps" or len(parts) < 2:
        return ".".join(parts)
    rest = ".".join(parts[2:])
    return f"step {int(parts[1]) + 1}" + (f", {rest}" if field and rest else "")
