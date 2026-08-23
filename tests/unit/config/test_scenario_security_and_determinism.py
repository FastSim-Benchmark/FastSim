from __future__ import annotations

import copy
import hashlib
from pathlib import Path
from typing import Any

import pytest
import yaml

from fastsim.assets import ResourceResolver
from fastsim.config import ComponentRegistry, ConfigCompileError, ConfigCompiler, write_config_file
from fastsim.plan import PlanLookupError, content_digest, thaw


def _run(scenario: dict[str, Any]) -> dict[str, Any]:
    return {
        "schema": "fastsim/2",
        "name": "scenario-security",
        "backend": "pybullet",
        "scenario": scenario,
    }


def _codes(error: ConfigCompileError) -> set[str]:
    return {item.code for item in error.diagnostics}


def _seed_cache(cache_dir: Path, payload: bytes) -> tuple[str, Path]:
    digest = hashlib.sha256(payload).hexdigest()
    target = cache_dir / "sha256" / digest[:2] / digest
    target.parent.mkdir(parents=True, exist_ok=True)
    target.write_bytes(payload)
    return digest, target


def _rehash_lock(lock: dict[str, Any], *, scenario_changed: bool = False) -> None:
    if scenario_changed:
        scenario = lock["plan"]["scenario"]
        scenario["digest"] = content_digest(
            {
                "behavior": scenario["behavior"],
                "evaluation": scenario["evaluation"],
                "scene": scenario["scene"],
                "schema": scenario["schema"],
            }
        )
    plan_without_digest = copy.deepcopy(lock["plan"])
    plan_without_digest.pop("digest", None)
    lock["plan"]["digest"] = content_digest(plan_without_digest)
    lock["lock_digest"] = content_digest({"plan": lock["plan"], "resource_locations": lock["resource_locations"]})


def _write_lock(path: Path, lock: dict[str, Any]) -> Path:
    path.write_text(yaml.safe_dump(lock, sort_keys=True), encoding="utf-8")
    return path


def test_compile_source_is_real_sanitized_and_invalid_values_fail_closed(component_world, tmp_path: Path) -> None:
    raw_source = "https://run-user:run-pass@example.test/config/run.yaml?token=secret#private"
    safe_source = "https://example.test/config/run.yaml"
    run = _run(
        {
            "scene": {},
            "behavior": {"label": "before"},
            "evaluation": {"metric": "success"},
        }
    )
    run["overrides"] = [{"path": "scenario.behavior.label", "value": "after"}]
    compiled = component_world.compiler().compile_mapping(run, source=raw_source)

    assert compiled.source == safe_source
    assert compiled.explain("scenario.behavior.label").origin["source"] == safe_source
    assert compiled.explain("scenario.evaluation.metric").origin["source"] == safe_source
    serialized = yaml.safe_dump(compiled.lock_dict(), sort_keys=True)
    for secret in ("run-user", "run-pass", "token", "secret", "private"):
        assert secret not in serialized

    missing = {"schema": "fastsim/2", "name": "missing", "backend": "pybullet"}
    with pytest.raises(ConfigCompileError) as caught:
        component_world.compiler().compile_mapping(missing, source=raw_source)
    assert caught.value.diagnostics[0].location is not None
    assert caught.value.diagnostics[0].location.source == safe_source
    assert safe_source in str(caught.value)
    for secret in ("run-user", "run-pass", "token", "secret", "private"):
        assert secret not in str(caught.value)

    absolute_source = str((tmp_path / "logical-run.yaml").resolve())
    absolute_compiled = component_world.compiler().compile_mapping(_run({"scene": {}}), source=absolute_source)
    assert absolute_compiled.source == absolute_source


@pytest.mark.parametrize(
    "source",
    [123, "", "bad\0source", "x" * 2_049, "https://example.test:bad/run.yaml"],
)
def test_invalid_public_compile_source_has_one_stable_error(component_world, source: object) -> None:
    with pytest.raises(ConfigCompileError) as caught:
        component_world.compiler().compile_mapping(_run({"scene": {}}), source=source)  # type: ignore[arg-type]
    assert _codes(caught.value) == {"INVALID_CONFIG_SOURCE"}


def test_compile_file_provenance_uses_actual_document_path(component_world, tmp_path: Path) -> None:
    run = _run(
        {
            "scene": {},
            "behavior": {"label": "before"},
            "evaluation": {"metric": "success"},
        }
    )
    run["overrides"] = [{"path": "scenario.behavior.label", "value": "after"}]
    path = write_config_file(tmp_path / "run.yaml", run)
    compiled = component_world.compiler().compile_file(path)
    expected = str(path.resolve())
    assert compiled.explain("scenario.behavior.label").origin["source"] == expected
    assert compiled.explain("scenario.evaluation.metric").origin["source"] == expected


@pytest.mark.parametrize(
    ("raw_source", "expected_source", "secrets"),
    [
        ("urn:fastsim:run?token=secret#private", "urn:fastsim:run", ("token", "secret", "private")),
        (
            "https://user:pass@[2001:db8::1]:8443/run.yaml?token=secret#private",
            "https://[2001:db8::1]:8443/run.yaml",
            ("user", "pass", "token", "secret", "private"),
        ),
        (r"C:\runs\run.yaml", r"C:\runs\run.yaml", ()),
        ("C:/runs/run.yaml", "C:/runs/run.yaml", ()),
        ("<memory>", "<memory>", ()),
    ],
)
def test_uri_and_path_sources_are_canonical_and_self_verifying(
    component_world,
    tmp_path: Path,
    raw_source: str,
    expected_source: str,
    secrets: tuple[str, ...],
) -> None:
    compiled = component_world.compiler().compile_mapping(
        _run({"scene": {}, "behavior": {"source": "probe"}}),
        source=raw_source,
    )
    assert compiled.source == expected_source
    assert compiled.explain("scenario.behavior.source").origin["source"] == expected_source
    lock_path = compiled.write_lock(tmp_path / f"source-{hashlib.sha256(raw_source.encode()).hexdigest()}.lock.yaml")
    assert component_world.compiler().verify_lock(lock_path).valid
    serialized = lock_path.read_text(encoding="utf-8")
    for secret in secrets:
        assert secret not in serialized


@pytest.mark.parametrize("case", ["kind", "scene", "resource"])
def test_referenced_scenario_nested_diagnostics_use_manifest_source(component_world, case: str) -> None:
    if case == "kind":
        component_world.register("robot://wrong-kind", "robot")
        defaults = {"scene": {"objects": {"item": {"use": "robot://wrong-kind"}}}}
        expected_code = "ENTITY_KIND_MISMATCH"
    elif case == "scene":
        defaults = {"scene": {"objects": []}}
        expected_code = "MAPPING_REQUIRED"
    else:
        defaults = {"scene": {"objects": {"item": {"asset": {"uri": "missing.obj", "format": "obj"}}}}}
        expected_code = "RESOURCE_NOT_FOUND"
    manifest = component_world.register(f"scenario://tests/diagnostic-{case}", "scenario", defaults=defaults)

    with pytest.raises(ConfigCompileError) as caught:
        component_world.compiler().compile_mapping(_run({"use": manifest.identity}))
    diagnostic = next(item for item in caught.value.diagnostics if item.code == expected_code)
    assert diagnostic.location is not None
    assert diagnostic.location.source == manifest.source


@pytest.mark.parametrize(
    "asset",
    [
        {"uri": "x" * 10_000, "format": "obj"},
        {
            "resources": {
                "model": {"uri": "x" * 10_000, "format": "obj", "role": "simulation"},
            }
        },
    ],
)
def test_inline_asset_uri_limits_fail_closed_for_short_and_bundle(component_world, tmp_path: Path, asset: dict) -> None:
    with pytest.raises(ConfigCompileError) as caught:
        component_world.compiler().compile_mapping(
            _run({"scene": {"objects": {"item": {"asset": asset}}}}),
            source_base=tmp_path,
        )
    assert _codes(caught.value) == {"INVALID_RESOURCE_URI"}


def test_file_uri_is_canonical_self_verifying_and_noncanonical_forms_are_rejected(
    component_world, tmp_path: Path
) -> None:
    asset = tmp_path / "cube.obj"
    asset.write_bytes(b"cube")
    compiler = component_world.compiler()
    compiled = compiler.compile_mapping(
        _run({"scene": {"objects": {"cube": {"asset": {"uri": asset.as_uri(), "format": "obj"}}}}})
    )
    component = compiled.execution_plan.components[0]
    assert component.resources[0].requested_uri == asset.as_uri()
    lock_path = compiled.write_lock(tmp_path / "run.lock.yaml")
    assert compiler.verify_lock(lock_path).valid

    raw_uri = f"file://uri-user:uri-password@localhost{asset.as_posix()}?token=uri-secret#uri-private"
    with pytest.raises(ConfigCompileError) as caught:
        compiler.compile_mapping(_run({"scene": {"objects": {"cube": {"asset": {"uri": raw_uri, "format": "obj"}}}}}))
    assert _codes(caught.value) == {"INVALID_RESOURCE_URI"}
    for secret in ("uri-user", "uri-password", "token", "uri-secret", "uri-private"):
        assert secret not in str(caught.value)

    malicious = f"file://other-host{asset.as_posix()}"
    with pytest.raises(ConfigCompileError) as caught:
        compiler.compile_mapping(_run({"scene": {"objects": {"cube": {"asset": {"uri": malicious, "format": "obj"}}}}}))
    assert _codes(caught.value) == {"INVALID_RESOURCE_URI"}


def test_https_inline_asset_uses_pinned_cache_with_canonical_provenance(tmp_path: Path) -> None:
    project = tmp_path / "project"
    project.mkdir()
    cache = tmp_path / "cache"
    payload = b"remote-inline"
    digest, target = _seed_cache(cache, payload)
    resolver = ResourceResolver(trusted_roots=[project], cache_dir=cache, offline=True)
    compiler = ConfigCompiler(ComponentRegistry(), resolver)
    canonical_uri = "https://assets.test/models/cube.obj"
    compiled = compiler.compile_mapping(
        _run(
            {
                "scene": {
                    "objects": {
                        "cube": {"asset": {"uri": canonical_uri, "format": "obj", "sha256": digest}},
                    }
                }
            }
        )
    )
    resource = compiled.execution_plan.components[0].resources[0]
    assert resource.local_path == str(target)
    assert resource.requested_uri == canonical_uri
    assert compiler.verify_lock(compiled.write_lock(tmp_path / "https.lock.yaml")).valid


def test_remote_scenario_relative_asset_joins_private_owner_and_records_only_sanitized_source(tmp_path: Path) -> None:
    project = tmp_path / "project"
    project.mkdir()
    cache = tmp_path / "cache"
    asset_payload = b"remote-scenario-asset"
    asset_digest, asset_cache = _seed_cache(cache, asset_payload)
    manifest = {
        "schema": "fastsim-component/1",
        "id": "scenario://remote/relative",
        "version": "1.0.0",
        "kind": "scenario",
        "defaults": {
            "scene": {
                "objects": {
                    "cube": {
                        "asset": {"uri": "assets/cube.obj", "format": "obj", "sha256": asset_digest},
                    }
                }
            },
            "behavior": {"source_check": True},
        },
        "semantics": {},
        "config_schema": {},
        "variants": {"*": {}},
    }
    manifest_payload = yaml.safe_dump(manifest, sort_keys=True).encode()
    manifest_digest, _ = _seed_cache(cache, manifest_payload)
    index = {
        "schema": "fastsim-registry-index/1",
        "components": {
            "scenario://remote/relative": {
                "stable": "1.0.0",
                "releases": {"1.0.0": {"manifest": "scenario.yaml", "sha256": manifest_digest}},
            }
        },
    }
    index_payload = yaml.safe_dump(index, sort_keys=True).encode()
    index_digest, _ = _seed_cache(cache, index_payload)
    resolver = ResourceResolver(trusted_roots=[project], cache_dir=cache, offline=True)
    registry = ComponentRegistry()
    index_uri = "https://registry.test/catalog/index.yaml"
    registry.load_index_uri(
        index_uri,
        sha256=index_digest,
        resolver=resolver,
        base_dir=project,
        provider="remote-test",
    )
    compiler = ConfigCompiler(registry, resolver)
    compiled = compiler.compile_mapping(_run({"use": "scenario://remote/relative"}))
    inline = next(item for item in compiled.execution_plan.components if item.identity.startswith("inline://object/"))
    assert inline.resources[0].local_path == str(asset_cache)
    assert inline.resources[0].requested_uri == "https://registry.test/catalog/assets/cube.obj"
    assert compiled.execution_plan.scenario.source["identity"] == "scenario://remote/relative"
    assert compiled.explain("scenario.behavior.source_check").origin["source"] == (
        "https://registry.test/catalog/scenario.yaml"
    )
    assert compiler.verify_lock(compiled.write_lock(tmp_path / "remote-scenario.lock.yaml")).valid


def test_inline_asset_digest_mismatch_and_traversal_are_rejected(component_world, tmp_path: Path) -> None:
    trusted = tmp_path / "trusted"
    trusted.mkdir()
    inside = trusted / "inside.obj"
    inside.write_bytes(b"inside")
    outside = tmp_path / "outside.obj"
    outside.write_bytes(b"outside")
    compiler = ConfigCompiler(
        component_world.registry,
        ResourceResolver(trusted_roots=[trusted], cache_dir=trusted / ".cache"),
    )

    mismatch = _run(
        {
            "scene": {
                "objects": {
                    "item": {"asset": {"uri": "inside.obj", "format": "obj", "sha256": "0" * 64}},
                }
            }
        }
    )
    with pytest.raises(ConfigCompileError) as caught:
        compiler.compile_mapping(mismatch, source_base=trusted)
    assert _codes(caught.value) == {"RESOURCE_DIGEST_MISMATCH"}

    traversal = _run({"scene": {"objects": {"item": {"asset": {"uri": "../outside.obj", "format": "obj"}}}}})
    with pytest.raises(ConfigCompileError) as caught:
        compiler.compile_mapping(traversal, source_base=trusted)
    assert _codes(caught.value) == {"RESOURCE_OUTSIDE_TRUSTED_ROOT"}


def test_r1_inline_format_is_explicit_syntax_not_backend_acceptance(component_world, tmp_path: Path) -> None:
    asset = tmp_path / "opaque.asset"
    asset.write_bytes(b"provider-free-format")
    compiled = component_world.compiler().compile_mapping(
        _run({"scene": {"objects": {"item": {"asset": {"uri": str(asset), "format": "bananas"}}}}})
    )
    component = compiled.execution_plan.components[0]
    assert component.resources[0].format == "bananas"

    with pytest.raises(ConfigCompileError) as caught:
        component_world.compiler().compile_mapping(
            _run({"scene": {"objects": {"item": {"asset": {"uri": str(asset), "format": "not valid"}}}}})
        )
    assert _codes(caught.value) == {"INLINE_ASSET_FORMAT_REQUIRED"}


def test_scenario_major_and_exact_selection_are_deterministic(component_world) -> None:
    component_world.register(
        "scenario://versioned/example",
        "scenario",
        version="1.2.0",
        stable=False,
        defaults={"scene": {}, "behavior": {"version": "1.2.0"}},
    )
    component_world.register(
        "scenario://versioned/example",
        "scenario",
        version="1.5.0",
        stable=True,
        defaults={"scene": {}, "behavior": {"version": "1.5.0"}},
    )
    component_world.register(
        "scenario://versioned/example",
        "scenario",
        version="2.0.0",
        stable=False,
        defaults={"scene": {}, "behavior": {"version": "2.0.0"}},
    )
    compiler = component_world.compiler()
    major = compiler.compile_mapping(_run({"use": "scenario://versioned/example@1"}))
    exact = compiler.compile_mapping(_run({"use": "scenario://versioned/example@1.2.0"}))
    assert major.execution_plan.scenario.source["version"] == "1.5.0"
    assert exact.execution_plan.scenario.source["version"] == "1.2.0"


def test_each_scenario_section_change_fans_out_to_all_required_digests(component_world) -> None:
    component_world.register("object://cube", "object")
    baseline_run = _run(
        {
            "scene": {"objects": {"cube": {"use": "object://cube", "scale": 1}}},
            "behavior": {"step": 1},
            "evaluation": {"threshold": 1},
        }
    )
    compiler = component_world.compiler()
    baseline = compiler.compile_mapping(baseline_run)
    changes = []
    scene_changed = copy.deepcopy(baseline_run)
    scene_changed["scenario"]["scene"]["objects"]["cube"]["scale"] = 2
    changes.append(scene_changed)
    behavior_changed = copy.deepcopy(baseline_run)
    behavior_changed["scenario"]["behavior"]["step"] = 2
    changes.append(behavior_changed)
    evaluation_changed = copy.deepcopy(baseline_run)
    evaluation_changed["scenario"]["evaluation"]["threshold"] = 2
    changes.append(evaluation_changed)
    baseline_digests = (
        baseline.execution_plan.scenario.digest,
        baseline.execution_plan.effective_sha256,
        baseline.execution_plan.digest,
        baseline.lock_dict()["lock_digest"],
    )
    for changed_run in changes:
        changed = compiler.compile_mapping(changed_run)
        changed_digests = (
            changed.execution_plan.scenario.digest,
            changed.execution_plan.effective_sha256,
            changed.execution_plan.digest,
            changed.lock_dict()["lock_digest"],
        )
        assert all(before != after for before, after in zip(baseline_digests, changed_digests, strict=True))


def test_equal_scenario_content_different_origin_keeps_scenario_digest_only(component_world) -> None:
    component_world.register("object://cube", "object")
    body = {
        "scene": {"objects": {"cube": {"use": "object://cube"}}},
        "behavior": {"program": "inspect"},
        "evaluation": {"success": True},
    }
    component_world.register("scenario://origin/reference", "scenario", defaults=body)
    compiler = component_world.compiler()
    inline = compiler.compile_mapping(_run(copy.deepcopy(body)))
    referenced = compiler.compile_mapping(_run({"use": "scenario://origin/reference"}))

    assert inline.execution_plan.scenario.digest == referenced.execution_plan.scenario.digest
    assert inline.execution_plan.authoring_sha256 != referenced.execution_plan.authoring_sha256
    assert thaw(inline.execution_plan.provenance) != thaw(referenced.execution_plan.provenance)
    assert inline.execution_plan.digest != referenced.execution_plan.digest
    assert inline.lock_dict()["lock_digest"] != referenced.lock_dict()["lock_digest"]


def test_nested_behavior_evaluation_explain_and_diff_preserve_component_origin(component_world) -> None:
    manifest = component_world.register(
        "scenario://explain/nested",
        "scenario",
        defaults={
            "scene": {},
            "behavior": {"program": {"steps": [{"action": "pick"}]}},
            "evaluation": {"success": {"metric": "pose"}},
        },
    )
    compiler = component_world.compiler()
    referenced = compiler.compile_mapping(_run({"use": manifest.identity}))
    for path in ("scenario.behavior.program.steps.0.action", "scenario.evaluation.success.metric"):
        origin = referenced.explain(path).origin
        assert origin["kind"] == "scenario_component_default"
        assert origin["source"] == manifest.source

    materialized = compiler.materialize_mapping(_run({"use": manifest.identity}))
    materialized["scenario"]["behavior"]["program"]["steps"][0]["action"] = "place"
    materialized["scenario"]["evaluation"]["success"]["metric"] = "contact"
    changed = compiler.compile_mapping(materialized)
    paths = {entry.path for entry in referenced.diff(changed)}
    assert "scenario.behavior.program.steps.0.action" in paths
    assert "scenario.evaluation.success.metric" in paths


def test_opaque_scenario_payload_accepts_use_include_extends_and_materializes(component_world) -> None:
    payload = {
        "use": "domain://ordinary-data",
        "include": ["phase-a"],
        "extends": {"template": "long-horizon"},
    }
    inline_run = _run({"scene": {}, "behavior": copy.deepcopy(payload), "evaluation": copy.deepcopy(payload)})
    compiler = component_world.compiler()
    inline = compiler.compile_mapping(inline_run)
    manifest = component_world.register(
        "scenario://opaque/payload",
        "scenario",
        defaults={"scene": {}, "behavior": copy.deepcopy(payload), "evaluation": copy.deepcopy(payload)},
    )
    referenced = compiler.compile_mapping(_run({"use": manifest.identity}))
    materialized = compiler.materialize_mapping(_run({"use": manifest.identity}))
    rebuilt = compiler.compile_mapping(materialized)
    assert thaw(inline.execution_plan.scenario.behavior) == payload
    assert thaw(referenced.execution_plan.scenario.evaluation) == payload
    assert rebuilt.execution_plan.scenario.digest == referenced.execution_plan.scenario.digest


def test_lock_entity_join_inline_definition_and_requested_tamper_are_rejected(component_world, tmp_path: Path) -> None:
    asset = tmp_path / "cube.obj"
    asset.write_bytes(b"cube")
    compiler = component_world.compiler()
    compiled = compiler.compile_mapping(
        _run({"scene": {"objects": {"cube": {"asset": {"uri": str(asset), "format": "obj"}}}}})
    )

    join_tamper = compiled.lock_dict()
    for entity in (
        join_tamper["plan"]["scenario"]["scene"]["objects"]["cube"],
        join_tamper["plan"]["entities"]["objects.cube"],
    ):
        entity["component"]["manifest_sha256"] = "0" * 64
    _rehash_lock(join_tamper, scenario_changed=True)
    verification = compiler.verify_lock(_write_lock(tmp_path / "join.lock.yaml", join_tamper))
    assert not verification.valid
    assert any("metadata or kind" in problem for problem in verification.problems)

    resource_tamper = compiled.lock_dict()
    for entity in (
        resource_tamper["plan"]["scenario"]["scene"]["objects"]["cube"],
        resource_tamper["plan"]["entities"]["objects.cube"],
    ):
        entity["resources"][0]["sha256"] = "0" * 64
    _rehash_lock(resource_tamper, scenario_changed=True)
    verification = compiler.verify_lock(_write_lock(tmp_path / "entity-resource.lock.yaml", resource_tamper))
    assert not verification.valid
    assert any("semantic resource projection" in problem for problem in verification.problems)

    inline_tamper = compiled.lock_dict()
    inline_component = next(
        item for item in inline_tamper["plan"]["components"] if item["identity"].startswith("inline://object/")
    )
    inline_component["semantics"]["tampered"] = True
    _rehash_lock(inline_tamper)
    verification = compiler.verify_lock(_write_lock(tmp_path / "inline.lock.yaml", inline_tamper))
    assert not verification.valid
    assert any("canonical inline component definition" in problem for problem in verification.problems)

    requested_tamper = compiled.lock_dict()
    inline_component = next(
        item for item in requested_tamper["plan"]["components"] if item["identity"].startswith("inline://object/")
    )
    inline_component["requested"] = "inline://object/not-canonical"
    _rehash_lock(requested_tamper)
    verification = compiler.verify_lock(_write_lock(tmp_path / "requested.lock.yaml", requested_tamper))
    assert not verification.valid
    assert any("requested does not match" in problem for problem in verification.problems)


def test_lock_source_must_be_sanitized_and_join_authoring_provenance(component_world, tmp_path: Path) -> None:
    compiler = component_world.compiler()
    compiled = compiler.compile_mapping(_run({"scene": {}}), source="https://example.test/run.yaml")
    credential_tamper = compiled.lock_dict()
    credential_tamper["source"] = "https://user:pass@example.test/run.yaml?token=secret#private"
    verification = compiler.verify_lock(_write_lock(tmp_path / "credential-source.lock.yaml", credential_tamper))
    assert not verification.valid
    assert any("credentials, query, or fragment" in problem for problem in verification.problems)

    alternate_tamper = compiled.lock_dict()
    alternate_tamper["source"] = "https://other.test/run.yaml"
    verification = compiler.verify_lock(_write_lock(tmp_path / "alternate-source.lock.yaml", alternate_tamper))
    assert not verification.valid
    assert any("provenance.schema.source" in problem for problem in verification.problems)


def test_aliases_preserve_scheme_and_scenario_use_requires_scenario_scheme(component_world) -> None:
    component_world.register("scenario://real/example", "scenario", defaults={"scene": {}})
    with pytest.raises(ConfigCompileError) as caught:
        component_world.registry.register_alias("object://alias/example", "scenario://real/example")
    assert _codes(caught.value) == {"CROSS_SCHEME_ALIAS_FORBIDDEN"}

    with pytest.raises(ConfigCompileError) as caught:
        component_world.compiler().compile_mapping(_run({"use": "object://alias/example"}))
    assert _codes(caught.value) == {"SCENARIO_REFERENCE_SCHEME_REQUIRED"}


def test_compiler_rejects_environment_reserved_name_collision(component_world) -> None:
    component_world.register("scene://room", "environment")
    component_world.register("object://item", "object")
    with pytest.raises(ConfigCompileError) as caught:
        component_world.compiler().compile_mapping(
            _run(
                {
                    "scene": {
                        "environment": {"use": "scene://room"},
                        "objects": {"environment": {"use": "object://item"}},
                    }
                }
            )
        )
    duplicate = next(item for item in caught.value.diagnostics if item.code == "DUPLICATE_ENTITY_NAME")
    assert duplicate.path == "scenario.scene.objects.environment"


@pytest.mark.parametrize("referenced", [False, True])
def test_explicit_null_environment_is_not_treated_as_absent(component_world, referenced: bool) -> None:
    scenario = {"scene": {"environment": None}}
    if referenced:
        component_world.register("scenario://tests/null-environment", "scenario", defaults=scenario)
        scenario = {"use": "scenario://tests/null-environment"}

    with pytest.raises(ConfigCompileError) as caught:
        component_world.compiler().compile_mapping(_run(scenario))

    diagnostic = next(item for item in caught.value.diagnostics if item.code == "MAPPING_REQUIRED")
    assert diagnostic.path == "scenario.scene.environment"


def test_post_scene_mount_diagnostics_keep_the_scenario_content_source(component_world) -> None:
    component_world.register("sensor://tests/camera", "sensor")
    manifest = component_world.register(
        "scenario://tests/bad-mount",
        "scenario",
        defaults={
            "scene": {
                "sensors": {
                    "camera": {"use": "sensor://tests/camera", "mount": "missing.frames.camera"},
                }
            }
        },
    )
    compiler = component_world.compiler()

    with pytest.raises(ConfigCompileError) as caught:
        compiler.compile_mapping(_run({"use": manifest.identity}))
    referenced = next(item for item in caught.value.diagnostics if item.code == "MOUNT_ENTITY_NOT_FOUND")
    assert referenced.location is not None
    assert referenced.location.source == manifest.source

    inline_source = "https://run.test/config.yaml?token=secret"
    with pytest.raises(ConfigCompileError) as caught:
        compiler.compile_mapping(
            _run(
                {
                    "scene": {
                        "sensors": {
                            "camera": {
                                "use": "sensor://tests/camera",
                                "mount": "missing.frames.camera",
                            }
                        }
                    }
                }
            ),
            source=inline_source,
        )
    inline = next(item for item in caught.value.diagnostics if item.code == "MOUNT_ENTITY_NOT_FOUND")
    assert inline.location is not None
    assert inline.location.source == "https://run.test/config.yaml"


def test_capability_diagnostics_use_the_offending_component_source(component_world) -> None:
    entity = component_world.register("object://tests/needs-cap", "object", requires=["missing.entity"])
    scenario = component_world.register(
        "scenario://tests/needs-cap",
        "scenario",
        defaults={"scene": {"objects": {"item": {"use": entity.identity}}}},
    )
    plugin = component_world.register(
        "plugin://tests/needs-cap",
        "plugin",
        requires=["missing.plugin"],
        semantics={"plugin": {"role": "data_consumer"}},
    )
    compiler = component_world.compiler()

    with pytest.raises(ConfigCompileError) as caught:
        compiler.compile_mapping(_run({"use": scenario.identity}))
    entity_error = next(item for item in caught.value.diagnostics if item.code == "MISSING_CAPABILITY")
    assert entity_error.location is not None
    assert entity_error.location.source == entity.source
    assert entity_error.location.source != scenario.source

    run = _run({"scene": {}})
    run["plugins"] = {"probe": {"use": plugin.identity}}
    with pytest.raises(ConfigCompileError) as caught:
        compiler.compile_mapping(run, source="https://run.test/plugin.yaml")
    plugin_error = next(item for item in caught.value.diagnostics if item.code == "MISSING_CAPABILITY")
    assert plugin_error.location is not None
    assert plugin_error.location.source == plugin.source


def test_opaque_scenario_paths_escape_literal_dots_backslashes_and_empty_keys(component_world) -> None:
    behavior = {
        "a.b": 1,
        "a": {"b": 2},
        r"x\y": 3,
        "": 4,
        "items": [{"0": "zero"}, "value"],
        "0": "numeric-map-key",
    }
    compiler = component_world.compiler()
    compiled = compiler.compile_mapping(_run({"scene": {}, "behavior": behavior}))

    expected = {
        r"scenario.behavior.a\.b": 1,
        "scenario.behavior.a.b": 2,
        r"scenario.behavior.x\\y": 3,
        "scenario.behavior.": 4,
        "scenario.behavior.items.0.0": "zero",
        "scenario.behavior.0": "numeric-map-key",
    }
    for path, value in expected.items():
        explanation = compiled.explain(path)
        assert explanation.value == value
        assert explanation.origin["kind"] == "authoring"

    literal_dot_changed = copy.deepcopy(behavior)
    literal_dot_changed["a.b"] = 10
    literal_diff = compiled.diff(compiler.compile_mapping(_run({"scene": {}, "behavior": literal_dot_changed})))
    assert {entry.path for entry in literal_diff} == {r"scenario.behavior.a\.b"}

    nested_changed = copy.deepcopy(behavior)
    nested_changed["a"]["b"] = 20
    nested_diff = compiled.diff(compiler.compile_mapping(_run({"scene": {}, "behavior": nested_changed})))
    assert {entry.path for entry in nested_diff} == {"scenario.behavior.a.b"}


def test_override_path_can_select_a_literal_dotted_scenario_key(component_world) -> None:
    run = _run({"scene": {}, "behavior": {"a.b": 1, "a": {"b": 2}}})
    run["overrides"] = [{"path": r"scenario.behavior.a\.b", "value": 9}]

    compiled = component_world.compiler().compile_mapping(run)

    literal = compiled.explain(r"scenario.behavior.a\.b")
    assert literal.value == 9
    assert literal.origin["kind"] == "explicit_override"
    assert compiled.explain("scenario.behavior.a.b").value == 2


@pytest.mark.parametrize("path", [r"scenario.behavior.bad\q", "scenario.behavior.trailing\\"])
def test_explain_and_override_reject_noncanonical_dotted_path_escapes(component_world, path: str) -> None:
    compiler = component_world.compiler()
    compiled = compiler.compile_mapping(_run({"scene": {}, "behavior": {"bad": 1}}))
    with pytest.raises(PlanLookupError) as caught:
        compiled.explain(path)
    assert caught.value.code == "INVALID_DOTTED_PATH_ESCAPE"
    assert caught.value.path == path

    run = _run({"scene": {}, "behavior": {"bad": 1}})
    run["overrides"] = [{"path": path, "value": 2}]
    with pytest.raises(ConfigCompileError) as caught:
        compiler.compile_mapping(run)
    diagnostic = caught.value.diagnostics[0]
    assert diagnostic.code == "INVALID_DOTTED_PATH_ESCAPE"
    assert diagnostic.path == path


@pytest.mark.parametrize(
    ("attack", "problem_fragment"),
    [
        ("credential_source", "must not contain credentials"),
        ("invalid_requested", "must be a valid component selector"),
        ("requested_on_wrong_origin", "allowed only on an entity or Plugin component origin"),
        ("requested_scheme_mismatch", "scheme must match origin.component"),
    ],
)
def test_lock_provenance_known_metadata_cannot_bypass_validation_after_rehash(
    component_world,
    tmp_path: Path,
    attack: str,
    problem_fragment: str,
) -> None:
    component_world.register("object://canonical/item", "object")
    compiler = component_world.compiler()
    compiled = compiler.compile_mapping(
        _run({"scene": {"objects": {"item": {"use": "object://canonical/item"}}}}),
        source="https://run.test/run.yaml",
    )
    clean_path = compiled.write_lock(tmp_path / "clean-provenance.lock.yaml")
    assert compiler.verify_lock(clean_path).valid

    lock = compiled.lock_dict()
    provenance = lock["plan"]["provenance"]
    component_origin = provenance["scenario.scene.objects.item.component"]
    if attack == "credential_source":
        provenance["attack"] = {
            "kind": "generated",
            "source": "https://user:pass@example.test/run.yaml?token=secret#private",
        }
    elif attack == "invalid_requested":
        component_origin["requested"] = "object://user:pass@example.test/item"
    elif attack == "requested_on_wrong_origin":
        provenance["schema"]["requested"] = "object://alias/item"
    elif attack == "requested_scheme_mismatch":
        component_origin["requested"] = "robot://alias/item"
    else:  # pragma: no cover
        raise AssertionError(attack)
    _rehash_lock(lock)

    verification = compiler.verify_lock(_write_lock(tmp_path / f"provenance-{attack}.lock.yaml", lock))

    assert not verification.valid
    assert any(problem_fragment in problem for problem in verification.problems)


@pytest.mark.parametrize(
    "attack",
    [
        "entity_other_component",
        "plugin_other_component",
        "scenario_component",
        "component_default",
        "plugin_manifest_contract",
        "plugin_access_policy",
        "malformed_version",
        "entity_kind_stripped",
        "plugin_kind_stripped",
        "scenario_kind_stripped",
        "contract_kind_stripped",
        "malformed_kind",
    ],
)
def test_lock_component_bearing_provenance_must_join_its_exact_effective_target(
    component_world,
    tmp_path: Path,
    attack: str,
) -> None:
    component_world.register("object://tests/item-a", "object", defaults={"scale": 1.5})
    component_world.register("object://tests/item-b", "object", defaults={"scale": 2.0})
    scenario = component_world.register(
        "scenario://tests/provenance-join",
        "scenario",
        defaults={
            "scene": {
                "objects": {
                    "item_a": {"use": "object://tests/item-a"},
                    "item_b": {"use": "object://tests/item-b"},
                }
            },
            "behavior": {"goal": "inspect"},
        },
    )
    for suffix in ("a", "b"):
        component_world.register(
            f"plugin://tests/consumer-{suffix}",
            "plugin",
            defaults={"timeout_s": 1.0},
            semantics={"plugin": {"role": "data_consumer"}},
        )
    run = _run({"use": scenario.identity})
    run["plugins"] = {
        "consumer_a": {"use": "plugin://tests/consumer-a"},
        "consumer_b": {"use": "plugin://tests/consumer-b"},
    }
    compiler = component_world.compiler()
    compiled = compiler.compile_mapping(run)
    lock = compiled.lock_dict()
    provenance = lock["plan"]["provenance"]
    assert compiler.verify_lock(compiled.write_lock(tmp_path / "clean-component-provenance.lock.yaml")).valid

    if attack == "entity_other_component":
        target = provenance["scenario.scene.objects.item_a.component"]
        source = provenance["scenario.scene.objects.item_b.component"]
        for field in ("component", "manifest_sha256", "variant", "version"):
            target[field] = source[field]
    elif attack == "plugin_other_component":
        target = provenance["plugins.consumer_a.component"]
        source = provenance["plugins.consumer_b.component"]
        for field in ("component", "manifest_sha256", "variant", "version"):
            target[field] = source[field]
    elif attack == "scenario_component":
        target = provenance["scenario.behavior.goal"]
        target.update(
            {
                "component": "scenario://fabricated/other",
                "manifest_sha256": "0" * 64,
                "version": "99.99.99",
            }
        )
    elif attack == "component_default":
        target = provenance["scenario.scene.objects.item_a.scale"]
        source = provenance["scenario.scene.objects.item_b.scale"]
        for field in ("component", "manifest_sha256", "version"):
            target[field] = source[field]
    elif attack == "plugin_manifest_contract":
        provenance["plugins.consumer_a.requirements.bindings"]["version"] = "99.99.99"
    elif attack == "plugin_access_policy":
        target = provenance["plugins.consumer_a.access"]
        source = provenance["plugins.consumer_b.access"]
        for field in ("component", "manifest_sha256"):
            target[field] = source[field]
    elif attack == "malformed_version":
        provenance["plugins.consumer_a.component"]["version"] = [1, 0, 0]
    elif attack == "entity_kind_stripped":
        provenance["scenario.scene.objects.item_a.component"] = {"kind": "generated"}
    elif attack == "plugin_kind_stripped":
        provenance["plugins.consumer_a.component"] = {"kind": "authoring", "source": "safe-source"}
    elif attack == "scenario_kind_stripped":
        provenance["scenario.behavior.goal"] = {"kind": "generated"}
    elif attack == "contract_kind_stripped":
        provenance["plugins.consumer_a.requirements.bindings"] = {"kind": "generated"}
    elif attack == "malformed_kind":
        provenance["plugins.consumer_a.component"] = {"kind": []}
    else:  # pragma: no cover
        raise AssertionError(attack)
    _rehash_lock(lock)

    verification = compiler.verify_lock(_write_lock(tmp_path / f"component-provenance-{attack}.lock.yaml", lock))

    assert not verification.valid
    assert any(
        "canonical component metadata" in problem
        or "canonical MAJOR.MINOR.PATCH" in problem
        or "cannot join its effective component" in problem
        or "must preserve the generated component provenance kind" in problem
        for problem in verification.problems
    )


def test_registered_component_requested_must_be_canonical_exact_in_lock(component_world, tmp_path: Path) -> None:
    component_world.register("object://canonical/item", "object")
    compiler = component_world.compiler()
    compiled = compiler.compile_mapping(_run({"scene": {"objects": {"item": {"use": "object://canonical/item"}}}}))
    component = next(item for item in compiled.execution_plan.components if item.identity == "object://canonical/item")
    assert component.requested == "object://canonical/item@1.0.0"

    tampered = compiled.lock_dict()
    locked_component = next(
        item for item in tampered["plan"]["components"] if item["identity"] == "object://canonical/item"
    )
    locked_component["requested"] = "object://canonical/item@1"
    _rehash_lock(tampered)
    verification = compiler.verify_lock(_write_lock(tmp_path / "registered-requested.lock.yaml", tampered))
    assert not verification.valid
    assert any("canonical exact selector" in problem for problem in verification.problems)


def test_valid_authored_component_selectors_are_retained_only_in_targeted_provenance(component_world) -> None:
    entity = component_world.register("object://canonical/item", "object")
    component_world.registry.register_alias("object://alias/item", entity.identity)
    scenario = component_world.register(
        "scenario://tests/selector-provenance",
        "scenario",
        defaults={"scene": {"objects": {"item": {"use": "object://alias/item"}}}},
    )
    plugin = component_world.register(
        "plugin://tests/selector-provenance",
        "plugin",
        semantics={"plugin": {"role": "data_consumer"}},
    )
    run = _run({"use": scenario.identity})
    run["plugins"] = {
        "probe": {
            "use": "plugin://tests/selector-provenance@1",
            "config": {"private_value": "must-not-enter-provenance"},
        }
    }

    compiled = component_world.compiler().compile_mapping(run, source="https://run.test/run.yaml")

    entity_origin = compiled.explain("scenario.scene.objects.item.component").origin
    assert entity_origin["requested"] == "object://alias/item"
    assert entity_origin["authoring_path"] == "scenario.scene.objects.item.use"
    assert entity_origin["source"] == scenario.source
    plugin_origin = compiled.explain("plugins.probe.component").origin
    assert plugin_origin["requested"] == "plugin://tests/selector-provenance@1"
    assert plugin_origin["authoring_path"] == "plugins.probe.use"
    assert plugin_origin["source"] == "https://run.test/run.yaml"

    resolved = {item.identity: item for item in compiled.execution_plan.components}
    assert resolved[entity.identity].requested == f"{entity.identity}@1.0.0"
    assert resolved[plugin.identity].requested == f"{plugin.identity}@1.0.0"
    provenance_text = yaml.safe_dump(compiled.lock_dict()["plan"]["provenance"], sort_keys=True)
    assert "object://alias/item" in provenance_text
    assert "must-not-enter-provenance" not in provenance_text


def _compile_complete_provenance_lock(component_world, tmp_path: Path):
    artifact = tmp_path / "policy.onnx"
    artifact.write_bytes(b"policy")
    artifact_digest = hashlib.sha256(artifact.read_bytes()).hexdigest()
    component_world.register("object://tests/provenance-item", "object")
    scenario = component_world.register(
        "scenario://tests/complete-provenance",
        "scenario",
        defaults={
            "scene": {"objects": {"item": {"use": "object://tests/provenance-item"}}},
            "behavior": {"goal": "inspect"},
        },
    )
    component_world.register(
        "plugin://tests/complete-provenance",
        "plugin",
        defaults={"artifact": {"uri": str(artifact), "sha256": artifact_digest}},
        semantics={
            "plugin": {
                "artifacts": {
                    "model": {
                        "format": "onnx",
                        "required": True,
                        "sha256": "artifact.sha256",
                        "uri": "artifact.uri",
                    }
                },
                "role": "data_consumer",
                "services": {"optional": ["artifact.read"], "required": []},
            }
        },
        config_schema={
            "type": "object",
            "properties": {
                "artifact": {
                    "type": "object",
                    "properties": {
                        "sha256": {"type": "string"},
                        "uri": {"type": "string"},
                    },
                    "required": ["sha256", "uri"],
                    "additionalProperties": False,
                }
            },
            "required": ["artifact"],
            "additionalProperties": False,
        },
    )
    run = _run({"use": scenario.identity})
    run["plugins"] = {"probe": {"use": "plugin://tests/complete-provenance"}}
    compiler = component_world.compiler()
    compiled = compiler.compile_mapping(run, source="https://run.test/run.yaml")
    assert compiler.verify_lock(compiled.write_lock(tmp_path / "complete-provenance.clean.lock.yaml")).valid
    return compiler, compiled.lock_dict()


@pytest.mark.parametrize(
    ("attack", "problem_fragment"),
    [
        ("entity_requested_deleted", "missing required origin field 'requested'"),
        ("plugin_requested_deleted", "missing required origin field 'requested'"),
        ("scenario_defaults_path_deleted", "missing required origin field 'defaults_path'"),
        ("scenario_defaults_path_replaced", "canonical Scenario defaults path"),
        ("scenario_source_deleted", "missing required origin field 'source'"),
        ("scenario_source_replaced", "canonical referenced Scenario source"),
        ("artifact_id_deleted", "missing required origin field 'artifact'"),
        ("artifact_field_deleted", "missing required origin field 'field'"),
        ("artifact_selector_paths_deleted", "missing required origin field"),
        ("artifact_kind_changed_to_manifest", "generated component provenance kind"),
        ("manifest_kind_changed_to_artifact", "generated component provenance kind"),
        ("access_policy_facts_deleted", "missing required origin field"),
    ],
)
def test_reaudit_field_level_provenance_bypasses_are_rejected_after_rehash(
    component_world,
    tmp_path: Path,
    attack: str,
    problem_fragment: str,
) -> None:
    compiler, lock = _compile_complete_provenance_lock(component_world, tmp_path)
    provenance = lock["plan"]["provenance"]
    entity_origin = provenance["scenario.scene.objects.item.component"]
    plugin_origin = provenance["plugins.probe.component"]
    scenario_origin = provenance["scenario.behavior.goal"]
    artifact_origin = provenance["plugins.probe.requirements.artifacts.model.sha256"]
    manifest_origin = provenance["plugins.probe.requirements.services.0"]
    access_origin = provenance["plugins.probe.access"]

    if attack == "entity_requested_deleted":
        del entity_origin["requested"]
    elif attack == "plugin_requested_deleted":
        del plugin_origin["requested"]
    elif attack == "scenario_defaults_path_deleted":
        del scenario_origin["defaults_path"]
    elif attack == "scenario_defaults_path_replaced":
        scenario_origin["defaults_path"] = "defaults.fabricated"
    elif attack == "scenario_source_deleted":
        del scenario_origin["source"]
    elif attack == "scenario_source_replaced":
        scenario_origin["source"] = "https://fabricated.test/scenario.yaml"
    elif attack == "artifact_id_deleted":
        del artifact_origin["artifact"]
    elif attack == "artifact_field_deleted":
        del artifact_origin["field"]
    elif attack == "artifact_selector_paths_deleted":
        for field in ("sha256_config_path", "sha256_selector", "uri_config_path", "uri_selector"):
            del artifact_origin[field]
    elif attack == "artifact_kind_changed_to_manifest":
        artifact_origin["kind"] = "plugin_manifest_contract"
        for field in tuple(artifact_origin):
            if field not in {"component", "kind", "manifest_sha256", "version"}:
                del artifact_origin[field]
        artifact_origin["variant"] = "*"
    elif attack == "manifest_kind_changed_to_artifact":
        manifest_origin["kind"] = "plugin_artifact_selector"
        manifest_origin.pop("variant")
    elif attack == "access_policy_facts_deleted":
        for field in ("listed", "policy_digest", "policy_mode", "policy_source", "selector_digest"):
            del access_origin[field]
    else:  # pragma: no cover
        raise AssertionError(attack)
    _rehash_lock(lock)

    verification = compiler.verify_lock(_write_lock(tmp_path / f"reaudit-{attack}.lock.yaml", lock))

    assert not verification.valid
    assert any(problem_fragment in problem for problem in verification.problems)


@pytest.mark.parametrize(
    ("attack", "problem_fragment"),
    [
        ("artifact_uri_selector", "locked Plugin artifact selector"),
        ("artifact_uri_config_path", "locked Plugin artifact selector"),
        ("artifact_sha_config_value", "does not join the locked Plugin artifact digest"),
        ("policy_selector_digest", "does not match locked Plugin access selectors"),
        ("policy_digest", "does not match locked manifest-only access policy"),
        ("policy_mode_unhashable", "supported access policy mode"),
        ("policy_source", "must not contain credentials"),
        ("unexpected_policy_field", "unexpected origin field 'fabricated'"),
    ],
)
def test_derivable_plugin_provenance_facts_are_recomputed_after_rehash(
    component_world,
    tmp_path: Path,
    attack: str,
    problem_fragment: str,
) -> None:
    compiler, lock = _compile_complete_provenance_lock(component_world, tmp_path)
    provenance = lock["plan"]["provenance"]
    artifact_origin = provenance["plugins.probe.requirements.artifacts.model.sha256"]
    access_origin = provenance["plugins.probe.access"]
    if attack == "artifact_uri_selector":
        artifact_origin["uri_selector"] = "semantics.plugin.artifacts.other.uri"
    elif attack == "artifact_uri_config_path":
        artifact_origin["uri_config_path"] = "plugins.probe.config.other.uri"
    elif attack == "artifact_sha_config_value":
        lock["plan"]["plugins"]["probe"]["config"]["artifact"]["sha256"] = "0" * 64
    elif attack == "policy_selector_digest":
        access_origin["selector_digest"] = "0" * 64
    elif attack == "policy_digest":
        access_origin["policy_digest"] = "0" * 64
    elif attack == "policy_mode_unhashable":
        access_origin["policy_mode"] = []
    elif attack == "policy_source":
        access_origin["policy_source"] = "https://user:pass@example.test/policy?token=secret"
    elif attack == "unexpected_policy_field":
        access_origin["fabricated"] = True
    else:  # pragma: no cover
        raise AssertionError(attack)
    _rehash_lock(lock)

    verification = compiler.verify_lock(_write_lock(tmp_path / f"derived-{attack}.lock.yaml", lock))

    assert not verification.valid
    assert any(problem_fragment in problem for problem in verification.problems)


@pytest.mark.parametrize(
    ("field", "value"),
    [
        ("policy_mode", []),
        ("policy_mode", {}),
        ("listed", []),
        ("policy_source", []),
        ("policy_digest", []),
        ("selector_digest", []),
    ],
)
def test_malformed_plugin_access_policy_values_fail_closed_without_raising(
    component_world,
    tmp_path: Path,
    field: str,
    value: object,
) -> None:
    compiler, lock = _compile_complete_provenance_lock(component_world, tmp_path)
    lock["plan"]["provenance"]["plugins.probe.access"][field] = value
    _rehash_lock(lock)

    verification = compiler.verify_lock(_write_lock(tmp_path / f"malformed-policy-{field}.lock.yaml", lock))

    assert not verification.valid
    assert verification.problems


@pytest.mark.parametrize(
    "attack",
    [
        "scenario_source_list",
        "plugin_component_list",
        "plugin_requirements_control_list",
        "plugin_access_control_list",
        "artifact_manifest_selector_list",
    ],
)
def test_malformed_provenance_sibling_structures_fail_closed_without_raising(
    component_world,
    tmp_path: Path,
    attack: str,
) -> None:
    compiler, lock = _compile_complete_provenance_lock(component_world, tmp_path)
    plugin = lock["plan"]["plugins"]["probe"]
    if attack == "scenario_source_list":
        lock["plan"]["scenario"]["source"] = []
    elif attack == "plugin_component_list":
        plugin["component"] = []
    elif attack == "plugin_requirements_control_list":
        plugin["requirements"]["control_groups"] = []
    elif attack == "plugin_access_control_list":
        plugin["access"]["control"] = []
    elif attack == "artifact_manifest_selector_list":
        component = next(item for item in lock["plan"]["components"] if item["kind"] == "plugin")
        component["semantics"]["plugin"]["artifacts"]["model"] = []
    else:  # pragma: no cover
        raise AssertionError(attack)
    _rehash_lock(lock)

    verification = compiler.verify_lock(_write_lock(tmp_path / f"malformed-sibling-{attack}.lock.yaml", lock))

    assert not verification.valid
    assert verification.problems


def test_every_emitted_provenance_field_rejects_malformed_container_without_raising(
    component_world,
    tmp_path: Path,
) -> None:
    compiler, clean_lock = _compile_complete_provenance_lock(component_world, tmp_path)
    clean_provenance = clean_lock["plan"]["provenance"]
    checks = 0
    for effective_path, origin in clean_provenance.items():
        for field in origin:
            lock = copy.deepcopy(clean_lock)
            lock["plan"]["provenance"][effective_path][field] = []
            _rehash_lock(lock)
            verification = compiler.verify_lock(_write_lock(tmp_path / "malformed-origin-field.lock.yaml", lock))
            assert not verification.valid, f"accepted malformed provenance {effective_path}.{field}"
            assert verification.problems
            checks += 1
    assert checks >= 100


@pytest.mark.parametrize(
    ("case", "problem_fragment"),
    [
        ("unknown_group", "not a canonical scene group"),
        ("group_string", "objects must be a mapping"),
        ("environment_string", "environment must be a non-empty canonical entity mapping"),
        ("missing_group", "missing required canonical group 'lights'"),
        ("empty_environment", "environment must be a non-empty canonical entity mapping"),
        ("invalid_name", "has an invalid entity name"),
        ("duplicate_name", "duplicates bare entity name"),
    ],
)
def test_lock_scene_envelope_tamper_is_rejected_after_all_digest_rehashes(
    component_world,
    tmp_path: Path,
    case: str,
    problem_fragment: str,
) -> None:
    component_world.register("scene://room", "environment")
    component_world.register("object://item", "object")
    component_world.register("robot://robot", "robot")
    compiler = component_world.compiler()
    compiled = compiler.compile_mapping(
        _run(
            {
                "scene": {
                    "environment": {"use": "scene://room"},
                    "objects": {"object_a": {"use": "object://item"}},
                    "robots": {"robot_b": {"use": "robot://robot"}},
                }
            }
        )
    )
    lock = compiled.lock_dict()
    scene = lock["plan"]["scenario"]["scene"]
    entities = lock["plan"]["entities"]
    if case == "unknown_group":
        scene["unknown"] = {}
    elif case == "group_string":
        scene["objects"] = "invalid"
        entities.pop("objects.object_a")
    elif case == "environment_string":
        scene["environment"] = "invalid"
        entities.pop("environment")
    elif case == "missing_group":
        del scene["lights"]
    elif case == "empty_environment":
        scene["environment"] = {}
        entities.pop("environment")
    elif case == "invalid_name":
        entity = scene["objects"].pop("object_a")
        entity["id"] = "objects.bad.name"
        scene["objects"]["bad.name"] = entity
        entities["objects.bad.name"] = entities.pop("objects.object_a")
        entities["objects.bad.name"]["id"] = "objects.bad.name"
    elif case == "duplicate_name":
        entity = scene["robots"].pop("robot_b")
        entity["id"] = "robots.object_a"
        scene["robots"]["object_a"] = entity
        entities["robots.object_a"] = entities.pop("robots.robot_b")
        entities["robots.object_a"]["id"] = "robots.object_a"
    else:  # pragma: no cover
        raise AssertionError(case)
    _rehash_lock(lock, scenario_changed=True)
    verification = compiler.verify_lock(_write_lock(tmp_path / f"scene-envelope-{case}.lock.yaml", lock))
    assert not verification.valid
    assert any(problem_fragment in problem for problem in verification.problems)


@pytest.mark.parametrize(
    ("field", "value", "problem_fragment"),
    [
        ("scale", [1.0], "scale must contain exactly 3 positive finite numbers"),
        ("scale", [-1.0, 1.0, 1.0], "scale must contain exactly 3 positive finite numbers"),
        ("pose", {"anything": 1}, "pose contains unexpected field"),
        (
            "pose",
            {"xyz_m": [0.0], "quat_xyzw": [0.0]},
            "pose.xyz_m must contain exactly 3 finite numbers",
        ),
        (
            "pose",
            {"xyz_m": [0.0, 0.0, 0.0], "quat_xyzw": [0.0, 0.0, 0.0, 2.0]},
            "pose.quat_xyzw must be a unit quaternion",
        ),
    ],
)
def test_lock_scene_entity_numeric_shape_tamper_is_rejected_after_all_digest_rehashes(
    component_world,
    tmp_path: Path,
    field: str,
    value: Any,
    problem_fragment: str,
) -> None:
    component_world.register("object://item", "object")
    compiler = component_world.compiler()
    compiled = compiler.compile_mapping(_run({"scene": {"objects": {"item": {"use": "object://item"}}}}))
    lock = compiled.lock_dict()
    for entity in (
        lock["plan"]["scenario"]["scene"]["objects"]["item"],
        lock["plan"]["entities"]["objects.item"],
    ):
        entity[field] = copy.deepcopy(value)
    _rehash_lock(lock, scenario_changed=True)

    verification = compiler.verify_lock(_write_lock(tmp_path / f"entity-{field}-{len(str(value))}.lock.yaml", lock))

    assert not verification.valid
    assert any(problem_fragment in problem for problem in verification.problems)


def test_lock_rejects_non_neutral_scenario_variant_even_when_join_and_digests_match(
    component_world,
    tmp_path: Path,
) -> None:
    scenario = component_world.register("scenario://tests/neutral", "scenario", defaults={"scene": {}})
    compiler = component_world.compiler()
    compiled = compiler.compile_mapping(_run({"use": scenario.identity}))
    lock = compiled.lock_dict()
    scenario_component = next(item for item in lock["plan"]["components"] if item["kind"] == "scenario")
    scenario_component["variant"] = "pybullet"
    lock["plan"]["scenario"]["source"]["variant"] = "pybullet"
    _rehash_lock(lock)

    verification = compiler.verify_lock(_write_lock(tmp_path / "scenario-variant.lock.yaml", lock))

    assert not verification.valid
    assert any("backend-neutral Scenario" in problem for problem in verification.problems)


@pytest.mark.parametrize(
    ("mount", "problem_fragment"),
    [
        ("ghost.frames.camera", "must target an entity"),
        ("robot.frames.missing", "frame not declared"),
        ("robot.links.missing", "link not declared"),
    ],
)
def test_lock_sensor_mount_tamper_is_rejected_after_all_digest_rehashes(
    component_world,
    tmp_path: Path,
    mount: str,
    problem_fragment: str,
) -> None:
    component_world.register(
        "robot://mount-target",
        "robot",
        semantics={"frames": ["camera"], "links": ["base"], "groups": {}, "joints": []},
    )
    component_world.register("sensor://camera", "sensor")
    compiler = component_world.compiler()
    compiled = compiler.compile_mapping(
        _run(
            {
                "scene": {
                    "robots": {"robot": {"use": "robot://mount-target"}},
                    "sensors": {"camera": {"use": "sensor://camera", "mount": "robot.frames.camera"}},
                }
            }
        )
    )
    lock = compiled.lock_dict()
    lock["plan"]["scenario"]["scene"]["sensors"]["camera"]["mount"] = mount
    lock["plan"]["entities"]["sensors.camera"]["mount"] = mount
    _rehash_lock(lock, scenario_changed=True)

    verification = compiler.verify_lock(_write_lock(tmp_path / f"sensor-mount-{mount.replace('.', '-')}.yaml", lock))

    assert not verification.valid
    assert any(problem_fragment in problem for problem in verification.problems)


def test_registered_alias_and_inline_duplicate_dedupe_are_order_independent(component_world, tmp_path: Path) -> None:
    component_world.register("object://canonical/cube", "object", with_resource=True)
    component_world.registry.register_alias("object://alias/cube", "object://canonical/cube")
    first_objects = {
        "alias": {"use": "object://alias/cube"},
        "canonical": {"use": "object://canonical/cube"},
    }
    reversed_objects = dict(reversed(list(first_objects.items())))
    compiler = component_world.compiler()
    first = compiler.compile_mapping(_run({"scene": {"objects": first_objects}}))
    reversed_run = compiler.compile_mapping(_run({"scene": {"objects": reversed_objects}}))
    assert first.execution_plan.to_dict(portable=True) == reversed_run.execution_plan.to_dict(portable=True)
    assert first.lock_dict() == reversed_run.lock_dict()
    component = next(item for item in first.execution_plan.components if item.identity == "object://canonical/cube")
    assert component.requested == "object://canonical/cube@1.0.0"

    asset_a = tmp_path / "a.obj"
    asset_z = tmp_path / "z.obj"
    asset_a.write_bytes(b"same")
    asset_z.write_bytes(b"same")
    duplicate_objects = {
        "from_z": {"asset": {"uri": str(asset_z), "format": "obj"}},
        "from_a": {"asset": {"uri": str(asset_a), "format": "obj"}},
    }
    first = compiler.compile_mapping(_run({"scene": {"objects": duplicate_objects}}))
    reversed_duplicates = dict(reversed(list(duplicate_objects.items())))
    reversed_run = compiler.compile_mapping(_run({"scene": {"objects": reversed_duplicates}}))
    assert first.execution_plan.to_dict(portable=True) == reversed_run.execution_plan.to_dict(portable=True)
    assert first.lock_dict() == reversed_run.lock_dict()


class _Response:
    def __init__(self, uri: str, payload: bytes) -> None:
        self._uri = uri
        self._payload = payload
        self._sent = False
        self.headers: dict[str, str] = {}

    def __enter__(self):
        return self

    def __exit__(self, *_args) -> None:
        return None

    def geturl(self) -> str:
        return self._uri

    def read(self, _size: int) -> bytes:
        if self._sent:
            return b""
        self._sent = True
        return self._payload


def test_remote_duplicate_dedupe_ignores_cache_hit_and_entity_insertion_order(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    payload = b"same-remote-content"
    digest = hashlib.sha256(payload).hexdigest()
    cache = tmp_path / "cache"
    resolver = ResourceResolver(trusted_roots=[tmp_path], cache_dir=cache)

    def fake_urlopen(request, timeout):
        return _Response(request.full_url, payload)

    monkeypatch.setattr("fastsim.assets.resolver.urllib.request.urlopen", fake_urlopen)
    compiler = ConfigCompiler(ComponentRegistry(), resolver)
    objects = {
        "from_z": {
            "asset": {"uri": "https://assets.test/z.obj", "format": "obj", "sha256": digest},
        },
        "from_a": {
            "asset": {"uri": "https://assets.test/a.obj", "format": "obj", "sha256": digest},
        },
    }
    first = compiler.compile_mapping(_run({"scene": {"objects": objects}}))
    cache_file = cache / "sha256" / digest[:2] / digest
    cache_file.unlink()
    reversed_run = compiler.compile_mapping(_run({"scene": {"objects": dict(reversed(list(objects.items())))}}))

    first_inline = next(
        item for item in first.execution_plan.components if item.identity.startswith("inline://object/")
    )
    second_inline = next(
        item for item in reversed_run.execution_plan.components if item.identity.startswith("inline://object/")
    )
    assert first_inline.resources[0].cache_hit is True
    assert second_inline.resources[0].cache_hit is False
    assert first.execution_plan.to_dict(portable=True) == reversed_run.execution_plan.to_dict(portable=True)
    assert first.lock_dict() == reversed_run.lock_dict()
