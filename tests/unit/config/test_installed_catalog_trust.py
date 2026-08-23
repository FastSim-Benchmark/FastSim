from __future__ import annotations

import base64
import copy
import hashlib
from dataclasses import dataclass
from importlib import metadata
from pathlib import Path

import pytest
import yaml

from fastsim.assets import ResourceResolver
from fastsim.config import ComponentRegistry, ConfigCompiler, load_project
from fastsim.diagnostics import ConfigCompileError


@dataclass(frozen=True, slots=True)
class _InstalledCatalog:
    distribution: metadata.Distribution
    entry_point: metadata.EntryPoint
    index_path: Path
    manifest_path: Path
    resource_path: Path
    identity: str


@dataclass(frozen=True, slots=True)
class _RedirectedEntryPoint:
    name: str
    dist: metadata.Distribution
    index_path: Path

    def load(self):
        return lambda: self.index_path


def _codes(error: ConfigCompileError) -> set[str]:
    return {item.code for item in error.diagnostics}


def _record_digest(payload: bytes) -> str:
    return base64.urlsafe_b64encode(hashlib.sha256(payload).digest()).rstrip(b"=").decode("ascii")


def _write_installed_catalog(
    site_packages: Path,
    *,
    distribution_name: str,
    import_name: str,
    identity: str,
    manifest_uri: str = "component.yaml",
    resource_uri: str = "asset.bin",
    record_resource: bool = True,
    plugin_semantics: dict | None = None,
    defaults: dict | None = None,
    config_schema: dict | None = None,
    kind: str = "plugin",
) -> _InstalledCatalog:
    package = site_packages / import_name
    catalog = package / "catalog"
    catalog.mkdir(parents=True)
    module_path = package / "__init__.py"
    module_path.write_text(
        "from pathlib import Path\n\n"
        "def component_index():\n"
        "    return Path(__file__).parent / 'catalog' / 'index.yaml'\n",
        encoding="utf-8",
    )

    resource_payload = f"asset:{distribution_name}".encode()
    resource_path = catalog / "asset.bin"
    resource_path.write_bytes(resource_payload)
    entry_point_name = f"tests.{import_name}"
    runtime = {
        "api_version": "fastsim-plugin-runtime/1",
        "distribution": distribution_name,
        "distribution_version": "1.0.0",
        "entry_point": entry_point_name,
        "value": f"{import_name}:create_factory",
    }
    supplied_plugin_semantics = plugin_semantics or {}
    optional_services = ["artifact.read"] if "artifacts" in supplied_plugin_semantics else []
    selected_plugin_semantics = {
        "bindings": {
            "allowed_entity_kinds": ["articulation", "robot"],
            "implicit": "scenario_aliases",
            "mode": "dynamic",
        },
        "role": "data_consumer",
        "services": {"optional": optional_services, "required": []},
        **supplied_plugin_semantics,
        "runtime": runtime,
    }
    semantics = {"plugin": selected_plugin_semantics} if kind == "plugin" else {}
    variants = (
        {
            "*": {
                "resources": {
                    "fixture": {
                        "format": "binary",
                        "role": "test",
                        "sha256": hashlib.sha256(resource_payload).hexdigest(),
                        "uri": resource_uri,
                    }
                }
            }
        }
        if kind == "plugin"
        else {"*": {}}
    )
    manifest = {
        "schema": "fastsim-component/2" if kind == "plugin" else "fastsim-component/1",
        "id": identity,
        "version": "1.0.0",
        "kind": kind,
        "defaults": defaults or {},
        "semantics": semantics,
        "config_schema": config_schema or {},
        "variants": variants,
    }
    manifest_path = catalog / "component.yaml"
    manifest_payload = yaml.safe_dump(manifest, sort_keys=True).encode()
    manifest_path.write_bytes(manifest_payload)
    index = {
        "schema": "fastsim-registry-index/1",
        "components": {
            identity: {
                "stable": "1.0.0",
                "releases": {
                    "1.0.0": {
                        "manifest": manifest_uri,
                        "sha256": hashlib.sha256(manifest_payload).hexdigest(),
                    }
                },
            }
        },
    }
    index_path = catalog / "index.yaml"
    index_path.write_text(yaml.safe_dump(index, sort_keys=True), encoding="utf-8")

    dist_info = site_packages / f"{distribution_name.replace('-', '_')}-1.0.0.dist-info"
    dist_info.mkdir()
    metadata_path = dist_info / "METADATA"
    metadata_path.write_text(
        f"Metadata-Version: 2.1\nName: {distribution_name}\nVersion: 1.0.0\n",
        encoding="utf-8",
    )
    entry_points_path = dist_info / "entry_points.txt"
    entry_points_path.write_text(
        f"[fastsim.components]\n{entry_point_name} = {import_name}:component_index\n",
        encoding="utf-8",
    )
    wheel_path = dist_info / "WHEEL"
    wheel_path.write_text("Wheel-Version: 1.0\nGenerator: tests\nRoot-Is-Purelib: true\nTag: py3-none-any\n")
    record_path = dist_info / "RECORD"
    recorded = [module_path, index_path, manifest_path, metadata_path, entry_points_path, wheel_path]
    if record_resource:
        recorded.append(resource_path)
    lines = []
    for path in recorded:
        payload = path.read_bytes()
        relative = path.relative_to(site_packages).as_posix()
        lines.append(f"{relative},sha256={_record_digest(payload)},{len(payload)}")
    lines.append(f"{record_path.relative_to(site_packages).as_posix()},,")
    record_path.write_text("\n".join(lines) + "\n", encoding="utf-8")

    metadata.MetadataPathFinder.invalidate_caches()
    distribution = next(
        item
        for item in metadata.distributions(path=[str(site_packages)])
        if item.metadata.get("Name") == distribution_name
    )
    entry_point = next(item for item in distribution.entry_points if item.group == "fastsim.components")
    return _InstalledCatalog(distribution, entry_point, index_path, manifest_path, resource_path, identity)


def _patch_entry_points(monkeypatch: pytest.MonkeyPatch, *entry_points: object) -> None:
    monkeypatch.setattr(
        "fastsim.config.registry.metadata.entry_points",
        lambda *, group: list(entry_points) if group == "fastsim.components" else [],
    )


def _project_resolver(project_root: Path) -> ResourceResolver:
    project_root.mkdir(exist_ok=True)
    return ResourceResolver(trusted_roots=[project_root], cache_dir=project_root / ".cache")


def _compile_plugin(registry: ComponentRegistry, resolver: ResourceResolver, identity: str):
    return ConfigCompiler(registry, resolver).compile_mapping(
        {
            "schema": "fastsim/2",
            "name": "installed-catalog",
            "backend": "pybullet",
            "scenario": {"scene": {}},
            "plugins": {"installed": {"use": identity}},
        }
    )


def test_load_project_uses_real_distribution_scope_without_trusting_site_packages(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    site_packages = tmp_path / "site-packages"
    catalog = _write_installed_catalog(
        site_packages,
        distribution_name="fastsim-installed-valid",
        import_name="fastsim_installed_valid",
        identity="plugin://tests/installed-valid",
    )
    monkeypatch.syspath_prepend(str(site_packages))
    _patch_entry_points(monkeypatch, catalog.entry_point)
    project_root = tmp_path / "project"
    project_dir = project_root / ".fastsim"
    project_dir.mkdir(parents=True)
    (project_dir / "project.yaml").write_text("schema: fastsim-project/1\n", encoding="utf-8")

    context = load_project(project_root)
    selection = context.registry.resolve(catalog.identity, "pybullet")
    assert selection.manifest.provider == "package:fastsim-installed-valid"
    assert context.registry.providers == ("package:fastsim-installed-valid",)
    with pytest.raises(ConfigCompileError) as caught:
        context.resolver.resolve(str(catalog.index_path), base_dir=project_root)
    assert _codes(caught.value) == {"RESOURCE_OUTSIDE_TRUSTED_ROOT"}

    compiled = _compile_plugin(context.registry, context.resolver, catalog.identity)
    component = next(item for item in compiled.execution_plan.components if item.identity == catalog.identity)
    assert component.resources[0].local_path == str(catalog.resource_path)


@pytest.mark.parametrize(
    ("record_resource", "expected_code"),
    [(True, None), (False, "PACKAGE_RESOURCE_UNTRACKED")],
)
def test_installed_scenario_relative_inline_asset_uses_distribution_record_scope(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    record_resource: bool,
    expected_code: str | None,
) -> None:
    site_packages = tmp_path / "site-packages"
    identity = f"scenario://tests/installed-asset-{'tracked' if record_resource else 'untracked'}"
    catalog = _write_installed_catalog(
        site_packages,
        distribution_name=f"fastsim-installed-scenario-{'tracked' if record_resource else 'untracked'}",
        import_name=f"fastsim_installed_scenario_{'tracked' if record_resource else 'untracked'}",
        identity=identity,
        kind="scenario",
        defaults={
            "scene": {
                "objects": {
                    "fixture": {"asset": {"uri": "asset.bin", "format": "binary"}},
                }
            }
        },
        record_resource=record_resource,
    )
    monkeypatch.syspath_prepend(str(site_packages))
    _patch_entry_points(monkeypatch, catalog.entry_point)
    project_root = tmp_path / "project"
    resolver = _project_resolver(project_root)
    registry = ComponentRegistry()
    registry.load_installed_packages(resolver=resolver)
    with pytest.raises(ConfigCompileError) as global_failure:
        resolver.resolve("asset.bin", base_dir=catalog.manifest_path.parent)
    assert _codes(global_failure.value) == {"RESOURCE_OUTSIDE_TRUSTED_ROOT"}

    run = {
        "schema": "fastsim/2",
        "name": "installed-scenario-asset",
        "backend": "pybullet",
        "scenario": {"use": identity},
    }
    if expected_code is not None:
        with pytest.raises(ConfigCompileError) as caught:
            ConfigCompiler(registry, resolver).compile_mapping(run)
        assert expected_code in _codes(caught.value)
        return

    compiler = ConfigCompiler(registry, resolver)
    compiled = compiler.compile_mapping(run)
    inline = next(item for item in compiled.execution_plan.components if item.identity.startswith("inline://object/"))
    assert inline.resources[0].local_path == str(catalog.resource_path)
    materialized = compiler.materialize_mapping(run)
    rebuilt = ConfigCompiler(registry, resolver).compile_mapping(materialized)
    assert rebuilt.execution_plan.scenario.digest == compiled.execution_plan.scenario.digest


def test_materialized_installed_asset_claim_rejects_untracked_neighbor_and_record_tamper(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    site_packages = tmp_path / "site-packages"
    identity = "scenario://tests/materialize-claims"
    catalog = _write_installed_catalog(
        site_packages,
        distribution_name="fastsim-installed-materialize-claims",
        import_name="fastsim_installed_materialize_claims",
        identity=identity,
        kind="scenario",
        defaults={
            "scene": {
                "objects": {
                    "fixture": {"asset": {"uri": "asset.bin", "format": "binary"}},
                }
            }
        },
    )
    monkeypatch.syspath_prepend(str(site_packages))
    _patch_entry_points(monkeypatch, catalog.entry_point)
    resolver = _project_resolver(tmp_path / "project")
    registry = ComponentRegistry()
    registry.load_installed_packages(resolver=resolver)
    compiler = ConfigCompiler(registry, resolver)
    run = {
        "schema": "fastsim/2",
        "name": "installed-materialize-claims",
        "backend": "pybullet",
        "scenario": {"use": identity},
    }
    materialized = compiler.materialize_mapping(run)

    neighbor = catalog.resource_path.with_name("untracked.bin")
    neighbor.write_bytes(catalog.resource_path.read_bytes())
    untracked = copy.deepcopy(materialized)
    untracked_resource = untracked["scenario"]["scene"]["objects"]["fixture"]["asset"]["resources"]["model"]
    untracked_resource["uri"] = neighbor.as_uri()
    with pytest.raises(ConfigCompileError) as caught:
        ConfigCompiler(registry, resolver).compile_mapping(untracked)
    assert "RESOURCE_OUTSIDE_TRUSTED_ROOT" in _codes(caught.value)

    catalog.resource_path.write_bytes(b"tampered-after-install")
    with pytest.raises(ConfigCompileError) as caught:
        ConfigCompiler(registry, resolver).compile_mapping(materialized)
    assert "PACKAGE_RESOURCE_RECORD_MISMATCH" in _codes(caught.value)


def test_installed_manifest_config_selectors_and_artifacts_compile_without_importing_runtime(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    site_packages = tmp_path / "site-packages"
    catalog = _write_installed_catalog(
        site_packages,
        distribution_name="fastsim-installed-selectors",
        import_name="fastsim_installed_selectors",
        identity="plugin://tests/installed-selectors",
        plugin_semantics={
            "artifacts": {
                "model": {
                    "format": "onnx",
                    "required": True,
                    "sha256": "artifact.sha256",
                    "uri": "artifact.uri",
                }
            },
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
                },
                "inputs": {
                    "type": "object",
                    "additionalProperties": {
                        "type": "object",
                        "properties": {"channel": {"type": "string"}},
                        "required": ["channel"],
                        "additionalProperties": False,
                    },
                },
            },
            "required": ["artifact", "inputs"],
            "additionalProperties": False,
        },
    )
    monkeypatch.syspath_prepend(str(site_packages))
    _patch_entry_points(monkeypatch, catalog.entry_point)
    project_root = tmp_path / "project"
    project_dir = project_root / ".fastsim"
    project_dir.mkdir(parents=True)
    (project_dir / "project.yaml").write_text("schema: fastsim-project/1\n", encoding="utf-8")
    artifact = project_root / "policy.onnx"
    artifact.write_bytes(b"installed-selector-policy")
    digest = hashlib.sha256(artifact.read_bytes()).hexdigest()

    context = load_project(project_root)
    compiled = ConfigCompiler(context.registry, context.resolver).compile_mapping(
        {
            "schema": "fastsim/2",
            "name": "installed-selectors",
            "backend": "pybullet",
            "scenario": {"scene": {}},
            "plugins": {
                "policy": {
                    "use": catalog.identity,
                    "config": {
                        "artifact": {"uri": str(artifact), "sha256": digest},
                        "inputs": {"joints": {"channel": "robot.joint_position"}},
                    },
                }
            },
        }
    )
    plugin = compiled.execution_plan.plugins["policy"]
    assert plugin["access"]["observe"] == ()
    assert plugin["access"]["services"] == ("artifact.read",)
    assert plugin["requirements"]["artifacts"]["model"]["local_path"] == str(artifact)
    assert plugin["requirements"]["artifacts"]["model"]["sha256"] == digest


def test_installed_manifest_artifact_defaults_are_absent_from_component_projection(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    project_root = tmp_path / "project"
    project_root.mkdir()
    artifact = project_root / "installed-default.onnx"
    artifact.write_bytes(b"installed-default-artifact")
    digest = hashlib.sha256(artifact.read_bytes()).hexdigest()
    canonical_uri = artifact.as_uri()
    site_packages = tmp_path / "site-packages"
    catalog = _write_installed_catalog(
        site_packages,
        distribution_name="fastsim-installed-default-artifact",
        import_name="fastsim_installed_default_artifact",
        identity="plugin://tests/installed-default-artifact",
        plugin_semantics={
            "artifacts": {
                "model": {
                    "format": "onnx",
                    "required": True,
                    "sha256": "artifact.sha256",
                    "uri": "artifact.uri",
                }
            }
        },
        defaults={"artifact": {"sha256": digest, "uri": canonical_uri}},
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
    monkeypatch.syspath_prepend(str(site_packages))
    _patch_entry_points(monkeypatch, catalog.entry_point)
    project_dir = project_root / ".fastsim"
    project_dir.mkdir()
    (project_dir / "project.yaml").write_text("schema: fastsim-project/1\n", encoding="utf-8")

    context = load_project(project_root)
    compiled = _compile_plugin(context.registry, context.resolver, catalog.identity)
    component = next(
        item
        for item in compiled.execution_plan.to_dict(portable=True)["components"]
        if item["identity"] == catalog.identity
    )
    serialized_component = yaml.safe_dump(component, sort_keys=True)
    serialized_lock = yaml.safe_dump(compiled.lock_dict(), sort_keys=True)

    assert "artifact" not in component["defaults"]
    assert artifact.as_posix() not in serialized_component
    assert canonical_uri not in serialized_component
    assert canonical_uri in serialized_lock


def test_entry_point_cannot_redirect_to_another_distribution_or_system_path(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    site_packages = tmp_path / "site-packages"
    owner = _write_installed_catalog(
        site_packages,
        distribution_name="fastsim-owner",
        import_name="fastsim_owner",
        identity="plugin://tests/owner",
    )
    foreign = _write_installed_catalog(
        site_packages,
        distribution_name="fastsim-foreign",
        import_name="fastsim_foreign",
        identity="plugin://tests/foreign",
    )
    registry = ComponentRegistry()
    resolver = _project_resolver(tmp_path / "project")

    _patch_entry_points(
        monkeypatch,
        _RedirectedEntryPoint(owner.entry_point.name, owner.distribution, foreign.index_path),
    )
    with pytest.raises(ConfigCompileError) as caught:
        registry.load_installed_packages(resolver=resolver)
    assert _codes(caught.value) == {"PACKAGE_RESOURCE_UNTRACKED"}

    arbitrary = tmp_path / "arbitrary-index.yaml"
    arbitrary.write_text("schema: fastsim-registry-index/1\ncomponents: {}\n", encoding="utf-8")
    _patch_entry_points(
        monkeypatch,
        _RedirectedEntryPoint(owner.entry_point.name, owner.distribution, arbitrary),
    )
    with pytest.raises(ConfigCompileError) as caught:
        ComponentRegistry().load_installed_packages(resolver=resolver)
    assert _codes(caught.value) == {"PACKAGE_RESOURCE_OUTSIDE_DISTRIBUTION"}


def test_installed_index_cannot_reference_manifest_outside_distribution(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    outside_manifest = tmp_path / "outside-component.yaml"
    outside_manifest.write_text("not: trusted\n", encoding="utf-8")
    catalog = _write_installed_catalog(
        tmp_path / "site-packages",
        distribution_name="fastsim-manifest-escape",
        import_name="fastsim_manifest_escape",
        identity="plugin://tests/manifest-escape",
        manifest_uri=str(outside_manifest),
    )
    monkeypatch.syspath_prepend(str(tmp_path / "site-packages"))
    _patch_entry_points(monkeypatch, catalog.entry_point)
    with pytest.raises(ConfigCompileError) as caught:
        ComponentRegistry().load_installed_packages(resolver=_project_resolver(tmp_path / "project"))
    assert _codes(caught.value) == {"PACKAGE_RESOURCE_OUTSIDE_DISTRIBUTION"}


@pytest.mark.parametrize("escape_kind", ["untracked", "symlink"])
def test_installed_manifest_local_resources_remain_inside_recorded_distribution_files(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    escape_kind: str,
) -> None:
    site_packages = tmp_path / "site-packages"
    catalog = _write_installed_catalog(
        site_packages,
        distribution_name=f"fastsim-resource-{escape_kind}",
        import_name=f"fastsim_resource_{escape_kind}",
        identity=f"plugin://tests/resource-{escape_kind}",
        record_resource=escape_kind != "untracked",
    )
    expected_code = "PACKAGE_RESOURCE_UNTRACKED"
    if escape_kind == "symlink":
        outside = tmp_path / "outside-asset.bin"
        outside.write_bytes(catalog.resource_path.read_bytes())
        catalog.resource_path.unlink()
        catalog.resource_path.symlink_to(outside)
        expected_code = "PACKAGE_RESOURCE_OUTSIDE_DISTRIBUTION"
    monkeypatch.syspath_prepend(str(site_packages))
    _patch_entry_points(monkeypatch, catalog.entry_point)
    resolver = _project_resolver(tmp_path / "project")
    registry = ComponentRegistry()
    registry.load_installed_packages(resolver=resolver)

    with pytest.raises(ConfigCompileError) as caught:
        _compile_plugin(registry, resolver, catalog.identity)
    assert expected_code in _codes(caught.value)


def test_installed_catalog_files_must_match_record_hash(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    site_packages = tmp_path / "site-packages"
    catalog = _write_installed_catalog(
        site_packages,
        distribution_name="fastsim-tampered-index",
        import_name="fastsim_tampered_index",
        identity="plugin://tests/tampered-index",
    )
    catalog.index_path.write_text("schema: fastsim-registry-index/1\ncomponents: {}\n", encoding="utf-8")
    monkeypatch.syspath_prepend(str(site_packages))
    _patch_entry_points(monkeypatch, catalog.entry_point)

    with pytest.raises(ConfigCompileError) as caught:
        ComponentRegistry().load_installed_packages(resolver=_project_resolver(tmp_path / "project"))
    assert _codes(caught.value) == {"PACKAGE_RESOURCE_RECORD_MISMATCH"}


def test_installed_manifest_remote_resource_keeps_project_https_cache_and_offline_policy(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    payload = b"cached-remote-asset"
    digest = hashlib.sha256(payload).hexdigest()
    site_packages = tmp_path / "site-packages"
    catalog = _write_installed_catalog(
        site_packages,
        distribution_name="fastsim-remote-resource",
        import_name="fastsim_remote_resource",
        identity="plugin://tests/remote-resource",
        resource_uri="https://assets.example.test/model.bin",
        record_resource=False,
    )
    manifest = yaml.safe_load(catalog.manifest_path.read_text(encoding="utf-8"))
    manifest["variants"]["*"]["resources"]["fixture"]["sha256"] = digest
    manifest_payload = yaml.safe_dump(manifest, sort_keys=True).encode()
    catalog.manifest_path.write_bytes(manifest_payload)
    index = yaml.safe_load(catalog.index_path.read_text(encoding="utf-8"))
    index["components"][catalog.identity]["releases"]["1.0.0"]["sha256"] = hashlib.sha256(manifest_payload).hexdigest()
    catalog.index_path.write_text(yaml.safe_dump(index, sort_keys=True), encoding="utf-8")
    _rewrite_record_hashes(catalog.distribution, site_packages)

    monkeypatch.syspath_prepend(str(site_packages))
    distribution = next(metadata.distributions(path=[str(site_packages)]))
    entry_point = next(item for item in distribution.entry_points if item.group == "fastsim.components")
    _patch_entry_points(monkeypatch, entry_point)
    project_root = tmp_path / "project"
    cache_file = project_root / ".fastsim" / "cache" / "sha256" / digest[:2] / digest
    cache_file.parent.mkdir(parents=True)
    cache_file.write_bytes(payload)
    (project_root / ".fastsim" / "project.yaml").write_text(
        "schema: fastsim-project/1\noffline: true\n",
        encoding="utf-8",
    )
    context = load_project(project_root)

    compiled = _compile_plugin(context.registry, context.resolver, catalog.identity)
    component = next(item for item in compiled.execution_plan.components if item.identity == catalog.identity)
    assert component.resources[0].local_path == str(cache_file)
    assert component.resources[0].cache_hit is True


def _rewrite_record_hashes(distribution: metadata.Distribution, site_packages: Path) -> None:
    record_path = next(
        Path(distribution.locate_file(item))
        for item in distribution.files or ()
        if str(item).endswith(".dist-info/RECORD")
    )
    files = [
        Path(distribution.locate_file(item))
        for item in distribution.files or ()
        if not str(item).endswith(".dist-info/RECORD") and Path(distribution.locate_file(item)).is_file()
    ]
    lines = []
    for path in files:
        payload = path.read_bytes()
        lines.append(f"{path.relative_to(site_packages).as_posix()},sha256={_record_digest(payload)},{len(payload)}")
    lines.append(f"{record_path.relative_to(site_packages).as_posix()},,")
    record_path.write_text("\n".join(lines) + "\n", encoding="utf-8")


def test_duplicate_content_conflict_and_package_provenance_are_preserved(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    site_packages = tmp_path / "site-packages"
    catalog = _write_installed_catalog(
        site_packages,
        distribution_name="fastsim-provenance",
        import_name="fastsim_provenance",
        identity="plugin://tests/provenance",
    )
    monkeypatch.syspath_prepend(str(site_packages))
    _patch_entry_points(monkeypatch, catalog.entry_point)
    resolver = _project_resolver(tmp_path / "project")
    registry = ComponentRegistry()
    registry.load_installed_packages(resolver=resolver)
    assert registry.resolve(catalog.identity, "pybullet").manifest.provider == "package:fastsim-provenance"
    assert registry.providers == ("package:fastsim-provenance",)

    conflicting = yaml.safe_load(catalog.manifest_path.read_text(encoding="utf-8"))
    conflicting["defaults"] = {"different": True}
    with pytest.raises(ConfigCompileError) as caught:
        registry.register(conflicting, provider="project", source=str(tmp_path / "project" / "component.yaml"))
    assert _codes(caught.value) == {"AMBIGUOUS_COMPONENT"}
