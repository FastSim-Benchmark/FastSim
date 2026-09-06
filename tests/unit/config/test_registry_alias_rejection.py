from __future__ import annotations

import pytest

from fastsim.diagnostics import ConfigCompileError


@pytest.mark.parametrize("self_alias", [False, True], ids=["cycle", "self"])
def test_rejected_alias_cycle_does_not_poison_previously_resolvable_components(
    component_world, self_alias: bool
) -> None:
    registry = component_world.registry
    accepted = registry.register({
        "schema": "fastsim-component/1", "id": "object://cube", "version": "1.0.0",
        "kind": "object", "variants": {"*": {}},
    }, stable=True)
    registry.register_alias("object://alias", "object://cube")
    authored = {
        "schema": "fastsim/2", "name": "accepted-alias", "backend": "pybullet",
        "scenario": {"scene": {"objects": {"cube": {"use": "object://alias"}}}},
    }
    compiler = component_world.compiler()
    original_digest = compiler.compile_mapping(authored).execution_plan.digest
    target = "object://cube" if self_alias else "object://alias"

    with pytest.raises(ConfigCompileError) as caught:
        registry.register_alias("object://cube", target)

    assert caught.value.diagnostics[0].code == "COMPONENT_ALIAS_CYCLE"
    assert compiler.compile_mapping(authored).execution_plan.digest == original_digest
    assert registry.resolve("object://cube", "pybullet").manifest is accepted
    assert registry.resolve("object://alias", "pybullet").manifest is accepted
    registry.register_alias("object://alias", "object://cube")
    registry.register_alias("object://outer", "object://alias")
    assert registry.resolve("object://outer", "pybullet").manifest is accepted
