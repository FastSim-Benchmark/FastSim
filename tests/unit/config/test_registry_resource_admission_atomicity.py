from __future__ import annotations

import hashlib
from collections.abc import Callable
from pathlib import Path
from typing import Any

import pytest

from fastsim.assets import ResolvedResource, ResourceResolver
from fastsim.config import ComponentRegistry, write_config_file
from fastsim.diagnostics import ConfigCompileError, Diagnostic


def _digest(payload: bytes) -> str:
    return hashlib.sha256(payload).hexdigest()


def _codes(error: ConfigCompileError) -> set[str]:
    return {diagnostic.code for diagnostic in error.diagnostics}


def _manifest(identity: str, version: str) -> dict[str, Any]:
    return {
        "schema": "fastsim-component/1",
        "id": identity,
        "version": version,
        "kind": "object",
        "capabilities": [],
        "requires": [],
        "defaults": {},
        "semantics": {},
        "config_schema": {},
        "variants": {"*": {}},
    }


def _registry_state(registry: ComponentRegistry) -> tuple[Any, ...]:
    return (
        {identity: dict(releases) for identity, releases in registry._releases.items()},
        dict(registry._stable),
        dict(registry._aliases),
        tuple(registry._providers),
        dict(registry._installed_resource_scopes),
        dict(registry._manifest_resource_sources),
    )


def _seed_registry(registry: ComponentRegistry) -> None:
    registry.register(
        _manifest("object://tests/existing", "9.0.0"),
        stable=True,
        source="existing.yaml",
        provider="existing-provider",
    )
    registry.register_alias("object://tests/existing-alias", "object://tests/existing")


def _release_entry(path: Path) -> dict[str, str]:
    return {"manifest": path.name, "sha256": _digest(path.read_bytes())}


def test_registry_release_collection_preflights_before_first_resolution(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
) -> None:
    identity = "object://tests/registry-preflight"
    releases: dict[str, dict[str, str]] = {}
    for version in ("1.0.0", "1.1.0"):
        manifest_path = write_config_file(tmp_path / f"manifest-{version}.yaml", _manifest(identity, version))
        releases[version] = {
            "manifest": manifest_path.name,
            "sha256": _digest(manifest_path.read_bytes()),
        }
    releases["1.2.0"] = {
        "manifest": "https://assets.invalid/a\\b.yaml",
        "sha256": "a" * 64,
    }
    index_path = write_config_file(
        tmp_path / "index.yaml",
        {
            "schema": "fastsim-registry-index/1",
            "components": {identity: {"stable": "1.0.0", "releases": releases}},
        },
    )
    resolver = ResourceResolver(trusted_roots=[tmp_path], cache_dir=tmp_path / "cache")
    real_resolve = resolver.resolve
    calls: list[str] = []

    def observed(uri: str, **kwargs: Any) -> ResolvedResource:
        calls.append(uri)
        return real_resolve(uri, **kwargs)

    monkeypatch.setattr(resolver, "resolve", observed)
    registry = ComponentRegistry()
    before = _registry_state(registry)

    with pytest.raises(ConfigCompileError) as caught:
        registry.load_index(index_path, resolver=resolver, provider="tests")

    assert _codes(caught.value) == {"INVALID_RESOURCE_URI"}
    assert calls == []
    assert _registry_state(registry) == before


def test_registry_index_revalidates_resolver_provenance_before_read(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
) -> None:
    index_path = write_config_file(
        tmp_path / "remote-index.yaml",
        {"schema": "fastsim-registry-index/1", "components": {}},
    )
    payload = index_path.read_bytes()
    read_calls = 0

    class ForgedResolver:
        def resolve(self, uri: str, **kwargs: Any) -> ResolvedResource:
            return ResolvedResource(
                requested_uri=uri,
                resolved_uri=(
                    "https://audit-user:audit-password@assets.invalid/index.yaml"
                    "?audit_token=audit-secret#audit-fragment"
                ),
                local_path=index_path,
                sha256=_digest(payload),
                cache_hit=True,
            )

    import fastsim.config.registry as registry_module

    real_read = registry_module._read_registry_text

    def observed_read(resource_path: Path, *, path: str) -> str:
        nonlocal read_calls
        read_calls += 1
        return real_read(resource_path, path=path)

    monkeypatch.setattr(registry_module, "_read_registry_text", observed_read)
    registry = ComponentRegistry()
    before = _registry_state(registry)
    with pytest.raises(ConfigCompileError) as caught:
        registry.load_index_uri(
            "https://assets.invalid/index.yaml",
            sha256=_digest(payload),
            resolver=ForgedResolver(),  # type: ignore[arg-type]
            base_dir=tmp_path,
            provider="tests",
        )

    assert _codes(caught.value) == {"INVALID_RESOURCE_URI"}
    assert read_calls == 0
    assert _registry_state(registry) == before
    rendered = str(caught.value)
    assert all(
        secret not in rendered
        for secret in ("audit-user", "audit-password", "audit_token", "audit-secret", "audit-fragment")
    )


def test_registry_release_revalidates_resolver_provenance_before_read(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
) -> None:
    identity = "object://tests/forged-release"
    manifest_path = write_config_file(tmp_path / "release.yaml", _manifest(identity, "1.0.0"))
    payload = manifest_path.read_bytes()
    index_path = write_config_file(
        tmp_path / "index.yaml",
        {
            "schema": "fastsim-registry-index/1",
            "components": {
                identity: {
                    "stable": "1.0.0",
                    "releases": {
                        "1.0.0": {
                            "manifest": "https://assets.invalid/release.yaml",
                            "sha256": _digest(payload),
                        }
                    },
                }
            },
        },
    )
    read_calls = 0

    class ForgedResolver:
        def resolve(self, uri: str, **kwargs: Any) -> ResolvedResource:
            return ResolvedResource(
                requested_uri=uri,
                resolved_uri=(
                    "https://audit-user:audit-password@assets.invalid/release.yaml"
                    "?audit_token=audit-secret#audit-fragment"
                ),
                local_path=manifest_path,
                sha256=_digest(payload),
                cache_hit=True,
            )

    import fastsim.config.registry as registry_module

    real_read = registry_module._read_registry_text

    def observed_read(resource_path: Path, *, path: str) -> str:
        nonlocal read_calls
        read_calls += 1
        return real_read(resource_path, path=path)

    monkeypatch.setattr(registry_module, "_read_registry_text", observed_read)
    registry = ComponentRegistry()
    before = _registry_state(registry)
    with pytest.raises(ConfigCompileError) as caught:
        registry.load_index(index_path, resolver=ForgedResolver(), provider="tests")  # type: ignore[arg-type]

    assert _codes(caught.value) == {"INVALID_RESOURCE_URI"}
    assert read_calls == 0
    assert _registry_state(registry) == before
    rendered = str(caught.value)
    assert all(
        secret not in rendered
        for secret in ("audit-user", "audit-password", "audit_token", "audit-secret", "audit-fragment")
    )


@pytest.mark.parametrize("hostile_position", (0, 1, 4), ids=("first", "middle", "last"))
def test_registry_preflights_hostile_release_across_entire_multi_component_index(
    hostile_position: int,
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
) -> None:
    flattened: list[tuple[str, str, dict[str, str]]] = []
    for component_index in range(2):
        identity = f"object://tests/preflight-{component_index}"
        for release_index in range(2):
            version = f"1.{release_index}.0"
            path = write_config_file(
                tmp_path / f"manifest-{component_index}-{release_index}.yaml", _manifest(identity, version)
            )
            flattened.append((identity, version, _release_entry(path)))
    flattened.insert(
        hostile_position,
        (
            "object://tests/preflight-hostile",
            "1.0.0",
            {"manifest": "https://assets.invalid/a\\b.yaml", "sha256": "a" * 64},
        ),
    )
    components: dict[str, dict[str, Any]] = {}
    for identity, version, release in flattened:
        components.setdefault(identity, {"stable": version, "releases": {}})["releases"][version] = release
    index_path = write_config_file(
        tmp_path / f"index-{hostile_position}.yaml",
        {"schema": "fastsim-registry-index/1", "components": components},
    )
    resolver = ResourceResolver(trusted_roots=[tmp_path], cache_dir=tmp_path / "cache")
    calls = 0

    def forbidden(*args: Any, **kwargs: Any) -> ResolvedResource:
        nonlocal calls
        calls += 1
        raise AssertionError("release resolver crossed whole-index preflight")

    monkeypatch.setattr(resolver, "resolve", forbidden)
    registry = ComponentRegistry()
    _seed_registry(registry)
    before = _registry_state(registry)

    with pytest.raises(ConfigCompileError) as caught:
        registry.load_index(index_path, resolver=resolver, provider="tests")

    assert _codes(caught.value) == {"INVALID_RESOURCE_URI"}
    assert calls == 0
    assert _registry_state(registry) == before


def test_registry_preflights_joined_remote_manifest_uri_before_release_dispatch(tmp_path: Path) -> None:
    identity = "object://tests/joined-uri"
    index_path = write_config_file(
        tmp_path / "remote-index.yaml",
        {
            "schema": "fastsim-registry-index/1",
            "components": {
                identity: {
                    "stable": "1.0.0",
                    "releases": {
                        "1.0.0": {
                            "manifest": "folder with space/manifest.yaml",
                            "sha256": "a" * 64,
                        }
                    },
                }
            },
        },
    )
    index_payload = index_path.read_bytes()
    index_digest = _digest(index_payload)
    calls: list[str] = []

    class IndexOnlyResolver:
        def resolve(self, uri: str, **kwargs: Any) -> ResolvedResource:
            calls.append(uri)
            if len(calls) != 1:
                raise AssertionError("joined hostile release reached resolver")
            return ResolvedResource(uri, uri, index_path, index_digest, True)

    registry = ComponentRegistry()
    _seed_registry(registry)
    before = _registry_state(registry)
    with pytest.raises(ConfigCompileError) as caught:
        registry.load_index_uri(
            "https://assets.invalid/catalog/index.yaml",
            sha256=index_digest,
            resolver=IndexOnlyResolver(),  # type: ignore[arg-type]
            base_dir=tmp_path,
            provider="tests",
        )

    assert _codes(caught.value) == {"INVALID_RESOURCE_URI"}
    assert calls == ["https://assets.invalid/catalog/index.yaml"]
    assert _registry_state(registry) == before


@pytest.mark.parametrize(
    ("aliases", "expected_code"),
    (
        ([], "INVALID_REGISTRY_ALIASES"),
        ({"object://tests/a": 7}, "INVALID_COMPONENT_ALIAS"),
        (
            {
                "object://tests/a": "object://tests/b",
                "object://tests/b": "object://tests/a",
            },
            "COMPONENT_ALIAS_CYCLE",
        ),
    ),
)
def test_registry_alias_failures_precede_release_dispatch_and_preserve_state(
    aliases: Any,
    expected_code: str,
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
) -> None:
    identity = "object://tests/alias-preflight"
    manifest_path = write_config_file(tmp_path / "manifest.yaml", _manifest(identity, "1.0.0"))
    index_path = write_config_file(
        tmp_path / "index.yaml",
        {
            "schema": "fastsim-registry-index/1",
            "components": {
                identity: {
                    "stable": "1.0.0",
                    "releases": {"1.0.0": _release_entry(manifest_path)},
                }
            },
            "aliases": aliases,
        },
    )
    resolver = ResourceResolver(trusted_roots=[tmp_path], cache_dir=tmp_path / "cache")
    calls = 0

    def forbidden(*args: Any, **kwargs: Any) -> ResolvedResource:
        nonlocal calls
        calls += 1
        raise AssertionError("alias failure reached release resolver")

    monkeypatch.setattr(resolver, "resolve", forbidden)
    registry = ComponentRegistry()
    _seed_registry(registry)
    before = _registry_state(registry)
    with pytest.raises(ConfigCompileError) as caught:
        registry.load_index(index_path, resolver=resolver, provider="tests")

    assert expected_code in _codes(caught.value)
    assert calls == 0
    assert _registry_state(registry) == before


def test_registry_existing_alias_conflict_precedes_release_dispatch(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
) -> None:
    identity = "object://tests/alias-conflict-release"
    manifest_path = write_config_file(tmp_path / "manifest.yaml", _manifest(identity, "1.0.0"))
    index_path = write_config_file(
        tmp_path / "index.yaml",
        {
            "schema": "fastsim-registry-index/1",
            "components": {
                identity: {
                    "stable": "1.0.0",
                    "releases": {"1.0.0": _release_entry(manifest_path)},
                }
            },
            "aliases": {"object://tests/existing-alias": identity},
        },
    )
    resolver = ResourceResolver(trusted_roots=[tmp_path], cache_dir=tmp_path / "cache")
    calls = 0

    def forbidden(*args: Any, **kwargs: Any) -> ResolvedResource:
        nonlocal calls
        calls += 1
        raise AssertionError("alias conflict reached release resolver")

    monkeypatch.setattr(resolver, "resolve", forbidden)
    registry = ComponentRegistry()
    _seed_registry(registry)
    before = _registry_state(registry)
    with pytest.raises(ConfigCompileError) as caught:
        registry.load_index(index_path, resolver=resolver, provider="tests")

    assert _codes(caught.value) == {"AMBIGUOUS_COMPONENT_ALIAS"}
    assert calls == 0
    assert _registry_state(registry) == before


@pytest.mark.parametrize(
    ("stable", "expected_code"),
    ((7, "INVALID_STABLE_RELEASE"), ("2.0.0", "INVALID_STABLE_RELEASE")),
)
def test_registry_invalid_stable_is_rejected_before_release_dispatch(
    stable: Any,
    expected_code: str,
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
) -> None:
    identity = "object://tests/stable-preflight"
    manifest_path = write_config_file(tmp_path / "manifest.yaml", _manifest(identity, "1.0.0"))
    index_path = write_config_file(
        tmp_path / "index.yaml",
        {
            "schema": "fastsim-registry-index/1",
            "components": {
                identity: {
                    "stable": stable,
                    "releases": {"1.0.0": _release_entry(manifest_path)},
                }
            },
        },
    )
    resolver = ResourceResolver(trusted_roots=[tmp_path], cache_dir=tmp_path / "cache")
    calls = 0

    def forbidden(*args: Any, **kwargs: Any) -> ResolvedResource:
        nonlocal calls
        calls += 1
        raise AssertionError("invalid stable reached release resolver")

    monkeypatch.setattr(resolver, "resolve", forbidden)
    registry = ComponentRegistry()
    _seed_registry(registry)
    before = _registry_state(registry)
    with pytest.raises(ConfigCompileError) as caught:
        registry.load_index(index_path, resolver=resolver, provider="tests")

    assert _codes(caught.value) == {expected_code}
    assert calls == 0
    assert _registry_state(registry) == before


def _atomic_failure_case(
    kind: str,
    tmp_path: Path,
) -> tuple[Path, ResourceResolver, ComponentRegistry, str]:
    identity = "object://tests/atomic"
    first_path = write_config_file(tmp_path / "first.yaml", _manifest(identity, "1.0.0"))
    second_manifest = _manifest(identity, "1.1.0")
    expected_code = ""
    if kind == "invalid-utf8":
        second_path = tmp_path / "second.yaml"
        second_path.write_bytes(b"\xff\xfe")
        expected_code = "REGISTRY_RESOURCE_READ_FAILED"
    elif kind == "manifest-schema":
        second_manifest["schema"] = "fastsim-component/999"
        second_path = write_config_file(tmp_path / "second.yaml", second_manifest)
        expected_code = "UNSUPPORTED_COMPONENT_SCHEMA"
    elif kind == "identity":
        second_manifest["id"] = "object://tests/other"
        second_path = write_config_file(tmp_path / "second.yaml", second_manifest)
        expected_code = "REGISTRY_MANIFEST_MISMATCH"
    elif kind == "version":
        second_manifest["version"] = "9.9.9"
        second_path = write_config_file(tmp_path / "second.yaml", second_manifest)
        expected_code = "REGISTRY_MANIFEST_MISMATCH"
    else:
        second_path = write_config_file(tmp_path / "second.yaml", second_manifest)
        expected_code = "RESOURCE_NOT_FOUND" if kind == "resolver" else "RESOURCE_DIGEST_MISMATCH"
    second_release = _release_entry(second_path)
    if kind == "digest":
        second_release["sha256"] = "0" * 64
    index_path = write_config_file(
        tmp_path / "index.yaml",
        {
            "schema": "fastsim-registry-index/1",
            "components": {
                identity: {
                    "stable": "1.0.0",
                    "releases": {
                        "1.0.0": _release_entry(first_path),
                        "1.1.0": second_release,
                    },
                }
            },
            "aliases": {"object://tests/atomic-alias": identity},
        },
    )
    resolver = ResourceResolver(trusted_roots=[tmp_path], cache_dir=tmp_path / "cache")
    if kind == "resolver":
        real_resolve = resolver.resolve
        calls = 0

        def fail_second(uri: str, **kwargs: Any) -> ResolvedResource:
            nonlocal calls
            calls += 1
            if calls == 2:
                raise ConfigCompileError(
                    [Diagnostic(code="RESOURCE_NOT_FOUND", message="synthetic resolver failure", path="resource")]
                )
            return real_resolve(uri, **kwargs)

        resolver.resolve = fail_second  # type: ignore[method-assign]
    registry = ComponentRegistry()
    _seed_registry(registry)
    return index_path, resolver, registry, expected_code


@pytest.mark.parametrize(
    "kind",
    ("resolver", "digest", "invalid-utf8", "manifest-schema", "identity", "version"),
)
def test_registry_post_dispatch_failures_are_atomic(kind: str, tmp_path: Path) -> None:
    index_path, resolver, registry, expected_code = _atomic_failure_case(kind, tmp_path)
    before = _registry_state(registry)

    with pytest.raises(ConfigCompileError) as caught:
        registry.load_index(index_path, resolver=resolver, provider="new-provider")

    assert expected_code in _codes(caught.value)
    assert _registry_state(registry) == before
    assert registry.providers == ("existing-provider",)
    assert set(registry._releases) == {"object://tests/existing"}


def test_registry_stable_conflict_after_manifest_read_is_atomic(tmp_path: Path) -> None:
    identity = "object://tests/stable-conflict"
    registry = ComponentRegistry()
    registry.register(
        _manifest(identity, "1.0.0"),
        stable=True,
        source="existing.yaml",
        provider="existing-provider",
    )
    registry.register_alias("object://tests/stable-conflict-alias", identity)
    before = _registry_state(registry)
    manifest_path = write_config_file(tmp_path / "new.yaml", _manifest(identity, "2.0.0"))
    index_path = write_config_file(
        tmp_path / "index.yaml",
        {
            "schema": "fastsim-registry-index/1",
            "components": {
                identity: {
                    "stable": "2.0.0",
                    "releases": {"2.0.0": _release_entry(manifest_path)},
                }
            },
        },
    )

    with pytest.raises(ConfigCompileError) as caught:
        registry.load_index(
            index_path,
            resolver=ResourceResolver(trusted_roots=[tmp_path], cache_dir=tmp_path / "cache"),
            provider="new-provider",
        )

    assert _codes(caught.value) == {"AMBIGUOUS_STABLE_COMPONENT"}
    assert _registry_state(registry) == before


def test_registry_success_commits_releases_aliases_and_provider_once(tmp_path: Path) -> None:
    registry = ComponentRegistry()
    _seed_registry(registry)
    components: dict[str, Any] = {}
    for index in range(2):
        identity = f"object://tests/success-{index}"
        manifest_path = write_config_file(tmp_path / f"success-{index}.yaml", _manifest(identity, "1.0.0"))
        components[identity] = {
            "stable": "1.0.0",
            "releases": {"1.0.0": _release_entry(manifest_path)},
        }
    index_path = write_config_file(
        tmp_path / "index.yaml",
        {
            "schema": "fastsim-registry-index/1",
            "components": components,
            "aliases": {"object://tests/success": "object://tests/success-0"},
        },
    )

    registry.load_index(
        index_path,
        resolver=ResourceResolver(trusted_roots=[tmp_path], cache_dir=tmp_path / "cache"),
        provider="new-provider",
    )

    assert registry.providers == ("existing-provider", "new-provider")
    assert registry.resolve("object://tests/success", "pybullet").manifest.identity == "object://tests/success-0"
    assert str(registry.resolve("object://tests/success-1", "pybullet").manifest.version) == "1.0.0"


_FORGED_URI_VALUES = (
    "https://audit-user:audit-password@assets.invalid/index.yaml",
    "https://assets.invalid/index.yaml?audit_token=audit-secret",
    "https://assets.invalid/index.yaml#audit-fragment",
    "https://assets.invalid/a\\b.yaml",
    "//assets.invalid/index.yaml",
    "https://assets.invalid/索引.yaml",
    "https://assets.invalid/index file.yaml",
)


def _call_registry_surface(
    surface: str,
    tmp_path: Path,
    make_result: Callable[[str, Path, str], Any],
) -> None:
    if surface == "index":
        payload_path = write_config_file(
            tmp_path / "payload-index.yaml",
            {"schema": "fastsim-registry-index/1", "components": {}},
        )
        payload_digest = _digest(payload_path.read_bytes())

        class IndexResolver:
            def resolve(self, uri: str, **kwargs: Any) -> Any:
                return make_result(uri, payload_path, payload_digest)

        ComponentRegistry().load_index_uri(
            "https://assets.invalid/index.yaml",
            sha256=payload_digest,
            resolver=IndexResolver(),  # type: ignore[arg-type]
            base_dir=tmp_path,
            provider="tests",
        )
        return

    identity = "object://tests/release-surface"
    payload_path = write_config_file(tmp_path / "payload-release.yaml", _manifest(identity, "1.0.0"))
    payload_digest = _digest(payload_path.read_bytes())
    index_path = write_config_file(
        tmp_path / "index.yaml",
        {
            "schema": "fastsim-registry-index/1",
            "components": {
                identity: {
                    "stable": "1.0.0",
                    "releases": {
                        "1.0.0": {
                            "manifest": "https://assets.invalid/release.yaml",
                            "sha256": payload_digest,
                        }
                    },
                }
            },
        },
    )

    class ReleaseResolver:
        def resolve(self, uri: str, **kwargs: Any) -> Any:
            return make_result(uri, payload_path, payload_digest)

    ComponentRegistry().load_index(index_path, resolver=ReleaseResolver(), provider="tests")  # type: ignore[arg-type]


@pytest.mark.parametrize("surface", ("index", "release"))
@pytest.mark.parametrize("field", ("requested_uri", "resolved_uri"))
@pytest.mark.parametrize("forged_uri", _FORGED_URI_VALUES)
def test_registry_rejects_forged_uri_matrix_before_hash_or_read(
    surface: str,
    field: str,
    forged_uri: str,
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
) -> None:
    io_calls: list[str] = []

    def make_result(uri: str, payload_path: Path, payload_digest: str) -> ResolvedResource:
        fields = {"requested_uri": uri, "resolved_uri": uri}
        fields[field] = forged_uri
        return ResolvedResource(
            requested_uri=fields["requested_uri"],
            resolved_uri=fields["resolved_uri"],
            local_path=payload_path,
            sha256=payload_digest,
            cache_hit=True,
        )

    def forbidden(*args: Any, **kwargs: Any) -> Any:
        io_calls.append("io")
        raise AssertionError("forged provenance reached resource I/O")

    monkeypatch.setattr("fastsim.config.registry.file_sha256", forbidden)
    monkeypatch.setattr("fastsim.config.registry._read_registry_text", forbidden)
    with pytest.raises(ConfigCompileError) as caught:
        _call_registry_surface(surface, tmp_path, make_result)

    assert _codes(caught.value) == {"INVALID_RESOURCE_URI"}
    assert io_calls == []
    rendered = str(caught.value)
    assert all(
        secret not in rendered
        for secret in ("audit-user", "audit-password", "audit_token", "audit-secret", "audit-fragment")
    )


@pytest.mark.parametrize("surface", ("index", "release"))
@pytest.mark.parametrize(
    "defect", ("uppercase-digest", "wrong-digest", "relative-path", "bad-cache-hit", "str-subclass")
)
def test_registry_rejects_forged_static_field_shapes_before_hash_or_read(
    surface: str,
    defect: str,
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
) -> None:
    io_calls: list[str] = []
    hook_calls: list[str] = []

    class TrapString(str):
        def __str__(self) -> str:
            hook_calls.append("str")
            raise AssertionError("string hook was invoked")

    def make_result(uri: str, payload_path: Path, payload_digest: str) -> ResolvedResource:
        sha256: Any = payload_digest
        local_path: Any = payload_path
        cache_hit: Any = True
        requested_uri: Any = uri
        if defect == "uppercase-digest":
            sha256 = payload_digest.upper()
        elif defect == "wrong-digest":
            sha256 = "0" * 64
        elif defect == "relative-path":
            local_path = Path("relative-index.yaml")
        elif defect == "bad-cache-hit":
            cache_hit = 1
        else:
            requested_uri = TrapString(uri)
        return ResolvedResource(requested_uri, uri, local_path, sha256, cache_hit)

    def forbidden(*args: Any, **kwargs: Any) -> Any:
        io_calls.append("io")
        raise AssertionError("invalid static field reached resource I/O")

    monkeypatch.setattr("fastsim.config.registry.file_sha256", forbidden)
    monkeypatch.setattr("fastsim.config.registry._read_registry_text", forbidden)
    with pytest.raises(ConfigCompileError) as caught:
        _call_registry_surface(surface, tmp_path, make_result)

    if "digest" in defect:
        expected = "INVALID_RESOURCE_DIGEST"
    elif defect == "relative-path":
        expected = "INVALID_RESOURCE_URI"
    else:
        expected = "INVALID_RESOLVED_RESOURCE"
    assert _codes(caught.value) == {expected}
    assert io_calls == []
    assert hook_calls == []


@pytest.mark.parametrize("surface", ("index", "release"))
def test_registry_rejects_forged_encoded_backslash_requested_identity_before_io(
    surface: str,
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
) -> None:
    io_calls: list[str] = []

    def make_result(uri: str, payload_path: Path, payload_digest: str) -> ResolvedResource:
        return ResolvedResource(
            "https://assets.invalid/a%5Cb.yaml",
            uri,
            payload_path,
            payload_digest,
            True,
        )

    def forbidden(*args: Any, **kwargs: Any) -> Any:
        io_calls.append("io")
        raise AssertionError("mismatched encoded requested identity reached I/O")

    monkeypatch.setattr("fastsim.config.registry.file_sha256", forbidden)
    monkeypatch.setattr("fastsim.config.registry._read_registry_text", forbidden)
    with pytest.raises(ConfigCompileError) as caught:
        _call_registry_surface(surface, tmp_path, make_result)

    assert _codes(caught.value) == {"INVALID_RESOURCE_URI"}
    assert io_calls == []


@pytest.mark.parametrize("surface", ("index", "release"))
@pytest.mark.parametrize("defect", ("subclass", "missing-slots", "path-subclass", "foreign-object"))
def test_registry_static_snapshot_rejects_subclasses_and_hooks_without_invocation(
    surface: str,
    defect: str,
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
) -> None:
    io_calls: list[str] = []
    hook_calls: list[str] = []

    class TrapResolvedResource(ResolvedResource):
        def __getattribute__(self, name: str) -> Any:
            hook_calls.append(name)
            raise AssertionError("ResolvedResource subclass hook was invoked")

    class TrapPath(type(Path())):
        def is_absolute(self) -> bool:
            hook_calls.append("is_absolute")
            raise AssertionError("Path subclass hook was invoked")

        def as_uri(self) -> str:
            hook_calls.append("as_uri")
            raise AssertionError("Path subclass hook was invoked")

    class ForeignResult:
        def __getattribute__(self, name: str) -> Any:
            hook_calls.append(name)
            raise AssertionError("foreign object hook was invoked")

    def make_result(uri: str, payload_path: Path, payload_digest: str) -> Any:
        if defect == "missing-slots":
            return object.__new__(ResolvedResource)
        if defect == "path-subclass":
            return ResolvedResource(uri, uri, TrapPath(payload_path), payload_digest, True)
        if defect == "foreign-object":
            return ForeignResult()
        candidate = object.__new__(TrapResolvedResource)
        for field, value in zip(
            ("requested_uri", "resolved_uri", "local_path", "sha256", "cache_hit"),
            (uri, uri, payload_path, payload_digest, True),
            strict=True,
        ):
            ResolvedResource.__dict__[field].__set__(candidate, value)
        return candidate

    def forbidden(*args: Any, **kwargs: Any) -> Any:
        io_calls.append("io")
        raise AssertionError("hostile result reached resource I/O")

    monkeypatch.setattr("fastsim.config.registry.file_sha256", forbidden)
    monkeypatch.setattr("fastsim.config.registry._read_registry_text", forbidden)
    with pytest.raises(ConfigCompileError) as caught:
        _call_registry_surface(surface, tmp_path, make_result)

    assert _codes(caught.value) == {"INVALID_RESOLVED_RESOURCE"}
    assert io_calls == []
    assert hook_calls == []


@pytest.mark.parametrize("surface", ("index", "release"))
def test_registry_rehashes_resolved_bytes_before_parsing_and_rolls_back(
    surface: str,
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
) -> None:
    read_calls = 0

    def make_result(uri: str, payload_path: Path, payload_digest: str) -> ResolvedResource:
        payload_path.write_bytes(payload_path.read_bytes() + b"\nchanged-after-resolve")
        return ResolvedResource(uri, uri, payload_path, payload_digest, True)

    import fastsim.config.registry as registry_module

    real_read = registry_module._read_registry_text

    def observed_read(resource_path: Path, *, path: str) -> str:
        nonlocal read_calls
        read_calls += 1
        return real_read(resource_path, path=path)

    monkeypatch.setattr(registry_module, "_read_registry_text", observed_read)
    with pytest.raises(ConfigCompileError) as caught:
        _call_registry_surface(surface, tmp_path, make_result)

    assert _codes(caught.value) == {"RESOURCE_DIGEST_MISMATCH"}
    assert read_calls == 0


@pytest.mark.parametrize("cache_hit", (False, True), ids=("miss", "hit"))
def test_registry_accepts_canonical_https_result_on_cache_hit_and_miss(
    cache_hit: bool,
    tmp_path: Path,
) -> None:
    def make_result(uri: str, payload_path: Path, payload_digest: str) -> ResolvedResource:
        return ResolvedResource(uri, uri, payload_path, payload_digest, cache_hit)

    _call_registry_surface("index", tmp_path, make_result)


def test_registry_accepts_unicode_and_space_local_manifest_path(tmp_path: Path) -> None:
    identity = "object://tests/unicode-local"
    manifest_path = write_config_file(tmp_path / "组件 目录" / "物体 清单.yaml", _manifest(identity, "1.0.0"))
    index_path = write_config_file(
        tmp_path / "索引 文件.yaml",
        {
            "schema": "fastsim-registry-index/1",
            "components": {
                identity: {
                    "stable": "1.0.0",
                    "releases": {
                        "1.0.0": {
                            "manifest": str(manifest_path.relative_to(tmp_path)),
                            "sha256": _digest(manifest_path.read_bytes()),
                        }
                    },
                }
            },
        },
    )
    registry = ComponentRegistry()
    registry.load_index(
        index_path,
        resolver=ResourceResolver(trusted_roots=[tmp_path], cache_dir=tmp_path / "缓存"),
        provider="tests",
    )

    selection = registry.resolve(identity, "pybullet")
    assert selection.resource_source == str(manifest_path.relative_to(tmp_path))
