from __future__ import annotations

import hashlib
from dataclasses import replace
from pathlib import Path

import pytest

from fastsim.integrations.unirobosim.projection import project_execution_plan
from fastsim.plan import ExecutionPlan, ResolvedComponent, ResourceRecord, ScenarioPlan, content_digest, freeze, thaw
from fastsim.runtime import RuntimeInvariantError


def _resource(path: Path, *, name: str, role: str, media_type: str, dependencies: tuple[str, ...] = ()):
    digest = hashlib.sha256(path.read_bytes()).hexdigest()
    return ResourceRecord(
        name=name,
        role=role,
        format=media_type,
        requested_uri=str(path),
        resolved_uri=path.as_uri(),
        local_path=str(path),
        sha256=digest,
        cache_hit=True,
        dependencies=dependencies,
    )


def _seal(plan: ExecutionPlan) -> ExecutionPlan:
    return replace(plan, digest=content_digest(plan.to_dict(include_digest=False, portable=True)))


def _composite_plan(
    tmp_path: Path,
    *,
    composite: bool = True,
    complete_closure: bool = True,
    unbound_rigid_mode: object | None = None,
    static: object | None = None,
) -> ExecutionPlan:
    layer = (tmp_path / "scene.usda").resolve()
    texture = (tmp_path / "albedo.png").resolve()
    layer.write_text("#usda 1.0\n", encoding="utf-8")
    texture.write_bytes(b"png")
    layer_resource = _resource(
        layer,
        name="scene",
        role="simulation",
        media_type="model/vnd.usd",
        dependencies=("texture",) if complete_closure else (),
    )
    texture_resource = _resource(texture, name="texture", role="texture", media_type="image/png")
    composite_marker = {"schema": "fastsim-composite-scene/1"}
    if unbound_rigid_mode is not None:
        composite_marker["unbound_rigid_mode"] = unbound_rigid_mode
    environment_semantics = {"composite": composite_marker} if composite else {}
    environment_component = ResolvedComponent(
        requested="scene://room@1.0.0",
        identity="scene://room",
        version="1.0.0",
        kind="environment",
        manifest_sha256="a" * 64,
        manifest_source=str(tmp_path / "room.yaml"),
        variant="isaaclab",
        capabilities=(),
        requires=(),
        semantics=freeze(environment_semantics),
        defaults=freeze({}),
        config_schema=freeze({}),
        resources=(layer_resource, texture_resource),
    )
    binding = {
        "schema": "fastsim-embedded-entity/1",
        "container_entity_id": "environment",
        "root_body_prim_path": "root/cabinet/base",
        "link_prims": [
            {"name": "base", "prim_path": "root/cabinet/base"},
            {"name": "door", "prim_path": "root/cabinet/door"},
        ],
        "joint_prims": [{"name": "hinge", "prim_path": "root/cabinet/hinge"}],
    }
    articulation_semantics = {
        "groups": {"door": ["hinge"]},
        "joint_units": {"hinge": "rad"},
        "joints": ["hinge"],
        "links": ["base", "door"],
        "embedded_binding": binding,
    }
    articulation_component = ResolvedComponent(
        requested="articulation://door@1.0.0",
        identity="articulation://door",
        version="1.0.0",
        kind="articulation",
        manifest_sha256="b" * 64,
        manifest_source=str(tmp_path / "door.yaml"),
        variant="isaaclab",
        capabilities=(),
        requires=(),
        semantics=freeze(articulation_semantics),
        defaults=freeze({}),
        config_schema=freeze({}),
        resources=(),
    )

    def entity(entity_id: str, kind: str, component: ResolvedComponent, semantics: dict[str, object]):
        return {
            "capabilities": [],
            "component": {
                "identity": component.identity,
                "manifest_sha256": component.manifest_sha256,
                "variant": component.variant,
                "version": component.version,
            },
            "enabled": True,
            "id": entity_id,
            "initial_state": {"joints": {}} if kind == "articulation" else {},
            "kind": kind,
            "mount": None,
            "params": {},
            "pose": {"quat_xyzw": [0.0, 0.0, 0.0, 1.0], "xyz_m": [0.0, 0.0, 0.0]},
            "resources": [resource.to_scenario_dict() for resource in component.resources],
            "scale": [1.0, 1.0, 1.0],
            "semantics": semantics,
        }

    entities = {
        "articulations.door": entity(
            "articulations.door", "articulation", articulation_component, articulation_semantics
        ),
        "environment": entity("environment", "environment", environment_component, environment_semantics),
    }
    if static is not None:
        entities["environment"]["static"] = static
    scene = {"articulations": {"door": entities["articulations.door"]}, "environment": entities["environment"]}
    scenario = ScenarioPlan(
        schema="fastsim-scenario-plan/1",
        source=freeze({"authoring_path": "scenario", "kind": "inline"}),
        scene=freeze(scene),
        behavior=None,
        evaluation=None,
        digest=content_digest(
            {"behavior": None, "evaluation": None, "scene": scene, "schema": "fastsim-scenario-plan/1"}
        ),
    )
    return _seal(
        ExecutionPlan(
            schema="fastsim-execution-plan/2",
            name="composite",
            backend="isaaclab",
            runtime=freeze(
                {
                    "control_hz": 30.0,
                    "launch_profile": "headless",
                    "physics_hz": 60.0,
                    "rate_policy": "exact",
                    "seed": 0,
                    "sensor_hz": {},
                }
            ),
            scenario=scenario,
            entities=freeze(entities),
            control=freeze({"default_robot": None, "precedence": []}),
            plugins=freeze({}),
            components=(articulation_component, environment_component),
            provenance=freeze({}),
            authoring_sha256="c" * 64,
            effective_sha256="d" * 64,
            digest="",
        )
    )


def test_composite_scene_and_embedded_articulation_lower_to_v6_without_respawn(tmp_path: Path) -> None:
    projection = project_execution_plan(_composite_plan(tmp_path))

    assert projection.world_spec.schema_version == "unirobosim.world/v0alpha6"
    specs = {entity.path.value: entity for entity in projection.world_spec.entities}
    assert specs["/environment"].kind.value == "composite_scene"
    embedded = specs["/environment/articulations/door"]
    assert embedded.kind.value == "articulation"
    assert embedded.asset_uri is None
    assert embedded.embedded_binding.container_path.value == "/environment"
    assert tuple(item.logical_name for item in embedded.embedded_binding.joint_prims) == ("hinge",)
    capabilities = {item.capability.value for item in projection.world_spec.requirements}
    assert {"scene.composite@1", "entity.embedded-binding@1"} <= capabilities
    entries = {entry.resource_id: entry for entry in projection.build_input.manifest.entries}
    assert set(entries) == {"environment/scene", "environment/texture"}
    assert entries["environment/scene"].dependencies == ("environment/texture",)
    assert projection.articulation("articulations.door").embedded is True


def test_composite_scene_xyz_scale_reaches_portable_world_and_capability(tmp_path: Path) -> None:
    plan = _composite_plan(tmp_path)
    entities = thaw(plan.entities)
    entities["environment"]["scale"] = [0.1, 0.2, 0.15]
    scene = {
        "articulations": {"door": entities["articulations.door"]},
        "environment": entities["environment"],
    }
    scenario = replace(
        plan.scenario,
        scene=freeze(scene),
        digest=content_digest(
            {"behavior": None, "evaluation": None, "scene": scene, "schema": "fastsim-scenario-plan/1"}
        ),
    )
    plan = _seal(replace(plan, scenario=scenario, entities=freeze(entities), digest=""))

    projection = project_execution_plan(plan)

    environment = next(item for item in projection.world_spec.entities if item.path.value == "/environment")
    assert environment.scale_xyz == (0.1, 0.2, 0.15)
    capabilities = {item.capability.value for item in projection.world_spec.requirements}
    assert "entity.scale.composite_scene@1" in capabilities


def test_composite_kinematic_remainder_is_locked_into_metadata_and_capability(tmp_path: Path) -> None:
    projection = project_execution_plan(_composite_plan(tmp_path, unbound_rigid_mode="kinematic"))

    environment = next(item for item in projection.world_spec.entities if item.path.value == "/environment")
    assert environment.metadata["composite_unbound_rigid_mode"] == "kinematic"
    capabilities = {item.capability.value for item in projection.world_spec.requirements}
    assert "scene.composite.unbound-rigid-mode@1" in capabilities


def test_composite_default_authored_mode_preserves_existing_metadata_and_requirements(tmp_path: Path) -> None:
    projection = project_execution_plan(_composite_plan(tmp_path))

    environment = next(item for item in projection.world_spec.entities if item.path.value == "/environment")
    assert "composite_unbound_rigid_mode" not in environment.metadata
    capabilities = {item.capability.value for item in projection.world_spec.requirements}
    assert "scene.composite.unbound-rigid-mode@1" not in capabilities


def test_environment_static_true_lowers_to_static_unbound_mode_and_capability(tmp_path: Path) -> None:
    projection = project_execution_plan(_composite_plan(tmp_path, static=True))

    environment = next(item for item in projection.world_spec.entities if item.path.value == "/environment")
    assert environment.metadata["composite_unbound_rigid_mode"] == "static"
    capabilities = {item.capability.value for item in projection.world_spec.requirements}
    assert "scene.composite.unbound-rigid-mode@1" in capabilities


def test_environment_static_false_keeps_authored_environment_physics(tmp_path: Path) -> None:
    projection = project_execution_plan(_composite_plan(tmp_path, static=False))

    environment = next(item for item in projection.world_spec.entities if item.path.value == "/environment")
    assert "composite_unbound_rigid_mode" not in environment.metadata
    capabilities = {item.capability.value for item in projection.world_spec.requirements}
    assert "scene.composite.unbound-rigid-mode@1" not in capabilities


def test_environment_static_switch_overrides_legacy_component_mode(tmp_path: Path) -> None:
    projection = project_execution_plan(
        _composite_plan(tmp_path, unbound_rigid_mode="kinematic", static=True)
    )

    environment = next(item for item in projection.world_spec.entities if item.path.value == "/environment")
    assert environment.metadata["composite_unbound_rigid_mode"] == "static"


@pytest.mark.parametrize("static", (0, 1, "true", (), []))
def test_environment_static_rejects_non_boolean_locked_values(tmp_path: Path, static: object) -> None:
    with pytest.raises(RuntimeInvariantError, match="static flag must be boolean"):
        project_execution_plan(_composite_plan(tmp_path, static=static))


@pytest.mark.parametrize("mode", ("dynamic", "KINEMATIC", "", 1, True))
def test_composite_projection_rejects_invalid_unbound_rigid_mode(tmp_path: Path, mode: object) -> None:
    with pytest.raises(RuntimeInvariantError, match="unbound_rigid_mode"):
        project_execution_plan(_composite_plan(tmp_path, unbound_rigid_mode=mode))


def test_composite_dag_selects_one_entry_root_from_153_simulation_usd_resources(tmp_path: Path) -> None:
    plan = _composite_plan(tmp_path)
    environment_component = next(component for component in plan.components if component.kind == "environment")
    root = next(resource for resource in environment_component.resources if resource.name == "scene")
    texture = next(resource for resource in environment_component.resources if resource.name == "texture")
    children: list[ResourceRecord] = []
    for index in range(152):
        path = (tmp_path / f"layer{index:03d}.usda").resolve()
        path.write_text(f"#usda 1.0\n# layer {index}\n", encoding="utf-8")
        children.append(
            _resource(
                path,
                name=f"layer{index:03d}",
                role="simulation",
                media_type="model/vnd.usd",
            )
        )
    dependency_names = tuple(sorted((texture.name, *(resource.name for resource in children))))
    resources = tuple(
        sorted(
            (*children, replace(root, dependencies=dependency_names), texture),
            key=lambda item: item.name,
        )
    )
    replacement = replace(environment_component, resources=resources)
    components = tuple(replacement if component.kind == "environment" else component for component in plan.components)
    entities = thaw(plan.entities)
    entities["environment"]["resources"] = [resource.to_scenario_dict() for resource in resources]
    scene = {
        "articulations": {"door": entities["articulations.door"]},
        "environment": entities["environment"],
    }
    scenario = replace(
        plan.scenario,
        scene=freeze(scene),
        digest=content_digest(
            {"behavior": None, "evaluation": None, "scene": scene, "schema": "fastsim-scenario-plan/1"}
        ),
    )
    plan = _seal(replace(plan, scenario=scenario, entities=freeze(entities), components=components, digest=""))

    projection = project_execution_plan(plan)

    entries = projection.build_input.manifest.entries
    simulation_entries = tuple(entry for entry in entries if entry.role == "simulation")
    assert len(simulation_entries) == 153
    selected = tuple(entry for entry in simulation_entries if entry.selected_simulation_input)
    assert tuple(entry.resource_id for entry in selected) == ("environment/scene",)
    assert len(selected[0].dependencies) == 153


def test_composite_scene_rejects_multiple_disconnected_resource_roots(tmp_path: Path) -> None:
    with pytest.raises(RuntimeInvariantError, match="requires exactly one accepted simulation entry root"):
        project_execution_plan(_composite_plan(tmp_path, complete_closure=False))


def test_unmarked_environment_retains_static_scene_v5_meaning(tmp_path: Path) -> None:
    plan = _composite_plan(tmp_path, composite=False)
    entities = dict(plan.entities)
    entities.pop("articulations.door")
    scene = {"environment": entities["environment"]}
    scenario = replace(
        plan.scenario,
        scene=freeze(scene),
        digest=content_digest(
            {"behavior": None, "evaluation": None, "scene": scene, "schema": "fastsim-scenario-plan/1"}
        ),
    )
    plan = _seal(
        replace(
            plan,
            scenario=scenario,
            entities=freeze(entities),
            components=(plan.components[1],),
            digest="",
        )
    )

    projection = project_execution_plan(plan)

    assert projection.world_spec.schema_version == "unirobosim.world/v0alpha5"
    assert projection.world_spec.entities[0].kind.value == "static_scene"
