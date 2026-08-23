from __future__ import annotations

from dataclasses import replace

import pytest

from fastsim.plan import (
    CompiledRun,
    ExecutionPlan,
    FrozenDict,
    PlanWriteError,
    ScenarioPlan,
    content_digest,
    freeze,
    thaw,
)
from fastsim.plan.immutable import PortableValueError


def _plan() -> ExecutionPlan:
    artifacts = {
        "model": {
            "cache_hit": True,
            "format": "onnx",
            "local_path": "/trusted/cache/model.onnx",
            "requested_uri": "models/model.onnx",
            "resolved_uri": "file:///trusted/cache/model.onnx",
            "sha256": "a" * 64,
        }
    }
    plugin = {
        "access": {"control": {}, "observe": [], "services": []},
        "bindings": {},
        "component": {
            "identity": "plugin://fastsim/model",
            "manifest_sha256": "b" * 64,
            "variant": "*",
            "version": "0.1.0",
        },
        "config": {},
        "requirements": {
            "artifacts": artifacts,
            "bindings": {},
            "control_groups": {},
            "observation_channels": [],
            "services": [],
        },
        "role": "control_producer",
        "session": {},
    }
    frozen_plugins = freeze({"policy": plugin})
    assert isinstance(frozen_plugins, FrozenDict)
    scenario = ScenarioPlan(
        schema="fastsim-scenario-plan/1",
        source=FrozenDict({"authoring_path": "scenario", "kind": "inline"}),
        scene=FrozenDict(),
        behavior=None,
        evaluation=None,
        digest=content_digest(
            {
                "behavior": None,
                "evaluation": None,
                "scene": {},
                "schema": "fastsim-scenario-plan/1",
            }
        ),
    )
    provisional = ExecutionPlan(
        schema="fastsim-execution-plan/2",
        name="artifact-projection",
        backend="pybullet",
        runtime=FrozenDict(),
        scenario=scenario,
        entities=FrozenDict(),
        control=FrozenDict(),
        plugins=frozen_plugins,
        components=(),
        provenance=FrozenDict(),
        authoring_sha256="c" * 64,
        effective_sha256="d" * 64,
        digest="0" * 64,
    )
    return replace(
        provisional,
        digest=content_digest(provisional.to_dict(include_digest=False, portable=True)),
    )


def test_portable_plan_excludes_machine_local_plugin_artifact_fields() -> None:
    plan = _plan()
    full_artifact = plan.to_dict(portable=False)["plugins"]["policy"]["requirements"]["artifacts"]["model"]
    portable_artifact = plan.to_dict(portable=True)["plugins"]["policy"]["requirements"]["artifacts"]["model"]

    assert full_artifact == {
        "cache_hit": True,
        "format": "onnx",
        "local_path": "/trusted/cache/model.onnx",
        "requested_uri": "models/model.onnx",
        "resolved_uri": "file:///trusted/cache/model.onnx",
        "sha256": "a" * 64,
    }
    assert portable_artifact == {
        "format": "onnx",
        "requested_uri": "models/model.onnx",
        "sha256": "a" * 64,
    }
    assert plan.digest == content_digest(plan.to_dict(include_digest=False, portable=True))


def test_lock_places_plugin_artifact_location_outside_portable_plan() -> None:
    plan = _plan()
    compiled = CompiledRun(
        source="/project/run.yaml",
        authoring=FrozenDict(),
        effective=FrozenDict(),
        execution_plan=plan,
    )

    lock = compiled.lock_dict()
    assert lock["resource_locations"] == [
        {
            "component": "plugin://fastsim/model",
            "local_path": "/trusted/cache/model.onnx",
            "name": "plugin/policy/model",
            "resolved_uri": "file:///trusted/cache/model.onnx",
            "sha256": "a" * 64,
            "variant": "*",
            "version": "0.1.0",
        }
    ]
    assert lock["lock_digest"] == content_digest(
        {"plan": lock["plan"], "resource_locations": lock["resource_locations"]}
    )
    assert "local_path" not in lock["plan"]["plugins"]["policy"]["requirements"]["artifacts"]["model"]


def test_empty_artifact_mapping_is_valid_and_remains_empty() -> None:
    plan = _plan()
    plugins = thaw(plan.plugins)
    plugins["policy"]["requirements"]["artifacts"] = {}
    frozen_plugins = freeze(plugins)
    assert isinstance(frozen_plugins, FrozenDict)
    plan = replace(plan, plugins=frozen_plugins)
    compiled = CompiledRun(
        source="/project/run.yaml",
        authoring=FrozenDict(),
        effective=FrozenDict(),
        execution_plan=plan,
    )

    assert plan.to_dict(portable=False)["plugins"]["policy"]["requirements"]["artifacts"] == {}
    assert plan.to_dict(portable=True)["plugins"]["policy"]["requirements"]["artifacts"] == {}
    assert compiled.lock_dict()["resource_locations"] == []


def _malformed_plan(case: str) -> tuple[ExecutionPlan, str]:
    plan = _plan()
    plugins = thaw(plan.plugins)
    plugin = plugins["policy"]
    artifact_path = "plugins.policy.requirements.artifacts.model"
    expected_path = artifact_path
    if case == "plugin_not_mapping":
        plugins["policy"] = []
        expected_path = "plugins.policy"
    elif case == "requirements_not_mapping":
        plugin["requirements"] = []
        expected_path = "plugins.policy.requirements"
    elif case == "artifacts_not_mapping":
        plugin["requirements"]["artifacts"] = []
        expected_path = "plugins.policy.requirements.artifacts"
    elif case == "component_not_mapping":
        plugin["component"] = []
        expected_path = "plugins.policy.component"
    elif case == "component_fields":
        del plugin["component"]["variant"]
        expected_path = "plugins.policy.component"
    elif case == "artifact_id":
        plugin["requirements"]["artifacts"]["../model"] = plugin["requirements"]["artifacts"].pop("model")
        expected_path = "plugins.policy.requirements.artifacts"
    elif case == "artifact_not_mapping":
        plugin["requirements"]["artifacts"]["model"] = []
    elif case == "artifact_fields_missing":
        del plugin["requirements"]["artifacts"]["model"]["resolved_uri"]
    elif case == "artifact_fields_extra":
        plugin["requirements"]["artifacts"]["model"]["credential"] = "secret"
    elif case == "cache_hit":
        plugin["requirements"]["artifacts"]["model"]["cache_hit"] = 1
        expected_path += ".cache_hit"
    elif case == "format":
        plugin["requirements"]["artifacts"]["model"]["format"] = ""
        expected_path += ".format"
    elif case == "local_path_relative":
        plugin["requirements"]["artifacts"]["model"]["local_path"] = "relative/cache/model.onnx"
        expected_path += ".local_path"
    elif case == "requested_uri":
        plugin["requirements"]["artifacts"]["model"]["requested_uri"] = (
            "https://user:password@example.invalid/model.onnx?token=secret"
        )
        expected_path += ".requested_uri"
    elif case == "requested_uri_encoded_authority":
        plugin["requirements"]["artifacts"]["model"]["requested_uri"] = (
            "https://user%3Apassword%40example.invalid/model.onnx"
        )
        expected_path += ".requested_uri"
    elif case == "resolved_uri":
        plugin["requirements"]["artifacts"]["model"]["resolved_uri"] += "#private"
        expected_path += ".resolved_uri"
    elif case == "resolved_uri_file_authority":
        plugin["requirements"]["artifacts"]["model"]["resolved_uri"] = (
            "file://local-secret-host/trusted/cache/model.onnx"
        )
        expected_path += ".resolved_uri"
    elif case == "resolved_uri_relative":
        plugin["requirements"]["artifacts"]["model"]["resolved_uri"] = "relative/cache/model.onnx"
        expected_path += ".resolved_uri"
    elif case == "sha256":
        plugin["requirements"]["artifacts"]["model"]["sha256"] = "A" * 64
        expected_path += ".sha256"
    else:  # pragma: no cover - parametrization is exhaustive
        raise AssertionError(case)
    frozen_plugins = freeze(plugins)
    assert isinstance(frozen_plugins, FrozenDict)
    return replace(plan, plugins=frozen_plugins), expected_path


@pytest.mark.parametrize(
    "case",
    (
        "plugin_not_mapping",
        "requirements_not_mapping",
        "artifacts_not_mapping",
        "component_not_mapping",
        "component_fields",
        "artifact_id",
        "artifact_not_mapping",
        "artifact_fields_missing",
        "artifact_fields_extra",
        "cache_hit",
        "format",
        "local_path_relative",
        "requested_uri",
        "requested_uri_encoded_authority",
        "resolved_uri",
        "resolved_uri_file_authority",
        "resolved_uri_relative",
        "sha256",
    ),
)
def test_malformed_artifact_records_fail_closed_for_full_portable_and_lock(case: str) -> None:
    plan, expected_path = _malformed_plan(case)
    compiled = CompiledRun(
        source="/project/run.yaml",
        authoring=FrozenDict(),
        effective=FrozenDict(),
        execution_plan=plan,
    )

    serializers = (
        lambda: plan.to_dict(portable=False),
        lambda: plan.to_dict(portable=True),
        compiled.lock_dict,
    )
    for serialize in serializers:
        with pytest.raises(PlanWriteError) as caught:
            serialize()
        assert caught.value.code == "PLAN_PLUGIN_ARTIFACT_INVALID"
        assert caught.value.path == expected_path


def test_nul_artifact_path_is_rejected_at_the_portable_freeze_boundary() -> None:
    plugins = thaw(_plan().plugins)
    plugins["policy"]["requirements"]["artifacts"]["model"]["local_path"] = "bad\0path"

    with pytest.raises(PortableValueError) as caught:
        freeze(plugins)
    assert caught.value.code == "PORTABLE_STRING_INVALID_UNICODE"
    assert caught.value.path == "policy.requirements.artifacts.model.local_path"
