from __future__ import annotations

import hashlib
import json
import subprocess
import sys
from collections.abc import Callable
from dataclasses import replace
from pathlib import Path

import pytest

import fastsim.integrations.unirobosim.projection as projection_module
from fastsim.integrations.unirobosim.adapter import _UniRoboSimAdapter
from fastsim.integrations.unirobosim.aliases import ArticulationAssetFormat, backend_alias
from fastsim.integrations.unirobosim.projection import observation_providers, project_execution_plan
from fastsim.integrations.unirobosim.services import PlanControlCapabilities
from fastsim.plan import ExecutionPlan, ResolvedComponent, ResourceRecord, content_digest, freeze, thaw
from fastsim.runtime import RuntimeInvariantError, derive_generation_seed

_MIXED_JOINT_NAMES = (
    "virtual_base_x",
    "virtual_base_y",
    "virtual_base_yaw",
    *(f"left_joint{index}" for index in range(1, 6)),
    *(f"right_joint{index}" for index in range(1, 6)),
)
_MIXED_JOINT_UNITS = {
    joint: ("m" if joint in {"virtual_base_x", "virtual_base_y"} else "rad") for joint in _MIXED_JOINT_NAMES
}
_MIXED_GROUPS = {
    "base": list(_MIXED_JOINT_NAMES[:3]),
    "left_arm": list(_MIXED_JOINT_NAMES[3:8]),
    "right_arm": list(_MIXED_JOINT_NAMES[8:]),
    "whole": list(_MIXED_JOINT_NAMES),
}

_FRESH_PROJECTION_SCRIPT = r"""
import json
import sys

assert sys.dont_write_bytecode

from fastsim.integrations.unirobosim.projection import project_execution_plan
from fastsim.plan import ExecutionPlan, ResolvedComponent, ResourceRecord, ScenarioPlan, freeze

raw = json.load(sys.stdin)
components = tuple(
    ResolvedComponent(
        requested=item["requested"],
        identity=item["identity"],
        version=item["version"],
        kind=item["kind"],
        manifest_sha256=item["manifest_sha256"],
        manifest_source=item["manifest_source"],
        variant=item["variant"],
        capabilities=tuple(item["capabilities"]),
        requires=tuple(item["requires"]),
        semantics=freeze(item["semantics"]),
        defaults=freeze(item["defaults"]),
        config_schema=freeze(item["config_schema"]),
        resources=tuple(ResourceRecord(**resource) for resource in item["resources"]),
    )
    for item in raw["components"]
)
raw_scenario = raw["scenario"]
scenario = ScenarioPlan(
    schema=raw_scenario["schema"],
    source=freeze(raw_scenario["source"]),
    scene=freeze(raw_scenario["scene"]),
    behavior=None if raw_scenario["behavior"] is None else freeze(raw_scenario["behavior"]),
    evaluation=None if raw_scenario["evaluation"] is None else freeze(raw_scenario["evaluation"]),
    digest=raw_scenario["digest"],
)
plan = ExecutionPlan(
    schema=raw["schema"],
    name=raw["name"],
    backend=raw["backend"],
    runtime=freeze(raw["runtime"]),
    scenario=scenario,
    entities=freeze(raw["entities"]),
    control=freeze(raw["control"]),
    plugins=freeze(raw["plugins"]),
    components=components,
    provenance=freeze(raw["provenance"]),
    authoring_sha256=raw["authoring_sha256"],
    effective_sha256=raw["effective_sha256"],
    digest=raw["digest"],
)
projection = project_execution_plan(plan)
normalized = {
    "world_spec": projection.world_spec.to_dict(),
    "id_map": [
        {
            "entity_id": item.entity_id,
            "path": item.path.value,
            "joints": list(item.joint_names),
            "groups": [[name, list(joints)] for name, joints in item.groups],
        }
        for item in projection.articulations
    ],
}
sys.stdout.write(json.dumps(normalized, sort_keys=True, separators=(",", ":")))
"""


def _replace_entities(plan: ExecutionPlan, entities: dict[str, object]) -> ExecutionPlan:
    scene: dict[str, object] = {}
    for entity_id, entity in entities.items():
        if entity_id == "environment":
            scene["environment"] = entity
        else:
            group, name = entity_id.split(".", maxsplit=1)
            scene.setdefault(group, {})[name] = entity
    behavior = None if plan.scenario.behavior is None else thaw(plan.scenario.behavior)
    evaluation = None if plan.scenario.evaluation is None else thaw(plan.scenario.evaluation)
    scenario = replace(
        plan.scenario,
        scene=freeze(scene),
        digest=content_digest(
            {
                "behavior": behavior,
                "evaluation": evaluation,
                "scene": scene,
                "schema": plan.scenario.schema,
            }
        ),
    )
    return replace(plan, scenario=scenario, entities=freeze(entities), digest="")


def _with_resources(plan: ExecutionPlan, resources: tuple[ResourceRecord, ...]) -> ExecutionPlan:
    component = replace(plan.components[0], resources=resources)
    entities = thaw(plan.entities)
    entity_id = next(iter(entities))
    entities[entity_id]["resources"] = [resource.to_scenario_dict() for resource in resources]
    candidate = replace(_replace_entities(plan, entities), components=(component,))
    return replace(candidate, digest=content_digest(candidate.to_dict(include_digest=False, portable=True)))


def _component_for_entity(plan: ExecutionPlan, entity_id: str) -> ResolvedComponent:
    identity = thaw(plan.entities)[entity_id]["component"]
    return next(
        component
        for component in plan.components
        if (
            component.identity,
            component.version,
            component.variant,
            component.manifest_sha256,
        )
        == (
            identity["identity"],
            identity["version"],
            identity["variant"],
            identity["manifest_sha256"],
        )
    )


def _with_component_resources(
    plan: ExecutionPlan,
    entity_id: str,
    resources: tuple[ResourceRecord, ...],
) -> ExecutionPlan:
    selected = _component_for_entity(plan, entity_id)
    selected_key = (
        selected.identity,
        selected.version,
        selected.variant,
        selected.manifest_sha256,
    )
    components = tuple(
        replace(component, resources=resources)
        if (
            component.identity,
            component.version,
            component.variant,
            component.manifest_sha256,
        )
        == selected_key
        else component
        for component in plan.components
    )
    entities = thaw(plan.entities)
    for entity in entities.values():
        identity = entity["component"]
        if (
            identity["identity"],
            identity["version"],
            identity["variant"],
            identity["manifest_sha256"],
        ) == selected_key:
            entity["resources"] = [resource.to_scenario_dict() for resource in resources]
    return _seal_plan(replace(_replace_entities(plan, entities), components=components))


def _three_resources(
    plan: ExecutionPlan,
    entity_id: str,
    tmp_path: Path,
) -> tuple[ResourceRecord, ...]:
    simulation = _component_for_entity(plan, entity_id).resources[0]
    assert simulation.name == "model"
    visual_path = (tmp_path / "visual.obj").resolve()
    visual_content = b"validated-visual-resource"
    visual_path.write_bytes(visual_content)
    collision_path = (tmp_path / "visual_collision.stl").resolve()
    collision_content = b"validated-collision-resource"
    collision_path.write_bytes(collision_content)
    return (
        simulation,
        ResourceRecord(
            name="visual",
            role="visual",
            format="model/obj",
            requested_uri=str(visual_path),
            resolved_uri=visual_path.as_uri(),
            local_path=str(visual_path),
            sha256=hashlib.sha256(visual_content).hexdigest(),
            cache_hit=True,
        ),
        ResourceRecord(
            name="visual_collision",
            role="collision",
            format="model/stl",
            requested_uri=str(collision_path),
            resolved_uri=collision_path.as_uri(),
            local_path=str(collision_path),
            sha256=hashlib.sha256(collision_content).hexdigest(),
            cache_hit=True,
        ),
    )


def _with_three_resources(plan: ExecutionPlan, entity_id: str, tmp_path: Path) -> ExecutionPlan:
    return _with_component_resources(plan, entity_id, _three_resources(plan, entity_id, tmp_path))


def _with_kinematics_resource(
    plan: ExecutionPlan,
    entity_id: str,
    tmp_path: Path,
    *,
    simulation_depends_on_kinematics: bool = False,
) -> ExecutionPlan:
    simulation = _component_for_entity(plan, entity_id).resources[0]
    if simulation_depends_on_kinematics:
        simulation = replace(simulation, dependencies=("kinematics",))
    kinematics_path = (tmp_path / "kinematics.urdf").resolve()
    kinematics_content = b"<robot name='planning-only'/>"
    kinematics_path.write_bytes(kinematics_content)
    kinematics = ResourceRecord(
        name="kinematics",
        role="kinematics",
        format="model/vnd.urdf+xml",
        requested_uri=str(kinematics_path),
        resolved_uri=kinematics_path.as_uri(),
        local_path=str(kinematics_path),
        sha256=hashlib.sha256(kinematics_content).hexdigest(),
        cache_hit=True,
    )
    return _with_component_resources(
        plan,
        entity_id,
        tuple(sorted((kinematics, simulation), key=lambda item: item.name)),
    )


def _with_runtime(plan: ExecutionPlan, **updates: object) -> ExecutionPlan:
    runtime = thaw(plan.runtime)
    runtime.update(updates)
    candidate = replace(plan, runtime=freeze(runtime), digest="")
    return replace(candidate, digest=content_digest(candidate.to_dict(include_digest=False, portable=True)))


def _with_control(plan: ExecutionPlan, **updates: object) -> ExecutionPlan:
    control = thaw(plan.control)
    control.update(updates)
    candidate = replace(plan, control=freeze(control), digest="")
    return replace(candidate, digest=content_digest(candidate.to_dict(include_digest=False, portable=True)))


def _with_entity_field(plan: ExecutionPlan, field: str, value: object) -> ExecutionPlan:
    entities = thaw(plan.entities)
    entity_id = next(iter(entities))
    entities[entity_id][field] = value
    candidate = _replace_entities(plan, entities)
    return replace(candidate, digest=content_digest(candidate.to_dict(include_digest=False, portable=True)))


def _seal_plan(plan: ExecutionPlan) -> ExecutionPlan:
    return replace(plan, digest=content_digest(plan.to_dict(include_digest=False, portable=True)))


def _with_selected_entities(
    plan: ExecutionPlan,
    entity_ids: tuple[str, ...],
    *,
    default_robot: str | None,
) -> ExecutionPlan:
    entities = thaw(plan.entities)
    selected = {entity_id: entities[entity_id] for entity_id in entity_ids}
    return _seal_plan(
        replace(
            _replace_entities(plan, selected),
            control=freeze({"default_robot": default_robot, "precedence": []}),
        )
    )


def _with_planning_reader(plan: ExecutionPlan) -> ExecutionPlan:
    plugin = _reference_control_plugin()
    plugin["access"] = {"services": ["frame.query", "scene.geometry", "scene.query"]}
    plugin["requirements"] = {"services": ["frame.query", "scene.geometry", "scene.query"]}
    return _seal_plan(replace(plan, plugins=freeze({"planning_reader": plugin})))


def _multi_entity_plan(plan: ExecutionPlan) -> ExecutionPlan:
    """Expand the exact compiled fixture shape without inventing an authoring schema."""

    source_entity = thaw(plan.entities)["robots.franka"]
    source_component = plan.components[0]

    def component(kind: str, identity: str, digest_digit: str, semantics: dict[str, object]) -> ResolvedComponent:
        return replace(
            source_component,
            requested=identity,
            identity=identity,
            kind=kind,
            manifest_sha256=digest_digit * 64,
            semantics=freeze(semantics),
        )

    microwave_semantics = {
        "groups": {"door": ["door_hinge"], "knob": ["timer_knob"]},
        "joint_units": {"door_hinge": "rad", "timer_knob": "rad"},
        "joints": ["door_hinge", "timer_knob"],
    }
    object_component = component("object", "object://cube", "c", {})
    articulation_component = component("articulation", "articulation://microwave", "d", microwave_semantics)

    def entity(
        entity_id: str,
        kind: str,
        selected: ResolvedComponent,
        semantics: dict[str, object],
        *,
        xyz_m: list[float],
    ) -> dict[str, object]:
        result = {**source_entity}
        result.update(
            {
                "component": {
                    "identity": selected.identity,
                    "manifest_sha256": selected.manifest_sha256,
                    "variant": selected.variant,
                    "version": selected.version,
                },
                "id": entity_id,
                "initial_state": {"joints": {}} if kind in {"robot", "articulation"} else {},
                "kind": kind,
                "pose": {"quat_xyzw": [0.0, 0.0, 0.0, 1.0], "xyz_m": xyz_m},
                "resources": [resource.to_scenario_dict() for resource in selected.resources],
                "semantics": semantics,
            }
        )
        return result

    robot_semantics = thaw(source_component.semantics)
    entities = {
        "articulations.microwave": entity(
            "articulations.microwave",
            "articulation",
            articulation_component,
            microwave_semantics,
            xyz_m=[1.0, 0.0, 0.0],
        ),
        "objects.cube": entity(
            "objects.cube",
            "object",
            object_component,
            {},
            xyz_m=[0.5, -0.2, 0.3],
        ),
        "robots.alpha": entity(
            "robots.alpha",
            "robot",
            source_component,
            robot_semantics,
            xyz_m=[0.0, -0.5, 0.0],
        ),
        "robots.beta": entity(
            "robots.beta",
            "robot",
            source_component,
            robot_semantics,
            xyz_m=[0.0, 0.5, 0.0],
        ),
    }
    candidate = replace(
        _replace_entities(plan, entities),
        components=(source_component, object_component, articulation_component),
        control=freeze({"default_robot": "alpha", "precedence": []}),
    )
    return replace(candidate, digest=content_digest(candidate.to_dict(include_digest=False, portable=True)))


def _environment_plan(plan: ExecutionPlan) -> ExecutionPlan:
    multi = _multi_entity_plan(plan)
    entities = thaw(multi.entities)
    source = entities.pop("objects.cube")
    object_component = next(item for item in multi.components if item.identity == "object://cube")
    environment_component = replace(
        object_component,
        requested="environment://home",
        identity="environment://home",
        kind="environment",
        manifest_sha256="e" * 64,
    )
    source.update(
        {
            "component": {
                "identity": environment_component.identity,
                "manifest_sha256": environment_component.manifest_sha256,
                "variant": environment_component.variant,
                "version": environment_component.version,
            },
            "id": "environment",
            "kind": "environment",
            "resources": [resource.to_scenario_dict() for resource in environment_component.resources],
        }
    )
    entities["environment"] = source
    components = tuple(
        environment_component if item.identity == object_component.identity else item for item in multi.components
    )
    return _seal_plan(replace(_replace_entities(multi, entities), components=components))


def _reference_control_plugin() -> dict[str, object]:
    return {
        "access": {
            "control": {"robot": ["arm"]},
            "observe": ["robot.joint_position"],
            "services": ["control", "observations"],
        },
        "bindings": {"robot": "robots.franka"},
        "component": {
            "identity": "plugin://fastsim/reference-control-producer",
            "manifest_sha256": "d" * 64,
            "variant": "*",
            "version": "0.1.0",
        },
        "config": {"target": [0.1] * 7},
        "requirements": {},
        "role": "control_producer",
        "session": {},
    }


def test_projection_is_provider_free_and_exact(plan_factory) -> None:
    plan = plan_factory()
    before = set(sys.modules)
    projection = project_execution_plan(plan)
    loaded = set(sys.modules) - before

    assert projection.backend == backend_alias("pybullet")
    assert projection.backend.required_capabilities == ("runtime.diagnostics@1",)
    assert projection.backend.runtime_connection_mode == "direct"
    assert projection.backend.native_clients_per_environment == 1
    assert not loaded.intersection(
        {
            "unirobosim_pybullet",
            "unirobosim_mujoco",
            "unirobosim_isaaclab",
            "pybullet",
            "mujoco",
            "isaaclab",
            "isaacsim",
        }
    )
    assert projection.world_spec.world_id == f"fastsim-{plan.digest[:16]}"
    assert projection.world_spec.physics.time_step_seconds == 1.0 / 240.0
    assert projection.world_spec.environments.count == 1
    assert projection.world_spec.schema_version == "unirobosim.world/v0alpha4"
    assert projection.build_input is None
    assert projection.initial_generation_seed == derive_generation_seed(17, 1)
    assert [item.capability.value for item in projection.world_spec.requirements] == [
        "control.articulation.position@1",
        "profile.core-robotics@1",
        "runtime.diagnostics@1",
        "state.articulation@1",
    ]
    entity = projection.world_spec.entities[0]
    assert entity.path.value == "/robots/franka"
    assert entity.asset_uri.startswith("file:")
    assert projection.articulations[0].asset_media_type == "model/vnd.urdf+xml"
    assert projection.articulations[0].joint_position_units == ("rad",) * 7
    assert entity.joint_position_units == ("rad",) * 7
    assert projection.articulations[0].group("arm") == projection.articulations[0].joint_names
    scenario_resource = thaw(plan.scenario.scene)["robots"]["franka"]["resources"][0]
    assert set(scenario_resource) == {"format", "name", "role", "sha256"}
    assert "requested_uri" not in scenario_resource


@pytest.mark.parametrize(
    ("backend", "settings"),
    [
        (
            "mujoco",
            {"position_damping": 24.0, "position_stiffness": 800.0},
        ),
        (
            "pybullet",
            {"position_gain": 0.45, "velocity_gain": 0.9},
        ),
    ],
)
def test_articulation_drive_profile_projects_only_the_exact_portable_metadata(
    plan_factory,
    backend: str,
    settings: dict[str, float],
) -> None:
    plan = _with_entity_field(
        plan_factory(backend=backend),
        "params",
        {
            "articulation_drive": {
                "schema": "fastsim-articulation-drive-profile/1",
                "backend": backend,
                "joints": {"panda_joint1": settings},
            }
        },
    )

    projection = project_execution_plan(plan)
    entity = projection.world_spec.entities[0]
    projected = entity.metadata["unirobosim_articulation_drive_profile"]

    assert projected.to_dict() == {
        "schema": "unirobosim-articulation-drive-profile/1",
        "backend": backend,
        "joints": {"panda_joint1": settings},
    }
    assert "articulation_drive" not in entity.metadata
    assert "params" not in entity.metadata


def test_omitted_articulation_drive_profile_preserves_the_existing_entity_metadata(plan_factory) -> None:
    entity = project_execution_plan(plan_factory()).world_spec.entities[0]

    assert "unirobosim_articulation_drive_profile" not in entity.metadata
    assert set(entity.metadata) == {
        "fastsim_component_identity",
        "fastsim_component_manifest_sha256",
        "fastsim_component_variant",
        "fastsim_component_version",
        "fastsim_entity_id",
        "fastsim_entity_kind",
        "fastsim_resources",
        "fastsim_scale_xyz",
        "fastsim_simulation_resource",
    }


def test_articulation_drive_profiles_remain_scoped_per_entity_with_shared_joint_names(plan_factory) -> None:
    plan = _multi_entity_plan(plan_factory())
    entities = thaw(plan.entities)
    for entity_id, gain in (("robots.alpha", 0.25), ("robots.beta", 0.75)):
        entities[entity_id]["params"] = {
            "articulation_drive": {
                "schema": "fastsim-articulation-drive-profile/1",
                "backend": "pybullet",
                "joints": {"panda_joint1": {"position_gain": gain}},
            }
        }
    projection = project_execution_plan(_seal_plan(_replace_entities(plan, entities)))
    metadata_by_id = {
        entity.metadata["fastsim_entity_id"]: entity.metadata["unirobosim_articulation_drive_profile"]
        for entity in projection.world_spec.entities
        if entity.metadata["fastsim_entity_id"] in {"robots.alpha", "robots.beta"}
    }

    assert metadata_by_id["robots.alpha"]["joints"]["panda_joint1"]["position_gain"] == 0.25
    assert metadata_by_id["robots.beta"]["joints"]["panda_joint1"]["position_gain"] == 0.75


@pytest.mark.parametrize(
    ("params", "message"),
    [
        ({"custom_backend_option": 1.0}, "params contain unsupported physical fields"),
        (
            {
                "articulation_drive": {
                    "schema": "fastsim-articulation-drive-profile/2",
                    "backend": "pybullet",
                    "joints": {"panda_joint1": {"position_gain": 0.4}},
                }
            },
            "articulation_drive schema is unsupported",
        ),
        (
            {
                "articulation_drive": {
                    "schema": "fastsim-articulation-drive-profile/1",
                    "backend": "mujoco",
                    "joints": {"panda_joint1": {"position_stiffness": 800.0, "position_damping": 24.0}},
                }
            },
            "backend differs from the Run backend",
        ),
        (
            {
                "articulation_drive": {
                    "schema": "fastsim-articulation-drive-profile/1",
                    "backend": "pybullet",
                    "joints": {"unknown_joint": {"position_gain": 0.4}},
                }
            },
            "joint 'unknown_joint' is not declared by the component",
        ),
        (
            {
                "articulation_drive": {
                    "schema": "fastsim-articulation-drive-profile/1",
                    "backend": "pybullet",
                    "joints": {"panda_joint1": {"position_gain": True}},
                }
            },
            "values must be canonical finite floats",
        ),
    ],
    ids=["arbitrary-param", "schema", "backend", "joint", "boolean"],
)
def test_articulation_drive_projection_rejects_unvalidated_locked_params(
    plan_factory,
    params: dict[str, object],
    message: str,
) -> None:
    candidate = _with_entity_field(plan_factory(), "params", params)

    with pytest.raises(RuntimeInvariantError, match=message):
        project_execution_plan(candidate)


def test_articulation_drive_profile_is_rejected_on_a_rigid_body(plan_factory) -> None:
    plan = _with_selected_entities(_multi_entity_plan(plan_factory()), ("objects.cube",), default_robot=None)
    entities = thaw(plan.entities)
    entities["objects.cube"]["params"] = {
        "articulation_drive": {
            "schema": "fastsim-articulation-drive-profile/1",
            "backend": "pybullet",
            "joints": {"panda_joint1": {"position_gain": 0.4}},
        }
    }
    candidate = _seal_plan(_replace_entities(plan, entities))

    with pytest.raises(RuntimeInvariantError, match="articulation_drive requires an articulation kind"):
        project_execution_plan(candidate)


def test_articulation_drive_profile_must_match_the_selected_component_variant(plan_factory) -> None:
    plan = plan_factory()
    component = replace(plan.components[0], variant="mujoco")
    entities = thaw(plan.entities)
    entities["robots.franka"]["component"]["variant"] = "mujoco"
    entities["robots.franka"]["params"] = {
        "articulation_drive": {
            "schema": "fastsim-articulation-drive-profile/1",
            "backend": "pybullet",
            "joints": {"panda_joint1": {"position_gain": 0.4}},
        }
    }
    candidate = _seal_plan(replace(_replace_entities(plan, entities), components=(component,)))

    with pytest.raises(RuntimeInvariantError, match="backend differs from its component variant"):
        project_execution_plan(candidate)


def test_projection_lowers_two_robots_rigid_object_and_ordinary_articulation(plan_factory) -> None:
    projection = project_execution_plan(_multi_entity_plan(plan_factory()))

    assert projection.default_entity_id == "robots.alpha"
    assert tuple(entity.path.value for entity in projection.world_spec.entities) == (
        "/articulations/microwave",
        "/objects/cube",
        "/robots/alpha",
        "/robots/beta",
    )
    assert tuple(entity.kind.value for entity in projection.world_spec.entities) == (
        "articulation",
        "rigid_body",
        "articulation",
        "articulation",
    )
    assert tuple(item.entity_id for item in projection.articulations) == (
        "articulations.microwave",
        "robots.alpha",
        "robots.beta",
    )
    assert projection.articulation("articulations.microwave").groups == (
        ("door", ("door_hinge",)),
        ("knob", ("timer_knob",)),
    )


def test_default_robot_is_only_the_legacy_observation_alias(plan_factory) -> None:
    plan = _multi_entity_plan(plan_factory())
    without_default = _seal_plan(replace(plan, control=freeze({"default_robot": None, "precedence": []})))

    projection = project_execution_plan(without_default)

    assert projection.default_entity_id is None
    assert observation_providers(projection) == ()
    assert {str(resource) for resource in PlanControlCapabilities(projection).resources} == {
        "articulations.microwave:door",
        "articulations.microwave:knob",
        "robots.alpha:arm",
        "robots.beta:arm",
    }
    assert {item.entity_id for item in projection.articulations} == {
        "articulations.microwave",
        "robots.alpha",
        "robots.beta",
    }


def test_zero_one_and_two_robot_worlds_have_no_robot_cardinality_gate(plan_factory) -> None:
    multi = _multi_entity_plan(plan_factory())
    zero = _with_selected_entities(
        multi,
        ("articulations.microwave", "objects.cube"),
        default_robot=None,
    )
    one = _with_selected_entities(
        multi,
        ("articulations.microwave", "objects.cube", "robots.alpha"),
        default_robot="alpha",
    )

    zero_projection = project_execution_plan(zero)
    one_projection = project_execution_plan(one)
    two_projection = project_execution_plan(multi)

    assert tuple(item.entity_id for item in zero_projection.articulations) == ("articulations.microwave",)
    assert zero_projection.default_entity_id is None
    assert tuple(item.entity_id for item in one_projection.articulations) == (
        "articulations.microwave",
        "robots.alpha",
    )
    assert one_projection.default_entity_id == "robots.alpha"
    assert tuple(item.entity_id for item in two_projection.articulations) == (
        "articulations.microwave",
        "robots.alpha",
        "robots.beta",
    )


def test_rigid_only_world_does_not_demand_articulation_state_or_control(plan_factory) -> None:
    plan = _with_selected_entities(_multi_entity_plan(plan_factory()), ("objects.cube",), default_robot=None)

    projection = project_execution_plan(plan)
    requirements = tuple(item.capability.value for item in projection.world_spec.requirements)

    assert projection.articulations == ()
    assert requirements == ("profile.core-robotics@1", "runtime.diagnostics@1", "state.rigid_body@1")
    assert observation_providers(projection) == ()
    assert PlanControlCapabilities(projection).resources == ()


def test_articulation_without_authored_groups_remains_stateful_but_not_controllable(plan_factory) -> None:
    plan = _with_selected_entities(
        _multi_entity_plan(plan_factory()),
        ("articulations.microwave", "objects.cube"),
        default_robot=None,
    )
    entities = thaw(plan.entities)
    entities["articulations.microwave"]["semantics"]["groups"] = {}
    components = tuple(
        replace(component, semantics=freeze(entities["articulations.microwave"]["semantics"]))
        if component.identity == "articulation://microwave"
        else component
        for component in plan.components
    )
    candidate = _seal_plan(replace(_replace_entities(plan, entities), components=components))

    projection = project_execution_plan(candidate)
    requirements = {item.capability.value for item in projection.world_spec.requirements}

    assert projection.articulation("articulations.microwave").groups == ()
    assert "state.articulation@1" in requirements
    assert "control.articulation.position@1" not in requirements
    assert PlanControlCapabilities(projection).resources == ()


def test_disabled_entities_are_absent_and_cannot_be_the_default_robot(plan_factory) -> None:
    plan = _multi_entity_plan(plan_factory())
    entities = thaw(plan.entities)
    entities["objects.cube"]["enabled"] = False
    entities["robots.beta"]["enabled"] = False
    candidate = _seal_plan(_replace_entities(plan, entities))

    projection = project_execution_plan(candidate)

    assert {item.entity_id for item in projection.entities} == {
        "articulations.microwave",
        "robots.alpha",
    }
    assert {item.path.value for item in projection.world_spec.entities} == {
        "/articulations/microwave",
        "/robots/alpha",
    }

    disabled_default = _seal_plan(replace(candidate, control=freeze({"default_robot": "beta", "precedence": []})))
    with pytest.raises(RuntimeInvariantError, match="must name an enabled robot or be null"):
        project_execution_plan(disabled_default)


def test_planning_demand_projects_the_complete_enabled_physical_world(plan_factory) -> None:
    projection = project_execution_plan(_with_planning_reader(_multi_entity_plan(plan_factory())))

    assert projection.planning_reads_demanded is True
    assert "planning.scene@2" in {item.capability.value for item in projection.world_spec.requirements}
    assert {
        entity.metadata["fastsim_entity_id"]: entity.metadata["planning_entity_kind"]
        for entity in projection.world_spec.entities
    } == {
        "articulations.microwave": "articulation",
        "objects.cube": "rigid_object",
        "robots.alpha": "robot",
        "robots.beta": "robot",
    }


def test_world_spec_round_trip_preserves_identity_pose_resources_and_unit_scale(plan_factory) -> None:
    plan = _multi_entity_plan(plan_factory())
    projection = project_execution_plan(plan)
    portable = projection.world_spec_dict()

    assert portable == json.loads(projection.world_spec.canonical_json)
    assert (
        projection.world_spec.digest == hashlib.sha256(projection.world_spec.canonical_json.encode("utf-8")).hexdigest()
    )
    portable["metadata"]["fastsim_backend"] = "mutated-copy"
    assert projection.world_spec.metadata["fastsim_backend"] == "pybullet"

    cube = projection.entity("objects.cube")
    cube_spec = next(entity for entity in projection.world_spec.entities if entity.path == cube.path)
    component = next(item for item in plan.components if item.identity == "object://cube")
    assert cube.entity_kind == "object"
    assert cube.component_requested == component.requested
    assert cube.component_identity == component.identity
    assert cube.component_version == component.version
    assert cube.component_variant == component.variant
    assert cube.component_digest == component.manifest_sha256
    assert cube.component_manifest_source == component.manifest_source
    assert cube.scale_xyz == (1.0, 1.0, 1.0)
    assert cube_spec.pose.position == (0.5, -0.2, 0.3)
    assert cube_spec.asset_uri == Path(cube.resources[0].local_path).as_uri()
    assert cube_spec.metadata["fastsim_scale_xyz"] == (1.0, 1.0, 1.0)
    assert cube_spec.metadata["fastsim_resources"] == (
        {
            "format": cube.resources[0].media_type,
            "name": cube.resources[0].name,
            "role": cube.resources[0].role,
            "sha256": cube.resources[0].sha256,
        },
    )
    assert cube.resources[0].requested_uri == component.resources[0].requested_uri
    assert cube.resources[0].resolved_uri == component.resources[0].resolved_uri
    assert cube.resources[0].cache_hit is component.resources[0].cache_hit


@pytest.mark.parametrize(
    ("world", "entity_id"),
    [
        ("multi", "robots.alpha"),
        ("multi", "articulations.microwave"),
        ("multi", "objects.cube"),
        ("environment", "environment"),
    ],
)
def test_every_physical_kind_preserves_three_valid_resources_in_canonical_order(
    plan_factory,
    tmp_path: Path,
    world: str,
    entity_id: str,
) -> None:
    base = _multi_entity_plan(plan_factory()) if world == "multi" else _environment_plan(plan_factory())
    plan = _with_three_resources(base, entity_id, tmp_path)

    projection = project_execution_plan(plan)
    projected = projection.entity(entity_id)
    spec = next(item for item in projection.world_spec.entities if item.path == projected.path)

    assert tuple(resource.name for resource in projected.resources) == (
        "model",
        "visual",
        "visual_collision",
    )
    assert tuple(resource.role for resource in projected.resources) == (
        "simulation",
        "visual",
        "collision",
    )
    assert projected.simulation_resource_name == "model"
    assert spec.metadata["fastsim_resources"] == tuple(
        {
            "format": resource.media_type,
            "name": resource.name,
            "role": resource.role,
            "sha256": resource.sha256,
        }
        for resource in projected.resources
    )


def test_two_unselected_resources_may_share_an_ordinary_role(plan_factory, tmp_path: Path) -> None:
    base = _multi_entity_plan(plan_factory())
    resources = list(_three_resources(base, "objects.cube", tmp_path))
    resources[2] = replace(resources[2], role="visual")
    plan = _with_component_resources(base, "objects.cube", tuple(resources))

    projected = project_execution_plan(plan).entity("objects.cube")

    assert tuple(resource.role for resource in projected.resources) == ("simulation", "visual", "visual")


_PHYSICAL_RESOURCE_CASES = (
    ("multi", "robots.alpha"),
    ("multi", "articulations.microwave"),
    ("multi", "objects.cube"),
    ("environment", "environment"),
)
_MALFORMED_REQUESTED_URIS = (
    "https://assets.example/a b.obj",
    "https://assets.example/%GG.obj",
)
_RAW_PATH_BACKSLASH_REQUESTED_URIS = (
    "https://assets.example/a\\b.obj",
    "file:///catalog/a\\b.obj",
)
_PRE_IO_INVALID_REQUESTED_URIS = (
    "//untrusted.example/catalog/visual.obj",
    "//user:secret@untrusted.example/catalog/visual.obj",
    "https://assets\\evil.example/visual.obj",
    "https://assets.example/catalog\\visual.obj",
    "file://server\\evil/catalog/visual.obj",
    "file:///catalog/visual\\asset.obj",
    "asset://catalog\\evil/visual.obj",
    "asset://catalog/visual\\asset.obj",
    "https://assets.example/a b.obj",
    "https://assets.example/a\x01b.obj",
    "https://assets.example/a\x80b.obj",
    "https://assets.example/%GG.obj",
    "https://user:secret@assets.example/visual.obj",
    "https://assets.example/visual.obj?token=secret",
    "https://assets.example/visual.obj#secret",
)
_PRE_IO_INVALID_RESOLVED_URIS = (
    "file:///catalog/a b.obj",
    "file:///catalog/a\x01b.obj",
    "file:///catalog/a\x80b.obj",
    "file:///catalog/%GG.obj",
    "file:///catalog/a\\b.obj",
    "file://user:secret@localhost/catalog/visual.obj",
    "file:///catalog/visual.obj?token=secret",
    "file:///catalog/visual.obj#secret",
    "https://assets.example/visual.obj",
    "file:relative.obj",
    "file://server/catalog/visual.obj",
)
_CANONICAL_REQUESTED_URIS = (
    "asset://catalog/visual.obj",
    "file:///catalog/visual.obj",
    "https://assets.example/visual.obj",
    "https://assets.example/visual%20asset.obj",
    "https://assets.example/visual%2Fasset.obj",
    "https://assets.example/visual%5Casset.obj",
    "file:///catalog/visual%5Casset.obj",
    "asset://catalog/visual%5Casset.obj",
    "https://192.0.2.10/visual.obj",
    "https://[2001:db8::10]/visual.obj",
    "https://assets.example:443/visual.obj",
    "https://assets.example/模型.obj",
    "file:///catalog/模型.obj",
    "asset://catalog/模型.obj",
)


def _assert_projection_rejects_before_resource_io(monkeypatch, candidate: ExecutionPlan, message: str) -> None:
    io_calls: list[str] = []

    def tripwire(name: str) -> Callable[..., None]:
        def fail(*_args: object, **_kwargs: object) -> None:
            io_calls.append(name)
            raise OSError(f"unexpected {name}")

        return fail

    monkeypatch.setattr(Path, "resolve", tripwire("Path.resolve"))
    monkeypatch.setattr(Path, "stat", tripwire("Path.stat"))
    monkeypatch.setattr(Path, "is_file", tripwire("Path.is_file"))
    monkeypatch.setattr(Path, "open", tripwire("Path.open"))
    monkeypatch.setattr(projection_module, "import_module", tripwire("UniRoboSim API import"))
    monkeypatch.setattr(projection_module, "_resource_sha256", tripwire("resource-sha256"))
    monkeypatch.setattr(
        projection_module,
        "validate_local_articulation_asset",
        tripwire("articulation-asset-validation"),
    )

    with pytest.raises(RuntimeInvariantError, match=message) as caught:
        project_execution_plan(candidate)

    assert io_calls == []
    assert caught.value.__cause__ is None
    assert caught.value.__context__ is None
    assert "secret" not in str(caught.value)


@pytest.mark.parametrize(
    ("world", "entity_id"),
    _PHYSICAL_RESOURCE_CASES,
    ids=["robot", "ordinary-articulation", "rigid-object", "environment"],
)
@pytest.mark.parametrize("resource_index", [0, 1, 2], ids=["primary", "secondary", "third"])
@pytest.mark.parametrize(
    "requested_uri",
    _MALFORMED_REQUESTED_URIS,
    ids=["raw-space", "malformed-percent-triplet"],
)
def test_every_physical_kind_rejects_malformed_requested_uri_in_every_resource(
    plan_factory,
    tmp_path: Path,
    world: str,
    entity_id: str,
    resource_index: int,
    requested_uri: str,
) -> None:
    base = _multi_entity_plan(plan_factory()) if world == "multi" else _environment_plan(plan_factory())
    resources = list(_three_resources(base, entity_id, tmp_path))
    resources[resource_index] = replace(resources[resource_index], requested_uri=requested_uri)
    candidate = _with_component_resources(base, entity_id, tuple(resources))

    with pytest.raises(
        RuntimeInvariantError,
        match=rf"component resource {resource_index + 1} local provenance is inconsistent",
    ) as caught:
        project_execution_plan(candidate)

    assert caught.value.__cause__ is None
    assert caught.value.__context__ is None


@pytest.mark.parametrize(
    ("world", "entity_id"),
    _PHYSICAL_RESOURCE_CASES,
    ids=["robot", "ordinary-articulation", "rigid-object", "environment"],
)
@pytest.mark.parametrize("resource_index", [0, 1, 2], ids=["primary", "secondary", "third"])
@pytest.mark.parametrize(
    "requested_uri",
    _RAW_PATH_BACKSLASH_REQUESTED_URIS,
    ids=["https-path", "file-path"],
)
def test_every_physical_kind_rejects_raw_path_backslash_in_every_resource(
    plan_factory,
    tmp_path: Path,
    world: str,
    entity_id: str,
    resource_index: int,
    requested_uri: str,
) -> None:
    base = _multi_entity_plan(plan_factory()) if world == "multi" else _environment_plan(plan_factory())
    resources = list(_three_resources(base, entity_id, tmp_path))
    resources[resource_index] = replace(resources[resource_index], requested_uri=requested_uri)
    candidate = _with_component_resources(base, entity_id, tuple(resources))

    with pytest.raises(
        RuntimeInvariantError,
        match=rf"component resource {resource_index + 1} local provenance is inconsistent",
    ) as caught:
        project_execution_plan(candidate)

    assert caught.value.__cause__ is None
    assert caught.value.__context__ is None


@pytest.mark.parametrize(
    ("world", "entity_id"),
    _PHYSICAL_RESOURCE_CASES,
    ids=["robot", "ordinary-articulation", "rigid-object", "environment"],
)
@pytest.mark.parametrize("resource_index", [0, 1, 2], ids=["primary", "secondary", "third"])
def test_every_physical_kind_rejects_asset_raw_path_backslash_in_every_resource(
    plan_factory,
    tmp_path: Path,
    world: str,
    entity_id: str,
    resource_index: int,
) -> None:
    base = _multi_entity_plan(plan_factory()) if world == "multi" else _environment_plan(plan_factory())
    resources = list(_three_resources(base, entity_id, tmp_path))
    resources[resource_index] = replace(
        resources[resource_index],
        requested_uri="asset://catalog/a\\b.obj",
    )
    candidate = _with_component_resources(base, entity_id, tuple(resources))

    with pytest.raises(
        RuntimeInvariantError,
        match=rf"component resource {resource_index + 1} local provenance is inconsistent",
    ) as caught:
        project_execution_plan(candidate)

    assert caught.value.__cause__ is None
    assert caught.value.__context__ is None


@pytest.mark.parametrize(
    ("world", "entity_id"),
    _PHYSICAL_RESOURCE_CASES,
    ids=["robot", "ordinary-articulation", "rigid-object", "environment"],
)
@pytest.mark.parametrize("resource_index", [0, 1, 2], ids=["primary", "secondary", "third"])
@pytest.mark.parametrize(
    "requested_uri",
    _PRE_IO_INVALID_REQUESTED_URIS,
    ids=[
        "scheme-relative-authority",
        "scheme-relative-userinfo",
        "https-authority-backslash",
        "https-path-backslash",
        "file-authority-backslash",
        "file-path-backslash",
        "asset-authority-backslash",
        "asset-path-backslash",
        "raw-space",
        "c0-control",
        "c1-control",
        "invalid-percent",
        "userinfo",
        "query",
        "fragment",
    ],
)
def test_every_invalid_requested_uri_is_rejected_before_any_resource_io(
    plan_factory,
    tmp_path: Path,
    monkeypatch,
    world: str,
    entity_id: str,
    resource_index: int,
    requested_uri: str,
) -> None:
    base = _multi_entity_plan(plan_factory()) if world == "multi" else _environment_plan(plan_factory())
    resources = list(_three_resources(base, entity_id, tmp_path))
    resources[resource_index] = replace(resources[resource_index], requested_uri=requested_uri)
    candidate = _with_component_resources(base, entity_id, tuple(resources))

    _assert_projection_rejects_before_resource_io(
        monkeypatch,
        candidate,
        rf"component resource {resource_index + 1} local provenance is inconsistent",
    )


@pytest.mark.parametrize(
    ("world", "entity_id"),
    _PHYSICAL_RESOURCE_CASES,
    ids=["robot", "ordinary-articulation", "rigid-object", "environment"],
)
@pytest.mark.parametrize("resource_index", [0, 1, 2], ids=["primary", "secondary", "third"])
@pytest.mark.parametrize(
    "resolved_uri",
    _PRE_IO_INVALID_RESOLVED_URIS,
    ids=[
        "raw-space",
        "c0-control",
        "c1-control",
        "invalid-percent",
        "raw-backslash",
        "userinfo",
        "query",
        "fragment",
        "wrong-scheme",
        "relative-file-uri",
        "file-authority",
    ],
)
def test_every_invalid_resolved_uri_is_rejected_before_any_resource_io(
    plan_factory,
    tmp_path: Path,
    monkeypatch,
    world: str,
    entity_id: str,
    resource_index: int,
    resolved_uri: str,
) -> None:
    base = _multi_entity_plan(plan_factory()) if world == "multi" else _environment_plan(plan_factory())
    resources = list(_three_resources(base, entity_id, tmp_path))
    resources[resource_index] = replace(resources[resource_index], resolved_uri=resolved_uri)
    candidate = _with_component_resources(base, entity_id, tuple(resources))

    _assert_projection_rejects_before_resource_io(
        monkeypatch,
        candidate,
        rf"component resource {resource_index + 1} local provenance is inconsistent",
    )


@pytest.mark.parametrize(
    ("world", "entity_id"),
    _PHYSICAL_RESOURCE_CASES,
    ids=["robot", "ordinary-articulation", "rigid-object", "environment"],
)
@pytest.mark.parametrize("resource_index", [0, 1, 2], ids=["primary", "secondary", "third"])
@pytest.mark.parametrize(
    "requested_uri",
    _CANONICAL_REQUESTED_URIS,
    ids=[
        "asset",
        "file",
        "https",
        "percent-encoded-space",
        "percent-encoded-slash",
        "https-percent-encoded-backslash",
        "file-percent-encoded-backslash",
        "asset-percent-encoded-backslash",
        "ipv4",
        "ipv6",
        "https-port",
        "https-unicode",
        "file-unicode",
        "asset-unicode",
    ],
)
def test_every_physical_kind_preserves_canonical_requested_uri_schemes_in_every_resource(
    plan_factory,
    tmp_path: Path,
    world: str,
    entity_id: str,
    resource_index: int,
    requested_uri: str,
) -> None:
    base = _multi_entity_plan(plan_factory()) if world == "multi" else _environment_plan(plan_factory())
    resources = list(_three_resources(base, entity_id, tmp_path))
    resources[resource_index] = replace(resources[resource_index], requested_uri=requested_uri)
    candidate = _with_component_resources(base, entity_id, tuple(resources))

    projected = project_execution_plan(candidate).entity(entity_id)

    assert projected.resources[resource_index].requested_uri == requested_uri


@pytest.mark.parametrize(
    ("world", "entity_id"),
    _PHYSICAL_RESOURCE_CASES,
    ids=["robot", "ordinary-articulation", "rigid-object", "environment"],
)
@pytest.mark.parametrize("resource_index", [0, 1, 2], ids=["primary", "secondary", "third"])
def test_scheme_less_posix_path_with_backslash_respects_physical_build_path_contract(
    plan_factory,
    tmp_path: Path,
    world: str,
    entity_id: str,
    resource_index: int,
) -> None:
    base = _multi_entity_plan(plan_factory()) if world == "multi" else _environment_plan(plan_factory())
    resources = list(_three_resources(base, entity_id, tmp_path))
    original = resources[resource_index]
    path = (tmp_path / f"literal\\canonical{Path(original.local_path).suffix}").resolve()
    content = f"validated-posix-backslash-filename-{entity_id}-{resource_index}".encode()
    path.write_bytes(content)
    resources[resource_index] = replace(
        original,
        requested_uri=str(path),
        resolved_uri=path.as_uri(),
        local_path=str(path),
        sha256=hashlib.sha256(content).hexdigest(),
    )
    candidate = _with_component_resources(base, entity_id, tuple(resources))

    if world == "environment":
        with pytest.raises(RuntimeInvariantError, match="WorldSpec construction") as caught:
            project_execution_plan(candidate)
        assert caught.value.__cause__ is not None
        assert "normalized POSIX relative path" in str(caught.value.__cause__)
        return

    projected = project_execution_plan(candidate).entity(entity_id).resources[resource_index]

    assert projected.requested_uri == str(path)
    assert projected.resolved_uri == path.as_uri()
    assert "%5C" in projected.resolved_uri


@pytest.mark.parametrize(
    "requested_uri",
    [
        "https://assets.example/a\x01b.obj",
        "https://[invalid/visual.obj",
        "https://assets.example:not-a-port/visual.obj",
        "https://assets%2Eexample/visual.obj",
        "https://user:secret@assets.example/visual.obj",
        "https://assets.example/visual.obj?token=secret",
        "https://assets.example/visual.obj#secret",
    ],
    ids=[
        "raw-control",
        "malformed-authority",
        "malformed-port",
        "percent-encoded-authority",
        "credentials",
        "query",
        "fragment",
    ],
)
def test_requested_uri_rejects_unsafe_authority_and_preserves_sanitizer_exactness(
    plan_factory,
    tmp_path: Path,
    requested_uri: str,
) -> None:
    base = _multi_entity_plan(plan_factory())
    resources = list(_three_resources(base, "objects.cube", tmp_path))
    resources[1] = replace(resources[1], requested_uri=requested_uri)
    candidate = _with_component_resources(base, "objects.cube", tuple(resources))

    with pytest.raises(RuntimeInvariantError, match="component resource 2 local provenance is inconsistent"):
        project_execution_plan(candidate)


@pytest.mark.parametrize(
    ("entity_id", "scale", "capability"),
    [
        ("articulations.microwave", [1.5, 1.5, 1.5], "entity.scale.articulation.uniform@1"),
        ("objects.cube", [1.0, 2.0, 3.0], "entity.scale.rigid@1"),
        ("robots.alpha", [0.5, 0.5, 0.5], "entity.scale.articulation.uniform@1"),
    ],
)
def test_non_unit_scale_projects_through_physical_world_v5(
    plan_factory,
    entity_id: str,
    scale: list[float],
    capability: str,
) -> None:
    plan = _multi_entity_plan(plan_factory())
    entities = thaw(plan.entities)
    entities[entity_id]["scale"] = scale

    projection = project_execution_plan(_seal_plan(_replace_entities(plan, entities)))
    projected = projection.entity(entity_id)
    spec = next(item for item in projection.world_spec.entities if item.path == projected.path)

    assert projection.world_spec.schema_version == "unirobosim.world/v0alpha5"
    assert projection.build_input is not None
    assert projected.scale_xyz == tuple(scale)
    assert spec.scale_xyz == tuple(scale)
    assert capability in {item.capability.value for item in projection.world_spec.requirements}


@pytest.mark.parametrize("entity_id", ["articulations.microwave", "robots.alpha"])
def test_nonuniform_articulation_scale_fails_closed(plan_factory, entity_id: str) -> None:
    plan = _multi_entity_plan(plan_factory())
    entities = thaw(plan.entities)
    entities[entity_id]["scale"] = [1.0, 1.0, 1.01]

    with pytest.raises(RuntimeInvariantError, match="articulation scale must be uniform"):
        project_execution_plan(_seal_plan(_replace_entities(plan, entities)))


def test_prismatic_ordinary_articulation_units_are_explicit_in_world_and_control(plan_factory) -> None:
    plan = _multi_entity_plan(plan_factory())
    entities = thaw(plan.entities)
    microwave = entities["articulations.microwave"]
    microwave["semantics"]["joint_units"]["door_hinge"] = "m"
    components = tuple(
        replace(component, semantics=freeze(microwave["semantics"]))
        if component.identity == "articulation://microwave"
        else component
        for component in plan.components
    )
    candidate = _seal_plan(replace(_replace_entities(plan, entities), components=components))

    projection = project_execution_plan(candidate)
    articulation = projection.articulation("articulations.microwave")
    spec = next(item for item in projection.world_spec.entities if item.path == articulation.path)
    capabilities = PlanControlCapabilities(projection)
    door = capabilities.resolve(capabilities.resources[0])
    knob = capabilities.resolve(capabilities.resources[1])
    position_space = next(iter(door.command_spaces))

    assert projection.world_spec.schema_version == "unirobosim.world/v0alpha5"
    assert projection.build_input is not None
    assert projection.world_spec.build_resource_manifest_sha256 == projection.build_input.manifest.sha256
    assert articulation.joint_position_units == ("m", "rad")
    assert spec.joint_position_units == ("m", "rad")
    assert dict(door.axis_units[position_space]) == {"door_hinge": frozenset({"m"})}
    assert dict(knob.axis_units[position_space]) == {"timer_knob": frozenset({"rad"})}
    assert {
        "control.articulation.position.axis-units@1",
        "state.articulation.axis-units@1",
    }.issubset({item.capability.value for item in projection.world_spec.requirements})


def test_thirteen_axis_virtual_base_robot_and_multi_resources_preserve_per_axis_units(
    plan_factory,
    tmp_path: Path,
) -> None:
    plan = plan_factory(
        joint_names=_MIXED_JOINT_NAMES,
        joint_units=_MIXED_JOINT_UNITS,
        groups=_MIXED_GROUPS,
    )
    plan = _with_three_resources(plan, "robots.franka", tmp_path)

    projection = project_execution_plan(plan)
    articulation = projection.articulation("robots.franka")
    capabilities = PlanControlCapabilities(projection)
    base = capabilities.resolve(next(resource for resource in capabilities.resources if resource.group.value == "base"))
    whole = capabilities.resolve(
        next(resource for resource in capabilities.resources if resource.group.value == "whole")
    )
    position_space = next(iter(base.command_spaces))
    descriptors = [provider.descriptor for provider in observation_providers(projection)]

    assert len(articulation.joint_names) == 13
    assert articulation.joint_position_units == tuple(_MIXED_JOINT_UNITS[joint] for joint in _MIXED_JOINT_NAMES)
    assert dict(base.axis_units[position_space]) == {
        "virtual_base_x": frozenset({"m"}),
        "virtual_base_y": frozenset({"m"}),
        "virtual_base_yaw": frozenset({"rad"}),
    }
    assert tuple(whole.ordered_axes[position_space]) == _MIXED_JOINT_NAMES
    assert len(descriptors) == 26
    assert {item.key.value: item.unit for item in descriptors}["robot.joint_position.virtual_base_x"] == "m"
    assert {item.key.value: item.unit for item in descriptors}["robot.joint_velocity.virtual_base_yaw"] == "rad/s"
    assert projection.build_input is not None
    assert tuple(entry.resource_id for entry in projection.build_input.manifest.entries) == (
        "robots.franka/model",
        "robots.franka/visual",
        "robots.franka/visual_collision",
    )
    assert len(projection.build_input.sources) == 3


def test_planning_only_kinematics_resource_is_not_sent_to_physical_builder(plan_factory, tmp_path: Path) -> None:
    plan = _with_kinematics_resource(plan_factory(scale=(1.1, 1.1, 1.1)), "robots.franka", tmp_path)

    projection = project_execution_plan(plan)
    robot = projection.articulation("robots.franka")

    assert tuple(resource.name for resource in robot.resources) == ("kinematics", "model")
    assert projection.build_input is not None
    assert tuple(entry.resource_id for entry in projection.build_input.manifest.entries) == ("robots.franka/model",)
    assert tuple(source.resource_id for source in projection.build_input.sources) == ("robots.franka/model",)


def test_physical_resource_cannot_depend_on_excluded_kinematics_resource(plan_factory, tmp_path: Path) -> None:
    plan = _with_kinematics_resource(
        plan_factory(scale=(1.1, 1.1, 1.1)),
        "robots.franka",
        tmp_path,
        simulation_depends_on_kinematics=True,
    )

    with pytest.raises(RuntimeInvariantError, match=r"depends on non-physical resource.*kinematics"):
        project_execution_plan(plan)


def test_embedded_base_manifest_projects_into_only_its_exact_control_group(plan_factory) -> None:
    declaration = {
        "declaration_id": "mobile-base-physical-v1",
        "group": "base",
        "supported_models": ["holonomic"],
    }
    plan = plan_factory(
        joint_names=_MIXED_JOINT_NAMES,
        joint_units=_MIXED_JOINT_UNITS,
        groups=_MIXED_GROUPS,
        embedded_base_joints=declaration,
    )

    projection = project_execution_plan(plan)
    articulation = projection.articulation("robots.franka")
    assert articulation.embedded_base_joints is not None
    assert articulation.embedded_base_joints.declaration_id == "mobile-base-physical-v1"
    assert articulation.embedded_base_joints.physical_joint_names == _MIXED_JOINT_NAMES[:3]
    capabilities = PlanControlCapabilities(projection)
    by_group = {resource.group.value: capabilities.resolve(resource) for resource in capabilities.resources}
    assert by_group["base"].embedded_base_joints is not None
    assert by_group["base"].embedded_base_joints.supported_models == ("holonomic",)
    assert by_group["whole"].embedded_base_joints is None


def test_projection_rejects_noncanonical_embedded_base_manifest(plan_factory) -> None:
    plan = plan_factory(
        joint_names=_MIXED_JOINT_NAMES,
        joint_units=_MIXED_JOINT_UNITS,
        groups=_MIXED_GROUPS,
        embedded_base_joints={
            "declaration_id": "mobile-base-physical-v1",
            "group": "base",
            "supported_models": ["holonomic", "ackermann"],
        },
    )

    with pytest.raises(RuntimeInvariantError, match="embedded base supported_models are invalid"):
        project_execution_plan(plan)


@pytest.mark.parametrize(
    ("joint_units", "message"),
    [
        ({name: "rad" for name in _MIXED_JOINT_NAMES[:-1]}, "must cover every joint exactly"),
        ({**_MIXED_JOINT_UNITS, "virtual_base_x": "cm"}, "must use m or rad"),
    ],
)
def test_missing_and_illegal_axis_units_fail_closed(plan_factory, joint_units, message: str) -> None:
    plan = plan_factory(
        joint_names=_MIXED_JOINT_NAMES,
        joint_units=joint_units,
        groups=_MIXED_GROUPS,
    )

    with pytest.raises(RuntimeInvariantError, match=message):
        project_execution_plan(plan)


def test_authored_environment_is_a_scaled_static_scene_not_a_robot(plan_factory) -> None:
    plan = _environment_plan(plan_factory())
    entities = thaw(plan.entities)
    entities["environment"]["scale"] = [2.0, 3.0, 4.0]
    candidate = _with_planning_reader(_seal_plan(_replace_entities(plan, entities)))
    projection = project_execution_plan(candidate)

    environment = projection.entity("environment")
    spec = next(item for item in projection.world_spec.entities if item.path.value == "/environment")
    assert environment.entity_kind == "environment"
    assert environment.scale_xyz == (2.0, 3.0, 4.0)
    assert spec.kind.value == "static_scene"
    assert spec.scale_xyz == (2.0, 3.0, 4.0)
    assert spec.metadata["planning_entity_kind"] == "other"
    assert spec.metadata["fastsim_entity_kind"] == "environment"
    assert all(item.entity_id != "environment" for item in projection.articulations)
    assert projection.world_spec.schema_version == "unirobosim.world/v0alpha5"
    assert projection.build_input is not None
    assert {"scene.static@1", "entity.scale.static_scene@1"} <= {
        item.capability.value for item in projection.world_spec.requirements
    }


@pytest.mark.parametrize(
    ("entity_id", "kind", "message"),
    [
        ("objects.bad/name", "object", "cannot map to an EntityPath"),
        ("articulations.cube", "object", "does not match its compiled group"),
        ("unknowns.future", "unknown", "kind is not supported by the physical projection"),
    ],
)
def test_invalid_entity_kind_and_path_fail_before_world_construction(
    plan_factory, entity_id: str, kind: str, message: str
) -> None:
    plan = _multi_entity_plan(plan_factory())
    entities = thaw(plan.entities)
    candidate = entities.pop("objects.cube")
    candidate["id"] = entity_id
    candidate["kind"] = kind
    entities[entity_id] = candidate

    with pytest.raises(RuntimeInvariantError, match=message):
        project_execution_plan(_seal_plan(_replace_entities(plan, entities)))


@pytest.mark.parametrize("mode", ["missing", "multiple", "wrong_role", "digest"])
def test_rigid_asset_selection_and_provenance_fail_closed(plan_factory, mode: str) -> None:
    plan = _multi_entity_plan(plan_factory())
    components = list(plan.components)
    index = next(index for index, item in enumerate(components) if item.identity == "object://cube")
    component = components[index]
    resource = component.resources[0]
    if mode == "missing":
        resources = ()
    elif mode == "multiple":
        resources = (resource, replace(resource, name="alternate"))
    elif mode == "wrong_role":
        resources = (replace(resource, role="visual"),)
    else:
        resources = (replace(resource, sha256="0" * 64),)
    components[index] = replace(component, resources=resources)
    entities = thaw(plan.entities)
    entities["objects.cube"]["resources"] = [item.to_scenario_dict() for item in resources]
    candidate = _seal_plan(replace(_replace_entities(plan, entities), components=tuple(components)))

    message = "resource digest mismatch" if mode == "digest" else "exactly one simulation rigid-body resource"
    with pytest.raises(RuntimeInvariantError, match=message):
        project_execution_plan(candidate)


def test_rigid_asset_is_rehashed_between_projection_and_backend_build(plan_factory) -> None:
    plan = _with_selected_entities(_multi_entity_plan(plan_factory()), ("objects.cube",), default_robot=None)
    projection = project_execution_plan(plan)
    rigid_asset = Path(projection.entity("objects.cube").resources[0].local_path)
    rigid_asset.write_bytes(b"mutated-after-rigid-projection")
    adapter = _UniRoboSimAdapter(projection)

    with pytest.raises(RuntimeInvariantError, match=r"asset_revalidation.*digest changed"):
        adapter._revalidate_assets()


def test_all_disabled_physical_entities_fail_as_an_empty_world(plan_factory) -> None:
    plan = _multi_entity_plan(plan_factory())
    entities = thaw(plan.entities)
    for entity in entities.values():
        entity["enabled"] = False
    candidate = _seal_plan(
        replace(
            _replace_entities(plan, entities),
            control=freeze({"default_robot": None, "precedence": []}),
        )
    )

    with pytest.raises(RuntimeInvariantError, match="WorldSpec construction rejected"):
        project_execution_plan(candidate)


@pytest.mark.parametrize(
    ("field", "tampered"),
    [
        ("name", "alternate-model"),
        ("role", "visual"),
        ("format", "model/obj"),
        ("sha256", "0" * 64),
    ],
)
def test_projection_rejects_each_tampered_semantic_resource_field(plan_factory, field: str, tampered: str) -> None:
    plan = plan_factory()
    semantic_resource = thaw(plan.entities)["robots.franka"]["resources"][0]
    semantic_resource[field] = tampered

    with pytest.raises(RuntimeInvariantError, match="resource projection differs from its component"):
        project_execution_plan(_with_entity_field(plan, "resources", [semantic_resource]))


def test_projection_rejects_acquisition_fields_in_entity_resource_projection(plan_factory) -> None:
    plan = plan_factory()
    semantic_resource = thaw(plan.entities)["robots.franka"]["resources"][0]
    semantic_resource["requested_uri"] = plan.components[0].resources[0].requested_uri

    with pytest.raises(RuntimeInvariantError, match="resource projection differs from its component"):
        project_execution_plan(_with_entity_field(plan, "resources", [semantic_resource]))


def test_projection_rejects_execution_plan_1_without_compatibility(plan_factory) -> None:
    candidate = replace(plan_factory(), schema="fastsim-execution-plan/1", digest="")
    legacy = replace(
        candidate,
        digest=content_digest(candidate.to_dict(include_digest=False, portable=True)),
    )

    with pytest.raises(RuntimeInvariantError, match=r"ExecutionPlan.schema must be 'fastsim-execution-plan/2'"):
        project_execution_plan(legacy)


def test_plugins_stay_above_world_lowering_and_preserve_the_physical_scene(plan_factory) -> None:
    without_plugin = project_execution_plan(plan_factory())
    with_plugin = project_execution_plan(
        plan_factory(
            plugins={"reference_control": _reference_control_plugin()},
            precedence=("reference_control",),
        )
    )

    # A plugin changes the complete FastSim Plan identity, but it is not a
    # UniRoboSim scene entity, capability, physics setting, or environment.
    assert with_plugin.plan_digest != without_plugin.plan_digest
    assert with_plugin.world_spec.world_id != without_plugin.world_spec.world_id
    assert with_plugin.world_spec.physics == without_plugin.world_spec.physics
    assert with_plugin.world_spec.environments == without_plugin.world_spec.environments
    assert with_plugin.world_spec.entities == without_plugin.world_spec.entities
    assert with_plugin.world_spec.requirements == without_plugin.world_spec.requirements
    assert with_plugin.world_spec.schema_version == without_plugin.world_spec.schema_version
    assert with_plugin.articulations == without_plugin.articulations


def test_control_precedence_may_name_present_plan_plugins_but_not_missing_instances(plan_factory) -> None:
    project_execution_plan(
        plan_factory(
            plugins={"reference_control": _reference_control_plugin()},
            precedence=("reference_control",),
        )
    )

    with pytest.raises(RuntimeInvariantError, match="names missing plugin instances"):
        project_execution_plan(plan_factory(precedence=("reference_control",)))


def test_plugin_mapping_remains_fail_closed_when_not_immutable(plan_factory) -> None:
    plan = plan_factory()
    candidate = replace(plan, plugins={}, digest="")
    tampered = replace(
        candidate,
        digest=content_digest(candidate.to_dict(include_digest=False, portable=True)),
    )

    with pytest.raises(RuntimeInvariantError, match="plugins must be an immutable mapping"):
        project_execution_plan(tampered)


@pytest.mark.parametrize("duplicate", [("reference_control", "reference_control")])
def test_control_precedence_remains_fail_closed_for_duplicates(plan_factory, duplicate) -> None:
    with pytest.raises(RuntimeInvariantError, match="must not contain duplicates"):
        project_execution_plan(
            plan_factory(
                plugins={"reference_control": _reference_control_plugin()},
                precedence=duplicate,
            )
        )


@pytest.mark.parametrize(
    ("mutator", "message"),
    [
        (lambda plan: _with_runtime(plan, unsupported=True), "runtime has an unsupported shape"),
        (lambda plan: _with_control(plan, unsupported=True), "control has an unsupported shape"),
        (
            lambda plan: _with_entity_field(plan, "unsupported", True),
            "has an unsupported compiled shape",
        ),
        (
            lambda plan: _with_runtime(plan, sensor_hz={"camera.rgb": 50.0}),
            "must be an integer for rate_policy=exact",
        ),
    ],
)
def test_plugins_do_not_mask_unsupported_world_fields(plan_factory, mutator, message: str) -> None:
    plan = plan_factory(
        plugins={"reference_control": _reference_control_plugin()},
        precedence=("reference_control",),
    )

    with pytest.raises(RuntimeInvariantError, match=message):
        project_execution_plan(mutator(plan))


def test_proximity_physics_activation_is_explicitly_negotiated_and_projected(plan_factory) -> None:
    plan = _with_runtime(
        _multi_entity_plan(plan_factory(backend="isaaclab")),
        physics_activation={
            "hysteresis_m": 0.75,
            "mode": "proximity",
            "radius_m": 3.0,
            "update_hz": 5.0,
        },
    )

    projection = project_execution_plan(plan)
    metadata = projection.world_spec.metadata["fastsim_physics_activation"]

    assert metadata["mode"] == "proximity"
    assert metadata["radius_m"] == 3.0
    assert metadata["hysteresis_m"] == 0.75
    assert metadata["update_interval_steps"] == 48
    assert metadata["anchor_paths"] == ("/robots/alpha", "/robots/beta")
    assert metadata["managed_paths"] == ("/objects/cube",)
    assert "physics.activation.proximity@1" in {
        requirement.capability.value for requirement in projection.world_spec.requirements
    }


def test_full_physics_activation_keeps_backend_world_on_existing_path(plan_factory) -> None:
    baseline = project_execution_plan(plan_factory())
    explicit_full = project_execution_plan(
        _with_runtime(
            plan_factory(),
            physics_activation={
                "hysteresis_m": 0.75,
                "mode": "full",
                "radius_m": 3.0,
                "update_hz": 5.0,
            },
        )
    )

    assert "fastsim_physics_activation" not in baseline.world_spec.metadata
    assert "fastsim_physics_activation" not in explicit_full.world_spec.metadata
    assert "physics.activation.proximity@1" not in {
        requirement.capability.value for requirement in explicit_full.world_spec.requirements
    }


def test_observation_descriptors_use_only_pinned_alias_metadata(plan_factory) -> None:
    projection = project_execution_plan(plan_factory())
    providers = observation_providers(projection)
    descriptors = [provider.descriptor for provider in providers]

    assert [item.key.value for item in descriptors] == ["robot.joint_position", "robot.joint_velocity"]
    assert {item.entity_id.value for item in descriptors} == {"robots.franka"}
    assert {item.provider for item in descriptors} == {"bulletphysics.pybullet"}
    assert {item.provider_version for item in descriptors} == {"0.9.4"}
    assert {item.shape for item in descriptors} == {(7,)}
    assert all(item.required and item.max_age_ticks == 0 for item in descriptors)


def test_locked_observation_demand_avoids_sampling_unused_articulation_channels(plan_factory) -> None:
    plugin = _reference_control_plugin()
    plugin["requirements"] = {"observation_demand": ["robot.joint_position"]}
    projection = project_execution_plan(
        plan_factory(plugins={"reference_control": plugin}, precedence=("reference_control",))
    )

    assert projection.observation_demand == ("robot.joint_position",)
    assert [provider.descriptor.key.value for provider in observation_providers(projection)] == [
        "robot.joint_position"
    ]


@pytest.mark.parametrize(
    ("launch_profile", "connection_mode"),
    [
        ("visible", "gui"),
        ("headless", "direct"),
        ("headless-physics", "direct"),
    ],
)
def test_launch_profile_is_projected_with_profile_aware_pybullet_diagnostics(
    plan_factory, launch_profile: str, connection_mode: str
) -> None:
    projection = project_execution_plan(plan_factory(launch_profile=launch_profile))

    assert projection.launch_profile == launch_profile
    assert projection.world_spec.metadata["fastsim_launch_profile"] == launch_profile
    assert projection.backend.runtime_connection_mode == connection_mode
    assert backend_alias("pybullet").runtime_connection_mode == "direct"


@pytest.mark.parametrize("launch_profile", [None, True, "unknown"])
def test_projection_rejects_noncanonical_launch_profile(plan_factory, launch_profile: object) -> None:
    plan = _with_runtime(plan_factory(), launch_profile=launch_profile)

    with pytest.raises(RuntimeInvariantError, match=r"runtime\.launch_profile is unsupported"):
        project_execution_plan(plan)


def test_omitted_physics_profile_projects_balanced_compatibility_default(plan_factory) -> None:
    projection = project_execution_plan(plan_factory())

    assert projection.physics_profile == "balanced"
    assert projection.world_spec.metadata["fastsim_physics_profile"] == "balanced"


@pytest.mark.parametrize("physics_profile", ["balanced", "accurate"])
def test_physics_profile_is_projected_as_locked_world_intent(plan_factory, physics_profile: str) -> None:
    projection = project_execution_plan(_with_runtime(plan_factory(), physics_profile=physics_profile))

    assert projection.physics_profile == physics_profile
    assert projection.world_spec.metadata["fastsim_physics_profile"] == physics_profile


@pytest.mark.parametrize("physics_profile", [None, True, "fast", "unknown"])
def test_projection_rejects_noncanonical_physics_profile(plan_factory, physics_profile: object) -> None:
    plan = _with_runtime(plan_factory(), physics_profile=physics_profile)

    with pytest.raises(RuntimeInvariantError, match=r"runtime\.physics_profile is unsupported"):
        project_execution_plan(plan)


@pytest.mark.parametrize("physics_hz", [60.0, 120.0, 240.0])
def test_equal_explicit_physics_and_control_rates_remain_projectable(plan_factory, physics_hz: float) -> None:
    plan = _with_runtime(plan_factory(), physics_hz=physics_hz, control_hz=physics_hz)

    projection = project_execution_plan(plan)

    assert projection.physics_dt_seconds == pytest.approx(1.0 / physics_hz)
    assert projection.world_spec.physics.time_step_seconds == pytest.approx(1.0 / physics_hz)
    assert projection.control_hz == physics_hz


@pytest.mark.parametrize(
    ("physics_hz", "control_hz", "rate_policy"),
    ((60.0, 30.0, "exact"), (120.0, 30.0, "exact"), (100.0, 30.0, "accumulate")),
)
def test_compiler_supported_control_rates_project_independently_from_physics(
    plan_factory,
    physics_hz: float,
    control_hz: float,
    rate_policy: str,
) -> None:
    plan = _with_runtime(
        plan_factory(),
        physics_hz=physics_hz,
        control_hz=control_hz,
        rate_policy=rate_policy,
    )

    projection = project_execution_plan(plan)
    capabilities = PlanControlCapabilities(projection)
    capability = capabilities.resolve(capabilities.resources[0])

    assert projection.physics_dt_seconds == pytest.approx(1.0 / physics_hz)
    assert projection.world_spec.physics.time_step_seconds == pytest.approx(1.0 / physics_hz)
    assert projection.control_hz == control_hz
    assert projection.rate_policy == rate_policy
    assert capability.max_command_rate_hz == pytest.approx(control_hz)


def test_projection_revalidates_exact_control_ratio_for_programmatic_plans(plan_factory) -> None:
    plan = _with_runtime(plan_factory(), physics_hz=60.0, control_hz=40.0, rate_policy="exact")

    with pytest.raises(RuntimeInvariantError, match="physics_hz/control_hz must be an integer"):
        project_execution_plan(plan)


@pytest.mark.parametrize(
    ("overrides", "message"),
    [
        ({"scale": (2.0, 1.0, 1.0)}, "articulation scale must be uniform"),
        ({"scale": (0.0, 0.0, 0.0)}, "scale must contain only positive finite numbers"),
        ({"entity_kind": "object", "entity_id": "objects.cube"}, "component kind 'robot' differs"),
        ({"initial_joints": {"panda_joint1": {"velocity": 0.1}}}, "initial velocity"),
        (
            {"joint_units": {**{f"panda_joint{i}": "rad" for i in range(1, 7)}, "panda_joint7": "degree"}},
            "must use m or rad",
        ),
        ({"resource_sha256": "0" * 64}, "resource digest mismatch"),
        ({"capabilities": ("robot.unspecified",)}, "capabilities are not mapped"),
        ({"scale": (True, True, True)}, "scale must be a 3-element numeric tuple"),
        ({"xyz_m": (True, 0.0, 0.0)}, "pose.xyz_m must be a 3-element numeric tuple"),
        ({"quat_xyzw": (0.0, 0.0, 0.0)}, "pose.quat_xyzw must be a 4-element numeric tuple"),
        ({"quat_xyzw": (0.0, 0.0, 0.0, 0.0)}, "pose.quat_xyzw must have unit norm"),
    ],
)
def test_unrepresentable_plan_fields_fail_closed(plan_factory, overrides, message: str) -> None:
    with pytest.raises(RuntimeInvariantError, match=message):
        project_execution_plan(plan_factory(**overrides))


_GIANT_INTEGER = 10**400


@pytest.mark.parametrize(
    ("source", "message"),
    (
        ("physics_hz", "runtime.physics_hz must be finite and positive"),
        ("control_hz", "runtime.control_hz must be finite and positive"),
        ("scale", "scale must contain only finite numbers"),
        ("position", "pose.xyz_m must contain only finite numbers"),
        ("orientation", "pose.quat_xyzw must contain only finite numbers"),
        ("joint", "joint 'panda_joint1' position must be finite"),
        ("joint_position", "joint 'panda_joint1' position must be finite"),
        ("joint_velocity", "joint 'panda_joint1' has unrepresentable initial velocity"),
    ),
)
def test_giant_portable_integers_are_typed_at_every_float_lowering_boundary(
    plan_factory, source: str, message: str
) -> None:
    if source in {"physics_hz", "control_hz"}:
        plan = _with_runtime(plan_factory(), **{source: _GIANT_INTEGER})
    elif source == "scale":
        plan = plan_factory(scale=(_GIANT_INTEGER, 1, 1))
    elif source == "position":
        plan = plan_factory(xyz_m=(_GIANT_INTEGER, 0, 0))
    elif source == "orientation":
        plan = plan_factory(quat_xyzw=(_GIANT_INTEGER, 0, 0, 1))
    elif source == "joint":
        plan = plan_factory(initial_joints={"panda_joint1": _GIANT_INTEGER})
    elif source == "joint_position":
        plan = plan_factory(initial_joints={"panda_joint1": {"position": _GIANT_INTEGER}})
    elif source == "joint_velocity":
        plan = plan_factory(initial_joints={"panda_joint1": {"velocity": _GIANT_INTEGER}})
    else:  # pragma: no cover - the parameter list is closed above.
        raise AssertionError(f"unknown numeric boundary: {source}")

    with pytest.raises(RuntimeInvariantError, match=message) as caught:
        project_execution_plan(plan)

    assert "unirobosim.plan_lowering" in str(caught.value)
    assert isinstance(caught.value.__cause__, OverflowError)


def test_unknown_backend_fails_without_importing_an_adapter(plan_factory) -> None:
    with pytest.raises(RuntimeInvariantError, match=r"unirobosim.discovery.*unsupported"):
        project_execution_plan(plan_factory(backend="unknown"))


def test_alias_separates_provider_asset_formats_from_fastsim_execution_profile() -> None:
    pybullet = backend_alias("pybullet")
    assert pybullet.provider_version == "0.9.4"
    assert pybullet.contract_version == "v0alpha5"
    assert pybullet.required_capabilities == ("runtime.diagnostics@1",)
    assert pybullet.provider_articulation_asset_formats == ("model/vnd.urdf+xml",)
    assert tuple((item.media_type, item.suffixes) for item in pybullet.fastsim_articulation_asset_formats) == (
        ("model/vnd.urdf+xml", (".urdf",)),
    )

    mujoco = backend_alias("mujoco")
    assert mujoco.provider_articulation_asset_formats == (
        "application/xml",
        "model/vnd.mujoco.mjcf+xml",
        "model/vnd.urdf+xml",
    )
    assert tuple((item.media_type, item.suffixes) for item in mujoco.fastsim_articulation_asset_formats) == (
        ("model/vnd.urdf+xml", (".urdf",)),
    )

    isaaclab = backend_alias("isaaclab")
    assert isaaclab.provider_articulation_asset_formats == ("model/vnd.usd",)
    assert tuple((item.media_type, item.suffixes) for item in isaaclab.fastsim_articulation_asset_formats) == (
        ("model/vnd.usd", (".usd", ".usda", ".usdc")),
    )

    for name, provider_version in (("mujoco", "0.9.4"), ("isaaclab", "0.10.25")):
        alias = backend_alias(name)
        assert alias.provider_version == provider_version
        assert alias.contract_version == ("v0alpha6" if name == "isaaclab" else "v0alpha5")
        assert alias.required_capabilities == ()
        assert alias.runtime_connection_mode is None
        assert alias.native_clients_per_environment is None


def test_builtin_backend_alias_provenance_is_frozen_to_the_release_matrix() -> None:
    assert {
        name: (
            backend_alias(name).distribution,
            backend_alias(name).entry_point_value,
            backend_alias(name).provider_id,
            backend_alias(name).provider_version,
            backend_alias(name).contract_version,
        )
        for name in ("pybullet", "mujoco", "isaaclab", "genesis")
    } == {
        "genesis": (
            "unirobosim-genesis",
            "unirobosim_genesis:create_provider",
            "genesis-world.genesis",
            "0.1.1",
            "v0alpha6",
        ),
        "pybullet": (
            "unirobosim-pybullet",
            "unirobosim_pybullet:create_provider",
            "bulletphysics.pybullet",
            "0.9.4",
            "v0alpha5",
        ),
        "mujoco": (
            "unirobosim-mujoco",
            "unirobosim_mujoco:create_provider",
            "google-deepmind.mujoco",
            "0.9.4",
            "v0alpha5",
        ),
        "isaaclab": (
            "unirobosim-isaaclab",
            "unirobosim_isaaclab:create_easy_provider",
            "nvidia.isaaclab",
            "0.10.25",
            "v0alpha6",
        ),
    }


@pytest.mark.parametrize("advertises_attachment", [False, True])
def test_genesis_descriptor_must_advertise_pinned_compilation_capability(plan_factory, advertises_attachment):
    from unirobosim.api import CapabilityDeclaration, CapabilityId, CapabilitySet, ProviderDescriptor

    capabilities = CapabilitySet(
        (CapabilityDeclaration(CapabilityId("scene.command.attachment@1")),) if advertises_attachment else ()
    )
    descriptor = ProviderDescriptor(
        provider_id="genesis-world.genesis",
        display_name="Genesis descriptor fixture",
        version="0.1.1",
        contract_version="v0alpha6",
        capabilities=capabilities,
        supported_world_schema_versions=("unirobosim.world/v0alpha6",),
    )
    projection = project_execution_plan(plan_factory(backend="genesis"))
    assert "scene.command.attachment@1" in {item.capability.value for item in projection.world_spec.requirements}
    adapter = _UniRoboSimAdapter(projection)
    if advertises_attachment:
        adapter._verify_descriptor(descriptor)
    else:
        with pytest.raises(RuntimeInvariantError, match="lacks pinned compilation capabilities"):
            adapter._verify_descriptor(descriptor)


def test_alias_rejects_profile_formats_outside_provider_or_without_explicit_suffixes() -> None:
    alias = backend_alias("pybullet")

    with pytest.raises(ValueError, match="provider-supported subset"):
        replace(
            alias,
            fastsim_articulation_asset_formats=(ArticulationAssetFormat("model/vnd.usd", (".usd",)),),
        )
    with pytest.raises(ValueError, match="suffix rules must be explicit"):
        replace(
            alias,
            fastsim_articulation_asset_formats=(ArticulationAssetFormat("model/vnd.urdf+xml", ("URDF",)),),
        )


@pytest.mark.parametrize(
    ("backend", "media_type", "suffix"),
    [
        ("pybullet", "model/vnd.urdf+xml", ".urdf"),
        ("mujoco", "model/vnd.urdf+xml", ".urdf"),
        ("genesis", "model/vnd.urdf+xml", ".urdf"),
        ("isaaclab", "model/vnd.usd", ".usdc"),
    ],
)
def test_backend_only_switch_selects_the_native_droid_variant(
    plan_factory,
    backend: str,
    media_type: str,
    suffix: str,
) -> None:
    plan = plan_factory(backend=backend)

    projection = project_execution_plan(plan)
    articulation = projection.articulations[0]

    assert plan.components[0].identity == "robot://droid"
    assert plan.components[0].variant == backend
    assert projection.backend.alias == backend
    assert articulation.asset_media_type == media_type
    assert Path(articulation.asset_path).suffix == suffix
    assert articulation.asset_requested_uri == plan.components[0].resources[0].requested_uri
    assert articulation.asset_resolved_uri == plan.components[0].resources[0].resolved_uri
    assert articulation.asset_cache_hit is True
    assert projection.world_spec.entities[0].asset_uri == Path(articulation.asset_path).as_uri()


@pytest.mark.parametrize("backend", ["isaaclab", "genesis"])
@pytest.mark.parametrize("suffix", [".usd", ".usda", ".usdc"])
def test_usd_suffix_rules_are_explicit(plan_factory, tmp_path: Path, suffix: str, backend: str) -> None:
    plan = plan_factory(backend="isaaclab")
    original = plan.components[0].resources[0]
    asset = (tmp_path / f"droid{suffix}").resolve()
    asset.write_bytes(b"usd-articulation-test")
    resource = replace(
        original,
        local_path=str(asset),
        requested_uri=str(asset),
        resolved_uri=asset.as_uri(),
        sha256=hashlib.sha256(asset.read_bytes()).hexdigest(),
    )

    plan = _seal_plan(replace(plan, backend=backend))
    projection = project_execution_plan(_with_resources(plan, (resource,)))

    assert projection.backend.alias == backend
    assert projection.articulations[0].asset_media_type == "model/vnd.usd"
    assert projection.world_spec.entities[0].asset_uri == asset.as_uri()


_UNSELECTED_RESOURCE_FAILURES = (
    "missing",
    "non_regular",
    "relative_path",
    "path_escape",
    "digest_mismatch",
    "resolved_uri_mismatch",
    "cache_hit_false",
    "cache_hit_non_exact",
    "requested_uri_empty",
    "requested_uri_invalid",
    "duplicate_name",
    "simulation_role_ambiguity",
    "media_type_invalid",
    "suffix_mismatch",
    "name_non_exact",
    "role_non_exact",
    "media_type_non_exact",
    "sha256_non_exact",
    "local_path_non_exact",
    "requested_uri_non_exact",
    "resolved_uri_non_exact",
    "name_too_long",
    "role_too_long",
    "media_type_too_long",
    "sha256_too_long",
    "local_path_too_long",
    "requested_uri_too_long",
    "resolved_uri_too_long",
)


def _tamper_unselected_resource(
    resources: tuple[ResourceRecord, ...],
    index: int,
    case: str,
    tmp_path: Path,
) -> tuple[ResourceRecord, ...]:
    tampered = list(resources)
    resource = tampered[index]
    source_path = Path(resource.local_path)
    if case == "missing":
        missing = (tmp_path / f"missing-{index}{source_path.suffix}").absolute()
        resource = replace(
            resource,
            local_path=str(missing),
            requested_uri=str(missing),
            resolved_uri=missing.as_uri(),
        )
    elif case == "non_regular":
        directory = (tmp_path / f"directory-{index}{source_path.suffix}").absolute()
        directory.mkdir()
        resource = replace(
            resource,
            local_path=str(directory),
            requested_uri=str(directory),
            resolved_uri=directory.as_uri(),
        )
    elif case == "relative_path":
        resource = replace(resource, local_path=source_path.name)
    elif case == "path_escape":
        symlink = (tmp_path / f"symlink-{index}{source_path.suffix}").absolute()
        symlink.symlink_to(source_path)
        resource = replace(
            resource,
            local_path=str(symlink),
            requested_uri=str(symlink),
            resolved_uri=symlink.as_uri(),
        )
    elif case == "digest_mismatch":
        resource = replace(resource, sha256="0" * 64)
    elif case == "resolved_uri_mismatch":
        resource = replace(resource, resolved_uri="file:///definitely/not-the-resource.bin")
    elif case == "cache_hit_false":
        resource = replace(resource, cache_hit=False)
    elif case == "cache_hit_non_exact":
        resource = replace(resource, cache_hit=1)
    elif case == "requested_uri_empty":
        resource = replace(resource, requested_uri="")
    elif case == "requested_uri_invalid":
        resource = replace(resource, requested_uri="https://[invalid")
    elif case == "duplicate_name":
        resource = replace(resource, name=resources[0].name)
    elif case == "simulation_role_ambiguity":
        resource = replace(resource, role="simulation", format=resources[0].format)
    elif case == "media_type_invalid":
        resource = replace(resource, format="model obj")
    elif case == "suffix_mismatch":
        wrong_suffix = ".stl" if resource.format == "model/obj" else ".obj"
        wrong_path = (tmp_path / f"wrong-suffix-{index}{wrong_suffix}").resolve()
        content = source_path.read_bytes()
        wrong_path.write_bytes(content)
        resource = replace(
            resource,
            local_path=str(wrong_path),
            requested_uri=str(wrong_path),
            resolved_uri=wrong_path.as_uri(),
            sha256=hashlib.sha256(content).hexdigest(),
        )
    elif case == "name_non_exact":
        resource = replace(resource, name=1)
    elif case == "role_non_exact":
        resource = replace(resource, role=1)
    elif case == "media_type_non_exact":
        resource = replace(resource, format=1)
    elif case == "sha256_non_exact":
        resource = replace(resource, sha256=1)
    elif case == "local_path_non_exact":
        resource = replace(resource, local_path=source_path)
    elif case == "requested_uri_non_exact":
        resource = replace(resource, requested_uri=1)
    elif case == "resolved_uri_non_exact":
        resource = replace(resource, resolved_uri=source_path)
    elif case == "name_too_long":
        resource = replace(resource, name="n" * 129)
    elif case == "role_too_long":
        resource = replace(resource, role="r" * 129)
    elif case == "media_type_too_long":
        resource = replace(resource, format=f"model/{'m' * 65}")
    elif case == "sha256_too_long":
        resource = replace(resource, sha256="0" * 65)
    elif case == "local_path_too_long":
        resource = replace(resource, local_path=f"/{'p' * 4096}")
    elif case == "requested_uri_too_long":
        resource = replace(resource, requested_uri="u" * 2049)
    elif case == "resolved_uri_too_long":
        resource = replace(resource, resolved_uri="r" * 2049)
    else:  # pragma: no cover - the case matrix is closed above.
        raise AssertionError(f"unknown resource tamper case: {case}")
    tampered[index] = resource
    return tuple(tampered)


@pytest.mark.parametrize("resource_index", [1, 2], ids=["second-resource", "third-resource"])
@pytest.mark.parametrize("case", _UNSELECTED_RESOURCE_FAILURES)
def test_every_second_and_third_resource_acquisition_tamper_fails_closed(
    plan_factory,
    tmp_path: Path,
    resource_index: int,
    case: str,
) -> None:
    base = _multi_entity_plan(plan_factory())
    resources = _three_resources(base, "objects.cube", tmp_path)
    tampered = _tamper_unselected_resource(resources, resource_index, case, tmp_path)
    candidate = _with_component_resources(base, "objects.cube", tampered)

    with pytest.raises(RuntimeInvariantError) as caught:
        project_execution_plan(candidate)

    message = str(caught.value)
    assert message.startswith("unirobosim.plan_lowering: ")
    assert len(message.encode("utf-8")) <= 512
    assert caught.value.__cause__ is None
    assert caught.value.__context__ is None
    assert "robots.alpha" not in message
    assert "articulations.microwave" not in message
    assert all(resource.local_path not in message for resource in resources)


def test_component_resource_order_must_remain_canonical(plan_factory, tmp_path: Path) -> None:
    base = _multi_entity_plan(plan_factory())
    model, visual, collision = _three_resources(base, "objects.cube", tmp_path)
    candidate = _with_component_resources(base, "objects.cube", (model, collision, visual))

    with pytest.raises(RuntimeInvariantError, match="must use canonical name order"):
        project_execution_plan(candidate)


@pytest.mark.parametrize(
    ("world", "entity_id"),
    [
        ("multi", "robots.alpha"),
        ("multi", "articulations.microwave"),
        ("multi", "objects.cube"),
        ("environment", "environment"),
    ],
)
def test_every_physical_kind_revalidates_unselected_resource_content(
    plan_factory,
    tmp_path: Path,
    world: str,
    entity_id: str,
) -> None:
    base = _multi_entity_plan(plan_factory()) if world == "multi" else _environment_plan(plan_factory())
    resources = list(_three_resources(base, entity_id, tmp_path))
    resources[1] = replace(resources[1], sha256="0" * 64)
    candidate = _with_component_resources(base, entity_id, tuple(resources))

    with pytest.raises(RuntimeInvariantError, match="component resource 2 digest mismatch") as caught:
        project_execution_plan(candidate)

    assert caught.value.__cause__ is None
    assert caught.value.__context__ is None


def test_ambiguous_tampered_and_escaping_resources_fail_closed(plan_factory, tmp_path: Path) -> None:
    plan = plan_factory()
    resource = plan.components[0].resources[0]
    original_path = Path(resource.local_path)

    escaped_path = tmp_path / "symlink-escape.urdf"
    escaped_path.symlink_to(original_path)
    missing_path = tmp_path / "missing.urdf"
    wrong_extension = tmp_path / "robot.obj"
    wrong_extension.write_bytes(original_path.read_bytes())
    wrong_extension_digest = hashlib.sha256(wrong_extension.read_bytes()).hexdigest()

    cases = {
        "zero": ((), "requires exactly one simulation articulation resource"),
        "multiple": (
            (resource, replace(resource, name="alternate-model")),
            "requires exactly one simulation articulation resource",
        ),
        "path_escape": (
            (
                replace(
                    resource,
                    local_path=str(escaped_path.absolute()),
                    resolved_uri=escaped_path.absolute().as_uri(),
                ),
            ),
            "canonical regular .urdf",
        ),
        "missing": (
            (
                replace(
                    resource,
                    local_path=str(missing_path),
                    resolved_uri=missing_path.as_uri(),
                ),
            ),
            "resource path is invalid",
        ),
        "media": (
            (replace(resource, format="model/obj"),),
            "requires exactly one simulation articulation resource",
        ),
        "extension": (
            (
                replace(
                    resource,
                    local_path=str(wrong_extension),
                    resolved_uri=wrong_extension.as_uri(),
                    sha256=wrong_extension_digest,
                ),
            ),
            "canonical regular .urdf",
        ),
        "digest": ((replace(resource, sha256="0" * 64),), "resource digest mismatch"),
    }

    for name, (resources, message) in cases.items():
        with pytest.raises(RuntimeInvariantError, match=message) as caught:
            project_execution_plan(_with_resources(plan, resources))
        assert "unirobosim.plan_lowering" in str(caught.value), name


def test_isaaclab_resource_selection_and_provenance_fail_closed(plan_factory, tmp_path: Path) -> None:
    plan = plan_factory(backend="isaaclab")
    resource = plan.components[0].resources[0]
    original_path = Path(resource.local_path)
    wrong_suffix = (tmp_path / "droid.urdf").resolve()
    wrong_suffix.write_bytes(original_path.read_bytes())
    wrong_suffix_digest = hashlib.sha256(wrong_suffix.read_bytes()).hexdigest()

    cases = {
        "zero": ((), "requires exactly one simulation articulation resource"),
        "multiple": (
            (resource, replace(resource, name="alternate-model")),
            "requires exactly one simulation articulation resource",
        ),
        "media_is_not_inferred_from_usdc_suffix": (
            (replace(resource, format="model/vnd.urdf+xml"),),
            "requires exactly one simulation articulation resource",
        ),
        "suffix_must_match_declared_media": (
            (
                replace(
                    resource,
                    local_path=str(wrong_suffix),
                    requested_uri=str(wrong_suffix),
                    resolved_uri=wrong_suffix.as_uri(),
                    sha256=wrong_suffix_digest,
                ),
            ),
            "canonical regular .usd/.usda/.usdc",
        ),
        "digest": ((replace(resource, sha256="0" * 64),), "resource digest mismatch"),
        "resolved_uri": (
            (replace(resource, resolved_uri="https://invalid.example/droid.usdc"),),
            "component resource 1 local provenance is inconsistent",
        ),
        "requested_uri": (
            (replace(resource, requested_uri=""),),
            "component resource 1 local provenance is inconsistent",
        ),
        "cache_hit": (
            (replace(resource, cache_hit=1),),
            "component resource 1 local provenance is inconsistent",
        ),
    }

    for name, (resources, message) in cases.items():
        with pytest.raises(RuntimeInvariantError, match=message) as caught:
            project_execution_plan(_with_resources(plan, resources))
        assert "unirobosim.plan_lowering" in str(caught.value), name


def test_projection_is_byte_equivalent_in_two_fresh_processes(plan_factory) -> None:
    plan = plan_factory()
    payload = json.dumps(plan.to_dict(portable=False), sort_keys=True)
    outputs: list[bytes] = []
    for _ in range(2):
        command = (sys.executable, "-B", "-c", _FRESH_PROJECTION_SCRIPT)
        assert command[:3] == (sys.executable, "-B", "-c")
        completed = subprocess.run(
            command,
            input=payload,
            capture_output=True,
            text=True,
            timeout=10,
            check=False,
        )
        assert completed.returncode == 0, completed.stderr
        outputs.append(completed.stdout.encode("utf-8"))

    assert outputs[0] == outputs[1]
    normalized = json.loads(outputs[0])
    assert normalized["id_map"] == [
        {
            "entity_id": "robots.franka",
            "path": "/robots/franka",
            "joints": [f"panda_joint{index}" for index in range(1, 8)],
            "groups": [["arm", [f"panda_joint{index}" for index in range(1, 8)]]],
        }
    ]
