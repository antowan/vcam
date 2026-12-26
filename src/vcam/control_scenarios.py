"""The scenario routes of the control API v2 (capability ``scenarios``)."""

from __future__ import annotations

from typing import Any

import yaml
from fastapi import APIRouter
from pydantic import Field, ValidationError

from .control import ControlError, Controller
from .control_models import RequestBody
from .control_v2 import validation_errors
from .model_v2 import CameraV2, StreamSpec
from .scenario import Scenario, check, parse_scenario


class ScenarioRequest(RequestBody):
    """A scenario file, as its YAML text (JSON is YAML too)."""

    text: str = Field(min_length=1)


def _parse(text: str) -> Scenario:
    try:
        return parse_scenario(text)
    except ValidationError as exc:
        errors = validation_errors(exc)
    except yaml.YAMLError:
        errors = [{"path": "", "code": "yaml", "message": "invalid YAML"}]
    raise ControlError(422, "validation_failed", "the scenario is invalid", {"errors": errors})


def check_scenario(controller: Controller, text: str) -> dict[str, Any]:
    """What the scenario would do on the engine's cameras as they are now."""
    scenario = _parse(text)
    views = controller.v2_views()[0]

    def status(camera: CameraV2, stream: StreamSpec, copy: bool) -> str:
        state = views.stream_state(camera, stream)
        return str(state["network"]["status"] if copy else state["status"])

    return check(scenario, views.stack, status)


def add_scenario_routes(v2: APIRouter, controller: Controller) -> None:
    @v2.post("/scenarios/check")
    def scenario_check(body: ScenarioRequest) -> dict[str, Any]:
        return check_scenario(controller, body.text)
