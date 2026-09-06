from __future__ import annotations

import pytest

from fastsim.config import ComponentRegistry
from fastsim.diagnostics import ConfigCompileError


def _manifest(version: str) -> dict:
    return {
        "schema": "fastsim-component/1", "id": "object://cube", "version": version,
        "kind": "object", "variants": {"*": {}},
    }


def test_rejected_stable_target_does_not_register_release_or_provider(component_world) -> None:
    registry = component_world.registry
    first = registry.register(_manifest("1.0.0"), stable=True, provider="accepted")

    with pytest.raises(ConfigCompileError) as caught:
        registry.register(_manifest("2.0.0"), stable=True, provider="rejected")

    assert caught.value.diagnostics[0].code == "AMBIGUOUS_STABLE_COMPONENT"
    assert registry.resolve("object://cube", "isaaclab").manifest is first
    with pytest.raises(ConfigCompileError) as unavailable:
        component_world.compiler().compile_mapping({
            "schema": "fastsim/2", "name": "rejected-release", "backend": "isaaclab",
            "scenario": {"scene": {"objects": {"cube": {"use": "object://cube@2"}}}},
        })
    assert unavailable.value.diagnostics[0].code == "COMPONENT_VERSION_NOT_FOUND"
    assert registry.providers == ("accepted",)


def test_valid_nonstable_release_and_idempotent_stable_registration_still_work() -> None:
    registry = ComponentRegistry()
    first = registry.register(_manifest("1.0.0"), stable=True, provider="stable")
    second = registry.register(_manifest("2.0.0"), provider="advanced")
    registry.register(_manifest("1.0.0"), stable=True, provider="stable")

    assert registry.resolve("object://cube", "pybullet").manifest.digest == first.digest
    assert registry.resolve("object://cube@2", "pybullet").manifest is second
    assert registry.providers == ("stable", "advanced")
