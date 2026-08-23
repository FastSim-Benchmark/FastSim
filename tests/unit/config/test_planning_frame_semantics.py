from __future__ import annotations

import copy
from typing import Any

import pytest

from fastsim.diagnostics import ConfigCompileError
from fastsim.plan import thaw


def _planning_semantics() -> dict[str, Any]:
    return {
        "groups": {"arm": ["joint_a", "joint_b"]},
        "joint_units": {"joint_a": "rad", "joint_b": "rad"},
        "joints": ["joint_a", "joint_b"],
        "links": ["base", "wrist"],
        "planning_frames": {
            "schema": "fastsim-planning-frames/2",
            "entries": {
                "camera_rgb": {
                    "kind": "sensor",
                    "owner_link": "wrist",
                    "source": {"kind": "native_named", "name": "Camera RGB"},
                },
                "gripper_center": {
                    "kind": "ee",
                    "owner_link": "wrist",
                    "source": {"kind": "link", "name": "wrist"},
                },
                "joint_axis": {
                    "kind": "reference",
                    "owner_link": "wrist",
                    "source": {"kind": "joint", "name": "joint_b"},
                },
                "tool_center": {
                    "kind": "tool",
                    "owner_link": None,
                    "source": {"kind": "native_named", "name": "tool center"},
                },
            },
        },
    }


def _run() -> dict[str, Any]:
    return {
        "schema": "fastsim/2",
        "name": "planning-frame-lock",
        "backend": "isaaclab",
        "scenario": {"scene": {"robots": {"droid": {"use": "robot://droid"}}}},
    }


def _invalid_declaration_value(semantics: dict[str, Any], field: str, case: str) -> object:
    declared = list(semantics[field])
    if case == "long_unused_name":
        return [*declared, "x" * 513]
    if case == "limit_exceeded":
        return [*declared, *(f"{field}_{index}" for index in range(4_097 - len(declared)))]
    if case == "duplicate":
        return [*declared, declared[-1]]
    if case == "invalid_container":
        return {name: True for name in declared}
    if case == "invalid_member":
        return [*declared, None]
    raise AssertionError(case)


def test_four_kinds_and_three_sources_are_locked_and_digest_stable(component_world) -> None:
    semantics = _planning_semantics()
    component_world.register("robot://droid", "robot", semantics=semantics)

    first = component_world.compiler().compile_mapping(_run()).execution_plan
    second = component_world.compiler().compile_mapping(_run()).execution_plan

    assert first.digest == second.digest
    assert thaw(first.components[0].semantics) == semantics
    assert thaw(first.entities["robots.droid"]["semantics"]) == semantics
    entries = first.components[0].semantics["planning_frames"]["entries"]
    assert {entry["kind"] for entry in entries.values()} == {"ee", "tool", "sensor", "reference"}
    assert {entry["source"]["kind"] for entry in entries.values()} == {"link", "joint", "native_named"}


def test_backend_variant_may_override_only_an_existing_exact_source(component_world) -> None:
    semantics = _planning_semantics()
    component_world.register(
        "robot://droid",
        "robot",
        semantics=semantics,
        variants={
            "isaaclab": {
                "semantics": {
                    "planning_frames": {
                        "entries": {
                            "tool_center": {"source": {"kind": "link", "name": "wrist"}},
                        }
                    }
                }
            }
        },
    )

    plan = component_world.compiler().compile_mapping(_run()).execution_plan
    selected = plan.components[0].semantics["planning_frames"]["entries"]["tool_center"]
    assert selected["kind"] == "tool"
    assert selected["owner_link"] is None
    assert thaw(selected["source"]) == {"kind": "link", "name": "wrist"}


@pytest.mark.parametrize(
    "override",
    [
        {"schema": "fastsim-planning-frames/2", "entries": {}},
        {"entries": {"tool_center": {"kind": "ee", "source": {"kind": "link", "name": "wrist"}}}},
        {"entries": {"tool_center": {"owner_link": "wrist", "source": {"kind": "link", "name": "wrist"}}}},
        {"entries": {"new_frame": {"source": {"kind": "link", "name": "wrist"}}}},
    ],
)
def test_backend_variant_cannot_change_or_introduce_public_intent(component_world, override) -> None:
    with pytest.raises(ConfigCompileError) as caught:
        component_world.register(
            "robot://droid",
            "robot",
            semantics=_planning_semantics(),
            variants={"isaaclab": {"semantics": {"planning_frames": override}}},
        )
    assert any(
        item.code in {"PLANNING_FRAME_VARIANT_INTENT_FORBIDDEN", "UNKNOWN_PLANNING_FRAME_FIELD"}
        for item in caught.value.diagnostics
    )


@pytest.mark.parametrize(
    ("mutate", "code"),
    [
        (lambda value: value["planning_frames"].update({"unknown": True}), "UNKNOWN_PLANNING_FRAME_FIELD"),
        (
            lambda value: value["planning_frames"].update({"schema": "fastsim-planning-frames/1"}),
            "UNSUPPORTED_PLANNING_FRAMES_SCHEMA",
        ),
        (lambda value: value["planning_frames"].update({"entries": []}), "INVALID_PLANNING_FRAMES"),
        (lambda value: value.update({"planning_frames": None}), "INVALID_PLANNING_FRAMES"),
        (
            lambda value: value["planning_frames"]["entries"]["gripper_center"].update({"kind": "handle"}),
            "INVALID_PLANNING_FRAME_KIND",
        ),
        (
            lambda value: value["planning_frames"]["entries"]["gripper_center"].pop("owner_link"),
            "MISSING_PLANNING_FRAME_FIELD",
        ),
        (
            lambda value: value["planning_frames"]["entries"]["gripper_center"].pop("source"),
            "MISSING_PLANNING_FRAME_FIELD",
        ),
        (
            lambda value: value["planning_frames"]["entries"]["gripper_center"]["source"].update({"kind": "sdk_guess"}),
            "INVALID_PLANNING_FRAME_SOURCE_KIND",
        ),
        (
            lambda value: value["planning_frames"]["entries"]["gripper_center"].update({"owner_link": "missing"}),
            "PLANNING_FRAME_OWNER_NOT_FOUND",
        ),
        (
            lambda value: value["planning_frames"]["entries"]["gripper_center"]["source"].update({"name": "missing"}),
            "PLANNING_FRAME_SOURCE_NOT_FOUND",
        ),
        (
            lambda value: value["planning_frames"]["entries"].update(
                {
                    "x" * 513: {
                        "kind": "ee",
                        "owner_link": None,
                        "source": {"kind": "native_named", "name": "x"},
                    }
                }
            ),
            "INVALID_PLANNING_FRAME_NAME",
        ),
    ],
)
def test_invalid_planning_frame_shapes_fail_closed(component_world, mutate, code: str) -> None:
    semantics = copy.deepcopy(_planning_semantics())
    mutate(semantics)
    with pytest.raises(ConfigCompileError) as caught:
        component_world.register("robot://droid", "robot", semantics=semantics)
    assert code in {item.code for item in caught.value.diagnostics}


def test_planning_frame_entry_container_is_bounded(component_world) -> None:
    semantics = _planning_semantics()
    semantics["planning_frames"]["entries"] = {
        f"frame_{index}": {
            "kind": "reference",
            "owner_link": None,
            "source": {"kind": "native_named", "name": f"native {index}"},
        }
        for index in range(4_097)
    }
    with pytest.raises(ConfigCompileError) as caught:
        component_world.register("robot://droid", "robot", semantics=semantics)
    assert "PLANNING_FRAME_LIMIT_EXCEEDED" in {item.code for item in caught.value.diagnostics}


@pytest.mark.parametrize("field", ["links", "joints"])
@pytest.mark.parametrize(
    ("case", "code"),
    [
        ("long_unused_name", "INVALID_PLANNING_FRAME_DECLARATION_NAME"),
        ("limit_exceeded", "PLANNING_FRAME_DECLARATION_LIMIT_EXCEEDED"),
        ("duplicate", "DUPLICATE_PLANNING_FRAME_DECLARATION"),
        ("invalid_container", "INVALID_PLANNING_FRAME_DECLARATIONS"),
        ("invalid_member", "INVALID_PLANNING_FRAME_DECLARATION_NAME"),
    ],
)
def test_base_planning_link_and_joint_declarations_close_to_runtime_limits(
    component_world,
    field: str,
    case: str,
    code: str,
) -> None:
    semantics = _planning_semantics()
    semantics[field] = _invalid_declaration_value(semantics, field, case)

    with pytest.raises(ConfigCompileError) as caught:
        component_world.register("robot://droid", "robot", semantics=semantics)

    matching = [item for item in caught.value.diagnostics if item.code == code]
    assert matching
    assert all(item.path.startswith(f"semantics.{field}") for item in matching)


@pytest.mark.parametrize("field", ["links", "joints"])
@pytest.mark.parametrize(
    ("case", "code"),
    [
        ("long_unused_name", "INVALID_PLANNING_FRAME_DECLARATION_NAME"),
        ("limit_exceeded", "PLANNING_FRAME_DECLARATION_LIMIT_EXCEEDED"),
        ("duplicate", "DUPLICATE_PLANNING_FRAME_DECLARATION"),
        ("invalid_container", "INVALID_PLANNING_FRAME_DECLARATIONS"),
        ("invalid_member", "INVALID_PLANNING_FRAME_DECLARATION_NAME"),
    ],
)
def test_variant_cannot_break_inherited_planning_declaration_closure(
    component_world,
    field: str,
    case: str,
    code: str,
) -> None:
    semantics = _planning_semantics()
    selected_value = _invalid_declaration_value(semantics, field, case)

    with pytest.raises(ConfigCompileError) as caught:
        component_world.register(
            "robot://droid",
            "robot",
            semantics=semantics,
            variants={"isaaclab": {"semantics": {field: selected_value}}},
        )

    matching = [item for item in caught.value.diagnostics if item.code == code]
    assert matching
    assert all(item.path.startswith(f"variants.isaaclab.semantics.{field}") for item in matching)


def test_inline_owner_or_source_closure_rejects_before_resource_resolution(component_world, monkeypatch) -> None:
    calls = 0

    def forbidden_resolve(*args, **kwargs):
        nonlocal calls
        calls += 1
        raise AssertionError("resource resolution must not run")

    monkeypatch.setattr(type(component_world.resolver), "resolve", forbidden_resolve)
    semantics = _planning_semantics()
    semantics["planning_frames"]["entries"]["gripper_center"]["source"]["name"] = "missing"
    run = _run()
    run["scenario"]["scene"]["robots"]["droid"] = {
        "asset": {
            "uri": "/must-not-be-read.urdf",
            "format": "model/vnd.urdf+xml",
            "semantics": semantics,
        }
    }

    with pytest.raises(ConfigCompileError) as caught:
        component_world.compiler().compile_mapping(run)
    assert calls == 0
    assert "PLANNING_FRAME_SOURCE_NOT_FOUND" in {item.code for item in caught.value.diagnostics}


@pytest.mark.parametrize(
    ("field", "case", "code"),
    [
        ("links", "long_unused_name", "INVALID_PLANNING_FRAME_DECLARATION_NAME"),
        ("joints", "invalid_container", "INVALID_PLANNING_FRAME_DECLARATIONS"),
    ],
)
def test_inline_declaration_limits_reject_before_resource_resolution(
    component_world,
    monkeypatch,
    field: str,
    case: str,
    code: str,
) -> None:
    calls = 0

    def forbidden_resolve(*args, **kwargs):
        nonlocal calls
        calls += 1
        raise AssertionError("resource resolution must not run")

    monkeypatch.setattr(type(component_world.resolver), "resolve", forbidden_resolve)
    semantics = _planning_semantics()
    semantics[field] = _invalid_declaration_value(semantics, field, case)
    run = _run()
    run["scenario"]["scene"]["robots"]["droid"] = {
        "asset": {
            "uri": "/must-not-be-read.urdf",
            "format": "model/vnd.urdf+xml",
            "semantics": semantics,
        }
    }

    with pytest.raises(ConfigCompileError) as caught:
        component_world.compiler().compile_mapping(run)

    assert calls == 0
    matching = [item for item in caught.value.diagnostics if item.code == code]
    assert matching
    assert all(item.path.startswith(f"scenario.scene.robots.droid.asset.semantics.{field}") for item in matching)
