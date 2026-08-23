from __future__ import annotations

import pytest

from fastsim.api.planning import PLANNING_CAPTURE_SERVICE_KEY
from fastsim.config.plugin_contract import PLUGIN_PUBLIC_SERVICE_KEYS
from fastsim.diagnostics import ConfigCompileError
from fastsim.plan import thaw


def _codes(error: ConfigCompileError) -> set[str]:
    return {diagnostic.code for diagnostic in error.diagnostics}


def test_planning_capture_uses_the_single_public_service_key() -> None:
    assert PLANNING_CAPTURE_SERVICE_KEY == "planning.capture"
    assert PLANNING_CAPTURE_SERVICE_KEY in PLUGIN_PUBLIC_SERVICE_KEYS


def _register_robot(component_world, *, groups: tuple[str, ...] = ("arm",)) -> None:
    component_world.register(
        "robot://example/actor",
        "robot",
        semantics={
            "groups": {group: [f"{group}_joint"] for group in groups},
            "joints": [f"{group}_joint" for group in groups],
        },
    )


def _register_plugin(
    component_world,
    *,
    required: tuple[str, ...] = ("control", "control.targets", "planning.capture"),
    optional: tuple[str, ...] = (),
) -> None:
    component_world.register(
        "plugin://example/rulebased",
        "plugin",
        capabilities=["plugin.control_producer"],
        semantics={
            "plugin": {
                "bindings": {
                    "allowed_entity_kinds": ["articulation", "robot"],
                    "implicit": "scenario_aliases",
                    "mode": "dynamic",
                },
                "control": {"target_discovery": "bound_entities"},
                "role": "control_producer",
                "services": {"optional": list(optional), "required": list(required)},
            }
        },
    )


def _run(*, access: object | None = None) -> dict[str, object]:
    plugin: dict[str, object] = {"use": "plugin://example/rulebased"}
    if access is not None:
        plugin["access"] = access
    return {
        "backend": "isaaclab",
        "name": "planning-capture-availability",
        "plugins": {"rulebased": plugin},
        "scenario": {"scene": {"robots": {"actor": {"use": "robot://example/actor"}}}},
        "schema": "fastsim/2",
    }


def test_required_planning_capture_materializes_only_with_explicit_control_services(component_world) -> None:
    _register_robot(component_world)
    _register_plugin(component_world)

    compiled = component_world.compiler().compile_mapping(_run())
    plugin = thaw(compiled.effective)["plugins"]["rulebased"]

    assert plugin["requirements"]["services"] == ["control", "control.targets", "planning.capture"]
    assert plugin["access"]["services"] == ["control", "control.targets", "planning.capture"]
    assert plugin["requirements"]["control_groups"] == {"actor": ["arm"]}
    assert plugin["access"]["control"] == {"actor": ["arm"]}
    assert not {"frame.query", "scene.geometry", "scene.query"} & set(plugin["access"]["services"])


def test_required_planning_capture_is_unavailable_without_a_real_control_target(component_world) -> None:
    _register_robot(component_world, groups=())
    _register_plugin(component_world)

    with pytest.raises(ConfigCompileError) as caught:
        component_world.compiler().compile_mapping(_run())

    unavailable = {
        diagnostic.actual
        for diagnostic in caught.value.diagnostics
        if diagnostic.code == "PLUGIN_REQUIRED_SERVICE_UNAVAILABLE"
    }
    assert {"control", "control.targets", "planning.capture"} <= unavailable


@pytest.mark.parametrize(
    ("required", "missing"),
    [
        (("planning.capture",), ["control", "control.targets"]),
        (("control", "planning.capture"), ["control.targets"]),
        (("control.targets", "planning.capture"), ["control"]),
    ],
)
def test_planning_capture_manifest_must_declare_both_control_services_as_required(
    component_world,
    required: tuple[str, ...],
    missing: list[str],
) -> None:
    with pytest.raises(ConfigCompileError) as caught:
        _register_plugin(component_world, required=required)

    assert "PLUGIN_PLANNING_CAPTURE_REQUIRED_SERVICES_MISSING" in _codes(caught.value)
    planning_capture_diagnostic = next(
        diagnostic
        for diagnostic in caught.value.diagnostics
        if diagnostic.code == "PLUGIN_PLANNING_CAPTURE_REQUIRED_SERVICES_MISSING"
    )
    assert planning_capture_diagnostic.actual == missing


def test_planning_capture_access_is_closed_under_companion_services_and_control_scope(component_world) -> None:
    _register_robot(component_world)
    _register_plugin(component_world)

    with pytest.raises(ConfigCompileError) as caught:
        component_world.compiler().compile_mapping(
            _run(
                access={
                    "control": {"actor": ["arm"]},
                    "observe": [],
                    "services": ["planning.capture"],
                }
            )
        )
    assert {
        "PLUGIN_PLANNING_CAPTURE_ACCESS_INCOMPLETE",
        "PLUGIN_REQUIRED_SERVICE_DENIED",
    } <= _codes(caught.value)

    with pytest.raises(ConfigCompileError) as caught:
        component_world.compiler().compile_mapping(
            _run(
                access={
                    "control": {},
                    "observe": [],
                    "services": ["control", "control.targets", "planning.capture"],
                }
            )
        )
    assert "PLUGIN_PLANNING_CAPTURE_CONTROL_SCOPE_REQUIRED" in _codes(caught.value)


def test_planning_capture_deployment_intersection_fails_closed_without_auto_grants(component_world) -> None:
    _register_robot(component_world)
    _register_plugin(component_world)
    valid_limit = {
        "plugin://example/rulebased": {
            "control": {"actor": ["arm"]},
            "observe": [],
            "services": ["control", "control.targets", "planning.capture"],
        }
    }
    compiled = component_world.compiler(plugin_access_limits=valid_limit).compile_mapping(_run())
    access = thaw(compiled.effective)["plugins"]["rulebased"]["access"]
    assert access["services"] == ["control", "control.targets", "planning.capture"]

    denied_limit = {
        "plugin://example/rulebased": {
            "control": {"actor": ["arm"]},
            "observe": [],
            "services": ["control", "planning.capture"],
        }
    }
    with pytest.raises(ConfigCompileError) as caught:
        component_world.compiler(plugin_access_limits=denied_limit).compile_mapping(_run())
    assert {
        "PLUGIN_PLANNING_CAPTURE_ACCESS_INCOMPLETE",
        "PLUGIN_REQUIRED_SERVICE_DENIED_BY_DEPLOYMENT_LIMIT",
    } <= _codes(caught.value)


def test_optional_planning_capture_is_not_granted_when_exact_access_omits_it(component_world) -> None:
    _register_robot(component_world)
    _register_plugin(
        component_world,
        required=("control", "control.targets"),
        optional=("planning.capture",),
    )
    compiled = component_world.compiler().compile_mapping(
        _run(
            access={
                "control": {"actor": ["arm"]},
                "observe": [],
                "services": ["control", "control.targets"],
            }
        )
    )
    plugin = thaw(compiled.effective)["plugins"]["rulebased"]
    assert plugin["requirements"]["services"] == ["control", "control.targets", "planning.capture"]
    assert plugin["access"]["services"] == ["control", "control.targets"]


def test_planning_capture_does_not_alias_or_grant_raw_planning_read_services(component_world) -> None:
    _register_robot(component_world)
    _register_plugin(component_world)
    with pytest.raises(ConfigCompileError) as caught:
        component_world.compiler().compile_mapping(
            _run(
                access={
                    "control": {"actor": ["arm"]},
                    "observe": [],
                    "services": [
                        "control",
                        "control.targets",
                        "planning.capture",
                        "scene.query",
                    ],
                }
            )
        )
    assert "PLUGIN_ACCESS_EXCEEDS_AVAILABLE_UNIVERSE" in _codes(caught.value)
