from __future__ import annotations

import asyncio
import copy
import json
import subprocess
import sys
from dataclasses import replace
from types import SimpleNamespace

import pytest
from tests.unit.application.test_application_planning_provider_live import _planning_plan
from tests.unit.application.test_service_broker import _plugin

from fastsim.application._planning_capture import ScopedPlanningCaptureGrant
from fastsim.config.plugin_contract import compile_plugin_access, compile_plugin_access_limits
from fastsim.plan import freeze, thaw
from fastsim.plugins import PluginBinding, PluginContractError

BASE = {"services": ["control", "control.targets", "planning.capture"], "control": {"g2": ["arm"]}, "observe": []}
SCENE = {"objects": {"banana": {"kind": "object", "enabled": True}, "pear": {"kind": "object", "enabled": True}}}


def compile_scope(scope, *, scene=SCENE, ceiling=None, services=None):
    value = copy.deepcopy(BASE)
    if services is not None:
        value["services"] = services
    value["planning"] = {"expected_motion_entities": scope}
    errors = []
    result = compile_plugin_access(
        value,
        present=True,
        policy_mode="unrestricted",
        role="control_producer",
        control_capable=True,
        requirements={"services": BASE["services"], "control_groups": BASE["control"], "observation_channels": []},
        defaults={},
        bindings={"g2": "robots.g2"},
        path="plugins.mission",
        diagnostics=errors,
        scene=scene,
        planning_ceiling=ceiling,
    )
    return result, errors


def binding(scope=()):
    plugin = _plugin(
        "plugin://example/planner",
        role="control_producer",
        bindings={"g2": "robots.g2"},
        control={"g2": ["arm"]},
        services=BASE["services"],
    )
    if scope:
        plugin["access"]["planning"] = {"expected_motion_entities": list(scope)}
    plan = _planning_plan(plugins={"mission": plugin}, precedence=["mission"])
    return PluginBinding.from_plan(plan, "mission"), plan


def test_exact_scope_keeps_control_and_changes_plan_digest():
    result, errors = compile_scope(["objects.pear", "objects.banana"])
    assert not errors
    assert {k: result[k] for k in BASE} == BASE
    b, plan = binding(result["planning"]["expected_motion_entities"])
    old, previous = binding()
    assert b.planning_expected_motion_entities == ("objects.banana", "objects.pear")
    assert b.bindings == old.bindings and b.access["control"] == old.access["control"]
    assert plan.digest != previous.digest
    wire = json.dumps({name: thaw(getattr(b, name)) for name in b.__dataclass_fields__})
    worker = (
        "import json,sys;from fastsim.plan import freeze;from fastsim.plugins import PluginBinding;"
        "d=json.load(sys.stdin);b=PluginBinding(**{k:freeze(v) for k,v in d.items()});"
        "print(json.dumps(b.planning_expected_motion_entities))"
    )
    result = subprocess.run([sys.executable, "-c", worker], input=wire, text=True, capture_output=True, check=True)
    assert json.loads(result.stdout) == list(b.planning_expected_motion_entities)


@pytest.mark.parametrize(
    "scope",
    [
        ["objects.*"],
        ["banana"],
        ["robots.g2"],
        ["objects.banana", "objects.banana"],
        [1],
        "objects.banana",
        ["objects.missing"],
    ],
)
def test_invalid_or_unknown_scope_rejected(scope):
    assert compile_scope(scope)[1]


@pytest.mark.parametrize("entity", [{"kind": "object", "enabled": False}, {"kind": "deformable"}, {"kind": "robot"}])
def test_only_enabled_object_category(entity):
    assert compile_scope(["objects.banana"], scene={"objects": {"banana": entity}})[1]


def test_capture_required_and_ceiling_deny_by_default():
    assert compile_scope(["objects.banana"], services=["control", "control.targets"])[1]
    assert compile_scope(["objects.banana"], ceiling={})[1]
    assert compile_scope(["objects.banana"], ceiling={"expected_motion_entities": ["objects.pear"]})[1]
    assert not compile_scope(["objects.banana"], ceiling={"expected_motion_entities": ["objects.banana"]})[1]
    errors = []
    result = compile_plugin_access_limits(
        {"plugin://example/planner": {**BASE, "planning": {"expected_motion_entities": ["objects.banana"]}}},
        path="limits",
        diagnostics=errors,
    )
    assert not errors and result["plugin://example/planner"]["planning"]["expected_motion_entities"] == [
        "objects.banana"
    ]


def test_binding_rejects_forged_noncanonical_scope():
    b, _ = binding()
    with pytest.raises(PluginContractError):
        replace(b, access=freeze({**BASE, "planning": {"expected_motion_entities": ["objects.*"]}}))


def test_revalidation_exact_union_not_all_scene_objects():
    b, _ = binding(("objects.banana",))

    class Provider:
        def capture_composite(self):
            raise RuntimeError("passed authorization")

    receiver = SimpleNamespace(_binding=b, _provider=Provider())
    for scope in [("robots.g2",), ("objects.banana", "robots.g2")]:
        with pytest.raises(RuntimeError, match="passed authorization"):
            asyncio.run(ScopedPlanningCaptureGrant._revalidate(receiver, None, scope, None, None))
    for scope in [("objects.pear",), ("objects.foreign",)]:
        with pytest.raises(Exception, match="outside the plugin binding"):
            asyncio.run(ScopedPlanningCaptureGrant._revalidate(receiver, None, scope, None, None))


def test_runtime_scene_scope_revalidated():
    b, _ = binding(("objects.banana",))
    receiver = SimpleNamespace(_binding=b)
    for entity in [
        None,
        SimpleNamespace(entity_id="objects.banana", kind="deformable", enabled=True),
        SimpleNamespace(entity_id="objects.banana", kind="object", enabled=False),
    ]:
        composite = SimpleNamespace(scene_catalog=SimpleNamespace(entities=() if entity is None else (entity,)))
        with pytest.raises(Exception, match="not an enabled scene object"):
            ScopedPlanningCaptureGrant._validate_expected_motion_scope(receiver, composite)


def test_compiler_materialization_and_lock_roundtrip(component_world):
    from tests.unit.config.test_plugin_manifest_v2 import _register_actor, _register_plugin, _run

    from fastsim.config import write_config_file

    _register_actor(component_world, "robot://example/arm", "robot", ("arm",))
    component_world.register("object://example/banana", "object")
    _register_plugin(component_world, required=("control", "control.targets", "planning.capture"), scenario_input=False)
    run = _run(
        {"robots": {"g2": {"use": "robot://example/arm"}}, "objects": {"banana": {"use": "object://example/banana"}}},
        {
            "use": "plugin://example/dynamic",
            "bindings": {"g2": "g2"},
            "access": {**BASE, "planning": {"expected_motion_entities": ["objects.banana"]}},
        },
    )
    compiler = component_world.compiler()
    compiled = compiler.compile_mapping(run)
    b = PluginBinding.from_plan(compiled.execution_plan, "dynamic")
    assert b.planning_expected_motion_entities == ("objects.banana",)
    assert set(b.bindings.values()) == {"robots.g2"}
    materialized = compiler.materialize_mapping(run)
    path = write_config_file(component_world.root / "scope.yaml", materialized)
    reread = compiler.compile_file(path)
    lock = reread.write_lock(component_world.root / "scope.lock.yaml")
    assert compiler.verify_lock(lock).valid
    restored = compiler.compile_locked(path, lock).execution_plan
    assert restored.digest == reread.execution_plan.digest
    assert PluginBinding.from_plan(restored, "dynamic").planning_expected_motion_entities == ("objects.banana",)
