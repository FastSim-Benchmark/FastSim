from __future__ import annotations

import copy

import pytest

from fastsim.config import write_config_file
from fastsim.config.model_services import normalize_model_services, parse_model_service_arguments
from fastsim.diagnostics import ConfigCompileError
from fastsim.plan import thaw

HOST = "plugin://fastsim/model"
TRANSPORT = "model-transport://fastsim/sdk-websocket"
PRESET = "model-preset://example/sdk"


def _catalog(world):
    world.register(HOST, "plugin", defaults={}, semantics={"plugin": {
        "configuration": {"schema": "fastsim-plugin-configuration/1", "components": ["transport"]},
    }})
    world.register(TRANSPORT, "config_component", defaults={"timeout_s": 3}, semantics={"config_component": {
        "schema": "fastsim-config-component/1", "api_version": "fastsim-model-transport/1",
        "capability_digest": "sha256:" + "1" * 64,
        "runtime": {"distribution": "fastsim-test-sdk", "distribution_version": "1.0.0",
                    "entry_point_group": "fastsim.config_components", "entry_point_name": "sdk",
                    "entry_point_value": "fastsim_test_sdk:factory"},
    }}, config_schema={"type": "object", "required": ["endpoint"], "additionalProperties": False,
                       "properties": {"endpoint": {"type": "string"}, "token_env": {"type": "string"},
                                      "timeout_s": {"type": "number"}}})
    world.register(PRESET, "config_preset", defaults={"transport": {
        "use": TRANSPORT, "config": {"endpoint": "http://legacy:9000"}}}, semantics={"config_preset": {
        "schema": "fastsim-config-preset/1", "host": {"identity": HOST, "version": "1.0.0"},
        "parameters": {"endpoint": "transport.config.endpoint"},
    }}, config_schema={"type": "object", "properties": {"endpoint": {"type": "string"}}})


def _run(endpoint=None):
    config = {} if endpoint is None else {"endpoint": endpoint}
    return {"schema": "fastsim/2", "name": "bindings", "backend": "isaaclab", "scenario": {"scene": {}},
            "plugins": {"model": {"use": HOST, "config": {"transport": {"use": TRANSPORT, "config": config}}}}}


def _config(compiled, name="model"):
    return thaw(compiled.execution_plan.plugins)[name]["config"]["transport"]["config"]


@pytest.mark.parametrize("address,expected", [
    ("10.0.0.1:9000", "http://10.0.0.1:9000"), ("https://model/path", "https://model/path"),
    ("ws://model/api/v1/infer", "ws://model/api/v1/infer"), ("[::1]:9000", "http://[::1]:9000"),
])
def test_normalize_addresses(address, expected):
    assert normalize_model_services({"model": address}) == {"model": {"endpoint": expected}}


@pytest.mark.parametrize("address", ["http://secret:password@host", "http://host?token=secret", "http://host#secret",
                                        "ftp://host", "http://host:99999", "http://", "bad host", "http://host:0", ""])
def test_invalid_addresses_are_redacted(address):
    with pytest.raises(ValueError) as caught:
        normalize_model_services({"model": address})
    assert "secret" not in str(caught.value) and "password" not in str(caught.value)


@pytest.mark.parametrize("values,tokens", [
    (["a=x", "a=y"], None), (["x", "y"], None), (["a=x", "y"], None),
    (["a=x"], ["b=TOKEN"]), (None, ["TOKEN"]), (["a=x"], ["a=bad-token"]),
    (["a=x"], ["a=TOKEN", "a=TOKEN2"]),
])
def test_invalid_cli_bindings(values, tokens):
    with pytest.raises(ValueError):
        parse_model_service_arguments(values, tokens)


def test_named_cli_and_bare_token():
    assert parse_model_service_arguments(["nav=host:9000", "grasp=wss://host:9001"], ["nav=NAV_TOKEN"])["nav"] == {
        "endpoint": "http://host:9000", "token_env": "NAV_TOKEN"}
    assert parse_model_service_arguments(["host:9000"], ["TOKEN"])["*"]["token_env"] == "TOKEN"


def test_legacy_and_override_before_validation_preserve_source(component_world):
    _catalog(component_world)
    compiler = component_world.compiler()
    assert _config(compiler.compile_mapping(_run("http://old:9000")))["endpoint"] == "http://old:9000"
    data = _run()
    original = copy.deepcopy(data)
    with pytest.raises(ConfigCompileError):
        compiler.compile_mapping(data)
    compiled = compiler.compile_mapping(data, model_services={"model": {"endpoint": "new:9000", "token_env": "TOKEN"}})
    assert data == original
    assert _config(compiled) == {"endpoint": "http://new:9000", "token_env": "TOKEN", "timeout_s": 3}
    assert compiled.explain("plugins.model.config.transport.config.endpoint").origin["kind"] == "api_override"
    assert _config(compiler.compile_mapping(_run("http://old"), model_services={"*": "new:9000"}))["endpoint"] == "http://new:9000"


def test_multiple_named_and_bare_ambiguity(component_world):
    _catalog(component_world)
    data = _run()
    data["plugins"]["grasp"] = copy.deepcopy(data["plugins"]["model"])
    compiled = component_world.compiler().compile_mapping(
        data, model_services={"model": "nav:9000", "grasp": "grasp:9001"},
    )
    assert _config(compiled)["endpoint"] == "http://nav:9000"
    assert _config(compiled, "grasp")["endpoint"] == "http://grasp:9001"
    with pytest.raises(ConfigCompileError, match="exactly one"):
        component_world.compiler().compile_mapping(data, model_services={"*": "host:9000"})


@pytest.mark.parametrize("target,value", [("missing", None), ("model", False), ("model", {"use": "plugin://example/other"})])
def test_unknown_disabled_nonmodel_rejected(component_world, target, value):
    _catalog(component_world)
    component_world.register("plugin://example/other", "plugin")
    data = _run()
    if value is not None:
        data["plugins"][target] = value
    with pytest.raises(ConfigCompileError, match="enabled plugin"):
        component_world.compiler().compile_mapping(data, model_services={target: "host:9000"})


def test_preset_override_and_lock_roundtrip(component_world, tmp_path):
    _catalog(component_world)
    data = _run()
    data["plugins"]["model"]["config"] = {"preset": PRESET, "params": {"endpoint": "http://authored"}}
    path = tmp_path / "run.yaml"
    write_config_file(path, data)
    original_bytes = path.read_bytes()
    compiler = component_world.compiler()
    compiled = compiler.compile_file(path, model_services={"model": "override:9000"})
    assert path.read_bytes() == original_bytes
    assert _config(compiled)["endpoint"] == "http://override:9000"
    lock_path = tmp_path / "run.lock.yaml"
    compiled.write_lock(lock_path)
    assert compiler.verify_lock(lock_path).valid
    # A deployment override is immutable in this lock; recompiling the unbound
    # source via compile_locked intentionally does not silently rebind it.
    with pytest.raises(ConfigCompileError, match="LOCK_MISMATCH"):
        compiler.compile_locked(path, lock_path)


def test_incompatible_transport_rejected(component_world):
    _catalog(component_world)
    data = _run()
    data["plugins"]["model"]["config"]["transport"]["use"] = "model-transport://example/custom"
    with pytest.raises(ConfigCompileError, match="sdk-websocket"):
        component_world.compiler().compile_mapping(data, model_services={"model": "host:9000"})


def test_malformed_api_bindings_have_structured_error(component_world):
    with pytest.raises(ConfigCompileError) as caught:
        component_world.compiler().compile_mapping(_run(), model_services={"model": "http://secret:password@host"})
    assert caught.value.diagnostics[0].code == "MODEL_SERVICE_BINDING_INVALID"
    assert "password" not in str(caught.value)


def test_launch_binding_wins_over_authoring_override(component_world, tmp_path):
    _catalog(component_world)
    data = _run("http://old")
    data["overrides"] = [{"path": "plugins.model.config.transport.config.endpoint", "value": "http://authored"}]
    compiler = component_world.compiler()
    compiled = compiler.compile_mapping(data, model_services={"model": "runtime:9000"})
    assert _config(compiled)["endpoint"] == "http://runtime:9000"
    assert compiled.explain("plugins.model.config.transport.config.endpoint").origin["source"] == "model_services"
    assert compiler.verify_lock(compiled.write_lock(tmp_path / "run.lock.yaml")).valid


def test_host_defaults_preserved(component_world):
    _catalog(component_world)
    component_world.register(HOST, "plugin", version="2.0.0", stable=False, defaults={"transport": {
        "config": {"timeout_s": 7, "token_env": "MODEL_TOKEN"},
    }}, semantics={
        "plugin": {"configuration": {"schema": "fastsim-plugin-configuration/1", "components": ["transport"]}},
    })
    data = _run()
    data["plugins"]["model"]["use"] = HOST + "@2.0.0"
    config = _config(component_world.compiler().compile_mapping(data, model_services={"*": "host:9000"}))
    assert config == {"endpoint": "http://host:9000", "timeout_s": 7, "token_env": "MODEL_TOKEN"}


def test_token_env_not_read_and_source_token_default_retained(component_world, monkeypatch):
    _catalog(component_world)
    monkeypatch.setenv("TOKEN", "this-secret-must-not-be-read")
    data = _run()
    data["plugins"]["model"]["config"]["transport"]["config"]["token_env"] = "TOKEN"
    compiled = component_world.compiler().compile_mapping(data, model_services={"model": "host:9000"})
    assert _config(compiled)["token_env"] == "TOKEN"
    assert "this-secret-must-not-be-read" not in repr(compiled.lock_dict())


def test_bound_lock_cannot_forge_override_provenance(component_world, tmp_path):
    from fastsim.plan import content_digest

    _catalog(component_world)
    compiler = component_world.compiler()
    lock = compiler.compile_mapping(_run(), model_services={"model": "host:9000"}).lock_dict()
    path = "plugins.model.config.transport.config.endpoint"
    lock["plan"]["provenance"][path]["value"] = "http://other:9000"
    payload = copy.deepcopy(lock["plan"])
    payload.pop("digest")
    lock["plan"]["digest"] = content_digest(payload)
    lock["lock_digest"] = content_digest({"plan": lock["plan"], "resource_locations": lock["resource_locations"]})
    lock_path = write_config_file(tmp_path / "tampered.lock.yaml", lock)
    assert not compiler.verify_lock(lock_path).valid


@pytest.mark.parametrize("value", [{"a.b": "host"}, {"a": {"endpoint": "host", "token": "secret"}},
                                   {"a": "http://host:"}, {"a": "bad.name=host"}, {"a": "http://host?"}])
def test_mapping_shape_and_host_validation(value):
    with pytest.raises(ValueError):
        normalize_model_services(value)


@pytest.mark.parametrize("binding", ["*", "model"])
def test_independent_paused_model_host_accepts_cli_endpoint_and_lock_provenance(component_world, tmp_path, binding):
    _catalog(component_world)
    paused = "plugin://fastsim/model-paused"
    component_world.register(paused, "plugin", defaults={}, semantics={"plugin": {
        "configuration": {"schema": "fastsim-plugin-configuration/1", "components": ["transport"]},
    }})
    data = _run()
    data["plugins"]["model"]["use"] = paused
    compiler = component_world.compiler()
    compiled = compiler.compile_mapping(data, model_services={binding: "127.0.0.1:9025"})
    assert _config(compiled)["endpoint"] == "http://127.0.0.1:9025"
    assert compiler.verify_lock(compiled.write_lock(tmp_path / "paused.lock.yaml")).valid
