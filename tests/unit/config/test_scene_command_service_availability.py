from __future__ import annotations

import pytest

from fastsim.api.scene_command import (
    SCENE_ATTACHMENT_COMMAND_CAPABILITY,
    SCENE_COMMAND_SERVICE_ID,
    SCENE_COMMAND_SERVICE_KEY,
    SCENE_DRAG_COMMAND_CAPABILITY,
    SCENE_POSE_COMMAND_CAPABILITY,
)
from fastsim.config.plugin_contract import PLUGIN_PUBLIC_SERVICE_KEYS
from fastsim.diagnostics import ConfigCompileError
from fastsim.plan import thaw


def _register_plugin(
    component_world,
    *,
    required: tuple[str, ...] = (),
    optional: tuple[str, ...] = (),
) -> None:
    component_world.register(
        "plugin://example/scene-mutator",
        "plugin",
        semantics={
            "plugin": {
                "role": "extension",
                "services": {
                    "optional": list(optional),
                    "required": list(required),
                },
            }
        },
    )


def _run() -> dict[str, object]:
    return {
        "backend": "isaaclab",
        "name": "scene-command-service-availability",
        "plugins": {"mutator": {"use": "plugin://example/scene-mutator"}},
        "scenario": {"scene": {"objects": {"cube": {"use": "object://example/cube"}}}},
        "schema": "fastsim/2",
    }


def _register_object(component_world) -> None:
    component_world.register("object://example/cube", "object")


def _services(compiled) -> tuple[list[str], list[str]]:
    plugin = thaw(compiled.effective)["plugins"]["mutator"]
    return plugin["requirements"]["services"], plugin["access"]["services"]


def test_scene_command_uses_the_single_public_service_key() -> None:
    assert SCENE_COMMAND_SERVICE_KEY == "scene.command"
    assert SCENE_COMMAND_SERVICE_ID == "fastsim.scene.command@1"
    assert SCENE_COMMAND_SERVICE_KEY in PLUGIN_PUBLIC_SERVICE_KEYS


@pytest.mark.parametrize(
    "capability",
    [
        SCENE_ATTACHMENT_COMMAND_CAPABILITY,
        SCENE_DRAG_COMMAND_CAPABILITY,
        SCENE_POSE_COMMAND_CAPABILITY,
    ],
)
def test_optional_scene_command_materializes_for_each_public_backend_capability(
    component_world,
    capability: str,
) -> None:
    _register_object(component_world)
    _register_plugin(component_world, optional=(SCENE_COMMAND_SERVICE_KEY,))

    compiled = component_world.compiler(backend_capabilities={"isaaclab": {capability}}).compile_mapping(_run())

    assert _services(compiled) == ([SCENE_COMMAND_SERVICE_KEY], [SCENE_COMMAND_SERVICE_KEY])


@pytest.mark.parametrize("capabilities", [set(), {"backend.unrelated@1"}])
def test_optional_scene_command_is_pruned_without_a_matching_backend_capability(
    component_world,
    capabilities: set[str],
) -> None:
    _register_object(component_world)
    _register_plugin(component_world, optional=(SCENE_COMMAND_SERVICE_KEY,))

    compiled = component_world.compiler(backend_capabilities={"isaaclab": capabilities}).compile_mapping(_run())

    assert _services(compiled) == ([], [])


def test_required_scene_command_fails_when_the_backend_has_no_command_capability(component_world) -> None:
    _register_object(component_world)
    _register_plugin(component_world, required=(SCENE_COMMAND_SERVICE_KEY,))

    with pytest.raises(ConfigCompileError) as caught:
        component_world.compiler().compile_mapping(_run())

    unavailable = [
        diagnostic
        for diagnostic in caught.value.diagnostics
        if diagnostic.code == "PLUGIN_REQUIRED_SERVICE_UNAVAILABLE"
    ]
    assert len(unavailable) == 1
    assert unavailable[0].actual == SCENE_COMMAND_SERVICE_KEY
    assert SCENE_COMMAND_SERVICE_KEY not in unavailable[0].suggestions
