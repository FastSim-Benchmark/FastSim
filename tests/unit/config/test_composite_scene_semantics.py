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


@pytest.mark.parametrize("mutation", (None, "two_links", "joints", "root", "traversal", "container", "asset"))
def test_embedded_single_rigid_object_public_compile_and_projection(component_world, tmp_path, mutation):
    from fastsim.integrations.unirobosim.projection import project_execution_plan

    (tmp_path / "scene.usda").write_text("#usda 1.0\n")
    (tmp_path / "albedo.png").write_bytes(b"png")
    semantics = {
        "links": ["body"],
        "embedded_binding": {
            "schema": "fastsim-embedded-entity/1", "container_entity_id": "environment",
            "root_body_prim_path": "cable/PlugA",
            "link_prims": [{"name": "body", "prim_path": "cable/PlugA"}], "joint_prims": [],
        },
    }
    binding = semantics["embedded_binding"]
    if mutation == "two_links":
        semantics["links"].append("other")
        binding["link_prims"].append({"name": "other", "prim_path": "cable/PlugB"})
    elif mutation == "joints":
        semantics["joints"] = ["joint"]
        binding["joint_prims"] = [{"name": "joint", "prim_path": "cable/Joint"}]
    elif mutation in ("root", "traversal"):
        binding["root_body_prim_path"] = "cable/missing" if mutation == "root" else "cable/../PlugA"
    elif mutation == "container":
        binding["container_entity_id"] = "missing"

    def compile_object():
        component_world.register("object://embedded-plug", "object", semantics=semantics,
                                 with_resource=mutation == "asset")
        run = _run(tmp_path)
        run["scenario"]["scene"].pop("articulations")
        run["scenario"]["scene"]["objects"] = {"plug": {"use": "object://embedded-plug"}}
        return component_world.compiler().compile_mapping(run, source_base=tmp_path)

    if mutation is not None:
        with pytest.raises(ConfigCompileError):
            compile_object()
    else:
        compiled = compile_object()
        projection = project_execution_plan(compiled.execution_plan)
        from fastsim.integrations.unirobosim.adapter import _UniRoboSimAdapter
        _UniRoboSimAdapter(projection)._revalidate_assets()
        plug, = [e for e in projection.world_spec.entities if e.kind.value == "rigid_body"]
        assert plug.asset_uri is None
        assert plug.embedded_binding.root_body_prim_path == "cable/PlugA"
        assert len(plug.embedded_binding.link_prims) == 1
        assert plug.embedded_binding.joint_prims == ()
        assert compiled.execution_plan.entities["objects.plug"]["resources"] == ()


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
