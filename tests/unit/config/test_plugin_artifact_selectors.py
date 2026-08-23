from __future__ import annotations

import copy
import hashlib
from pathlib import Path

import pytest
import yaml

from fastsim.config import write_config_file
from fastsim.diagnostics import ConfigCompileError
from fastsim.plan import content_digest, thaw
from fastsim.plugins import PluginBinding


def _codes(error: ConfigCompileError) -> set[str]:
    return {item.code for item in error.diagnostics}


def _paths(error: ConfigCompileError) -> set[str]:
    return {item.path for item in error.diagnostics}


def _register_artifact_plugin(
    component_world,
    *,
    required: bool = True,
    selector: dict | None = None,
    defaults: dict | None = None,
) -> None:
    component_world.register(
        "plugin://example/model-loader",
        "plugin",
        defaults=defaults,
        semantics={
            "plugin": {
                "role": "extension",
                "services": {"optional": ["artifact.read"], "required": []},
                "artifacts": {
                    "model": selector
                    or {
                        "uri": "artifact.uri",
                        "sha256": "artifact.sha256",
                        "format": "onnx",
                        "required": required,
                    }
                },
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
                    "additionalProperties": False,
                }
            },
            "additionalProperties": False,
        },
    )


def _run(config: dict | None = None) -> dict:
    return {
        "schema": "fastsim/2",
        "name": "plugin-artifact",
        "backend": "pybullet",
        "scenario": {"scene": {}},
        "plugins": {
            "loader": {
                "use": "plugin://example/model-loader",
                "config": config or {},
            }
        },
    }


def _sha256(path: Path) -> str:
    return hashlib.sha256(path.read_bytes()).hexdigest()


def test_local_artifact_compiles_full_record_and_portable_lock_roundtrip(component_world, tmp_path: Path) -> None:
    _register_artifact_plugin(component_world)
    artifact = tmp_path / "policy.onnx"
    artifact.write_bytes(b"deterministic-policy")
    digest = _sha256(artifact)
    run_path = write_config_file(
        tmp_path / "run.yaml",
        _run({"artifact": {"uri": "policy.onnx", "sha256": digest}}),
    )

    compiler = component_world.compiler()
    compiled = compiler.compile_file(run_path)
    plugin = thaw(compiled.effective)["plugins"]["loader"]
    assert plugin["requirements"]["services"] == ["artifact.read"]
    assert plugin["access"]["services"] == ["artifact.read"]
    assert plugin["requirements"]["artifacts"] == {
        "model": {
            "cache_hit": True,
            "format": "onnx",
            "local_path": str(artifact),
            "requested_uri": artifact.as_uri(),
            "resolved_uri": artifact.as_uri(),
            "sha256": digest,
        }
    }
    assert compiled.explain("plugins.loader.requirements.artifacts.model.local_path").origin["kind"] == (
        "plugin_artifact_selector"
    )
    binding = PluginBinding.from_plan(compiled.execution_plan, "loader")
    assert thaw(binding.requirements)["artifacts"] == {"model": {"format": "onnx", "sha256": digest}}
    assert thaw(binding.config)["artifact"]["uri"] == "artifact://model"
    serialized_binding = yaml.safe_dump(
        {"config": thaw(binding.config), "requirements": thaw(binding.requirements)},
        sort_keys=True,
    )
    assert str(artifact) not in serialized_binding
    assert "resolved_uri" not in serialized_binding
    assert "local_path" not in serialized_binding

    portable = compiled.execution_plan.to_dict(portable=True)
    assert portable["plugins"]["loader"]["requirements"]["artifacts"] == {
        "model": {"format": "onnx", "requested_uri": artifact.as_uri(), "sha256": digest}
    }
    lock = compiled.lock_dict()
    artifact_location = next(item for item in lock["resource_locations"] if item["name"] == "plugin/loader/model")
    assert artifact_location["local_path"] == str(artifact)
    assert artifact_location["sha256"] == digest
    lock_path = compiled.write_lock(tmp_path / "run.lock.yaml")
    assert compiler.verify_lock(lock_path).valid
    assert compiler.compile_locked(run_path, lock_path).execution_plan.digest == compiled.execution_plan.digest


def test_local_artifact_without_authored_digest_is_rejected(component_world, tmp_path: Path) -> None:
    _register_artifact_plugin(component_world)
    artifact = tmp_path / "local.bin"
    artifact.write_bytes(b"local-content")
    run_path = write_config_file(tmp_path / "run.yaml", _run({"artifact": {"uri": "local.bin"}}))

    with pytest.raises(ConfigCompileError) as caught:
        component_world.compiler().compile_file(run_path)
    assert "PLUGIN_ARTIFACT_DIGEST_REQUIRED" in _codes(caught.value)


def test_artifact_digest_mismatch_and_path_escape_fail_at_compile_time(component_world, tmp_path: Path) -> None:
    _register_artifact_plugin(component_world)
    artifact = tmp_path / "model.onnx"
    artifact.write_bytes(b"model")
    mismatch_path = write_config_file(
        tmp_path / "mismatch.yaml",
        _run({"artifact": {"uri": "model.onnx", "sha256": "0" * 64}}),
    )
    with pytest.raises(ConfigCompileError) as caught:
        component_world.compiler().compile_file(mismatch_path)
    assert "RESOURCE_DIGEST_MISMATCH" in _codes(caught.value)
    assert "plugins.loader.config.artifact.uri" in _paths(caught.value)

    outside = tmp_path.parent / f"outside-{tmp_path.name}.onnx"
    outside.write_bytes(b"outside")
    escape_path = write_config_file(
        tmp_path / "escape.yaml",
        _run({"artifact": {"uri": f"../{outside.name}", "sha256": _sha256(outside)}}),
    )
    with pytest.raises(ConfigCompileError) as caught:
        component_world.compiler().compile_file(escape_path)
    assert "RESOURCE_OUTSIDE_TRUSTED_ROOT" in _codes(caught.value)
    assert "plugins.loader.config.artifact.uri" in _paths(caught.value)


def test_relative_artifact_in_memory_never_depends_on_process_cwd(component_world, tmp_path: Path) -> None:
    _register_artifact_plugin(component_world)
    artifact = tmp_path / "relative.onnx"
    artifact.write_bytes(b"relative")
    run = _run({"artifact": {"uri": "relative.onnx", "sha256": _sha256(artifact)}})

    with pytest.raises(ConfigCompileError) as caught:
        component_world.compiler().compile_mapping(run)
    assert "RELATIVE_PLUGIN_ARTIFACT_REQUIRES_FILE_SOURCE" in _codes(caught.value)

    compiled = component_world.compiler().compile_mapping(run, source=str(tmp_path / "memory-source.yaml"))
    record = thaw(compiled.effective)["plugins"]["loader"]["requirements"]["artifacts"]["model"]
    assert record["local_path"] == str(artifact)


def test_https_artifact_requires_digest_before_network_access(component_world) -> None:
    _register_artifact_plugin(component_world)
    run = _run({"artifact": {"uri": "https://assets.example/policy.onnx"}})

    with pytest.raises(ConfigCompileError) as caught:
        component_world.compiler().compile_mapping(run)
    assert "PLUGIN_ARTIFACT_DIGEST_REQUIRED" in _codes(caught.value)
    diagnostic = next(item for item in caught.value.diagnostics if item.code == "PLUGIN_ARTIFACT_DIGEST_REQUIRED")
    assert diagnostic.path == "plugins.loader.config.artifact.sha256"


def test_artifact_uri_credentials_query_and_fragment_are_rejected_without_secret_echo(
    component_world,
    tmp_path: Path,
) -> None:
    _register_artifact_plugin(component_world)
    artifact = tmp_path / "secret-model.onnx"
    artifact.write_bytes(b"secret-model-content")
    raw_uri = f"file://user:password@localhost{artifact.as_posix()}?token=top-secret#private"
    run = _run({"artifact": {"uri": raw_uri, "sha256": _sha256(artifact)}})

    with pytest.raises(ConfigCompileError) as caught:
        component_world.compiler().compile_mapping(run)
    assert _codes(caught.value) == {"INVALID_RESOURCE_URI"}
    rendered = str(caught.value)
    for secret in ("user", "password", "token", "top-secret", "private"):
        assert secret not in rendered


def test_percent_encoded_file_authority_cannot_bypass_artifact_uri_sanitization(
    component_world,
    tmp_path: Path,
) -> None:
    _register_artifact_plugin(component_world)
    artifact = tmp_path / "encoded-authority.onnx"
    artifact.write_bytes(b"encoded-authority")
    raw_uri = f"file://user%3Apassword%40local-secret-host{artifact.as_posix()}?%74oken=top-secret#%70rivate"
    with pytest.raises(ConfigCompileError) as caught:
        component_world.compiler().compile_mapping(_run({"artifact": {"uri": raw_uri, "sha256": _sha256(artifact)}}))
    assert _codes(caught.value) == {"INVALID_RESOURCE_URI"}
    rendered = str(caught.value)
    for secret in (
        "user%3Apassword%40",
        "local-secret-host",
        "%74oken",
        "top-secret",
        "%70rivate",
    ):
        assert secret not in rendered


def test_manifest_default_artifact_uri_secrets_are_rejected_without_secret_echo(
    component_world,
    tmp_path: Path,
) -> None:
    artifact = tmp_path / "default-secret-model.onnx"
    artifact.write_bytes(b"default-secret-model")
    raw_uri = f"file://user:password@localhost{artifact.as_posix()}?token=top-secret#private"
    _register_artifact_plugin(
        component_world,
        defaults={"artifact": {"uri": raw_uri, "sha256": _sha256(artifact)}},
    )

    with pytest.raises(ConfigCompileError) as caught:
        component_world.compiler().compile_mapping(_run())
    assert _codes(caught.value) == {"INVALID_RESOURCE_URI"}
    rendered = str(caught.value)
    for secret in ("user", "password", "token", "top-secret", "private"):
        assert secret not in rendered


def test_rehashed_lock_cannot_reintroduce_secret_artifact_uri(component_world, tmp_path: Path) -> None:
    _register_artifact_plugin(component_world)
    artifact = tmp_path / "locked.onnx"
    artifact.write_bytes(b"locked")
    run_path = write_config_file(
        tmp_path / "run.yaml",
        _run({"artifact": {"uri": "locked.onnx", "sha256": _sha256(artifact)}}),
    )
    compiler = component_world.compiler()
    lock = compiler.compile_file(run_path).lock_dict()
    artifact_record = lock["plan"]["plugins"]["loader"]["requirements"]["artifacts"]["model"]
    artifact_record["requested_uri"] = "https://user:password@example.com/model.onnx?token=secret"
    plan_without_digest = copy.deepcopy(lock["plan"])
    plan_without_digest.pop("digest")
    lock["plan"]["digest"] = content_digest(plan_without_digest)
    lock["lock_digest"] = content_digest({"plan": lock["plan"], "resource_locations": lock["resource_locations"]})
    lock_path = tmp_path / "tampered.lock.yaml"
    lock_path.write_text(yaml.safe_dump(lock, sort_keys=True), encoding="utf-8")

    verification = compiler.verify_lock(lock_path)
    assert not verification.valid
    assert any("requested_uri must be a sanitized portable URI" in problem for problem in verification.problems)


def test_rehashed_lock_rejects_fabricated_artifact_selector_provenance(component_world, tmp_path: Path) -> None:
    _register_artifact_plugin(component_world)
    artifact = tmp_path / "provenance.onnx"
    artifact.write_bytes(b"provenance")
    run_path = write_config_file(
        tmp_path / "provenance-run.yaml",
        _run({"artifact": {"uri": "provenance.onnx", "sha256": _sha256(artifact)}}),
    )
    compiler = component_world.compiler()
    compiled = compiler.compile_file(run_path)
    assert compiler.verify_lock(compiled.write_lock(tmp_path / "clean-provenance.lock.yaml")).valid
    lock = compiled.lock_dict()
    origin = lock["plan"]["provenance"]["plugins.loader.requirements.artifacts.model.sha256"]
    assert origin["kind"] == "plugin_artifact_selector"
    origin["component"] = "plugin://fabricated/other"
    origin["manifest_sha256"] = "0" * 64
    origin["version"] = "99.99.99"
    plan_without_digest = copy.deepcopy(lock["plan"])
    plan_without_digest.pop("digest")
    lock["plan"]["digest"] = content_digest(plan_without_digest)
    lock["lock_digest"] = content_digest({"plan": lock["plan"], "resource_locations": lock["resource_locations"]})
    lock_path = tmp_path / "fabricated-provenance.lock.yaml"
    lock_path.write_text(yaml.safe_dump(lock, sort_keys=True), encoding="utf-8")

    verification = compiler.verify_lock(lock_path)

    assert not verification.valid
    assert any("canonical component metadata" in problem for problem in verification.problems)


@pytest.mark.parametrize(
    ("target", "unsafe_value", "problem_fragment"),
    (
        (
            "requested_uri",
            "https://user%3Apassword%40example.invalid/model.onnx",
            "requested_uri must be a sanitized portable URI",
        ),
        (
            "resolved_uri",
            "file://local-secret-host/trusted/cache/model.onnx",
            "resolved_uri must be a sanitized portable URI",
        ),
        (
            "local_path",
            "relative/cache/model.onnx",
            "local_path must be absolute",
        ),
    ),
)
def test_rehashed_lock_rejects_encoded_authority_and_relative_location(
    component_world,
    tmp_path: Path,
    target: str,
    unsafe_value: str,
    problem_fragment: str,
) -> None:
    _register_artifact_plugin(component_world)
    artifact = tmp_path / "locked-location.onnx"
    artifact.write_bytes(b"locked-location")
    run_path = write_config_file(
        tmp_path / "run.yaml",
        _run({"artifact": {"uri": "locked-location.onnx", "sha256": _sha256(artifact)}}),
    )
    compiler = component_world.compiler()
    lock = compiler.compile_file(run_path).lock_dict()
    if target == "requested_uri":
        artifact_record = lock["plan"]["plugins"]["loader"]["requirements"]["artifacts"]["model"]
        artifact_record[target] = unsafe_value
        plan_without_digest = copy.deepcopy(lock["plan"])
        plan_without_digest.pop("digest")
        lock["plan"]["digest"] = content_digest(plan_without_digest)
    else:
        artifact_location = next(item for item in lock["resource_locations"] if item["name"] == "plugin/loader/model")
        artifact_location[target] = unsafe_value
    lock["lock_digest"] = content_digest({"plan": lock["plan"], "resource_locations": lock["resource_locations"]})
    lock_path = tmp_path / f"tampered-{target}.lock.yaml"
    lock_path.write_text(yaml.safe_dump(lock, sort_keys=True), encoding="utf-8")

    verification = compiler.verify_lock(lock_path)
    assert not verification.valid
    assert any(problem_fragment in problem for problem in verification.problems)


def test_optional_artifact_absence_is_explicit_and_does_not_resolve(component_world) -> None:
    _register_artifact_plugin(component_world, required=False)
    compiled = component_world.compiler().compile_mapping(_run())
    requirements = thaw(compiled.effective)["plugins"]["loader"]["requirements"]
    assert requirements.get("artifacts", {}) == {}
    assert compiled.lock_dict()["resource_locations"] == []


def test_required_artifact_absence_and_malformed_manifest_selector_fail_closed(component_world) -> None:
    _register_artifact_plugin(component_world)
    with pytest.raises(ConfigCompileError) as caught:
        component_world.compiler().compile_mapping(_run())
    assert "PLUGIN_ARTIFACT_REQUIRED" in _codes(caught.value)

    malformed_world = copy.copy(component_world)
    malformed_world.registry = type(component_world.registry)()
    with pytest.raises(ConfigCompileError) as caught:
        _register_artifact_plugin(
            malformed_world,
            selector={"uri": "artifact.*.uri", "format": "onnx", "required": "yes"},
        )
    assert "INVALID_PLUGIN_ARTIFACT_SELECTOR" in _codes(caught.value)


def test_two_plugin_instances_lock_only_their_own_artifact_records(component_world, tmp_path: Path) -> None:
    _register_artifact_plugin(component_world)
    first = tmp_path / "first.onnx"
    second = tmp_path / "second.onnx"
    first.write_bytes(b"first")
    second.write_bytes(b"second")
    run = _run({"artifact": {"uri": str(first), "sha256": _sha256(first)}})
    run["plugins"]["second"] = {
        "use": "plugin://example/model-loader",
        "config": {"artifact": {"uri": str(second), "sha256": _sha256(second)}},
    }

    compiled = component_world.compiler().compile_mapping(run)
    plugins = thaw(compiled.effective)["plugins"]
    assert plugins["loader"]["requirements"]["artifacts"]["model"]["local_path"] == str(first)
    assert plugins["second"]["requirements"]["artifacts"]["model"]["local_path"] == str(second)
    names = {item["name"] for item in compiled.lock_dict()["resource_locations"]}
    assert names == {"plugin/loader/model", "plugin/second/model"}


def test_same_content_digest_is_valid_for_distinct_plugin_artifact_locators(
    component_world,
    tmp_path: Path,
) -> None:
    _register_artifact_plugin(component_world)
    shared = tmp_path / "shared.onnx"
    shared.write_bytes(b"shared-artifact-content")
    config = {"artifact": {"uri": str(shared), "sha256": _sha256(shared)}}
    run = _run(config)
    run["plugins"]["second"] = {
        "use": "plugin://example/model-loader",
        "config": copy.deepcopy(config),
    }

    compiler = component_world.compiler()
    compiled = compiler.compile_mapping(run)
    lock = compiled.lock_dict()
    artifact_locations = [item for item in lock["resource_locations"] if item["name"].startswith("plugin/")]

    assert [item["name"] for item in artifact_locations] == [
        "plugin/loader/model",
        "plugin/second/model",
    ]
    assert len({item["sha256"] for item in artifact_locations}) == 1
    lock_path = compiled.write_lock(tmp_path / "shared.lock.yaml")
    assert compiler.verify_lock(lock_path).valid


def test_artifact_compilation_is_equivalent_across_yaml_json_and_toml(component_world, tmp_path: Path) -> None:
    _register_artifact_plugin(component_world)
    artifact = tmp_path / "portable.onnx"
    artifact.write_bytes(b"portable")
    run = _run({"artifact": {"uri": str(artifact), "sha256": _sha256(artifact)}})
    digests: set[str] = set()
    lock_digests: set[str] = set()
    effective_digests: set[str] = set()
    scenario_digests: set[str] = set()
    for suffix in ("yaml", "json", "toml"):
        run_path = write_config_file(tmp_path / f"run.{suffix}", run)
        compiled = component_world.compiler().compile_file(run_path)
        digests.add(compiled.execution_plan.digest)
        lock_digests.add(compiled.lock_dict()["lock_digest"])
        effective_digests.add(compiled.execution_plan.effective_sha256)
        scenario_digests.add(compiled.execution_plan.scenario.digest)
    assert len(effective_digests) == 1
    assert len(scenario_digests) == 1
    assert len(digests) == 3
    assert len(lock_digests) == 3
