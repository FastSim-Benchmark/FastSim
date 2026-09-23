from __future__ import annotations

import copy

import pytest

from fastsim.config import ConfigCompileError, inspect_launch_profile


@pytest.mark.parametrize("profile", [None, "visible", "headless", "headless-physics"])
def test_inspection_matches_compiled_runtime(component_world, minimal_run, profile):
    component_world.register("object://cube", "object")
    if profile is not None:
        minimal_run["runtime"] = {"launch_profile": profile}
    assert (
        inspect_launch_profile(minimal_run)
        == component_world.compiler().compile_mapping(minimal_run).execution_plan.runtime["launch_profile"]
    )


def test_authoring_overrides_match_compilation_without_mutating_input(component_world, minimal_run):
    component_world.register("object://cube", "object")
    minimal_run["runtime"] = {"launch_profile": "headless"}
    minimal_run["overrides"] = [
        {"path": "runtime.launch_profile", "value": "headless-physics"},
        {"path": "runtime.launch_profile", "value": "visible"},
    ]
    original = copy.deepcopy(minimal_run)
    assert inspect_launch_profile(minimal_run) == "visible"
    assert component_world.compiler().compile_mapping(minimal_run).execution_plan.runtime["launch_profile"] == "visible"
    assert minimal_run == original


def test_unresolved_scenario_and_plugin_preset_do_not_affect_run_runtime():
    # These references need not exist: runtime inspection never asks a registry.
    authoring = {
        "schema": "fastsim/2",
        "name": "unresolved",
        "backend": "isaaclab",
        "scenario": {"use": "scenario://unavailable"},
        "plugins": {"task": {"use": "plugin://unavailable", "config": {"preset": "preset://unavailable"}}},
    }
    assert inspect_launch_profile(authoring) == "headless"


@pytest.mark.parametrize(
    ("patch", "code"),
    [
        ({"schema": "fastsim/1"}, "UNSUPPORTED_SCHEMA"),
        ({"schema": None}, "UNSUPPORTED_SCHEMA"),
        ({"runtime": None}, "MAPPING_REQUIRED"),
        ({"runtime": {"launch_profile": False}}, "INVALID_LAUNCH_PROFILE"),
        ({"runtime": {"launch_profile": "invalid"}}, "INVALID_LAUNCH_PROFILE"),
        ({"runtime": {"physics_hz": -1}}, "POSITIVE_NUMBER_REQUIRED"),
        ({"runtime": {"use": "runtime://unknown"}}, "UNKNOWN_FIELD"),
        ({"runtime": {"headless": False}}, "UNKNOWN_FIELD"),
        ({"preset": "unknown"}, "UNKNOWN_FIELD"),
        ({"FROM": "remote.yaml"}, "CONFIG_COMPOSITION_FORBIDDEN"),
        ({"overrides": {}}, "OVERRIDE_LIST_REQUIRED"),
        ({"overrides": [{}]}, "INVALID_OVERRIDE"),
        ({"overrides": [{"path": "runtime.launch_profile", "value": "visible"}]}, "OVERRIDE_PATH_NOT_FOUND"),
    ],
)
def test_invalid_runtime_and_uninspectable_sources_raise_canonical_error(patch, code):
    with pytest.raises(ConfigCompileError) as caught:
        inspect_launch_profile({"schema": "fastsim/2", **patch})
    assert code in {diagnostic.code for diagnostic in caught.value.diagnostics}


def test_invalid_profile_introduced_by_override_is_rejected():
    with pytest.raises(ConfigCompileError) as caught:
        inspect_launch_profile(
            {
                "schema": "fastsim/2",
                "runtime": {"launch_profile": "visible"},
                "overrides": [{"path": "runtime.launch_profile", "value": None}],
            }
        )
    assert "INVALID_LAUNCH_PROFILE" in {diagnostic.code for diagnostic in caught.value.diagnostics}
