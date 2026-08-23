"""Migration gates for the removed v1 config-to-access selector prototype."""

from __future__ import annotations

import pytest

from fastsim.diagnostics import ConfigCompileError


def _codes(error: ConfigCompileError) -> set[str]:
    return {diagnostic.code for diagnostic in error.diagnostics}


@pytest.mark.parametrize(
    "legacy_access",
    [
        {"selectors": {"observe": ["inputs.*.channel"]}},
        {
            "allowed": {"control": {"robot": ["arm"]}},
            "defaults": {"control": {"robot": ["arm"]}},
        },
    ],
)
def test_v2_manifest_rejects_config_derived_access_selectors(component_world, legacy_access: dict) -> None:
    with pytest.raises(ConfigCompileError) as caught:
        component_world.register(
            "plugin://example/legacy-selector",
            "plugin",
            semantics={"plugin": {"access": legacy_access, "role": "extension"}},
        )
    assert "UNKNOWN_PLUGIN_SEMANTIC_FIELD" in _codes(caught.value)


def test_private_config_cannot_create_a_service_or_control_grant(component_world) -> None:
    with pytest.raises(ConfigCompileError) as caught:
        component_world.register(
            "plugin://example/private-config",
            "plugin",
            defaults={"requested_service": "control", "resource_group": "arm"},
            semantics={"plugin": {"role": "extension"}},
        )
    assert "PLUGIN_INSTANCE_DEFAULT_FORBIDDEN" in _codes(caught.value)
