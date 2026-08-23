from __future__ import annotations

import copy
from pathlib import Path

import pytest

from fastsim.assets import ResourceResolver
from fastsim.config import ComponentRegistry, ConfigCompiler
from fastsim.diagnostics import ConfigCompileError
from fastsim.plan import content_digest, thaw


def _register_plugin(component_world, identity: str, scenario_inputs: object = None, *, present: bool = True) -> None:
    plugin: dict[str, object] = {"role": "extension"}
    if present:
        plugin["scenario_inputs"] = scenario_inputs
    modes = scenario_inputs.values() if isinstance(scenario_inputs, dict) else ()
    service_mode = "required" if "required" in modes else "optional"
    plugin["services"] = {
        "optional": ["scenario.read"] if present and service_mode == "optional" else [],
        "required": ["scenario.read"] if present and service_mode == "required" else [],
    }
    component_world.register(identity, "plugin", semantics={"plugin": plugin})


def _run(plugin: str, *, behavior: dict | None = None, evaluation: dict | None = None) -> dict:
    scenario: dict = {"scene": {}}
    if behavior is not None:
        scenario["behavior"] = behavior
    if evaluation is not None:
        scenario["evaluation"] = evaluation
    return {
        "schema": "fastsim/2",
        "name": "scenario-inputs",
        "backend": "pybullet",
        "scenario": scenario,
        "plugins": {"consumer": {"use": plugin}},
    }


def _codes(error: ConfigCompileError) -> set[str]:
    return {item.code for item in error.diagnostics}


def test_manifest_scenario_inputs_compile_to_exact_requirements_and_implicit_service(component_world) -> None:
    _register_plugin(
        component_world,
        "plugin://example/scenario-consumer",
        {"scene": "required", "behavior": "optional", "evaluation": "none"},
    )

    compiled = component_world.compiler().compile_mapping(_run("plugin://example/scenario-consumer"))
    plugin = thaw(compiled.effective)["plugins"]["consumer"]

    assert plugin["requirements"]["scenario_inputs"] == {
        "scene": "required",
        "behavior": "optional",
        "evaluation": "none",
    }
    assert plugin["requirements"]["services"] == ["scenario.read"]
    assert plugin["access"]["services"] == ["scenario.read"]
    assert compiled.explain("plugins.consumer.requirements.scenario_inputs.scene").origin["kind"] == (
        "plugin_manifest_contract"
    )


def test_partial_declaration_expands_missing_sections_to_none(component_world) -> None:
    _register_plugin(component_world, "plugin://example/scene-only", {"scene": "required"})
    compiled = component_world.compiler().compile_mapping(_run("plugin://example/scene-only"))

    requirements = thaw(compiled.execution_plan.plugins)["consumer"]["requirements"]
    assert requirements["scenario_inputs"] == {
        "scene": "required",
        "behavior": "none",
        "evaluation": "none",
    }


def test_required_section_is_rejected_before_an_execution_plan_exists(component_world) -> None:
    _register_plugin(component_world, "plugin://example/needs-behavior", {"behavior": "required"})

    with pytest.raises(ConfigCompileError) as caught:
        component_world.compiler().compile_mapping(_run("plugin://example/needs-behavior"))

    assert "PLUGIN_REQUIRED_SCENARIO_SECTION_MISSING" in _codes(caught.value)
    diagnostic = next(
        item for item in caught.value.diagnostics if item.code == "PLUGIN_REQUIRED_SCENARIO_SECTION_MISSING"
    )
    assert diagnostic.path == "scenario.behavior"
    assert diagnostic.actual == "plugin://example/needs-behavior"


def test_required_input_cannot_be_removed_by_deployment_ceiling(component_world) -> None:
    identity = "plugin://example/required-scene"
    _register_plugin(component_world, identity, {"scene": "required"})
    compiler = component_world.compiler(plugin_access_limits={identity: {"services": [], "control": {}, "observe": []}})

    with pytest.raises(ConfigCompileError) as caught:
        compiler.compile_mapping(_run(identity))

    assert "PLUGIN_REQUIRED_SCENARIO_SERVICE_DENIED" in _codes(caught.value)


def test_authored_access_can_narrow_optional_but_not_required_scenario_input(component_world) -> None:
    optional_identity = "plugin://example/authored-optional"
    required_identity = "plugin://example/authored-required"
    _register_plugin(component_world, optional_identity, {"behavior": "optional"})
    _register_plugin(component_world, required_identity, {"scene": "required"})

    optional_run = _run(optional_identity)
    optional_run["plugins"]["consumer"]["access"] = {"services": [], "control": {}, "observe": []}
    optional = component_world.compiler().compile_mapping(optional_run)
    assert thaw(optional.execution_plan.plugins)["consumer"]["access"]["services"] == []

    required_run = _run(required_identity)
    required_run["plugins"]["consumer"]["access"] = {"services": [], "control": {}, "observe": []}
    with pytest.raises(ConfigCompileError) as caught:
        component_world.compiler().compile_mapping(required_run)
    assert "PLUGIN_REQUIRED_SCENARIO_SERVICE_DENIED" in _codes(caught.value)


def test_optional_inputs_may_be_denied_without_losing_the_locked_declaration(component_world) -> None:
    identity = "plugin://example/optional-behavior"
    _register_plugin(component_world, identity, {"behavior": "optional"})
    compiler = component_world.compiler(plugin_access_limits={identity: {"services": [], "control": {}, "observe": []}})

    compiled = compiler.compile_mapping(_run(identity))
    plugin = thaw(compiled.execution_plan.plugins)["consumer"]
    assert plugin["requirements"]["scenario_inputs"] == {
        "scene": "none",
        "behavior": "optional",
        "evaluation": "none",
    }
    assert plugin["requirements"]["services"] == []
    assert plugin["access"]["services"] == []


@pytest.mark.parametrize(
    ("declaration", "code"),
    (
        ([], "MAPPING_REQUIRED"),
        ({"mission": "required"}, "UNKNOWN_PLUGIN_SCENARIO_INPUT"),
        ({"scene": "sometimes"}, "INVALID_PLUGIN_SCENARIO_INPUT_MODE"),
        ({"scene": True}, "INVALID_PLUGIN_SCENARIO_INPUT_MODE"),
    ),
)
def test_invalid_scenario_input_manifest_is_rejected_at_registration(component_world, declaration, code) -> None:
    with pytest.raises(ConfigCompileError) as caught:
        _register_plugin(component_world, "plugin://example/invalid-inputs", declaration)
    assert code in _codes(caught.value)


def test_resolved_variant_diagnostic_points_to_plugin_use_scenario_inputs(component_world) -> None:
    component_world.register(
        "plugin://example/invalid-variant-inputs",
        "plugin",
        semantics={"plugin": {"role": "extension"}},
        variants={"*": {"semantics": {"plugin": {"scenario_inputs": []}}}},
    )

    with pytest.raises(ConfigCompileError) as caught:
        component_world.compiler().compile_mapping(_run("plugin://example/invalid-variant-inputs"))

    diagnostic = next(item for item in caught.value.diagnostics if item.code == "MAPPING_REQUIRED")
    assert diagnostic.path == "plugins.consumer.use.semantics.plugin.scenario_inputs"


def test_omitted_and_explicit_all_none_have_equal_grants_but_distinct_audit_identity(tmp_path: Path) -> None:
    identity = "plugin://example/scenario-none-equivalence"

    def compile_variant(root: Path, *, explicit_none: bool):
        root.mkdir()
        registry = ComponentRegistry()
        plugin_semantics: dict = {
            "bindings": {
                "allowed_entity_kinds": ["articulation", "robot"],
                "implicit": "scenario_aliases",
                "mode": "dynamic",
            },
            "role": "extension",
            "runtime": {
                "api_version": "fastsim-plugin-runtime/1",
                "distribution": "fastsim-test-scenario-none",
                "distribution_version": "1.0.0",
                "entry_point": "scenario.none",
                "value": "fastsim_test_plugins:create_factory",
            },
            "services": {"optional": [], "required": []},
        }
        if explicit_none:
            plugin_semantics["scenario_inputs"] = {
                "scene": "none",
                "behavior": "none",
                "evaluation": "none",
            }
        registry.register(
            {
                "schema": "fastsim-component/2",
                "id": identity,
                "version": "1.0.0",
                "kind": "plugin",
                "capabilities": [],
                "requires": [],
                "defaults": {},
                "semantics": {"plugin": plugin_semantics},
                "config_schema": {},
                "variants": {"*": {}},
            },
            stable=True,
            source=str(root / "manifest.yaml"),
            provider="test",
        )
        resolver = ResourceResolver(trusted_roots=[root], cache_dir=root / "cache")
        return ConfigCompiler(registry, resolver).compile_mapping(_run(identity))

    omitted = compile_variant(tmp_path / "omitted", explicit_none=False)
    explicit = compile_variant(tmp_path / "explicit", explicit_none=True)
    omitted_plugin = thaw(omitted.execution_plan.plugins)["consumer"]
    explicit_plugin = thaw(explicit.execution_plan.plugins)["consumer"]

    assert "scenario_inputs" not in omitted_plugin["requirements"]
    assert explicit_plugin["requirements"]["scenario_inputs"] == {
        "scene": "none",
        "behavior": "none",
        "evaluation": "none",
    }
    assert omitted_plugin["access"]["services"] == explicit_plugin["access"]["services"] == []
    assert omitted.execution_plan.components[0].identity == explicit.execution_plan.components[0].identity
    assert omitted.execution_plan.components[0].version == explicit.execution_plan.components[0].version
    assert omitted.execution_plan.components[0].manifest_sha256 != explicit.execution_plan.components[0].manifest_sha256
    assert omitted.execution_plan.digest != explicit.execution_plan.digest


def test_lock_roundtrip_and_recomputed_tamper_are_fail_closed(component_world, tmp_path: Path) -> None:
    identity = "plugin://example/locked-scenario"
    _register_plugin(component_world, identity, {"scene": "required", "behavior": "optional"})
    compiled = component_world.compiler().compile_mapping(_run(identity, behavior={"program": "pick"}))
    lock_path = compiled.write_lock(tmp_path / "run.lock.yaml")

    assert component_world.compiler().verify_lock(lock_path).valid

    import yaml

    lock = yaml.safe_load(lock_path.read_text(encoding="utf-8"))
    lock["plan"]["plugins"]["consumer"]["requirements"]["scenario_inputs"]["scene"] = "none"
    plan_without_digest = copy.deepcopy(lock["plan"])
    plan_without_digest.pop("digest")
    lock["plan"]["digest"] = content_digest(plan_without_digest)
    lock["lock_digest"] = content_digest({"plan": lock["plan"], "resource_locations": lock["resource_locations"]})
    tampered = tmp_path / "tampered.lock.yaml"
    tampered.write_text(yaml.safe_dump(lock, sort_keys=True), encoding="utf-8")

    verification = component_world.compiler().verify_lock(tampered)
    assert not verification.valid
    assert any("scenario_inputs must exactly match locked Plugin semantics" in item for item in verification.problems)


def test_lock_rejects_required_section_or_service_removed_after_digest_recomputation(
    component_world,
    tmp_path: Path,
) -> None:
    identity = "plugin://example/locked-required-behavior"
    _register_plugin(component_world, identity, {"behavior": "required"})
    compiled = component_world.compiler().compile_mapping(_run(identity, behavior={"program": "pick"}))

    import yaml

    for mutation in ("section", "service"):
        lock = compiled.lock_dict()
        if mutation == "section":
            lock["plan"]["scenario"]["behavior"] = None
            scenario_without_digest = {
                key: lock["plan"]["scenario"][key] for key in ("behavior", "evaluation", "scene", "schema")
            }
            lock["plan"]["scenario"]["digest"] = content_digest(scenario_without_digest)
        else:
            lock["plan"]["plugins"]["consumer"]["access"]["services"] = []
        plan_without_digest = copy.deepcopy(lock["plan"])
        plan_without_digest.pop("digest")
        lock["plan"]["digest"] = content_digest(plan_without_digest)
        lock["lock_digest"] = content_digest({"plan": lock["plan"], "resource_locations": lock["resource_locations"]})
        path = tmp_path / f"tampered-{mutation}.lock.yaml"
        path.write_text(yaml.safe_dump(lock, sort_keys=True), encoding="utf-8")
        verification = component_world.compiler().verify_lock(path)
        assert not verification.valid
        expected = "requires a present Scenario section" if mutation == "section" else "must grant scenario.read"
        assert any(expected in item for item in verification.problems)
