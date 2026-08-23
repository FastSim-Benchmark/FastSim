from __future__ import annotations

import copy
import os
import random
import threading

import pytest

from fastsim.diagnostics import ConfigCompileError
from fastsim.plan import canonical_json, content_digest, thaw


def _shuffle(value, randomizer: random.Random):
    if isinstance(value, dict):
        items = list(value.items())
        randomizer.shuffle(items)
        return {key: _shuffle(item, randomizer) for key, item in items}
    if isinstance(value, list):
        return [_shuffle(item, randomizer) for item in value]
    return value


def test_one_hundred_key_orders_have_identical_effective_and_digest(component_world, minimal_run) -> None:
    component_world.register("object://cube", "object")
    compiler = component_world.compiler()
    baseline = compiler.compile_mapping(minimal_run)
    baseline_effective = canonical_json(thaw(baseline.effective))
    for seed in range(100):
        compiled = compiler.compile_mapping(_shuffle(minimal_run, random.Random(seed)))
        assert canonical_json(thaw(compiled.effective)) == baseline_effective
        assert compiled.execution_plan.digest == baseline.execution_plan.digest


def test_equivalent_integer_and_float_values_have_same_digest(component_world, minimal_run) -> None:
    component_world.register("object://cube", "object")
    as_integer = copy.deepcopy(minimal_run)
    as_float = copy.deepcopy(minimal_run)
    as_integer["scenario"]["scene"]["objects"]["cube"]["scale"] = [1, 1, 1]
    as_float["scenario"]["scene"]["objects"]["cube"]["scale"] = [1.0, 1.0, 1.0]
    first = component_world.compiler().compile_mapping(as_integer)
    second = component_world.compiler().compile_mapping(as_float)
    assert first.execution_plan.digest == second.execution_plan.digest


def test_semantic_changes_change_digest(component_world, minimal_run) -> None:
    component_world.register("object://cube", "object")
    compiler = component_world.compiler()
    baseline = compiler.compile_mapping(minimal_run).execution_plan.digest
    for path, value in (
        (("runtime", "physics_hz"), 240),
        (("scenario", "scene", "objects", "cube", "scale"), 2),
        (("scenario", "scene", "objects", "cube", "pose"), {"xyz_m": [1, 0, 0]}),
    ):
        changed = copy.deepcopy(minimal_run)
        current = changed
        for key in path[:-1]:
            current = current.setdefault(key, {})
        current[path[-1]] = value
        assert compiler.compile_mapping(changed).execution_plan.digest != baseline


def test_compile_stress_restores_process_resources(component_world, minimal_run) -> None:
    component_world.register("object://cube", "object")
    compiler = component_world.compiler()
    fd_before = len(os.listdir("/proc/self/fd"))
    threads_before = len(threading.enumerate())
    for index in range(100):
        candidate = copy.deepcopy(minimal_run)
        if index % 2:
            candidate["scenario"]["scene"]["objects"]["cube"]["scale"] = -1
            with pytest.raises(ConfigCompileError):
                compiler.compile_mapping(candidate)
        else:
            compiler.compile_mapping(candidate)
    assert len(os.listdir("/proc/self/fd")) == fd_before
    assert len(threading.enumerate()) == threads_before


@pytest.mark.parametrize("value", [float("nan"), float("inf"), float("-inf")])
def test_non_finite_values_are_rejected(component_world, minimal_run, value: float) -> None:
    component_world.register("object://cube", "object")
    minimal_run["scenario"]["scene"]["objects"]["cube"]["pose"] = {"xyz_m": [value, 0, 0]}
    with pytest.raises(ConfigCompileError) as caught:
        component_world.compiler().compile_mapping(minimal_run)
    assert any(item.code == "FINITE_NUMBER_REQUIRED" for item in caught.value.diagnostics)


def test_canonical_digest_ignores_mapping_order_and_integral_float_spelling() -> None:
    assert content_digest({"b": 1.0, "a": 2}) == content_digest({"a": 2.0, "b": 1})
