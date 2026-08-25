"""Canonical joint observations derived from the locked default robot."""

from __future__ import annotations

import pytest

from fastsim.config import ConfigCompileError
from fastsim.control import ControlPolicyFactory
from fastsim.plan import thaw


def _register_robot(
    component_world,
    name: str,
    *,
    units: tuple[str, ...] = ("rad", "rad"),
    channels: dict | None = None,
) -> None:
    joints = [f"joint_{index}" for index in range(len(units))]
    component_world.register(
        f"robot://example/{name}",
        "robot",
        capabilities=["articulation"],
        semantics={
            "groups": {"arm": joints},
            "joint_units": dict(zip(joints, units, strict=True)),
            "joints": joints,
            "links": ["base", "tool"],
            **({"channels": channels} if channels is not None else {}),
        },
        with_resource=True,
    )


def _register_control_source(component_world) -> None:
    component_world.register(
        "plugin://example/remote-control-source",
        "plugin",
        capabilities=["plugin.control_producer"],
        defaults={"observations": {"channels": {}, "mode": "explicit"}},
        semantics={
            "plugin": {
                "control": {"target_discovery": "bound_entities"},
                "observation_demand": {
                    "expansion": {
                        "selector": "observations.mode",
                        "values": {"explicit": "none"},
                    },
                    "selectors": ["observations.channels.*"],
                },
                "role": "control_producer",
                "services": {
                    "optional": ["observations"],
                    "required": ["control", "control.targets"],
                },
            }
        },
        config_schema={
            "type": "object",
            "properties": {
                "observations": {
                    "type": "object",
                    "properties": {
                        "channels": {
                            "type": "object",
                            "additionalProperties": {"type": "string"},
                        },
                        "mode": {"enum": ["explicit"], "type": "string"},
                    },
                    "required": ["channels", "mode"],
                    "additionalProperties": False,
                }
            },
            "required": ["observations"],
            "additionalProperties": False,
        },
    )


def _run(
    *,
    scene: dict,
    binding: str,
    channel: str,
    default_robot: str | None = None,
) -> dict:
    run = {
        "schema": "fastsim/2",
        "name": "canonical-default-robot-observations",
        "backend": "isaaclab",
        "scenario": {"scene": scene},
        "plugins": {
            "source": {
                "use": "plugin://example/remote-control-source",
                "bindings": {"robot": binding},
                "config": {"observations": {"channels": {"joints": channel}}},
            }
        },
    }
    if default_robot is not None:
        run["control"] = {"default_robot": default_robot}
    return run


def test_default_robot_vector_joint_channel_reaches_requirement_access_and_policy(component_world) -> None:
    _register_robot(component_world, "droid")
    _register_control_source(component_world)

    compiled = component_world.compiler().compile_mapping(
        _run(
            scene={"robots": {"droid": {"use": "robot://example/droid"}}},
            binding="droid",
            channel="robot.joint_position",
        )
    )
    plugin = thaw(compiled.execution_plan.plugins)["source"]

    assert compiled.execution_plan.control["default_robot"] == "droid"
    assert plugin["requirements"]["observation_channels"] == ["robot.joint_position"]
    assert plugin["access"]["observe"] == ["robot.joint_position"]
    assert ControlPolicyFactory(compiled.execution_plan).for_plugin("source").observation_channels == (
        "robot.joint_position",
    )


def test_explicit_default_robot_disambiguates_multi_robot_canonical_channel(component_world) -> None:
    _register_robot(component_world, "droid")
    _register_robot(component_world, "observer")
    _register_control_source(component_world)

    compiled = component_world.compiler().compile_mapping(
        _run(
            scene={
                "robots": {
                    "droid": {"use": "robot://example/droid"},
                    "observer": {"use": "robot://example/observer"},
                }
            },
            binding="droid",
            channel="robot.joint_velocity",
            default_robot="droid",
        )
    )

    plugin = thaw(compiled.execution_plan.plugins)["source"]
    assert plugin["requirements"]["observation_channels"] == ["robot.joint_velocity"]
    assert plugin["access"]["observe"] == ["robot.joint_velocity"]


def test_multi_robot_without_default_does_not_guess_canonical_provider(component_world) -> None:
    _register_robot(component_world, "droid")
    _register_robot(component_world, "observer")
    _register_control_source(component_world)

    with pytest.raises(ConfigCompileError) as caught:
        component_world.compiler().compile_mapping(
            _run(
                scene={
                    "robots": {
                        "droid": {"use": "robot://example/droid"},
                        "observer": {"use": "robot://example/observer"},
                    }
                },
                binding="droid",
                channel="robot.joint_position",
            )
        )

    assert {item.code for item in caught.value.diagnostics} == {
        "PLUGIN_OBSERVATION_DEMAND_CHANNEL_NOT_FOUND"
    }


def test_mixed_joint_units_expose_per_joint_channels_but_not_vector_alias(component_world) -> None:
    _register_robot(component_world, "mobile", units=("m", "rad"))
    _register_control_source(component_world)
    scene = {"robots": {"mobile": {"use": "robot://example/mobile"}}}

    compiled = component_world.compiler().compile_mapping(
        _run(
            scene=scene,
            binding="mobile",
            channel="robot.joint_position.joint_0",
        )
    )
    plugin = thaw(compiled.execution_plan.plugins)["source"]
    assert plugin["requirements"]["observation_channels"] == ["robot.joint_position.joint_0"]

    with pytest.raises(ConfigCompileError) as caught:
        component_world.compiler().compile_mapping(
            _run(scene=scene, binding="mobile", channel="robot.joint_position")
        )
    assert "PLUGIN_OBSERVATION_DEMAND_CHANNEL_NOT_FOUND" in {
        item.code for item in caught.value.diagnostics
    }


def test_non_robot_articulation_does_not_claim_robot_canonical_alias(component_world) -> None:
    component_world.register(
        "articulation://example/cabinet",
        "articulation",
        semantics={
            "groups": {"door": ["hinge"]},
            "joint_units": {"hinge": "rad"},
            "joints": ["hinge"],
            "links": ["door"],
        },
        with_resource=True,
    )
    _register_control_source(component_world)

    with pytest.raises(ConfigCompileError) as caught:
        component_world.compiler().compile_mapping(
            _run(
                scene={
                    "articulations": {
                        "cabinet": {"use": "articulation://example/cabinet"}
                    }
                },
                binding="cabinet",
                channel="robot.joint_position",
            )
        )
    assert "PLUGIN_OBSERVATION_DEMAND_CHANNEL_NOT_FOUND" in {
        item.code for item in caught.value.diagnostics
    }


def test_explicit_qualified_scene_channel_is_preserved(component_world) -> None:
    temperature = {
        "state.temperature": {
            "dtype": "float64",
            "frame": "none",
            "schema": "robot.temperature@1",
            "shape": [1],
            "unit": "1",
        }
    }
    _register_robot(component_world, "droid", channels=temperature)
    _register_control_source(component_world)

    compiled = component_world.compiler().compile_mapping(
        _run(
            scene={"robots": {"droid": {"use": "robot://example/droid"}}},
            binding="droid",
            channel="robots.droid.state.temperature",
        )
    )

    assert thaw(compiled.execution_plan.plugins)["source"]["access"]["observe"] == [
        "robots.droid.state.temperature"
    ]
