from dataclasses import replace

import pytest

from fastsim.integrations.unirobosim.projection import project_execution_plan
from fastsim.plan import content_digest, freeze, thaw
from fastsim.runtime import RuntimeInvariantError


def _with_profile(plan, profile):
    component = replace(
        plan.components[0],
        config_schema=freeze(
            {
                "type": "object",
                "properties": {"planning_capture_tolerances": {}},
                "additionalProperties": False,
            }
        ),
    )
    entities = thaw(plan.entities)
    entity = next(iter(entities.values()))
    entity["params"] = {"planning_capture_tolerances": profile}
    plan = replace(plan, components=(component,), entities=freeze(entities))
    return replace(plan, digest=content_digest(plan.to_dict(include_digest=False, portable=True)))


@pytest.mark.parametrize("backend", ["isaaclab", "mujoco", "pybullet"])
def test_robot_capture_policy_is_accepted_but_not_lowered_into_physics(plan_factory, backend):
    original = plan_factory(backend=backend)
    baseline = project_execution_plan(original)
    profile = {"angular_rad": 0.005236, "linear_m": 0.001, "joints": {"panda_joint1": {"angular_rad": 0.004}}}
    projected = project_execution_plan(_with_profile(original, profile))
    assert projected.world_spec.entities == baseline.world_spec.entities
    assert projected.world_spec.physics == baseline.world_spec.physics
    assert projected.world_spec.requirements == baseline.world_spec.requirements


@pytest.mark.parametrize(
    "profile",
    [
        {"angular_rad": 0.005236},
        {"angular_rad": 0.005236, "linear_m": 0, "joints": {}},
        {"angular_rad": 0.005236, "linear_m": 0.001, "joints": {"panda_joint1": {"linear_m": 0.004}}},
        {"angular_rad": 0.005236, "linear_m": 0.001, "joints": {"missing": {"angular_rad": 0.004}}},
    ],
)
def test_projection_rejects_bypassed_canonical_validation(plan_factory, profile):
    with pytest.raises(RuntimeInvariantError, match="planning_capture_tolerances"):
        project_execution_plan(_with_profile(plan_factory(), profile))


@pytest.mark.parametrize("backend", ["isaaclab", "mujoco", "pybullet"])
def test_object_angle_policy_does_not_change_physics(plan_factory, backend):
    original = plan_factory(backend=backend, entity_kind="object", entity_id="objects.plate",
                            joint_names=(), joint_units={}, groups={})
    component = replace(original.components[0], requested="object://plate", identity="object://plate",
                        kind="object", semantics=freeze({}))
    entities = thaw(original.entities)
    entity = entities["objects.plate"]
    entity["component"]["identity"] = component.identity
    entity["semantics"] = {}
    entity["initial_state"] = {}
    scene = {"objects": {"plate": entity}}
    scenario = replace(original.scenario, scene=freeze(scene), digest=content_digest({
        "schema": original.scenario.schema, "scene": scene, "behavior": None, "evaluation": None}))
    original = replace(original, components=(component,), entities=freeze(entities), scenario=scenario,
                       control=freeze({"default_robot": None, "precedence": []}))
    original = replace(original, digest=content_digest(original.to_dict(include_digest=False, portable=True)))
    baseline = project_execution_plan(original)
    projected = project_execution_plan(_with_profile(original, {"angular_rad": 0.005236}))
    assert projected.world_spec.entities == baseline.world_spec.entities
    assert projected.world_spec.physics == baseline.world_spec.physics
    assert projected.world_spec.requirements == baseline.world_spec.requirements
