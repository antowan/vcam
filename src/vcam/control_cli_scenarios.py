"""``vcam scenario``: scenarios on a running engine (capability ``scenarios``)."""

from __future__ import annotations

import json
import time
from collections.abc import Iterator
from contextlib import contextmanager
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
from .control_client_v2 import ControlClientV2
from .scenario import parse_time, show_time

#: How long following a run bears an engine that does not answer.
PATIENCE = 60.0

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
    text = _read(file)
    v2 = connect(config, endpoint, token_file, ca_file).require_v2("scenarios")
    with _handled():
        v2.require("scenarios")
        with _refusals():
            found = v2.check_scenario(text)
    if as_json:
        _emit(found)
    else:
        print_check(found)
    if not found.get("ok"):
        raise typer.Exit(1)


@scenario_app.command("run")
def scenario_run(
    file: Annotated[Path, typer.Argument(help="The scenario file (YAML).")],
    detach: Annotated[
        bool, typer.Option("--detach", help="Start the run and return; the engine goes on.")
    ] = False,
    config: ConfigOption = None,
    endpoint: EndpointOption = None,
    token_file: TokenFileOption = None,
    ca_file: CaFileOption = None,
    as_json: JsonOption = False,
) -> None:
    """Run a scenario on the engine, and follow it to its end.

    The engine runs it: Ctrl-C stops following, not the run. Exits with 1 when
    the scenario was refused, did not run to its end, or a step failed.
    """
    text = _read(file)
    v2 = connect(config, endpoint, token_file, ca_file).require_v2("scenarios")
    with _handled():
        v2.require("scenario-runs")
        with _refusals():
            run = v2.start_run(text)
        if not detach:
            if not as_json:
                console.print(f"run {run['id']} started; Ctrl-C stops following, not the run")
                if names := _names([*run.get("rewinds", []), *run.get("restarts", [])]):
                    console.print(f"getting ready, these streams start again first: {names}")
            try:
                run = _follow(v2, run, quiet=as_json)
            except KeyboardInterrupt:
                console.print(f"still running; end it with `vcam scenario stop {run['id']}`")
                raise typer.Exit(130) from None
    if as_json:
        _emit(run)
    elif detach:
        console.print(f"run {run['id']} started")
    else:
        print_run(run)
    if not detach and not _went_well(run):
        raise typer.Exit(1)


@scenario_app.command("status")
def scenario_status(
    run_id: Annotated[
        str | None, typer.Argument(help="The run; the latest one if left out.")
    ] = None,
    config: ConfigOption = None,
    endpoint: EndpointOption = None,
    token_file: TokenFileOption = None,
    ca_file: CaFileOption = None,
    as_json: JsonOption = False,
) -> None:
    """Show a run: the steps that fired so far, and when each one ended."""
    v2 = connect(config, endpoint, token_file, ca_file).require_v2("scenarios")
    with _handled():
        v2.require("scenario-runs")
        run = v2.run(run_id or _latest(v2))
    if as_json:
        _emit(run)
        return
    for moment in _moments(run):
        _print_moment(run, *moment)
    print_run(run)


@scenario_app.command("stop")
def scenario_stop(
    run_id: Annotated[
        str | None, typer.Argument(help="The run; the latest one if left out.")
    ] = None,
    config: ConfigOption = None,
    endpoint: EndpointOption = None,
    token_file: TokenFileOption = None,
    ca_file: CaFileOption = None,
    as_json: JsonOption = False,
) -> None:
    """End a run now; every stream it acted on comes back.

    Exits with 1 when the engine is too busy to have brought them all back yet.
    """
    v2 = connect(config, endpoint, token_file, ca_file).require_v2("scenarios")
    with _handled():
        v2.require("scenario-runs")
        run = v2.stop_run(run_id or _latest(v2))
    _emit(run) if as_json else print_run(run)
    if run["finished_at"] is None:
        raise _fail(
            "the run is ending, but not every stream is back yet: "
            f"see `vcam scenario status {run['id']}`"
        )


@scenario_app.command("list")
def scenario_list(
    config: ConfigOption = None,
    endpoint: EndpointOption = None,
    token_file: TokenFileOption = None,
    ca_file: CaFileOption = None,
    as_json: JsonOption = False,
) -> None:
    """List the runs that are kept, the latest first."""
    v2 = connect(config, endpoint, token_file, ca_file).require_v2("scenarios")
    with _handled():
        v2.require("scenario-runs")
        runs = v2.runs()
    if as_json:
        _emit({"runs": runs})
        return
    table = Table("run", "scenario", "started", "status", "lasted", box=None)
    for run in runs:
        started = time.strftime("%Y-%m-%d %H:%M:%S", time.localtime(run["started_at"]))
        name, lasted = escape(str(run["scenario"])), show_time(run["elapsed"])
        table.add_row(run["id"], name, started, run["status"], lasted)
    console.print(table)


@scenario_app.command("note")
def scenario_note(
    text: Annotated[str, typer.Argument(help="What you saw.")],
    run_id: Annotated[
        str | None, typer.Option("--run", help="The run; the latest one if left out.")
    ] = None,
    at: Annotated[
        str | None, typer.Option("--at", help="When, from the start of the run; now if left out.")
    ] = None,
    config: ConfigOption = None,
    endpoint: EndpointOption = None,
    token_file: TokenFileOption = None,
    ca_file: CaFileOption = None,
) -> None:
    """Note what you saw in the record of a run, with its time."""
    try:
        seconds = None if at is None else parse_time(at)
    except ValueError as exc:
        raise _fail(str(exc)) from exc
    v2 = connect(config, endpoint, token_file, ca_file).require_v2("scenarios")
    with _handled():
        v2.require("run-records")
        note = v2.add_note(run_id or _latest(v2), text, at=seconds)
    console.print(f"noted at {show_time(note['at'])}")


@scenario_app.command("record")
def scenario_record(
    run_id: Annotated[
        str | None, typer.Argument(help="The run; the latest one if left out.")
    ] = None,
    samples: Annotated[
        Path | None,
        typer.Option("--samples", help="Also write the measures to this file, one JSON a line."),
    ] = None,
    config: ConfigOption = None,
    endpoint: EndpointOption = None,
    token_file: TokenFileOption = None,
    ca_file: CaFileOption = None,
) -> None:
    """Print all that is kept of a run, as JSON."""
    v2 = connect(config, endpoint, token_file, ca_file).require_v2("scenarios")
    with _handled():
        v2.require("run-records")
        run_id = run_id or _latest(v2)
        record = v2.run_record(run_id)
        if samples is not None:
            try:
                with samples.open("w", encoding="utf-8") as file:
                    for sample in v2.run_samples(run_id):
                        file.write(json.dumps(sample, separators=(",", ":")) + "\n")
            except OSError as exc:
                raise _fail(f"cannot write {samples}: {exc.strerror}") from exc
    _emit(record)


@scenario_app.command("delete")
def scenario_delete(
    run_id: Annotated[str, typer.Argument(help="The run.")],
    config: ConfigOption = None,
    endpoint: EndpointOption = None,
    token_file: TokenFileOption = None,
    ca_file: CaFileOption = None,
) -> None:
    """Delete a run that is over, with its measures."""
    v2 = connect(config, endpoint, token_file, ca_file).require_v2("scenarios")
    with _handled():
        v2.require("run-records")
        v2.delete_run(run_id)
    console.print(f"run {escape(run_id)} deleted")


def _read(file: Path) -> str:
    try:
        return file.read_text(encoding="utf-8")
    except (OSError, UnicodeDecodeError) as exc:
        raise _fail(f"cannot read {file}: {getattr(exc, 'strerror', None) or exc}") from exc


@contextmanager
def _refusals() -> Iterator[None]:
    """Print why a scenario is refused, one reason a line."""
    try:
        yield
    except ControlClientError as exc:
        if exc.code not in {"validation_failed", "scenario_refused"}:
            raise
        raise _fail(_refusal(exc)) from exc


def _latest(v2: ControlClientV2) -> str:
    runs = v2.runs()
    if not runs:
        raise _fail("no run is kept")
    return str(runs[0]["id"])


def _follow(v2: ControlClientV2, run: dict[str, Any], *, quiet: bool) -> dict[str, Any]:
    """Print each step as it starts and ends, until the run is over."""
    told: set[tuple[int, str]] = set()
    while True:
        for moment in _moments(run):
            if moment[1:] not in told and not quiet:
                _print_moment(run, *moment)
            told.add(moment[1:])
        if run["finished_at"] is not None:
            return run
        time.sleep(1)
        run = _look(v2, run["id"])


def _look(v2: ControlClientV2, run_id: str) -> dict[str, Any]:
    """The run as it is now; an engine that does not answer gets ``PATIENCE`` seconds."""
    deadline = time.monotonic() + PATIENCE
    while True:
        try:
            return v2.run(run_id)
        except ControlClientError as exc:
            if exc.status is not None and exc.status < 500:
                raise
            if time.monotonic() >= deadline:
                raise _fail(
                    f"{exc}; the run may still be going: `vcam scenario status {run_id}`"
                ) from exc
        time.sleep(1)


def _moments(run: dict[str, Any]) -> list[tuple[float, int, str]]:
    """What happened, in time: when, to which firing, and ``started``, ``ended`` or ``failed``."""
    moments = []
    for number, firing in enumerate(_rows(run.get("firings"))):
        if firing["started_at"] is not None:
            moments.append((firing["started_at"], number, "started"))
        elif firing["error"]:
            moments.append((firing["at"], number, "failed"))
        if firing["ended_at"] is not None:
            moments.append((firing["ended_at"], number, "ended"))
    return sorted(moments)


def _print_moment(run: dict[str, Any], at: float, number: int, phase: str) -> None:
    firing = run["firings"][number]
    step = run["steps"][firing["step"]]
    ended = phase == "ended"
    error = firing["end_error" if ended else "error"]
    console.print(
        f"{show_time(at)}  step {firing['step'] + 1}: {'end of ' if ended else ''}{step['action']} "
        + escape(", ".join(step["targets"]))
        + (f" [red]failed: {escape(error)}[/]" if error else "")
    )


def _failed(firing: dict[str, Any]) -> bool:
    return bool(firing["error"] or firing["end_error"])


def _went_well(run: dict[str, Any]) -> bool:
    return (
        run["status"] == "completed" and not run["error"] and not any(map(_failed, run["firings"]))
    )


def print_run(run: dict[str, Any]) -> None:
    firings = _rows(run.get("firings"))
    fired = sum(firing["started_at"] is not None for firing in firings)
    failed = sum(map(_failed, firings))
    console.print(
        f"{escape(str(run['scenario']))} {run['status']} after {show_time(run['elapsed'])} of "
        f"{show_time(run['duration'])}: {fired} of {len(firings)} steps fired"
        + (f", {failed} failed" if failed else "")
        + (f"; [red]{escape(run['error'])}[/]" if run["error"] else "")
    )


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
        if rewinds := _names(found.get("rewinds", [])):
            console.print(
                "As the run starts, these streams start again from the start of their file: "
                f"{rewinds}"
            )
        if restarts := _names(found.get("restarts", [])):
            console.print(
                "To get ready for the picture effects, these streams start again as the run "
                f"starts, and once more as it ends: {restarts}"
            )
        return
    console.print(f"{name} ({duration}) cannot run on this engine:")
    for problem in problems:
        console.print(f"  - {escape(_where(problem))}: {escape(problem['message'])}")


def _names(streams: list[object]) -> str:
    return escape(", ".join(dict.fromkeys(map(str, streams))))


def _refusal(exc: ControlClientError) -> str:
    """Every reason why the file is not a scenario, one a line."""
    lines = [str(exc)]
    for error in _rows(exc.details.get("errors") or exc.details.get("problems")):
        where = _where(error, field=exc.code == "validation_failed")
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
