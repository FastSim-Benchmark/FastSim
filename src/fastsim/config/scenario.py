"""Scenario authoring, inline-resource, and materialization primitives.

This module deliberately contains the Scenario-specific machinery so the Run
compiler remains an orchestrator rather than becoming the schema itself.
"""

from __future__ import annotations

import copy
import re
import urllib.parse
from collections.abc import Mapping
from pathlib import Path
from typing import Any, Protocol

from fastsim.assets import ResolvedResource, ResourceResolver, sanitize_uri
from fastsim.assets.resolver import _canonicalize_resource_uri, _resource_uri_is_canonical
from fastsim.diagnostics import ConfigCompileError, Diagnostic
from fastsim.plan import CompiledRun, FrozenDict, ResolvedComponent, ResourceRecord, content_digest, freeze, thaw
from fastsim.plan.immutable import _safe_type_name
from fastsim.plan.models import plugin_records_to_dict

from .ingress import _detach_config_source, _resolve_config_path

SCENARIO_PLAN_SCHEMA = "fastsim-scenario-plan/1"
SCENARIO_FIELDS = frozenset({"scene", "behavior", "evaluation"})
SCENARIO_ENTITY_GROUPS = frozenset(
    {"environment", "objects", "articulations", "robots", "deformables", "fluids", "sensors", "lights"}
)

_ASSET_FIELDS = frozenset(
    {
        "uri",
        "format",
        "sha256",
        "resources",
        "capabilities",
        "requires",
        "semantics",
        "params_schema",
    }
)
_ASSET_SHORT_SOURCE_FIELDS = frozenset({"uri", "format", "sha256"})
_ASSET_RESOURCE_FIELDS = frozenset({"uri", "format", "role", "sha256", "dependencies"})
_FORMAT_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9+._-]{0,63}(?:/[A-Za-z0-9][A-Za-z0-9+._-]{0,63})?$")
_SHA256_RE = re.compile(r"^[0-9a-fA-F]{64}$")


class ResourceResolveFn(Protocol):
    """Registry-aware resource resolver used by referenced Scenarios."""

    def __call__(
        self,
        uri: str,
        *,
        base_dir: Path,
        expected_sha256: str | None,
    ) -> ResolvedResource: ...


def validate_resource_dependency_graph(
    resources: dict[str, Any],
    *,
    path: str,
    diagnostics: list[Diagnostic],
) -> dict[str, tuple[str, ...]]:
    """Validate and canonicalize one component-local resource DAG.

    Dependencies name sibling resources.  Empty/missing declarations retain the
    pre-DAG component meaning, while a declared graph is sorted before entering
    the immutable Plan and Core BuildResourceManifest.
    """

    graph: dict[str, tuple[str, ...]] = {}
    names = {name for name in resources if isinstance(name, str) and name}
    for name, resource in sorted(resources.items(), key=lambda item: str(item[0])):
        if not isinstance(name, str) or not name or not isinstance(resource, dict):
            continue
        raw_dependencies = resource.get("dependencies", [])
        dependency_path = f"{path}.{name}.dependencies"
        if not isinstance(raw_dependencies, list) or any(
            not isinstance(item, str) or not item for item in raw_dependencies
        ):
            diagnostics.append(
                Diagnostic(
                    code="INVALID_RESOURCE_DEPENDENCIES",
                    message="dependencies must be a list of non-empty sibling resource names",
                    path=dependency_path,
                )
            )
            graph[name] = ()
            continue
        if len(raw_dependencies) != len(set(raw_dependencies)):
            diagnostics.append(
                Diagnostic(
                    code="DUPLICATE_RESOURCE_DEPENDENCY",
                    message="dependencies must not contain duplicate resource names",
                    path=dependency_path,
                )
            )
        missing = sorted(set(raw_dependencies) - names)
        if missing:
            diagnostics.append(
                Diagnostic(
                    code="RESOURCE_DEPENDENCY_NOT_FOUND",
                    message="dependencies must name resources in the same component variant",
                    path=dependency_path,
                    actual=missing,
                    suggestions=tuple(sorted(names)),
                )
            )
        graph[name] = tuple(sorted(set(raw_dependencies)))

    state: dict[str, int] = {}

    def visit(name: str, ancestry: tuple[str, ...]) -> None:
        marker = state.get(name, 0)
        if marker == 2:
            return
        if marker == 1:
            cycle_start = ancestry.index(name) if name in ancestry else 0
            cycle = (*ancestry[cycle_start:], name)
            diagnostics.append(
                Diagnostic(
                    code="RESOURCE_DEPENDENCY_CYCLE",
                    message="resource dependencies must form an acyclic graph",
                    path=f"{path}.{name}.dependencies",
                    actual=list(cycle),
                )
            )
            return
        state[name] = 1
        for dependency in graph.get(name, ()):
            if dependency in graph:
                visit(dependency, (*ancestry, name))
        state[name] = 2

    for resource_name in sorted(graph):
        visit(resource_name, ())
    return graph


def validate_scenario_manifest_contract(
    *,
    kind: str,
    defaults: dict[str, Any],
    variants: dict[str, Any],
    diagnostics: list[Diagnostic],
) -> None:
    """Validate the special non-recursive Scenario component envelope."""

    if kind != "scenario":
        return
    for variant_name in variants:
        if variant_name != "*":
            diagnostics.append(
                Diagnostic(
                    code="SCENARIO_BACKEND_VARIANT_FORBIDDEN",
                    message="Scenario components accept only the backend-neutral '*' variant",
                    path=f"variants.{variant_name}",
                    actual=variant_name,
                )
            )
    neutral = variants.get("*")
    if isinstance(neutral, dict) and "defaults" in neutral:
        diagnostics.append(
            Diagnostic(
                code="SCENARIO_VARIANT_DEFAULTS_FORBIDDEN",
                message="Scenario content belongs only in manifest defaults",
                path="variants.*.defaults",
            )
        )
    validate_scenario_body(defaults, path="defaults", diagnostics=diagnostics, manifest=True)


def validate_scenario_body(
    value: Any,
    *,
    path: str,
    diagnostics: list[Diagnostic],
    manifest: bool = False,
) -> dict[str, Any] | None:
    """Validate one expanded Scenario body without interpreting opaque sections."""

    if not isinstance(value, dict):
        diagnostics.append(
            Diagnostic(code="SCENARIO_MAPPING_REQUIRED", message="Scenario must be a mapping", path=path)
        )
        return None
    for field in sorted(set(value) - SCENARIO_FIELDS):
        diagnostics.append(
            Diagnostic(
                code="UNKNOWN_SCENARIO_FIELD",
                message="inline Scenario accepts only scene, behavior, and evaluation",
                path=f"{path}.{field}",
                actual=field,
            )
        )
    if "scene" not in value:
        diagnostics.append(
            Diagnostic(
                code="SCENARIO_SCENE_REQUIRED",
                message="inline or resolved Scenario requires the scene key",
                path=f"{path}.scene",
            )
        )
    for section in ("scene", "behavior", "evaluation"):
        if section in value and not isinstance(value[section], dict):
            diagnostics.append(
                Diagnostic(
                    code="SCENARIO_SECTION_MAPPING_REQUIRED",
                    message=f"Scenario {section} must be a mapping",
                    path=f"{path}.{section}",
                    actual=_safe_type_name(type(value[section])),
                )
            )
    if manifest and isinstance(value.get("scene"), dict):
        _validate_manifest_scene_uses(value["scene"], path=f"{path}.scene", diagnostics=diagnostics)
    return value


def source_base_from(
    *,
    source: str,
    source_base: str | Path | None,
    diagnostics: list[Diagnostic] | None = None,
    path: str = "source_base",
) -> Path | None:
    """Resolve an explicit base or safely infer it from an absolute document path."""

    canonical_source, source_failure = _detach_config_source(source)
    source = ""
    if source_base is not None:
        canonical_source_base, source_base_failure = _resolve_config_path(source_base)
    else:
        canonical_source_base = None
        source_base_failure = None
    source_base = None
    candidate: Path | None = None
    if source_failure is not None or canonical_source is None:
        if diagnostics is not None:
            diagnostics.append(
                Diagnostic(
                    code="INVALID_CONFIG_SOURCE",
                    message="configuration source must be a bounded portable string",
                    path="<source>",
                    actual=source_failure or "unavailable",
                )
            )
        return None
    if canonical_source_base is not None:
        candidate = canonical_source_base
    elif source_base_failure is None and not canonical_source.startswith("<"):
        try:
            source_path = Path(canonical_source)
            if source_path.is_absolute():
                candidate = source_path.resolve().parent
        except (OSError, TypeError, ValueError):
            candidate = None
    if source_base_failure is not None and diagnostics is not None:
        diagnostics.append(
            Diagnostic(
                code="INVALID_SOURCE_BASE",
                message="source_base must resolve to an absolute directory",
                path=path,
                actual=source_base_failure,
            )
        )
    return candidate


def compile_inline_asset(
    asset: Any,
    *,
    entity_kind: str,
    resolver: ResourceResolver,
    resolve_resource: ResourceResolveFn | None = None,
    source_base: Path | None,
    source: str,
    resource_source: str | None = None,
    path: str,
    diagnostics: list[Diagnostic],
) -> ResolvedComponent | None:
    """Compile a direct asset into a content-addressed anonymous component."""

    if not isinstance(asset, dict):
        diagnostics.append(Diagnostic(code="MAPPING_REQUIRED", message="asset must be a mapping", path=path))
        return None
    for field in sorted(set(asset) - _ASSET_FIELDS):
        diagnostics.append(
            Diagnostic(code="UNKNOWN_INLINE_ASSET_FIELD", message="unknown inline asset field", path=f"{path}.{field}")
        )
    has_resources = "resources" in asset
    has_short = bool(set(asset) & _ASSET_SHORT_SOURCE_FIELDS)
    if has_resources and has_short:
        diagnostics.append(
            Diagnostic(
                code="INLINE_ASSET_SOURCE_CONFLICT",
                message="short source fields cannot coexist with resources",
                path=path,
            )
        )

    resource_specs: dict[str, Any] = {}
    if has_resources:
        bundled_resources = asset.get("resources")
        if not isinstance(bundled_resources, dict) or not bundled_resources:
            diagnostics.append(
                Diagnostic(
                    code="INLINE_ASSET_RESOURCES_REQUIRED",
                    message="resources must be a non-empty mapping",
                    path=f"{path}.resources",
                )
            )
        else:
            resource_specs = copy.deepcopy(bundled_resources)
    else:
        if not isinstance(asset.get("uri"), str) or not asset.get("uri"):
            diagnostics.append(
                Diagnostic(
                    code="INLINE_ASSET_URI_REQUIRED",
                    message="simple inline asset requires URI",
                    path=f"{path}.uri",
                )
            )
        if not isinstance(asset.get("format"), str) or not asset.get("format"):
            diagnostics.append(
                Diagnostic(
                    code="INLINE_ASSET_FORMAT_REQUIRED",
                    message="every inline resource requires explicit format",
                    path=f"{path}.format",
                )
            )
        if isinstance(asset.get("uri"), str) and asset.get("uri") and isinstance(asset.get("format"), str):
            resource_specs = {
                "model": {
                    "uri": asset["uri"],
                    "format": asset["format"],
                    "role": "simulation",
                    **({"sha256": asset["sha256"]} if "sha256" in asset else {}),
                }
            }

    capabilities = _compile_string_list(asset.get("capabilities", []), f"{path}.capabilities", diagnostics)
    requires = _compile_string_list(asset.get("requires", []), f"{path}.requires", diagnostics)
    semantics = asset.get("semantics", {})
    params_schema = asset.get("params_schema", {})
    if not isinstance(semantics, dict):
        diagnostics.append(
            Diagnostic(code="MAPPING_REQUIRED", message="semantics must be a mapping", path=f"{path}.semantics")
        )
        semantics = {}
    if not isinstance(params_schema, dict):
        diagnostics.append(
            Diagnostic(code="MAPPING_REQUIRED", message="params_schema must be a mapping", path=f"{path}.params_schema")
        )
        params_schema = {}

    validation_start = len(diagnostics)
    dependency_graph = validate_resource_dependency_graph(
        resource_specs,
        path=f"{path}.resources" if has_resources else path,
        diagnostics=diagnostics,
    )
    validated_specs: list[tuple[str, str, str, str, str | None, tuple[str, ...], str, Path]] = []
    for name, spec in sorted(resource_specs.items(), key=lambda item: str(item[0])):
        resource_path = f"{path}.resources.{name}" if has_resources else path
        if not isinstance(name, str) or not name or not isinstance(spec, dict):
            diagnostics.append(
                Diagnostic(
                    code="INVALID_INLINE_ASSET_RESOURCE",
                    message="resource names and values must be valid mappings",
                    path=resource_path,
                )
            )
            continue
        for field in sorted(set(spec) - _ASSET_RESOURCE_FIELDS):
            diagnostics.append(
                Diagnostic(
                    code="UNKNOWN_RESOURCE_FIELD",
                    message="unknown inline resource field",
                    path=f"{resource_path}.{field}",
                )
            )
        uri = spec.get("uri")
        resource_format = spec.get("format")
        role = spec.get("role")
        if not isinstance(uri, str) or not uri:
            diagnostics.append(
                Diagnostic(
                    code="INLINE_ASSET_URI_REQUIRED", message="resource requires URI", path=f"{resource_path}.uri"
                )
            )
            continue
        if not _resource_uri_is_safe(uri):
            diagnostics.append(
                Diagnostic(
                    code="INVALID_RESOURCE_URI",
                    message="resource URI must be a canonical secret-free URI or a portable local path",
                    path=f"{resource_path}.uri",
                )
            )
            continue
        if not isinstance(resource_format, str) or _FORMAT_RE.fullmatch(resource_format) is None:
            diagnostics.append(
                Diagnostic(
                    code="INLINE_ASSET_FORMAT_REQUIRED",
                    message="resource requires a stable explicit format",
                    path=f"{resource_path}.format",
                )
            )
            continue
        if not isinstance(role, str) or not role:
            diagnostics.append(
                Diagnostic(
                    code="INLINE_ASSET_ROLE_REQUIRED",
                    message="bundled resource requires a non-empty role",
                    path=f"{resource_path}.role",
                )
            )
            continue
        expected_sha = spec.get("sha256")
        if expected_sha is not None and (
            not isinstance(expected_sha, str) or _SHA256_RE.fullmatch(expected_sha) is None
        ):
            diagnostics.append(
                Diagnostic(
                    code="INVALID_RESOURCE_DIGEST",
                    message="resource SHA-256 must contain 64 hex digits",
                    path=f"{resource_path}.sha256",
                )
            )
            continue
        resolution = _resource_resolution(
            uri,
            source_base,
            resource_source=resource_source,
            path=f"{resource_path}.uri",
            diagnostics=diagnostics,
        )
        if resolution is None:
            continue
        resolution_uri, base_dir = resolution
        validated_specs.append(
            (
                name,
                resolution_uri,
                resource_format.lower(),
                role,
                expected_sha,
                dependency_graph.get(name, ()),
                resource_path,
                base_dir,
            )
        )

    # Validate the entire bundle before resolving its first member.  A hostile
    # secondary or tertiary URI must not permit earlier members to touch disk,
    # cache, or network state before the bundle is rejected.
    if len(diagnostics) != validation_start or len(validated_specs) != len(resource_specs):
        return None

    resources: list[ResourceRecord] = []
    definition_resources: dict[str, Any] = {}
    for (
        name,
        resolution_uri,
        normalized_format,
        role,
        expected_sha,
        dependencies,
        resource_path,
        base_dir,
    ) in validated_specs:
        try:
            if resolve_resource is None:
                resolved = resolver.resolve(resolution_uri, base_dir=base_dir, expected_sha256=expected_sha)
            else:
                resolved = resolve_resource(resolution_uri, base_dir=base_dir, expected_sha256=expected_sha)
        except ConfigCompileError as exc:
            diagnostics.extend(_repath_resource_diagnostics(exc, f"{resource_path}.uri"))
            continue
        except (OSError, TypeError, ValueError) as exc:
            diagnostics.append(
                Diagnostic(
                    code="RESOURCE_RESOLUTION_FAILED",
                    message=f"resource cannot be resolved safely: {_safe_type_name(type(exc))}",
                    path=f"{resource_path}.uri",
                )
            )
            continue
        if not _resource_uri_is_canonical(
            resolved.requested_uri,
            allow_local_path=False,
        ) or not _resource_uri_is_canonical(
            resolved.resolved_uri,
            allow_local_path=False,
            resolved=True,
        ):
            diagnostics.append(
                Diagnostic(
                    code="INVALID_RESOURCE_URI",
                    message="resource resolution produced non-canonical provenance",
                    path=f"{resource_path}.uri",
                    actual="<invalid-resource-uri>",
                )
            )
            continue
        resources.append(
            ResourceRecord(
                name=name,
                role=role,
                format=normalized_format,
                requested_uri=resolved.requested_uri,
                resolved_uri=resolved.resolved_uri,
                local_path=str(resolved.local_path),
                sha256=resolved.sha256.lower(),
                cache_hit=resolved.cache_hit,
                dependencies=dependencies,
            )
        )
        definition_resources[name] = {
            "format": normalized_format,
            "role": role,
            "sha256": resolved.sha256.lower(),
        }
        if dependencies:
            definition_resources[name]["dependencies"] = list(dependencies)

    if len(resources) != len(resource_specs) or not resources:
        return None
    definition = {
        "capabilities": list(capabilities),
        "config_schema": copy.deepcopy(params_schema),
        "kind": entity_kind,
        "requires": list(requires),
        "resources": definition_resources,
        "semantics": copy.deepcopy(semantics),
    }
    digest = content_digest(definition)
    identity = f"inline://{entity_kind}/{digest}"
    frozen_semantics = freeze(semantics)
    frozen_schema = freeze(params_schema)
    empty_defaults = freeze({})
    assert isinstance(frozen_semantics, FrozenDict)
    assert isinstance(frozen_schema, FrozenDict)
    assert isinstance(empty_defaults, FrozenDict)
    return ResolvedComponent(
        requested=identity,
        identity=identity,
        version="1.0.0",
        kind=entity_kind,
        manifest_sha256=digest,
        manifest_source=_safe_sanitize(source),
        variant="*",
        capabilities=capabilities,
        requires=requires,
        semantics=frozen_semantics,
        defaults=empty_defaults,
        config_schema=frozen_schema,
        resources=tuple(resources),
    )


def materialize_run(compiled: CompiledRun) -> dict[str, Any]:
    """Return runnable ``fastsim/2`` authoring with a fully inline Scenario.

    Registered entities and executable Plugins remain exact-pinned ``use``
    references. Anonymous inline components are emitted as expanded asset
    bundles. The result is intended to preserve world-effective meaning, not
    the original source/provenance identity.
    """

    effective = thaw(compiled.effective)
    if effective.get("schema") != "fastsim-effective/2":
        raise ConfigCompileError(
            [
                Diagnostic(
                    code="UNSUPPORTED_EFFECTIVE_SCHEMA",
                    message="materialization requires fastsim-effective/2",
                    path="schema",
                )
            ]
        )
    components = {
        (component.identity, component.version, component.variant): component
        for component in compiled.execution_plan.components
    }
    scenario_plan = compiled.execution_plan.scenario
    scenario: dict[str, Any] = {"scene": _materialize_scene(thaw(scenario_plan.scene), components)}
    if scenario_plan.behavior is not None:
        scenario["behavior"] = thaw(scenario_plan.behavior)
    if scenario_plan.evaluation is not None:
        scenario["evaluation"] = thaw(scenario_plan.evaluation)
    plugins: dict[str, Any] = {}
    portable_plugins = plugin_records_to_dict(compiled.execution_plan.plugins, portable=True)
    full_plugins = plugin_records_to_dict(compiled.execution_plan.plugins, portable=False)
    for name, plugin in portable_plugins.items():
        component = plugin["component"]
        resolved_component = components[(component["identity"], component["version"], component["variant"])]
        config = copy.deepcopy(plugin["config"])
        _materialize_plugin_configuration(config, plugin.get("configuration"), name=name)
        _materialize_plugin_artifacts(config, full_plugins[name], resolved_component)
        plugins[name] = {
            "use": _exact_use(component["identity"], component["version"]),
            "access": copy.deepcopy(plugin["access"]),
            "session": copy.deepcopy(plugin["session"]),
            "bindings": copy.deepcopy(plugin["bindings"]),
            "config": config,
        }
    control = copy.deepcopy(effective["control"])
    if control.get("default_robot") is None:
        control.pop("default_robot", None)
    return {
        "schema": "fastsim/2",
        "name": effective["name"],
        "backend": effective["backend"],
        "runtime": copy.deepcopy(effective["runtime"]),
        "scenario": scenario,
        "control": control,
        "plugins": plugins,
        "overrides": [],
    }


def _materialize_plugin_configuration(config: dict[str, Any], configuration: Any, *, name: str) -> None:
    """Project compiled nested component locks back to exact advanced authoring."""

    if configuration is None:
        return
    if not isinstance(configuration, dict) or not isinstance(configuration.get("components"), dict):
        raise ConfigCompileError(
            [
                Diagnostic(
                    code="INVALID_COMPILED_PLUGIN_CONFIGURATION",
                    message="compiled Plugin configuration join must be a mapping",
                    path=f"plugins.{name}.configuration",
                )
            ]
        )
    for component_path, metadata in sorted(configuration["components"].items(), key=lambda item: str(item[0])):
        locked = _plugin_config_value(config, component_path)
        if (
            not isinstance(component_path, str)
            or not isinstance(metadata, dict)
            or not isinstance(locked, dict)
            or not isinstance(locked.get("config"), dict)
            or any(
                not isinstance(metadata.get(field), str) or not metadata.get(field)
                for field in ("identity", "version")
            )
            or locked.get("identity") != metadata.get("identity")
            or locked.get("version") != metadata.get("version")
        ):
            raise ConfigCompileError(
                [
                    Diagnostic(
                        code="INVALID_COMPILED_PLUGIN_CONFIGURATION",
                        message="compiled config component does not match its exact configuration join",
                        path=f"plugins.{name}.config.{component_path}",
                    )
                ]
            )
        _set_plugin_config_value(
            config,
            component_path,
            {
                "use": _exact_use(metadata["identity"], metadata["version"]),
                "config": copy.deepcopy(locked["config"]),
            },
        )


def _plugin_config_value(config: dict[str, Any], dotted_path: Any) -> Any:
    if not isinstance(dotted_path, str) or not dotted_path:
        return None
    current: Any = config
    for segment in dotted_path.split("."):
        if not isinstance(current, dict) or segment not in current:
            return None
        current = current[segment]
    return current


def _set_plugin_config_value(config: dict[str, Any], dotted_path: str, value: Any) -> None:
    parts = dotted_path.split(".")
    current = config
    for segment in parts[:-1]:
        child = current.get(segment)
        if not isinstance(child, dict):  # pragma: no cover - guarded by _plugin_config_value
            raise AssertionError("compiled Plugin config path lost its mapping parent")
        current = child
    current[parts[-1]] = value


def _validate_manifest_scene_uses(scene: dict[str, Any], *, path: str, diagnostics: list[Diagnostic]) -> None:
    allowed: set[str] = {f"{path}.environment.use"}
    for group in SCENARIO_ENTITY_GROUPS - {"environment"}:
        group_value = scene.get(group)
        if isinstance(group_value, dict):
            allowed.update(f"{path}.{group}.{name}.use" for name in group_value)

    def walk(value: Any, current: str) -> None:
        if isinstance(value, dict):
            for key, item in value.items():
                child = f"{current}.{key}"
                if key == "use" and child not in allowed:
                    diagnostics.append(
                        Diagnostic(
                            code="RECURSIVE_COMPONENT_FORBIDDEN",
                            message="Scenario component use is allowed only at legal scene entity positions",
                            path=child,
                        )
                    )
                if key == "use" and child in allowed and isinstance(item, str) and item.startswith("scenario://"):
                    diagnostics.append(
                        Diagnostic(
                            code="RECURSIVE_SCENARIO_REFERENCE_FORBIDDEN",
                            message="referenced Scenario cannot reference another Scenario",
                            path=child,
                        )
                    )
                walk(item, child)
        elif isinstance(value, list):
            for index, item in enumerate(value):
                walk(item, f"{current}.{index}")

    walk(scene, path)


def _compile_string_list(value: Any, path: str, diagnostics: list[Diagnostic]) -> tuple[str, ...]:
    if not isinstance(value, list) or any(not isinstance(item, str) or not item for item in value):
        diagnostics.append(
            Diagnostic(code="STRING_LIST_REQUIRED", message="value must be a list of strings", path=path)
        )
        return ()
    if len(value) != len(set(value)):
        diagnostics.append(Diagnostic(code="DUPLICATE_LIST_VALUE", message="list values must be unique", path=path))
    return tuple(sorted(set(value)))


def _resource_base(uri: str, source_base: Path | None, *, path: str, diagnostics: list[Diagnostic]) -> Path | None:
    try:
        parsed = urllib.parse.urlsplit(uri)
        _ = parsed.port
    except ValueError:
        diagnostics.append(Diagnostic(code="INVALID_RESOURCE_URI", message="resource URI cannot be parsed", path=path))
        return None
    if not parsed.scheme and not Path(uri).is_absolute():
        if source_base is None:
            diagnostics.append(
                Diagnostic(
                    code="RELATIVE_ASSET_BASE_REQUIRED",
                    message="relative URI needs source_base or an absolute owning document path",
                    path=path,
                )
            )
            return None
        return source_base
    return Path("/")


def _safe_sanitize(uri: str) -> str:
    return sanitize_uri(uri)


def _resource_uri_is_safe(value: Any) -> bool:
    try:
        _canonicalize_resource_uri(value, allow_local_path=True)
    except ValueError:
        return False
    return True


def _resource_resolution(
    uri: str,
    source_base: Path | None,
    *,
    resource_source: str | None,
    path: str,
    diagnostics: list[Diagnostic],
) -> tuple[str, Path] | None:
    parsed = urllib.parse.urlsplit(uri)
    if not parsed.scheme and isinstance(resource_source, str):
        try:
            owner = urllib.parse.urlsplit(resource_source)
            _ = owner.port
        except (TypeError, ValueError):
            owner = urllib.parse.SplitResult("", "", "", "", "")
        if owner.scheme in {"http", "https"}:
            joined = urllib.parse.urljoin(resource_source, uri)
            if not _resource_uri_is_safe(joined):
                diagnostics.append(
                    Diagnostic(
                        code="INVALID_RESOURCE_URI",
                        message=(
                            "resource URI is empty, malformed, contains NUL, or exceeds the portable length limit"
                        ),
                        path=path,
                    )
                )
                return None
            return joined, Path("/")
    base_dir = _resource_base(uri, source_base, path=path, diagnostics=diagnostics)
    return (uri, base_dir) if base_dir is not None else None


def _repath_resource_diagnostics(error: ConfigCompileError, path: str) -> list[Diagnostic]:
    return [
        Diagnostic(
            code=item.code,
            message=item.message,
            path=path,
            expected=item.expected,
            actual=item.actual,
            suggestions=item.suggestions,
        )
        for item in error.diagnostics
    ]


def _materialize_scene(
    scene: dict[str, Any],
    components: Mapping[tuple[str, str, str], ResolvedComponent],
) -> dict[str, Any]:
    result: dict[str, Any] = {}
    environment = scene.get("environment")
    if isinstance(environment, dict) and environment:
        result["environment"] = _materialize_entity(environment, components)
    for group in sorted(SCENARIO_ENTITY_GROUPS - {"environment"}):
        values = scene.get(group, {})
        if isinstance(values, dict) and values:
            result[group] = {
                name: _materialize_entity(entity, components)
                for name, entity in sorted(values.items())
                if isinstance(entity, dict)
            }
    return result


def _materialize_entity(
    entity: dict[str, Any],
    components: Mapping[tuple[str, str, str], ResolvedComponent],
) -> dict[str, Any]:
    metadata = entity["component"]
    key = (metadata["identity"], metadata["version"], metadata["variant"])
    component = components[key]
    if component.identity.startswith("inline://"):
        source: dict[str, Any] = {"asset": _materialize_inline_asset(component)}
    else:
        source = {"use": _exact_use(component.identity, component.version)}
    for field in ("pose", "scale", "initial_state", "params", "enabled"):
        source[field] = copy.deepcopy(entity[field])
    if "static" in entity:
        source["static"] = copy.deepcopy(entity["static"])
    if entity.get("mount") is not None:
        source["mount"] = copy.deepcopy(entity["mount"])
    for field in ("reservoirs", "emitters"):
        if field in entity:
            source[field] = copy.deepcopy(entity[field])
    for emitter in source.get("emitters", {}).values():
        if emitter["bind"] is None:
            # Canonical world-frame declarations include attachment defaults,
            # but authoring permits these two fields only with an entity bind.
            emitter.pop("orientation_xyzw")
            emitter.pop("inherit_velocity")
    return source


def _materialize_inline_asset(component: ResolvedComponent) -> dict[str, Any]:
    resources: dict[str, Any] = {}
    for resource in component.resources:
        uri = resource.resolved_uri
        resources[resource.name] = {
            "uri": _safe_sanitize(uri),
            "format": resource.format,
            "role": resource.role,
            "sha256": resource.sha256,
        }
        if resource.dependencies:
            resources[resource.name]["dependencies"] = list(resource.dependencies)
    return {
        "resources": resources,
        "capabilities": list(component.capabilities),
        "requires": list(component.requires),
        "semantics": thaw(component.semantics),
        "params_schema": thaw(component.config_schema),
    }


def _materialize_plugin_artifacts(
    config: dict[str, Any],
    plugin: dict[str, Any],
    component: ResolvedComponent,
) -> None:
    semantics = thaw(component.semantics)
    plugin_semantics = semantics.get("plugin", {}) if isinstance(semantics, dict) else {}
    selectors = plugin_semantics.get("artifacts", {}) if isinstance(plugin_semantics, dict) else {}
    requirements = plugin.get("requirements", {})
    artifacts = requirements.get("artifacts", {}) if isinstance(requirements, dict) else {}
    if not isinstance(selectors, dict) or not isinstance(artifacts, dict):
        return
    for artifact_id, selector in selectors.items():
        artifact = artifacts.get(artifact_id)
        if not isinstance(selector, dict) or not isinstance(artifact, dict):
            continue
        uri_path = selector.get("uri")
        resolved_uri = artifact.get("resolved_uri")
        if isinstance(uri_path, str) and isinstance(resolved_uri, str):
            _set_mapping_path(config, uri_path, _safe_sanitize(resolved_uri))
        digest_path = selector.get("sha256")
        digest = artifact.get("sha256")
        if isinstance(digest_path, str) and isinstance(digest, str):
            _set_mapping_path(config, digest_path, digest)


def _set_mapping_path(root: dict[str, Any], dotted_path: str, value: Any) -> None:
    current = root
    parts = dotted_path.split(".")
    for part in parts[:-1]:
        child = current.get(part)
        if not isinstance(child, dict):
            return
        current = child
    if parts[-1] in current:
        current[parts[-1]] = value


def _exact_use(identity: str, version: str) -> str:
    return f"{identity}@{version}"


__all__ = (
    "SCENARIO_FIELDS",
    "SCENARIO_PLAN_SCHEMA",
    "compile_inline_asset",
    "materialize_run",
    "source_base_from",
    "validate_scenario_body",
    "validate_scenario_manifest_contract",
)
