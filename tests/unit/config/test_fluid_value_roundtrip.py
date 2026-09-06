from __future__ import annotations

import copy
import json
from pathlib import Path

import pytest

from fastsim.diagnostics import ConfigCompileError
from fastsim.plan import thaw


def _run() -> dict:
    return {
        "schema": "fastsim/2",
        "name": "shared-fluid-values",
        "backend": "isaaclab",
        "scenario": {"scene": {"fluids": {"water": {
            "use": "fluid://water",
            "reservoirs": {"tank": {"capacity_ml": 100.0, "initial_volume_ml": 25.0}},
            "emitters": {"spout": {
                "direction": [3.0, 4.0, 0.0],
                "reservoir": "tank",
                "flow": {"rate_ml_s": 15.0},
                "trigger": {"mode": "gravity_pour", "start_angle_deg": 20.0, "stop_angle_deg": 30.0},
            }},
        }}}},
    }


def test_shared_fluid_configuration_lock_roundtrip(component_world, tmp_path: Path) -> None:
    component_world.register("fluid://water", "fluid")
    compiler = component_world.compiler()
    authored = _run()
    original = copy.deepcopy(authored)
    run_path = tmp_path / "fluid.json"
    run_path.write_text(json.dumps(authored), encoding="utf-8")
    compiled = compiler.compile_file(run_path)
    lock_path = compiled.write_lock(tmp_path / "fluid.lock.yaml")

    assert compiler.verify_lock(lock_path).valid
    locked = compiler.compile_locked(run_path, lock_path)
    assert locked.execution_plan.digest == compiled.execution_plan.digest
    assert locked.execution_plan.scenario.scene == compiled.execution_plan.scenario.scene
    assert authored == original
    water = thaw(compiled.execution_plan.scenario.scene)["fluids"]["water"]
    assert water["emitters"]["spout"]["direction"] == [0.6, 0.8, 0.0]


@pytest.mark.parametrize("field,value", [
    ("direction", [0.0, 0.0, 0.0]),
    ("direction", [0.0, 1.0]),
    ("flow", {"rate_ml_s": -1.0}),
    ("flow", {"rate_ml_s": 1.0, "rate_particles_s": 1.0}),
    ("trigger", {"mode": "gravity_pour", "start_angle_deg": 40.0, "stop_angle_deg": 20.0}),
])
def test_shared_fluid_configuration_preserves_invalid_value_rejection(component_world, field, value) -> None:
    component_world.register("fluid://water", "fluid")
    authored = _run()
    authored["scenario"]["scene"]["fluids"]["water"]["emitters"]["spout"][field] = value
    with pytest.raises(ConfigCompileError):
        component_world.compiler().compile_mapping(authored)
