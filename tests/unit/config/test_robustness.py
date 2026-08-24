from __future__ import annotations

import copy
import json
import os
import random
import subprocess
import sys
from pathlib import Path

from fastsim.diagnostics import ConfigCompileError


def test_two_fresh_processes_emit_the_same_plan_digest(tmp_path: Path) -> None:
    script = """
import json
import sys
from pathlib import Path

assert sys.dont_write_bytecode

from fastsim.assets import ResourceResolver
from fastsim.config import ComponentRegistry, ConfigCompiler

registry = ComponentRegistry()
registry.register({
    "schema": "fastsim-component/1",
    "id": "object://cube",
    "version": "1.0.0",
    "kind": "object",
    "variants": {"*": {}},
}, stable=True)
resolver = ResourceResolver(trusted_roots=[Path.cwd()], cache_dir=Path.cwd() / ".cache")
run = {
    "schema": "fastsim/2",
    "name": "deterministic-subprocess",
    "backend": "mujoco",
    "scenario": {"scene": {"objects": {"cube": {"use": "object://cube", "scale": 1.0}}}},
}
compiled = ConfigCompiler(registry, resolver).compile_mapping(run)
print(json.dumps(compiled.execution_plan.to_dict(portable=True), sort_keys=True))
"""
    outputs: list[str] = []
    for index, hash_seed in enumerate(("1", "987654")):
        working = tmp_path / f"process-{index}"
        working.mkdir()
        environment = os.environ.copy()
        environment["PYTHONHASHSEED"] = hash_seed
        command = (sys.executable, "-B", "-c", script)
        assert command[:3] == (sys.executable, "-B", "-c")
        completed = subprocess.run(
            command,
            cwd=working,
            env=environment,
            text=True,
            capture_output=True,
            check=True,
        )
        outputs.append(completed.stdout)
    assert outputs[0] == outputs[1]
    payload = json.loads(outputs[0])
    assert len(payload["digest"]) == 64


def test_two_hundred_seeded_portable_mutations_have_structured_outcomes(component_world, minimal_run) -> None:
    component_world.register("object://cube", "object")
    compiler = component_world.compiler()
    randomizer = random.Random(20260820)
    valid = 0
    rejected = 0
    for index in range(200):
        candidate = copy.deepcopy(minimal_run)
        mutation = randomizer.randrange(8)
        if mutation == 0:
            candidate["runtime"] = {"physics_hz": randomizer.choice([30, 60, 120, -1, 0, "fast"])}
        elif mutation == 1:
            candidate["scenario"]["scene"]["objects"]["cube"]["scale"] = randomizer.choice(
                [0.1, 1, 2.5, 0, -1, [1, 2], [1, 1, 1], "large"]
            )
        elif mutation == 2:
            candidate["scenario"]["scene"]["objects"]["cube"]["pose"] = {
                "xyz_m": [randomizer.uniform(-10, 10), 0, 0],
                "quat_xyzw": randomizer.choice([[0, 0, 0, 1], [0, 0, 0, 0], [1, 2, 3]]),
            }
        elif mutation == 3:
            candidate["backend"] = randomizer.choice(["isaaclab", "mujoco", "pybullet", "Bad Backend", 1])
        elif mutation == 4:
            candidate["scenario"]["scene"]["objects"]["cube"][randomizer.choice(["scale", "scael"])] = 2
        elif mutation == 5:
            candidate["overrides"] = [
                {
                    "path": randomizer.choice(
                        [
                            "scenario.scene.objects.cube.scale",
                            "scenario.scene.objects.missing.scale",
                            "schema",
                            "runtime.physics_hz",
                        ]
                    ),
                    "value": randomizer.choice([1, 2, -1, "bad"]),
                }
            ]
        elif mutation == 6:
            candidate["plugins"] = {"record": randomizer.choice([True, False, 1, "yes", None])}
        else:
            candidate["name"] = randomizer.choice([f"run-{index}", "", 0, None])
        try:
            compiler.compile_mapping(candidate)
            valid += 1
        except ConfigCompileError as exc:
            assert exc.diagnostics
            assert all(item.code and isinstance(item.path, str) for item in exc.diagnostics)
            rejected += 1
    assert valid > 0
    assert rejected > 0
    assert valid + rejected == 200
