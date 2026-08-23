"""Five-block authoring tests for the fastsim-component/2 Plugin contract."""

from __future__ import annotations

import copy

import pytest

from fastsim.diagnostics import ConfigCompileError
from fastsim.plan import FrozenDict, thaw


def _codes(error: ConfigCompileError) -> set[str]:
    return {diagnostic.code for diagnostic in error.diagnostics}


def _register_robot(component_world, identity: str = "robot://example/arm") -> None:
    component_world.register(
        identity,
        "robot",
        semantics={"groups": {"arm": [], "gripper": []}, "joints": []},
    )


def _register_control_plugin(component_world, identity: str = "plugin://example/control") -> None:
    component_world.register(
        identity,
        "plugin",
        capabilities=["plugin.control_producer"],
        defaults={"planner_timeout_s": 5.0},
        semantics={
            "plugin": {
                "bindings": {
                    "allowed_entity_kinds": ["articulation", "robot"],
                    "implicit": "scenario_aliases",
                    "mode": "dynamic",
                },
                "control": {"target_discovery": "bound_entities"},
                "role": "control_producer",
                "services": {
                    "optional": ["scene.query"],
                    "required": ["control", "control.targets"],
                },
                "session": {
                    "defaults": {
                        "freshness": {"max_observation_age_sim_s": 0.25},
                        "heartbeat": {"timeout_s": 2.0},
                        "lease": {"timeout_s": 5.0},
                    }
                },
            }
        },
        config_schema={
            "additionalProperties": False,
            "properties": {
                "planner_timeout_s": {"minimum": 0.1, "type": "number"},
                "program": {"type": "string"},
            },
            "required": ["planner_timeout_s", "program"],
            "type": "object",
        },
    )


def _run(*, plugin: object = None) -> dict:
    result = {
        "backend": "mujoco",
        "name": "plugin-authoring-v2",
        "scenario": {"scene": {"robots": {"arm": {"use": "robot://example/arm"}}}},
        "schema": "fastsim/2",
    }
    if plugin is not None:
        result["plugins"] = {"autonomy": plugin}
    return result


def test_five_blocks_compile_to_exact_locked_values_and_provenance(component_world) -> None:
    _register_robot(component_world)
    _register_control_plugin(component_world)
    run = _run(
        plugin={
            "access": {
                "control": {"primary": ["arm"]},
                "observe": [],
                "services": ["control", "control.targets"],
            },
            "bindings": {"primary": "arm"},
            "config": {"program": "actions/heat.yaml"},
            "session": {"lease": {"timeout_s": 3.0}},
            "use": "plugin://example/control",
        }
    )

    compiled = component_world.compiler().compile_mapping(run)
    plugin = thaw(compiled.effective)["plugins"]["autonomy"]
    assert set(plugin) == {"access", "bindings", "component", "config", "requirements", "role", "session"}
    assert plugin["bindings"] == {"primary": "robots.arm"}
    assert plugin["access"] == {
        "control": {"primary": ["arm"]},
        "observe": [],
        "services": ["control", "control.targets"],
    }
    assert plugin["session"] == {
        "freshness": {"max_observation_age_sim_s": 0.25},
        "heartbeat": {"timeout_s": 2.0},
        "lease": {"timeout_s": 3.0},
    }
    assert plugin["config"] == {"planner_timeout_s": 5.0, "program": "actions/heat.yaml"}
    assert compiled.explain("plugins.autonomy.bindings.primary").origin["kind"] == "authoring"
    assert compiled.explain("plugins.autonomy.config.planner_timeout_s").origin["kind"] == "component_default"


@pytest.mark.parametrize("field", ["program", "profile", "enabled", "priority", "lease", "observations"])
def test_explicit_plugin_rejects_non_five_block_siblings(component_world, field: str) -> None:
    _register_robot(component_world)
    _register_control_plugin(component_world)
    run = _run(plugin={"use": "plugin://example/control", field: "bad"})
    with pytest.raises(ConfigCompileError) as caught:
        component_world.compiler().compile_mapping(run)
    assert "UNKNOWN_PLUGIN_FIELD" in _codes(caught.value)


@pytest.mark.parametrize("field", ["access", "bindings", "config", "session"])
def test_present_core_blocks_require_their_exact_types(component_world, field: str) -> None:
    _register_robot(component_world)
    _register_control_plugin(component_world)
    run = _run(plugin={"use": "plugin://example/control", field: None})
    with pytest.raises(ConfigCompileError) as caught:
        component_world.compiler().compile_mapping(run)
    assert "MAPPING_REQUIRED" in _codes(caught.value)


def test_official_boolean_shorthand_remains_deterministic(component_world) -> None:
    component_world.register(
        "plugin://fastsim/record",
        "plugin",
        semantics={"plugin": {"role": "data_consumer"}},
    )
    run = {
        "backend": "mujoco",
        "name": "plugin-boolean",
        "plugins": {"record": True},
        "scenario": {"scene": {}},
        "schema": "fastsim/2",
    }
    shorthand = component_world.compiler().compile_mapping(run)
    explicit = copy.deepcopy(run)
    explicit["plugins"] = {"record": {"use": "plugin://fastsim/record"}}
    compiled_explicit = component_world.compiler().compile_mapping(explicit)
    assert shorthand.execution_plan.plugins == compiled_explicit.execution_plan.plugins
    disabled = copy.deepcopy(run)
    disabled["plugins"]["record"] = False
    assert not component_world.compiler().compile_mapping(disabled).execution_plan.plugins


def test_private_config_cannot_duplicate_core_blocks(component_world) -> None:
    _register_robot(component_world)
    _register_control_plugin(component_world)
    run = _run(
        plugin={
            "config": {"access": {}, "program": "x"},
            "use": "plugin://example/control",
        }
    )
    with pytest.raises(ConfigCompileError) as caught:
        component_world.compiler().compile_mapping(run)
    assert "PLUGIN_CONFIG_CORE_FIELD_FORBIDDEN" in _codes(caught.value)


def test_multiple_effective_control_plugins_require_complete_precedence(component_world) -> None:
    _register_robot(component_world)
    _register_control_plugin(component_world, "plugin://example/one")
    _register_control_plugin(component_world, "plugin://example/two")
    run = _run(
        plugin={
            "bindings": {"actor": "arm"},
            "config": {"program": "one"},
            "use": "plugin://example/one",
        }
    )
    run["plugins"]["second"] = {
        "bindings": {"actor": "arm"},
        "config": {"program": "two"},
        "use": "plugin://example/two",
    }
    with pytest.raises(ConfigCompileError) as caught:
        component_world.compiler().compile_mapping(run)
    assert "CONTROL_PRECEDENCE_REQUIRED" in _codes(caught.value)

    run["control"] = {"precedence": ["autonomy", "second"]}
    compiled = component_world.compiler().compile_mapping(run)
    assert thaw(compiled.effective)["control"]["precedence"] == ["autonomy", "second"]


def test_locked_plugin_blocks_are_deeply_immutable(component_world) -> None:
    _register_robot(component_world)
    _register_control_plugin(component_world)
    compiled = component_world.compiler().compile_mapping(
        _run(plugin={"config": {"program": "x"}, "use": "plugin://example/control"})
    )
    plugin = compiled.execution_plan.plugins["autonomy"]
    assert isinstance(plugin, FrozenDict)
    with pytest.raises(TypeError):
        plugin["access"]["control"] = {}  # type: ignore[index]
