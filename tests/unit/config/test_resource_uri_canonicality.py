from __future__ import annotations

import copy
import hashlib
from pathlib import Path
from typing import Any

import pytest

from fastsim.assets import ResolvedResource, ResourceResolver
from fastsim.assets.resolver import _canonicalize_resource_uri
from fastsim.config import ComponentManifest, ComponentRegistry, ConfigCompiler, write_config_file
from fastsim.diagnostics import ConfigCompileError
from fastsim.plan import content_digest

_HOSTILE_SCHEMEFUL_URIS = (
    pytest.param("//assets.example/model.obj", id="scheme-relative-authority"),
    pytest.param(
        "//uri-user:uri-password@assets.example/model.obj?access_token=uri-secret",
        id="scheme-relative-userinfo-query",
    ),
    pytest.param("https://assets.example/a b.obj", id="raw-space"),
    pytest.param("https://assets.example/a\tb.obj", id="raw-tab"),
    pytest.param("https://assets.example/a\nb.obj", id="raw-newline"),
    pytest.param("https://assets.example/a\x1fb.obj", id="c0-control"),
    pytest.param("https://assets.example/a\x7fb.obj", id="del-control"),
    pytest.param("https://assets.example/a\x85b.obj", id="c1-control"),
    pytest.param("https://assets.example/%.obj", id="lone-percent"),
    pytest.param("https://assets.example/%G0.obj", id="bad-percent-high"),
    pytest.param("https://assets.example/%0G.obj", id="bad-percent-low"),
    pytest.param("https://%65xample.test/model.obj", id="encoded-authority"),
    pytest.param("https://assets.example:bad/model.obj", id="bad-port"),
    pytest.param("https://uri-user:uri-password@assets.example/model.obj", id="userinfo"),
    pytest.param("https://assets.example/model.obj?access_token=uri-secret", id="query"),
    pytest.param("https://assets.example/model.obj#uri-private", id="fragment"),
    pytest.param("https://assets.example\\model.obj", id="authority-backslash"),
    pytest.param("https://assets.example/a\\b.obj", id="path-backslash"),
    pytest.param("HTTPS://assets.example/model.obj", id="uppercase-scheme"),
    pytest.param("https://Assets.example/model.obj", id="uppercase-authority"),
    pytest.param("https://assets.example/模型.obj", id="raw-nonascii-uri"),
)

_VALID_SCHEMEFUL_URIS = (
    "https://assets.example/models/a%20b.obj",
    "https://assets.example/models/a%2Fb.obj",
    "https://127.0.0.1:8443/model.obj",
    "https://[2001:db8::1]:8443/model.obj",
    "asset://catalog/model",
    "component://vendor/model",
    "file:///tmp/model%20one.obj",
)


def _code(error: ConfigCompileError) -> str:
    return error.diagnostics[0].code


def _run_for_inline_asset(asset: dict[str, Any], *, group: str = "objects") -> dict[str, Any]:
    entity = {"asset": asset}
    scene = {"environment": entity} if group == "environment" else {group: {"item": entity}}
    return {
        "schema": "fastsim/2",
        "name": "resource-uri-canonicality",
        "backend": "pybullet",
        "scenario": {"scene": scene},
    }


def _seed_cache(cache_dir: Path, payload: bytes) -> tuple[str, Path]:
    digest = hashlib.sha256(payload).hexdigest()
    target = cache_dir / "sha256" / digest[:2] / digest
    target.parent.mkdir(parents=True, exist_ok=True)
    target.write_bytes(payload)
    return digest, target


def _reseal_lock(lock: dict[str, Any]) -> None:
    plan = copy.deepcopy(lock["plan"])
    plan.pop("digest", None)
    lock["plan"]["digest"] = content_digest(plan)
    lock["lock_digest"] = content_digest({"plan": lock["plan"], "resource_locations": lock["resource_locations"]})


@pytest.mark.parametrize("uri", _HOSTILE_SCHEMEFUL_URIS)
@pytest.mark.parametrize("cache_seeded", [False, True], ids=["cache-miss", "cache-hit"])
def test_resolver_rejects_hostile_schemeful_uri_before_any_resource_io(
    uri: str,
    cache_seeded: bool,
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
) -> None:
    cache = tmp_path / "cache"
    payload = b"uri-preflight"
    digest = hashlib.sha256(payload).hexdigest()
    if cache_seeded:
        _seed_cache(cache, payload)
    resolver = ResourceResolver(trusted_roots=[tmp_path], cache_dir=cache, offline=not cache_seeded)
    calls = {"https": 0, "local": 0}

    def forbidden_https(*args: Any, **kwargs: Any) -> ResolvedResource:
        calls["https"] += 1
        raise AssertionError("URI preflight reached HTTPS/cache resolution")

    def forbidden_local(*args: Any, **kwargs: Any) -> ResolvedResource:
        calls["local"] += 1
        raise AssertionError("URI preflight reached local file resolution")

    monkeypatch.setattr(resolver, "_resolve_https", forbidden_https)
    monkeypatch.setattr(resolver, "_resolve_local", forbidden_local)

    with pytest.raises(ConfigCompileError) as caught:
        resolver.resolve(uri, base_dir=tmp_path, expected_sha256=digest)

    assert _code(caught.value) == "INVALID_RESOURCE_URI"
    assert calls == {"https": 0, "local": 0}
    rendered = str(caught.value)
    for secret in ("uri-user", "uri-password", "access_token", "uri-secret", "uri-private"):
        assert secret not in rendered


@pytest.mark.parametrize("uri", _VALID_SCHEMEFUL_URIS)
def test_shared_lexical_policy_preserves_valid_canonical_schemeful_uris(uri: str) -> None:
    assert _canonicalize_resource_uri(uri, allow_local_path=False) == uri


@pytest.mark.parametrize(
    "uri",
    (
        "https://assets.example/models/a%20b.obj",
        "https://assets.example/models/a%2Fb.obj",
        "https://127.0.0.1:8443/model.obj",
        "https://[2001:db8::1]:8443/model.obj",
    ),
)
def test_valid_https_authority_and_escapes_use_digest_cache(uri: str, tmp_path: Path) -> None:
    payload = b"canonical-cache"
    digest, target = _seed_cache(tmp_path / "cache", payload)
    resolver = ResourceResolver(trusted_roots=[tmp_path], cache_dir=tmp_path / "cache", offline=True)

    resolved = resolver.resolve(uri, base_dir=tmp_path, expected_sha256=digest)

    assert resolved.requested_uri == uri
    assert resolved.resolved_uri == uri
    assert resolved.local_path == target
    assert resolved.cache_hit is True


def test_local_space_and_unicode_path_becomes_percent_encoded_file_provenance(tmp_path: Path) -> None:
    asset = tmp_path / "asset folder" / "厨房模型.obj"
    asset.parent.mkdir()
    asset.write_bytes(b"local-unicode")
    resolver = ResourceResolver(trusted_roots=[tmp_path], cache_dir=tmp_path / "cache")

    resolved = resolver.resolve("asset folder/厨房模型.obj", base_dir=tmp_path)

    assert resolved.requested_uri == asset.resolve().as_uri()
    assert resolved.resolved_uri == asset.resolve().as_uri()
    assert "%20" in resolved.requested_uri
    assert "厨房模型" not in resolved.requested_uri


@pytest.mark.parametrize("suffix", [".yaml", ".json", ".toml"])
def test_yaml_json_toml_compile_local_unicode_path_to_same_file_provenance(
    suffix: str,
    tmp_path: Path,
) -> None:
    asset = tmp_path / "asset folder" / "厨房模型.obj"
    asset.parent.mkdir()
    asset.write_bytes(b"codec-local-unicode")
    resolver = ResourceResolver(trusted_roots=[tmp_path], cache_dir=tmp_path / "cache")
    compiler = ConfigCompiler(ComponentRegistry(), resolver)
    run_path = write_config_file(
        tmp_path / f"run{suffix}",
        _run_for_inline_asset({"uri": "asset folder/厨房模型.obj", "format": "obj"}),
    )

    compiled = compiler.compile_file(run_path)
    resource = compiled.execution_plan.components[0].resources[0]

    assert resource.requested_uri == asset.resolve().as_uri()
    assert resource.resolved_uri == asset.resolve().as_uri()
    assert compiler.verify_lock(compiled.write_lock(tmp_path / f"run{suffix}.lock.yaml")).valid


@pytest.mark.parametrize("suffix", [".yaml", ".json", ".toml"])
def test_yaml_json_toml_reject_hostile_uri_before_resolver(
    suffix: str,
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
) -> None:
    resolver = ResourceResolver(trusted_roots=[tmp_path], cache_dir=tmp_path / "cache")
    calls = 0

    def forbidden(*args: Any, **kwargs: Any) -> ResolvedResource:
        nonlocal calls
        calls += 1
        raise AssertionError("hostile URI reached resolver")

    monkeypatch.setattr(resolver, "resolve", forbidden)
    compiler = ConfigCompiler(ComponentRegistry(), resolver)
    run_path = write_config_file(
        tmp_path / f"hostile{suffix}",
        _run_for_inline_asset({"uri": "https://assets.example/%GG.obj", "format": "obj", "sha256": "a" * 64}),
    )

    with pytest.raises(ConfigCompileError) as caught:
        compiler.compile_file(run_path)

    assert _code(caught.value) == "INVALID_RESOURCE_URI"
    assert calls == 0


@pytest.mark.parametrize("group", ["environment", "objects", "articulations", "robots"])
@pytest.mark.parametrize("hostile_index", [0, 1, 2], ids=["primary", "secondary", "third"])
def test_inline_bundle_all_physical_kinds_preflight_every_uri_before_first_resolution(
    group: str,
    hostile_index: int,
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
) -> None:
    resolver = ResourceResolver(trusted_roots=[tmp_path], cache_dir=tmp_path / "cache")
    calls = 0

    def forbidden(*args: Any, **kwargs: Any) -> ResolvedResource:
        nonlocal calls
        calls += 1
        raise AssertionError("bundle resolution began before lexical preflight completed")

    monkeypatch.setattr(resolver, "resolve", forbidden)
    specs: dict[str, dict[str, str]] = {}
    for index, name in enumerate(("primary", "secondary", "third")):
        specs[name] = {
            "uri": "https://assets.example/a b.obj" if index == hostile_index else f"{name}.obj",
            "format": "obj",
            "role": "simulation" if index == 0 else "visual",
        }
    compiler = ConfigCompiler(ComponentRegistry(), resolver)

    with pytest.raises(ConfigCompileError) as caught:
        compiler.compile_mapping(
            _run_for_inline_asset({"resources": specs}, group=group),
            source_base=tmp_path,
        )

    assert "INVALID_RESOURCE_URI" in {item.code for item in caught.value.diagnostics}
    assert calls == 0


@pytest.mark.parametrize("kind", ["environment", "object", "articulation", "robot"])
@pytest.mark.parametrize("hostile_index", [0, 1, 2], ids=["primary", "secondary", "third"])
def test_component_manifest_rejects_hostile_resource_at_every_ordinal(kind: str, hostile_index: int) -> None:
    resources: dict[str, dict[str, str]] = {}
    for index, name in enumerate(("primary", "secondary", "third")):
        resources[name] = {
            "uri": "https://assets.example/%GG.obj" if index == hostile_index else f"{name}.obj",
            "format": "obj",
            "role": "simulation",
        }
    manifest = {
        "schema": "fastsim-component/1",
        "id": ("scene://tests/uri" if kind == "environment" else f"{kind}://tests/uri"),
        "version": "1.0.0",
        "kind": kind,
        "capabilities": [],
        "requires": [],
        "defaults": {},
        "semantics": {},
        "config_schema": {},
        "variants": {"*": {"resources": resources}},
    }

    with pytest.raises(ConfigCompileError) as caught:
        ComponentManifest.from_mapping(manifest, source="/tmp/manifest.yaml", provider="test")

    assert "INVALID_RESOURCE_URI" in {item.code for item in caught.value.diagnostics}


def test_registry_release_manifest_uri_fails_before_resource_resolver(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
) -> None:
    index = {
        "schema": "fastsim-registry-index/1",
        "components": {
            "object://tests/uri": {
                "stable": "1.0.0",
                "releases": {
                    "1.0.0": {
                        "manifest": "https://registry-user:registry-password@registry.test/manifest.yaml",
                        "sha256": "a" * 64,
                    }
                },
            }
        },
    }
    index_path = write_config_file(tmp_path / "index.yaml", index)
    resolver = ResourceResolver(trusted_roots=[tmp_path], cache_dir=tmp_path / "cache")
    calls = 0

    def forbidden(*args: Any, **kwargs: Any) -> ResolvedResource:
        nonlocal calls
        calls += 1
        raise AssertionError("invalid release URI reached resolver")

    monkeypatch.setattr(resolver, "resolve", forbidden)

    with pytest.raises(ConfigCompileError) as caught:
        ComponentRegistry().load_index(index_path, resolver=resolver)

    assert _code(caught.value) == "INVALID_RESOURCE_URI"
    assert calls == 0
    assert "registry-password" not in str(caught.value)


def test_registry_uri_lexical_gate_precedes_base_path_resolution(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
) -> None:
    path_calls = 0

    def forbidden_path(value: Any) -> tuple[Path | None, str | None]:
        nonlocal path_calls
        path_calls += 1
        raise AssertionError("invalid registry URI reached base-path resolution")

    monkeypatch.setattr("fastsim.config.registry._resolve_config_path", forbidden_path)
    resolver = ResourceResolver(trusted_roots=[tmp_path], cache_dir=tmp_path / "cache")

    with pytest.raises(ConfigCompileError) as caught:
        ComponentRegistry().load_index_uri(
            "https://registry-user:registry-password@registry.test/index.yaml",
            sha256="a" * 64,
            resolver=resolver,
            base_dir=tmp_path,
            provider="test",
        )

    assert _code(caught.value) == "INVALID_RESOURCE_URI"
    assert path_calls == 0
    assert "registry-password" not in str(caught.value)


@pytest.mark.parametrize("target", ["plan-requested", "location-resolved"])
@pytest.mark.parametrize(
    "hostile_uri",
    (
        "https://assets.example/a b.obj",
        "https://assets.example/%GG.obj",
        "https://lock-user:lock-password@assets.example/model.obj?lock_token=secret",
    ),
)
def test_resealed_hostile_lock_uri_fails_before_any_resource_stat_or_hash(
    target: str,
    hostile_uri: str,
    component_world: Any,
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
) -> None:
    component_world.register("object://tests/locked", "object", with_resource=True)
    run = {
        "schema": "fastsim/2",
        "name": "lock-uri-gate",
        "backend": "pybullet",
        "scenario": {"scene": {"objects": {"item": {"use": "object://tests/locked"}}}},
    }
    compiler = component_world.compiler()
    lock = compiler.compile_mapping(run).lock_dict()
    if target == "plan-requested":
        lock["plan"]["components"][0]["resources"][0]["requested_uri"] = hostile_uri
    else:
        lock["resource_locations"][0]["resolved_uri"] = hostile_uri
    _reseal_lock(lock)
    lock_path = write_config_file(tmp_path / f"tampered-{target}.lock.yaml", lock)
    hash_calls = 0
    stat_calls = 0

    def forbidden_hash(path: Path) -> str:
        nonlocal hash_calls
        hash_calls += 1
        raise AssertionError("invalid lock reached resource hashing")

    def forbidden_stat(path: Path) -> bool:
        nonlocal stat_calls
        stat_calls += 1
        raise AssertionError("invalid lock reached resource stat")

    monkeypatch.setattr("fastsim.config.compiler.file_sha256", forbidden_hash)
    monkeypatch.setattr(Path, "is_file", forbidden_stat)

    verification = compiler.verify_lock(lock_path)

    assert not verification.valid
    assert verification.checked_resources == 0
    assert hash_calls == 0
    assert stat_calls == 0
    rendered = "\n".join(verification.problems)
    for secret in ("lock-user", "lock-password", "lock_token", "secret"):
        assert secret not in rendered


def test_compiler_rejects_noncanonical_provenance_forged_by_resolver(tmp_path: Path) -> None:
    asset = tmp_path / "model.obj"
    asset.write_bytes(b"forged-resolver")
    digest = hashlib.sha256(asset.read_bytes()).hexdigest()

    class ForgedResolver:
        def resolve(self, uri: str, *, base_dir: Path, expected_sha256: str | None = None) -> ResolvedResource:
            return ResolvedResource(
                requested_uri="https://assets.example/%GG.obj",
                resolved_uri=asset.as_uri(),
                local_path=asset,
                sha256=digest,
                cache_hit=True,
            )

    compiler = ConfigCompiler(ComponentRegistry(), ForgedResolver())  # type: ignore[arg-type]

    with pytest.raises(ConfigCompileError) as caught:
        compiler.compile_mapping(
            _run_for_inline_asset({"uri": "model.obj", "format": "obj"}),
            source_base=tmp_path,
        )

    assert _code(caught.value) == "INVALID_RESOURCE_URI"
    assert "%GG" not in str(caught.value)


def test_no_resource_run_performs_no_resolver_work(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    resolver = ResourceResolver(trusted_roots=[tmp_path], cache_dir=tmp_path / "cache")
    calls = 0

    def forbidden(*args: Any, **kwargs: Any) -> ResolvedResource:
        nonlocal calls
        calls += 1
        raise AssertionError("no-resource Run reached resolver")

    monkeypatch.setattr(resolver, "resolve", forbidden)
    compiled = ConfigCompiler(ComponentRegistry(), resolver).compile_mapping(
        {
            "schema": "fastsim/2",
            "name": "no-resource",
            "backend": "pybullet",
            "scenario": {"scene": {}},
        }
    )

    assert compiled.execution_plan.components == ()
    assert calls == 0
