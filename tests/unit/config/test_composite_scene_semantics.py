from __future__ import annotations

import copy
from pathlib import Path

import pytest

from fastsim.diagnostics import ConfigCompileError
from fastsim.plan import thaw


def _embedded_semantics() -> dict[str, object]:
    return {
        "groups": {"door": ["hinge"]},
        "joint_units": {"hinge": "rad"},
        "joints": ["hinge"],
        "links": ["base", "door"],
        "embedded_binding": {
            "schema": "fastsim-embedded-entity/1",
            "container_entity_id": "environment",
            "root_body_prim_path": "root/cabinet/base",
            "link_prims": [
                {"name": "base", "prim_path": "root/cabinet/base"},
                {"name": "door", "prim_path": "root/cabinet/door"},
            ],
            "joint_prims": [{"name": "hinge", "prim_path": "root/cabinet/hinge"}],
        },
    }


def _run(tmp_path: Path) -> dict[str, object]:
    return {
        "schema": "fastsim/2",
        "name": "composite-config",
        "backend": "isaaclab",
        "scenario": {
            "scene": {
                "environment": {
                    "asset": {
                        "resources": {
                            "scene": {
                                "uri": str(tmp_path / "scene.usda"),
                                "format": "model/vnd.usd",
                                "role": "simulation",
                                "dependencies": ["texture"],
                            },
                            "texture": {
                                "uri": str(tmp_path / "albedo.png"),
                                "format": "image/png",
                                "role": "texture",
                            },
                        },
                        "semantics": {"composite": {"schema": "fastsim-composite-scene/1"}},
                    }
                },
                "articulations": {"door": {"use": "articulation://embedded-door"}},
            }
        },
    }


def test_composite_and_embedded_semantics_compile_into_deterministic_asset_free_plan(
    component_world,
    tmp_path: Path,
) -> None:
    (tmp_path / "scene.usda").write_text("#usda 1.0\n", encoding="utf-8")
    (tmp_path / "albedo.png").write_bytes(b"png")
    component_world.register("articulation://embedded-door", "articulation", semantics=_embedded_semantics())

    compiled = component_world.compiler().compile_mapping(_run(tmp_path), source_base=tmp_path)
    plan = compiled.execution_plan

    environment = plan.entities["environment"]
    door = plan.entities["articulations.door"]
    assert environment["semantics"]["composite"]["schema"] == "fastsim-composite-scene/1"
    assert door["resources"] == ()
    assert door["semantics"]["embedded_binding"]["container_entity_id"] == "environment"
    environment_component = next(component for component in plan.components if component.kind == "environment")
    resources = {resource.name: resource for resource in environment_component.resources}
    assert resources["scene"].dependencies == ("texture",)
    assert resources["texture"].dependencies == ()
    lock_resources = next(
        component["resources"]
        for component in compiled.lock_dict()["plan"]["components"]
        if component["kind"] == "environment"
    )
    assert next(resource for resource in lock_resources if resource["name"] == "scene")["dependencies"] == ["texture"]


@pytest.mark.parametrize(
    "mutation",
    (
        "missing_container",
        "asset_backed_embedded",
        "binding_order",
        "absolute_prim_path",
        "resource_dependency_cycle",
    ),
)
def test_composite_contract_rejects_ambiguous_or_noncanonical_authoring(
    component_world,
    tmp_path: Path,
    mutation: str,
) -> None:
    (tmp_path / "scene.usda").write_text("#usda 1.0\n", encoding="utf-8")
    (tmp_path / "albedo.png").write_bytes(b"png")
    semantics = _embedded_semantics()
    with_resource = mutation == "asset_backed_embedded"
    if mutation == "missing_container":
        semantics["embedded_binding"]["container_entity_id"] = "missing"
    elif mutation == "binding_order":
        semantics["embedded_binding"]["link_prims"].reverse()
    elif mutation == "absolute_prim_path":
        semantics["embedded_binding"]["root_body_prim_path"] = "/root/cabinet/base"
    with pytest.raises(ConfigCompileError):
        component_world.register(
            "articulation://embedded-door",
            "articulation",
            semantics=semantics,
            with_resource=with_resource,
        )
        run = _run(tmp_path)
        if mutation == "resource_dependency_cycle":
            resources = run["scenario"]["scene"]["environment"]["asset"]["resources"]
            resources["texture"]["dependencies"] = ["scene"]
        component_world.compiler().compile_mapping(run, source_base=tmp_path)


def test_unmarked_environment_keeps_existing_static_authoring_meaning(component_world, tmp_path: Path) -> None:
    (tmp_path / "scene.usda").write_text("#usda 1.0\n", encoding="utf-8")
    run = _run(tmp_path)
    run["scenario"]["scene"].pop("articulations")
    environment = run["scenario"]["scene"]["environment"]
    environment["asset"] = {
        "uri": str(tmp_path / "scene.usda"),
        "format": "model/vnd.usd",
        "semantics": {},
    }

    compiled = component_world.compiler().compile_mapping(copy.deepcopy(run), source_base=tmp_path)

    assert thaw(compiled.execution_plan.entities["environment"]["semantics"]) == {}


@pytest.mark.parametrize("mode", ("authored", "kinematic"))
def test_composite_component_accepts_locked_unbound_rigid_mode(component_world, tmp_path: Path, mode: str) -> None:
    (tmp_path / "scene.usda").write_text("#usda 1.0\n", encoding="utf-8")
    (tmp_path / "albedo.png").write_bytes(b"png")
    component_world.register("articulation://embedded-door", "articulation", semantics=_embedded_semantics())
    run = _run(tmp_path)
    marker = run["scenario"]["scene"]["environment"]["asset"]["semantics"]["composite"]
    marker["unbound_rigid_mode"] = mode

    compiled = component_world.compiler().compile_mapping(run, source_base=tmp_path)

    assert compiled.execution_plan.entities["environment"]["semantics"]["composite"] == {
        "schema": "fastsim-composite-scene/1",
        "unbound_rigid_mode": mode,
    }


@pytest.mark.parametrize("mode", ("dynamic", "KINEMATIC", "", 1, True, None))
def test_composite_component_rejects_invalid_unbound_rigid_mode(
    component_world,
    tmp_path: Path,
    mode: object,
) -> None:
    (tmp_path / "scene.usda").write_text("#usda 1.0\n", encoding="utf-8")
    (tmp_path / "albedo.png").write_bytes(b"png")
    run = _run(tmp_path)
    marker = run["scenario"]["scene"]["environment"]["asset"]["semantics"]["composite"]
    marker["unbound_rigid_mode"] = mode

    with pytest.raises(ConfigCompileError, match="composite"):
        component_world.compiler().compile_mapping(run, source_base=tmp_path)
