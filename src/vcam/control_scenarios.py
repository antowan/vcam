"""Scenarios on a running engine, for the control API v2 (capability ``scenarios``)."""

from __future__ import annotations

from typing import Any

import yaml
from pydantic import ValidationError

from .control import ControlError, Controller
from .control_v2 import validation_errors
from .model_v2 import CameraV2, StreamSpec
from .scenario import Scenario, check, parse_scenario


def _parse(text: str) -> Scenario:
    try:
        return parse_scenario(text)
    except ValidationError as exc:
        errors = validation_errors(exc)
    except (yaml.YAMLError, ValueError, RecursionError):
        # ValueError: a date that does not exist, which YAML reads by itself.
        errors = [{"path": "", "code": "yaml", "message": "invalid YAML"}]
    raise ControlError(422, "validation_failed", "the scenario is invalid", {"errors": errors})


def check_scenario(controller: Controller, text: str) -> dict[str, Any]:
    """What the scenario would do on the engine's cameras as they are now."""
    scenario = _parse(text)
    views = controller.v2_views()[0]

    def status(camera: CameraV2, stream: StreamSpec, copy: bool) -> str:
        state = views.stream_state(camera, stream)
        # A copy goes on running while its stream is down, with nothing to send.
        if copy and state["status"] == "running":
            return str(state["network"]["status"])
        return str(state["status"])

    return check(scenario, views.stack, status)
