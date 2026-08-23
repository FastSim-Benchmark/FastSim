from __future__ import annotations

from dataclasses import replace

import pytest

import fastsim.integrations.unirobosim.projection as projection_module
from fastsim.integrations.unirobosim.projection import project_execution_plan
from fastsim.plan import ExecutionPlan, content_digest, freeze, thaw
from fastsim.runtime import RuntimeInvariantError


def _entries() -> dict[str, object]:
    return {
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
            "source": {"kind": "joint", "name": "panda_joint7"},
        },
        "tool_center": {
            "kind": "tool",
            "owner_link": None,
            "source": {"kind": "native_named", "name": "tool center"},
        },
    }


def _seal(plan: ExecutionPlan) -> ExecutionPlan:
    return replace(plan, digest=content_digest(plan.to_dict(include_digest=False, portable=True)))


def _with_planning_frames(plan: ExecutionPlan, entries: dict[str, object] | None = None) -> ExecutionPlan:
    entity_id = "robots.franka"
    semantics = thaw(plan.components[0].semantics)
    semantics["links"] = ["base", "wrist"]
    semantics["planning_frames"] = {
        "schema": "fastsim-planning-frames/2",
        "entries": _entries() if entries is None else entries,
    }
    component = replace(plan.components[0], semantics=freeze(semantics))
    entities = thaw(plan.entities)
    entities[entity_id]["semantics"] = semantics
    scenario_scene = thaw(plan.scenario.scene)
    scenario_scene["robots"]["franka"]["semantics"] = semantics
    scenario = replace(
        plan.scenario,
        scene=freeze(scenario_scene),
        digest=content_digest(
            {
                "behavior": None,
                "evaluation": None,
                "scene": scenario_scene,
                "schema": plan.scenario.schema,
            }
        ),
    )
    return _seal(replace(plan, components=(component,), entities=freeze(entities), scenario=scenario))


def _with_planning_reader(plan: ExecutionPlan) -> ExecutionPlan:
    plugin = {
        "access": {"services": ["frame.query", "planning.capture", "scene.geometry", "scene.query"]},
        "bindings": {},
        "component": {
            "identity": "plugin://test/planning-reader",
            "manifest_sha256": "d" * 64,
            "variant": "*",
            "version": "1.0.0",
        },
        "config": {},
        "requirements": {"services": ["frame.query", "planning.capture", "scene.geometry", "scene.query"]},
        "role": "data_consumer",
        "session": {},
    }
    return _seal(replace(plan, plugins=freeze({"reader": plugin})))


def test_planning_demand_projects_v2_declarations_with_selected_asset_sha(plan_factory) -> None:
    plan = _with_planning_reader(_with_planning_frames(plan_factory(backend="isaaclab")))

    projection = project_execution_plan(plan)
    entity = next(item for item in projection.world_spec.entities if item.path.value == "/robots/franka")
    declarations = entity.metadata.to_dict()["planning_frame_declarations"]

    assert declarations == {
        "schema": "unirobosim.planning-frame-declarations/v2",
        "component_sha256": plan.components[0].resources[0].sha256,
        "entries": [
            {
                "name": name,
                "owner_link": entry["owner_link"],
                "source": entry["source"],
            }
            for name, entry in sorted(_entries().items())
        ],
    }
    assert declarations["component_sha256"] != plan.components[0].manifest_sha256


def test_no_planning_demand_does_not_parse_or_project_declarations(plan_factory, monkeypatch) -> None:
    plan = _with_planning_frames(plan_factory(backend="isaaclab"))

    def forbidden(*args, **kwargs):
        raise AssertionError("planning declaration parsing is demand-only")

    monkeypatch.setattr(projection_module, "_planning_frame_declarations", forbidden)
    projection = project_execution_plan(plan)

    assert projection.planning_reads_demanded is False
    assert all("planning_frame_declarations" not in entity.metadata for entity in projection.world_spec.entities)


def test_legacy_semantics_frames_are_never_promoted_to_planning_authority(plan_factory) -> None:
    plan = plan_factory(backend="isaaclab")
    semantics = thaw(plan.components[0].semantics)
    semantics["frames"] = ["gripper_center"]
    component = replace(plan.components[0], semantics=freeze(semantics))
    entities = thaw(plan.entities)
    entities["robots.franka"]["semantics"] = semantics
    candidate = _with_planning_reader(_seal(replace(plan, components=(component,), entities=freeze(entities))))

    projection = project_execution_plan(candidate)

    assert all("planning_frame_declarations" not in entity.metadata for entity in projection.world_spec.entities)


def test_forged_locked_declaration_fails_closed_in_projection(plan_factory) -> None:
    entries = _entries()
    entries["gripper_center"]["source"]["name"] = "missing_link"
    plan = _with_planning_reader(_with_planning_frames(plan_factory(backend="isaaclab"), entries))

    with pytest.raises(RuntimeInvariantError, match="source link is unknown"):
        project_execution_plan(plan)


def test_forged_explicit_null_declaration_fails_closed_in_projection(plan_factory) -> None:
    plan = plan_factory(backend="isaaclab")
    semantics = thaw(plan.components[0].semantics)
    semantics["planning_frames"] = None
    component = replace(plan.components[0], semantics=freeze(semantics))
    entities = thaw(plan.entities)
    entities["robots.franka"]["semantics"] = semantics
    candidate = _with_planning_reader(_seal(replace(plan, components=(component,), entities=freeze(entities))))

    with pytest.raises(RuntimeInvariantError, match="planning_frames has an invalid locked shape"):
        project_execution_plan(candidate)
