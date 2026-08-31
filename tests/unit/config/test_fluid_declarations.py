from __future__ import annotations

import pytest

from fastsim.diagnostics import ConfigCompileError
from fastsim.plan import thaw


def _run() -> dict[str, object]:
    return {
        "schema": "fastsim/2",
        "name": "declarative-liquid",
        "backend": "isaaclab",
        "scenario": {
            "scene": {
                "objects": {"kettle": {"use": "object://kettle"}},
                "fluids": {
                    "water": {
                        "use": "fluid://water",
                        "reservoirs": {
                            "kettle_water": {"capacity_ml": 100.0, "initial_volume_ml": 25.0}
                        },
                        "emitters": {
                            "kettle_spout": {
                                "bind": {"entity": "kettle"},
                                "position_m": [0.16, 0.0, 0.0],
                                "direction": [1.0, 0.0, 0.0],
                                "reservoir": "kettle_water",
                                "flow": {
                                    "rate_ml_s": 15.0,
                                    "speed_m_s": 0.3,
                                    "spread_radius_m": 0.008,
                                    "spray_half_angle_deg": 40.0,
                                },
                                "trigger": {
                                    "mode": "gravity_pour",
                                    "start_angle_deg": 20.0,
                                    "stop_angle_deg": 30.0,
                                },
                            }
                        },
                    }
                },
            }
        },
    }


def _compiler(component_world):
    component_world.register("object://kettle", "object")
    component_world.register("fluid://water", "fluid")
    return component_world.compiler()


def test_fluid_declarations_compile_into_scenario_without_plugins_or_physical_entity_pollution(
    component_world,
) -> None:
    compiler = _compiler(component_world)
    compiled = compiler.compile_mapping(_run())
    plan = compiled.execution_plan
    water = thaw(plan.scenario.scene["fluids"]["water"])

    assert plan.plugins == {}
    assert water["reservoirs"] == {
        "kettle_water": {"capacity_ml": 100.0, "initial_volume_ml": 25.0}
    }
    assert water["emitters"]["kettle_spout"]["bind"] == {
        "entity": "objects.kettle",
        "link": None,
    }
    assert water["emitters"]["kettle_spout"]["flow"]["rate_ml_s"] == 15.0
    assert "reservoirs" not in plan.entities["fluids.water"]
    assert "emitters" not in plan.entities["fluids.water"]
    assert compiler.verify_lock(compiled.write_lock(component_world.root / "liquid.lock.yaml")).valid


@pytest.mark.parametrize(
    "path",
    [
        ("reservoirs", "kettle_water", "unknown"),
        ("emitters", "kettle_spout", "unknown"),
        ("emitters", "kettle_spout", "flow", "unknown"),
        ("emitters", "kettle_spout", "bind", "unknown"),
        ("emitters", "kettle_spout", "trigger", "unknown"),
    ],
)
def test_fluid_declaration_unknown_fields_fail_closed(component_world, path: tuple[str, ...]) -> None:
    compiler = _compiler(component_world)
    run = _run()
    current = run["scenario"]["scene"]["fluids"]["water"]
    for segment in path[:-1]:
        current = current[segment]
    current[path[-1]] = True

    with pytest.raises(ConfigCompileError) as caught:
        compiler.compile_mapping(run)

    assert any(item.code == "UNKNOWN_FIELD" and item.path.endswith(".unknown") for item in caught.value.diagnostics)


def test_legacy_fluid_entity_without_declarations_keeps_its_compiled_shape(component_world) -> None:
    component_world.register("fluid://water", "fluid")
    run = {
        "schema": "fastsim/2",
        "name": "legacy-fluid-entity",
        "backend": "isaaclab",
        "scenario": {"scene": {"fluids": {"water": {"use": "fluid://water"}}}},
    }

    plan = component_world.compiler().compile_mapping(run).execution_plan

    assert "reservoirs" not in plan.scenario.scene["fluids"]["water"]
    assert "emitters" not in plan.scenario.scene["fluids"]["water"]
    assert plan.entities["fluids.water"] == plan.scenario.scene["fluids"]["water"]
