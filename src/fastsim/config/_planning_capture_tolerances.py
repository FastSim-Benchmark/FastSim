"""Compiler diagnostic adapter for the shared immutable Plan policy contract."""

from __future__ import annotations

from typing import Any

from fastsim.diagnostics import Diagnostic
from fastsim.plan._planning_capture_tolerances import (
    PLANNING_CAPTURE_TOLERANCES_PARAM as PLANNING_CAPTURE_TOLERANCES_PARAM,
)
from fastsim.plan._planning_capture_tolerances import (
    CaptureToleranceProblem,
)
from fastsim.plan._planning_capture_tolerances import (
    compile_planning_capture_tolerances as _compile_policy,
)
from fastsim.plan._planning_capture_tolerances import (
    validate_locked_planning_capture_tolerances as validate_locked_planning_capture_tolerances,
)


def compile_planning_capture_tolerances(
    params: dict[str, Any],
    *,
    entity_kind: str,
    component_semantics: dict[str, Any],
    component_config_schema: dict[str, Any],
    path: str,
    diagnostics: list[Diagnostic],
) -> dict[str, Any] | None:
    problems: list[CaptureToleranceProblem] = []
    profile = _compile_policy(
        params,
        entity_kind=entity_kind,
        component_semantics=component_semantics,
        component_config_schema=component_config_schema,
        path=path,
        diagnostics=problems,
    )
    diagnostics.extend(Diagnostic(code=item.code, message=item.message, path=item.path) for item in problems)
    return profile
