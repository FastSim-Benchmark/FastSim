from __future__ import annotations

import copy

import pytest
from tests.unit.integrations.unirobosim.test_procedural_projection import _fluid_params
from tests.unit.integrations.unirobosim.test_unirobosim_composition import _bundle, _Provider

from fastsim.plan import thaw


def _run(component_world, *, bound: bool, referenced: bool, schedule: str) -> dict:
    component_world.register("fluid://water", "fluid", semantics={"model": "particle_fluid"})
    component_world.register("object://kettle", "object", semantics={"links": ["spout"]})
    emitter = {
        "direction": [3.0, 4.0, 0.0],
        "position_m": [0.16, 0.0, 0.0],
        "flow": {"rate_ml_s": 15.0, "speed_m_s": 0.3},
        "trigger": {"mode": "manual"},
        "seed": 913,
        "enabled": False,
    }
    water = {"use": "fluid://water", "emitters": {"spout": emitter}}
    if schedule == "reservoir":
        water["reservoirs"] = {"tank": {"capacity_ml": 100.0, "initial_volume_ml": 25.0}}
        emitter["reservoir"] = "tank"
    elif schedule == "particles":
        emitter["flow"] = {"rate_particles_s": 120.0, "speed_m_s": 0.3}
        emitter["limit"] = {"particle_count": 4}
    else:
        emitter["limit"] = {"duration_s": 2.0}
    if bound:
        emitter["bind"] = {"entity": "kettle", "link": "spout"}
        emitter["orientation_xyzw"] = [0.0, 0.0, 0.0, 1.0]
        emitter["inherit_velocity"] = False
        emitter["trigger"] = {"mode": "gravity_pour", "start_angle_deg": 20.0, "stop_angle_deg": 30.0}
    scenario = {"scene": {
        "objects": {"kettle": {"use": "object://kettle"}},
        "fluids": {"water": water},
    }}
    if referenced:
        component_world.register("scenario://liquid", "scenario", defaults=scenario)
        scenario = {"use": "scenario://liquid"}
    return {"schema": "fastsim/2", "name": "liquid-materialize", "backend": "pybullet", "scenario": scenario}


@pytest.mark.parametrize("bound", [False, True], ids=["world", "bound"])
@pytest.mark.parametrize("referenced", [False, True], ids=["inline", "referenced"])
@pytest.mark.parametrize("schedule", ["reservoir", "particles", "duration"])
def test_materialization_preserves_fluid_declarations_and_authoring_validity(
    component_world, bound: bool, referenced: bool, schedule: str
) -> None:
    authored = _run(component_world, bound=bound, referenced=referenced, schedule=schedule)
    original = copy.deepcopy(authored)
    compiler = component_world.compiler()
    compiled = compiler.compile_mapping(authored)

    materialized = compiler.materialize_mapping(authored)
    roundtrip = compiler.compile_mapping(materialized)

    assert roundtrip.execution_plan.scenario.scene == compiled.execution_plan.scenario.scene
    assert authored == original
    water = materialized["scenario"]["scene"]["fluids"]["water"]
    assert water["emitters"]["spout"]["enabled"] is False
    if not bound:
        assert "orientation_xyzw" not in water["emitters"]["spout"]
        assert "inherit_velocity" not in water["emitters"]["spout"]
    assert "emitters" not in roundtrip.execution_plan.entities["fluids.water"]
    assert "reservoirs" not in roundtrip.execution_plan.entities["fluids.water"]
    materialized["scenario"]["scene"]["fluids"]["water"]["emitters"]["spout"]["seed"] = 0
    assert compiled.execution_plan.scenario.scene["fluids"]["water"]["emitters"]["spout"]["seed"] == 913
    assert compiler.verify_lock(roundtrip.write_lock(component_world.root / "roundtrip.lock.yaml")).valid


def test_materialization_keeps_absent_fluid_declarations_absent(component_world) -> None:
    component_world.register("fluid://water", "fluid")
    authored = {"schema": "fastsim/2", "name": "bare-liquid", "backend": "pybullet",
                "scenario": {"scene": {"fluids": {"water": {"use": "fluid://water"}}}}}
    compiler = component_world.compiler()
    materialized = compiler.materialize_mapping(authored)
    assert not {"reservoirs", "emitters"} & materialized["scenario"]["scene"]["fluids"]["water"].keys()
    assert compiler.compile_mapping(materialized).execution_plan.scenario.scene == (
        compiler.compile_mapping(authored).execution_plan.scenario.scene
    )


def test_materialization_preserves_a_reservoir_without_any_emitter(component_world) -> None:
    authored = _run(component_world, bound=False, referenced=False, schedule="reservoir")
    authored["scenario"]["scene"]["fluids"]["water"].pop("emitters")
    compiler = component_world.compiler()
    materialized = compiler.materialize_mapping(authored)
    assert materialized["scenario"]["scene"]["fluids"]["water"]["reservoirs"] == {
        "tank": {"capacity_ml": 100.0, "initial_volume_ml": 25.0}
    }
    assert compiler.compile_mapping(materialized).execution_plan.scenario.scene == (
        compiler.compile_mapping(authored).execution_plan.scenario.scene
    )


def test_materialized_fluid_declarations_reach_runtime_prepare_and_reset(component_world) -> None:
    authored = _run(component_world, bound=False, referenced=False, schedule="reservoir")
    authored["scenario"]["scene"].pop("objects")
    authored["scenario"]["scene"]["fluids"]["water"]["params"] = _fluid_params()
    compiler = component_world.compiler()
    plan = compiler.compile_mapping(compiler.materialize_mapping(authored)).execution_plan
    bundle = _bundle(plan, _Provider(), run_id="materialized-liquid")
    try:
        prepared = bundle.runtime.prepare(timeout=2)
        assert bundle.fluid_emitters.status("spout").generation == prepared.generation
        assert bundle.fluid_emitters.reservoir_status("tank").remaining_volume_ml == 25.0
        reset = bundle.runtime.reset(timeout=2)
        assert bundle.fluid_emitters.status("spout").generation == reset.generation
        assert bundle.fluid_emitters.reservoir_status("tank").remaining_volume_ml == 25.0
        assert thaw(plan.scenario.scene)["fluids"]["water"]["emitters"]["spout"]["seed"] == 913
    finally:
        bundle.close(timeout=2)
