"""Canonical component policy for reference-to-current planning joint checks."""

from __future__ import annotations

import math
from dataclasses import dataclass
from typing import Any

from fastsim.plan import join_path

PLANNING_CAPTURE_TOLERANCES_PARAM = "planning_capture_tolerances"
_DEFAULT_TOLERANCE = 0.001
_UNIT_FIELDS = {"rad": "angular_rad", "m": "linear_m"}


@dataclass(frozen=True, slots=True)
class CaptureToleranceProblem:
    """Layer-neutral validation result, adapted to compiler diagnostics above."""

    code: str
    message: str
    path: str


def compile_planning_capture_tolerances(
    params: dict[str, Any],
    *,
    entity_kind: str,
    component_semantics: dict[str, Any],
    component_config_schema: dict[str, Any],
    path: str,
    diagnostics: list[CaptureToleranceProblem],
) -> dict[str, Any] | None:
    """Validate a declared robot/object policy; catalog binding validates again.

    Values use SI angle or joint position units, not end-effector displacement. Zero means
    exact comparison. No backend import, global policy, or implicit robot match.
    """
    if PLANNING_CAPTURE_TOLERANCES_PARAM not in params:
        return None
    profile_path = join_path(path, PLANNING_CAPTURE_TOLERANCES_PARAM)
    start = len(diagnostics)

    def invalid(code: str, message: str, suffix: tuple[str, ...] = ()) -> None:
        diagnostic_path = profile_path
        for segment in suffix:
            diagnostic_path = join_path(diagnostic_path, segment)
        diagnostics.append(CaptureToleranceProblem(code=code, message=message, path=diagnostic_path))

    properties = component_config_schema.get("properties")
    if not (
        component_config_schema.get("type") == "object"
        and type(properties) is dict
        and PLANNING_CAPTURE_TOLERANCES_PARAM in properties
    ):
        invalid(
            "PLANNING_CAPTURE_TOLERANCES_SCHEMA_DECLARATION_REQUIRED",
            "component config_schema must explicitly declare properties.planning_capture_tolerances",
        )
    if entity_kind not in {"robot", "object"}:
        invalid("PLANNING_CAPTURE_TOLERANCES_ROBOT_REQUIRED", "planning_capture_tolerances requires a robot or object")
    profile = params[PLANNING_CAPTURE_TOLERANCES_PARAM]
    if type(profile) is not dict:
        invalid(
            "PLANNING_CAPTURE_TOLERANCES_MAPPING_REQUIRED", "planning_capture_tolerances must be a non-null mapping"
        )
        return None
    allowed = {"angular_rad"} if entity_kind == "object" else {"angular_rad", "linear_m", "joints"}
    for name in sorted(set(profile) - allowed):
        invalid("UNKNOWN_PLANNING_CAPTURE_TOLERANCE_FIELD", "unsupported planning capture tolerance field", (name,))

    def number(value: object, suffix: tuple[str, ...]) -> float | None:
        try:
            result = float(value) if type(value) in (int, float) else math.nan
        except (ValueError, OverflowError):
            result = math.nan
        if not math.isfinite(result) or result < 0.0:
            invalid(
                "PLANNING_CAPTURE_TOLERANCE_NUMBER_INVALID",
                "planning capture tolerance must be a finite nonnegative number; bool is not a number",
                suffix,
            )
            return None
        return 0.0 if result == 0.0 else result

    if entity_kind == "object":
        angle = number(profile.get("angular_rad", _DEFAULT_TOLERANCE), ("angular_rad",))
        return {"angular_rad": angle} if len(diagnostics) == start else None

    result: dict[str, Any] = {
        name: number(profile.get(name, _DEFAULT_TOLERANCE), (name,)) for name in ("angular_rad", "linear_m")
    }
    overrides = profile.get("joints", {})
    if type(overrides) is not dict:
        invalid("PLANNING_CAPTURE_TOLERANCES_JOINTS_MAPPING_REQUIRED", "joints must be a non-null mapping", ("joints",))
        return None
    declared = component_semantics.get("joints")
    if type(declared) is not list or not declared or any(type(name) is not str or not name for name in declared):
        invalid(
            "PLANNING_CAPTURE_TOLERANCES_JOINT_DECLARATION_REQUIRED",
            "configured robot requires non-empty component semantics.joints",
        )
        declared = []
    declared_names = set(declared)
    units = component_semantics.get("joint_units")
    if "joint_units" in component_semantics and (
        type(units) is not dict
        or set(units) != declared_names
        or any(type(unit) is not str or unit not in _UNIT_FIELDS for unit in units.values())
    ):
        invalid(
            "PLANNING_CAPTURE_TOLERANCES_JOINT_UNITS_INVALID",
            "declared joint_units must cover every joint exactly using rad or m",
        )
        units = None
    compiled_joints: dict[str, dict[str, float]] = {}
    for name, override in sorted(overrides.items(), key=lambda item: str(item[0])):
        if type(name) is not str or not name:
            invalid(
                "PLANNING_CAPTURE_TOLERANCE_JOINT_NAME_INVALID", "joint names must be non-empty strings", ("joints",)
            )
            continue
        suffix = ("joints", name)
        if name not in declared_names:
            invalid(
                "PLANNING_CAPTURE_TOLERANCE_JOINT_NOT_FOUND", "joint is absent from component semantics.joints", suffix
            )
        if type(override) is not dict or set(override) not in ({"angular_rad"}, {"linear_m"}):
            invalid(
                "PLANNING_CAPTURE_TOLERANCE_JOINT_SHAPE_INVALID",
                "each joint override requires exactly one of angular_rad or linear_m",
                suffix,
            )
            continue
        field = next(iter(override))
        if type(units) is dict and name in units and _UNIT_FIELDS.get(units[name]) != field:
            invalid(
                "PLANNING_CAPTURE_TOLERANCE_JOINT_UNIT_MISMATCH",
                "joint override must match the declared rad or m position unit",
                (*suffix, field),
            )
        value = number(override[field], (*suffix, field))
        if value is not None:
            compiled_joints[name] = {field: value}
    result["joints"] = compiled_joints
    return result if len(diagnostics) == start else None


def validate_locked_planning_capture_tolerances(
    params: dict[str, Any],
    *,
    entity_kind: str,
    component_semantics: dict[str, Any],
    component_config_schema: dict[str, Any],
    path: str,
) -> tuple[str, ...]:
    """Reject hand-constructed/rehashed Plans that bypass canonical compilation."""
    diagnostics: list[CaptureToleranceProblem] = []
    canonical = compile_planning_capture_tolerances(
        params,
        entity_kind=entity_kind,
        component_semantics=component_semantics,
        component_config_schema=component_config_schema,
        path=path,
        diagnostics=diagnostics,
    )
    problems = [f"{item.code} [{item.path}]: {item.message}" for item in diagnostics]
    actual = params.get(PLANNING_CAPTURE_TOLERANCES_PARAM)
    if canonical is not None and not _exact_canonical(actual, canonical):
        problems.append(
            f"{path}.planning_capture_tolerances must use canonical fields, defaults, and floating-point values"
        )
    return tuple(problems)


def _exact_canonical(actual: Any, canonical: Any) -> bool:
    if type(actual) is not type(canonical):
        return False
    if type(canonical) is dict:
        return set(actual) == set(canonical) and all(
            _exact_canonical(actual[key], value) for key, value in canonical.items()
        )
    return bool(actual == canonical)
