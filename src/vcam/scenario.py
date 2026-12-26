"""Scenarios: a timeline of faults across cameras, in a file of its own.

See ``docs/scenarios.md``. A scenario names cameras, streams and scenes of the
engine it runs on; it does not describe them. :class:`Scenario` holds what the
file says by itself, and :func:`check` what it means on one engine: the streams
each step acts on, and every reason why the scenario could not run there.
"""

from __future__ import annotations

import re
import zlib
from collections.abc import Callable, Iterable, Iterator
from dataclasses import dataclass, field, replace
from enum import Enum
from typing import Annotated, Any, Literal

import yaml
from pydantic import (
    BaseModel,
    BeforeValidator,
    ConfigDict,
    Field,
    field_validator,
    model_validator,
)

from .errors import ConfigError
from .model_v2 import MEDIA_PATHS_DOC, CameraV2, StackV2, StreamSpec
from .models import CAMERA_NAME_RE
from .netfaults import NetworkFaults, Refusal
from .picture import PictureEffect

MAX_DURATION = 7 * 86_400.0
#: Steps as written, and steps as fired once their repeats are counted.
MAX_STEPS = 1_000
MAX_FIRINGS = 5_000
#: Targets of one step, and of all steps together.
MAX_TARGETS = 1_000
MAX_ALL_TARGETS = 5_000

_CLOCK_RE = re.compile(r"(?:(\d+):)?(\d{1,2}):(\d{1,2}(?:\.\d+)?)")
_UNITS_RE = re.compile(
    r"(?=.)(?:(\d+(?:\.\d+)?)h)?(?:(\d+(?:\.\d+)?)m)?(?:(\d+(?:\.\d+)?)s)?", re.ASCII
)


def parse_time(value: object) -> float:
    """Seconds from ``01:30:00``, ``05:00``, ``1h30m``, ``30s`` or a number.

    YAML itself reads ``10:00:00`` as the number 36000, which is the same time.
    Times are kept to the millisecond, so that those written alike are equal.
    """
    try:
        if isinstance(value, (int, float)) and not isinstance(value, bool):
            return round(float(value), 3)
        if isinstance(value, str) and (seconds := _read_time(value.strip())) is not None:
            return round(seconds, 3)
    except OverflowError:
        pass
    raise ValueError("a time is written 01:30:00, 05:00, 1h30m, 30s or as a number of seconds")


def _read_time(text: str) -> float | None:
    if match := _CLOCK_RE.fullmatch(text):
        hours, minutes, seconds = int(match[1] or 0), int(match[2]), float(match[3])
        return hours * 3600 + minutes * 60 + seconds if minutes < 60 and seconds < 60 else None
    if match := _UNITS_RE.fullmatch(text):
        parts = zip(match.groups(), (3600, 60, 1), strict=True)
        return sum(float(part or 0) * unit for part, unit in parts)
    return None


def show_time(seconds: float) -> str:
    """``01:30:00``, with the fraction of a second when there is one."""
    millis = round(seconds * 1000)
    whole, millis = divmod(millis, 1000)
    text = f"{whole // 3600:02}:{whole // 60 % 60:02}:{whole % 60:02}"
    return f"{text}.{millis:03}" if millis else text


Offset = Annotated[float, BeforeValidator(parse_time), Field(ge=0, le=MAX_DURATION)]
Span = Annotated[float, BeforeValidator(parse_time), Field(ge=1, le=MAX_DURATION)]


class Action(str, Enum):
    """What a step does to its streams, named by what a reader sees."""

    DISCONNECT = "disconnect"
    """The stream ends, and comes back after ``for``."""
    RESTART = "restart"
    """The stream ends and comes back at once, as after a reboot."""
    NETWORK = "network"
    """The faulted copy gets ``faults``."""
    STALL = "stall"
    """The faulted copy's link goes silent; connections stay open."""
    RESET = "reset"
    """The faulted copy's connections are reset, and new ones refused."""
    REFUSE = "refuse"
    """New readers of the faulted copy, or of an exact stream, are refused; the others go on."""
    FAIL_AUTH = "fail-auth"
    """New readers fail to authenticate, on the copy too; the others go on."""
    BLACK = "black"
    """The picture is black; the stream goes on, as in the three actions below."""
    NOISE = "noise"
    """The picture is covered with noise."""
    FREEZE = "freeze"
    """The picture stays as it was."""
    DEGRADE = "degrade"
    """The picture is made of large blocks."""


#: The actions on a stream's faulted copy. The others act on the stream itself.
NETWORK_ACTIONS = frozenset({Action.NETWORK, Action.STALL, Action.RESET})
#: The actions on the new readers of a stream, wherever it is served.
READER_ACTIONS = {Action(refusal.value): refusal for refusal in Refusal}
#: The actions on the picture of a stream, which its publisher has to be ready for.
PICTURE_ACTIONS = {Action(effect.value): effect for effect in PictureEffect}


#: The states of a stream that a run starts again: not one that was stopped, nor one that fails.
#: A `flaky` stream is suspended from time to time.
PLAYING = frozenset({"running", "suspended", "starting", "waiting-for-source"})


class Repeat(BaseModel):
    """Fire a step again ``every`` so often, ``times`` in all."""

    model_config = ConfigDict(extra="forbid")

    every: Span
    times: int | None = Field(
        default=None,
        ge=2,
        le=MAX_FIRINGS,
        strict=True,
        description="How often the step fires in all; as often as fits when unset",
    )


class Step(BaseModel):
    """One action on some streams, at an offset from the start of the run."""

    model_config = ConfigDict(extra="forbid")

    at: Offset
    targets: Literal["all"] | list[str]
    action: Action
    duration: Span | None = Field(
        default=None, alias="for", description="Until the end of the scenario when unset"
    )
    repeat: Repeat | None = None
    faults: NetworkFaults | None = None

    @field_validator("targets", mode="before")
    @classmethod
    def _check_targets(cls, value: object) -> object:
        if value == "all":
            return value
        if not isinstance(value, list) or not value:
            raise ValueError("targets is `all`, or a list of cameras, camera/stream and scenes")
        if len(value) > MAX_TARGETS:
            raise ValueError(f"a step has at most {MAX_TARGETS} targets")
        for target in value:
            if isinstance(target, bool):
                raise ValueError("YAML reads on, off, yes and no as true or false: quote the ID")
            if not isinstance(target, str):
                # Never printed: YAML aliases make a value far larger than its file.
                raise ValueError("a target is text: quote an ID that YAML reads as something else")
            parts = target.split("/")
            if not 1 <= len(parts) <= 2 or not all(map(CAMERA_NAME_RE.fullmatch, parts)):
                raise ValueError(
                    f"{target[:80]!r} is not the ID of a camera or scene, or camera/stream"
                )
        return list(dict.fromkeys(value))

    @model_validator(mode="after")
    def _check_action(self) -> Step:
        if self.action is Action.NETWORK:
            faults = self.faults
            if faults is not None and faults.outage is not None:
                # Its cycle does not start with the step, so no two runs would be alike.
                raise ValueError(
                    "a step takes no `outage`: use the stall or reset action, with `repeat`"
                )
            if faults is None or not faults.shapes_packets:
                raise ValueError("a network step needs `faults`, with at least one fault")
        elif self.faults is not None:
            raise ValueError(f"`faults` goes with the network action, not {self.action.value}")
        if self.action is Action.RESTART and self.duration is not None:
            raise ValueError("a restart has no `for`: the stream comes back at once")
        if self.repeat is not None and self.action is not Action.RESTART:
            if self.duration is None:
                raise ValueError("a step that repeats needs `for`")
            if self.repeat.every <= self.duration:
                raise ValueError("`repeat.every` must be longer than `for`")
        return self


class Scenario(BaseModel):
    """The file: a name, how long a run lasts, and its steps."""

    model_config = ConfigDict(extra="forbid")

    scenario: str
    duration: Span
    seed: int = Field(
        default=0,
        ge=0,
        lt=2**53,
        strict=True,
        description="What the random faults of the steps are drawn from",
    )
    steps: list[Step] = Field(min_length=1, max_length=MAX_STEPS)

    @field_validator("scenario")
    @classmethod
    def _check_name(cls, value: str) -> str:
        if not CAMERA_NAME_RE.fullmatch(value):
            raise ValueError(f"scenario name {value!r} must match [A-Za-z0-9][A-Za-z0-9_.-]*")
        return value

    @model_validator(mode="after")
    def _check_size(self) -> Scenario:
        # Counted before any list is made: `every: 1s` over a week is long.
        if sum(self._count(step) for step in self.steps) > MAX_FIRINGS:
            raise ValueError(f"the steps fire more than {MAX_FIRINGS} times in all")
        if sum(len(step.targets) for step in self.steps if step.targets != "all") > MAX_ALL_TARGETS:
            raise ValueError(f"the steps have more than {MAX_ALL_TARGETS} targets in all")
        return self

    def _count(self, step: Step) -> int:
        if step.repeat is None:
            return 1
        if step.repeat.times is not None:
            return step.repeat.times
        # In milliseconds, which divide without a rest that is only rounding.
        # A restart as the scenario ends would be cut short, so it does not count.
        length = 0.001 if step.action is Action.RESTART else step.duration or 0
        room = round((self.duration - step.at - length) * 1000)
        return max(1, room // round(step.repeat.every * 1000) + 1)

    def faults(self, step: Step, target: str) -> NetworkFaults | None:
        """The faults of ``step`` on ``target``, with a seed: every run loses the same packets.

        It is not that of the other targets and steps, nor does it change as
        steps are added to the file.
        """
        faults = step.faults
        if faults is None or faults.seed is not None:
            return faults
        seed = zlib.crc32(f"{self.seed} {step.at} {target}".encode())
        return faults.model_copy(update={"seed": seed})

    def firings(self, step: Step) -> list[tuple[float, float]]:
        """When ``step`` starts and ends, each time it fires; a restart ends as it starts."""
        if step.action is Action.RESTART:
            length = 0.0
        elif step.duration is None:
            length = max(0.0, self.duration - step.at)
        else:
            length = step.duration
        every = step.repeat.every if step.repeat is not None else 0.0
        starts = [step.at + number * every for number in range(self._count(step))]
        return [(round(start, 3), round(start + length, 3)) for start in starts]


class ScenarioSyntaxError(ConfigError):
    """The text is not YAML, or says one thing twice."""


class _Loader(yaml.SafeLoader):
    """YAML that refuses a key given twice, of which the plain loader keeps the last.

    A step whose ``-`` was forgotten is such a case: it would vanish.
    """

    def compose_mapping_node(self, anchor: Any) -> yaml.MappingNode:
        node = super().compose_mapping_node(anchor)
        seen: set[str] = set()
        for key, _ in node.value:
            if isinstance(key, yaml.ScalarNode):
                if key.value in seen:
                    raise yaml.composer.ComposerError(
                        None, None, f"{key.value[:40]!r} is given twice", key.start_mark
                    )
                seen.add(key.value)
        return node


def parse_scenario(text: str) -> Scenario:
    """Read a scenario file; raises :class:`ScenarioSyntaxError` or ``ValidationError``."""
    try:
        data = yaml.load(text, _Loader)
    except yaml.MarkedYAMLError as exc:
        mark = exc.problem_mark
        where = f" at line {mark.line + 1}, column {mark.column + 1}" if mark else ""
        raise ScenarioSyntaxError(f"invalid YAML{where}: {exc.problem}") from exc
    except yaml.YAMLError as exc:
        raise ScenarioSyntaxError("invalid YAML") from exc
    except RecursionError as exc:
        raise ScenarioSyntaxError("invalid YAML: nested too deeply") from exc
    except (ValueError, LookupError, AttributeError, TypeError, OverflowError) as exc:
        # What the loader raises for a value it recognizes and cannot make.
        raise ScenarioSyntaxError(
            "invalid YAML: a value is not what it looks like, such as a date that does not exist; "
            "quote it"
        ) from exc
    return Scenario.model_validate(data)


@dataclass(frozen=True)
class Problem:
    """Why a scenario cannot run on this engine, and where in the file."""

    path: str
    code: str
    message: str

    def as_dict(self) -> dict[str, str]:
        return dict(self.__dict__)


Target = tuple[str, str]
"""A camera's ID and a stream's name."""


@dataclass(frozen=True)
class PlannedStep:
    """One step of the file: the streams it acts on, and when it starts and ends."""

    action: Action
    targets: list[Target]
    firings: list[tuple[float, float]]

    @property
    def target_names(self) -> list[str]:
        """``gate/main``, as a scenario writes them."""
        return ["/".join(target) for target in self.targets]

    def to_dict(self) -> dict[str, Any]:
        return {
            "action": self.action.value,
            "targets": self.target_names,
            "firings": [{"at": start, "until": end} for start, end in self.firings],
        }


@dataclass(frozen=True)
class Checked:
    """What a scenario does on one engine. It can run there if it has no problem."""

    steps: list[PlannedStep]
    problems: list[Problem]
    restarts: list[str] = field(default_factory=list)
    """The streams that start again as a run starts, to be ready for its picture
    effects, and once more as it ends."""
    rewinds: list[Target] = field(default_factory=list)
    """The streams that play a file, which start again from its beginning as a run starts."""

    @property
    def rewind_names(self) -> list[str]:
        return ["/".join(target) for target in self.rewinds]

    @property
    def effects(self) -> dict[Target, frozenset[PictureEffect]]:
        """The picture effects that each stream has to be ready for."""
        found: dict[Target, set[PictureEffect]] = {}
        for step in self.steps:
            if (effect := PICTURE_ACTIONS.get(step.action)) is not None:
                for target in step.targets:
                    found.setdefault(target, set()).add(effect)
        return {target: frozenset(effects) for target, effects in found.items()}


class _Check:
    """The streams each step acts on, and the problems met on the way."""

    def __init__(
        self,
        scenario: Scenario,
        stack: StackV2,
        status: Callable[[CameraV2, StreamSpec, bool], str],
    ) -> None:
        self.scenario, self.stack, self.status = scenario, stack, status
        self.cameras = {camera.id: camera for camera in stack.cameras}
        self.scenes = {scene.id: scene for scene in stack.scenes}
        self._found: list[tuple[int, Problem]] = []

    def run(self) -> Checked:
        planned = []
        for index, step in enumerate(self.scenario.steps):
            targets = list(dict.fromkeys(self._targets(index, step)))
            self._check_streams(index, step, targets)
            self._check_end(index, step)
            planned.append(targets)
        self._check_overlaps(planned)
        steps = [
            PlannedStep(step.action, targets, self.scenario.firings(step))
            for step, targets in zip(self.scenario.steps, planned, strict=True)
        ]
        # In the order of the file.
        self._found.sort(key=lambda found: found[0])
        checked = Checked(steps, [problem for _, problem in self._found])
        return replace(
            checked, restarts=self._restarts(checked.effects), rewinds=list(self._rewinds())
        )

    def _rewinds(self) -> Iterator[Target]:
        """Those of every camera that plays, targeted or not: the reader may read them all."""
        for camera in self.stack.cameras:
            if camera.enabled and camera.kind in ("file", "capture"):
                for stream in camera.streams:
                    if self.status(camera, stream, False) in PLAYING:
                        yield camera.id, stream.name

    def _restarts(self, targets: Iterable[Target]) -> list[str]:
        """``targets``, with the streams that come from the same programs."""
        names = []
        for camera_id, name in targets:
            camera = self.cameras[camera_id]
            stream = next(item for item in camera.streams if item.name == name)
            names += [f"{camera_id}/{s.name}" for s in self.stack.published_with(camera, stream)]
        return list(dict.fromkeys(names))

    def _problem(self, index: int, field: str, code: str, message: str) -> None:
        self._found.append((index, Problem(f"steps.{index}.{field}", code, message)))

    def _targets(self, index: int, step: Step) -> Iterator[Target]:
        if step.targets == "all":
            enabled = [camera for camera in self.stack.cameras if camera.enabled]
            if not enabled:
                self._problem(index, "targets", "no_target", "no camera is enabled")
            for camera in enabled:
                yield from ((camera.id, stream.name) for stream in camera.streams)
            return
        for position, target in enumerate(step.targets):
            yield from self._resolve(index, f"targets.{position}", target)

    def _resolve(self, index: int, field: str, target: str) -> Iterator[Target]:
        """The streams of one target. A scene stands for its enabled cameras."""
        name, _, stream = target.partition("/")
        if not stream and (scene := self.scenes.get(name)) is not None:
            members = [self.cameras[member] for member in scene.cameras]
            enabled = [camera for camera in members if camera.enabled]
            if not enabled:
                self._problem(index, field, "no_target", f"scene {name!r} has no enabled camera")
            for camera in enabled:
                yield from ((camera.id, item.name) for item in camera.streams)
            return
        found = self.cameras.get(name)
        if found is None:
            kind = "camera" if stream else "camera or scene"
            self._problem(index, field, "unknown_target", f"no {kind} {name!r}")
            return
        names = [item.name for item in found.streams]
        if stream and stream not in names:
            message = f"camera {name!r} has no stream {stream!r}"
            self._problem(index, field, "unknown_target", message)
            return
        if not found.enabled:
            self._problem(index, field, "camera_disabled", f"camera {name!r} is disabled")
            return
        yield from ((name, item) for item in names if not stream or item == stream)

    def _check_streams(self, index: int, step: Step, targets: list[Target]) -> None:
        copy = step.action in NETWORK_ACTIONS
        chosen = set(targets)
        without_copy: list[str] = []
        down: list[str] = []
        fixed: list[str] = []
        for camera_id, name in targets:
            camera = self.cameras[camera_id]
            stream = next(item for item in camera.streams if item.name == name)
            label = f"{camera_id}/{name}"
            refused = step.action is Action.REFUSE and not camera.is_exact(stream)
            if (copy or refused) and stream.network is None:
                without_copy.append(label)
                continue
            if (status := self.status(camera, stream, copy)) != "running":
                down.append(f"{label} ({status})")
            if step.action in PICTURE_ACTIONS and (why := self._fixed_picture(camera, stream)):
                fixed.append(f"{label} ({why})")
            if copy or step.action in PICTURE_ACTIONS or step.action in READER_ACTIONS:
                continue
            others = [
                f"{camera_id}/{other.name}"
                for other in self.stack.published_with(camera, stream)
                if (camera_id, other.name) not in chosen
            ]
            if others:
                self._problem(
                    index,
                    "targets",
                    "published_together",
                    f"{label} cannot stop alone: {', '.join(others)} would stop with it; "
                    "target them too",
                )
        if without_copy:
            message = (
                f"no faulted copy to act on: {', '.join(without_copy)}; "
                "add `network: {}` to the stream"
            )
            self._problem(index, "targets", "no_network_copy", message)
        if fixed:
            message = f"the picture cannot change: {', '.join(fixed)} (see {MEDIA_PATHS_DOC})"
            self._problem(index, "targets", "fixed_picture", message)
        if down:
            what = "faulted copy not running" if copy else "not running"
            self._problem(index, "targets", "not_running", f"{what}: {', '.join(down)}")

    def _fixed_picture(self, camera: CameraV2, stream: StreamSpec) -> str | None:
        """Why no effect can be switched while the stream plays, if that is so."""
        path = self.stack.media_path(camera, stream)
        if path == "clock":
            return "on a clock"
        if path == "capture":
            return "served as captured: target a re-encoded stream"
        # Its stream time runs ahead of the commands.
        return None if camera.sensor(stream.sensor).realtime else "realtime: false"

    def _check_end(self, index: int, step: Step) -> None:
        """A step must fit in the scenario, each time it fires."""
        last = self.scenario.duration
        start, end = self.scenario.firings(step)[-1]
        if step.at >= last:
            message = f"starts at {show_time(step.at)}"
        elif start >= last or end > last:
            message = f"ends at {show_time(end)}"
        else:
            return
        self._problem(index, "at", "too_late", f"{message}; the scenario ends at {show_time(last)}")

    def _check_overlaps(self, planned: list[list[Target]]) -> None:
        """Two steps cannot act on one stream, its faulted copy or its new readers, at one time."""
        fired = sorted(
            (start, end, index)
            for index, step in enumerate(self.scenario.steps)
            for start, end in self.scenario.firings(step)
        )
        busy: dict[tuple[str, Target], tuple[float, float, int]] = {}
        reported: set[tuple[int, int]] = set()
        for start, end, index in fired:
            what = _acts_on(self.scenario.steps[index].action)
            for target in planned[index]:
                before = busy.get((what, target))
                # Steps that touch are fine, but not two that start together.
                if before is not None and (start < before[1] or start == before[0]):
                    pair = (before[2], index)
                    if pair not in reported:
                        reported.add(pair)
                        self._problem(
                            index,
                            "at",
                            "overlap",
                            f"at {show_time(start)}, step {before[2] + 1} still acts on "
                            f"{'/'.join(target)}",
                        )
                if before is None or end >= before[1]:
                    busy[what, target] = (start, end, index)


def _acts_on(action: Action) -> str:
    if action in NETWORK_ACTIONS:
        return "copy"
    return "readers" if action in READER_ACTIONS else "stream"


def check(
    scenario: Scenario,
    stack: StackV2,
    status: Callable[[CameraV2, StreamSpec, bool], str],
) -> Checked:
    """What ``scenario`` does on the cameras of ``stack``, and why it could not run.

    ``status`` gives the status of a stream, or of its faulted copy when its
    last argument is true.
    """
    return _Check(scenario, stack, status).run()
