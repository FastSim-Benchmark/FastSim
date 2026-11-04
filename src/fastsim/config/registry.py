"""Explicit indexed component Registry with deterministic conflict handling."""

from __future__ import annotations

import base64
import os
import re
import urllib.parse
import urllib.request
from collections import defaultdict
from collections.abc import Mapping
from dataclasses import dataclass
from importlib import metadata
from pathlib import Path
from types import MappingProxyType
from typing import Any, cast

from fastsim.assets import ResolvedResource, ResourceResolver, file_sha256, sanitize_uri
from fastsim.assets.resolver import (
    _INVALID_RESOURCE_URI_ACTUAL,
    ResourceUriLexicalError,
    canonicalize_resource_uri,
)
from fastsim.diagnostics import ConfigCompileError, Diagnostic
from fastsim.plan import FrozenDict, ImmutableValue, content_digest, freeze, snapshot
from fastsim.plan.documents import TextDocumentError, read_bounded_utf8_document
from fastsim.plan.immutable import PortableValueError, _safe_type_name, _static_type_mro

from .codecs import (
    _detached_config_diagnostics,
    _parse_bounded_config_text,
    infer_config_format,
    load_config_file,
    normalize_config_mapping,
)
from .config_components import (
    CONFIG_COMPONENT_KIND,
    CONFIG_PRESET_KIND,
    validate_config_component_manifest_semantics,
)
from .ingress import _detach_config_source, _resolve_config_path
from .plugin_contract import validate_plugin_manifest_v2_semantics
from .scenario import validate_resource_dependency_graph, validate_scenario_manifest_contract
from .uri import ComponentReference, ComponentVersion

COMPONENT_SCHEMA = "fastsim-component/1"
PLUGIN_COMPONENT_SCHEMA = "fastsim-component/2"
REGISTRY_INDEX_SCHEMA = "fastsim-registry-index/1"
PROJECT_SCHEMA = "fastsim-project/1"

_MANIFEST_FIELDS = {
    "schema",
    "id",
    "version",
    "kind",
    "capabilities",
    "requires",
    "defaults",
    "semantics",
    "config_schema",
    "variants",
}
_VARIANT_FIELDS = {"capabilities", "requires", "resources", "semantics", "defaults"}
_MAX_RESOURCE_URI_CHARACTERS = 2_048
_PLANNING_FRAMES_SCHEMA = "fastsim-planning-frames/2"
_PLANNING_FRAME_KINDS = frozenset({"ee", "reference", "sensor", "tool"})
_PLANNING_FRAME_SOURCE_KINDS = frozenset({"joint", "link", "native_named"})
_PLANNING_FRAME_NAME_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9_.:/-]*$")
_MAX_PLANNING_FRAME_ENTRIES = 4_096
_MAX_PLANNING_FRAME_TEXT_CODEPOINTS = 512
_MAX_PLANNING_FRAME_NAME_BYTES = 1_024
_MAX_PLANNING_FRAME_TEXT_BYTES = 4_096
_COMPOSITE_SCENE_SCHEMA = "fastsim-composite-scene/1"
_COMPOSITE_SCENE_FIELDS = frozenset({"schema", "unbound_rigid_mode"})
_COMPOSITE_UNBOUND_RIGID_MODES = frozenset({"authored", "kinematic", "static"})
_EMBEDDED_ENTITY_BINDING_SCHEMA = "fastsim-embedded-entity/1"
_EMBEDDED_LOGICAL_NAME_RE = re.compile(r"^[A-Za-z_][A-Za-z0-9_.-]*$")
_EMBEDDED_PRIM_SEGMENT_RE = re.compile(r"^[A-Za-z_][A-Za-z0-9_]*$")
_SCHEME_KINDS = {
    "articulation": {"articulation"},
    "deformable": {"deformable"},
    "fluid": {"fluid"},
    "light": {"light"},
    "object": {"object"},
    "plugin": {"plugin"},
    "robot": {"robot"},
    "scenario": {"scenario"},
    "scene": {"environment"},
    "sensor": {"sensor"},
}


@dataclass(frozen=True, slots=True)
class ComponentManifest:
    """Validated leaf component release."""

    identity: str
    version: ComponentVersion
    kind: str
    capabilities: tuple[str, ...]
    requires: tuple[str, ...]
    defaults: FrozenDict[str, ImmutableValue]
    semantics: FrozenDict[str, ImmutableValue]
    config_schema: FrozenDict[str, ImmutableValue]
    variants: FrozenDict[str, ImmutableValue]
    source: str
    provider: str
    digest: str

    @classmethod
    def from_mapping(cls, data: Mapping[str, Any], *, source: str, provider: str) -> ComponentManifest:
        metadata_failure: tuple[Diagnostic, ...] | None = None
        try:
            metadata_values = normalize_config_mapping(
                {"provider": provider, "source": source},
                source="<manifest-metadata>",
            )
        except ConfigCompileError as exc:
            metadata_failure = _detached_config_diagnostics(exc)
            metadata_values = {}
        if metadata_failure is not None:
            data = None
            provider = ""
            source = ""
            raise ConfigCompileError(metadata_failure) from None
        provider_value = metadata_values["provider"]
        source_value = metadata_values["source"]
        if type(provider_value) is not str or type(source_value) is not str:
            raise ConfigCompileError(
                [
                    Diagnostic(
                        code="INVALID_MANIFEST_SOURCE",
                        message="manifest provider and source must be portable strings",
                        path="source",
                    )
                ]
            )
        provider = provider_value
        source = source_value
        source = _sanitize_audit_source(source)
        manifest_failure: tuple[Diagnostic, ...] | None = None
        try:
            normalized_data = normalize_config_mapping(data, source=source)
        except ConfigCompileError as exc:
            manifest_failure = _detached_config_diagnostics(exc)
            normalized_data = None
        data = None
        if manifest_failure is not None:
            raise ConfigCompileError(manifest_failure) from None
        assert normalized_data is not None
        data = normalized_data
        if not _resource_uri_is_safe(source):
            raise ConfigCompileError(
                [
                    Diagnostic(
                        code="INVALID_MANIFEST_SOURCE",
                        message="manifest source is malformed, contains NUL, or exceeds the portable length limit",
                        path="source",
                    )
                ]
            )
        diagnostics: list[Diagnostic] = []
        unknown = sorted(set(data) - _MANIFEST_FIELDS)
        if unknown:
            diagnostics.append(
                Diagnostic(
                    code="UNKNOWN_MANIFEST_FIELD",
                    message=f"unknown component manifest fields: {', '.join(unknown)}",
                    path="manifest",
                )
            )
        schema = data.get("schema")
        identity_value = data.get("id")
        reference: ComponentReference | None = None
        if not isinstance(identity_value, str):
            diagnostics.append(
                Diagnostic(code="COMPONENT_ID_REQUIRED", message="component id must be a string", path="id")
            )
        else:
            try:
                reference = ComponentReference.parse(identity_value)
                if reference.constraint is not None:
                    diagnostics.append(
                        Diagnostic(
                            code="MANIFEST_ID_MUST_BE_UNVERSIONED",
                            message="manifest id is a stable identity; put the exact release in version",
                            path="id",
                        )
                    )
            except ValueError as exc:
                diagnostics.append(Diagnostic(code="INVALID_COMPONENT_ID", message=str(exc), path="id"))
        version: ComponentVersion | None = None
        try:
            version = ComponentVersion.parse(str(data.get("version", "")))
        except ValueError as exc:
            diagnostics.append(Diagnostic(code="INVALID_COMPONENT_VERSION", message=str(exc), path="version"))
        kind = data.get("kind")
        if not isinstance(kind, str) or not kind:
            diagnostics.append(
                Diagnostic(code="COMPONENT_KIND_REQUIRED", message="component kind must be a string", path="kind")
            )
        elif reference is not None and (
            kind not in _SCHEME_KINDS.get(reference.scheme, set())
            if reference.scheme in _SCHEME_KINDS
            else kind not in {CONFIG_COMPONENT_KIND, CONFIG_PRESET_KIND}
        ):
            diagnostics.append(
                Diagnostic(
                    code="COMPONENT_KIND_MISMATCH",
                    message=f"scheme {reference.scheme!r} cannot declare kind {kind!r}",
                    path="kind",
                )
            )
        if kind == "plugin":
            if schema != PLUGIN_COMPONENT_SCHEMA:
                diagnostics.append(
                    Diagnostic(
                        code="PLUGIN_COMPONENT_SCHEMA_V2_REQUIRED",
                        message=(
                            "Plugin manifests require 'fastsim-component/2'; "
                            "the fastsim-component/1 access/default-binding prototype is not supported"
                        ),
                        path="schema",
                        actual=schema,
                    )
                )
        elif schema != COMPONENT_SCHEMA:
            diagnostics.append(
                Diagnostic(
                    code="UNSUPPORTED_COMPONENT_SCHEMA",
                    message=f"non-Plugin component schema must be {COMPONENT_SCHEMA!r}",
                    path="schema",
                    actual=schema,
                )
            )
        if kind not in {"scenario", CONFIG_PRESET_KIND}:
            _reject_nested_use(data, diagnostics, path="manifest")
        else:
            for field in ("semantics", "config_schema", "variants"):
                _reject_nested_use(data.get(field, {}), diagnostics, path=f"manifest.{field}")
        capabilities = _string_tuple(data.get("capabilities", []), "capabilities", diagnostics)
        requires = _string_tuple(data.get("requires", []), "requires", diagnostics)
        defaults = _mapping(data.get("defaults", {}), "defaults", diagnostics)
        if kind == "plugin":
            forbidden_defaults = sorted(
                set(defaults) & {"actor", "backend", "group", "joint_order", "resource_group", "robot"}
            )
            for field in forbidden_defaults:
                diagnostics.append(
                    Diagnostic(
                        code="PLUGIN_INSTANCE_DEFAULT_FORBIDDEN",
                        message=(
                            "Plugin defaults must not select an actor, robot, resource group, joint order, or backend"
                        ),
                        path=f"defaults.{field}",
                    )
                )
        semantics = _mapping(data.get("semantics", {}), "semantics", diagnostics)
        if isinstance(kind, str) and not (kind == "plugin" and schema != PLUGIN_COMPONENT_SCHEMA):
            _validate_component_semantics(kind, semantics, diagnostics)
        config_schema = _mapping(data.get("config_schema", {}), "config_schema", diagnostics)
        variants_data = data.get("variants", {})
        if not isinstance(variants_data, dict) or not variants_data:
            diagnostics.append(
                Diagnostic(
                    code="COMPONENT_VARIANTS_REQUIRED", message="variants must be a non-empty mapping", path="variants"
                )
            )
            variants_data = {}
        else:
            for variant_name, variant in variants_data.items():
                if not isinstance(variant_name, str) or not isinstance(variant, dict):
                    diagnostics.append(
                        Diagnostic(
                            code="INVALID_COMPONENT_VARIANT",
                            message="variant names must be strings and values must be mappings",
                            path=f"variants.{variant_name}",
                        )
                    )
                    continue
                variant_unknown = sorted(set(variant) - _VARIANT_FIELDS)
                if variant_unknown:
                    diagnostics.append(
                        Diagnostic(
                            code="UNKNOWN_VARIANT_FIELD",
                            message=f"unknown variant fields: {', '.join(variant_unknown)}",
                            path=f"variants.{variant_name}",
                        )
                    )
                _string_tuple(
                    variant.get("capabilities", []),
                    f"variants.{variant_name}.capabilities",
                    diagnostics,
                )
                _string_tuple(
                    variant.get("requires", []),
                    f"variants.{variant_name}.requires",
                    diagnostics,
                )
                _mapping(
                    variant.get("defaults", {}),
                    f"variants.{variant_name}.defaults",
                    diagnostics,
                )
                variant_semantics = _mapping(
                    variant.get("semantics", {}),
                    f"variants.{variant_name}.semantics",
                    diagnostics,
                )
                if isinstance(kind, str):
                    _validate_variant_planning_frames(
                        kind,
                        semantics,
                        variant_semantics,
                        diagnostics,
                        path=f"variants.{variant_name}.semantics",
                    )
                _validate_resources(variant.get("resources", {}), f"variants.{variant_name}.resources", diagnostics)
        if isinstance(kind, str):
            validate_scenario_manifest_contract(
                kind=kind,
                defaults=defaults,
                variants=variants_data,
                diagnostics=diagnostics,
            )
        if diagnostics:
            raise ConfigCompileError(diagnostics)
        assert reference is not None and version is not None and isinstance(kind, str)
        frozen_defaults = freeze(defaults)
        frozen_semantics = freeze(semantics)
        frozen_schema = freeze(config_schema)
        frozen_variants = freeze(variants_data)
        assert isinstance(frozen_defaults, FrozenDict)
        assert isinstance(frozen_semantics, FrozenDict)
        assert isinstance(frozen_schema, FrozenDict)
        assert isinstance(frozen_variants, FrozenDict)
        normalized_manifest = {
            "schema": schema,
            "id": reference.identity,
            "version": str(version),
            "kind": kind,
            "capabilities": list(capabilities),
            "requires": list(requires),
            "defaults": defaults,
            "semantics": semantics,
            "config_schema": config_schema,
            "variants": variants_data,
        }
        return cls(
            identity=reference.identity,
            version=version,
            kind=kind,
            capabilities=capabilities,
            requires=requires,
            defaults=frozen_defaults,
            semantics=frozen_semantics,
            config_schema=frozen_schema,
            variants=frozen_variants,
            source=source,
            provider=provider,
            digest=content_digest(normalized_manifest),
        )


_PREBUILT_MANIFEST_SLOT_FIELDS = (
    "identity",
    "version",
    "kind",
    "capabilities",
    "requires",
    "defaults",
    "semantics",
    "config_schema",
    "variants",
    "source",
    "provider",
    "digest",
)
_PREBUILT_MANIFEST_SLOT_DESCRIPTORS = tuple(
    ComponentManifest.__dict__[field] for field in _PREBUILT_MANIFEST_SLOT_FIELDS
)
_COMPONENT_VERSION_SLOT_DESCRIPTORS = tuple(ComponentVersion.__dict__[field] for field in ("major", "minor", "patch"))


@dataclass(frozen=True, slots=True)
class ManifestSelection:
    """Exact manifest and backend-neutral or backend-specific variant."""

    requested: str
    manifest: ComponentManifest
    variant_name: str
    variant: FrozenDict[str, ImmutableValue]
    resource_source: str


@dataclass(frozen=True, slots=True)
class _InstalledDistributionScope:
    """Exact local files owned by one installed entry point distribution."""

    name: str
    root: Path
    files: Mapping[Path, str]

    @classmethod
    def from_distribution(
        cls,
        distribution: metadata.Distribution,
        *,
        entry_point_name: str,
    ) -> _InstalledDistributionScope:
        try:
            name = distribution.metadata.get("Name") or distribution.name
            root = Path(distribution.locate_file("")).resolve()
            distribution_files = distribution.files
        except (AttributeError, OSError, TypeError, ValueError) as exc:
            raise _package_registry_error(
                "PACKAGE_DISTRIBUTION_UNVERIFIED",
                "entry point distribution metadata cannot establish an installed file scope",
                entry_point_name,
                actual=_safe_type_name(type(exc)),
            ) from None
        if not isinstance(name, str) or not name or not root.is_dir() or distribution_files is None:
            raise _package_registry_error(
                "PACKAGE_DISTRIBUTION_UNVERIFIED",
                "entry point distribution must have a name, install root, and RECORD file list",
                entry_point_name,
            )

        tracked_files: dict[Path, str] = {}
        try:
            for item in distribution_files:
                located = Path(distribution.locate_file(item))
                lexical = Path(os.path.abspath(located))
                record_hash = item.hash
                if (
                    lexical.is_relative_to(root)
                    and lexical.resolve(strict=False) == lexical
                    and lexical.is_file()
                    and record_hash is not None
                    and record_hash.mode == "sha256"
                ):
                    digest = _record_sha256(record_hash.value)
                    if digest is not None:
                        tracked_files[lexical] = digest
        except (OSError, TypeError, ValueError) as exc:
            raise _package_registry_error(
                "PACKAGE_DISTRIBUTION_UNVERIFIED",
                "entry point distribution file records cannot be inspected safely",
                entry_point_name,
                actual=_safe_type_name(type(exc)),
            ) from None
        if not tracked_files:
            raise _package_registry_error(
                "PACKAGE_DISTRIBUTION_UNVERIFIED",
                "entry point distribution has no tracked files inside its install root",
                entry_point_name,
            )
        return cls(name=name, root=root, files=MappingProxyType(tracked_files))

    def resolve(
        self,
        uri: str,
        *,
        base_dir: Path,
        expected_sha256: str | None = None,
    ) -> ResolvedResource:
        if not _resource_uri_is_safe(uri):
            raise self._error(
                "INVALID_PACKAGE_RESOURCE",
                "installed package resource must be a canonical URI or portable local path",
                _INVALID_RESOURCE_URI_ACTUAL,
            )
        parsed = urllib.parse.urlsplit(uri)
        if parsed.scheme == "file":
            if (parsed.netloc and parsed.hostname is None) or parsed.hostname not in {None, "localhost"}:
                raise self._error(
                    "PACKAGE_RESOURCE_MUST_BE_LOCAL",
                    "installed package file resources only accept an empty host or localhost",
                    uri,
                )
            candidate = Path(urllib.request.url2pathname(parsed.path))
        elif parsed.scheme:
            raise self._error(
                "PACKAGE_RESOURCE_MUST_BE_LOCAL",
                "installed package resources must use local file paths",
                uri,
            )
        else:
            candidate = Path(uri)
            if not candidate.is_absolute():
                candidate = Path(base_dir) / candidate
        try:
            lexical = Path(os.path.abspath(candidate))
            resolved = lexical.resolve(strict=False)
        except (OSError, TypeError, ValueError) as exc:
            raise self._error(
                "INVALID_PACKAGE_RESOURCE",
                "installed package resource path cannot be resolved safely",
                uri,
                actual=_safe_type_name(type(exc)),
            ) from None
        if not lexical.is_relative_to(self.root) or not resolved.is_relative_to(self.root):
            raise self._error(
                "PACKAGE_RESOURCE_OUTSIDE_DISTRIBUTION",
                "installed package resource resolves outside its entry point distribution",
                uri,
            )
        if lexical not in self.files:
            raise self._error(
                "PACKAGE_RESOURCE_UNTRACKED",
                "installed package resource is not listed in its distribution RECORD",
                uri,
            )
        if resolved != lexical:
            raise self._error(
                "PACKAGE_RESOURCE_OUTSIDE_DISTRIBUTION",
                "installed package resources must be regular non-symlink distribution files",
                uri,
            )
        if not resolved.is_file():
            raise self._error(
                "RESOURCE_NOT_FOUND",
                "installed package resource file does not exist",
                uri,
            )
        if expected_sha256 is not None and not _is_sha256(expected_sha256):
            raise self._error(
                "INVALID_RESOURCE_DIGEST",
                "resource SHA-256 must contain 64 hex digits",
                uri,
            )
        actual_sha256 = file_sha256(resolved)
        if actual_sha256 != self.files[lexical]:
            raise self._error(
                "PACKAGE_RESOURCE_RECORD_MISMATCH",
                "installed package resource does not match its distribution RECORD hash",
                uri,
            )
        if expected_sha256 is not None and actual_sha256 != expected_sha256.lower():
            raise self._error(
                "RESOURCE_DIGEST_MISMATCH",
                "resource SHA-256 does not match manifest",
                uri,
            )
        return ResolvedResource(
            requested_uri=resolved.as_uri(),
            resolved_uri=resolved.as_uri(),
            local_path=resolved,
            sha256=actual_sha256,
            cache_hit=True,
        )

    @staticmethod
    def _error(code: str, message: str, uri: str, *, actual: Any = None) -> ConfigCompileError:
        return ConfigCompileError(
            [
                Diagnostic(
                    code=code,
                    message=message,
                    path="resource",
                    actual=sanitize_uri(uri) if actual is None else actual,
                )
            ]
        )


@dataclass(frozen=True, slots=True)
class _ManifestResourceScope:
    digest: str
    provider: str
    source: str
    distribution: _InstalledDistributionScope


@dataclass(frozen=True, slots=True)
class _RegistryReleaseSpec:
    """One release admitted by the no-I/O index preflight."""

    identity: str
    version: str
    stable: bool
    locator: str
    resource_uri: str
    sha256: str | None
    path: str


_RESOLVED_RESOURCE_SLOT_FIELDS = ("requested_uri", "resolved_uri", "local_path", "sha256", "cache_hit")
_RESOLVED_RESOURCE_SLOT_DESCRIPTORS = tuple(
    ResolvedResource.__dict__[field] for field in _RESOLVED_RESOURCE_SLOT_FIELDS
)
_CONCRETE_PATH_TYPE = type(Path())


class ComponentRegistry:
    """Aggregate explicit indexes while rejecting content ambiguity."""

    def __init__(self) -> None:
        self._releases: dict[str, dict[ComponentVersion, ComponentManifest]] = defaultdict(dict)
        self._stable: dict[str, tuple[ComponentVersion, str]] = {}
        self._aliases: dict[str, str] = {}
        self._providers: list[str] = []
        self._installed_resource_scopes: dict[tuple[str, ComponentVersion], _ManifestResourceScope] = {}
        self._manifest_resource_sources: dict[tuple[str, ComponentVersion], str] = {}

    @property
    def providers(self) -> tuple[str, ...]:
        return tuple(self._providers)

    def register(
        self,
        manifest: ComponentManifest | Mapping[str, Any],
        *,
        stable: bool = False,
        source: str = "<memory>",
        provider: str = "memory",
    ) -> ComponentManifest:
        registration_failure: tuple[Diagnostic, ...] | None = None
        try:
            registration_metadata = normalize_config_mapping(
                {"provider": provider, "source": source},
                source="<registry-registration>",
            )
        except ConfigCompileError as exc:
            registration_failure = _detached_config_diagnostics(exc)
            registration_metadata = {}
        source = ""
        provider = ""
        if registration_failure is not None:
            manifest = None
            raise ConfigCompileError(registration_failure) from None
        source_value = registration_metadata.get("source")
        provider_value = registration_metadata.get("provider")
        if type(source_value) is not str or type(provider_value) is not str or not source_value or not provider_value:
            manifest = None
            raise ConfigCompileError(
                [
                    Diagnostic(
                        code="INVALID_MANIFEST_SOURCE",
                        message="registry provider and source must be non-empty portable strings",
                        path="source",
                    )
                ]
            ) from None
        source = source_value
        provider = provider_value
        resource_source = source
        actual_type = type(manifest)
        type_mro, mapping_failure = _static_type_mro(actual_type)
        # Keep the public Mapping contract for the concrete read-only built-in
        # without consulting general ABC virtual-subclass hooks.
        is_mapping = any(
            candidate is dict or candidate is Mapping or candidate is MappingProxyType for candidate in type_mro
        )
        is_manifest = any(candidate is ComponentManifest for candidate in type_mro)
        if mapping_failure is not None:
            manifest = None
            source = ""
            provider = ""
            raise ConfigCompileError(
                [
                    Diagnostic(
                        code="INVALID_COMPONENT_MANIFEST_OBJECT",
                        message="manifest type could not be inspected safely",
                        path="manifest",
                        actual=mapping_failure,
                    )
                ]
            )
        # A nominal ComponentManifest subtype owns the stronger boundary even
        # when it also inherits Mapping.  Its trusted base-slot snapshot must
        # take precedence over unrelated Mapping hooks such as items().
        if is_manifest:
            registration_provider = provider
            manifest_failure = None
            try:
                compiled_manifest = _revalidate_component_manifest(manifest)
            except ConfigCompileError as exc:
                manifest_failure = _detached_config_diagnostics(exc)
                compiled_manifest = None
            manifest = None
            if manifest_failure is not None:
                source = ""
                provider = ""
                raise ConfigCompileError(manifest_failure) from None
            assert compiled_manifest is not None
            manifest = compiled_manifest
            source = manifest.source
            provider = registration_provider
            resource_source = manifest.source
        elif is_mapping:
            manifest_failure: tuple[Diagnostic, ...] | None = None
            try:
                compiled_manifest = ComponentManifest.from_mapping(manifest, source=source, provider=provider)
            except ConfigCompileError as exc:
                manifest_failure = _detached_config_diagnostics(exc)
                compiled_manifest = None
            manifest = None
            if manifest_failure is not None:
                source = ""
                provider = ""
                raise ConfigCompileError(manifest_failure) from None
            assert compiled_manifest is not None
            manifest = compiled_manifest
            source = manifest.source
            provider = manifest.provider
            resource_source = manifest.source
        else:
            invalid_type = _safe_type_name(type(manifest))
            manifest = None
            source = ""
            provider = ""
            raise ConfigCompileError(
                [
                    Diagnostic(
                        code="INVALID_COMPONENT_MANIFEST_OBJECT",
                        message="register expects a manifest mapping or ComponentManifest",
                        path="manifest",
                        actual=invalid_type,
                    )
                ]
            )
        existing = self._releases[manifest.identity].get(manifest.version)
        if existing is not None and existing.digest != manifest.digest:
            raise ConfigCompileError(
                [
                    Diagnostic(
                        code="AMBIGUOUS_COMPONENT",
                        message=(
                            f"{manifest.identity}@{manifest.version} has different content in "
                            f"{existing.provider!r} and {manifest.provider!r}"
                        ),
                        path=manifest.identity,
                    )
                ]
            )
        if stable:
            current = self._stable.get(manifest.identity)
            if current is not None and current != (manifest.version, manifest.digest):
                raise ConfigCompileError(
                    [
                        Diagnostic(
                            code="AMBIGUOUS_STABLE_COMPONENT",
                            message=f"multiple different stable targets are published for {manifest.identity}",
                            path=manifest.identity,
                        )
                    ]
                )
        self._releases[manifest.identity][manifest.version] = manifest
        self._installed_resource_scopes.pop((manifest.identity, manifest.version), None)
        self._manifest_resource_sources[(manifest.identity, manifest.version)] = resource_source
        if provider not in self._providers:
            self._providers.append(provider)
        if stable:
            self._stable[manifest.identity] = (manifest.version, manifest.digest)
        return manifest

    def register_alias(self, alias: str, target: str) -> None:
        if not isinstance(alias, str) or not isinstance(target, str) or len(alias) > 1_024 or len(target) > 1_024:
            raise ConfigCompileError(
                [
                    Diagnostic(
                        code="INVALID_COMPONENT_ALIAS",
                        message="alias and target must be strings of at most 1024 characters",
                        path="aliases",
                    )
                ]
            )
        try:
            alias_reference = ComponentReference.parse(alias)
            target_reference = ComponentReference.parse(target)
        except (TypeError, ValueError) as exc:
            raise ConfigCompileError(
                [
                    Diagnostic(
                        code="INVALID_COMPONENT_ALIAS",
                        message="alias and target must be valid unversioned component identities",
                        path="aliases",
                        actual=_safe_type_name(type(exc)),
                    )
                ]
            ) from None
        if alias_reference.constraint is not None or target_reference.constraint is not None:
            raise ConfigCompileError(
                [Diagnostic(code="VERSIONED_ALIAS_FORBIDDEN", message="aliases must map stable identities", path=alias)]
            )
        if alias_reference.scheme != target_reference.scheme:
            raise ConfigCompileError(
                [
                    Diagnostic(
                        code="CROSS_SCHEME_ALIAS_FORBIDDEN",
                        message="component aliases must preserve their URI scheme",
                        path=alias_reference.identity,
                    )
                ]
            )
        existing = self._aliases.get(alias_reference.identity)
        if existing is not None and existing != target_reference.identity:
            raise ConfigCompileError(
                [Diagnostic(code="AMBIGUOUS_COMPONENT_ALIAS", message=f"alias already maps to {existing}", path=alias)]
            )
        if self._resolve_alias(target_reference.identity) == alias_reference.identity:
            raise ConfigCompileError(
                [
                    Diagnostic(
                        code="COMPONENT_ALIAS_CYCLE",
                        message="component alias cycle detected",
                        path=alias_reference.identity,
                    )
                ]
            )
        self._aliases[alias_reference.identity] = target_reference.identity

    def resolve(self, requested: str, backend: str) -> ManifestSelection:
        if not isinstance(requested, str) or len(requested) > 1_024:
            raise ConfigCompileError(
                [
                    Diagnostic(
                        code="INVALID_COMPONENT_REFERENCE",
                        message="component reference must be a string of at most 1024 characters",
                        path="use",
                        actual=_safe_type_name(type(requested)),
                    )
                ]
            )
        try:
            reference = ComponentReference.parse(requested)
        except ValueError as exc:
            raise ConfigCompileError(
                [Diagnostic(code="INVALID_COMPONENT_REFERENCE", message=str(exc), path="use", actual=requested)]
            ) from exc
        identity = self._resolve_alias(reference.identity)
        releases = self._releases.get(identity, {})
        if not releases:
            suggestions = tuple(_nearest(identity, self._releases))
            raise ConfigCompileError(
                [
                    Diagnostic(
                        code="COMPONENT_NOT_FOUND",
                        message=f"component was not found in registries: {', '.join(self._providers) or '<none>'}",
                        path=requested,
                        suggestions=suggestions,
                    )
                ]
            )
        if reference.constraint is None:
            stable = self._stable.get(identity)
            if stable is None:
                raise ConfigCompileError(
                    [
                        Diagnostic(
                            code="STABLE_COMPONENT_REQUIRED",
                            message="version-free use requires an explicitly published stable target",
                            path=requested,
                        )
                    ]
                )
            version = stable[0]
        else:
            try:
                matches = sorted((version for version in releases if reference.accepts(version)), reverse=True)
            except (OverflowError, TypeError, ValueError):
                raise ConfigCompileError(
                    [
                        Diagnostic(
                            code="INVALID_COMPONENT_REFERENCE",
                            message="component version selector is outside the supported numeric range",
                            path="use",
                        )
                    ]
                ) from None
            if not matches:
                raise ConfigCompileError(
                    [
                        Diagnostic(
                            code="COMPONENT_VERSION_NOT_FOUND",
                            message=f"no release matches @{reference.constraint}",
                            path=requested,
                        )
                    ]
                )
            version = matches[0]
        manifest = releases[version]
        variant_name = backend if backend in manifest.variants else "*" if "*" in manifest.variants else ""
        if not variant_name:
            raise ConfigCompileError(
                [
                    Diagnostic(
                        code="BACKEND_VARIANT_NOT_FOUND",
                        message=f"component has no {backend!r} or backend-neutral '*' variant",
                        path=requested,
                        actual=backend,
                    )
                ]
            )
        variant = manifest.variants[variant_name]
        assert isinstance(variant, FrozenDict)
        return ManifestSelection(
            requested=requested,
            manifest=manifest,
            variant_name=variant_name,
            variant=variant,
            resource_source=self._manifest_resource_sources.get((manifest.identity, manifest.version), manifest.source),
        )

    def resolve_resource(
        self,
        selection: ManifestSelection,
        uri: str,
        *,
        base_dir: Path,
        expected_sha256: str | None,
        resolver: ResourceResolver,
    ) -> ResolvedResource:
        """Resolve a component resource under its registry-specific trust boundary."""

        manifest = selection.manifest
        scope = self._installed_resource_scopes.get((manifest.identity, manifest.version))
        if (
            scope is not None
            and scope.digest == manifest.digest
            and scope.provider == manifest.provider
            and scope.source == manifest.source
        ):
            if urllib.parse.urlsplit(uri).scheme not in {"", "file"}:
                return resolver.resolve(uri, base_dir=base_dir, expected_sha256=expected_sha256)
            return scope.distribution.resolve(uri, base_dir=base_dir, expected_sha256=expected_sha256)
        return resolver.resolve(uri, base_dir=base_dir, expected_sha256=expected_sha256)

    def resolve_inline_resource(
        self,
        uri: str,
        *,
        base_dir: Path,
        expected_sha256: str | None,
        resolver: ResourceResolver,
    ) -> ResolvedResource:
        """Resolve inline assets, allowing exact installed RECORD files without trusting site-packages."""

        candidate = _local_resource_candidate(uri, base_dir)
        if candidate is not None:
            owners: list[_InstalledDistributionScope] = []
            seen: set[int] = set()
            for manifest_scope in self._installed_resource_scopes.values():
                scope = manifest_scope.distribution
                if id(scope) in seen:
                    continue
                seen.add(id(scope))
                if candidate in scope.files:
                    owners.append(scope)
            if len(owners) > 1:
                raise ConfigCompileError(
                    [
                        Diagnostic(
                            code="AMBIGUOUS_PACKAGE_RESOURCE_OWNER",
                            message="inline resource is claimed by multiple installed distribution RECORD files",
                            path="resource",
                        )
                    ]
                )
            if owners:
                return owners[0].resolve(uri, base_dir=base_dir, expected_sha256=expected_sha256)
        return resolver.resolve(uri, base_dir=base_dir, expected_sha256=expected_sha256)

    def load_index(
        self,
        index_path: Path,
        *,
        resolver: ResourceResolver,
        provider: str | None = None,
    ) -> None:
        if provider is not None:
            canonical_provider, provider_failure = _detach_config_source(provider)
        else:
            canonical_provider = None
            provider_failure = None
        provider = None
        if provider_failure is not None:
            index_path = Path(".")
            raise ConfigCompileError(
                [
                    Diagnostic(
                        code="INVALID_MANIFEST_SOURCE",
                        message="registry provider must be a bounded portable string",
                        path="provider",
                        actual=provider_failure,
                    )
                ]
            ) from None
        provider = canonical_provider
        resolved_index_path, path_failure = _resolve_config_path(index_path)
        index_path = Path(".")
        if path_failure is not None or resolved_index_path is None:
            provider = None
            raise ConfigCompileError(
                [
                    Diagnostic(
                        code="CONFIG_READ_FAILED",
                        message="registry index path cannot be resolved safely",
                        path="<registry-path>",
                        actual=path_failure or "unavailable",
                    )
                ]
            ) from None
        index_path = resolved_index_path
        parsed = load_config_file(index_path)
        self._load_index_mapping(
            parsed.data,
            source=str(index_path),
            base_dir=index_path.parent,
            resolver=resolver,
            provider=provider or f"directory:{index_path}",
        )

    def load_index_uri(
        self,
        uri: str,
        *,
        sha256: str,
        resolver: ResourceResolver,
        base_dir: Path,
        provider: str,
    ) -> None:
        canonical_uri, uri_failure = _detach_config_source(uri)
        canonical_sha256, sha256_failure = _detach_config_source(sha256)
        canonical_provider, provider_failure = _detach_config_source(provider)
        raw_base_dir = base_dir
        uri = ""
        sha256 = ""
        provider = ""
        base_dir = Path(".")
        if any(failure is not None for failure in (uri_failure, sha256_failure, provider_failure)) or any(
            value is None for value in (canonical_uri, canonical_sha256, canonical_provider)
        ):
            raise ConfigCompileError(
                [
                    Diagnostic(
                        code="INVALID_REGISTRY_RESOURCE",
                        message="registry URI, digest, provider, and base directory must be portable",
                        path="registry",
                    )
                ]
            ) from None
        assert canonical_uri is not None
        assert canonical_sha256 is not None
        assert canonical_provider is not None
        if not _resource_uri_is_safe(canonical_uri):
            raise ConfigCompileError(
                [
                    Diagnostic(
                        code="INVALID_RESOURCE_URI",
                        message="registry URI must be a canonical secret-free URI or a portable local path",
                        path="registry.uri",
                        actual=_INVALID_RESOURCE_URI_ACTUAL,
                    )
                ]
            ) from None
        if not _is_sha256(canonical_sha256):
            raise ConfigCompileError(
                [
                    Diagnostic(
                        code="INVALID_REGISTRY_RESOURCE",
                        message="registry sha256 must contain exactly 64 hex digits",
                        path="registry",
                    )
                ]
            )
        canonical_base_dir, base_dir_failure = _resolve_config_path(raw_base_dir)
        raw_base_dir = Path(".")
        if base_dir_failure is not None or canonical_base_dir is None:
            raise ConfigCompileError(
                [
                    Diagnostic(
                        code="INVALID_REGISTRY_RESOURCE",
                        message="registry base directory must resolve safely",
                        path="registry.base_dir",
                        actual=base_dir_failure or "unavailable",
                    )
                ]
            ) from None
        untrusted_resource: Any = resolver.resolve(
            canonical_uri,
            base_dir=canonical_base_dir,
            expected_sha256=canonical_sha256,
        )
        resource = _admit_resolved_registry_resource(
            untrusted_resource,
            requested_uri=canonical_uri,
            expected_sha256=canonical_sha256,
            path="registry.uri",
        )
        untrusted_resource = None
        _verify_registry_resource_bytes(resource, path="registry")
        parsed = _parse_bounded_config_text(
            _read_registry_text(resource.local_path, path="registry"),
            config_format=infer_config_format(canonical_uri),
            source=resource.resolved_uri,
        )
        self._load_index_mapping(
            parsed.data,
            source=resource.resolved_uri,
            base_dir=resource.local_path.parent,
            resolver=resolver,
            provider=canonical_provider,
            resource_base_uri=canonical_uri,
        )

    def load_installed_packages(self, *, resolver: ResourceResolver) -> None:
        for entry_point in sorted(metadata.entry_points(group="fastsim.components"), key=lambda item: item.name):
            distribution = entry_point.dist
            if distribution is None:
                raise _package_registry_error(
                    "PACKAGE_DISTRIBUTION_UNVERIFIED",
                    "fastsim.components entry point is not bound to an installed distribution",
                    entry_point.name,
                )
            scope = _InstalledDistributionScope.from_distribution(
                distribution,
                entry_point_name=entry_point.name,
            )
            provider = f"package:{scope.name}"
            value = entry_point.load()
            index = value() if callable(value) else value
            if not isinstance(index, (str, Path)):
                raise ConfigCompileError(
                    [
                        Diagnostic(
                            code="INVALID_PACKAGE_REGISTRY",
                            message="fastsim.components entry point must return an index path",
                            path=provider,
                        )
                    ]
                )
            index_resource = scope.resolve(str(index), base_dir=scope.root)
            parsed = load_config_file(index_resource.local_path)
            self._load_index_mapping(
                parsed.data,
                source=str(index_resource.local_path),
                base_dir=index_resource.local_path.parent,
                resolver=scope,
                provider=provider,
                installed_scope=scope,
            )

    def _load_index_mapping(
        self,
        data: dict[str, Any],
        *,
        source: str,
        base_dir: Path,
        resolver: ResourceResolver | _InstalledDistributionScope,
        provider: str,
        installed_scope: _InstalledDistributionScope | None = None,
        resource_base_uri: str | None = None,
    ) -> None:
        release_specs, aliases = _preflight_registry_index(
            data,
            source=source,
            resource_base_uri=resource_base_uri,
        )
        staged = self._staging_copy()
        # Alias validation is pure Registry work.  Perform it before the first
        # release dispatch so a malformed/cyclic alias cannot cause resource I/O.
        for alias, target in aliases:
            staged.register_alias(alias, target)
        for spec in release_specs:
            untrusted_resource: Any = resolver.resolve(
                spec.resource_uri,
                base_dir=base_dir,
                expected_sha256=spec.sha256,
            )
            resource = _admit_resolved_registry_resource(
                untrusted_resource,
                requested_uri=spec.resource_uri,
                expected_sha256=spec.sha256,
                path=f"{spec.path}.manifest",
            )
            untrusted_resource = None
            _verify_registry_resource_bytes(resource, path=spec.path)
            manifest_data = _parse_bounded_config_text(
                _read_registry_text(resource.local_path, path=spec.path),
                config_format=infer_config_format(spec.locator),
                source=resource.resolved_uri,
            ).data
            if manifest_data.get("id") != spec.identity or str(manifest_data.get("version")) != spec.version:
                raise ConfigCompileError(
                    [
                        Diagnostic(
                            code="REGISTRY_MANIFEST_MISMATCH",
                            message="index identity/version does not match manifest",
                            path=spec.path,
                        )
                    ]
                )
            manifest = ComponentManifest.from_mapping(
                manifest_data,
                source=(
                    resource.resolved_uri
                    if urllib.parse.urlsplit(spec.resource_uri).scheme in {"http", "https"}
                    else str(resource.local_path)
                ),
                provider=provider,
            )
            registered = staged.register(
                manifest,
                stable=spec.stable,
                source=manifest.source,
                provider=provider,
            )
            staged._manifest_resource_sources[(registered.identity, registered.version)] = spec.resource_uri
            if installed_scope is not None:
                staged._installed_resource_scopes[(registered.identity, registered.version)] = _ManifestResourceScope(
                    digest=registered.digest,
                    provider=registered.provider,
                    source=registered.source,
                    distribution=installed_scope,
                )
        self._commit_staged(staged)

    def _staging_copy(self) -> ComponentRegistry:
        staged = ComponentRegistry()
        staged._releases = defaultdict(
            dict,
            ((identity, dict(releases)) for identity, releases in self._releases.items()),
        )
        staged._stable = dict(self._stable)
        staged._aliases = dict(self._aliases)
        staged._providers = list(self._providers)
        staged._installed_resource_scopes = dict(self._installed_resource_scopes)
        staged._manifest_resource_sources = dict(self._manifest_resource_sources)
        return staged

    def _commit_staged(self, staged: ComponentRegistry) -> None:
        object.__setattr__(self, "_releases", staged._releases)
        object.__setattr__(self, "_stable", staged._stable)
        object.__setattr__(self, "_aliases", staged._aliases)
        object.__setattr__(self, "_providers", staged._providers)
        object.__setattr__(self, "_installed_resource_scopes", staged._installed_resource_scopes)
        object.__setattr__(self, "_manifest_resource_sources", staged._manifest_resource_sources)

    def _resolve_alias(self, identity: str) -> str:
        seen: set[str] = set()
        current = identity
        while current in self._aliases:
            if current in seen:
                raise ConfigCompileError(
                    [Diagnostic(code="COMPONENT_ALIAS_CYCLE", message="component alias cycle detected", path=identity)]
                )
            seen.add(current)
            current = self._aliases[current]
        return current


def _preflight_registry_index(
    data: dict[str, Any],
    *,
    source: str,
    resource_base_uri: str | None,
) -> tuple[tuple[_RegistryReleaseSpec, ...], tuple[tuple[str, str], ...]]:
    """Validate one complete index without resolver, filesystem, or Registry work."""

    if data.get("schema") != REGISTRY_INDEX_SCHEMA:
        raise ConfigCompileError(
            [
                Diagnostic(
                    code="UNSUPPORTED_REGISTRY_SCHEMA",
                    message=f"registry index schema must be {REGISTRY_INDEX_SCHEMA!r}",
                    path="schema",
                    actual=data.get("schema"),
                )
            ]
        )
    unknown = sorted(set(data) - {"schema", "aliases", "components"})
    if unknown:
        raise ConfigCompileError(
            [Diagnostic(code="UNKNOWN_REGISTRY_FIELD", message=f"unknown fields: {', '.join(unknown)}", path=source)]
        )
    components = data.get("components", {})
    if not isinstance(components, dict):
        raise ConfigCompileError(
            [Diagnostic(code="INVALID_REGISTRY_COMPONENTS", message="components must be a mapping", path="components")]
        )
    specs: list[_RegistryReleaseSpec] = []
    for identity, entry in components.items():
        if type(identity) is not str or not identity or not isinstance(entry, dict):
            raise ConfigCompileError(
                [
                    Diagnostic(
                        code="INVALID_REGISTRY_ENTRY",
                        message="component identity must be a non-empty string and its entry must be a mapping",
                        path="components",
                    )
                ]
            )
        stable_version = entry.get("stable")
        entry_unknown = sorted(set(entry) - {"releases", "stable"})
        if entry_unknown:
            raise ConfigCompileError(
                [
                    Diagnostic(
                        code="UNKNOWN_REGISTRY_ENTRY_FIELD",
                        message=f"unknown component entry fields: {', '.join(entry_unknown)}",
                        path=f"components.{identity}",
                    )
                ]
            )
        releases = entry.get("releases", {})
        if not isinstance(releases, dict):
            raise ConfigCompileError(
                [Diagnostic(code="INVALID_RELEASE_INDEX", message="releases must be a mapping", path=str(identity))]
            )
        if stable_version is not None and (type(stable_version) is not str or stable_version not in releases):
            raise ConfigCompileError(
                [
                    Diagnostic(
                        code="INVALID_STABLE_RELEASE",
                        message="stable must name one release declared by the same component entry",
                        path=f"components.{identity}.stable",
                    )
                ]
            )
        for version, release in releases.items():
            release_path = f"components.{identity}.releases.{version}"
            if (
                type(version) is not str
                or not version
                or not isinstance(release, dict)
                or type(release.get("manifest")) is not str
            ):
                raise ConfigCompileError(
                    [
                        Diagnostic(
                            code="INVALID_RELEASE_ENTRY",
                            message="release requires manifest URI and optional sha256",
                            path=release_path,
                        )
                    ]
                )
            release_unknown = sorted(set(release) - {"manifest", "sha256"})
            digest = release.get("sha256")
            locator = release["manifest"]
            if not _resource_uri_is_safe(locator):
                raise ConfigCompileError(
                    [
                        Diagnostic(
                            code="INVALID_RESOURCE_URI",
                            message="release manifest URI must be a canonical secret-free URI or a portable local path",
                            path=f"{release_path}.manifest",
                            actual=_INVALID_RESOURCE_URI_ACTUAL,
                        )
                    ]
                ) from None
            if release_unknown or (digest is not None and not _is_sha256(digest)):
                raise ConfigCompileError(
                    [
                        Diagnostic(
                            code="INVALID_RELEASE_ENTRY",
                            message="release only accepts manifest URI and an optional 64-hex sha256 string",
                            path=release_path,
                        )
                    ]
                )
            manifest_resource_uri = _join_resource_uri(resource_base_uri, locator)
            if manifest_resource_uri is None:
                raise ConfigCompileError(
                    [
                        Diagnostic(
                            code="INVALID_RESOURCE_URI",
                            message="joined release manifest URI is not canonical",
                            path=f"{release_path}.manifest",
                            actual=_INVALID_RESOURCE_URI_ACTUAL,
                        )
                    ]
                ) from None
            specs.append(
                _RegistryReleaseSpec(
                    identity=identity,
                    version=version,
                    stable=version == stable_version,
                    locator=locator,
                    resource_uri=manifest_resource_uri,
                    sha256=digest,
                    path=release_path,
                )
            )
    aliases = data.get("aliases", {})
    if not isinstance(aliases, dict):
        raise ConfigCompileError(
            [Diagnostic(code="INVALID_REGISTRY_ALIASES", message="aliases must be a mapping", path="aliases")]
        )
    admitted_aliases: list[tuple[str, str]] = []
    for alias, target in aliases.items():
        if type(alias) is not str or type(target) is not str:
            raise ConfigCompileError(
                [Diagnostic(code="INVALID_COMPONENT_ALIAS", message="alias and target must be strings", path="aliases")]
            )
        admitted_aliases.append((alias, target))
    return tuple(specs), tuple(admitted_aliases)


def _admit_resolved_registry_resource(
    resource: Any,
    *,
    requested_uri: str,
    expected_sha256: str | None,
    path: str,
) -> ResolvedResource:
    """Take a static field snapshot and validate it before resource I/O."""

    captured: tuple[Any, ...] | None = None
    try:
        if type(resource) is not ResolvedResource:
            raise TypeError
        captured = tuple(
            descriptor.__get__(resource, ResolvedResource) for descriptor in _RESOLVED_RESOURCE_SLOT_DESCRIPTORS
        )
    except Exception as exc:
        _discard_exception_chain(exc)
        captured = None
    finally:
        resource = None
    if captured is None:
        raise _invalid_resolved_resource(
            "INVALID_RESOLVED_RESOURCE",
            "resolver result must be an exact immutable ResolvedResource with static fields",
            path,
        ) from None

    returned_requested, returned_resolved, local_path, returned_sha256, cache_hit = captured
    captured = None
    if (
        type(returned_requested) is not str
        or type(returned_resolved) is not str
        or type(local_path) is not _CONCRETE_PATH_TYPE
        or type(returned_sha256) is not str
        or type(cache_hit) is not bool
    ):
        returned_requested = None
        returned_resolved = None
        local_path = None
        returned_sha256 = None
        cache_hit = None
        raise _invalid_resolved_resource(
            "INVALID_RESOLVED_RESOURCE",
            "resolver result fields do not have the required immutable shapes",
            path,
        ) from None

    try:
        canonical_request = canonicalize_resource_uri(requested_uri, allow_local_path=True)
        canonical_returned_request = canonicalize_resource_uri(returned_requested, allow_local_path=False)
        canonical_returned_resolution = canonicalize_resource_uri(
            returned_resolved,
            allow_local_path=False,
            resolved=True,
        )
    except ResourceUriLexicalError:
        returned_requested = None
        returned_resolved = None
        local_path = None
        returned_sha256 = None
        raise _invalid_resolved_resource(
            "INVALID_RESOURCE_URI",
            "resource resolution produced non-canonical provenance",
            path,
        ) from None

    request_parts = urllib.parse.urlsplit(canonical_request)
    returned_request_parts = urllib.parse.urlsplit(canonical_returned_request)
    returned_resolution_parts = urllib.parse.urlsplit(canonical_returned_resolution)
    try:
        local_uri = local_path.as_uri() if local_path.is_absolute() else ""
    except (OSError, TypeError, ValueError):
        local_uri = ""
    provenance_valid = bool(local_uri)
    if request_parts.scheme:
        provenance_valid = provenance_valid and canonical_returned_request == canonical_request
    else:
        provenance_valid = (
            provenance_valid
            and returned_request_parts.scheme == "file"
            and returned_resolution_parts.scheme == "file"
            and canonical_returned_request == local_uri
            and canonical_returned_resolution == local_uri
        )
    if returned_resolution_parts.scheme == "file":
        provenance_valid = provenance_valid and canonical_returned_resolution == local_uri
    if not provenance_valid:
        returned_requested = None
        returned_resolved = None
        local_path = None
        returned_sha256 = None
        raise _invalid_resolved_resource(
            "INVALID_RESOURCE_URI",
            "resource resolution provenance does not match the canonical request and local identity",
            path,
        ) from None

    digest_valid = (
        len(returned_sha256) == 64
        and returned_sha256 == returned_sha256.lower()
        and all(character in "0123456789abcdef" for character in returned_sha256)
        and (expected_sha256 is None or returned_sha256 == expected_sha256.lower())
    )
    if not digest_valid:
        returned_requested = None
        returned_resolved = None
        local_path = None
        returned_sha256 = None
        raise _invalid_resolved_resource(
            "INVALID_RESOURCE_DIGEST",
            "resolver result SHA-256 must be canonical and match the requested digest",
            path,
        ) from None
    return ResolvedResource(
        requested_uri=canonical_returned_request,
        resolved_uri=canonical_returned_resolution,
        local_path=local_path,
        sha256=returned_sha256,
        cache_hit=cache_hit,
    )


def _verify_registry_resource_bytes(resource: ResolvedResource, *, path: str) -> None:
    try:
        actual_sha256 = file_sha256(resource.local_path)
    except (OSError, TypeError, ValueError):
        raise ConfigCompileError(
            [
                Diagnostic(
                    code="REGISTRY_RESOURCE_READ_FAILED",
                    message="registry or manifest resource cannot be hashed safely",
                    path=path,
                )
            ]
        ) from None
    if actual_sha256 != resource.sha256:
        raise ConfigCompileError(
            [
                Diagnostic(
                    code="RESOURCE_DIGEST_MISMATCH",
                    message="resolved registry resource bytes do not match the declared SHA-256",
                    path=path,
                )
            ]
        )


def _invalid_resolved_resource(code: str, message: str, path: str) -> ConfigCompileError:
    return ConfigCompileError(
        [
            Diagnostic(
                code=code,
                message=message,
                path=path,
                actual=_INVALID_RESOURCE_URI_ACTUAL if code == "INVALID_RESOURCE_URI" else None,
            )
        ]
    )


def _reject_nested_use(value: Any, diagnostics: list[Diagnostic], *, path: str) -> None:
    if isinstance(value, dict):
        for key, item in value.items():
            child = f"{path}.{key}"
            if key == "use":
                diagnostics.append(
                    Diagnostic(
                        code="RECURSIVE_COMPONENT_FORBIDDEN",
                        message="component manifests are leaves and cannot use another FastSim component",
                        path=child,
                    )
                )
            _reject_nested_use(item, diagnostics, path=child)
    elif isinstance(value, list):
        for index, item in enumerate(value):
            _reject_nested_use(item, diagnostics, path=f"{path}.{index}")


def _validate_component_semantics(kind: str, semantics: dict[str, Any], diagnostics: list[Diagnostic]) -> None:
    _validate_planning_frames(semantics, diagnostics, path="semantics")
    _validate_composite_scene_semantics(kind, semantics, diagnostics)
    _validate_embedded_entity_binding(kind, semantics, diagnostics)
    if kind == "sensor":
        _validate_sensor_semantics(semantics, diagnostics)
        return
    if kind == "plugin":
        plugin = semantics.get("plugin", {})
        validate_plugin_manifest_v2_semantics(
            plugin,
            path="semantics.plugin",
            diagnostics=diagnostics,
        )
        return
    if kind in {CONFIG_COMPONENT_KIND, CONFIG_PRESET_KIND}:
        validate_config_component_manifest_semantics(kind, semantics, diagnostics)
        return
    if kind not in {"articulation", "robot"}:
        return
    declared: dict[str, set[str]] = {}
    for field in ("joints", "links", "frames"):
        if field not in semantics:
            declared[field] = set()
            continue
        value = semantics[field]
        if not isinstance(value, list) or any(not isinstance(item, str) or not item for item in value):
            diagnostics.append(
                Diagnostic(
                    code="INVALID_COMPONENT_SEMANTICS",
                    message=f"semantics.{field} must be a list of non-empty strings",
                    path=f"semantics.{field}",
                )
            )
            declared[field] = set()
            continue
        if len(value) != len(set(value)):
            diagnostics.append(
                Diagnostic(
                    code="DUPLICATE_COMPONENT_SEMANTIC",
                    message=f"semantics.{field} contains duplicate names",
                    path=f"semantics.{field}",
                )
            )
        declared[field] = set(value)

    groups = semantics.get("groups", {})
    if not isinstance(groups, dict):
        diagnostics.append(
            Diagnostic(
                code="INVALID_COMPONENT_SEMANTICS",
                message="semantics.groups must map group names to joint-name lists",
                path="semantics.groups",
            )
        )
        return
    for group, members in groups.items():
        path = f"semantics.groups.{group}"
        if not isinstance(group, str) or not group:
            diagnostics.append(
                Diagnostic(
                    code="INVALID_COMPONENT_SEMANTICS",
                    message="control group names must be non-empty strings",
                    path=path,
                )
            )
            continue
        if not isinstance(members, list) or any(not isinstance(item, str) or not item for item in members):
            diagnostics.append(
                Diagnostic(
                    code="INVALID_COMPONENT_SEMANTICS",
                    message="control group members must be joint-name strings",
                    path=path,
                )
            )
            continue
        if len(members) != len(set(members)):
            diagnostics.append(
                Diagnostic(
                    code="DUPLICATE_COMPONENT_SEMANTIC",
                    message="control group contains duplicate joints",
                    path=path,
                )
            )
        missing = sorted(set(members) - declared["joints"])
        if missing:
            diagnostics.append(
                Diagnostic(
                    code="COMPONENT_GROUP_JOINT_NOT_FOUND",
                    message="control group references joints absent from semantics.joints",
                    path=path,
                    actual=missing,
                    suggestions=tuple(sorted(declared["joints"])),
                )
            )
    _validate_embedded_base_joints(semantics, groups, diagnostics)


def _validate_composite_scene_semantics(
    kind: str,
    semantics: dict[str, Any],
    diagnostics: list[Diagnostic],
) -> None:
    marker = semantics.get("composite")
    if marker is None:
        return
    path = "semantics.composite"
    if kind != "environment":
        diagnostics.append(
            Diagnostic(
                code="COMPOSITE_SCENE_KIND_REQUIRED",
                message="composite semantics are only valid for an environment component",
                path=path,
            )
        )
        return
    if (
        not isinstance(marker, dict)
        or "schema" not in marker
        or set(marker) - _COMPOSITE_SCENE_FIELDS
        or marker.get("schema") != _COMPOSITE_SCENE_SCHEMA
        or marker.get("unbound_rigid_mode", "authored") not in _COMPOSITE_UNBOUND_RIGID_MODES
    ):
        diagnostics.append(
            Diagnostic(
                code="INVALID_COMPOSITE_SCENE_SEMANTICS",
                message=(
                    f"composite must use schema: {_COMPOSITE_SCENE_SCHEMA} and may set "
                    "unbound_rigid_mode to authored, kinematic, or static"
                ),
                path=path,
            )
        )


def _validate_embedded_entity_binding(
    kind: str,
    semantics: dict[str, Any],
    diagnostics: list[Diagnostic],
) -> None:
    binding = semantics.get("embedded_binding")
    if binding is None:
        return
    path = "semantics.embedded_binding"
    if kind not in {"object", "articulation", "robot"}:
        diagnostics.append(
            Diagnostic(
                code="EMBEDDED_ARTICULATION_KIND_REQUIRED",
                message="embedded_binding is only valid for object, articulation or robot components",
                path=path,
            )
        )
        return
    expected_fields = {
        "schema",
        "container_entity_id",
        "root_body_prim_path",
        "link_prims",
        "joint_prims",
    }
    if not isinstance(binding, dict) or set(binding) != expected_fields:
        diagnostics.append(
            Diagnostic(
                code="INVALID_EMBEDDED_ENTITY_BINDING",
                message=(
                    "embedded_binding must contain schema, container_entity_id, root_body_prim_path, "
                    "link_prims, and joint_prims"
                ),
                path=path,
            )
        )
        return
    if binding.get("schema") != _EMBEDDED_ENTITY_BINDING_SCHEMA:
        diagnostics.append(
            Diagnostic(
                code="UNSUPPORTED_EMBEDDED_ENTITY_BINDING_SCHEMA",
                message=f"embedded binding schema must be {_EMBEDDED_ENTITY_BINDING_SCHEMA!r}",
                path=f"{path}.schema",
                actual=binding.get("schema"),
            )
        )
    container_id = binding.get("container_entity_id")
    if not isinstance(container_id, str) or _PLANNING_FRAME_NAME_RE.fullmatch(container_id) is None:
        diagnostics.append(
            Diagnostic(
                code="INVALID_EMBEDDED_ENTITY_CONTAINER",
                message="container_entity_id must be a stable entity identifier",
                path=f"{path}.container_entity_id",
            )
        )
    root_path = binding.get("root_body_prim_path")
    if not _relative_composed_prim_path(root_path):
        diagnostics.append(
            Diagnostic(
                code="INVALID_EMBEDDED_PRIM_PATH",
                message="root_body_prim_path must be a traversal-free container-relative Prim path",
                path=f"{path}.root_body_prim_path",
            )
        )
    link_paths = _validate_embedded_prim_bindings(
        binding.get("link_prims"),
        expected_names=semantics.get("links"),
        path=f"{path}.link_prims",
        diagnostics=diagnostics,
    )
    if kind == "object" and (len(link_paths) != 1 or semantics.get("joints", []) != []):
        diagnostics.append(
            Diagnostic(
                code="INVALID_EMBEDDED_RIGID_BODY",
                message="embedded object requires exactly one link and no joints",
                path=path,
            )
        )
    joint_paths = _validate_embedded_prim_bindings(
        binding.get("joint_prims"),
        expected_names=semantics.get("joints", [] if kind == "object" else None),
        path=f"{path}.joint_prims",
        diagnostics=diagnostics,
    )
    if isinstance(root_path, str) and root_path not in link_paths:
        diagnostics.append(
            Diagnostic(
                code="EMBEDDED_ROOT_BODY_NOT_BOUND",
                message="root_body_prim_path must match one link_prims Prim path",
                path=f"{path}.root_body_prim_path",
            )
        )
    overlap = sorted(set(link_paths) & set(joint_paths))
    if overlap:
        diagnostics.append(
            Diagnostic(
                code="DUPLICATE_EMBEDDED_PRIM_PATH",
                message="link and joint Prim paths must be disjoint",
                path=path,
                actual=overlap,
            )
        )


def _validate_embedded_prim_bindings(
    value: object,
    *,
    expected_names: object,
    path: str,
    diagnostics: list[Diagnostic],
) -> tuple[str, ...]:
    if not isinstance(value, list) or not isinstance(expected_names, list) or len(value) != len(expected_names):
        diagnostics.append(
            Diagnostic(
                code="INVALID_EMBEDDED_PRIM_BINDINGS",
                message="Prim bindings must be an ordered list matching the declared semantic names",
                path=path,
            )
        )
        return ()
    names: list[str] = []
    prim_paths: list[str] = []
    for index, item in enumerate(value):
        item_path = f"{path}.{index}"
        if not isinstance(item, dict) or set(item) != {"name", "prim_path"}:
            diagnostics.append(
                Diagnostic(
                    code="INVALID_EMBEDDED_PRIM_BINDING",
                    message="each Prim binding must contain only name and prim_path",
                    path=item_path,
                )
            )
            continue
        name = item.get("name")
        prim_path = item.get("prim_path")
        if not isinstance(name, str) or _EMBEDDED_LOGICAL_NAME_RE.fullmatch(name) is None:
            diagnostics.append(
                Diagnostic(
                    code="INVALID_EMBEDDED_PRIM_BINDING",
                    message="Prim binding name must be a canonical logical identifier",
                    path=f"{item_path}.name",
                )
            )
        else:
            names.append(name)
        if not _relative_composed_prim_path(prim_path):
            diagnostics.append(
                Diagnostic(
                    code="INVALID_EMBEDDED_PRIM_PATH",
                    message="prim_path must be a traversal-free container-relative Prim path",
                    path=f"{item_path}.prim_path",
                )
            )
        elif isinstance(prim_path, str):
            prim_paths.append(prim_path)
    if names != expected_names:
        diagnostics.append(
            Diagnostic(
                code="EMBEDDED_PRIM_BINDING_ORDER_MISMATCH",
                message="Prim binding names and order must exactly match component semantics",
                path=path,
                expected=expected_names,
                actual=names,
            )
        )
    if len(names) != len(set(names)) or len(prim_paths) != len(set(prim_paths)):
        diagnostics.append(
            Diagnostic(
                code="DUPLICATE_EMBEDDED_PRIM_BINDING",
                message="Prim binding names and paths must be unique",
                path=path,
            )
        )
    return tuple(prim_paths)


def _relative_composed_prim_path(value: object) -> bool:
    if not isinstance(value, str) or not value or value.startswith("/") or value.endswith("/") or "\\" in value:
        return False
    return all(_EMBEDDED_PRIM_SEGMENT_RE.fullmatch(part) is not None for part in value.split("/"))


def _validate_embedded_base_joints(
    semantics: dict[str, Any],
    groups: dict[str, Any],
    diagnostics: list[Diagnostic],
) -> None:
    raw = semantics.get("embedded_base_joints")
    if raw is None:
        return
    path = "semantics.embedded_base_joints"
    if not isinstance(raw, dict) or set(raw) != {"declaration_id", "group", "supported_models"}:
        diagnostics.append(
            Diagnostic(
                code="INVALID_EMBEDDED_BASE_JOINTS",
                message="embedded_base_joints must contain declaration_id, group, and supported_models",
                path=path,
            )
        )
        return
    declaration_id = raw["declaration_id"]
    group = raw["group"]
    models = raw["supported_models"]
    if not isinstance(declaration_id, str) or _PLANNING_FRAME_NAME_RE.fullmatch(declaration_id) is None:
        diagnostics.append(
            Diagnostic(
                code="INVALID_EMBEDDED_BASE_JOINTS",
                message="embedded base declaration_id must be a stable identifier",
                path=f"{path}.declaration_id",
            )
        )
    members = groups.get(group) if isinstance(group, str) else None
    if not isinstance(group, str) or _PLANNING_FRAME_NAME_RE.fullmatch(group) is None or not isinstance(members, list):
        diagnostics.append(
            Diagnostic(
                code="INVALID_EMBEDDED_BASE_JOINTS",
                message="embedded base group must name a declared control group",
                path=f"{path}.group",
            )
        )
        members = None
    elif len(members) != 3:
        diagnostics.append(
            Diagnostic(
                code="INVALID_EMBEDDED_BASE_JOINTS",
                message="embedded base group must contain exactly three physical joints",
                path=f"semantics.groups.{group}",
            )
        )
    units = semantics.get("joint_units")
    if isinstance(members, list) and (
        not isinstance(units, dict) or tuple(units.get(member) for member in members) != ("m", "m", "rad")
    ):
        diagnostics.append(
            Diagnostic(
                code="INVALID_EMBEDDED_BASE_JOINTS",
                message="embedded base group joint units must be exactly m, m, rad in group order",
                path="semantics.joint_units",
            )
        )
    allowed_models = {"ackermann", "differential_drive", "holonomic"}
    if (
        not isinstance(models, list)
        or not models
        or any(not isinstance(model, str) or model not in allowed_models for model in models)
        or len(set(models)) != len(models)
        or models != sorted(models)
    ):
        diagnostics.append(
            Diagnostic(
                code="INVALID_EMBEDDED_BASE_JOINTS",
                message="supported_models must be a sorted unique list of known base kinematic models",
                path=f"{path}.supported_models",
            )
        )


def _validate_planning_frames(
    semantics: dict[str, Any],
    diagnostics: list[Diagnostic],
    *,
    path: str,
) -> None:
    if "planning_frames" not in semantics:
        return
    planning_frames = semantics["planning_frames"]
    root_path = f"{path}.planning_frames"
    if type(planning_frames) is not dict:
        diagnostics.append(
            Diagnostic(
                code="INVALID_PLANNING_FRAMES",
                message="planning_frames must be an exact mapping",
                path=root_path,
            )
        )
        return
    _planning_frame_exact_fields(
        planning_frames,
        {"entries", "schema"},
        root_path,
        diagnostics,
    )
    if planning_frames.get("schema") != _PLANNING_FRAMES_SCHEMA:
        diagnostics.append(
            Diagnostic(
                code="UNSUPPORTED_PLANNING_FRAMES_SCHEMA",
                message=f"planning_frames.schema must be {_PLANNING_FRAMES_SCHEMA!r}",
                path=f"{root_path}.schema",
                actual=planning_frames.get("schema"),
            )
        )
    entries = planning_frames.get("entries")
    if type(entries) is not dict:
        diagnostics.append(
            Diagnostic(
                code="INVALID_PLANNING_FRAMES",
                message="planning_frames.entries must be an exact mapping",
                path=f"{root_path}.entries",
            )
        )
        return
    if len(entries) > _MAX_PLANNING_FRAME_ENTRIES:
        diagnostics.append(
            Diagnostic(
                code="PLANNING_FRAME_LIMIT_EXCEEDED",
                message=f"planning_frames.entries may contain at most {_MAX_PLANNING_FRAME_ENTRIES} entries",
                path=f"{root_path}.entries",
            )
        )
        return
    links = _validate_planning_name_declarations(
        semantics,
        "links",
        diagnostics,
        path=path,
    )
    joints = _validate_planning_name_declarations(
        semantics,
        "joints",
        diagnostics,
        path=path,
    )
    for name, entry in entries.items():
        entry_path = f"{root_path}.entries.{name}"
        if not _planning_frame_text(name, identifier=True):
            diagnostics.append(
                Diagnostic(
                    code="INVALID_PLANNING_FRAME_NAME",
                    message="planning frame names must be bounded stable ASCII identifiers",
                    path=entry_path,
                )
            )
        if type(entry) is not dict:
            diagnostics.append(
                Diagnostic(
                    code="INVALID_PLANNING_FRAME_ENTRY",
                    message="planning frame entries must be exact mappings",
                    path=entry_path,
                )
            )
            continue
        _planning_frame_exact_fields(entry, {"kind", "owner_link", "source"}, entry_path, diagnostics)
        kind_value = entry.get("kind")
        if type(kind_value) is not str or kind_value not in _PLANNING_FRAME_KINDS:
            diagnostics.append(
                Diagnostic(
                    code="INVALID_PLANNING_FRAME_KIND",
                    message="planning frame kind must be ee, tool, sensor, or reference",
                    path=f"{entry_path}.kind",
                    actual=kind_value,
                )
            )
        owner = entry.get("owner_link")
        if owner is not None:
            if not _planning_frame_text(owner):
                diagnostics.append(
                    Diagnostic(
                        code="INVALID_PLANNING_FRAME_OWNER",
                        message="planning frame owner_link must be null or bounded portable text",
                        path=f"{entry_path}.owner_link",
                    )
                )
            elif owner not in links:
                diagnostics.append(
                    Diagnostic(
                        code="PLANNING_FRAME_OWNER_NOT_FOUND",
                        message="planning frame owner_link is absent from semantics.links",
                        path=f"{entry_path}.owner_link",
                        actual=owner,
                        suggestions=tuple(sorted(links)),
                    )
                )
        _validate_planning_frame_source(
            entry.get("source"),
            diagnostics,
            path=f"{entry_path}.source",
            links=links,
            joints=joints,
        )


def _validate_variant_planning_frames(
    kind: str,
    base_semantics: dict[str, Any],
    variant_semantics: dict[str, Any],
    diagnostics: list[Diagnostic],
    *,
    path: str,
) -> None:
    del kind  # Planning-frame intent is physical and independent of component morphology.
    has_override = "planning_frames" in variant_semantics
    changes_declarations = "links" in variant_semantics or "joints" in variant_semantics
    if not has_override and not changes_declarations:
        return
    root_path = f"{path}.planning_frames"
    base = base_semantics.get("planning_frames")
    if type(base) is not dict or type(base.get("entries")) is not dict:
        if has_override:
            diagnostics.append(
                Diagnostic(
                    code="PLANNING_FRAME_VARIANT_INTENT_FORBIDDEN",
                    message="a variant cannot introduce planning frame intent absent from base semantics",
                    path=root_path,
                )
            )
        return

    selected_links = _selected_variant_planning_names(
        base_semantics,
        variant_semantics,
        "links",
        diagnostics,
        path=path,
    )
    selected_joints = _selected_variant_planning_names(
        base_semantics,
        variant_semantics,
        "joints",
        diagnostics,
        path=path,
    )
    base_entries = cast(dict[str, Any], base["entries"])
    overridden_sources: set[str] = set()

    if not has_override:
        _validate_variant_inherited_planning_frame_closure(
            base_entries,
            selected_links,
            selected_joints,
            overridden_sources,
            diagnostics,
            root_path=root_path,
            validate_owners="links" in variant_semantics,
            validate_sources=changes_declarations,
        )
        return

    override = variant_semantics["planning_frames"]
    if type(override) is not dict:
        diagnostics.append(
            Diagnostic(
                code="INVALID_PLANNING_FRAMES",
                message="variant planning_frames must be an exact mapping",
                path=root_path,
            )
        )
        return
    _planning_frame_exact_fields(override, {"entries"}, root_path, diagnostics)
    entries = override.get("entries")
    if type(entries) is not dict:
        diagnostics.append(
            Diagnostic(
                code="INVALID_PLANNING_FRAMES",
                message="variant planning_frames.entries must be an exact mapping",
                path=f"{root_path}.entries",
            )
        )
        return
    if len(entries) > _MAX_PLANNING_FRAME_ENTRIES:
        diagnostics.append(
            Diagnostic(
                code="PLANNING_FRAME_LIMIT_EXCEEDED",
                message=f"planning_frames.entries may contain at most {_MAX_PLANNING_FRAME_ENTRIES} entries",
                path=f"{root_path}.entries",
            )
        )
        return
    for name, entry in entries.items():
        entry_path = f"{root_path}.entries.{name}"
        if name not in base_entries:
            diagnostics.append(
                Diagnostic(
                    code="PLANNING_FRAME_VARIANT_INTENT_FORBIDDEN",
                    message="a variant cannot add or rename a planning frame",
                    path=entry_path,
                )
            )
        if type(entry) is not dict:
            diagnostics.append(
                Diagnostic(
                    code="INVALID_PLANNING_FRAME_ENTRY",
                    message="variant planning frame entries must be exact mappings",
                    path=entry_path,
                )
            )
            continue
        _planning_frame_exact_fields(entry, {"source"}, entry_path, diagnostics)
        if name in base_entries:
            overridden_sources.add(name)
        _validate_planning_frame_source(
            entry.get("source"),
            diagnostics,
            path=f"{entry_path}.source",
            links=selected_links,
            joints=selected_joints,
        )
    _validate_variant_inherited_planning_frame_closure(
        base_entries,
        selected_links,
        selected_joints,
        overridden_sources,
        diagnostics,
        root_path=root_path,
        validate_owners="links" in variant_semantics,
        validate_sources=changes_declarations,
    )


def _validate_variant_inherited_planning_frame_closure(
    base_entries: dict[str, Any],
    links: set[str],
    joints: set[str],
    overridden_sources: set[str],
    diagnostics: list[Diagnostic],
    *,
    root_path: str,
    validate_owners: bool,
    validate_sources: bool,
) -> None:
    for name, entry in base_entries.items():
        if type(entry) is not dict:
            continue
        entry_path = f"{root_path}.entries.{name}"
        owner = entry.get("owner_link")
        if validate_owners and type(owner) is str and _planning_frame_text(owner) and owner not in links:
            diagnostics.append(
                Diagnostic(
                    code="PLANNING_FRAME_OWNER_NOT_FOUND",
                    message="planning frame owner_link is absent from the selected variant semantics.links",
                    path=f"{entry_path}.owner_link",
                    actual=owner,
                    suggestions=tuple(sorted(links)),
                )
            )
        if validate_sources and name not in overridden_sources:
            _validate_planning_frame_source(
                entry.get("source"),
                diagnostics,
                path=f"{entry_path}.source",
                links=links,
                joints=joints,
            )


def _validate_planning_frame_source(
    source: object,
    diagnostics: list[Diagnostic],
    *,
    path: str,
    links: set[str],
    joints: set[str],
) -> None:
    if type(source) is not dict:
        diagnostics.append(
            Diagnostic(
                code="INVALID_PLANNING_FRAME_SOURCE",
                message="planning frame source must be an exact mapping",
                path=path,
            )
        )
        return
    _planning_frame_exact_fields(source, {"kind", "name"}, path, diagnostics)
    source_kind = source.get("kind")
    if type(source_kind) is not str or source_kind not in _PLANNING_FRAME_SOURCE_KINDS:
        diagnostics.append(
            Diagnostic(
                code="INVALID_PLANNING_FRAME_SOURCE_KIND",
                message="planning frame source.kind must be link, joint, or native_named",
                path=f"{path}.kind",
                actual=source_kind,
            )
        )
    source_name = source.get("name")
    if not _planning_frame_text(source_name):
        diagnostics.append(
            Diagnostic(
                code="INVALID_PLANNING_FRAME_SOURCE_NAME",
                message="planning frame source.name must be bounded portable text",
                path=f"{path}.name",
            )
        )
        return
    assert type(source_name) is str
    declared = links if source_kind == "link" else joints if source_kind == "joint" else None
    if declared is not None and source_name not in declared:
        diagnostics.append(
            Diagnostic(
                code="PLANNING_FRAME_SOURCE_NOT_FOUND",
                message=f"planning frame {source_kind} source is absent from semantics.{source_kind}s",
                path=f"{path}.name",
                actual=source_name,
                suggestions=tuple(sorted(declared)),
            )
        )


def _planning_frame_exact_fields(
    value: dict[str, Any],
    expected: set[str],
    path: str,
    diagnostics: list[Diagnostic],
) -> None:
    unknown = sorted(set(value) - expected)
    missing = sorted(expected - set(value))
    if unknown:
        diagnostics.append(
            Diagnostic(
                code="UNKNOWN_PLANNING_FRAME_FIELD",
                message=f"unknown planning frame fields: {', '.join(unknown)}",
                path=path,
            )
        )
    if missing:
        diagnostics.append(
            Diagnostic(
                code="MISSING_PLANNING_FRAME_FIELD",
                message=f"missing planning frame fields: {', '.join(missing)}",
                path=path,
            )
        )


def _planning_frame_text(value: object, *, identifier: bool = False) -> bool:
    if type(value) is not str or not value or "\x00" in value or len(value) > _MAX_PLANNING_FRAME_TEXT_CODEPOINTS:
        return False
    if any(0xD800 <= ord(character) <= 0xDFFF for character in value):
        return False
    try:
        encoded = value.encode("utf-8")
    except UnicodeEncodeError:
        return False
    byte_limit = _MAX_PLANNING_FRAME_NAME_BYTES if identifier else _MAX_PLANNING_FRAME_TEXT_BYTES
    return len(encoded) <= byte_limit and (not identifier or _PLANNING_FRAME_NAME_RE.fullmatch(value) is not None)


def _validate_planning_name_declarations(
    semantics: dict[str, Any],
    field: str,
    diagnostics: list[Diagnostic],
    *,
    path: str,
) -> set[str]:
    if field not in semantics:
        return set()
    value = semantics[field]
    field_path = f"{path}.{field}"
    if type(value) is not list:
        diagnostics.append(
            Diagnostic(
                code="INVALID_PLANNING_FRAME_DECLARATIONS",
                message=f"{field_path} must be an exact list when planning_frames is declared",
                path=field_path,
            )
        )
        return set()
    if len(value) > _MAX_PLANNING_FRAME_ENTRIES:
        diagnostics.append(
            Diagnostic(
                code="PLANNING_FRAME_DECLARATION_LIMIT_EXCEEDED",
                message=f"{field_path} may contain at most {_MAX_PLANNING_FRAME_ENTRIES} entries",
                path=field_path,
            )
        )
        return set()

    result: list[str] = []
    for index, item in enumerate(value):
        if not _planning_frame_text(item):
            diagnostics.append(
                Diagnostic(
                    code="INVALID_PLANNING_FRAME_DECLARATION_NAME",
                    message="planning link and joint declarations must be bounded portable text",
                    path=f"{field_path}.{index}",
                )
            )
            continue
        assert type(item) is str
        result.append(item)
    if len(result) != len(set(result)):
        diagnostics.append(
            Diagnostic(
                code="DUPLICATE_PLANNING_FRAME_DECLARATION",
                message=f"{field_path} must not contain duplicate names when planning_frames is declared",
                path=field_path,
            )
        )
    return set(result)


def _selected_variant_planning_names(
    base_semantics: dict[str, Any],
    variant_semantics: dict[str, Any],
    field: str,
    diagnostics: list[Diagnostic],
    *,
    path: str,
) -> set[str]:
    if field in variant_semantics:
        return _validate_planning_name_declarations(
            variant_semantics,
            field,
            diagnostics,
            path=path,
        )
    return _declared_planning_names(base_semantics.get(field))


def _declared_planning_names(value: object) -> set[str]:
    if type(value) is not list or len(value) > _MAX_PLANNING_FRAME_ENTRIES:
        return set()
    return {item for item in value if type(item) is str and _planning_frame_text(item)}


def validate_component_semantics(
    kind: str,
    semantics: dict[str, Any],
    *,
    path: str,
    diagnostics: list[Diagnostic],
) -> None:
    """Apply registered-component semantic rules to an inline definition."""

    local: list[Diagnostic] = []
    _validate_component_semantics(kind, semantics, local)
    diagnostics.extend(
        Diagnostic(
            code=item.code,
            message=item.message,
            path=f"{path}.{item.path}" if item.path else path,
            expected=item.expected,
            actual=item.actual,
            suggestions=item.suggestions,
        )
        for item in local
    )


def _validate_sensor_semantics(semantics: dict[str, Any], diagnostics: list[Diagnostic]) -> None:
    channels = semantics.get("channels")
    if channels is None:
        return
    if not isinstance(channels, dict):
        diagnostics.append(
            Diagnostic(
                code="INVALID_SENSOR_SEMANTICS",
                message="semantics.channels must map channel names to descriptors",
                path="semantics.channels",
            )
        )
        return
    for name, descriptor in channels.items():
        path = f"semantics.channels.{name}"
        if not isinstance(name, str) or not name or not isinstance(descriptor, dict):
            diagnostics.append(
                Diagnostic(
                    code="INVALID_SENSOR_SEMANTICS",
                    message="sensor channels require non-empty names and descriptor mappings",
                    path=path,
                )
            )
            continue
        for field in ("dtype", "frame", "unit"):
            if not isinstance(descriptor.get(field), str) or not descriptor[field]:
                diagnostics.append(
                    Diagnostic(
                        code="INVALID_SENSOR_SEMANTICS",
                        message=f"sensor channel requires non-empty {field}",
                        path=f"{path}.{field}",
                    )
                )
        shape = descriptor.get("shape")
        if (
            not isinstance(shape, list)
            or not shape
            or any(not isinstance(size, int) or isinstance(size, bool) or size <= 0 for size in shape)
        ):
            diagnostics.append(
                Diagnostic(
                    code="INVALID_SENSOR_SEMANTICS",
                    message="sensor channel shape must contain positive integer dimensions",
                    path=f"{path}.shape",
                )
            )


def _string_tuple(value: Any, path: str, diagnostics: list[Diagnostic]) -> tuple[str, ...]:
    if not isinstance(value, list) or any(not isinstance(item, str) or not item for item in value):
        diagnostics.append(
            Diagnostic(code="STRING_LIST_REQUIRED", message="value must be a list of strings", path=path)
        )
        return ()
    if len(set(value)) != len(value):
        diagnostics.append(Diagnostic(code="DUPLICATE_LIST_VALUE", message="list values must be unique", path=path))
    return tuple(sorted(set(value)))


def _mapping(value: Any, path: str, diagnostics: list[Diagnostic]) -> dict[str, Any]:
    if not isinstance(value, dict):
        diagnostics.append(Diagnostic(code="MAPPING_REQUIRED", message="value must be a mapping", path=path))
        return {}
    return value


def _validate_resources(value: Any, path: str, diagnostics: list[Diagnostic]) -> None:
    if not isinstance(value, dict):
        diagnostics.append(
            Diagnostic(code="RESOURCE_MAPPING_REQUIRED", message="resources must be a mapping", path=path)
        )
        return
    for name, resource in value.items():
        resource_path = f"{path}.{name}"
        if not isinstance(resource, dict):
            diagnostics.append(
                Diagnostic(code="INVALID_RESOURCE", message="resource must be a mapping", path=resource_path)
            )
            continue
        unknown = sorted(set(resource) - {"uri", "sha256", "role", "format", "dependencies"})
        if unknown:
            diagnostics.append(
                Diagnostic(
                    code="UNKNOWN_RESOURCE_FIELD", message=f"unknown fields: {', '.join(unknown)}", path=resource_path
                )
            )
        uri = resource.get("uri")
        if not isinstance(uri, str):
            diagnostics.append(
                Diagnostic(code="RESOURCE_URI_REQUIRED", message="resource uri must be a string", path=resource_path)
            )
        elif not _resource_uri_is_safe(uri):
            diagnostics.append(
                Diagnostic(
                    code="INVALID_RESOURCE_URI",
                    message="resource URI is empty, malformed, contains NUL, or exceeds the portable length limit",
                    path=f"{resource_path}.uri",
                )
            )
        for field in ("sha256", "role", "format"):
            if field in resource and not isinstance(resource[field], str):
                diagnostics.append(
                    Diagnostic(
                        code="INVALID_RESOURCE_FIELD",
                        message=f"{field} must be a string",
                        path=f"{resource_path}.{field}",
                    )
                )
        if "sha256" in resource and isinstance(resource["sha256"], str) and not _is_sha256(resource["sha256"]):
            diagnostics.append(
                Diagnostic(
                    code="INVALID_RESOURCE_FIELD",
                    message="sha256 must contain exactly 64 hex digits",
                    path=f"{resource_path}.sha256",
                )
            )
    graph = validate_resource_dependency_graph(value, path=path, diagnostics=diagnostics)
    for name, dependencies in graph.items():
        resource = value.get(name)
        if isinstance(resource, dict) and "dependencies" in resource:
            resource["dependencies"] = list(dependencies)


def _revalidate_component_manifest(manifest: ComponentManifest) -> ComponentManifest:
    fields, inspection_failure = _snapshot_component_manifest_fields(manifest)
    manifest = None
    if inspection_failure is not None:
        code, message, path, actual = inspection_failure
        raise ConfigCompileError(
            [
                Diagnostic(
                    code=code,
                    message=message,
                    path=path,
                    actual=actual,
                )
            ]
        ) from None
    assert fields is not None

    diagnostics: list[Diagnostic] = []
    version = fields["version"]
    assert type(version) is dict
    version_parts = (version["major"], version["minor"], version["patch"])
    if any(type(value) is not int or value < 0 for value in version_parts):
        diagnostics.append(
            Diagnostic(
                code="INVALID_COMPONENT_MANIFEST_OBJECT",
                message="prebuilt manifest version must be a non-negative ComponentVersion",
                path="version",
            )
        )
    for field in ("identity", "kind", "source", "provider"):
        if type(fields[field]) is not str or not fields[field]:
            diagnostics.append(
                Diagnostic(
                    code="INVALID_COMPONENT_MANIFEST_OBJECT",
                    message=f"prebuilt manifest {field} must be a non-empty string",
                    path=field,
                )
            )
    if type(fields["digest"]) is not str or not _is_sha256(fields["digest"]):
        diagnostics.append(
            Diagnostic(
                code="INVALID_COMPONENT_MANIFEST_OBJECT",
                message="prebuilt manifest digest must be a lowercase or uppercase 64-hex SHA-256 string",
                path="digest",
            )
        )
    if diagnostics:
        fields = None
        raise ConfigCompileError(diagnostics)

    major, minor, patch = version_parts
    try:
        expanded = {
            "schema": PLUGIN_COMPONENT_SCHEMA if fields["kind"] == "plugin" else COMPONENT_SCHEMA,
            "id": fields["identity"],
            "version": f"{major}.{minor}.{patch}",
            "kind": fields["kind"],
            "capabilities": fields["capabilities"],
            "requires": fields["requires"],
            "defaults": fields["defaults"],
            "semantics": fields["semantics"],
            "config_schema": fields["config_schema"],
            "variants": fields["variants"],
        }
        validated = ComponentManifest.from_mapping(
            expanded,
            source=fields["source"],
            provider=fields["provider"],
        )
    except PortableValueError as exc:
        raise ConfigCompileError(
            [
                Diagnostic(
                    code=exc.code,
                    message=exc.message,
                    path=exc.path or "manifest",
                    actual=exc.actual,
                )
            ]
        ) from None
    except (RecursionError, TypeError, ValueError, OverflowError) as exc:
        raise ConfigCompileError(
            [
                Diagnostic(
                    code="INVALID_COMPONENT_MANIFEST_OBJECT",
                    message="prebuilt manifest could not be inspected safely",
                    path="manifest",
                    actual=_safe_type_name(type(exc)),
                )
            ]
        ) from None
    if fields["digest"].lower() != validated.digest:
        fields = None
        raise ConfigCompileError(
            [
                Diagnostic(
                    code="INVALID_COMPONENT_MANIFEST_DIGEST",
                    message="prebuilt manifest digest does not match its normalized content",
                    path="digest",
                )
            ]
        )
    fields = None
    return validated


def _snapshot_component_manifest_fields(
    manifest: ComponentManifest,
) -> tuple[dict[str, Any] | None, tuple[str, str, str, str | None] | None]:
    """Capture and canonicalize one nominal manifest without dynamic attribute reads."""

    captured: tuple[Any, ...] | None = None
    raw_version: Any = None
    version_parts: tuple[Any, ...] | None = None
    detached_version_parts: list[Any] | None = None
    detached_fields: list[Any] | None = None
    result: dict[str, Any] | None = None
    failure: tuple[str, str, str, str | None] | None = None
    try:
        # These are the real member descriptors installed by the two trusted
        # slotted dataclasses. Calling them directly bypasses an instance's
        # __getattribute__, forged __class__, and subclass field descriptors.
        captured = tuple(
            descriptor.__get__(manifest, ComponentManifest) for descriptor in _PREBUILT_MANIFEST_SLOT_DESCRIPTORS
        )
        raw_version = captured[1]
        version_mro, version_mro_failure = _static_type_mro(type(raw_version))
        if version_mro_failure is not None or not any(candidate is ComponentVersion for candidate in version_mro):
            raise PortableValueError(
                "INVALID_COMPONENT_MANIFEST_OBJECT",
                "prebuilt manifest version must be a non-negative ComponentVersion",
                path="version",
                actual=version_mro_failure,
            )
        version_parts = tuple(
            descriptor.__get__(raw_version, ComponentVersion) for descriptor in _COMPONENT_VERSION_SLOT_DESCRIPTORS
        )
        canonical_version = snapshot(version_parts, allow_tuples=True, allow_dataclasses=False)
        if type(canonical_version) is not list or len(canonical_version) != 3:  # pragma: no cover - trusted tuple
            raise PortableValueError(
                "INVALID_COMPONENT_MANIFEST_OBJECT",
                "prebuilt manifest could not be inspected safely",
                path="manifest",
                actual="unavailable",
            )
        detached_version_parts = canonical_version
        detached_fields = []
        for index, value in enumerate(captured):
            if index == 1:
                detached_fields.append(
                    {
                        "major": detached_version_parts[0],
                        "minor": detached_version_parts[1],
                        "patch": detached_version_parts[2],
                    }
                )
            else:
                detached_fields.append(snapshot(value, allow_tuples=True, allow_dataclasses=False))
        result = dict(zip(_PREBUILT_MANIFEST_SLOT_FIELDS, detached_fields, strict=True))
    except PortableValueError as exc:
        failure = _detached_manifest_portable_failure(exc)
    except Exception as exc:
        failure = (
            "INVALID_COMPONENT_MANIFEST_OBJECT",
            "prebuilt manifest could not be inspected safely",
            "manifest",
            _safe_type_name(type(exc)),
        )
        _discard_exception_chain(exc)
    finally:
        manifest = None
        captured = None
        raw_version = None
        version_parts = None
        detached_version_parts = None
        detached_fields = None
    return result, failure


def _detached_manifest_portable_failure(error: PortableValueError) -> tuple[str, str, str, str | None]:
    fallback = (
        "INVALID_COMPONENT_MANIFEST_OBJECT",
        "prebuilt manifest could not be inspected safely",
        "manifest",
        "unavailable",
    )
    if type(error) is PortableValueError:
        code = error.code
        message = error.message
        path = error.path or "manifest"
        actual = error.actual
        if type(code) is str and type(message) is str and type(path) is str and (actual is None or type(actual) is str):
            failure = (code, message, path, actual)
        else:  # pragma: no cover - exact PortableValueError owns these fields
            failure = fallback
    else:  # pragma: no cover - caller catches the exact public portable error
        failure = fallback
    _discard_exception_chain(error)
    return failure


def _discard_exception_chain(error: BaseException) -> None:
    try:
        error.__traceback__ = None
        error.__cause__ = None
        error.__context__ = None
    except BaseException:
        pass


def _read_registry_text(resource_path: Path, *, path: str) -> str:
    document_failure: TextDocumentError | None = None
    try:
        text = read_bounded_utf8_document(resource_path)
    except TextDocumentError as exc:
        document_failure = exc
        text = ""
    if document_failure is not None:
        code = (
            "REGISTRY_RESOURCE_READ_FAILED"
            if document_failure.code in {"PORTABLE_DOCUMENT_INVALID_UTF8", "PORTABLE_DOCUMENT_READ_FAILED"}
            else document_failure.code
        )
        message = (
            "registry or manifest resource is not readable UTF-8 text"
            if code == "REGISTRY_RESOURCE_READ_FAILED"
            else document_failure.message
        )
        raise ConfigCompileError(
            [
                Diagnostic(
                    code=code,
                    message=message,
                    path=path,
                    actual=document_failure.actual,
                )
            ]
        )
    return text


def _package_registry_error(
    code: str,
    message: str,
    path: str,
    *,
    actual: Any = None,
) -> ConfigCompileError:
    return ConfigCompileError([Diagnostic(code=code, message=message, path=path, actual=actual)])


def _record_sha256(value: Any) -> str | None:
    if not isinstance(value, str) or not value:
        return None
    try:
        decoded = base64.urlsafe_b64decode(value + "=" * (-len(value) % 4))
    except (ValueError, TypeError):
        return None
    return decoded.hex() if len(decoded) == 32 else None


def _is_sha256(value: Any) -> bool:
    return (
        isinstance(value, str)
        and len(value) == 64
        and all(character in "0123456789abcdefABCDEF" for character in value)
    )


def _resource_uri_is_safe(value: Any) -> bool:
    try:
        canonicalize_resource_uri(value, allow_local_path=True)
    except ResourceUriLexicalError:
        return False
    return True


def _local_resource_candidate(uri: str, base_dir: Path) -> Path | None:
    if not _resource_uri_is_safe(uri):
        return None
    parsed = urllib.parse.urlsplit(uri)
    if parsed.scheme == "file":
        if (parsed.netloc and parsed.hostname is None) or parsed.hostname not in {None, "localhost"}:
            return None
        candidate = Path(urllib.request.url2pathname(parsed.path))
    elif parsed.scheme:
        return None
    else:
        candidate = Path(uri)
        if not candidate.is_absolute():
            candidate = base_dir / candidate
    try:
        return Path(os.path.abspath(candidate))
    except (OSError, TypeError, ValueError):
        return None


def _join_resource_uri(owner: str | None, resource: str) -> str | None:
    try:
        canonical_resource = canonicalize_resource_uri(resource, allow_local_path=True)
        if owner is None or urllib.parse.urlsplit(canonical_resource).scheme:
            return canonical_resource
        canonical_owner = canonicalize_resource_uri(owner, allow_local_path=True)
        owner_parts = urllib.parse.urlsplit(canonical_owner)
        joined = (
            urllib.parse.urljoin(canonical_owner, canonical_resource)
            if owner_parts.scheme in {"http", "https"}
            else canonical_resource
        )
        return canonicalize_resource_uri(joined, allow_local_path=True)
    except ResourceUriLexicalError:
        return None


def _sanitize_audit_source(value: str) -> str:
    if not isinstance(value, str) or not value or "\0" in value or len(value) > _MAX_RESOURCE_URI_CHARACTERS:
        raise ConfigCompileError(
            [
                Diagnostic(
                    code="INVALID_MANIFEST_SOURCE",
                    message="manifest source must be a non-empty portable string of at most 2048 characters",
                    path="source",
                )
            ]
        )
    try:
        parsed = urllib.parse.urlsplit(value)
        _ = parsed.port
        if parsed.scheme and not _is_windows_drive_path(value):
            return sanitize_uri(value)
    except (TypeError, ValueError):
        raise ConfigCompileError(
            [Diagnostic(code="INVALID_MANIFEST_SOURCE", message="manifest source is malformed", path="source")]
        ) from None
    return value


def _is_windows_drive_path(value: str) -> bool:
    return len(value) >= 3 and value[0].isalpha() and value[1] == ":" and value[2] in {"/", "\\"}


def _nearest(identity: str, releases: dict[str, Any]) -> list[str]:
    import difflib

    return difflib.get_close_matches(identity, sorted(releases), n=3, cutoff=0.35)


__all__ = (
    "COMPONENT_SCHEMA",
    "PLUGIN_COMPONENT_SCHEMA",
    "PROJECT_SCHEMA",
    "REGISTRY_INDEX_SCHEMA",
    "ComponentManifest",
    "ComponentRegistry",
    "ManifestSelection",
    "validate_component_semantics",
)
