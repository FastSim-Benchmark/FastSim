"""Strict human-first configuration compiler for the clean FastSim repository."""

from __future__ import annotations

import copy
import math
import re
import urllib.parse
from collections import Counter
from collections.abc import Mapping
from dataclasses import dataclass, replace
from pathlib import Path
from types import MappingProxyType
from typing import Any

from fastsim._backend_releases import BACKEND_COMPILER_CAPABILITIES
from fastsim.assets import ResourceResolver, file_sha256, sanitize_uri
from fastsim.assets.resolver import (
    _INVALID_RESOURCE_URI_ACTUAL,
    _canonicalize_resource_uri,
    _resource_uri_is_canonical,
    _ResourceUriLexicalError,
)
from fastsim.diagnostics import ConfigCompileError, Diagnostic, SourceLocation
from fastsim.plan import (
    CompiledRun,
    DottedPathEscapeError,
    ExecutionPlan,
    FrozenDict,
    LockVerification,
    ResolvedComponent,
    ResourceRecord,
    ScenarioPlan,
    canonical_json,
    content_digest,
    freeze,
    join_path,
    split_path,
    thaw,
)
from fastsim.plan.documents import TextDocumentError, read_bounded_utf8_document
from fastsim.plan.immutable import (
    MAX_PORTABLE_NODES,
    MAX_PORTABLE_STRING_BYTES,
    PortableValueError,
    _safe_type_name,
    _static_type_mro,
    _TextBudget,
)
from fastsim.plan.immutable import validate_portable_value as validate_portable_graph
from fastsim.plan.models import plugin_records_to_dict

from ._planning_capture_tolerances import (
    PLANNING_CAPTURE_TOLERANCES_PARAM,
    compile_planning_capture_tolerances,
    validate_locked_planning_capture_tolerances,
)
from .codecs import (
    _detached_config_diagnostics,
    _parse_bounded_config_text,
    load_config_file,
    normalize_config_mapping,
)
from .compliant_connections import normalize_connections
from .config_components import (
    CONFIG_COMPONENT_KIND,
    CONFIG_COMPONENT_LOCK_SCHEMA,
    CONFIG_PRESET_KIND,
    PLUGIN_CONFIGURATION_LOCK_SCHEMA,
    compile_config_component_semantics,
    compile_config_preset_semantics,
)
from .fluid_declarations import (
    FLUID_DECLARATION_FIELDS,
    compile_fluid_declarations,
    strip_fluid_declarations,
    validate_and_resolve_fluid_bindings,
    validate_locked_fluid_declarations,
)
from .ingress import _detach_config_source, _resolve_config_path
from .model_services import normalize_model_services
from .plugin_contract import (
    PLUGIN_PUBLIC_SERVICE_KEYS,
    PLUGIN_RECORDING_SOURCE_SERVICE_KEYS,
    apply_plugin_access_limit,
    compile_plugin_access,
    compile_plugin_access_limits,
    compile_plugin_bindings,
    compile_plugin_configuration_declaration,
    compile_plugin_runtime,
    compile_plugin_scenario_inputs,
    compile_plugin_semantics,
    compile_plugin_session,
    materialize_plugin_requirements,
    materialize_plugin_service_dependencies,
    validate_plugin_control_groups,
)
from .registry import ComponentRegistry, ManifestSelection, validate_component_semantics
from .scenario import (
    SCENARIO_PLAN_SCHEMA,
    compile_inline_asset,
    materialize_run,
    source_base_from,
    validate_scenario_body,
)
from .uri import ComponentReference, ComponentVersion
from .yaml_loader import ParsedYaml, _parse_bounded_yaml

AUTHORING_SCHEMA = "fastsim/2"
EFFECTIVE_SCHEMA = "fastsim-effective/2"
LOCK_SCHEMA = "fastsim-lock/2"
_SCENARIO_READ_SERVICE_KEY = "scenario.read"
_PLUGIN_INFERRED_BINDING_SOURCE = "scenario_aliases"

_TOP_LEVEL_FIELDS = {"schema", "name", "backend", "runtime", "scenario", "control", "plugins", "overrides"}
_RUNTIME_REQUIRED_FIELDS = {"physics_hz", "control_hz", "sensor_hz", "seed", "rate_policy", "launch_profile"}
_RUNTIME_OPTIONAL_FIELDS = {"physics_activation", "physics_profile", "physics_substeps", "render"}
_RUNTIME_FIELDS = _RUNTIME_REQUIRED_FIELDS | _RUNTIME_OPTIONAL_FIELDS
_RENDER_FIELDS = {"enable_global_illumination", "enable_ambient_occlusion"}
_PHYSICS_ACTIVATION_FIELDS = {"mode", "radius_m", "update_hz", "hysteresis_m"}
_PHYSICS_ACTIVATION_MODES = {"full", "proximity"}
_MAX_PHYSICS_SUBSTEPS = 64
_PHYSICS_SUBSTEPS_BACKENDS = frozenset({"isaaclab"})
_SCENE_FIELDS = {
    "environment",
    "objects",
    "articulations",
    "robots",
    "deformables",
    "fluids",
    "sensors",
    "lights",
}
_INSTANCE_FIELDS = {"use", "asset", "pose", "scale", "initial_state", "mount", "params", "enabled", "static"}
_CONTROL_FIELDS = {"default_robot", "precedence"}
_PLUGIN_FIELDS = {"use", "access", "session", "bindings", "config"}
_FORBIDDEN_AUTHORING_KEYS = {"FROM", "include", "$ref", "extends"}
_GROUP_KIND = {
    "environment": "environment",
    "objects": "object",
    "articulations": "articulation",
    "robots": "robot",
    "deformables": "deformable",
    "fluids": "fluid",
    "sensors": "sensor",
    "lights": "light",
}
_IDENTIFIER_RE = re.compile(r"^[A-Za-z][A-Za-z0-9_-]*$")
_BACKEND_RE = re.compile(r"^[a-z][a-z0-9_-]*$")
_MAX_BACKEND_ID_LENGTH = 64
_LAUNCH_PROFILES = frozenset({"visible", "headless", "headless-physics"})
_PHYSICS_PROFILES = frozenset({"accurate", "balanced"})
_MAX_LAUNCH_PROFILE_LENGTH = max(map(len, _LAUNCH_PROFILES))
_SHA256_RE = re.compile(r"^[0-9a-f]{64}$")
_ARTIFACT_FORMAT_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9+._-]*$")
_PLUGIN_IDENTITY_RE = re.compile(r"^plugin://[a-z][a-z0-9_-]*(?:/[a-z][a-z0-9_-]*)+$")
_CONFIG_SCHEMA_KEYWORDS = {
    "additionalProperties",
    "enum",
    "exclusiveMinimum",
    "items",
    "maximum",
    "maxItems",
    "minimum",
    "minItems",
    "properties",
    "required",
    "type",
    "uniqueItems",
}
_CONFIG_SCHEMA_TYPES = {"array", "boolean", "integer", "number", "object", "string"}
_LOCK_FIELDS = {"compiler", "lock_digest", "plan", "resource_locations", "schema", "source"}
_PLAN_FIELDS = {
    "authoring_sha256",
    "backend",
    "components",
    "control",
    "digest",
    "effective_sha256",
    "entities",
    "name",
    "plugins",
    "provenance",
    "runtime",
    "scenario",
    "schema",
}
_SCENARIO_PLAN_FIELDS = {"behavior", "digest", "evaluation", "scene", "schema", "source"}
_SCENARIO_SOURCE_INLINE_FIELDS = {"authoring_path", "kind"}
_SCENARIO_SOURCE_COMPONENT_FIELDS = {
    "identity",
    "kind",
    "manifest_sha256",
    "requested",
    "variant",
    "version",
}
_PLAN_COMPONENT_FIELDS = {
    "capabilities",
    "config_schema",
    "defaults",
    "identity",
    "kind",
    "manifest_sha256",
    "requested",
    "requires",
    "resources",
    "semantics",
    "variant",
    "version",
}
_PLAN_RESOURCE_FIELDS = {"format", "name", "requested_uri", "role", "sha256"}
_PLAN_RESOURCE_OPTIONAL_FIELDS = {"dependencies"}
_PLAN_ENTITY_FIELDS = {
    "capabilities",
    "component",
    "enabled",
    "id",
    "initial_state",
    "kind",
    "mount",
    "params",
    "pose",
    "resources",
    "scale",
    "semantics",
}
_PLAN_ENVIRONMENT_OPTIONAL_FIELDS = {"static"}
_PLAN_FLUID_OPTIONAL_FIELDS = set(FLUID_DECLARATION_FIELDS)
_LOCK_RESOURCE_LOCATION_FIELDS = {
    "component",
    "local_path",
    "name",
    "resolved_uri",
    "sha256",
    "variant",
    "version",
}
_PLUGIN_PLAN_REQUIRED_FIELDS = {"access", "bindings", "component", "config", "requirements", "role", "session"}
_PLUGIN_PLAN_OPTIONAL_FIELDS = {"configuration"}
_PLUGIN_COMPONENT_FIELDS = {"identity", "manifest_sha256", "variant", "version"}
_CONFIG_COMPONENT_LOCK_FIELDS = {
    "api_version",
    "capability_digest",
    "config",
    "distribution",
    "distribution_version",
    "entry_point_group",
    "entry_point_name",
    "entry_point_value",
    "identity",
    "manifest_sha256",
    "schema",
    "variant",
    "version",
}
_PLUGIN_CONFIGURATION_LOCK_FIELDS = {"components", "preset", "schema"}
_PLUGIN_PLAN_ROLES = {"control_producer", "data_consumer", "extension", "interface"}
_ARTICULATION_DRIVE_PARAM = "articulation_drive"
_ARTICULATION_DRIVE_SCHEMA = "fastsim-articulation-drive-profile/1"
_ARTICULATION_DRIVE_FIELDS = frozenset({"backend", "joints", "schema"})
_ARTICULATION_DRIVE_SETTINGS = {
    "mujoco": frozenset({"position_damping", "position_stiffness"}),
    "pybullet": frozenset({"position_gain", "velocity_gain"}),
}
_ARTICULATION_DRIVE_REQUIRED_SETTINGS = {
    "mujoco": frozenset({"position_damping", "position_stiffness"}),
    "pybullet": frozenset({"position_gain"}),
}


@dataclass(frozen=True, slots=True)
class _CompiledPluginConfiguration:
    config: dict[str, Any]
    lock: dict[str, Any] | None
    origins: dict[str, dict[str, Any]] | None


class ConfigCompiler:
    """Compile one explicit Run document into an immutable ExecutionPlan."""

    def __init__(
        self,
        registry: ComponentRegistry,
        resolver: ResourceResolver,
        *,
        backend_capabilities: Mapping[str, set[str] | tuple[str, ...]] | None = None,
        plugin_access_limits: Mapping[str, Any] | None = None,
        plugin_access_limits_source: str | None = None,
    ) -> None:
        self._registry = registry
        self._resolver = resolver
        backend_failure: tuple[Diagnostic, ...] | None = None
        try:
            compiled_backend_capabilities = _compile_backend_capabilities(backend_capabilities)
        except ConfigCompileError as exc:
            backend_failure = tuple(exc.diagnostics)
            exc.__traceback__ = None
            exc.__cause__ = None
            exc.__context__ = None
            compiled_backend_capabilities = {}
        backend_capabilities = None
        if backend_failure is not None:
            plugin_access_limits = None
            plugin_access_limits_source = None
            raise ConfigCompileError(backend_failure) from None
        self._backend_capabilities = compiled_backend_capabilities
        policy_source_failure: tuple[Diagnostic, ...] | None = None
        policy_source_was_provided = plugin_access_limits_source is not None
        policy_source_input = (
            plugin_access_limits_source
            if plugin_access_limits_source is not None
            else ("manifest" if plugin_access_limits is None else "direct_compiler")
        )
        try:
            canonical_policy_source = _sanitize_config_source(policy_source_input)
        except ConfigCompileError as exc:
            policy_source_failure = _detached_config_diagnostics(exc)
            canonical_policy_source = ""
        policy_source_input = None
        plugin_access_limits_source = None
        if policy_source_failure is not None:
            plugin_access_limits = None
            raise ConfigCompileError(policy_source_failure) from None
        access_diagnostic_source = canonical_policy_source if policy_source_was_provided else "plugin_access_limits"
        if plugin_access_limits is None:
            self._plugin_access_limits: dict[str, dict[str, Any]] | None = None
            self._plugin_access_policy_mode = "manifest_only_development"
            self._plugin_access_policy_source = canonical_policy_source
        else:
            access_failure: tuple[Diagnostic, ...] | None = None
            try:
                normalized_access_limits = normalize_config_mapping(
                    plugin_access_limits,
                    source=access_diagnostic_source,
                )
            except ConfigCompileError as exc:
                access_failure = _detached_config_diagnostics(exc)
                normalized_access_limits = {}
            plugin_access_limits = None
            if access_failure is not None:
                raise ConfigCompileError(access_failure) from None
            policy_diagnostics: list[Diagnostic] = []
            self._plugin_access_limits = compile_plugin_access_limits(
                normalized_access_limits,
                path="plugin_access_limits",
                diagnostics=policy_diagnostics,
            )
            if policy_diagnostics:
                raise ConfigCompileError(policy_diagnostics)
            self._plugin_access_policy_mode = "exact_identity_allowlist"
            self._plugin_access_policy_source = canonical_policy_source

    def _capabilities_for_backend(self, backend: str) -> frozenset[str]:
        return self._backend_capabilities.get(backend, frozenset()) | BACKEND_COMPILER_CAPABILITIES.get(
            backend, frozenset()
        )

    def compile_file(
        self,
        path: str | Path,
        *,
        backend_override: str | None = None,
        launch_profile_override: str | None = None,
        model_services: Mapping[str, str | Mapping[str, str]] | None = None,
    ) -> CompiledRun:
        source_path, path_failure = _resolve_config_path(path)
        path = ""
        if path_failure is not None or source_path is None:
            backend_override = None
            raise ConfigCompileError(
                [
                    Diagnostic(
                        code="CONFIG_READ_FAILED",
                        message="configuration file cannot be resolved safely",
                        path="<config-path>",
                        actual=path_failure or "unavailable",
                    )
                ]
            ) from None
        compile_failure: tuple[Diagnostic, ...] | None = None
        try:
            parsed = load_config_file(source_path)
            compiled = self.compile_mapping(
                parsed.data,
                source=str(source_path),
                source_base=source_path.parent,
                backend_override=backend_override,
                launch_profile_override=launch_profile_override,
                model_services=model_services,
                _parsed=parsed,
            )
        except ConfigCompileError as exc:
            compile_failure = _detached_config_diagnostics(exc)
            compiled = None
        backend_override = None
        launch_profile_override = None
        if compile_failure is not None:
            raise ConfigCompileError(compile_failure) from None
        assert compiled is not None
        return compiled

    def compile_mapping(
        self,
        data: Mapping[str, Any],
        *,
        source: str = "<memory>",
        source_base: str | Path | None = None,
        backend_override: str | None = None,
        launch_profile_override: str | None = None,
        model_services: Mapping[str, str | Mapping[str, str]] | None = None,
        _parsed: ParsedYaml | None = None,
    ) -> CompiledRun:
        try:
            canonical_model_services = normalize_model_services(model_services)
        except ValueError as exc:
            raise ConfigCompileError([Diagnostic(
                code="MODEL_SERVICE_BINDING_INVALID", message=str(exc), path="model_services",
            )]) from None
        model_services = None
        if backend_override is not None:
            canonical_backend_override, backend_failure = _detach_portable_backend_override(backend_override)
        else:
            canonical_backend_override = None
            backend_failure = None
        backend_override = None
        if backend_failure is not None:
            data = None
            source = ""
            source_base = None
            _parsed = None
            raise ConfigCompileError(
                [
                    Diagnostic(
                        code=backend_failure[0],
                        message=backend_failure[1],
                        path="backend",
                        actual=backend_failure[2],
                    )
                ]
            ) from None
        backend_override = canonical_backend_override
        if launch_profile_override is not None:
            canonical_launch_profile_override, launch_profile_failure = _detach_portable_launch_profile_override(
                launch_profile_override
            )
        else:
            canonical_launch_profile_override = None
            launch_profile_failure = None
        launch_profile_override = None
        if launch_profile_failure is not None:
            data = None
            source = ""
            source_base = None
            backend_override = None
            _parsed = None
            raise ConfigCompileError(
                [
                    Diagnostic(
                        code=launch_profile_failure[0],
                        message=launch_profile_failure[1],
                        path="runtime.launch_profile",
                        actual=launch_profile_failure[2],
                    )
                ]
            ) from None
        launch_profile_override = canonical_launch_profile_override
        if source_base is not None:
            canonical_source_base, source_base_failure = _resolve_config_path(source_base)
        else:
            canonical_source_base = None
            source_base_failure = None
        source_base = None
        if source_base_failure is not None:
            data = None
            source = ""
            backend_override = None
            launch_profile_override = None
            _parsed = None
            raise ConfigCompileError(
                [
                    Diagnostic(
                        code="INVALID_SOURCE_BASE",
                        message="source_base must resolve to an absolute directory",
                        path="source_base",
                        actual=source_base_failure,
                    )
                ]
            ) from None
        source_base = canonical_source_base
        source_failure: tuple[Diagnostic, ...] | None = None
        try:
            canonical_source = _sanitize_config_source(source)
        except ConfigCompileError as exc:
            source_failure = _detached_config_diagnostics(exc)
            canonical_source = ""
        source = ""
        if source_failure is not None:
            data = None
            source_base = None
            _parsed = None
            raise ConfigCompileError(source_failure) from None
        source = canonical_source
        resource_source = canonical_source
        config_failure: tuple[Diagnostic, ...] | None = None
        try:
            authoring = normalize_config_mapping(data, source=source)
        except ConfigCompileError as exc:
            config_failure = _detached_config_diagnostics(exc)
            authoring = None
        data = None
        if config_failure is not None:
            raise ConfigCompileError(config_failure) from None
        assert authoring is not None
        raw = copy.deepcopy(authoring)
        locations = _parsed.locations if _parsed is not None else {}
        diagnostics: list[Diagnostic] = []
        if raw.get("schema") == "fastsim/1" and "scene" in raw:
            raise ConfigCompileError(
                [
                    _diagnostic(
                        "FASTSIM_1_SCENE_MIGRATION_REQUIRED",
                        "fastsim/1 top-level scene is not accepted; set schema: fastsim/2 "
                        "and move it to scenario.scene",
                        "scene",
                        locations,
                        source,
                    )
                ]
            )
        _reject_forbidden_keys(raw, diagnostics, locations, source=source)
        if "scene" in raw:
            diagnostics.append(
                _diagnostic(
                    "TOP_LEVEL_SCENE_FORBIDDEN",
                    "top-level scene was removed; use scenario.scene",
                    "scene",
                    locations,
                    source,
                )
            )
        _unknown_fields(
            {key: value for key, value in raw.items() if key != "scene"},
            _TOP_LEVEL_FIELDS,
            "",
            diagnostics,
            locations,
            source,
        )
        if raw.get("schema") != AUTHORING_SCHEMA:
            diagnostics.append(
                _diagnostic(
                    "UNSUPPORTED_SCHEMA",
                    f"configuration schema must be {AUTHORING_SCHEMA!r}; legacy FastSim YAML is not supported",
                    "schema",
                    locations,
                    source,
                    actual=raw.get("schema"),
                )
            )
        name = raw.get("name")
        if not isinstance(name, str) or not name.strip():
            diagnostics.append(
                _diagnostic("RUN_NAME_REQUIRED", "name must be a non-empty string", "name", locations, source)
            )
        backend = backend_override if backend_override is not None else raw.get("backend")
        if not isinstance(backend, str) or _BACKEND_RE.fullmatch(backend) is None:
            diagnostics.append(
                _diagnostic(
                    "INVALID_BACKEND",
                    "backend must be a lowercase provider id such as isaaclab, mujoco, or pybullet",
                    "backend",
                    locations,
                    source,
                    actual=backend,
                )
            )
        runtime_raw = raw.get("runtime", {})
        scenario_raw = raw.get("scenario")
        control_raw = raw.get("control", {})
        plugins_raw = raw.get("plugins", {})
        overrides_raw = raw.get("overrides", [])
        for path, value in (
            ("runtime", runtime_raw),
            ("control", control_raw),
            ("plugins", plugins_raw),
        ):
            if not isinstance(value, dict):
                diagnostics.append(
                    _diagnostic("MAPPING_REQUIRED", f"{path} must be a mapping", path, locations, source)
                )
        if "scenario" not in raw:
            diagnostics.append(
                _diagnostic(
                    "SCENARIO_REQUIRED",
                    "standalone fastsim/2 Run requires Scenario",
                    "scenario",
                    locations,
                    source,
                )
            )
        elif not isinstance(scenario_raw, dict):
            diagnostics.append(
                _diagnostic(
                    "SCENARIO_MAPPING_REQUIRED",
                    "Scenario must be a mapping",
                    "scenario",
                    locations,
                    source,
                )
            )
        if not isinstance(overrides_raw, list):
            diagnostics.append(
                _diagnostic("OVERRIDE_LIST_REQUIRED", "overrides must be a list", "overrides", locations, source)
            )
        if diagnostics:
            raise ConfigCompileError(diagnostics)
        assert isinstance(name, str) and isinstance(backend, str)
        assert isinstance(runtime_raw, dict)
        assert isinstance(scenario_raw, dict)
        assert isinstance(control_raw, dict)
        assert isinstance(plugins_raw, dict)
        assert isinstance(overrides_raw, list)

        override_origins = _apply_authoring_overrides(raw, overrides_raw, diagnostics, source=source)
        runtime_raw = raw.get("runtime", {})
        scenario_raw = raw.get("scenario")
        control_raw = raw.get("control", {})
        plugins_raw = raw.get("plugins", {})
        assert isinstance(runtime_raw, dict)
        assert isinstance(scenario_raw, dict)
        assert isinstance(control_raw, dict)
        assert isinstance(plugins_raw, dict)

        provenance: dict[str, Any] = {}
        _record_authoring_provenance(authoring, provenance, source=source)
        if backend_override is not None:
            provenance["backend"] = {
                "kind": "api_override",
                "source": "backend_override",
                "value": backend_override,
            }
        if launch_profile_override is not None:
            provenance["runtime.launch_profile"] = {
                "kind": "api_override",
                "source": "launch_profile_override",
                "value": launch_profile_override,
            }

        runtime = _compile_runtime(
            runtime_raw,
            diagnostics,
            locations,
            source,
            backend=backend,
            launch_profile_override=launch_profile_override,
        )
        resolved_components: dict[tuple[str, str, str], ResolvedComponent] = {}
        run_source_base = source_base_from(
            source=source,
            source_base=source_base,
            diagnostics=diagnostics,
        )
        (
            scenario_body,
            scenario_source,
            scenario_asset_base,
            scenario_asset_source,
            scenario_asset_selection,
            scenario_resource_source,
        ) = self._compile_scenario(
            scenario_raw,
            backend=backend,
            run_source_base=run_source_base,
            run_resource_source=resource_source,
            resolved_components=resolved_components,
            provenance=provenance,
            diagnostics=diagnostics,
            locations=locations,
            source=source,
        )
        if diagnostics:
            raise ConfigCompileError(diagnostics)
        scene_raw = scenario_body["scene"]
        scenario_locations = locations if scenario_asset_selection is None else {}
        scenario_diagnostic_source = source if scenario_asset_selection is None else scenario_asset_source
        scene_diagnostic_start = len(diagnostics)
        scene, entity_aliases, entity_components = self._compile_scene(
            scene_raw,
            backend=backend,
            asset_source_base=scenario_asset_base,
            asset_owner_source=scenario_asset_source,
            asset_owner_selection=scenario_asset_selection,
            asset_owner_resource_source=scenario_resource_source,
            resolved_components=resolved_components,
            provenance=provenance,
            diagnostics=diagnostics,
            locations=scenario_locations,
            source=scenario_diagnostic_source,
        )
        _attach_missing_diagnostic_source(diagnostics, scene_diagnostic_start, scenario_diagnostic_source)
        _validate_composite_scene_bindings(scene, diagnostics)
        validate_and_resolve_fluid_bindings(
            scene,
            entity_aliases,
            entity_components,
            diagnostics,
        )
        control = self._compile_control(
            control_raw,
            scene=scene,
            provenance=provenance,
            diagnostics=diagnostics,
            locations=locations,
            source=source,
        )
        selected_model_services = self._select_model_services(
            plugins_raw, canonical_model_services, backend=backend,
        )
        plugins = self._compile_plugins(
            plugins_raw,
            model_services=selected_model_services,
            backend=backend,
            scene=scene,
            scenario_sections=frozenset(scenario_body),
            entity_aliases=entity_aliases,
            control=control,
            resolved_components=resolved_components,
            provenance=provenance,
            diagnostics=diagnostics,
            locations=locations,
            source=source,
        )
        self._finalize_control(control, plugins, provenance, diagnostics)
        for override_path, override_origin in override_origins.items():
            if override_path == "runtime.launch_profile" and launch_profile_override is not None:
                continue
            existing_origin = provenance.get(override_path)
            if isinstance(existing_origin, dict) and existing_origin.get("source") == "model_services":
                continue
            if (
                override_path.startswith("plugins.")
                and override_path.endswith(".access")
                and isinstance(existing_origin, dict)
                and "policy_mode" in existing_origin
            ):
                merged_origin = copy.deepcopy(existing_origin)
                merged_origin.update(override_origin)
                provenance[override_path] = merged_origin
            else:
                provenance[override_path] = override_origin
        _validate_sensor_mounts(
            scene,
            entity_aliases,
            entity_components,
            diagnostics,
            provenance=provenance,
            source=scenario_diagnostic_source,
        )
        _validate_capability_closure(
            backend,
            tuple(resolved_components.values()),
            self._capabilities_for_backend(backend),
            diagnostics,
        )
        effective: dict[str, Any] = {
            "backend": backend,
            "control": control,
            "name": name.strip(),
            "plugins": plugins,
            "runtime": runtime,
            "scenario": {
                "behavior": copy.deepcopy(scenario_body.get("behavior")),
                "evaluation": copy.deepcopy(scenario_body.get("evaluation")),
                "scene": scene,
            },
            "schema": EFFECTIVE_SCHEMA,
        }
        _validate_effective(effective, diagnostics)
        if diagnostics:
            raise ConfigCompileError(diagnostics)

        _validate_compiled_portable_value(effective, "effective")
        _validate_compiled_portable_value(provenance, "execution_plan.provenance")
        authoring_sha256 = content_digest(_canonical_plugin_access_authoring(authoring))
        portable_plugins = plugin_records_to_dict(plugins, portable=True)
        portable_effective = {**effective, "plugins": portable_plugins}
        effective_sha256 = content_digest(portable_effective)
        frozen_authoring = freeze(authoring)
        frozen_effective = freeze(effective)
        frozen_runtime = freeze(runtime)
        frozen_control = freeze(control)
        frozen_plugins = freeze(plugins)
        frozen_provenance = freeze(provenance)
        entities = _flatten_entities(scene)
        frozen_entities = freeze(entities)
        frozen_scenario_source = freeze(scenario_source)
        frozen_scenario_scene = freeze(scene)
        frozen_behavior = freeze(scenario_body["behavior"]) if "behavior" in scenario_body else None
        frozen_evaluation = freeze(scenario_body["evaluation"]) if "evaluation" in scenario_body else None
        assert isinstance(frozen_authoring, FrozenDict)
        assert isinstance(frozen_effective, FrozenDict)
        assert isinstance(frozen_runtime, FrozenDict)
        assert isinstance(frozen_control, FrozenDict)
        assert isinstance(frozen_plugins, FrozenDict)
        assert isinstance(frozen_provenance, FrozenDict)
        assert isinstance(frozen_entities, FrozenDict)
        assert isinstance(frozen_scenario_source, FrozenDict)
        assert isinstance(frozen_scenario_scene, FrozenDict)
        assert frozen_behavior is None or isinstance(frozen_behavior, FrozenDict)
        assert frozen_evaluation is None or isinstance(frozen_evaluation, FrozenDict)
        scenario_digest = content_digest(
            {
                "behavior": copy.deepcopy(scenario_body.get("behavior")),
                "evaluation": copy.deepcopy(scenario_body.get("evaluation")),
                "scene": scene,
                "schema": SCENARIO_PLAN_SCHEMA,
            }
        )
        scenario_plan = ScenarioPlan(
            schema=SCENARIO_PLAN_SCHEMA,
            source=frozen_scenario_source,
            scene=frozen_scenario_scene,
            behavior=frozen_behavior,
            evaluation=frozen_evaluation,
            digest=scenario_digest,
        )
        components = tuple(
            sorted(resolved_components.values(), key=lambda item: (item.identity, item.version, item.variant))
        )
        plan_without_digest = {
            "authoring_sha256": authoring_sha256,
            "backend": backend,
            "components": [component.to_dict(portable=True) for component in components],
            "control": control,
            "effective_sha256": effective_sha256,
            "entities": entities,
            "name": name.strip(),
            "plugins": portable_plugins,
            "provenance": provenance,
            "runtime": runtime,
            "scenario": scenario_plan.to_dict(),
            "schema": "fastsim-execution-plan/2",
        }
        _validate_compiled_portable_value(plan_without_digest, "execution_plan")
        plan_digest = content_digest(plan_without_digest)
        plan = ExecutionPlan(
            schema="fastsim-execution-plan/2",
            name=name.strip(),
            backend=backend,
            runtime=frozen_runtime,
            scenario=scenario_plan,
            entities=frozen_entities,
            control=frozen_control,
            plugins=frozen_plugins,
            components=components,
            provenance=frozen_provenance,
            authoring_sha256=authoring_sha256,
            effective_sha256=effective_sha256,
            digest=plan_digest,
        )
        return CompiledRun(
            source=source,
            authoring=frozen_authoring,
            effective=frozen_effective,
            execution_plan=plan,
        )

    def materialize_file(
        self,
        path: str | Path,
        *,
        backend_override: str | None = None,
        launch_profile_override: str | None = None,
    ) -> dict[str, Any]:
        """Compile and emit runnable expanded ``fastsim/2`` authoring."""

        compile_failure: tuple[Diagnostic, ...] | None = None
        try:
            compiled = self.compile_file(
                path,
                backend_override=backend_override,
                launch_profile_override=launch_profile_override,
            )
        except ConfigCompileError as exc:
            compile_failure = _detached_config_diagnostics(exc)
            compiled = None
        path = ""
        backend_override = None
        launch_profile_override = None
        if compile_failure is not None:
            raise ConfigCompileError(compile_failure) from None
        assert compiled is not None
        return materialize_run(compiled)

    def materialize_mapping(
        self,
        data: Mapping[str, Any],
        *,
        source: str = "<memory>",
        source_base: str | Path | None = None,
        backend_override: str | None = None,
        launch_profile_override: str | None = None,
    ) -> dict[str, Any]:
        """Compile a mapping and emit runnable expanded ``fastsim/2`` authoring."""

        compile_failure: tuple[Diagnostic, ...] | None = None
        try:
            compiled = self.compile_mapping(
                data,
                source=source,
                source_base=source_base,
                backend_override=backend_override,
                launch_profile_override=launch_profile_override,
            )
        except ConfigCompileError as exc:
            compile_failure = _detached_config_diagnostics(exc)
            compiled = None
        data = None
        source = ""
        source_base = None
        backend_override = None
        launch_profile_override = None
        if compile_failure is not None:
            raise ConfigCompileError(compile_failure) from None
        assert compiled is not None
        return materialize_run(compiled)

    def compile_locked(
        self,
        path: str | Path,
        lock_path: str | Path,
        *,
        launch_profile_override: str | None = None,
    ) -> CompiledRun:
        if launch_profile_override is not None:
            launch_profile_override = None
            path = ""
            lock_path = ""
            raise ConfigCompileError(
                [
                    Diagnostic(
                        code="LOCK_LAUNCH_PROFILE_OVERRIDE_FORBIDDEN",
                        message="launch_profile cannot override a locked Run",
                        path="runtime.launch_profile",
                    )
                ]
            ) from None
        resolved_lock_path, lock_path_failure = _resolve_config_path(lock_path)
        lock_path = ""
        if lock_path_failure is not None or resolved_lock_path is None:
            verification = LockVerification(
                False,
                "<invalid-lock-path>",
                "",
                0,
                (f"LOCK_READ_FAILED: lock path is invalid ({lock_path_failure or 'unavailable'})",),
            )
        else:
            try:
                lock = _load_lock(resolved_lock_path)
            except ConfigCompileError as exc:
                verification = _lock_error_verification(resolved_lock_path, exc)
            else:
                verification = self._verify_loaded_lock(resolved_lock_path, lock)
        if not verification.valid:
            path = ""
            raise ConfigCompileError(
                [
                    Diagnostic(
                        code="LOCK_VERIFICATION_FAILED",
                        message="; ".join(verification.problems),
                        path=verification.lock_path,
                    )
                ]
            )
        compile_failure: tuple[Diagnostic, ...] | None = None
        try:
            compiled = self.compile_file(path)
        except ConfigCompileError as exc:
            compile_failure = _detached_config_diagnostics(exc)
            compiled = None
        path = ""
        if compile_failure is not None:
            raise ConfigCompileError(compile_failure) from None
        assert compiled is not None
        expected = compiled.execution_plan.to_dict(portable=True)
        locked_content = {
            "plan": lock.get("plan"),
            "resource_locations": lock.get("resource_locations", []),
        }
        if lock.get("plan") != expected or lock.get("lock_digest") != content_digest(locked_content):
            raise ConfigCompileError(
                [
                    Diagnostic(
                        code="LOCK_MISMATCH",
                        message="compiled ExecutionPlan does not match the lock; update must be explicit",
                        path=str(resolved_lock_path),
                    )
                ]
            )
        return compiled

    def verify_lock(self, lock_path: str | Path) -> LockVerification:
        path, path_failure = _resolve_config_path(lock_path)
        lock_path = ""
        if path_failure is not None or path is None:
            return LockVerification(
                False,
                "<invalid-lock-path>",
                "",
                0,
                (f"LOCK_READ_FAILED: lock path is invalid ({path_failure or 'unavailable'})",),
            )
        try:
            lock = _load_lock(path)
        except ConfigCompileError as exc:
            return _lock_error_verification(path, exc)
        return self._verify_loaded_lock(path, lock)

    def _verify_loaded_lock(self, path: Path, lock: dict[str, Any]) -> LockVerification:
        problems: list[str] = []
        _validate_lock_structure(lock, problems)
        plan_value = lock.get("plan")
        plan: dict[str, Any] = plan_value if isinstance(plan_value, dict) else {}
        plan_digest_value = plan.get("digest")
        plan_digest = plan_digest_value if isinstance(plan_digest_value, str) else ""
        resource_locations_value = lock.get("resource_locations")
        resource_locations: list[Any] = resource_locations_value if isinstance(resource_locations_value, list) else []
        if _is_portable_schema_value(lock):
            locked_content = {"plan": plan, "resource_locations": resource_locations}
            if lock.get("lock_digest") != content_digest(locked_content):
                problems.append("lock.lock_digest does not match canonical plan content")
            plan_without_digest = dict(plan)
            plan_without_digest.pop("digest", None)
            if plan_digest != content_digest(plan_without_digest):
                problems.append("lock.plan.digest does not match canonical plan content")
        else:
            problems.append("lock contains values outside the portable configuration model")
        expected_resources: Counter[tuple[str, str, str, str, str]] = Counter()
        components_value = plan.get("components")
        components: list[Any] = components_value if isinstance(components_value, list) else []
        for component in components:
            if not isinstance(component, dict):
                continue
            resources = component.get("resources", [])
            if not isinstance(resources, list):
                continue
            for resource in resources:
                if not isinstance(resource, dict):
                    continue
                identity_values = (
                    component.get("identity"),
                    component.get("version"),
                    component.get("variant"),
                    resource.get("name"),
                    resource.get("sha256"),
                )
                if all(isinstance(item, str) for item in identity_values):
                    identity = (
                        str(identity_values[0]),
                        str(identity_values[1]),
                        str(identity_values[2]),
                        str(identity_values[3]),
                        str(identity_values[4]),
                    )
                    expected_resources[identity] += 1
        plugins_value = plan.get("plugins")
        plugins: dict[Any, Any] = plugins_value if isinstance(plugins_value, dict) else {}
        for instance, plugin in plugins.items():
            if not isinstance(instance, str) or not isinstance(plugin, dict):
                continue
            component = plugin.get("component")
            requirements = plugin.get("requirements")
            if not isinstance(component, dict) or not isinstance(requirements, dict):
                continue
            artifacts = requirements.get("artifacts")
            if not isinstance(artifacts, dict):
                continue
            for artifact_id, artifact in artifacts.items():
                if not isinstance(artifact_id, str) or not isinstance(artifact, dict):
                    continue
                identity_values = (
                    component.get("identity"),
                    component.get("version"),
                    component.get("variant"),
                    f"plugin/{instance}/{artifact_id}",
                    artifact.get("sha256"),
                )
                if all(isinstance(item, str) for item in identity_values):
                    identity = (
                        str(identity_values[0]),
                        str(identity_values[1]),
                        str(identity_values[2]),
                        str(identity_values[3]),
                        str(identity_values[4]),
                    )
                    expected_resources[identity] += 1
        found_resources: Counter[tuple[str, str, str, str, str]] = Counter()
        io_candidates: list[tuple[int, str, tuple[str, str, str, str, str]]] = []
        for location_index, location in enumerate(resource_locations):
            if not isinstance(location, dict):
                continue
            identity_values = (
                location.get("component"),
                location.get("version"),
                location.get("variant"),
                location.get("name"),
                location.get("sha256"),
            )
            if not all(isinstance(item, str) for item in identity_values):
                continue
            identity = (
                str(identity_values[0]),
                str(identity_values[1]),
                str(identity_values[2]),
                str(identity_values[3]),
                str(identity_values[4]),
            )
            found_resources[identity] += 1
            local_path = location.get("local_path")
            if not _lock_local_path_is_safe(local_path):
                continue
            assert isinstance(local_path, str)
            io_candidates.append((location_index, local_path, identity))
        if found_resources != expected_resources:
            problems.append("resource locations do not exactly match plan resources")

        # Lock text, digests, URI provenance, and resource identities are a
        # no-I/O admission gate.  A hand-edited or legacy lock with one unsafe
        # URI must never trigger stat/open/hash work on any listed resource.
        if problems:
            return LockVerification(False, str(path), plan_digest, 0, tuple(problems))

        checked = 0
        for location_index, local_path, identity in io_candidates:
            checked += 1
            resource_path = f"lock.resource_locations.{location_index}.local_path"
            try:
                candidate = Path(local_path)
                if not candidate.is_file():
                    problems.append(f"resource missing: {resource_path}")
                else:
                    actual_digest = file_sha256(candidate)
                    if actual_digest != identity[-1]:
                        problems.append(f"resource digest mismatch: {resource_path}")
            except (OSError, TypeError, ValueError) as exc:
                problems.append(f"resource cannot be read: {resource_path} ({_safe_type_name(type(exc))})")
        return LockVerification(not problems, str(path), plan_digest, checked, tuple(problems))

    def _compile_scenario(
        self,
        raw: dict[str, Any],
        *,
        backend: str,
        run_source_base: Path | None,
        resolved_components: dict[tuple[str, str, str], ResolvedComponent],
        provenance: dict[str, Any],
        diagnostics: list[Diagnostic],
        locations: Mapping[str, SourceLocation],
        source: str,
        run_resource_source: str,
    ) -> tuple[dict[str, Any], dict[str, Any], Path | None, str, ManifestSelection | None, str]:
        if "use" not in raw:
            body = validate_scenario_body(raw, path="scenario", diagnostics=diagnostics)
            if body is None or diagnostics:
                return (
                    {"scene": {}},
                    {"kind": "inline", "authoring_path": "scenario"},
                    run_source_base,
                    source,
                    None,
                    run_resource_source,
                )
            for section in ("scene", "behavior", "evaluation"):
                if section in body and not body[section]:
                    provenance[f"scenario.{section}"] = {
                        "authoring_path": f"scenario.{section}",
                        "kind": "authoring",
                        "source": source,
                    }
            for section in ("behavior", "evaluation"):
                if section not in body:
                    provenance[f"scenario.{section}"] = {
                        "authoring_path": "scenario",
                        "kind": "scenario_section_absent",
                        "source": source,
                    }
            return (
                copy.deepcopy(body),
                {"kind": "inline", "authoring_path": "scenario"},
                run_source_base,
                source,
                None,
                run_resource_source,
            )

        inline_siblings = sorted(set(raw) & {"scene", "behavior", "evaluation"})
        if inline_siblings:
            diagnostics.append(
                _diagnostic(
                    "SCENARIO_REFERENCE_INLINE_CONFLICT",
                    "scenario.use cannot coexist with inline sections",
                    "scenario",
                    locations,
                    source,
                    actual=inline_siblings,
                )
            )
        for field in sorted(set(raw) - {"use", "scene", "behavior", "evaluation"}):
            diagnostics.append(
                _diagnostic(
                    "UNKNOWN_SCENARIO_FIELD",
                    "referenced Scenario accepts only use",
                    f"scenario.{field}",
                    locations,
                    source,
                    actual=field,
                )
            )
        requested = raw.get("use")
        if not isinstance(requested, str):
            diagnostics.append(
                _diagnostic(
                    "COMPONENT_USE_REQUIRED",
                    "scenario.use must be a component reference string",
                    "scenario.use",
                    locations,
                    source,
                )
            )
            return (
                {"scene": {}},
                {"kind": "inline", "authoring_path": "scenario"},
                run_source_base,
                source,
                None,
                run_resource_source,
            )
        try:
            scenario_reference = ComponentReference.parse(requested)
        except (TypeError, ValueError):
            scenario_reference = None
        if scenario_reference is None or scenario_reference.scheme != "scenario":
            diagnostics.append(
                _diagnostic(
                    "SCENARIO_REFERENCE_SCHEME_REQUIRED",
                    "scenario.use must use the scenario:// scheme",
                    "scenario.use",
                    locations,
                    source,
                )
            )
            return (
                {"scene": {}},
                {"kind": "inline", "authoring_path": "scenario"},
                run_source_base,
                source,
                None,
                run_resource_source,
            )
        try:
            selection = self._registry.resolve(requested, backend)
        except ConfigCompileError as exc:
            diagnostics.extend(_repath_diagnostics(exc.diagnostics, "scenario.use", locations, source))
            return (
                {"scene": {}},
                {"kind": "inline", "authoring_path": "scenario"},
                run_source_base,
                source,
                None,
                run_resource_source,
            )
        if selection.manifest.kind != "scenario":
            diagnostics.append(
                _diagnostic(
                    "SCENARIO_KIND_MISMATCH",
                    "scenario.use must select kind 'scenario'",
                    "scenario.use",
                    locations,
                    source,
                    actual=selection.manifest.kind,
                )
            )
            return (
                {"scene": {}},
                {"kind": "inline", "authoring_path": "scenario"},
                run_source_base,
                source,
                None,
                run_resource_source,
            )
        component_diagnostic_start = len(diagnostics)
        component = self._resolve_component(selection, diagnostics, path="scenario.use")
        _attach_missing_diagnostic_source(diagnostics, component_diagnostic_start, selection.manifest.source)
        if component is None:
            return (
                {"scene": {}},
                {"kind": "inline", "authoring_path": "scenario"},
                run_source_base,
                source,
                None,
                run_resource_source,
            )
        _merge_resolved_component(resolved_components, component)
        body_value = thaw(selection.manifest.defaults)
        body_diagnostic_start = len(diagnostics)
        body = validate_scenario_body(body_value, path="scenario", diagnostics=diagnostics, manifest=True)
        _attach_missing_diagnostic_source(diagnostics, body_diagnostic_start, selection.manifest.source)
        if body is None:
            body = {"scene": {}}
        _record_scenario_component_provenance(body, component, provenance)
        scenario_source = {
            "kind": "component",
            "requested": requested,
            "identity": component.identity,
            "version": component.version,
            "variant": component.variant,
            "manifest_sha256": component.manifest_sha256,
        }
        manifest_base = source_base_from(
            source=selection.manifest.source,
            source_base=None,
        )
        return (
            copy.deepcopy(body),
            scenario_source,
            manifest_base,
            selection.manifest.source,
            selection,
            selection.resource_source,
        )

    def _compile_scene(
        self,
        raw: dict[str, Any],
        *,
        backend: str,
        asset_source_base: Path | None,
        asset_owner_source: str,
        asset_owner_selection: ManifestSelection | None,
        asset_owner_resource_source: str,
        resolved_components: dict[tuple[str, str, str], ResolvedComponent],
        provenance: dict[str, Any],
        diagnostics: list[Diagnostic],
        locations: Mapping[str, SourceLocation],
        source: str,
    ) -> tuple[dict[str, Any], dict[str, str], dict[str, ResolvedComponent]]:
        scene_path = "scenario.scene"
        _unknown_fields(raw, _SCENE_FIELDS | {"compliant_connections"}, scene_path, diagnostics, locations, source)
        result: dict[str, Any] = {group: {} for group in _SCENE_FIELDS if group != "environment"}
        aliases: dict[str, str] = {}
        entity_components: dict[str, ResolvedComponent] = {}
        environment_present = "environment" in raw
        environment = raw.get("environment")
        if environment_present:
            if isinstance(environment, dict):
                compiled = self._compile_instance(
                    environment,
                    group="environment",
                    name="environment",
                    expected_kind="environment",
                    backend=backend,
                    asset_source_base=asset_source_base,
                    asset_owner_source=asset_owner_source,
                    asset_owner_selection=asset_owner_selection,
                    asset_owner_resource_source=asset_owner_resource_source,
                    resolved_components=resolved_components,
                    provenance=provenance,
                    diagnostics=diagnostics,
                    path=f"{scene_path}.environment",
                    locations=locations,
                    source=source,
                )
                if compiled is not None:
                    result["environment"] = compiled[0]
                    aliases["environment"] = "environment"
                    entity_components["environment"] = compiled[1]
            else:
                diagnostics.append(
                    _diagnostic(
                        "MAPPING_REQUIRED",
                        "scenario.scene.environment must be a mapping",
                        f"{scene_path}.environment",
                        locations,
                        source,
                    )
                )
        seen_names: dict[str, str] = {"environment": "environment"} if environment_present else {}
        for group, expected_kind in _GROUP_KIND.items():
            if group == "environment":
                continue
            group_raw = raw.get(group, {})
            if not isinstance(group_raw, dict):
                diagnostics.append(
                    _diagnostic(
                        "MAPPING_REQUIRED",
                        f"scenario.scene.{group} must be a mapping",
                        f"{scene_path}.{group}",
                        locations,
                        source,
                    )
                )
                continue
            for name, instance in group_raw.items():
                path = f"{scene_path}.{group}.{name}"
                if not isinstance(name, str) or _IDENTIFIER_RE.fullmatch(name) is None:
                    diagnostics.append(
                        _diagnostic(
                            "INVALID_ENTITY_NAME",
                            "entity names must start with a letter and contain letters, digits, '_' or '-'",
                            path,
                            locations,
                            source,
                        )
                    )
                    continue
                if name in seen_names:
                    diagnostics.append(
                        _diagnostic(
                            "DUPLICATE_ENTITY_NAME",
                            f"entity name is already used by {seen_names[name]}",
                            path,
                            locations,
                            source,
                        )
                    )
                    continue
                seen_names[name] = group
                if not isinstance(instance, dict):
                    diagnostics.append(
                        _diagnostic("MAPPING_REQUIRED", "entity instance must be a mapping", path, locations, source)
                    )
                    continue
                compiled = self._compile_instance(
                    instance,
                    group=group,
                    name=name,
                    expected_kind=expected_kind,
                    backend=backend,
                    asset_source_base=asset_source_base,
                    asset_owner_source=asset_owner_source,
                    asset_owner_selection=asset_owner_selection,
                    asset_owner_resource_source=asset_owner_resource_source,
                    resolved_components=resolved_components,
                    provenance=provenance,
                    diagnostics=diagnostics,
                    path=path,
                    locations=locations,
                    source=source,
                )
                if compiled is None:
                    continue
                result[group][name] = compiled[0]
                qualified = f"{group}.{name}"
                aliases[name] = qualified
                aliases[qualified] = qualified
                entity_components[qualified] = compiled[1]
        if "compliant_connections" in raw:
            try:
                connections = normalize_connections(
                    raw["compliant_connections"],
                    {f"objects.{name}" for name, item in result["objects"].items() if item.get("enabled", True)},
                )
                if connections:
                    result["compliant_connections"] = connections
            except ValueError as error:
                diagnostics.append(
                    _diagnostic(
                        "INVALID_COMPLIANT_CONNECTION", str(error),
                        f"{scene_path}.compliant_connections", locations, source,
                    )
                )
        return result, aliases, entity_components

    def _compile_instance(
        self,
        raw: dict[str, Any],
        *,
        group: str,
        name: str,
        expected_kind: str,
        backend: str,
        asset_source_base: Path | None,
        asset_owner_source: str,
        asset_owner_selection: ManifestSelection | None,
        asset_owner_resource_source: str,
        resolved_components: dict[tuple[str, str, str], ResolvedComponent],
        provenance: dict[str, Any],
        diagnostics: list[Diagnostic],
        path: str,
        locations: Mapping[str, SourceLocation],
        source: str,
    ) -> tuple[dict[str, Any], ResolvedComponent] | None:
        allowed_instance_fields = _INSTANCE_FIELDS | (set(FLUID_DECLARATION_FIELDS) if group == "fluids" else set())
        _unknown_fields(raw, allowed_instance_fields, path, diagnostics, locations, source)
        has_use = "use" in raw
        has_asset = "asset" in raw
        if has_use and has_asset:
            diagnostics.append(
                _diagnostic(
                    "ENTITY_SOURCE_CONFLICT",
                    "entity cannot contain both use and asset",
                    path,
                    locations,
                    source,
                )
            )
            return None
        if not has_use and not has_asset:
            diagnostics.append(
                _diagnostic(
                    "ENTITY_SOURCE_REQUIRED",
                    "entity requires exactly one of use or asset",
                    path,
                    locations,
                    source,
                )
            )
            return None

        selection: ManifestSelection | None = None
        component: ResolvedComponent | None
        if has_asset:
            raw_asset = raw.get("asset")
            semantic_validation_start = len(diagnostics)
            if isinstance(raw_asset, dict):
                raw_semantics = raw_asset.get("semantics", {})
                if isinstance(raw_semantics, dict):
                    validate_component_semantics(
                        expected_kind,
                        raw_semantics,
                        path=f"{path}.asset",
                        diagnostics=diagnostics,
                    )
                else:
                    diagnostics.append(
                        Diagnostic(
                            code="MAPPING_REQUIRED",
                            message="semantics must be a mapping",
                            path=f"{path}.asset.semantics",
                        )
                    )
            if len(diagnostics) != semantic_validation_start:
                return None
            if asset_owner_selection is None:

                def resolve_inline_resource(
                    uri: str,
                    *,
                    base_dir: Path,
                    expected_sha256: str | None,
                ):
                    return self._registry.resolve_inline_resource(
                        uri,
                        base_dir=base_dir,
                        expected_sha256=expected_sha256,
                        resolver=self._resolver,
                    )

                resource_resolver = resolve_inline_resource
            else:

                def resolve_scenario_resource(
                    uri: str,
                    *,
                    base_dir: Path,
                    expected_sha256: str | None,
                ):
                    return self._registry.resolve_resource(
                        asset_owner_selection,
                        uri,
                        base_dir=base_dir,
                        expected_sha256=expected_sha256,
                        resolver=self._resolver,
                    )

                resource_resolver = resolve_scenario_resource

            component = compile_inline_asset(
                raw.get("asset"),
                entity_kind=expected_kind,
                resolver=self._resolver,
                resolve_resource=resource_resolver,
                source_base=asset_source_base,
                source=asset_owner_source,
                resource_source=asset_owner_resource_source,
                path=f"{path}.asset",
                diagnostics=diagnostics,
            )
            defaults: dict[str, Any] = {}
        else:
            requested = raw.get("use")
            if not isinstance(requested, str):
                diagnostics.append(
                    _diagnostic(
                        "COMPONENT_USE_REQUIRED",
                        "entity use must be a component reference string",
                        f"{path}.use",
                        locations,
                        source,
                    )
                )
                return None
            try:
                selection = self._registry.resolve(requested, backend)
            except ConfigCompileError as exc:
                diagnostics.extend(_repath_diagnostics(exc.diagnostics, f"{path}.use", locations, source))
                return None
            if selection.manifest.kind == "scenario":
                diagnostics.append(
                    _diagnostic(
                        "RECURSIVE_SCENARIO_REFERENCE_FORBIDDEN",
                        "referenced Scenario cannot reference another Scenario",
                        f"{path}.use",
                        locations,
                        source,
                    )
                )
                return None
            if selection.manifest.kind != expected_kind:
                diagnostics.append(
                    _diagnostic(
                        "ENTITY_KIND_MISMATCH",
                        f"scenario.scene.{group} requires kind {expected_kind!r}, got {selection.manifest.kind!r}",
                        f"{path}.use",
                        locations,
                        source,
                    )
                )
                return None
            component = self._resolve_component(selection, diagnostics, path=f"{path}.use")
            defaults = (
                _deep_merge(thaw(component.defaults), _variant_mapping(selection, "defaults"))
                if component is not None
                else {}
            )
        if component is None:
            return None
        if has_asset:
            validate_component_semantics(
                expected_kind,
                thaw(component.semantics),
                path=f"{path}.asset",
                diagnostics=diagnostics,
            )
        _merge_resolved_component(resolved_components, component)
        user_values = {field: copy.deepcopy(value) for field, value in raw.items() if field not in {"use", "asset"}}
        authored_params = user_values.get("params")
        if isinstance(authored_params, dict) and "contact_compliance" in authored_params:
            authored_compliance = authored_params["contact_compliance"]
            if authored_compliance is None or authored_compliance == {}:
                diagnostics.append(Diagnostic(
                    code="CONTACT_COMPLIANCE_MAPPING_REQUIRED",
                    message="explicit contact_compliance must be a non-empty, non-null mapping; omit to inherit",
                    path=f"{path}.params.contact_compliance",
                ))
        merged = _deep_merge(defaults, user_values)
        allowed_merged_fields = allowed_instance_fields - {"use", "asset"}
        _unknown_fields(merged, allowed_merged_fields, path, diagnostics, locations, source)
        pose = _compile_pose(merged.get("pose", {}), f"{path}.pose", diagnostics)
        scale = _compile_scale(merged.get("scale", [1.0, 1.0, 1.0]), f"{path}.scale", diagnostics)
        initial_state = merged.get("initial_state", {})
        params = merged.get("params", {})
        mount = merged.get("mount")
        enabled = merged.get("enabled", True)
        static = merged.get("static", True) if group == "environment" else None
        if not isinstance(initial_state, dict):
            diagnostics.append(
                Diagnostic(
                    code="MAPPING_REQUIRED", message="initial_state must be a mapping", path=f"{path}.initial_state"
                )
            )
            initial_state = {}
        else:
            _validate_finite_tree(initial_state, f"{path}.initial_state", diagnostics)
            _validate_articulated_initial_state(
                initial_state,
                component,
                expected_kind=expected_kind,
                path=f"{path}.initial_state",
                diagnostics=diagnostics,
            )
        if not isinstance(params, dict):
            diagnostics.append(
                Diagnostic(code="MAPPING_REQUIRED", message="params must be a mapping", path=f"{path}.params")
            )
            params = {}
        if not isinstance(enabled, bool):
            diagnostics.append(
                Diagnostic(code="BOOLEAN_REQUIRED", message="enabled must be boolean", path=f"{path}.enabled")
            )
            enabled = True
        if group != "environment" and "static" in merged:
            diagnostics.append(
                Diagnostic(
                    code="ENVIRONMENT_STATIC_ONLY",
                    message="static is only valid on scenario.scene.environment",
                    path=f"{path}.static",
                )
            )
        if group == "environment" and not isinstance(static, bool):
            diagnostics.append(
                Diagnostic(code="BOOLEAN_REQUIRED", message="static must be boolean", path=f"{path}.static")
            )
            static = True
        _validate_config_schema(
            params,
            thaw(component.config_schema),
            f"{path}.params",
            diagnostics,
            component=component.identity,
        )
        compiled_capture_tolerances = compile_planning_capture_tolerances(
            params, entity_kind=expected_kind,
            component_semantics=thaw(component.semantics),
            component_config_schema=thaw(component.config_schema),
            path=f"{path}.params", diagnostics=diagnostics,
        )
        if compiled_capture_tolerances is not None:
            params[PLANNING_CAPTURE_TOLERANCES_PARAM] = compiled_capture_tolerances
        compiled_compliance = _compile_contact_compliance(
            params, entity_kind=expected_kind, run_backend=backend,
            component_config_schema=thaw(component.config_schema),
            path=f"{path}.params", diagnostics=diagnostics,
        )
        if compiled_compliance is not None:
            params["contact_compliance"] = compiled_compliance
        compiled_drive = _compile_articulation_drive_profile(
            params,
            entity_kind=expected_kind,
            run_backend=backend,
            component_variant=component.variant,
            component_semantics=thaw(component.semantics),
            component_config_schema=thaw(component.config_schema),
            path=f"{path}.params",
            diagnostics=diagnostics,
        )
        if compiled_drive is not None:
            params[_ARTICULATION_DRIVE_PARAM] = compiled_drive
        if mount is not None and not isinstance(mount, str):
            diagnostics.append(
                Diagnostic(code="INVALID_MOUNT", message="mount must be a semantic path string", path=f"{path}.mount")
            )
            mount = None
        resources = [resource.to_scenario_dict() for resource in component.resources]
        compiled = {
            "capabilities": list(component.capabilities),
            "component": {
                "identity": component.identity,
                "manifest_sha256": component.manifest_sha256,
                "variant": component.variant,
                "version": component.version,
            },
            "enabled": enabled,
            "id": "environment" if group == "environment" else f"{group}.{name}",
            "initial_state": initial_state,
            "kind": expected_kind,
            "mount": mount,
            "params": params,
            "pose": pose,
            "resources": resources,
            "scale": scale,
            "semantics": thaw(component.semantics),
        }
        if group == "environment":
            compiled["static"] = static
        if group == "fluids":
            reservoirs, emitters = compile_fluid_declarations(
                merged.get("reservoirs"),
                merged.get("emitters"),
                fluid_id=f"fluids.{name}",
                path=path,
                diagnostics=diagnostics,
            )
            if (reservoirs or emitters) and not enabled:
                diagnostics.append(
                    Diagnostic(
                        code="DISABLED_FLUID_DECLARATION",
                        message="reservoirs and emitters require an enabled fluid entity",
                        path=path,
                    )
                )
            if reservoirs:
                compiled["reservoirs"] = reservoirs
            if emitters:
                compiled["emitters"] = emitters
        _record_component_provenance(path, component, defaults, raw, provenance, source=source)
        return compiled, component

    def _resolve_component(
        self,
        selection: ManifestSelection,
        diagnostics: list[Diagnostic],
        *,
        path: str,
    ) -> ResolvedComponent | None:
        manifest = selection.manifest
        variant = thaw(selection.variant)
        assert isinstance(variant, dict)
        capabilities = tuple(sorted(set(manifest.capabilities) | set(variant.get("capabilities", []))))
        requires = tuple(sorted(set(manifest.requires) | set(variant.get("requires", []))))
        semantics_data = _deep_merge(thaw(manifest.semantics), variant.get("semantics", {}))
        defaults_data = _deep_merge(thaw(manifest.defaults), variant.get("defaults", {}))
        semantic_validation_start = len(diagnostics)
        validate_component_semantics(
            manifest.kind,
            semantics_data,
            path=path,
            diagnostics=diagnostics,
        )
        if len(diagnostics) != semantic_validation_start:
            return None
        resources: list[ResourceRecord] = []
        manifest_path = Path(manifest.source)
        base_dir = manifest_path.parent if manifest_path.is_absolute() else Path.cwd()
        resources_data = variant.get("resources", {})
        if not isinstance(resources_data, dict):
            diagnostics.append(
                Diagnostic(code="INVALID_RESOURCE_MAP", message="variant resources must be a mapping", path=path)
            )
            return None
        for name, resource in sorted(resources_data.items()):
            if not isinstance(resource, dict) or not isinstance(resource.get("uri"), str):
                diagnostics.append(
                    Diagnostic(code="INVALID_RESOURCE", message="resource requires a uri", path=f"{path}.{name}")
                )
                continue
            resource_uri = _join_owned_resource_uri(selection.resource_source, resource["uri"])
            if resource_uri is None:
                diagnostics.append(
                    Diagnostic(
                        code="INVALID_RESOURCE_URI",
                        message="resource URI is malformed or exceeds the portable length limit",
                        path=f"{path}.resources.{name}",
                    )
                )
                continue
            try:
                resolved = self._registry.resolve_resource(
                    selection,
                    resource_uri,
                    base_dir=base_dir,
                    expected_sha256=resource.get("sha256"),
                    resolver=self._resolver,
                )
            except ConfigCompileError as exc:
                diagnostics.extend(
                    Diagnostic(
                        code=item.code,
                        message=item.message,
                        path=f"{path}.resources.{name}",
                        actual=item.actual,
                    )
                    for item in exc.diagnostics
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
                        path=f"{path}.resources.{name}",
                        actual=_INVALID_RESOURCE_URI_ACTUAL,
                    )
                )
                continue
            resources.append(
                ResourceRecord(
                    name=name,
                    role=str(resource.get("role", name)),
                    format=str(resource.get("format", resolved.local_path.suffix.lstrip(".") or "binary")),
                    requested_uri=resolved.requested_uri,
                    resolved_uri=resolved.resolved_uri,
                    local_path=str(resolved.local_path),
                    sha256=resolved.sha256,
                    cache_hit=resolved.cache_hit,
                    dependencies=tuple(resource.get("dependencies", ())),
                )
            )
        if any(item.path.startswith(f"{path}.resources.") for item in diagnostics):
            return None
        frozen_semantics = freeze(semantics_data)
        frozen_defaults = freeze(defaults_data)
        assert isinstance(frozen_semantics, FrozenDict)
        assert isinstance(frozen_defaults, FrozenDict)
        return ResolvedComponent(
            requested=f"{manifest.identity}@{manifest.version}",
            identity=manifest.identity,
            version=str(manifest.version),
            kind=manifest.kind,
            manifest_sha256=manifest.digest,
            manifest_source=sanitize_uri(manifest.source),
            variant=selection.variant_name,
            capabilities=capabilities,
            requires=requires,
            semantics=frozen_semantics,
            defaults=frozen_defaults,
            config_schema=manifest.config_schema,
            resources=tuple(resources),
        )

    def _compile_control(
        self,
        raw: dict[str, Any],
        *,
        scene: dict[str, Any],
        provenance: dict[str, Any],
        diagnostics: list[Diagnostic],
        locations: Mapping[str, SourceLocation],
        source: str,
    ) -> dict[str, Any]:
        _unknown_fields(raw, _CONTROL_FIELDS, "control", diagnostics, locations, source)
        robots = scene.get("robots", {})
        enabled_robots = {
            name: robot for name, robot in robots.items() if isinstance(robot, dict) and robot.get("enabled", True)
        }
        default_robot = raw.get("default_robot")
        if default_robot is None and len(enabled_robots) == 1:
            default_robot = next(iter(enabled_robots))
            provenance["control.default_robot"] = {"kind": "derived", "source": "single_robot"}
        elif default_robot is not None and (not isinstance(default_robot, str) or default_robot not in robots):
            diagnostics.append(
                Diagnostic(
                    code="ROBOT_REFERENCE_NOT_FOUND",
                    message="default_robot does not name a configured robot",
                    path="control.default_robot",
                    actual=default_robot,
                    suggestions=tuple(sorted(robots)),
                )
            )
        elif isinstance(default_robot, str) and default_robot not in enabled_robots:
            diagnostics.append(
                Diagnostic(
                    code="ROBOT_REFERENCE_DISABLED",
                    message="default_robot names a disabled robot",
                    path="control.default_robot",
                    actual=default_robot,
                    suggestions=tuple(sorted(enabled_robots)),
                )
            )

        precedence_raw = raw.get("precedence")
        precedence: list[str] | None = None
        if precedence_raw is not None:
            if not isinstance(precedence_raw, list):
                diagnostics.append(
                    Diagnostic(
                        code="CONTROL_PRECEDENCE_LIST_REQUIRED",
                        message="control.precedence must be a list of plugin instance names",
                        path="control.precedence",
                    )
                )
                precedence = []
            else:
                precedence = []
                for index, plugin_name in enumerate(precedence_raw):
                    if not isinstance(plugin_name, str) or _IDENTIFIER_RE.fullmatch(plugin_name) is None:
                        diagnostics.append(
                            Diagnostic(
                                code="INVALID_CONTROL_PRECEDENCE_ENTRY",
                                message="precedence entries must be plugin instance names",
                                path=f"control.precedence.{index}",
                                actual=plugin_name,
                            )
                        )
                        continue
                    if plugin_name in precedence:
                        diagnostics.append(
                            Diagnostic(
                                code="DUPLICATE_CONTROL_PRECEDENCE_ENTRY",
                                message="a control plugin may appear only once in precedence",
                                path=f"control.precedence.{index}",
                                actual=plugin_name,
                            )
                        )
                        continue
                    precedence.append(plugin_name)
        return {"default_robot": default_robot, "precedence": precedence}

    def _select_model_services(
        self, raw: dict[str, Any], bindings: dict[str, dict[str, str]], *, backend: str,
    ) -> dict[str, dict[str, str]]:
        if not bindings:
            return {}

        def is_model(name: str) -> bool:
            value = raw.get(name)
            use = (
                f"plugin://fastsim/{name}" if value is True
                else value.get("use") if isinstance(value, dict) else None
            )
            if not isinstance(use, str):
                return False
            try:
                return self._registry.resolve(use, backend).manifest.identity in {
                    "plugin://fastsim/model", "plugin://fastsim/model-paused",
                }
            except ConfigCompileError:
                return False

        if "*" in bindings:
            candidates = [name for name in raw if is_model(name)]
            if len(candidates) != 1:
                raise ConfigCompileError([Diagnostic(
                    code="MODEL_SERVICE_BINDING_AMBIGUOUS",
                    message="a bare model service requires exactly one enabled model plugin; use named bindings",
                    path="model_services",
                )])
            return {candidates[0]: bindings["*"]}
        for name in bindings:
            if not is_model(name):
                raise ConfigCompileError([Diagnostic(
                    code="MODEL_SERVICE_BINDING_TARGET_INVALID",
                    message=(
                        "model service binding must target an enabled plugin://fastsim/model or model-paused instance"
                    ),
                    path=f"plugins.{name}",
                )])
        return bindings

    def _compile_plugins(
        self,
        raw: dict[str, Any],
        *,
        model_services: dict[str, dict[str, str]],
        backend: str,
        scene: dict[str, Any],
        scenario_sections: frozenset[str],
        entity_aliases: dict[str, str],
        control: dict[str, Any],
        resolved_components: dict[tuple[str, str, str], ResolvedComponent],
        provenance: dict[str, Any],
        diagnostics: list[Diagnostic],
        locations: Mapping[str, SourceLocation],
        source: str,
    ) -> dict[str, Any]:
        result: dict[str, Any] = {}
        for name, raw_item in raw.items():
            path = f"plugins.{name}"
            if not isinstance(name, str) or _IDENTIFIER_RE.fullmatch(name) is None:
                diagnostics.append(
                    Diagnostic(code="INVALID_PLUGIN_NAME", message="plugin instance name is invalid", path=path)
                )
                continue

            if raw_item is False:
                continue
            if raw_item is True:
                item: dict[str, Any] = {"use": f"plugin://fastsim/{name}"}
            elif isinstance(raw_item, dict):
                item = copy.deepcopy(raw_item)
            else:
                diagnostics.append(
                    Diagnostic(
                        code="PLUGIN_MAPPING_OR_BOOLEAN_REQUIRED",
                        message="plugin must be a mapping, true shorthand, or false",
                        path=path,
                    )
                )
                continue

            for key in sorted(set(item) - _PLUGIN_FIELDS):
                if key == "enabled":
                    message = "plugin presence means enabled; use false to disable the official shorthand"
                elif key == "priority":
                    message = "priority cannot be self-assigned; core derives authority from control.precedence"
                else:
                    message = (
                        "explicit Plugin instances only accept use, access, session, bindings, and config; "
                        "move private business settings under config"
                    )
                diagnostics.append(
                    Diagnostic(
                        code="UNKNOWN_PLUGIN_FIELD",
                        message=message,
                        path=f"{path}.{key}",
                        suggestions=(f"{path}.config.{key}",) if key not in {"enabled", "priority"} else (),
                    )
                )

            requested = item.get("use")
            if not isinstance(requested, str):
                diagnostics.append(
                    Diagnostic(code="COMPONENT_USE_REQUIRED", message="plugin requires use", path=f"{path}.use")
                )
                continue
            try:
                selection = self._registry.resolve(requested, backend)
            except ConfigCompileError as exc:
                diagnostics.extend(_repath_diagnostics(exc.diagnostics, f"{path}.use", locations, source))
                continue
            if selection.manifest.kind != "plugin":
                diagnostics.append(
                    Diagnostic(
                        code="PLUGIN_KIND_MISMATCH",
                        message="plugin use must resolve to kind plugin",
                        path=f"{path}.use",
                    )
                )
                continue
            component = self._resolve_component(selection, diagnostics, path=f"{path}.use")
            if component is None:
                continue
            semantics = compile_plugin_semantics(component, path, diagnostics)
            _merge_resolved_component(
                resolved_components,
                _project_plugin_component_defaults(component, semantics["artifact_selectors"]),
            )
            role = semantics["role"]
            author_config_value = item.get("config", {})
            if not isinstance(author_config_value, dict):
                diagnostics.append(
                    Diagnostic(
                        code="MAPPING_REQUIRED",
                        message="Plugin private config must be a mapping",
                        path=f"{path}.config",
                    )
                )
                author_config: dict[str, Any] = {}
            else:
                author_config = copy.deepcopy(author_config_value)
            defaults = thaw(component.defaults)
            compiled_configuration = self._compile_plugin_configuration(
                author_config,
                model_service=model_services.get(name),
                defaults=defaults,
                declaration=semantics["configuration"],
                host_component=component,
                backend=backend,
                resolved_components=resolved_components,
                path=path,
                diagnostics=diagnostics,
                source=source,
            )
            config = compiled_configuration.config
            for forbidden_field in sorted(set(config) & {"access", "session", "bindings"}):
                diagnostics.append(
                    Diagnostic(
                        code="PLUGIN_CONFIG_CORE_FIELD_FORBIDDEN",
                        message=(
                            "access, session, and bindings are core-owned Plugin blocks and cannot be "
                            "duplicated in private config"
                        ),
                        path=f"{path}.config.{forbidden_field}",
                    )
                )
            _validate_config_schema(
                config,
                thaw(component.config_schema),
                f"{path}.config",
                diagnostics,
                component=component.identity,
            )
            bindings, derived_bindings = compile_plugin_bindings(
                item.get("bindings"),
                present="bindings" in item,
                requirements=semantics["binding_policy"],
                default_robot=control.get("default_robot"),
                scene=scene,
                entity_aliases=entity_aliases,
                path=path,
                diagnostics=diagnostics,
            )
            artifacts, artifact_origins = _compile_plugin_artifacts(
                config,
                semantics["artifact_selectors"],
                resolver=self._resolver,
                source=source,
                path=path,
                diagnostics=diagnostics,
            )
            materialized_service_dependencies = materialize_plugin_service_dependencies(
                semantics["service_dependencies"],
                config,
                path=f"{path}.use.semantics.plugin.services",
                diagnostics=diagnostics,
            )
            selected_requirements = materialize_plugin_requirements(
                binding_policy=semantics["binding_policy"],
                service_dependencies=materialized_service_dependencies,
                backend_capabilities=self._capabilities_for_backend(backend),
                scenario_inputs=semantics["scenario_inputs"],
                control_discovery=semantics["control"],
                control_capable=semantics["control_capable"],
                bindings=bindings,
                default_robot=control.get("default_robot"),
                scene=scene,
                scenario_sections=scenario_sections,
                artifacts=artifacts,
                observation_demand=semantics["observation_demand"],
                media_demand=semantics["media_demand"],
                recording_sources=semantics["recording_sources"],
                backend=backend,
                config=config,
                path=path,
                diagnostics=diagnostics,
            )
            selected_access_defaults = {
                "services": list(selected_requirements["services"]),
                "control": copy.deepcopy(selected_requirements["control_groups"]),
                "observe": list(selected_requirements["observation_channels"]),
            }
            requirements, access_defaults, policy_listed = apply_plugin_access_limit(
                selected_requirements,
                selected_access_defaults,
                identity=component.identity,
                limits=self._plugin_access_limits,
                path=path,
                diagnostics=diagnostics,
            )
            if not any(requirements["control_groups"].values()):
                requirements["services"] = [
                    service for service in requirements["services"] if service not in {"control", "control.targets"}
                ]
                access_defaults["services"] = [
                    service for service in access_defaults["services"] if service not in {"control", "control.targets"}
                ]
            if not requirements["observation_channels"]:
                requirements["services"] = [
                    service for service in requirements["services"] if service != "observations"
                ]
                access_defaults["services"] = [
                    service for service in access_defaults["services"] if service != "observations"
                ]
            if "recording_sources" in requirements:
                requirements["recording_sources"] = sorted(
                    set(requirements["recording_sources"]) & set(requirements["services"])
                )
            missing_required_after_policy = sorted(
                set(materialized_service_dependencies["required"]) - set(requirements["services"])
            )
            for service in missing_required_after_policy:
                if any(
                    item.code == "PLUGIN_REQUIRED_SERVICE_UNAVAILABLE"
                    and item.path == f"{path}.use"
                    and item.actual == service
                    for item in diagnostics
                ):
                    continue
                diagnostics.append(
                    Diagnostic(
                        code="PLUGIN_REQUIRED_SERVICE_DENIED_BY_DEPLOYMENT_LIMIT",
                        message="deployment access ceiling denies a required Plugin service",
                        path=f"{path}.use",
                        actual=service,
                    )
                )
            policy_ceiling = (
                {
                    "services": selected_requirements["services"],
                    "control": selected_requirements["control_groups"],
                    "observe": selected_requirements["observation_channels"],
                }
                if self._plugin_access_limits is None
                else self._plugin_access_limits.get(
                    component.identity,
                    {"services": [], "control": {}, "observe": []},
                )
            )
            access_policy = {
                "component": component.identity,
                "listed": policy_listed,
                "manifest_sha256": component.manifest_sha256,
                "policy_digest": content_digest(policy_ceiling),
                "policy_mode": self._plugin_access_policy_mode,
                "policy_source": self._plugin_access_policy_source,
                "selector_digest": content_digest({"control": [], "observe": []}),
            }
            access = compile_plugin_access(
                item.get("access"),
                present="access" in item,
                policy_mode=self._plugin_access_policy_mode,
                role=role,
                control_capable=semantics["control_capable"],
                requirements=requirements,
                defaults=access_defaults,
                bindings=bindings,
                path=path,
                diagnostics=diagnostics,
                scene=scene,
                planning_ceiling=(None if self._plugin_access_limits is None else policy_ceiling.get("planning", {})),
            )
            if "recording_sources" in requirements:
                recording_sources = sorted(set(requirements["recording_sources"]) & set(access["services"]))
                if "observations" in recording_sources:
                    demand = requirements.get("observation_demand")
                    effective_demand = set(demand) & set(access["observe"]) if isinstance(demand, list) else set()
                    if not effective_demand:
                        recording_sources.remove("observations")
                requirements["recording_sources"] = recording_sources
            if "media_demand" in requirements:
                requirements["media_demand"] = [
                    item
                    for item in requirements["media_demand"]
                    if "media" in access["services"] and item.get("source_channel") in access["observe"]
                ]
            for service in sorted(
                (set(materialized_service_dependencies["required"]) & set(requirements["services"]))
                - set(access["services"])
            ):
                diagnostics.append(
                    Diagnostic(
                        code="PLUGIN_REQUIRED_SERVICE_DENIED",
                        message="exact Plugin access restriction denies a required service dependency",
                        path=f"{path}.access.services",
                        actual=service,
                    )
                )
            scenario_inputs = requirements.get("scenario_inputs", {})
            if isinstance(scenario_inputs, dict):
                for section, mode in scenario_inputs.items():
                    if mode != "required":
                        continue
                    if section not in scenario_sections:
                        diagnostics.append(
                            Diagnostic(
                                code="PLUGIN_REQUIRED_SCENARIO_SECTION_MISSING",
                                message=f"Plugin requires omitted Scenario section {section!r}",
                                path=f"scenario.{section}",
                                actual=component.identity,
                            )
                        )
                    if _SCENARIO_READ_SERVICE_KEY not in access["services"]:
                        diagnostics.append(
                            Diagnostic(
                                code="PLUGIN_REQUIRED_SCENARIO_SERVICE_DENIED",
                                message="required Scenario input needs the compiled scenario.read service grant",
                                path=f"{path}.access.services",
                                actual=section,
                                suggestions=(_SCENARIO_READ_SERVICE_KEY,),
                            )
                        )
            validate_plugin_control_groups(
                bindings,
                access["control"],
                scene,
                path,
                diagnostics,
            )
            session = compile_plugin_session(
                item.get("session"),
                present="session" in item,
                defaults=semantics["session_defaults"],
                path=path,
                diagnostics=diagnostics,
            )
            compiled_plugin = {
                "component": _component_identity(component),
                "role": role,
                "requirements": requirements,
                "bindings": bindings,
                "access": access,
                "session": session,
                "config": config,
            }
            if compiled_configuration.lock is not None:
                compiled_plugin["configuration"] = compiled_configuration.lock
            result[name] = compiled_plugin
            _record_plugin_provenance(
                path,
                component,
                defaults,
                author_config,
                authored_use=raw_item.get("use") if isinstance(raw_item, dict) else None,
                item=item,
                requirements=requirements,
                bindings=bindings,
                derived_bindings=derived_bindings,
                access=access,
                access_policy=access_policy,
                artifact_origins=artifact_origins,
                derived_access_origins=(),
                session=session,
                provenance=provenance,
                source=source,
                compiled_config=config if compiled_configuration.origins is not None else None,
                compiled_config_origins=compiled_configuration.origins,
            )
            if compiled_configuration.lock is not None:
                _record_plugin_configuration_provenance(
                    path,
                    compiled_configuration.lock,
                    provenance,
                )
        return result

    def _compile_plugin_configuration(
        self,
        author_config: dict[str, Any],
        *,
        model_service: dict[str, str] | None = None,
        defaults: dict[str, Any],
        declaration: dict[str, Any] | None,
        host_component: ResolvedComponent,
        backend: str,
        resolved_components: dict[tuple[str, str, str], ResolvedComponent],
        path: str,
        diagnostics: list[Diagnostic],
        source: str,
    ) -> _CompiledPluginConfiguration:
        """Expand one optional preset and every declared nested config component."""

        if declaration is None:
            if model_service is not None:
                diagnostics.append(Diagnostic(
                    code="MODEL_SERVICE_TRANSPORT_INCOMPATIBLE",
                    message="model service bindings require a Host with declared sdk-websocket transport configuration",
                    path=f"{path}.config.transport",
                ))
            return _CompiledPluginConfiguration(_deep_merge(defaults, author_config), None, None)

        declared_paths = declaration.get("components", [])
        if not isinstance(declared_paths, list):  # pragma: no cover - manifest semantic invariant
            declared_paths = []
        for reserved in sorted(set(defaults) & {"params", "preset"}):
            diagnostics.append(
                Diagnostic(
                    code="PLUGIN_CONFIGURATION_RESERVED_DEFAULT",
                    message="configurable Plugin defaults cannot use preset authoring keys",
                    path=f"{path}.use.defaults.{reserved}",
                )
            )
        host_origin = {
            "component": host_component.identity,
            "kind": "component_default",
            "manifest_sha256": host_component.manifest_sha256,
            "version": host_component.version,
        }
        origins: dict[str, dict[str, Any]] = {}
        _record_tree_origins(defaults, origins, origin=host_origin)
        preset_metadata: dict[str, Any] | None = None

        if "preset" in author_config:
            for field in sorted(set(author_config) - {"params", "preset"}):
                diagnostics.append(
                    Diagnostic(
                        code="PLUGIN_PRESET_ADVANCED_CONFIG_CONFLICT",
                        message=(
                            "preset mode accepts only preset and params; use explicit component composition instead"
                        ),
                        path=f"{path}.config.{field}",
                    )
                )
            preset_selector = author_config.get("preset")
            params_value = author_config.get("params", {})
            if not isinstance(preset_selector, str):
                diagnostics.append(
                    Diagnostic(
                        code="CONFIG_PRESET_USE_REQUIRED",
                        message="config.preset must be a component reference string",
                        path=f"{path}.config.preset",
                        actual=preset_selector,
                    )
                )
                config = _deep_merge(defaults, {})
            elif not isinstance(params_value, dict):
                diagnostics.append(
                    Diagnostic(
                        code="MAPPING_REQUIRED",
                        message="config.params must be a mapping",
                        path=f"{path}.config.params",
                    )
                )
                config = _deep_merge(defaults, {})
            else:
                preset_component = self._resolve_plugin_config_selection(
                    preset_selector,
                    backend=backend,
                    expected_kind=CONFIG_PRESET_KIND,
                    resolved_components=resolved_components,
                    path=f"{path}.config.preset",
                    diagnostics=diagnostics,
                )
                if preset_component is None:
                    config = _deep_merge(defaults, {})
                else:
                    preset_metadata = _component_identity(preset_component)
                    preset_semantics = compile_config_preset_semantics(
                        thaw(preset_component.semantics),
                        path=f"{path}.config.preset.semantics",
                        diagnostics=diagnostics,
                    )
                    expected_host = preset_semantics.get("host", {})
                    actual_host = {"identity": host_component.identity, "version": host_component.version}
                    if expected_host != actual_host:
                        diagnostics.append(
                            Diagnostic(
                                code="CONFIG_PRESET_HOST_MISMATCH",
                                message="preset is locked to a different Plugin Host release",
                                path=f"{path}.config.preset",
                                expected=expected_host,
                                actual=actual_host,
                            )
                        )
                    _validate_config_schema(
                        params_value,
                        thaw(preset_component.config_schema),
                        f"{path}.config.params",
                        diagnostics,
                        component=preset_component.identity,
                    )
                    template = thaw(preset_component.defaults)
                    if not isinstance(template, dict):  # pragma: no cover - ResolvedComponent invariant
                        diagnostics.append(
                            Diagnostic(
                                code="INVALID_CONFIG_PRESET_TEMPLATE",
                                message="preset defaults must contain a Host config mapping",
                                path=f"{path}.config.preset",
                            )
                        )
                        template = {}
                    for reserved in sorted(set(template) & {"params", "preset"}):
                        diagnostics.append(
                            Diagnostic(
                                code="CONFIG_PRESET_RESERVED_TEMPLATE_FIELD",
                                message="preset templates cannot contain preset authoring keys",
                                path=f"{path}.config.preset.defaults.{reserved}",
                            )
                        )
                    allowed_uses = {f"{component_path}.use" for component_path in declared_paths}
                    for use_path in sorted(set(_nested_key_paths(template, "use")) - allowed_uses):
                        diagnostics.append(
                            Diagnostic(
                                code="CONFIG_PRESET_UNDECLARED_COMPONENT_USE",
                                message="preset component use must occupy a Host-declared component path",
                                path=f"{path}.config.preset.defaults.{use_path}",
                            )
                        )
                    config = _deep_merge(defaults, template)
                    preset_origin = {
                        "component": preset_component.identity,
                        "kind": "plugin_config_preset_default",
                        "manifest_sha256": preset_component.manifest_sha256,
                        "variant": preset_component.variant,
                        "version": preset_component.version,
                    }
                    _overlay_tree_origins(template, origins, origin=preset_origin)
                    bindings = preset_semantics.get("parameters", {})
                    if not isinstance(bindings, dict):  # pragma: no cover - semantic compiler invariant
                        bindings = {}
                    for parameter, value in sorted(params_value.items()):
                        target = bindings.get(parameter)
                        if not isinstance(target, str):
                            diagnostics.append(
                                Diagnostic(
                                    code="UNKNOWN_CONFIG_PRESET_PARAMETER",
                                    message="parameter is not bound by the selected preset",
                                    path=f"{path}.config.params.{parameter}",
                                    actual=parameter,
                                    suggestions=tuple(sorted(bindings)),
                                )
                            )
                            continue
                        if any(
                            target == component_path
                            or target == f"{component_path}.use"
                            or target.startswith(f"{component_path}.use.")
                            for component_path in declared_paths
                        ):
                            diagnostics.append(
                                Diagnostic(
                                    code="CONFIG_PRESET_PARAMETER_COMPONENT_SELECTION_FORBIDDEN",
                                    message="preset parameters cannot replace a locked component selection",
                                    path=f"{path}.config.params.{parameter}",
                                    actual=target,
                                )
                            )
                            continue
                        if not _set_plugin_config_target(config, target, value):
                            diagnostics.append(
                                Diagnostic(
                                    code="CONFIG_PRESET_PARAMETER_TARGET_NOT_FOUND",
                                    message="parameter target parent does not exist in the preset template",
                                    path=f"{path}.config.params.{parameter}",
                                    actual=target,
                                )
                            )
                            continue
                        parameter_origin = {
                            "authoring_path": f"{path}.config.params.{parameter}",
                            "component": preset_component.identity,
                            "kind": "plugin_config_preset_parameter",
                            "manifest_sha256": preset_component.manifest_sha256,
                            "parameter": parameter,
                            "target": target,
                            "variant": preset_component.variant,
                            "version": preset_component.version,
                        }
                        _remove_tree_origins(origins, target)
                        _record_tree_origins(value, origins, prefix=target, origin=parameter_origin)
        else:
            if "params" in author_config:
                diagnostics.append(
                    Diagnostic(
                        code="CONFIG_PRESET_REQUIRED_FOR_PARAMS",
                        message="config.params is valid only together with config.preset",
                        path=f"{path}.config.params",
                    )
                )
            config = _deep_merge(defaults, author_config)
            authored_origin = {
                "authoring_path": "",
                "kind": "authoring",
                "source": source,
            }
            _overlay_authored_origins(author_config, origins, path=path, origin=authored_origin)

        if model_service is not None:
            transport = config.get("transport")
            selector = transport.get("use") if isinstance(transport, dict) else None
            try:
                transport_identity = ComponentReference.parse(selector).identity if isinstance(selector, str) else None
            except (TypeError, ValueError):
                transport_identity = None
            if transport_identity != "model-transport://fastsim/sdk-websocket" or "transport" not in declared_paths:
                diagnostics.append(Diagnostic(
                    code="MODEL_SERVICE_TRANSPORT_INCOMPATIBLE",
                    message="model service bindings require model-transport://fastsim/sdk-websocket",
                    path=f"{path}.config.transport.use",
                ))
            elif not isinstance(transport.get("config", {}), dict):
                diagnostics.append(Diagnostic(
                    code="MAPPING_REQUIRED", message="model transport config must be a mapping",
                    path=f"{path}.config.transport.config",
                ))
            else:
                transport_config = transport.setdefault("config", {})
                for field, value in model_service.items():
                    transport_config[field] = value
                    origin_path = f"transport.config.{field}"
                    _remove_tree_origins(origins, origin_path)
                    origins[origin_path] = {"kind": "api_override", "source": "model_services", "value": value}

        components: dict[str, Any] = {}
        for component_path in declared_paths:
            if not isinstance(component_path, str):  # pragma: no cover - manifest semantic invariant
                continue
            present, selector_value = _plugin_config_path_value(
                config,
                component_path,
                path=path,
                selector_name="semantics.plugin.configuration.components",
                diagnostics=diagnostics,
            )
            if not present:
                diagnostics.append(
                    Diagnostic(
                        code="PLUGIN_CONFIG_COMPONENT_REQUIRED",
                        message="declared Plugin config component is missing",
                        path=f"{path}.config.{component_path}",
                    )
                )
                continue
            selector = _compile_authored_config_component_selector(
                selector_value,
                path=f"{path}.config.{component_path}",
                diagnostics=diagnostics,
            )
            if selector is None:
                continue
            selected_component = self._resolve_plugin_config_selection(
                selector["use"],
                backend=backend,
                expected_kind=CONFIG_COMPONENT_KIND,
                resolved_components=resolved_components,
                path=f"{path}.config.{component_path}.use",
                diagnostics=diagnostics,
            )
            if selected_component is None:
                continue
            component_config = _deep_merge(thaw(selected_component.defaults), selector["config"])
            _validate_config_schema(
                component_config,
                thaw(selected_component.config_schema),
                f"{path}.config.{component_path}.config",
                diagnostics,
                component=selected_component.identity,
            )
            compiled_semantics = compile_config_component_semantics(
                thaw(selected_component.semantics),
                path=f"{path}.config.{component_path}.use.semantics",
                diagnostics=diagnostics,
            )
            lock = _config_component_lock(selected_component, component_config, compiled_semantics)
            _set_existing_plugin_config_path(config, component_path, lock)
            components[component_path] = _component_identity(selected_component)
            _replace_component_origins(
                origins,
                component_path=component_path,
                component=selected_component,
                selector_config=selector["config"],
            )

        configuration_lock = {
            "schema": PLUGIN_CONFIGURATION_LOCK_SCHEMA,
            "preset": preset_metadata,
            "components": {key: components[key] for key in sorted(components)},
        }
        return _CompiledPluginConfiguration(config, configuration_lock, origins)

    def _resolve_plugin_config_selection(
        self,
        requested: str,
        *,
        backend: str,
        expected_kind: str,
        resolved_components: dict[tuple[str, str, str], ResolvedComponent],
        path: str,
        diagnostics: list[Diagnostic],
    ) -> ResolvedComponent | None:
        try:
            selection = self._registry.resolve(requested, backend)
        except ConfigCompileError as exc:
            diagnostics.extend(
                Diagnostic(
                    code=item.code,
                    message=item.message,
                    path=path,
                    expected=item.expected,
                    actual=item.actual,
                    suggestions=item.suggestions,
                )
                for item in exc.diagnostics
            )
            return None
        if selection.manifest.kind != expected_kind:
            diagnostics.append(
                Diagnostic(
                    code="PLUGIN_CONFIG_COMPONENT_KIND_MISMATCH",
                    message=f"selected config reference must resolve to kind {expected_kind!r}",
                    path=path,
                    actual=selection.manifest.kind,
                )
            )
            return None
        component = self._resolve_component(selection, diagnostics, path=path)
        if component is not None:
            _merge_resolved_component(resolved_components, component)
        return component

    def _finalize_control(
        self,
        control: dict[str, Any],
        plugins: dict[str, Any],
        provenance: dict[str, Any],
        diagnostics: list[Diagnostic],
    ) -> None:
        producers = sorted(name for name, plugin in plugins.items() if _plugin_has_control_access(plugin))
        precedence = control.get("precedence")
        if precedence is None:
            if len(producers) > 1:
                diagnostics.append(
                    Diagnostic(
                        code="CONTROL_PRECEDENCE_REQUIRED",
                        message="multiple control-capable plugins require an explicit precedence order",
                        path="control.precedence",
                        suggestions=tuple(producers),
                    )
                )
                control["precedence"] = []
            else:
                control["precedence"] = producers
                provenance["control.precedence"] = {
                    "kind": "derived",
                    "source": "control_access_set",
                }
            return

        assert isinstance(precedence, list)
        for index, plugin_name in enumerate(precedence):
            if plugin_name not in plugins:
                diagnostics.append(
                    Diagnostic(
                        code="CONTROL_PRECEDENCE_PLUGIN_NOT_FOUND",
                        message="precedence names a plugin that is not enabled",
                        path=f"control.precedence.{index}",
                        actual=plugin_name,
                        suggestions=tuple(producers),
                    )
                )
            elif plugin_name not in producers:
                diagnostics.append(
                    Diagnostic(
                        code="CONTROL_PRECEDENCE_PLUGIN_HAS_NO_CONTROL_ACCESS",
                        message="precedence may only contain plugins with a non-empty effective control scope",
                        path=f"control.precedence.{index}",
                        actual=plugin_name,
                        suggestions=tuple(producers),
                    )
                )
        missing = sorted(set(producers) - set(precedence))
        if missing:
            diagnostics.append(
                Diagnostic(
                    code="CONTROL_PRECEDENCE_INCOMPLETE",
                    message="precedence must include every enabled plugin with effective control access",
                    path="control.precedence",
                    suggestions=tuple(missing),
                )
            )


def _merge_resolved_component(
    components: dict[tuple[str, str, str], ResolvedComponent],
    candidate: ResolvedComponent,
) -> None:
    key = (candidate.identity, candidate.version, candidate.variant)
    existing = components.get(key)
    if existing is None or _component_acquisition_key(candidate) < _component_acquisition_key(existing):
        components[key] = candidate


def _component_acquisition_key(component: ResolvedComponent) -> str:
    return canonical_json(
        {
            "manifest_source": component.manifest_source,
            "resources": [
                {
                    "format": resource.format,
                    "local_path": resource.local_path,
                    "name": resource.name,
                    "requested_uri": resource.requested_uri,
                    "resolved_uri": resource.resolved_uri,
                    "role": resource.role,
                    "sha256": resource.sha256,
                    "dependencies": list(resource.dependencies),
                }
                for resource in component.resources
            ],
        }
    )


def _join_owned_resource_uri(owner: str, resource: str) -> str | None:
    try:
        canonical_resource = _canonicalize_resource_uri(resource, allow_local_path=True)
        canonical_owner = _canonicalize_resource_uri(owner, allow_local_path=True)
        resource_parts = urllib.parse.urlsplit(canonical_resource)
        owner_parts = urllib.parse.urlsplit(canonical_owner)
        joined = (
            urllib.parse.urljoin(canonical_owner, canonical_resource)
            if not resource_parts.scheme and owner_parts.scheme in {"http", "https"}
            else canonical_resource
        )
        return _canonicalize_resource_uri(joined, allow_local_path=True)
    except _ResourceUriLexicalError:
        return None


def _compile_runtime(
    raw: dict[str, Any],
    diagnostics: list[Diagnostic],
    locations: Mapping[str, SourceLocation],
    source: str,
    *,
    backend: str | None = None,
    launch_profile_override: str | None = None,
) -> dict[str, Any]:
    _unknown_fields(raw, _RUNTIME_FIELDS, "runtime", diagnostics, locations, source)
    physics_hz = _positive_number(raw.get("physics_hz", 60), "runtime.physics_hz", diagnostics)
    control_hz = _positive_number(raw.get("control_hz", 30), "runtime.control_hz", diagnostics)
    physics_profile = raw.get("physics_profile", "balanced")
    if not isinstance(physics_profile, str) or physics_profile not in _PHYSICS_PROFILES:
        diagnostics.append(
            Diagnostic(
                code="INVALID_PHYSICS_PROFILE",
                message="physics_profile must be accurate or balanced",
                path="runtime.physics_profile",
                actual=physics_profile,
            )
        )
        physics_profile = "balanced"
    seed = raw.get("seed", 0)
    if not isinstance(seed, int) or isinstance(seed, bool) or seed < 0 or seed >= 2**63:
        diagnostics.append(
            Diagnostic(code="INVALID_SEED", message="seed must be an integer in [0, 2^63)", path="runtime.seed")
        )
        seed = 0
    rate_policy = raw.get("rate_policy", "exact")
    if not isinstance(rate_policy, str) or rate_policy not in {"exact", "accumulate"}:
        diagnostics.append(
            Diagnostic(
                code="INVALID_RATE_POLICY",
                message="rate_policy must be exact or accumulate",
                path="runtime.rate_policy",
            )
        )
        rate_policy = "exact"
    launch_profile = (
        launch_profile_override if launch_profile_override is not None else raw.get("launch_profile", "headless")
    )
    if not isinstance(launch_profile, str) or launch_profile not in _LAUNCH_PROFILES:
        diagnostics.append(
            Diagnostic(
                code="INVALID_LAUNCH_PROFILE",
                message="launch_profile must be visible, headless, or headless-physics",
                path="runtime.launch_profile",
                actual=launch_profile,
            )
        )
        launch_profile = "headless"
    sensor_hz = raw.get("sensor_hz", {})
    if not isinstance(sensor_hz, dict):
        diagnostics.append(
            Diagnostic(code="MAPPING_REQUIRED", message="sensor_hz must be a mapping", path="runtime.sensor_hz")
        )
        sensor_hz = {}
    compiled_sensor_hz = {
        name: _positive_number(value, f"runtime.sensor_hz.{name}", diagnostics) for name, value in sensor_hz.items()
    }
    if physics_hz and control_hz and rate_policy == "exact" and not _integer_ratio(physics_hz, control_hz):
        diagnostics.append(
            Diagnostic(
                code="INEXACT_CONTROL_RATE",
                message="physics_hz/control_hz must be an integer for rate_policy=exact",
                path="runtime.control_hz",
            )
        )
    for name, rate in compiled_sensor_hz.items():
        if physics_hz and rate and rate_policy == "exact" and not _integer_ratio(physics_hz, rate):
            diagnostics.append(
                Diagnostic(
                    code="INEXACT_SENSOR_RATE",
                    message="physics_hz/sensor_hz must be an integer for rate_policy=exact",
                    path=f"runtime.sensor_hz.{name}",
                )
            )
    compiled = {
        "control_hz": control_hz,
        "launch_profile": launch_profile,
        "physics_hz": physics_hz,
        "physics_profile": physics_profile,
        "rate_policy": rate_policy,
        "seed": seed,
        "sensor_hz": compiled_sensor_hz,
    }
    if "physics_substeps" in raw:
        physics_substeps = raw["physics_substeps"]
        if type(physics_substeps) is not int or not 1 <= physics_substeps <= _MAX_PHYSICS_SUBSTEPS:
            diagnostics.append(
                Diagnostic(
                    code="INVALID_PHYSICS_SUBSTEPS",
                    message=f"physics_substeps must be an integer in [1, {_MAX_PHYSICS_SUBSTEPS}]",
                    path="runtime.physics_substeps",
                    actual=physics_substeps,
                )
            )
        elif backend not in _PHYSICS_SUBSTEPS_BACKENDS:
            diagnostics.append(
                Diagnostic(
                    code="UNSUPPORTED_PHYSICS_SUBSTEPS_BACKEND",
                    message="explicit physics_substeps is currently supported only by the isaaclab backend",
                    path="runtime.physics_substeps",
                    actual=backend,
                    suggestions=tuple(sorted(_PHYSICS_SUBSTEPS_BACKENDS)),
                )
            )
        else:
            compiled["physics_substeps"] = physics_substeps
    if "render" in raw:
        compiled["render"] = _compile_render(raw["render"], diagnostics, locations, source)
    if "physics_activation" in raw:
        compiled["physics_activation"] = _compile_physics_activation(
            raw["physics_activation"],
            physics_hz=physics_hz,
            diagnostics=diagnostics,
            locations=locations,
            source=source,
        )
    return compiled


def _compile_render(
    raw: Any,
    diagnostics: list[Diagnostic],
    locations: Mapping[str, SourceLocation],
    source: str,
) -> dict[str, bool]:
    if not isinstance(raw, dict):
        diagnostics.append(
            Diagnostic(code="MAPPING_REQUIRED", message="render must be a mapping", path="runtime.render")
        )
        return {}
    _unknown_fields(raw, _RENDER_FIELDS, "runtime.render", diagnostics, locations, source)
    result: dict[str, bool] = {}
    for name in sorted(_RENDER_FIELDS & raw.keys()):
        value = raw[name]
        if type(value) is not bool:
            diagnostics.append(
                Diagnostic(
                    code="INVALID_RENDER_SETTING",
                    message="render quality settings must be booleans",
                    path=f"runtime.render.{name}",
                    actual=value,
                )
            )
        else:
            result[name] = value
    return result


def _compile_physics_activation(
    raw: Any,
    *,
    physics_hz: float,
    diagnostics: list[Diagnostic],
    locations: Mapping[str, SourceLocation],
    source: str,
) -> dict[str, Any]:
    path = "runtime.physics_activation"
    if not isinstance(raw, dict):
        diagnostics.append(
            Diagnostic(
                code="MAPPING_REQUIRED",
                message="physics_activation must be a mapping",
                path=path,
            )
        )
        raw = {}
    _unknown_fields(raw, _PHYSICS_ACTIVATION_FIELDS, path, diagnostics, locations, source)
    mode = raw.get("mode", "full")
    if not isinstance(mode, str) or mode not in _PHYSICS_ACTIVATION_MODES:
        diagnostics.append(
            Diagnostic(
                code="INVALID_PHYSICS_ACTIVATION_MODE",
                message="mode must be full or proximity",
                path=f"{path}.mode",
            )
        )
        mode = "full"
    radius_m = _positive_number(raw.get("radius_m", 3.0), f"{path}.radius_m", diagnostics)
    update_hz = _positive_number(raw.get("update_hz", 5.0), f"{path}.update_hz", diagnostics)
    hysteresis = _finite_float(raw.get("hysteresis_m", 0.75))
    if hysteresis is None or hysteresis < 0.0:
        diagnostics.append(
            Diagnostic(
                code="NON_NEGATIVE_NUMBER_REQUIRED",
                message="value must be a non-negative finite number",
                path=f"{path}.hysteresis_m",
            )
        )
        hysteresis = 0.0
    if update_hz > physics_hz:
        diagnostics.append(
            Diagnostic(
                code="PHYSICS_ACTIVATION_RATE_EXCEEDS_PHYSICS_RATE",
                message="update_hz cannot exceed runtime.physics_hz",
                path=f"{path}.update_hz",
            )
        )
    if physics_hz and update_hz and not _integer_ratio(physics_hz, update_hz):
        diagnostics.append(
            Diagnostic(
                code="INEXACT_PHYSICS_ACTIVATION_RATE",
                message="physics_hz/update_hz must be an integer",
                path=f"{path}.update_hz",
            )
        )
    return {
        "hysteresis_m": hysteresis,
        "mode": mode,
        "radius_m": radius_m,
        "update_hz": update_hz,
    }


def _compile_pose(value: Any, path: str, diagnostics: list[Diagnostic]) -> dict[str, list[float]]:
    if value is None:
        value = {}
    if not isinstance(value, dict):
        diagnostics.append(Diagnostic(code="MAPPING_REQUIRED", message="pose must be a mapping", path=path))
        value = {}
    unknown = sorted(set(value) - {"xyz_m", "quat_xyzw"})
    if unknown:
        diagnostics.append(
            Diagnostic(code="UNKNOWN_POSE_FIELD", message=f"unknown fields: {', '.join(unknown)}", path=path)
        )
    xyz = _vector(value.get("xyz_m", [0.0, 0.0, 0.0]), 3, f"{path}.xyz_m", diagnostics)
    quat = _vector(value.get("quat_xyzw", [0.0, 0.0, 0.0, 1.0]), 4, f"{path}.quat_xyzw", diagnostics)
    # ``sum(float)`` changed implementation in Python 3.12.  ``math.fsum`` has
    # stable IEEE-754 accumulation semantics, so the normalized quaternion and
    # therefore the lock digest remain identical across supported interpreters.
    norm = math.sqrt(math.fsum(item * item for item in quat)) if quat else 0.0
    if norm < 1e-12:
        diagnostics.append(
            Diagnostic(code="INVALID_QUATERNION", message="quaternion norm must be non-zero", path=f"{path}.quat_xyzw")
        )
        quat = [0.0, 0.0, 0.0, 1.0]
    elif abs(norm - 1.0) > 1e-3:
        diagnostics.append(
            Diagnostic(
                code="INVALID_QUATERNION",
                message="quaternion must have unit norm within 1e-3",
                path=f"{path}.quat_xyzw",
            )
        )
    else:
        quat = [item / norm for item in quat]
    return {"quat_xyzw": quat, "xyz_m": xyz}


def _compile_scale(value: Any, path: str, diagnostics: list[Diagnostic]) -> list[float]:
    if isinstance(value, (int, float)) and not isinstance(value, bool):
        vector = _vector([value] * 3, 3, path, diagnostics)
    else:
        vector = _vector(value, 3, path, diagnostics)
    if any(item <= 0 for item in vector):
        diagnostics.append(Diagnostic(code="INVALID_SCALE", message="scale values must be positive", path=path))
    return vector


def _validate_composite_scene_bindings(scene: dict[str, Any], diagnostics: list[Diagnostic]) -> None:
    environment = scene.get("environment")
    composite_environment = False
    environment_enabled = False
    if isinstance(environment, dict):
        environment_enabled = environment.get("enabled") is True
        semantics = environment.get("semantics")
        marker = semantics.get("composite") if isinstance(semantics, dict) else None
        composite_environment = (
            isinstance(marker, dict)
            and marker.get("schema") == "fastsim-composite-scene/1"
            and set(marker) <= {"schema", "unbound_rigid_mode"}
            and marker.get("unbound_rigid_mode", "authored") in {"authored", "kinematic", "static"}
        )
    for group in ("objects", "articulations", "robots"):
        entities = scene.get(group, {})
        if not isinstance(entities, dict):
            continue
        for name, entity in entities.items():
            if not isinstance(entity, dict):
                continue
            semantics = entity.get("semantics")
            binding = semantics.get("embedded_binding") if isinstance(semantics, dict) else None
            if binding is None:
                continue
            path = f"scenario.scene.{group}.{name}"
            if entity.get("enabled") is not True:
                continue
            container_id = binding.get("container_entity_id") if isinstance(binding, dict) else None
            if container_id != "environment" or not environment_enabled or not composite_environment:
                diagnostics.append(
                    Diagnostic(
                        code="EMBEDDED_CONTAINER_NOT_FOUND",
                        message="enabled embedded entity must name the enabled composite environment",
                        path=f"{path}.semantics.embedded_binding.container_entity_id",
                        actual=container_id,
                    )
                )
            resources = entity.get("resources")
            if resources != []:
                diagnostics.append(
                    Diagnostic(
                        code="EMBEDDED_ENTITY_ASSET_FORBIDDEN",
                        message=(
                            "embedded entity component must be asset-free; its physics comes from the container"
                        ),
                        path=f"{path}.resources",
                    )
                )


def _validate_sensor_mounts(
    scene: dict[str, Any],
    aliases: dict[str, str],
    components: dict[str, ResolvedComponent],
    diagnostics: list[Diagnostic],
    *,
    provenance: dict[str, Any],
    source: str,
) -> None:
    sensors = scene.get("sensors", {})
    if not isinstance(sensors, dict):
        return
    for name, sensor in sensors.items():
        mount = sensor.get("mount") if isinstance(sensor, dict) else None
        if mount is None:
            continue
        assert isinstance(mount, str)
        parts = mount.split(".")
        if parts[0] in _SCENE_FIELDS and len(parts) >= 2:
            alias = f"{parts[0]}.{parts[1]}"
            remainder = parts[2:]
        else:
            alias = parts[0]
            remainder = parts[1:]
        qualified = aliases.get(alias)
        if qualified is None:
            mount_path = f"scenario.scene.sensors.{name}.mount"
            diagnostics.append(
                Diagnostic(
                    code="MOUNT_ENTITY_NOT_FOUND",
                    message="sensor mount does not name a configured entity",
                    path=mount_path,
                    location=_provenance_location(provenance, mount_path, fallback=source),
                    actual=mount,
                )
            )
            continue
        if len(remainder) >= 2 and remainder[0] in {"links", "frames"}:
            component = components.get(qualified)
            semantic_values = thaw(component.semantics) if component is not None else {}
            available = semantic_values.get(remainder[0], []) if isinstance(semantic_values, dict) else []
            if isinstance(available, dict):
                available_names = set(available)
            elif isinstance(available, list):
                available_names = set(str(item) for item in available)
            else:
                available_names = set()
            if remainder[1] not in available_names:
                mount_path = f"scenario.scene.sensors.{name}.mount"
                diagnostics.append(
                    Diagnostic(
                        code="MOUNT_FRAME_NOT_FOUND",
                        message=f"mount {remainder[0][:-1]} is not declared by the component",
                        path=mount_path,
                        location=_provenance_location(provenance, mount_path, fallback=source),
                        actual=remainder[1],
                        suggestions=tuple(sorted(available_names)),
                    )
                )


def _validate_capability_closure(
    backend: str,
    components: tuple[ResolvedComponent, ...],
    backend_capabilities: frozenset[str],
    diagnostics: list[Diagnostic],
) -> None:
    provided = set(backend_capabilities)
    for component in components:
        provided.update(component.capabilities)
    for component in components:
        missing = sorted(set(component.requires) - provided)
        if missing:
            diagnostics.append(
                Diagnostic(
                    code="MISSING_CAPABILITY",
                    message=f"component requires unavailable capabilities for backend {backend}: {', '.join(missing)}",
                    path=component.requested,
                    location=SourceLocation(_sanitize_config_source(component.manifest_source)),
                )
            )


def _provenance_location(
    provenance: dict[str, Any],
    path: str,
    *,
    fallback: str,
) -> SourceLocation:
    origin = provenance.get(path)
    origin_source = origin.get("source") if isinstance(origin, dict) else None
    return SourceLocation(_sanitize_config_source(origin_source if isinstance(origin_source, str) else fallback))


def _validate_effective(effective: dict[str, Any], diagnostics: list[Diagnostic]) -> None:
    runtime = effective.get("runtime", {})
    backend = effective.get("backend")
    _compile_runtime(
        runtime,
        diagnostics,
        {},
        "<effective>",
        backend=backend if isinstance(backend, str) else None,
    )
    scenario = effective.get("scenario", {})
    scene = scenario.get("scene", {}) if isinstance(scenario, dict) else {}
    if isinstance(scene, dict):
        for group in _SCENE_FIELDS:
            value = scene.get(group)
            if group == "environment":
                instances = {"environment": value} if isinstance(value, dict) and value else {}
            else:
                instances = value if isinstance(value, dict) else {}
            for name, instance in instances.items():
                if not isinstance(instance, dict):
                    continue
                instance["pose"] = _compile_pose(
                    instance.get("pose"), f"scenario.scene.{group}.{name}.pose", diagnostics
                )
                instance["scale"] = _compile_scale(
                    instance.get("scale"), f"scenario.scene.{group}.{name}.scale", diagnostics
                )


def _compile_plugin_artifacts(
    config: dict[str, Any],
    selectors: dict[str, dict[str, Any]],
    *,
    resolver: ResourceResolver,
    source: str,
    path: str,
    diagnostics: list[Diagnostic],
) -> tuple[dict[str, dict[str, Any]], tuple[dict[str, Any], ...]]:
    records: dict[str, dict[str, Any]] = {}
    origins: list[dict[str, Any]] = []
    lexical_start = len(diagnostics)
    for artifact_id, selector in sorted(selectors.items()):
        uri_selector = selector["uri"]
        uri_present, uri_value = _plugin_config_path_value(
            config,
            uri_selector,
            path=path,
            selector_name=f"semantics.plugin.artifacts.{artifact_id}.uri",
            diagnostics=diagnostics,
        )
        if not uri_present:
            continue
        try:
            _canonicalize_resource_uri(uri_value, allow_local_path=True)
        except _ResourceUriLexicalError:
            diagnostics.append(
                Diagnostic(
                    code="INVALID_RESOURCE_URI",
                    message="artifact URI must be a canonical secret-free URI or a portable local path",
                    path=f"{path}.config.{uri_selector}",
                    actual=_INVALID_RESOURCE_URI_ACTUAL,
                )
            )
    if len(diagnostics) != lexical_start:
        return records, tuple(origins)

    for artifact_id, selector in sorted(selectors.items()):
        uri_selector = selector["uri"]
        uri_present, uri_value = _plugin_config_path_value(
            config,
            uri_selector,
            path=path,
            selector_name=f"semantics.plugin.artifacts.{artifact_id}.uri",
            diagnostics=diagnostics,
        )
        if not uri_present:
            if selector["required"]:
                diagnostics.append(
                    Diagnostic(
                        code="PLUGIN_ARTIFACT_REQUIRED",
                        message="required Plugin artifact URI is absent from merged private config",
                        path=f"{path}.config.{uri_selector}",
                        actual=artifact_id,
                    )
                )
            continue
        assert isinstance(uri_value, str)

        expected_sha256: str | None = None
        sha256_selector = selector.get("sha256")
        if isinstance(sha256_selector, str):
            digest_present, digest_value = _plugin_config_path_value(
                config,
                sha256_selector,
                path=path,
                selector_name=f"semantics.plugin.artifacts.{artifact_id}.sha256",
                diagnostics=diagnostics,
            )
            if digest_present:
                if not isinstance(digest_value, str) or _SHA256_RE.fullmatch(digest_value.lower()) is None:
                    diagnostics.append(
                        Diagnostic(
                            code="INVALID_PLUGIN_ARTIFACT_DIGEST",
                            message="artifact SHA-256 must contain exactly 64 hexadecimal characters",
                            path=f"{path}.config.{sha256_selector}",
                            actual=digest_value,
                        )
                    )
                    continue
                expected_sha256 = digest_value.lower()
                _set_plugin_config_path(config, sha256_selector, expected_sha256)
            else:
                diagnostics.append(
                    Diagnostic(
                        code="PLUGIN_ARTIFACT_DIGEST_REQUIRED",
                        message="v2 Plugin artifacts require an exact SHA-256 in merged private config",
                        path=f"{path}.config.{sha256_selector}",
                        actual=artifact_id,
                    )
                )
                continue

        canonical_uri = _canonicalize_resource_uri(uri_value, allow_local_path=True)
        parsed_uri = urllib.parse.urlsplit(canonical_uri)
        if not parsed_uri.scheme and not Path(uri_value).is_absolute():
            source_path = Path(source)
            if not source_path.is_absolute() or source.startswith("<"):
                diagnostics.append(
                    Diagnostic(
                        code="RELATIVE_PLUGIN_ARTIFACT_REQUIRES_FILE_SOURCE",
                        message="relative artifact URIs require compile_file or an absolute configuration source path",
                        path=f"{path}.config.{uri_selector}",
                        actual=uri_value,
                    )
                )
                continue
            base_dir = source_path.parent
        else:
            base_dir = Path("/")
        try:
            resolved = resolver.resolve(canonical_uri, base_dir=base_dir, expected_sha256=expected_sha256)
        except ConfigCompileError as exc:
            diagnostics.extend(
                Diagnostic(
                    code=item.code,
                    message=item.message,
                    path=f"{path}.config.{uri_selector}",
                    expected=item.expected,
                    actual=item.actual,
                    suggestions=item.suggestions,
                )
                for item in exc.diagnostics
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
                    message="artifact resolution produced a non-canonical or unsafe URI",
                    path=f"{path}.config.{uri_selector}",
                    actual=_INVALID_RESOURCE_URI_ACTUAL,
                )
            )
            continue
        _set_plugin_config_path(config, uri_selector, resolved.requested_uri)
        record = {
            "cache_hit": bool(resolved.cache_hit),
            "format": selector["format"],
            "local_path": str(resolved.local_path),
            "requested_uri": resolved.requested_uri,
            "resolved_uri": resolved.resolved_uri,
            "sha256": resolved.sha256.lower(),
        }
        records[artifact_id] = record
        origins.append(
            {
                "artifact": artifact_id,
                "format": selector["format"],
                "format_selector": f"semantics.plugin.artifacts.{artifact_id}.format",
                "sha256_config_path": (
                    f"{path}.config.{sha256_selector}" if isinstance(sha256_selector, str) else None
                ),
                "sha256_selector": (
                    f"semantics.plugin.artifacts.{artifact_id}.sha256" if isinstance(sha256_selector, str) else None
                ),
                "uri_config_path": f"{path}.config.{uri_selector}",
                "uri_selector": f"semantics.plugin.artifacts.{artifact_id}.uri",
            }
        )
    return records, tuple(origins)


def _plugin_config_path_value(
    config: dict[str, Any],
    dotted_path: str,
    *,
    path: str,
    selector_name: str,
    diagnostics: list[Diagnostic],
) -> tuple[bool, Any]:
    current: Any = config
    traversed: list[str] = []
    for segment in dotted_path.split("."):
        if not isinstance(current, dict):
            diagnostics.append(
                Diagnostic(
                    code="PLUGIN_ARTIFACT_SELECTOR_MAPPING_REQUIRED",
                    message="artifact selector paths can only traverse private config mappings",
                    path=f"{path}.config.{'.'.join(traversed)}".rstrip("."),
                    actual={"selector": selector_name, "type": _safe_type_name(type(current))},
                )
            )
            return False, None
        if segment not in current:
            return False, None
        current = current[segment]
        traversed.append(segment)
    return True, current


def _set_plugin_config_path(config: dict[str, Any], dotted_path: str, value: Any) -> None:
    parts = dotted_path.split(".")
    current: dict[str, Any] = config
    for segment in parts[:-1]:
        child = current[segment]
        assert isinstance(child, dict)
        current = child
    current[parts[-1]] = value


def _project_plugin_component_defaults(
    component: ResolvedComponent,
    selectors: dict[str, dict[str, Any]],
) -> ResolvedComponent:
    """Remove artifact source values from the component view serialized in plans."""

    defaults = thaw(component.defaults)
    changed = False
    for selector in selectors.values():
        for field in ("uri", "sha256"):
            source_path = selector.get(field)
            if isinstance(source_path, str):
                changed = _remove_mapping_path(defaults, source_path) or changed
    if not changed:
        return component
    frozen_defaults = freeze(defaults)
    assert isinstance(frozen_defaults, FrozenDict)
    return replace(component, defaults=frozen_defaults)


def _remove_mapping_path(root: dict[str, Any], dotted_path: str) -> bool:
    """Delete one mapping leaf and prune parents made empty by that deletion."""

    parts = dotted_path.split(".")
    current: dict[str, Any] = root
    parents: list[tuple[dict[str, Any], str]] = []
    for segment in parts[:-1]:
        child = current.get(segment)
        if not isinstance(child, dict):
            return False
        parents.append((current, segment))
        current = child
    if parts[-1] not in current:
        return False
    del current[parts[-1]]
    for parent, segment in reversed(parents):
        child = parent.get(segment)
        if isinstance(child, dict) and not child:
            del parent[segment]
        else:
            break
    return True


def _validate_config_schema(
    value: Any,
    schema: Any,
    path: str,
    diagnostics: list[Diagnostic],
    *,
    component: str,
) -> None:
    """Validate the supported schema dialect before applying it to a value.

    Component manifests are supply-chain input.  Treating malformed schema
    keywords as if they were valid can otherwise leak native Python errors
    (for example comparing a number with ``minimum: "zero"``).  An empty
    schema intentionally means unconstrained private configuration.
    """

    if schema == {}:
        return
    schema_path = join_path(path, "$schema")
    schema_diagnostics: list[Diagnostic] = []
    _validate_config_schema_node(schema, schema_path, component, schema_diagnostics)
    diagnostics.extend(schema_diagnostics)
    if schema_diagnostics:
        return
    assert isinstance(schema, dict)
    _validate_schema_value(value, schema, path, diagnostics)


def _validate_config_schema_node(
    schema: Any,
    path: str,
    component: str,
    diagnostics: list[Diagnostic],
) -> None:
    if not isinstance(schema, dict):
        _config_schema_diagnostic(
            diagnostics,
            code="INVALID_CONFIG_SCHEMA",
            message="schema node must be a mapping",
            path=path,
            component=component,
            actual=_safe_type_name(type(schema)),
        )
        return

    for keyword in sorted(set(schema) - _CONFIG_SCHEMA_KEYWORDS, key=str):
        _config_schema_diagnostic(
            diagnostics,
            code="UNKNOWN_CONFIG_SCHEMA_KEYWORD",
            message="keyword is outside the supported FastSim config schema dialect",
            path=join_path(path, keyword),
            component=component,
            actual=keyword,
        )

    expected = schema.get("type")
    if expected is not None and (not isinstance(expected, str) or expected not in _CONFIG_SCHEMA_TYPES):
        _config_schema_diagnostic(
            diagnostics,
            code="INVALID_CONFIG_SCHEMA_TYPE",
            message=f"type must be one of {', '.join(sorted(_CONFIG_SCHEMA_TYPES))}",
            path=join_path(path, "type"),
            component=component,
            actual=expected,
        )

    properties = schema.get("properties")
    if properties is not None:
        if not isinstance(properties, dict):
            _config_schema_diagnostic(
                diagnostics,
                code="INVALID_CONFIG_SCHEMA_KEYWORD",
                message="properties must be a mapping of field names to schema nodes",
                path=join_path(path, "properties"),
                component=component,
                actual=_safe_type_name(type(properties)),
            )
        else:
            for key, child_schema in properties.items():
                if not isinstance(key, str) or not key:
                    _config_schema_diagnostic(
                        diagnostics,
                        code="INVALID_CONFIG_SCHEMA_PROPERTY",
                        message="property names must be non-empty strings",
                        path=join_path(path, "properties"),
                        component=component,
                        actual=key,
                    )
                    continue
                properties_path = join_path(path, "properties")
                _validate_config_schema_node(child_schema, join_path(properties_path, key), component, diagnostics)

    required = schema.get("required")
    if required is not None:
        if not isinstance(required, list):
            _config_schema_diagnostic(
                diagnostics,
                code="INVALID_CONFIG_SCHEMA_KEYWORD",
                message="required must be a list of unique property names",
                path=join_path(path, "required"),
                component=component,
                actual=_safe_type_name(type(required)),
            )
        else:
            seen_required: set[str] = set()
            property_names = set(properties) if isinstance(properties, dict) else set()
            for index, field in enumerate(required):
                required_path = join_path(join_path(path, "required"), index)
                if not isinstance(field, str) or not field:
                    _config_schema_diagnostic(
                        diagnostics,
                        code="INVALID_CONFIG_SCHEMA_REQUIRED_FIELD",
                        message="required entries must be non-empty strings",
                        path=required_path,
                        component=component,
                        actual=field,
                    )
                elif field in seen_required:
                    _config_schema_diagnostic(
                        diagnostics,
                        code="DUPLICATE_CONFIG_SCHEMA_REQUIRED_FIELD",
                        message="required entries must be unique",
                        path=required_path,
                        component=component,
                        actual=field,
                    )
                elif not isinstance(properties, dict) or field not in property_names:
                    _config_schema_diagnostic(
                        diagnostics,
                        code="UNKNOWN_CONFIG_SCHEMA_REQUIRED_FIELD",
                        message="required entry must name a declared property",
                        path=required_path,
                        component=component,
                        actual=field,
                        suggestions=tuple(str(item) for item in sorted(property_names, key=str)),
                    )
                seen_required.add(field) if isinstance(field, str) else None

    if "additionalProperties" in schema:
        additional = schema["additionalProperties"]
        if isinstance(additional, dict):
            _validate_config_schema_node(additional, join_path(path, "additionalProperties"), component, diagnostics)
        elif not isinstance(additional, bool):
            _config_schema_diagnostic(
                diagnostics,
                code="INVALID_CONFIG_SCHEMA_KEYWORD",
                message="additionalProperties must be boolean or a schema mapping in the supported dialect",
                path=join_path(path, "additionalProperties"),
                component=component,
                actual=_safe_type_name(type(additional)),
            )

    if "items" in schema:
        _validate_config_schema_node(schema["items"], join_path(path, "items"), component, diagnostics)

    if "uniqueItems" in schema and type(schema["uniqueItems"]) is not bool:
        _config_schema_diagnostic(
            diagnostics,
            code="INVALID_CONFIG_SCHEMA_KEYWORD",
            message="uniqueItems must be exactly boolean",
            path=join_path(path, "uniqueItems"),
            component=component,
            actual=_safe_type_name(type(schema["uniqueItems"])),
        )

    enum = schema.get("enum")
    if enum is not None:
        if not isinstance(enum, list) or not enum:
            _config_schema_diagnostic(
                diagnostics,
                code="INVALID_CONFIG_SCHEMA_KEYWORD",
                message="enum must be a non-empty list",
                path=join_path(path, "enum"),
                component=component,
                actual=_safe_type_name(type(enum)),
            )
        else:
            seen_enum: set[str] = set()
            for index, enum_value in enumerate(enum):
                enum_path = join_path(join_path(path, "enum"), index)
                if not _is_portable_schema_value(enum_value):
                    _config_schema_diagnostic(
                        diagnostics,
                        code="INVALID_CONFIG_SCHEMA_ENUM_VALUE",
                        message="enum values must be finite portable configuration values",
                        path=enum_path,
                        component=component,
                        actual=_safe_type_name(type(enum_value)),
                    )
                    continue
                digest = content_digest(enum_value)
                if digest in seen_enum:
                    _config_schema_diagnostic(
                        diagnostics,
                        code="DUPLICATE_CONFIG_SCHEMA_ENUM_VALUE",
                        message="enum values must be canonically unique",
                        path=enum_path,
                        component=component,
                        actual=enum_value,
                    )
                seen_enum.add(digest)
                if (
                    isinstance(expected, str)
                    and expected in _CONFIG_SCHEMA_TYPES
                    and not _schema_type_matches(enum_value, expected)
                ):
                    _config_schema_diagnostic(
                        diagnostics,
                        code="INVALID_CONFIG_SCHEMA_ENUM_VALUE",
                        message=f"enum value does not match declared type {expected}",
                        path=enum_path,
                        component=component,
                        actual=_safe_type_name(type(enum_value)),
                    )

    lower = _schema_numeric_bound(schema, "minimum", path, component, diagnostics)
    exclusive_lower = _schema_numeric_bound(schema, "exclusiveMinimum", path, component, diagnostics)
    upper = _schema_numeric_bound(schema, "maximum", path, component, diagnostics)
    if lower is not None and upper is not None and lower > upper:
        _config_schema_diagnostic(
            diagnostics,
            code="INVALID_CONFIG_SCHEMA_RANGE",
            message="minimum must be less than or equal to maximum",
            path=path,
            component=component,
        )
    if exclusive_lower is not None and upper is not None and exclusive_lower >= upper:
        _config_schema_diagnostic(
            diagnostics,
            code="INVALID_CONFIG_SCHEMA_RANGE",
            message="exclusiveMinimum must be less than maximum",
            path=path,
            component=component,
        )

    minimum_items = _schema_item_count_bound(schema, "minItems", path, component, diagnostics)
    maximum_items = _schema_item_count_bound(schema, "maxItems", path, component, diagnostics)
    if minimum_items is not None and maximum_items is not None and minimum_items > maximum_items:
        _config_schema_diagnostic(
            diagnostics,
            code="INVALID_CONFIG_SCHEMA_RANGE",
            message="minItems must be less than or equal to maxItems",
            path=path,
            component=component,
        )

    object_keywords = {"properties", "required", "additionalProperties"} & set(schema)
    if object_keywords and expected != "object":
        _config_schema_diagnostic(
            diagnostics,
            code="CONFIG_SCHEMA_KEYWORD_TYPE_MISMATCH",
            message="properties, required, and additionalProperties require type: object",
            path=path,
            component=component,
            actual=expected,
        )
    if "items" in schema and expected != "array":
        _config_schema_diagnostic(
            diagnostics,
            code="CONFIG_SCHEMA_KEYWORD_TYPE_MISMATCH",
            message="items requires type: array",
            path=join_path(path, "items"),
            component=component,
            actual=expected,
        )
    if {"minItems", "maxItems"} & set(schema) and expected != "array":
        _config_schema_diagnostic(
            diagnostics,
            code="CONFIG_SCHEMA_KEYWORD_TYPE_MISMATCH",
            message="minItems and maxItems require type: array",
            path=path,
            component=component,
            actual=expected,
        )
    if "uniqueItems" in schema and expected != "array":
        _config_schema_diagnostic(
            diagnostics,
            code="CONFIG_SCHEMA_KEYWORD_TYPE_MISMATCH",
            message="uniqueItems requires type: array",
            path=path,
            component=component,
            actual=expected,
        )
    if {"exclusiveMinimum", "minimum", "maximum"} & set(schema) and expected not in {
        "integer",
        "number",
    }:
        _config_schema_diagnostic(
            diagnostics,
            code="CONFIG_SCHEMA_KEYWORD_TYPE_MISMATCH",
            message="numeric bounds require type: integer or type: number",
            path=path,
            component=component,
            actual=expected,
        )


def _schema_numeric_bound(
    schema: dict[str, Any],
    keyword: str,
    path: str,
    component: str,
    diagnostics: list[Diagnostic],
) -> int | float | None:
    if keyword not in schema:
        return None
    value = schema[keyword]
    if not _is_finite_number(value):
        _config_schema_diagnostic(
            diagnostics,
            code="INVALID_CONFIG_SCHEMA_BOUND",
            message=f"{keyword} must be a finite number and cannot be boolean",
            path=join_path(path, keyword),
            component=component,
            actual=_safe_type_name(type(value)),
        )
        return None
    return value


def _schema_item_count_bound(
    schema: dict[str, Any],
    keyword: str,
    path: str,
    component: str,
    diagnostics: list[Diagnostic],
) -> int | None:
    if keyword not in schema:
        return None
    value = schema[keyword]
    if type(value) is not int or value < 0:
        _config_schema_diagnostic(
            diagnostics,
            code="INVALID_CONFIG_SCHEMA_BOUND",
            message=f"{keyword} must be a nonnegative integer and cannot be boolean",
            path=join_path(path, keyword),
            component=component,
            actual=value,
        )
        return None
    return value


def _config_schema_diagnostic(
    diagnostics: list[Diagnostic],
    *,
    code: str,
    message: str,
    path: str,
    component: str,
    actual: Any = None,
    suggestions: tuple[str, ...] = (),
) -> None:
    diagnostics.append(
        Diagnostic(
            code=code,
            message=f"{component} config_schema: {message}",
            path=path,
            actual=actual,
            suggestions=suggestions,
        )
    )


def _is_portable_schema_value(value: Any) -> bool:
    try:
        validate_portable_graph(value, allow_tuples=False, allow_dataclasses=False)
    except PortableValueError:
        return False
    return True


def _is_finite_number(value: Any) -> bool:
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        return False
    return not isinstance(value, float) or math.isfinite(value)


def _schema_type_matches(value: Any, expected: str) -> bool:
    return {
        "array": isinstance(value, list),
        "boolean": isinstance(value, bool),
        "integer": isinstance(value, int) and not isinstance(value, bool),
        "number": isinstance(value, (int, float)) and not isinstance(value, bool),
        "object": isinstance(value, dict),
        "string": isinstance(value, str),
    }[expected]


def _validate_schema_value(value: Any, schema: dict[str, Any], path: str, diagnostics: list[Diagnostic]) -> None:
    if not schema:
        return
    expected = schema.get("type")
    if isinstance(expected, str) and not _schema_type_matches(value, expected):
        diagnostics.append(
            Diagnostic(
                code="CONFIG_TYPE_MISMATCH",
                message=f"expected {expected}",
                path=path,
                actual=_safe_type_name(type(value)),
            )
        )
        return
    if "enum" in schema and not any(content_digest(value) == content_digest(item) for item in schema["enum"]):
        diagnostics.append(
            Diagnostic(code="CONFIG_ENUM_MISMATCH", message="value is not in enum", path=path, actual=value)
        )
    if expected == "object" and isinstance(value, dict):
        properties = schema.get("properties", {})
        required = schema.get("required", [])
        for key in required:
            if key not in value:
                diagnostics.append(
                    Diagnostic(
                        code="CONFIG_REQUIRED_FIELD",
                        message="required field is missing",
                        path=join_path(path, key),
                    )
                )
        additional = schema.get("additionalProperties", False)
        for key, item in value.items():
            child = join_path(path, key)
            child_schema = properties.get(key)
            if isinstance(child_schema, dict):
                _validate_schema_value(item, child_schema, child, diagnostics)
            elif isinstance(additional, dict):
                _validate_schema_value(item, additional, child, diagnostics)
            elif additional is not True:
                diagnostics.append(
                    Diagnostic(
                        code="UNKNOWN_COMPONENT_CONFIG_FIELD",
                        message="field is not declared by the component",
                        path=child,
                        suggestions=tuple(_close_matches(key, set(properties))),
                    )
                )
    elif expected == "array" and isinstance(value, list):
        if isinstance(schema.get("items"), dict):
            for index, item in enumerate(value):
                _validate_schema_value(item, schema["items"], join_path(path, index), diagnostics)
        item_count = len(value)
        if "minItems" in schema and item_count < schema["minItems"]:
            diagnostics.append(
                Diagnostic(
                    code="CONFIG_BELOW_MIN_ITEMS",
                    message="array contains fewer items than minItems",
                    path=path,
                    actual=item_count,
                )
            )
        if "maxItems" in schema and item_count > schema["maxItems"]:
            diagnostics.append(
                Diagnostic(
                    code="CONFIG_ABOVE_MAX_ITEMS",
                    message="array contains more items than maxItems",
                    path=path,
                    actual=item_count,
                )
            )
        if schema.get("uniqueItems") is True:
            first_indices: dict[str, int] = {}
            for index, item in enumerate(value):
                identity = content_digest(item)
                first_index = first_indices.get(identity)
                if first_index is None:
                    first_indices[identity] = index
                    continue
                diagnostics.append(
                    Diagnostic(
                        code="CONFIG_DUPLICATE_ARRAY_ITEM",
                        message="array item duplicates an earlier item while uniqueItems is true",
                        path=join_path(path, index),
                        actual={"first_index": first_index},
                    )
                )
    if isinstance(value, (int, float)) and not isinstance(value, bool):
        if "minimum" in schema and value < schema["minimum"]:
            diagnostics.append(
                Diagnostic(code="CONFIG_BELOW_MINIMUM", message="value is below minimum", path=path, actual=value)
            )
        if "exclusiveMinimum" in schema and value <= schema["exclusiveMinimum"]:
            diagnostics.append(
                Diagnostic(
                    code="CONFIG_NOT_ABOVE_EXCLUSIVE_MINIMUM",
                    message="value must be greater than exclusiveMinimum",
                    path=path,
                    actual=value,
                )
            )
        if "maximum" in schema and value > schema["maximum"]:
            diagnostics.append(
                Diagnostic(code="CONFIG_ABOVE_MAXIMUM", message="value is above maximum", path=path, actual=value)
            )


def _apply_authoring_overrides(
    authoring: dict[str, Any],
    overrides: list[Any],
    diagnostics: list[Diagnostic],
    *,
    source: str,
) -> dict[str, Any]:
    provenance: dict[str, Any] = {}
    for index, override in enumerate(overrides):
        override_path = f"overrides.{index}"
        if (
            not isinstance(override, dict)
            or set(override) != {"path", "value"}
            or not isinstance(override.get("path"), str)
        ):
            diagnostics.append(
                Diagnostic(
                    code="INVALID_OVERRIDE",
                    message="override must contain exactly string path and value",
                    path=override_path,
                )
            )
            continue
        path = override["path"]
        try:
            path_parts = split_path(path)
        except DottedPathEscapeError as exc:
            diagnostics.append(Diagnostic(code=exc.code, message=str(exc), path=path))
            continue
        if not path.startswith(("runtime.", "scenario.", "control.", "plugins.")):
            diagnostics.append(
                Diagnostic(
                    code="INVALID_OVERRIDE_ROOT",
                    message="override may target runtime, scenario, control, or plugins only",
                    path=path,
                )
            )
            continue
        scenario = authoring.get("scenario")
        if path.startswith("scenario.") and path != "scenario.use" and isinstance(scenario, dict) and "use" in scenario:
            diagnostics.append(
                Diagnostic(
                    code="SCENARIO_REFERENCE_OVERRIDE_FORBIDDEN",
                    message="referenced Scenario content cannot be patched; materialize first",
                    path=path,
                )
            )
            continue
        effective_path = path
        if path.startswith("plugins.") and (len(path_parts) < 3 or path_parts[2] not in _PLUGIN_FIELDS):
            diagnostics.append(
                Diagnostic(
                    code="FORBIDDEN_OVERRIDE_PATH",
                    message=(
                        "plugin overrides may only target existing use, access, session, bindings, or config paths"
                    ),
                    path=path,
                )
            )
            continue
        if not _set_authoring_path(authoring, path, copy.deepcopy(override["value"])):
            diagnostics.append(
                Diagnostic(code="OVERRIDE_PATH_NOT_FOUND", message="override path does not exist", path=path)
            )
            continue
        _record_override_provenance(
            copy.deepcopy(override["value"]),
            effective_path,
            provenance,
            override_index=index,
            override_path=path,
            source=source,
        )
    return provenance


def _record_override_provenance(
    value: Any,
    path: str,
    result: dict[str, Any],
    *,
    override_index: int,
    override_path: str,
    source: str,
) -> None:
    if isinstance(value, dict):
        result[path] = {
            "authoring_path": path,
            "kind": "explicit_override",
            "override_index": override_index,
            "override_path": override_path,
            "source": source,
        }
        for key, item in value.items():
            _record_override_provenance(
                item,
                join_path(path, key),
                result,
                override_index=override_index,
                override_path=override_path,
                source=source,
            )
        return
    if isinstance(value, list):
        result[path] = {
            "authoring_path": path,
            "kind": "explicit_override",
            "override_index": override_index,
            "override_path": override_path,
            "source": source,
        }
        for index, item in enumerate(value):
            _record_override_provenance(
                item,
                join_path(path, index),
                result,
                override_index=override_index,
                override_path=override_path,
                source=source,
            )
        return
    result[path] = {
        "authoring_path": path,
        "kind": "explicit_override",
        "override_index": override_index,
        "override_path": override_path,
        "source": source,
    }


def _set_authoring_path(root: dict[str, Any], path: str, value: Any) -> bool:
    parts = split_path(path)
    if not parts:
        return False
    current: Any = root
    for part in parts[:-1]:
        if isinstance(current, dict) and part in current:
            current = current[part]
        elif isinstance(current, list) and (index := _list_index(part, len(current))) is not None:
            current = current[index]
        else:
            return False
    final = parts[-1]
    if isinstance(current, dict):
        current[final] = value
        return True
    index = _list_index(final, len(current)) if isinstance(current, list) else None
    if isinstance(current, list) and index is not None:
        current[index] = value
        return True
    return False


def _unknown_fields(
    value: dict[str, Any],
    allowed: set[str],
    path: str,
    diagnostics: list[Diagnostic],
    locations: Mapping[str, SourceLocation],
    source: str,
) -> None:
    for key in sorted(set(value) - allowed):
        child = join_path(path, key)
        diagnostics.append(
            _diagnostic(
                "UNKNOWN_FIELD",
                f"unknown field {key!r}",
                child,
                locations,
                source,
                suggestions=tuple(_close_matches(key, allowed)),
            )
        )


def _reject_forbidden_keys(
    value: Any,
    diagnostics: list[Diagnostic],
    locations: Mapping[str, SourceLocation],
    *,
    source: str,
    path: str = "",
) -> None:
    if isinstance(value, dict):
        for key, item in value.items():
            child = join_path(path, str(key))
            if child in {"scenario.behavior", "scenario.evaluation"}:
                continue
            child_parts = split_path(child)
            if len(child_parts) == 3 and child_parts[0] == "plugins" and child_parts[2] == "config":
                # Plugin-private schema fields are ordinary business data.
                # Composition directives remain forbidden everywhere else.
                continue
            if key in _FORBIDDEN_AUTHORING_KEYS:
                diagnostics.append(
                    _diagnostic(
                        "CONFIG_COMPOSITION_FORBIDDEN",
                        "Run files are single documents; FROM/include/$ref/extends are not supported",
                        child,
                        locations,
                        source,
                    )
                )
            _reject_forbidden_keys(item, diagnostics, locations, source=source, path=child)
    elif isinstance(value, list):
        for index, item in enumerate(value):
            child = join_path(path, index)
            _reject_forbidden_keys(item, diagnostics, locations, source=source, path=child)


def _record_authoring_provenance(value: Any, result: dict[str, Any], *, source: str, path: str = "") -> None:
    if isinstance(value, dict):
        for key, item in value.items():
            child = join_path(path, key)
            _record_authoring_provenance(item, result, source=source, path=child)
    elif isinstance(value, list):
        for index, item in enumerate(value):
            child = join_path(path, index)
            _record_authoring_provenance(item, result, source=source, path=child)
    else:
        result[path] = {"kind": "authoring", "source": source}


def _canonical_plugin_access_authoring(authoring: dict[str, Any]) -> dict[str, Any]:
    """Erase the sole spelling difference between omitted access and ``all``."""

    canonical = copy.deepcopy(authoring)
    plugins = canonical.get("plugins")
    if not isinstance(plugins, dict):
        return canonical
    for plugin in plugins.values():
        if isinstance(plugin, dict) and plugin.get("access") == "all":
            plugin.pop("access", None)
    return canonical


def _record_component_provenance(
    path: str,
    component: ResolvedComponent,
    defaults: dict[str, Any],
    raw: dict[str, Any],
    result: dict[str, Any],
    *,
    source: str,
) -> None:
    component_origin = _component_origin(component)
    if (authored_use := _validated_authored_component_selector(raw.get("use"))) is not None:
        component_origin.update(
            {
                "authoring_path": join_path(path, "use"),
                "requested": authored_use,
                "source": _sanitize_config_source(source),
            }
        )
    result[join_path(path, "component")] = component_origin

    def record_defaults(value: Any, relative: str = "") -> None:
        full = f"{path}.{relative}" if relative else path
        if isinstance(value, dict):
            for key, item in value.items():
                record_defaults(item, join_path(relative, key))
        elif isinstance(value, list):
            for index, item in enumerate(value):
                record_defaults(item, join_path(relative, index))
        elif not _raw_contains(raw, relative):
            result[full] = {
                "component": component.identity,
                "kind": "component_default",
                "manifest_sha256": component.manifest_sha256,
                "version": component.version,
            }

    record_defaults(defaults)


def _record_scenario_component_provenance(
    body: dict[str, Any],
    component: ResolvedComponent,
    result: dict[str, Any],
) -> None:
    origin = {
        "component": component.identity,
        "kind": "scenario_component_default",
        "manifest_sha256": component.manifest_sha256,
        "source": _sanitize_config_source(component.manifest_source),
        "version": component.version,
    }

    def record(value: Any, effective_path: str, defaults_path: str) -> None:
        if isinstance(value, dict):
            if not value:
                result[effective_path] = {**origin, "defaults_path": defaults_path}
            for key, item in value.items():
                record(item, join_path(effective_path, key), join_path(defaults_path, key))
        elif isinstance(value, list):
            if not value:
                result[effective_path] = {**origin, "defaults_path": defaults_path}
            for index, item in enumerate(value):
                record(item, join_path(effective_path, index), join_path(defaults_path, index))
        else:
            result[effective_path] = {**origin, "defaults_path": defaults_path}

    record(body, "scenario", "defaults")
    for section in ("behavior", "evaluation"):
        if section not in body:
            result[join_path("scenario", section)] = {
                **origin,
                "defaults_path": f"defaults.{section}",
                "kind": "scenario_component_section_absent",
            }


def _record_plugin_provenance(
    path: str,
    component: ResolvedComponent,
    defaults: dict[str, Any],
    author_config: dict[str, Any],
    *,
    authored_use: Any,
    item: dict[str, Any],
    requirements: dict[str, Any],
    bindings: dict[str, str],
    derived_bindings: set[str],
    access: dict[str, Any],
    access_policy: dict[str, Any],
    artifact_origins: tuple[dict[str, Any], ...],
    derived_access_origins: tuple[dict[str, Any], ...],
    session: dict[str, Any],
    provenance: dict[str, Any],
    source: str,
    compiled_config: dict[str, Any] | None = None,
    compiled_config_origins: dict[str, dict[str, Any]] | None = None,
) -> None:
    component_origin = _component_origin(component)
    if (selector := _validated_authored_component_selector(authored_use)) is not None:
        component_origin.update(
            {
                "authoring_path": join_path(path, "use"),
                "requested": selector,
                "source": _sanitize_config_source(source),
            }
        )
    provenance[join_path(path, "component")] = component_origin
    effective_config = (
        copy.deepcopy(compiled_config) if compiled_config is not None else _deep_merge(defaults, author_config)
    )

    def record_config(value: Any, relative: str = "") -> None:
        config_path = join_path(path, "config")
        effective_path = f"{config_path}.{relative}" if relative else config_path
        if isinstance(value, dict):
            if not value:
                record_config_leaf(effective_path, relative)
            for key, item in value.items():
                record_config(item, join_path(relative, key))
        elif isinstance(value, list):
            if not value:
                record_config_leaf(effective_path, relative)
            for index, item in enumerate(value):
                record_config(item, join_path(relative, index))
        else:
            record_config_leaf(effective_path, relative)

    def record_config_leaf(effective_path: str, relative: str) -> None:
        if compiled_config_origins is not None and relative in compiled_config_origins:
            provenance[effective_path] = copy.deepcopy(compiled_config_origins[relative])
        elif _raw_contains(author_config, relative):
            provenance[effective_path] = {
                "authoring_path": effective_path,
                "kind": "authoring",
                "source": source,
            }
        else:
            provenance[effective_path] = {
                "component": component.identity,
                "kind": "component_default",
                "manifest_sha256": component.manifest_sha256,
                "version": component.version,
            }

    def record_tree(value: Any, root: str, origin: dict[str, Any]) -> None:
        if isinstance(value, dict):
            if not value:
                provenance[root] = copy.deepcopy(origin)
            for key, nested in value.items():
                record_tree(nested, join_path(root, key), origin)
        elif isinstance(value, list):
            if not value:
                provenance[root] = copy.deepcopy(origin)
            for index, nested in enumerate(value):
                record_tree(nested, join_path(root, index), origin)
        else:
            provenance[root] = copy.deepcopy(origin)

    record_config(effective_config)
    manifest_origin = _component_origin(component)
    manifest_origin["kind"] = "plugin_manifest_contract"
    record_tree(requirements, join_path(path, "requirements"), manifest_origin)

    authored_bindings = item.get("bindings") if isinstance(item.get("bindings"), dict) else {}
    for role, value in bindings.items():
        if role in derived_bindings:
            binding_path = join_path(join_path(path, "bindings"), role)
            provenance[binding_path] = {
                "component": component.identity,
                "kind": "derived",
                "source": _PLUGIN_INFERRED_BINDING_SOURCE,
                "value": value,
            }
        elif role in authored_bindings:
            binding_path = join_path(join_path(path, "bindings"), role)
            provenance[binding_path] = {
                "authoring_path": binding_path,
                "kind": "authoring",
                "source": source,
            }

    def record_mixed_block(value: Any, block_name: str, author_value: dict[str, Any], relative: str = "") -> None:
        block_path = join_path(path, block_name)
        effective_path = f"{block_path}.{relative}" if relative else block_path
        if isinstance(value, dict):
            if not value:
                record_mixed_leaf(effective_path, author_value, relative)
            for key, nested in value.items():
                child = join_path(relative, key)
                record_mixed_block(nested, block_name, author_value, child)
        elif isinstance(value, list):
            if not value:
                record_mixed_leaf(effective_path, author_value, relative)
            for index, nested in enumerate(value):
                child = join_path(relative, index)
                record_mixed_block(nested, block_name, author_value, child)
        else:
            record_mixed_leaf(effective_path, author_value, relative)

    def record_mixed_leaf(
        effective_path: str,
        author_value: dict[str, Any],
        relative: str,
    ) -> None:
        if _raw_contains(author_value, relative):
            provenance[effective_path] = {
                "authoring_path": effective_path,
                "kind": "authoring",
                "source": source,
            }
        else:
            provenance[effective_path] = copy.deepcopy(manifest_origin)

    for block_name, block_value in (("access", access), ("session", session)):
        raw_block = item.get(block_name)
        authored = raw_block if isinstance(raw_block, dict) else {}
        record_mixed_block(block_value, block_name, authored)
    provenance[join_path(path, "access")] = {
        "kind": "plugin_access_policy",
        **copy.deepcopy(access_policy),
    }
    artifacts = requirements.get("artifacts", {})
    for artifact_origin in artifact_origins:
        artifact_id = artifact_origin.get("artifact")
        record = artifacts.get(artifact_id) if isinstance(artifacts, dict) else None
        if not isinstance(artifact_id, str) or not isinstance(record, dict):
            continue
        details = {key: value for key, value in artifact_origin.items() if value is not None}
        for field in sorted(record):
            artifact_path = join_path(join_path(join_path(path, "requirements"), "artifacts"), artifact_id)
            provenance[join_path(artifact_path, field)] = {
                "component": component.identity,
                "field": field,
                "kind": "plugin_artifact_selector",
                "manifest_sha256": component.manifest_sha256,
                "version": component.version,
                **copy.deepcopy(details),
            }
    for derived in derived_access_origins:
        derived_details = copy.deepcopy(derived)
        derived_details.pop("kind", None)
        derived_details.pop("value", None)
        origin = {
            "component": component.identity,
            "kind": "plugin_config_scope_selector",
            "manifest_sha256": component.manifest_sha256,
            "version": component.version,
            **derived_details,
        }
        derived_kind = derived.get("kind")
        if derived_kind == "observe":
            value = derived.get("value")
            for block, values in (
                ("requirements.observation_channels", requirements.get("observation_channels", [])),
                ("access.observe", access.get("observe", [])),
            ):
                if value in values:
                    provenance[f"{path}.{block}.{values.index(value)}"] = copy.deepcopy(origin)
        elif derived_kind == "control":
            role = derived.get("binding")
            group = derived.get("group")
            if not isinstance(role, str):
                continue
            for block, groups in (
                ("requirements.control_groups", requirements.get("control_groups", {}).get(role, [])),
                ("access.control", access.get("control", {}).get(role, [])),
            ):
                if group in groups:
                    role_path = join_path(f"{path}.{block}", role)
                    provenance[join_path(role_path, groups.index(group))] = copy.deepcopy(origin)


def _raw_contains(raw: dict[str, Any], path: str) -> bool:
    current: Any = raw
    if not path:
        return True
    for part in split_path(path):
        if isinstance(current, dict) and part in current:
            current = current[part]
        elif isinstance(current, list) and (index := _list_index(part, len(current))) is not None:
            current = current[index]
        else:
            return False
    return True


def _list_index(value: str, length: int) -> int | None:
    if not value or len(value) > 10 or not value.isascii() or not value.isdecimal():
        return None
    index = int(value)
    return index if index < length else None


def _component_origin(component: ResolvedComponent) -> dict[str, Any]:
    return {
        "component": component.identity,
        "kind": "component_manifest",
        "manifest_sha256": component.manifest_sha256,
        "variant": component.variant,
        "version": component.version,
    }


def _validated_authored_component_selector(value: Any) -> str | None:
    if not isinstance(value, str):
        return None
    try:
        ComponentReference.parse(value)
    except (TypeError, ValueError):
        return None
    return value


def _component_identity(component: ResolvedComponent) -> dict[str, Any]:
    return {
        "identity": component.identity,
        "manifest_sha256": component.manifest_sha256,
        "variant": component.variant,
        "version": component.version,
    }


def _plugin_has_control_access(plugin: Any) -> bool:
    if not isinstance(plugin, dict):
        return False
    access = plugin.get("access")
    if not isinstance(access, dict):
        return False
    control = access.get("control")
    return isinstance(control, dict) and any(isinstance(groups, list) and bool(groups) for groups in control.values())


def _flatten_entities(scene: dict[str, Any]) -> dict[str, Any]:
    entities: dict[str, Any] = {}
    environment = scene.get("environment")
    if isinstance(environment, dict) and environment:
        entities["environment"] = environment
    for group in _SCENE_FIELDS - {"environment"}:
        values = scene.get(group, {})
        if isinstance(values, dict):
            for name, entity in values.items():
                if group == "fluids" and isinstance(entity, dict):
                    entities[f"{group}.{name}"] = strip_fluid_declarations(entity)
                else:
                    entities[f"{group}.{name}"] = entity
    return entities


def _variant_mapping(selection: ManifestSelection, key: str) -> dict[str, Any]:
    value = selection.variant.get(key, FrozenDict())
    if isinstance(value, FrozenDict):
        result = thaw(value)
        assert isinstance(result, dict)
        return result
    return {}


def _deep_merge(base: Any, override: Any) -> Any:
    if isinstance(base, dict) and isinstance(override, dict):
        result = copy.deepcopy(base)
        for key, value in override.items():
            result[key] = _deep_merge(result[key], value) if key in result else copy.deepcopy(value)
        return result
    return copy.deepcopy(override)


def _nested_key_paths(value: Any, key_name: str, prefix: str = "") -> tuple[str, ...]:
    paths: list[str] = []
    if isinstance(value, dict):
        for key, child in value.items():
            child_path = _relative_path(prefix, key)
            if key == key_name:
                paths.append(child_path)
            paths.extend(_nested_key_paths(child, key_name, child_path))
    elif isinstance(value, list):
        for index, child in enumerate(value):
            paths.extend(_nested_key_paths(child, key_name, _relative_path(prefix, index)))
    return tuple(paths)


def _compile_authored_config_component_selector(
    value: Any,
    *,
    path: str,
    diagnostics: list[Diagnostic],
) -> dict[str, Any] | None:
    if not isinstance(value, dict):
        diagnostics.append(
            Diagnostic(
                code="PLUGIN_CONFIG_COMPONENT_MAPPING_REQUIRED",
                message="a config component must contain use and optional config",
                path=path,
                actual=_safe_type_name(type(value)),
            )
        )
        return None
    for field in sorted(set(value) - {"config", "use"}):
        diagnostics.append(
            Diagnostic(
                code="PLUGIN_CONFIG_COMPONENT_LOCK_FIELD_FORBIDDEN",
                message="users may specify only use and config; lock provenance is compiler-owned",
                path=f"{path}.{field}",
                actual=field,
            )
        )
    requested = value.get("use")
    config = value.get("config", {})
    if not isinstance(requested, str):
        diagnostics.append(
            Diagnostic(
                code="PLUGIN_CONFIG_COMPONENT_USE_REQUIRED",
                message="a config component requires a use reference",
                path=f"{path}.use",
                actual=requested,
            )
        )
    if not isinstance(config, dict):
        diagnostics.append(
            Diagnostic(
                code="MAPPING_REQUIRED",
                message="config component private config must be a mapping",
                path=f"{path}.config",
                actual=_safe_type_name(type(config)),
            )
        )
    if not isinstance(requested, str) or not isinstance(config, dict) or set(value) - {"config", "use"}:
        return None
    return {"use": requested, "config": copy.deepcopy(config)}


def _config_component_lock(
    component: ResolvedComponent,
    config: dict[str, Any],
    semantics: dict[str, Any],
) -> dict[str, Any]:
    runtime = semantics.get("runtime", {})
    if not isinstance(runtime, dict):  # pragma: no cover - semantic compiler invariant
        runtime = {}
    return {
        "api_version": semantics.get("api_version", ""),
        "capability_digest": semantics.get("capability_digest", ""),
        "config": copy.deepcopy(config),
        "distribution": runtime.get("distribution", ""),
        "distribution_version": runtime.get("distribution_version", ""),
        "entry_point_group": runtime.get("entry_point_group", ""),
        "entry_point_name": runtime.get("entry_point_name", ""),
        "entry_point_value": runtime.get("entry_point_value", ""),
        "identity": component.identity,
        "manifest_sha256": component.manifest_sha256,
        "schema": CONFIG_COMPONENT_LOCK_SCHEMA,
        "variant": component.variant,
        "version": component.version,
    }


def _set_plugin_config_target(root: dict[str, Any], dotted_path: str, value: Any) -> bool:
    parts = dotted_path.split(".")
    current: dict[str, Any] = root
    for segment in parts[:-1]:
        child = current.get(segment)
        if not isinstance(child, dict):
            return False
        current = child
    current[parts[-1]] = copy.deepcopy(value)
    return True


def _set_existing_plugin_config_path(root: dict[str, Any], dotted_path: str, value: Any) -> None:
    parts = dotted_path.split(".")
    current: dict[str, Any] = root
    for segment in parts[:-1]:
        child = current.get(segment)
        assert isinstance(child, dict)
        current = child
    assert parts[-1] in current
    current[parts[-1]] = value


def _relative_path(prefix: str, segment: str | int) -> str:
    return join_path(prefix, segment) if prefix else join_path("", segment)


def _record_tree_origins(
    value: Any,
    result: dict[str, dict[str, Any]],
    *,
    origin: dict[str, Any],
    prefix: str = "",
) -> None:
    if isinstance(value, dict):
        if not value:
            result[prefix] = copy.deepcopy(origin)
        for key, child in value.items():
            _record_tree_origins(child, result, origin=origin, prefix=_relative_path(prefix, key))
    elif isinstance(value, list):
        if not value:
            result[prefix] = copy.deepcopy(origin)
        for index, child in enumerate(value):
            _record_tree_origins(child, result, origin=origin, prefix=_relative_path(prefix, index))
    else:
        result[prefix] = copy.deepcopy(origin)


def _remove_tree_origins(result: dict[str, dict[str, Any]], prefix: str) -> None:
    for key in tuple(result):
        if key == prefix or key.startswith(f"{prefix}."):
            del result[key]


def _overlay_tree_origins(
    value: Any,
    result: dict[str, dict[str, Any]],
    *,
    origin: dict[str, Any],
    prefix: str = "",
) -> None:
    if isinstance(value, dict) and value:
        for key, child in value.items():
            _overlay_tree_origins(child, result, origin=origin, prefix=_relative_path(prefix, key))
        return
    _remove_tree_origins(result, prefix)
    _record_tree_origins(value, result, origin=origin, prefix=prefix)


def _overlay_authored_origins(
    value: Any,
    result: dict[str, dict[str, Any]],
    *,
    path: str,
    origin: dict[str, Any],
    prefix: str = "",
) -> None:
    if isinstance(value, dict) and value:
        for key, child in value.items():
            _overlay_authored_origins(
                child,
                result,
                path=path,
                origin=origin,
                prefix=_relative_path(prefix, key),
            )
        return
    if isinstance(value, list) and value:
        _remove_tree_origins(result, prefix)
        for index, child in enumerate(value):
            _overlay_authored_origins(
                child,
                result,
                path=path,
                origin=origin,
                prefix=_relative_path(prefix, index),
            )
        return
    authored = copy.deepcopy(origin)
    authored["authoring_path"] = f"{path}.config.{prefix}" if prefix else f"{path}.config"
    _remove_tree_origins(result, prefix)
    _record_tree_origins(value, result, origin=authored, prefix=prefix)


def _replace_component_origins(
    origins: dict[str, dict[str, Any]],
    *,
    component_path: str,
    component: ResolvedComponent,
    selector_config: dict[str, Any],
) -> None:
    previous = {key: copy.deepcopy(value) for key, value in origins.items()}
    _remove_tree_origins(origins, component_path)
    manifest_origin = {
        "component": component.identity,
        "kind": "plugin_config_component_manifest",
        "manifest_sha256": component.manifest_sha256,
        "variant": component.variant,
        "version": component.version,
    }
    lock_metadata = {
        "api_version": None,
        "capability_digest": None,
        "distribution": None,
        "distribution_version": None,
        "entry_point_group": None,
        "entry_point_name": None,
        "entry_point_value": None,
        "identity": None,
        "manifest_sha256": None,
        "schema": None,
        "variant": None,
        "version": None,
    }
    for field in lock_metadata:
        origins[_relative_path(component_path, field)] = copy.deepcopy(manifest_origin)
    default_origin = {
        "component": component.identity,
        "kind": "plugin_config_component_default",
        "manifest_sha256": component.manifest_sha256,
        "variant": component.variant,
        "version": component.version,
    }
    config_prefix = _relative_path(component_path, "config")
    _record_tree_origins(thaw(component.defaults), origins, origin=default_origin, prefix=config_prefix)

    missing = object()

    def restore_source_tree(value: Any, relative: str) -> None:
        source_path = config_prefix if not relative else f"{config_prefix}.{relative}"
        if isinstance(value, dict) and value:
            for key, child in value.items():
                restore_source_tree(child, _relative_path(relative, key))
            return
        if isinstance(value, list) and value:
            for index, child in enumerate(value):
                restore_source_tree(child, _relative_path(relative, index))
            return
        source_origin = previous.get(source_path)
        if source_origin is not None:
            origins[source_path] = copy.deepcopy(source_origin)

    def restore_override(value: Any, relative: str = "", base: Any = missing) -> None:
        source_path = config_prefix if not relative else f"{config_prefix}.{relative}"
        if isinstance(value, dict) and isinstance(base, dict):
            for key, child in value.items():
                restore_override(
                    child,
                    _relative_path(relative, key),
                    base.get(key, missing),
                )
            return
        _remove_tree_origins(origins, source_path)
        restore_source_tree(value, relative)

    restore_override(selector_config, base=thaw(component.defaults))


def _record_plugin_configuration_provenance(
    path: str,
    configuration: dict[str, Any],
    provenance: dict[str, Any],
) -> None:
    preset = configuration.get("preset")
    if isinstance(preset, dict):
        provenance[f"{path}.configuration.preset"] = {
            "component": preset.get("identity"),
            "kind": "plugin_config_preset",
            "manifest_sha256": preset.get("manifest_sha256"),
            "variant": preset.get("variant"),
            "version": preset.get("version"),
        }
    components = configuration.get("components")
    if isinstance(components, dict):
        for component_path, metadata in components.items():
            if not isinstance(component_path, str) or not isinstance(metadata, dict):
                continue
            effective_path = join_path(f"{path}.configuration.components", component_path)
            provenance[effective_path] = {
                "component": metadata.get("identity"),
                "kind": "plugin_config_component_manifest",
                "manifest_sha256": metadata.get("manifest_sha256"),
                "variant": metadata.get("variant"),
                "version": metadata.get("version"),
            }


def _vector(value: Any, size: int, path: str, diagnostics: list[Diagnostic]) -> list[float]:
    if not isinstance(value, (list, tuple)) or len(value) != size:
        diagnostics.append(Diagnostic(code="INVALID_VECTOR", message=f"value must contain {size} numbers", path=path))
        return [0.0] * size
    result: list[float] = []
    for item in value:
        number = _finite_float(item)
        if number is None:
            diagnostics.append(
                Diagnostic(code="FINITE_NUMBER_REQUIRED", message="vector values must be finite numbers", path=path)
            )
            return [0.0] * size
        result.append(number)
    return result


def _positive_number(value: Any, path: str, diagnostics: list[Diagnostic]) -> float:
    number = _finite_float(value)
    if number is None or number <= 0:
        diagnostics.append(
            Diagnostic(code="POSITIVE_NUMBER_REQUIRED", message="value must be a positive finite number", path=path)
        )
        return 0.0
    return number


def _finite_float(value: Any) -> float | None:
    if not isinstance(value, (int, float)) or isinstance(value, bool):
        return None
    try:
        number = float(value)
    except (OverflowError, TypeError, ValueError):
        return None
    return number if math.isfinite(number) else None


def _integer_ratio(numerator: float, denominator: float) -> bool:
    ratio = numerator / denominator
    if not math.isfinite(ratio):
        return False
    return abs(ratio - round(ratio)) < 1e-12


def _validate_finite_tree(value: Any, path: str, diagnostics: list[Diagnostic]) -> None:
    if isinstance(value, dict):
        for key, item in value.items():
            _validate_finite_tree(item, join_path(path, key), diagnostics)
    elif isinstance(value, list):
        for index, item in enumerate(value):
            _validate_finite_tree(item, join_path(path, index), diagnostics)
    elif isinstance(value, (int, float)) and not isinstance(value, bool) and _finite_float(value) is None:
        diagnostics.append(Diagnostic(code="FINITE_NUMBER_REQUIRED", message="numeric state must be finite", path=path))


def _compile_contact_compliance(
    params: dict[str, Any],
    *,
    entity_kind: str,
    run_backend: str,
    component_config_schema: dict[str, Any],
    path: str,
    diagnostics: list[Diagnostic],
) -> dict[str, Any] | None:
    """Canonical, opt-in force-spring contact; never reinterpret on other backends."""
    if "contact_compliance" not in params:
        return None
    profile_path = join_path(path, "contact_compliance")
    profile = params["contact_compliance"]
    start = len(diagnostics)

    def invalid(code: str, message: str, field: str | None = None) -> None:
        diagnostics.append(Diagnostic(
            code=code, message=message,
            path=profile_path if field is None else join_path(profile_path, field),
        ))

    properties = component_config_schema.get("properties")
    if not (component_config_schema.get("type") == "object"
            and type(properties) is dict and "contact_compliance" in properties):
        invalid("CONTACT_COMPLIANCE_SCHEMA_DECLARATION_REQUIRED",
                "component config_schema must explicitly declare properties.contact_compliance")
    if entity_kind != "object":
        invalid("CONTACT_COMPLIANCE_ENTITY_KIND_REQUIRED", "contact_compliance is valid only for rigid object entities")
    if run_backend != "isaaclab":
        invalid("CONTACT_COMPLIANCE_BACKEND_UNSUPPORTED", "contact_compliance requires the isaaclab backend")
    if type(profile) is not dict:
        invalid("CONTACT_COMPLIANCE_MAPPING_REQUIRED", "contact_compliance must be a non-null mapping")
        return None
    required = {"stiffness_n_m", "damping_n_s_m"}
    modes = {"stiffness_combine_mode", "damping_combine_mode"}
    for key in sorted(set(profile) - required - modes):
        invalid("UNKNOWN_CONTACT_COMPLIANCE_FIELD", "unsupported contact_compliance field", key)
    result: dict[str, Any] = {}
    for key in sorted(required):
        if key not in profile:
            invalid("CONTACT_COMPLIANCE_FIELD_REQUIRED", "required contact_compliance field is missing", key)
            continue
        value = profile[key]
        try:
            number = float(value) if type(value) in (int, float) else math.nan
        except (OverflowError, ValueError):
            number = math.nan
        if not math.isfinite(number) or number < 0.0 or (key == "stiffness_n_m" and number == 0.0):
            invalid("CONTACT_COMPLIANCE_NUMBER_INVALID",
                    "expected finite numeric stiffness > 0 or damping >= 0; bool is not a number", key)
        else:
            result[key] = 0.0 if number == 0.0 else number
    for key in sorted(modes):
        value = profile.get(key, "max")
        if type(value) is not str or value not in {"average", "min", "multiply", "max"}:
            invalid("CONTACT_COMPLIANCE_COMBINE_MODE_INVALID", "expected average, min, multiply, or max", key)
        else:
            result[key] = value
    return result if len(diagnostics) == start else None


def _compile_articulation_drive_profile(
    params: dict[str, Any],
    *,
    entity_kind: str,
    run_backend: str,
    component_variant: str,
    component_semantics: dict[str, Any],
    component_config_schema: dict[str, Any],
    path: str,
    diagnostics: list[Diagnostic],
) -> dict[str, Any] | None:
    """Validate and canonicalize an optional component-owned drive profile."""

    if _ARTICULATION_DRIVE_PARAM not in params:
        return None
    profile_path = join_path(path, _ARTICULATION_DRIVE_PARAM)
    profile = params[_ARTICULATION_DRIVE_PARAM]
    diagnostic_start = len(diagnostics)

    properties = component_config_schema.get("properties")
    if not (
        component_config_schema.get("type") == "object"
        and type(properties) is dict
        and _ARTICULATION_DRIVE_PARAM in properties
    ):
        diagnostics.append(
            Diagnostic(
                code="ARTICULATION_DRIVE_SCHEMA_DECLARATION_REQUIRED",
                message=(
                    "component config_schema must explicitly declare properties.articulation_drive; "
                    "additionalProperties does not grant this physical calibration field"
                ),
                path=profile_path,
            )
        )

    if entity_kind not in {"articulation", "robot"}:
        diagnostics.append(
            Diagnostic(
                code="ARTICULATION_DRIVE_ENTITY_KIND_REQUIRED",
                message="articulation_drive is valid only for robot and articulation entities",
                path=profile_path,
                actual=entity_kind,
                expected=("articulation", "robot"),
            )
        )
        return None
    if type(profile) is not dict:
        diagnostics.append(
            Diagnostic(
                code="ARTICULATION_DRIVE_MAPPING_REQUIRED",
                message="articulation_drive must be an exact mapping",
                path=profile_path,
                actual=_safe_type_name(type(profile)),
            )
        )
        return None

    for field in sorted(set(profile) - _ARTICULATION_DRIVE_FIELDS):
        diagnostics.append(
            Diagnostic(
                code="UNKNOWN_ARTICULATION_DRIVE_FIELD",
                message="field is outside fastsim-articulation-drive-profile/1",
                path=join_path(profile_path, field),
                actual=field,
                suggestions=tuple(sorted(_ARTICULATION_DRIVE_FIELDS)),
            )
        )
    for field in sorted(_ARTICULATION_DRIVE_FIELDS - set(profile)):
        diagnostics.append(
            Diagnostic(
                code="ARTICULATION_DRIVE_FIELD_REQUIRED",
                message="required articulation drive profile field is missing",
                path=join_path(profile_path, field),
            )
        )

    profile_schema = profile.get("schema")
    if profile_schema != _ARTICULATION_DRIVE_SCHEMA:
        diagnostics.append(
            Diagnostic(
                code="UNSUPPORTED_ARTICULATION_DRIVE_SCHEMA",
                message=f"articulation drive schema must equal {_ARTICULATION_DRIVE_SCHEMA!r}",
                path=join_path(profile_path, "schema"),
                actual=profile_schema,
            )
        )

    profile_backend = profile.get("backend")
    supported_backends = frozenset(_ARTICULATION_DRIVE_SETTINGS)
    if type(profile_backend) is not str or profile_backend not in supported_backends:
        diagnostics.append(
            Diagnostic(
                code="UNSUPPORTED_ARTICULATION_DRIVE_BACKEND",
                message="articulation drive backend must be mujoco or pybullet",
                path=join_path(profile_path, "backend"),
                actual=profile_backend,
                suggestions=tuple(sorted(supported_backends)),
            )
        )
    elif profile_backend != run_backend:
        diagnostics.append(
            Diagnostic(
                code="ARTICULATION_DRIVE_BACKEND_MISMATCH",
                message="articulation drive backend must equal the Run backend",
                path=join_path(profile_path, "backend"),
                actual=profile_backend,
                expected=run_backend,
            )
        )
    if component_variant != run_backend:
        diagnostics.append(
            Diagnostic(
                code="ARTICULATION_DRIVE_VARIANT_BACKEND_MISMATCH",
                message="articulation_drive requires an explicit component variant matching the Run backend",
                path=join_path(profile_path, "backend"),
                actual=component_variant,
                expected=run_backend,
            )
        )

    joints = profile.get("joints")
    if type(joints) is not dict:
        diagnostics.append(
            Diagnostic(
                code="ARTICULATION_DRIVE_JOINTS_MAPPING_REQUIRED",
                message="articulation_drive.joints must be a mapping",
                path=join_path(profile_path, "joints"),
                actual=_safe_type_name(type(joints)),
            )
        )
        return None
    if not joints:
        diagnostics.append(
            Diagnostic(
                code="ARTICULATION_DRIVE_JOINTS_REQUIRED",
                message="articulation_drive.joints must contain at least one declared stable joint",
                path=join_path(profile_path, "joints"),
            )
        )
        return None

    declared_value = component_semantics.get("joints", [])
    declared_joints = set(declared_value) if type(declared_value) is list else set()
    allowed_settings = (
        _ARTICULATION_DRIVE_SETTINGS[profile_backend]
        if isinstance(profile_backend, str) and profile_backend in _ARTICULATION_DRIVE_SETTINGS
        else frozenset()
    )
    required_settings = (
        _ARTICULATION_DRIVE_REQUIRED_SETTINGS[profile_backend]
        if isinstance(profile_backend, str) and profile_backend in _ARTICULATION_DRIVE_REQUIRED_SETTINGS
        else frozenset()
    )
    compiled_joints: dict[str, dict[str, float]] = {}
    joints_path = join_path(profile_path, "joints")
    for joint, settings in sorted(joints.items(), key=lambda item: str(item[0])):
        joint_path = join_path(joints_path, joint) if isinstance(joint, str) else joints_path
        if type(joint) is not str or not joint:
            diagnostics.append(
                Diagnostic(
                    code="INVALID_ARTICULATION_DRIVE_JOINT_NAME",
                    message="articulation drive joint names must be non-empty stable strings",
                    path=joint_path,
                    actual=joint,
                )
            )
            continue
        if joint not in declared_joints:
            diagnostics.append(
                Diagnostic(
                    code="ARTICULATION_DRIVE_JOINT_NOT_FOUND",
                    message="articulation drive joint is absent from the selected component semantics.joints",
                    path=joint_path,
                    actual=joint,
                    suggestions=tuple(sorted(declared_joints)),
                )
            )
        if type(settings) is not dict:
            diagnostics.append(
                Diagnostic(
                    code="ARTICULATION_DRIVE_SETTINGS_MAPPING_REQUIRED",
                    message="each articulation drive joint must map to an exact settings mapping",
                    path=joint_path,
                    actual=_safe_type_name(type(settings)),
                )
            )
            continue
        for field in sorted(set(settings) - allowed_settings):
            diagnostics.append(
                Diagnostic(
                    code="UNKNOWN_ARTICULATION_DRIVE_SETTING",
                    message=f"setting is not supported by the {profile_backend!r} drive profile",
                    path=join_path(joint_path, field),
                    actual=field,
                    suggestions=tuple(sorted(allowed_settings)),
                )
            )
        for field in sorted(required_settings - set(settings)):
            diagnostics.append(
                Diagnostic(
                    code="ARTICULATION_DRIVE_SETTING_REQUIRED",
                    message=f"required {profile_backend!r} articulation drive setting is missing",
                    path=join_path(joint_path, field),
                )
            )

        compiled_settings: dict[str, float] = {}
        for field in sorted(allowed_settings & set(settings)):
            setting_path = join_path(joint_path, field)
            number = _finite_float(settings[field])
            if number is None:
                diagnostics.append(
                    Diagnostic(
                        code="ARTICULATION_DRIVE_FINITE_NUMBER_REQUIRED",
                        message="articulation drive settings must be finite numbers and cannot be boolean",
                        path=setting_path,
                        actual=_safe_type_name(type(settings[field])),
                    )
                )
                continue
            if profile_backend == "mujoco" and number < 0.0:
                diagnostics.append(
                    Diagnostic(
                        code="ARTICULATION_DRIVE_NONNEGATIVE_REQUIRED",
                        message="MuJoCo position stiffness and damping must be nonnegative",
                        path=setting_path,
                        actual=number,
                    )
                )
                continue
            if profile_backend == "pybullet" and not 0.0 <= number <= 1.0:
                diagnostics.append(
                    Diagnostic(
                        code="ARTICULATION_DRIVE_GAIN_OUT_OF_RANGE",
                        message="PyBullet position and velocity gains must be within [0, 1]",
                        path=setting_path,
                        actual=number,
                    )
                )
                continue
            compiled_settings[field] = number
        compiled_joints[joint] = compiled_settings

    if len(diagnostics) != diagnostic_start:
        return None
    assert isinstance(profile_backend, str)
    return {
        "backend": profile_backend,
        "joints": compiled_joints,
        "schema": _ARTICULATION_DRIVE_SCHEMA,
    }


def _articulation_drive_profile_is_canonical(actual: Any, canonical: Any) -> bool:
    if type(actual) is not type(canonical):
        return False
    if type(actual) is dict:
        return set(actual) == set(canonical) and all(
            _articulation_drive_profile_is_canonical(actual[key], canonical[key]) for key in canonical
        )
    if type(actual) is list:
        return len(actual) == len(canonical) and all(
            _articulation_drive_profile_is_canonical(left, right) for left, right in zip(actual, canonical, strict=True)
        )
    return bool(actual == canonical)


def _validate_articulated_initial_state(
    initial_state: dict[str, Any],
    component: ResolvedComponent,
    *,
    expected_kind: str,
    path: str,
    diagnostics: list[Diagnostic],
) -> None:
    if expected_kind not in {"articulation", "robot"} or "joints" not in initial_state:
        return
    joint_state = initial_state["joints"]
    if not isinstance(joint_state, dict):
        diagnostics.append(
            Diagnostic(code="MAPPING_REQUIRED", message="initial_state.joints must be a mapping", path=f"{path}.joints")
        )
        return
    semantics = thaw(component.semantics)
    declared_value = semantics.get("joints", []) if isinstance(semantics, dict) else []
    declared = set(declared_value) if isinstance(declared_value, list) else set()
    for joint, state in joint_state.items():
        joint_path = f"{path}.joints.{joint}"
        if joint not in declared:
            diagnostics.append(
                Diagnostic(
                    code="INITIAL_JOINT_NOT_FOUND",
                    message="initial joint state names a joint absent from the component semantics",
                    path=joint_path,
                    actual=joint,
                    suggestions=tuple(sorted(declared)),
                )
            )
        if isinstance(state, (int, float)) and not isinstance(state, bool):
            if _finite_float(state) is None:
                diagnostics.append(
                    Diagnostic(
                        code="FINITE_NUMBER_REQUIRED",
                        message="joint state values must be finite numbers",
                        path=joint_path,
                    )
                )
            continue
        if not isinstance(state, dict):
            diagnostics.append(
                Diagnostic(
                    code="INVALID_INITIAL_JOINT_STATE",
                    message="joint state must be a position number or a position/velocity mapping",
                    path=joint_path,
                )
            )
            continue
        unknown = sorted(set(state) - {"position", "velocity"})
        if unknown:
            diagnostics.append(
                Diagnostic(
                    code="INVALID_INITIAL_JOINT_STATE",
                    message=f"unknown joint state fields: {', '.join(unknown)}",
                    path=joint_path,
                )
            )
        if "position" not in state:
            diagnostics.append(
                Diagnostic(
                    code="INVALID_INITIAL_JOINT_STATE",
                    message="joint state mapping requires position",
                    path=joint_path,
                )
            )
        for field in ("position", "velocity"):
            value = state.get(field)
            if field in state and _finite_float(value) is None:
                diagnostics.append(
                    Diagnostic(
                        code="FINITE_NUMBER_REQUIRED",
                        message="joint state values must be finite numbers",
                        path=f"{joint_path}.{field}",
                    )
                )


def _repath_diagnostics(
    diagnostics: tuple[Diagnostic, ...],
    path: str,
    locations: Mapping[str, SourceLocation],
    source: str,
) -> list[Diagnostic]:
    return [
        Diagnostic(
            code=item.code,
            message=item.message,
            path=path,
            location=locations.get(path, SourceLocation(source)),
            expected=item.expected,
            actual=item.actual,
            suggestions=item.suggestions,
        )
        for item in diagnostics
    ]


def _diagnostic(
    code: str,
    message: str,
    path: str,
    locations: Mapping[str, SourceLocation],
    source: str,
    *,
    actual: Any = None,
    suggestions: tuple[str, ...] = (),
) -> Diagnostic:
    return Diagnostic(
        code=code,
        message=message,
        path=path,
        location=locations.get(path, SourceLocation(source)),
        actual=actual,
        suggestions=suggestions,
    )


def _sanitize_config_source(value: Any) -> str:
    canonical, detach_failure = _detach_config_source(value)
    value = None
    if detach_failure is not None or canonical is None:
        raise ConfigCompileError(
            [
                Diagnostic(
                    code="INVALID_CONFIG_SOURCE",
                    message="configuration source must be a non-empty UTF-8 string of at most 2048 bytes",
                    path="<source>",
                    actual=detach_failure or "unavailable",
                )
            ]
        ) from None
    try:
        parsed = urllib.parse.urlsplit(canonical)
        _ = parsed.port
        sanitized = sanitize_uri(canonical) if parsed.scheme and not _is_windows_drive_path(canonical) else canonical
    except (TypeError, ValueError, OverflowError):
        raise ConfigCompileError(
            [
                Diagnostic(
                    code="INVALID_CONFIG_SOURCE",
                    message="configuration source is malformed",
                    path="<source>",
                )
            ]
        ) from None
    sanitized, sanitized_failure = _detach_config_source(sanitized)
    if sanitized_failure is not None or sanitized is None:
        raise ConfigCompileError(
            [
                Diagnostic(
                    code="INVALID_CONFIG_SOURCE",
                    message="configuration source is not portable after sanitization",
                    path="<source>",
                    actual=sanitized_failure or "unavailable",
                )
            ]
        ) from None
    return sanitized


def _is_windows_drive_path(value: str) -> bool:
    return len(value) >= 3 and value[0].isalpha() and value[1] == ":" and value[2] in {"/", "\\"}


def _attach_missing_diagnostic_source(
    diagnostics: list[Diagnostic],
    start: int,
    source: str,
) -> None:
    location = SourceLocation(_sanitize_config_source(source))
    for index in range(start, len(diagnostics)):
        if diagnostics[index].location is None:
            diagnostics[index] = replace(diagnostics[index], location=location)


def _validate_compiled_portable_value(value: Any, path: str) -> None:
    try:
        validate_portable_graph(value, allow_tuples=False, allow_dataclasses=False)
    except PortableValueError as exc:
        diagnostic_path = path
        for segment in split_path(exc.path):
            diagnostic_path = join_path(diagnostic_path, segment)
        raise ConfigCompileError(
            [
                Diagnostic(
                    code="COMPILED_VALUE_LIMIT_EXCEEDED",
                    message=f"compiled output exceeds the portable value contract: {exc.message}",
                    path=diagnostic_path,
                    actual=exc.code,
                )
            ]
        ) from None


def _close_matches(value: str, allowed: set[str]) -> list[str]:
    import difflib

    return difflib.get_close_matches(value, sorted(allowed), n=3, cutoff=0.35)


def _validate_lock_structure(lock: dict[str, Any], problems: list[str]) -> None:
    _validate_exact_lock_fields(lock, _LOCK_FIELDS, "lock", problems)
    if lock.get("schema") != LOCK_SCHEMA:
        problems.append(f"lock.schema must equal {LOCK_SCHEMA!r}")
    if lock.get("compiler") != "fastsim":
        problems.append("lock.compiler must equal 'fastsim'")
    if not isinstance(lock.get("source"), str) or not lock.get("source"):
        problems.append("lock.source must be a non-empty string")
    else:
        try:
            canonical_source = _sanitize_config_source(lock["source"])
        except ConfigCompileError:
            problems.append("lock.source must be a valid sanitized configuration source")
        else:
            if canonical_source != lock["source"]:
                problems.append("lock.source must not contain credentials, query, or fragment data")
    _validate_sha256(lock.get("lock_digest"), "lock.lock_digest", problems)

    plan = lock.get("plan")
    if not isinstance(plan, dict):
        problems.append("lock.plan must be a mapping")
    else:
        _validate_execution_plan_structure(plan, problems)
        provenance = plan.get("provenance")
        schema_origin = provenance.get("schema") if isinstance(provenance, dict) else None
        provenance_source = schema_origin.get("source") if isinstance(schema_origin, dict) else None
        if isinstance(lock.get("source"), str) and provenance_source != lock.get("source"):
            problems.append("lock.source must equal lock.plan.provenance.schema.source")

    locations = lock.get("resource_locations")
    if not isinstance(locations, list):
        problems.append("lock.resource_locations must be a list")
        return
    location_index: dict[tuple[str, str, str, str], int] = {}
    for index, location in enumerate(locations):
        location_path = f"lock.resource_locations.{index}"
        if not isinstance(location, dict):
            problems.append(f"{location_path} must be a mapping")
            continue
        _validate_exact_lock_fields(location, _LOCK_RESOURCE_LOCATION_FIELDS, location_path, problems)
        for field in _LOCK_RESOURCE_LOCATION_FIELDS - {"sha256"}:
            if not isinstance(location.get(field), str) or not location.get(field):
                problems.append(f"{location_path}.{field} must be a non-empty string")
        locator_values = tuple(location.get(field) for field in ("component", "version", "variant", "name"))
        if all(isinstance(item, str) and item for item in locator_values):
            locator = tuple(str(item) for item in locator_values)
            first_index = location_index.get(locator)
            if first_index is not None:
                problems.append(
                    f"DUPLICATE_RESOURCE_LOCATION [{location_path}]: resource locator duplicates "
                    f"lock.resource_locations.{first_index}"
                )
            else:
                location_index[locator] = index
        local_path = location.get("local_path")
        if isinstance(local_path, str) and local_path and not _lock_local_path_is_safe(local_path):
            problems.append(f"{location_path}.local_path must be absolute and within the portable path length limit")
        if not _lock_uri_is_sanitized(location.get("resolved_uri"), resolved=True):
            problems.append(f"{location_path}.resolved_uri must be a sanitized portable URI")
        _validate_sha256(location.get("sha256"), f"{location_path}.sha256", problems)


def _validate_execution_plan_structure(plan: dict[str, Any], problems: list[str]) -> None:
    _validate_exact_lock_fields(plan, _PLAN_FIELDS, "lock.plan", problems)
    if plan.get("schema") != "fastsim-execution-plan/2":
        problems.append("lock.plan.schema must equal 'fastsim-execution-plan/2'")
    for field in ("name", "backend"):
        if not isinstance(plan.get(field), str) or not plan.get(field):
            problems.append(f"lock.plan.{field} must be a non-empty string")
    backend = plan.get("backend")
    if isinstance(backend, str) and _BACKEND_RE.fullmatch(backend) is None:
        problems.append("lock.plan.backend must be a lowercase provider id")
    for field in ("authoring_sha256", "effective_sha256", "digest"):
        _validate_sha256(plan.get(field), f"lock.plan.{field}", problems)
    for field in ("runtime", "entities", "control", "plugins", "provenance"):
        if not isinstance(plan.get(field), dict):
            problems.append(f"lock.plan.{field} must be a mapping")
    runtime = plan.get("runtime")
    if isinstance(runtime, dict):
        _validate_required_and_allowed_lock_fields(
            runtime,
            required=_RUNTIME_REQUIRED_FIELDS,
            allowed=_RUNTIME_FIELDS,
            path="lock.plan.runtime",
            problems=problems,
        )
        launch_profile = runtime.get("launch_profile")
        if not isinstance(launch_profile, str) or launch_profile not in _LAUNCH_PROFILES:
            problems.append("lock.plan.runtime.launch_profile must be visible, headless, or headless-physics")
        physics_profile = runtime.get("physics_profile", "balanced")
        if not isinstance(physics_profile, str) or physics_profile not in _PHYSICS_PROFILES:
            problems.append("lock.plan.runtime.physics_profile must be accurate or balanced")
        if "physics_substeps" in runtime:
            physics_substeps = runtime["physics_substeps"]
            if type(physics_substeps) is not int or not 1 <= physics_substeps <= _MAX_PHYSICS_SUBSTEPS:
                problems.append(
                    f"lock.plan.runtime.physics_substeps must be an integer in [1, {_MAX_PHYSICS_SUBSTEPS}]"
                )
            if backend not in _PHYSICS_SUBSTEPS_BACKENDS:
                problems.append("lock.plan.runtime.physics_substeps is supported only for backend isaaclab")
        if "render" in runtime:
            render_diagnostics: list[Diagnostic] = []
            _compile_render(runtime["render"], render_diagnostics, {}, "<lock>")
            problems.extend(f"lock.plan.{item.path}: {item.message}" for item in render_diagnostics)
        physics_activation = runtime.get("physics_activation")
        if physics_activation is not None:
            if not isinstance(physics_activation, dict):
                problems.append("lock.plan.runtime.physics_activation must be a mapping")
            else:
                _validate_exact_lock_fields(
                    physics_activation,
                    _PHYSICS_ACTIVATION_FIELDS,
                    "lock.plan.runtime.physics_activation",
                    problems,
                )
                if physics_activation.get("mode") not in _PHYSICS_ACTIVATION_MODES:
                    problems.append("lock.plan.runtime.physics_activation.mode must be full or proximity")
    scenario = plan.get("scenario")
    if not isinstance(scenario, dict):
        problems.append("lock.plan.scenario must be a mapping")

    components = plan.get("components")
    component_index: dict[tuple[str, str, str], dict[str, Any]] = {}
    if not isinstance(components, list):
        problems.append("lock.plan.components must be a list")
    else:
        for index, component in enumerate(components):
            path = f"lock.plan.components.{index}"
            if not isinstance(component, dict):
                problems.append(f"{path} must be a mapping")
                continue
            _validate_plan_component_structure(component, path, problems)
            identity = component.get("identity")
            version = component.get("version")
            variant = component.get("variant")
            if all(isinstance(item, str) for item in (identity, version, variant)):
                key = (str(identity), str(version), str(variant))
                if key in component_index:
                    problems.append(f"{path} duplicates component release {identity}@{version}#{variant}")
                component_index[key] = component

    if isinstance(scenario, dict):
        _validate_scenario_plan_structure(
            scenario,
            plan.get("entities"),
            component_index,
            backend=backend,
            problems=problems,
        )

    provenance = plan.get("provenance")
    if isinstance(provenance, dict):
        _validate_plan_provenance(
            provenance,
            backend=plan.get("backend"),
            runtime=plan.get("runtime"),
            scenario=scenario,
            plugins=plan.get("plugins"),
            component_index=component_index,
            problems=problems,
        )

    plugins = plan.get("plugins")
    if isinstance(plugins, dict):
        capture_owners: list[str] = []
        for name, plugin in sorted(plugins.items(), key=lambda item: str(item[0])):
            path = f"lock.plan.plugins.{name}"
            if not isinstance(name, str) or _IDENTIFIER_RE.fullmatch(name) is None:
                problems.append(f"{path} has an invalid Plugin instance name")
            if not isinstance(plugin, dict):
                problems.append(f"{path} must be a mapping")
                continue
            _validate_plan_plugin_structure(plugin, path, component_index, scenario, problems)
            requirements = plugin.get("requirements")
            recording_sources = requirements.get("recording_sources") if isinstance(requirements, dict) else None
            if isinstance(recording_sources, list) and recording_sources:
                capture_owners.append(str(name))
        if len(capture_owners) > 1:
            problems.append(
                "lock.plan.plugins declares more than one ordered recording capture owner: " + ", ".join(capture_owners)
            )


def _validate_plan_provenance(
    provenance: dict[str, Any],
    *,
    backend: Any,
    runtime: Any,
    scenario: Any,
    plugins: Any,
    component_index: dict[tuple[str, str, str], dict[str, Any]],
    problems: list[str],
) -> None:
    required_kinds = _required_component_provenance_kinds(scenario, plugins, component_index)
    for effective_path, origin in sorted(provenance.items(), key=lambda item: str(item[0])):
        origin_path = f"lock.plan.provenance.{effective_path}"
        if not isinstance(effective_path, str):
            problems.append("lock.plan.provenance keys must be dotted path strings")
            continue
        try:
            path_parts = split_path(effective_path)
        except DottedPathEscapeError:
            problems.append(f"{origin_path} contains an invalid dotted path escape")
            path_parts = ()
        if not isinstance(origin, dict):
            problems.append(f"{origin_path} must be an origin mapping")
            continue

        allowed_kinds = required_kinds.get(effective_path)
        origin_kind = origin.get("kind")
        if allowed_kinds is not None and (not isinstance(origin_kind, str) or origin_kind not in allowed_kinds):
            problems.append(
                f"{origin_path}.kind must preserve the generated component provenance kind "
                f"({', '.join(sorted(allowed_kinds))})"
            )

        if "source" in origin:
            source = origin.get("source")
            if not isinstance(source, str) or not source or not _is_portable_schema_value(source):
                problems.append(f"{origin_path}.source must be a non-empty portable sanitized source string")
            else:
                try:
                    sanitized_source = _sanitize_config_source(source)
                except ConfigCompileError:
                    problems.append(f"{origin_path}.source must be a non-empty portable sanitized source string")
                else:
                    if sanitized_source != source:
                        problems.append(f"{origin_path}.source must not contain credentials, query, or fragment data")

        _validate_provenance_origin_shape(
            origin,
            effective_path=effective_path,
            path_parts=path_parts,
            origin_path=origin_path,
            backend=backend,
            runtime=runtime,
            scenario=scenario,
            plugins=plugins,
            component_index=component_index,
            problems=problems,
        )

        _validate_component_provenance_origin(
            origin,
            effective_path=effective_path,
            path_parts=path_parts,
            origin_path=origin_path,
            scenario=scenario,
            plugins=plugins,
            component_index=component_index,
            problems=problems,
        )
    _validate_referenced_scenario_source_consistency(provenance, scenario, problems)
    for required_path in sorted(set(required_kinds) - set(provenance)):
        problems.append(f"lock.plan.provenance.{required_path} is missing required component provenance")


def _required_component_provenance_kinds(
    scenario: Any,
    plugins: Any,
    component_index: dict[tuple[str, str, str], dict[str, Any]],
) -> dict[str, frozenset[str]]:
    required: dict[str, frozenset[str]] = {}
    if isinstance(scenario, dict):
        scene = scenario.get("scene")
        if isinstance(scene, dict):
            environment = scene.get("environment")
            if isinstance(environment, dict) and environment:
                required["scenario.scene.environment.component"] = frozenset({"component_manifest"})
            for group in _SCENE_FIELDS - {"environment"}:
                group_value = scene.get(group)
                if not isinstance(group_value, dict):
                    continue
                for name, entity in group_value.items():
                    if isinstance(name, str) and isinstance(entity, dict):
                        path = join_path(join_path(join_path("scenario.scene", group), name), "component")
                        required[path] = frozenset({"component_manifest"})

        source = scenario.get("source")
        if isinstance(source, dict) and source.get("kind") == "component":
            key_values = (source.get("identity"), source.get("version"), source.get("variant"))
            component = (
                component_index.get(tuple(str(item) for item in key_values))
                if all(isinstance(item, str) for item in key_values)
                else None
            )
            defaults = component.get("defaults") if isinstance(component, dict) else None
            if isinstance(defaults, dict):
                for path in _portable_leaf_paths(defaults, "scenario"):
                    required[path] = frozenset({"scenario_component_default"})
                for section in ("behavior", "evaluation"):
                    if section not in defaults:
                        required[join_path("scenario", section)] = frozenset({"scenario_component_section_absent"})

    if isinstance(plugins, dict):
        for name, plugin in plugins.items():
            if not isinstance(name, str) or not isinstance(plugin, dict):
                continue
            plugin_path = join_path("plugins", name)
            required[join_path(plugin_path, "component")] = frozenset({"component_manifest"})
            required[join_path(plugin_path, "access")] = frozenset({"explicit_override", "plugin_access_policy"})
            requirements = plugin.get("requirements")
            if isinstance(requirements, dict):
                requirements_path = join_path(plugin_path, "requirements")
                for path in _portable_leaf_paths(requirements, requirements_path):
                    try:
                        parts = split_path(path)
                    except DottedPathEscapeError:  # pragma: no cover - generated paths are canonical
                        continue
                    if len(parts) >= 5 and parts[2:4] == ("requirements", "artifacts"):
                        required[path] = frozenset({"plugin_artifact_selector"})
                    else:
                        required[path] = frozenset({"plugin_manifest_contract"})
                for path in _expected_plugin_config_scope_origins(
                    name,
                    plugin,
                    component_index,
                ):
                    if path.startswith(f"{requirements_path}."):
                        required[path] = frozenset({"plugin_config_scope_selector"})
            configuration = plugin.get("configuration")
            if not isinstance(configuration, dict):
                continue
            preset = configuration.get("preset")
            if isinstance(preset, dict):
                required[join_path(join_path(plugin_path, "configuration"), "preset")] = frozenset(
                    {"plugin_config_preset"}
                )
            components = configuration.get("components")
            config = plugin.get("config")
            if not isinstance(components, dict) or not isinstance(config, dict):
                continue
            for component_path in sorted(components):
                if not isinstance(component_path, str):
                    continue
                configuration_path = join_path(
                    join_path(join_path(plugin_path, "configuration"), "components"),
                    component_path,
                )
                required[configuration_path] = frozenset({"plugin_config_component_manifest"})
                present, locked_component = _locked_config_value(config, component_path)
                if not present or not isinstance(locked_component, dict):
                    continue
                config_path = _append_config_path(join_path(plugin_path, "config"), component_path)
                for field in _CONFIG_COMPONENT_LOCK_FIELDS - {"config"}:
                    required[join_path(config_path, field)] = frozenset({"plugin_config_component_manifest"})
                component_config = locked_component.get("config")
                for leaf in _portable_leaf_paths(component_config, join_path(config_path, "config")):
                    required[leaf] = frozenset(
                        {
                            "authoring",
                            "api_override",
                            "plugin_config_component_default",
                            "plugin_config_preset_default",
                            "plugin_config_preset_parameter",
                        }
                    )
    return required


def _portable_leaf_paths(value: Any, path: str) -> tuple[str, ...]:
    leaves: list[str] = []
    stack: list[tuple[Any, str]] = [(value, path)]
    while stack:
        current, current_path = stack.pop()
        if isinstance(current, dict):
            if not current:
                leaves.append(current_path)
            else:
                for key, item in reversed(tuple(current.items())):
                    stack.append((item, join_path(current_path, key)))
        elif isinstance(current, list):
            if not current:
                leaves.append(current_path)
            else:
                for index in range(len(current) - 1, -1, -1):
                    stack.append((current[index], join_path(current_path, index)))
        else:
            leaves.append(current_path)
    return tuple(leaves)


_BASE_COMPONENT_ORIGIN_FIELDS = frozenset({"component", "kind", "manifest_sha256", "variant", "version"})
_AUTHORED_COMPONENT_ORIGIN_FIELDS = _BASE_COMPONENT_ORIGIN_FIELDS | frozenset({"authoring_path", "requested", "source"})
_PLUGIN_POLICY_FIELDS = frozenset(
    {
        "component",
        "kind",
        "listed",
        "manifest_sha256",
        "policy_digest",
        "policy_mode",
        "policy_source",
        "selector_digest",
    }
)
_EXPLICIT_OVERRIDE_FIELDS = frozenset({"authoring_path", "kind", "override_index", "override_path", "source"})
_PLUGIN_ARTIFACT_RECORD_FIELDS = frozenset(
    {"cache_hit", "format", "local_path", "requested_uri", "resolved_uri", "sha256"}
)
_KNOWN_PROVENANCE_KINDS = frozenset(
    {
        "api_override",
        "authoring",
        "component_default",
        "component_manifest",
        "derived",
        "explicit_override",
        "generated",
        "plugin_access_policy",
        "plugin_artifact_selector",
        "plugin_config_component_default",
        "plugin_config_component_manifest",
        "plugin_config_preset",
        "plugin_config_preset_default",
        "plugin_config_preset_parameter",
        "plugin_config_scope_selector",
        "plugin_manifest_contract",
        "scenario_component_default",
        "scenario_component_section_absent",
        "scenario_section_absent",
    }
)


def _validate_provenance_origin_shape(
    origin: dict[str, Any],
    *,
    effective_path: str,
    path_parts: tuple[str, ...],
    origin_path: str,
    backend: Any,
    runtime: Any,
    scenario: Any,
    plugins: Any,
    component_index: dict[tuple[str, str, str], dict[str, Any]],
    problems: list[str],
) -> None:
    kind_value = origin.get("kind")
    if not isinstance(kind_value, str) or kind_value not in _KNOWN_PROVENANCE_KINDS:
        problems.append(f"{origin_path}.kind must be a known provenance origin kind")
        return
    kind = kind_value

    if "requested" in origin and not (
        kind == "component_manifest"
        and (_is_entity_component_origin_path(path_parts) or _is_plugin_component_origin_path(path_parts))
    ):
        problems.append(f"{origin_path}.requested is allowed only on an entity or Plugin component origin")

    if kind == "generated":
        _validate_origin_fields(origin, {"kind"}, {"kind"}, origin_path, problems)
        return
    if kind == "authoring":
        _validate_origin_fields(
            origin,
            {"kind", "source"},
            {"authoring_path", "kind", "source"},
            origin_path,
            problems,
        )
        if "authoring_path" in origin and origin.get("authoring_path") != effective_path:
            problems.append(f"{origin_path}.authoring_path must equal its effective provenance path")
        return
    if kind == "api_override":
        _validate_origin_fields(origin, {"kind", "source", "value"}, {"kind", "source", "value"}, origin_path, problems)
        backend_override = (
            effective_path == "backend"
            and origin.get("source") == "backend_override"
            and origin.get("value") == backend
        )
        launch_profile_override = (
            effective_path == "runtime.launch_profile"
            and origin.get("source") == "launch_profile_override"
            and isinstance(runtime, dict)
            and origin.get("value") == runtime.get("launch_profile")
        )
        model_override = False
        if (len(path_parts) == 6 and path_parts[0] == "plugins"
                and path_parts[2:5] == ("config", "transport", "config")
                and path_parts[5] in {"endpoint", "token_env"} and origin.get("source") == "model_services"):
            plugin = plugins.get(path_parts[1]) if isinstance(plugins, dict) else None
            component = plugin.get("component", {}) if isinstance(plugin, dict) else {}
            config = plugin.get("config", {}) if isinstance(plugin, dict) else {}
            transport = config.get("transport", {}) if isinstance(config, dict) else {}
            bound = transport.get("config", {}) if isinstance(transport, dict) else {}
            model_override = (
                isinstance(component, dict) and component.get("identity") in {
                    "plugin://fastsim/model", "plugin://fastsim/model-paused",
                }
                and isinstance(transport, dict) and transport.get("identity") == "model-transport://fastsim/sdk-websocket"
                and isinstance(bound, dict) and origin.get("value") == bound.get(path_parts[5])
            )
            if model_override:
                try:
                    normalized = normalize_model_services({"model": {
                        key: value for key, value in bound.items() if key in {"endpoint", "token_env"}
                    }})
                    model_override = normalized["model"].get(path_parts[5]) == origin.get("value")
                except ValueError:
                    model_override = False
        if not backend_override and not launch_profile_override and not model_override:
            problems.append(f"{origin_path} must describe its locked API override")
        return
    if kind == "explicit_override":
        policy_override = _is_plugin_access_origin_path(path_parts)
        required = set(_EXPLICIT_OVERRIDE_FIELDS)
        allowed = set(_EXPLICIT_OVERRIDE_FIELDS)
        if policy_override:
            required.update(_PLUGIN_POLICY_FIELDS - {"kind"})
            allowed.update(_PLUGIN_POLICY_FIELDS - {"kind"})
        _validate_origin_fields(origin, required, allowed, origin_path, problems)
        _validate_explicit_override_origin(origin, effective_path, origin_path, problems)
        if policy_override:
            _validate_plugin_access_policy_facts(
                origin,
                path_parts=path_parts,
                origin_path=origin_path,
                plugins=plugins,
                component_index=component_index,
                problems=problems,
            )
        return
    if kind == "derived":
        _validate_derived_origin(
            origin,
            effective_path=effective_path,
            path_parts=path_parts,
            origin_path=origin_path,
            plugins=plugins,
            problems=problems,
        )
        return
    if kind == "scenario_section_absent":
        _validate_origin_fields(
            origin,
            {"authoring_path", "kind", "source"},
            {"authoring_path", "kind", "source"},
            origin_path,
            problems,
        )
        section = path_parts[1] if len(path_parts) == 2 and path_parts[0] == "scenario" else None
        scenario_source = scenario.get("source") if isinstance(scenario, dict) else None
        if (
            section not in {"behavior", "evaluation"}
            or not isinstance(scenario, dict)
            or not isinstance(scenario_source, dict)
            or scenario_source.get("kind") != "inline"
            or scenario.get(section) is not None
            or origin.get("authoring_path") != "scenario"
        ):
            problems.append(f"{origin_path} must identify an omitted inline Scenario section")
        return
    if kind == "component_manifest":
        _validate_component_manifest_origin(
            origin,
            path_parts=path_parts,
            origin_path=origin_path,
            scenario=scenario,
            plugins=plugins,
            problems=problems,
        )
        return
    if kind == "component_default":
        expected_fields = {"component", "kind", "manifest_sha256", "version"}
        _validate_origin_fields(origin, expected_fields, expected_fields, origin_path, problems)
        return
    if kind in {
        "plugin_config_component_default",
        "plugin_config_component_manifest",
        "plugin_config_preset",
        "plugin_config_preset_default",
    }:
        expected_fields = {"component", "kind", "manifest_sha256", "variant", "version"}
        _validate_origin_fields(origin, expected_fields, expected_fields, origin_path, problems)
        return
    if kind == "plugin_config_preset_parameter":
        expected_fields = {
            "authoring_path",
            "component",
            "kind",
            "manifest_sha256",
            "parameter",
            "target",
            "variant",
            "version",
        }
        _validate_origin_fields(origin, expected_fields, expected_fields, origin_path, problems)
        parameter = origin.get("parameter")
        target = origin.get("target")
        if not isinstance(parameter, str) or _IDENTIFIER_RE.fullmatch(parameter) is None:
            problems.append(f"{origin_path}.parameter must be a valid identifier")
        expected_authoring_path = (
            join_path(join_path(join_path(join_path("plugins", path_parts[1]), "config"), "params"), parameter)
            if len(path_parts) >= 3 and path_parts[:1] == ("plugins",) and isinstance(parameter, str)
            else None
        )
        if origin.get("authoring_path") != expected_authoring_path:
            problems.append(f"{origin_path}.authoring_path must identify the authored preset parameter")
        target_parts = tuple(target.split(".")) if isinstance(target, str) and target else ()
        if len(path_parts) < 4 or path_parts[0] != "plugins" or path_parts[2] != "config":
            problems.append(f"{origin_path} must be attached below one Plugin config")
        elif not target_parts or path_parts[3 : 3 + len(target_parts)] != target_parts:
            problems.append(f"{origin_path}.target must be an ancestor of its effective config path")
        return
    if kind in {"scenario_component_default", "scenario_component_section_absent"}:
        expected_fields = {"component", "defaults_path", "kind", "manifest_sha256", "source", "version"}
        _validate_origin_fields(origin, expected_fields, expected_fields, origin_path, problems)
        _validate_scenario_component_origin(
            origin,
            kind=kind,
            path_parts=path_parts,
            origin_path=origin_path,
            scenario=scenario,
            problems=problems,
        )
        return
    if kind == "plugin_manifest_contract":
        expected_fields = {"component", "kind", "manifest_sha256", "variant", "version"}
        _validate_origin_fields(origin, expected_fields, expected_fields, origin_path, problems)
        if not _is_plugin_manifest_contract_path(path_parts):
            problems.append(f"{origin_path} is not attached to a Plugin manifest-contract field")
        return
    if kind == "plugin_access_policy":
        _validate_origin_fields(origin, set(_PLUGIN_POLICY_FIELDS), set(_PLUGIN_POLICY_FIELDS), origin_path, problems)
        _validate_plugin_access_policy_facts(
            origin,
            path_parts=path_parts,
            origin_path=origin_path,
            plugins=plugins,
            component_index=component_index,
            problems=problems,
        )
        return
    if kind == "plugin_artifact_selector":
        _validate_plugin_artifact_origin(
            origin,
            path_parts=path_parts,
            origin_path=origin_path,
            plugins=plugins,
            component_index=component_index,
            problems=problems,
        )
        return
    if kind == "plugin_config_scope_selector":
        _validate_plugin_config_scope_origin(
            origin,
            effective_path=effective_path,
            path_parts=path_parts,
            origin_path=origin_path,
            plugins=plugins,
            component_index=component_index,
            problems=problems,
        )


def _validate_origin_fields(
    origin: dict[str, Any],
    required: set[str],
    allowed: set[str],
    origin_path: str,
    problems: list[str],
) -> None:
    for field in sorted(required - set(origin), key=str):
        problems.append(f"{origin_path} is missing required origin field {field!r}")
    for field in sorted(set(origin) - allowed, key=str):
        problems.append(f"{origin_path} contains unexpected origin field {field!r}")


def _validate_explicit_override_origin(
    origin: dict[str, Any],
    effective_path: str,
    origin_path: str,
    problems: list[str],
) -> None:
    if origin.get("authoring_path") != effective_path:
        problems.append(f"{origin_path}.authoring_path must equal its effective provenance path")
    override_index = origin.get("override_index")
    if isinstance(override_index, bool) or not isinstance(override_index, int) or override_index < 0:
        problems.append(f"{origin_path}.override_index must be a non-negative integer")
    override_path = origin.get("override_path")
    if not isinstance(override_path, str) or not override_path:
        problems.append(f"{origin_path}.override_path must be a non-empty canonical dotted path")
        return
    try:
        override_parts = split_path(override_path)
        effective_parts = split_path(effective_path)
    except DottedPathEscapeError:
        problems.append(f"{origin_path}.override_path must be a non-empty canonical dotted path")
        return
    if effective_parts[: len(override_parts)] != override_parts:
        problems.append(f"{origin_path}.override_path must be an ancestor of its effective provenance path")


def _validate_derived_origin(
    origin: dict[str, Any],
    *,
    effective_path: str,
    path_parts: tuple[str, ...],
    origin_path: str,
    plugins: Any,
    problems: list[str],
) -> None:
    if effective_path == "control.default_robot":
        expected_fields = {"kind", "source"}
        _validate_origin_fields(origin, expected_fields, expected_fields, origin_path, problems)
        if origin.get("source") != "single_robot":
            problems.append(f"{origin_path}.source must equal 'single_robot'")
        return
    if effective_path == "control.precedence":
        expected_fields = {"kind", "source"}
        _validate_origin_fields(origin, expected_fields, expected_fields, origin_path, problems)
        if origin.get("source") != "control_access_set":
            problems.append(f"{origin_path}.source must equal 'control_access_set'")
        return
    if len(path_parts) == 4 and path_parts[0] == "plugins" and path_parts[2] == "bindings":
        expected_fields = {"component", "kind", "source", "value"}
        _validate_origin_fields(origin, expected_fields, expected_fields, origin_path, problems)
        plugin = plugins.get(path_parts[1]) if isinstance(plugins, dict) else None
        bindings = plugin.get("bindings") if isinstance(plugin, dict) else None
        expected_value = bindings.get(path_parts[3]) if isinstance(bindings, dict) else None
        if origin.get("source") != _PLUGIN_INFERRED_BINDING_SOURCE or origin.get("value") != expected_value:
            problems.append(f"{origin_path} must describe the locked inferred Plugin binding")
        return
    problems.append(f"{origin_path} is not attached to a known derived field")


def _validate_component_manifest_origin(
    origin: dict[str, Any],
    *,
    path_parts: tuple[str, ...],
    origin_path: str,
    scenario: Any,
    plugins: Any,
    problems: list[str],
) -> None:
    expected = (
        _plugin_provenance_component_metadata(path_parts, plugins)
        if _is_plugin_component_origin_path(path_parts)
        else _entity_provenance_component_metadata(path_parts, scenario)
        if _is_entity_component_origin_path(path_parts)
        else None
    )
    registered = (
        isinstance(expected, dict)
        and isinstance(expected.get("component"), str)
        and not str(expected["component"]).startswith("inline://")
    )
    fields = set(_AUTHORED_COMPONENT_ORIGIN_FIELDS if registered else _BASE_COMPONENT_ORIGIN_FIELDS)
    _validate_origin_fields(origin, fields, fields, origin_path, problems)
    if not registered:
        return
    requested = origin.get("requested")
    component_identity = origin.get("component")
    try:
        requested_reference = ComponentReference.parse(requested) if isinstance(requested, str) else None
        component_reference = (
            ComponentReference.parse(component_identity) if isinstance(component_identity, str) else None
        )
    except (TypeError, ValueError):
        requested_reference = None
        component_reference = None
    if requested_reference is None:
        problems.append(f"{origin_path}.requested must be a valid component selector")
    if component_reference is None or component_reference.constraint is not None:
        problems.append(f"{origin_path}.component must be a canonical unversioned component identity")
    elif requested_reference is not None and requested_reference.scheme != component_reference.scheme:
        problems.append(f"{origin_path}.requested scheme must match origin.component")
    expected_authoring_path = ""
    for part in path_parts[:-1]:
        expected_authoring_path = join_path(expected_authoring_path, part)
    expected_authoring_path = join_path(expected_authoring_path, "use")
    if origin.get("authoring_path") != expected_authoring_path:
        problems.append(f"{origin_path}.authoring_path must identify the authored component use selector")


def _validate_scenario_component_origin(
    origin: dict[str, Any],
    *,
    kind: str,
    path_parts: tuple[str, ...],
    origin_path: str,
    scenario: Any,
    problems: list[str],
) -> None:
    expected_defaults_path = "defaults"
    for part in path_parts[1:]:
        expected_defaults_path = join_path(expected_defaults_path, part)
    if origin.get("defaults_path") != expected_defaults_path:
        problems.append(f"{origin_path}.defaults_path must equal the canonical Scenario defaults path")
    source = scenario.get("source") if isinstance(scenario, dict) else None
    if not isinstance(source, dict) or source.get("kind") != "component":
        problems.append(f"{origin_path} requires a component-selected Scenario")
    if kind == "scenario_component_section_absent":
        section = path_parts[1] if len(path_parts) == 2 and path_parts[0] == "scenario" else None
        if (
            section not in {"behavior", "evaluation"}
            or not isinstance(scenario, dict)
            or scenario.get(section) is not None
        ):
            problems.append(f"{origin_path} must identify an omitted referenced Scenario section")


def _validate_referenced_scenario_source_consistency(
    provenance: dict[str, Any],
    scenario: Any,
    problems: list[str],
) -> None:
    source = scenario.get("source") if isinstance(scenario, dict) else None
    if not isinstance(source, dict) or source.get("kind") != "component":
        return
    scenario_sources = {
        origin.get("source")
        for origin in provenance.values()
        if isinstance(origin, dict)
        and isinstance(origin.get("kind"), str)
        and origin["kind"] in {"scenario_component_default", "scenario_component_section_absent"}
        and isinstance(origin.get("source"), str)
    }
    entity_sources = {
        origin.get("source")
        for path, origin in provenance.items()
        if isinstance(path, str)
        and isinstance(origin, dict)
        and origin.get("kind") == "component_manifest"
        and path.startswith("scenario.scene.")
        and isinstance(origin.get("source"), str)
    }
    if len(scenario_sources) != 1 or (entity_sources and entity_sources != scenario_sources):
        problems.append("lock.plan.provenance must retain one canonical referenced Scenario source")


def _validate_plugin_access_policy_facts(
    origin: dict[str, Any],
    *,
    path_parts: tuple[str, ...],
    origin_path: str,
    plugins: Any,
    component_index: dict[tuple[str, str, str], dict[str, Any]],
    problems: list[str],
) -> None:
    if not _is_plugin_access_origin_path(path_parts):
        problems.append(f"{origin_path} is not attached to a Plugin access policy root")
        return
    plugin_name = path_parts[1]
    plugin = plugins.get(plugin_name) if isinstance(plugins, dict) else None
    if not isinstance(plugin, dict):
        return
    mode = origin.get("policy_mode")
    if not isinstance(mode, str) or mode not in {"exact_identity_allowlist", "manifest_only_development"}:
        problems.append(f"{origin_path}.policy_mode must identify a supported access policy mode")
    listed = origin.get("listed")
    if mode == "manifest_only_development":
        if listed is not None:
            problems.append(f"{origin_path}.listed must be null for manifest-only development policy")
    elif not isinstance(listed, bool):
        problems.append(f"{origin_path}.listed must be boolean for an exact-identity allowlist")
    policy_source = origin.get("policy_source")
    if not isinstance(policy_source, str) or not policy_source:
        problems.append(f"{origin_path}.policy_source must be a non-empty string")
    else:
        try:
            canonical_policy_source = _sanitize_config_source(policy_source)
        except ConfigCompileError:
            problems.append(f"{origin_path}.policy_source must be a sanitized portable source string")
        else:
            if canonical_policy_source != policy_source:
                problems.append(f"{origin_path}.policy_source must not contain credentials, query, or fragment data")
    for field in ("policy_digest", "selector_digest"):
        _validate_sha256(origin.get(field), f"{origin_path}.{field}", problems)

    component = _locked_plugin_component(plugin, component_index)
    selectors = _normalized_locked_plugin_access_selectors(component)
    if selectors is None:
        problems.append(f"{origin_path}.selector_digest cannot be derived from locked Plugin semantics")
    elif origin.get("selector_digest") != content_digest(selectors):
        problems.append(f"{origin_path}.selector_digest does not match locked Plugin access selectors")
    if mode == "manifest_only_development":
        requirements = plugin.get("requirements")
        if isinstance(requirements, dict):
            ceiling = {
                "services": requirements.get("services"),
                "control": requirements.get("control_groups"),
                "observe": requirements.get("observation_channels"),
            }
            if _is_portable_schema_value(ceiling) and origin.get("policy_digest") != content_digest(ceiling):
                problems.append(f"{origin_path}.policy_digest does not match locked manifest-only access policy")


def _validate_plugin_artifact_origin(
    origin: dict[str, Any],
    *,
    path_parts: tuple[str, ...],
    origin_path: str,
    plugins: Any,
    component_index: dict[tuple[str, str, str], dict[str, Any]],
    problems: list[str],
) -> None:
    if len(path_parts) != 6 or path_parts[0] != "plugins" or path_parts[2:4] != ("requirements", "artifacts"):
        problems.append(f"{origin_path} is not attached to a Plugin artifact field")
        return
    plugin_name, artifact_id, field = path_parts[1], path_parts[4], path_parts[5]
    plugin = plugins.get(plugin_name) if isinstance(plugins, dict) else None
    component = _locked_plugin_component(plugin, component_index) if isinstance(plugin, dict) else None
    selectors = _normalized_locked_plugin_artifact_selectors(component)
    selector = selectors.get(artifact_id) if isinstance(selectors, dict) else None
    if not isinstance(plugin, dict) or not isinstance(selector, dict) or field not in _PLUGIN_ARTIFACT_RECORD_FIELDS:
        problems.append(f"{origin_path} does not match a locked Plugin artifact selector")
        return
    plugin_path = join_path("plugins", plugin_name)
    component_metadata = plugin.get("component")
    if not isinstance(component_metadata, dict):
        component_metadata = {}
    expected = {
        "artifact": artifact_id,
        "component": component_metadata.get("identity"),
        "field": field,
        "format": selector["format"],
        "format_selector": f"semantics.plugin.artifacts.{artifact_id}.format",
        "kind": "plugin_artifact_selector",
        "manifest_sha256": component_metadata.get("manifest_sha256"),
        "uri_config_path": f"{plugin_path}.config.{selector['uri']}",
        "uri_selector": f"semantics.plugin.artifacts.{artifact_id}.uri",
        "version": component_metadata.get("version"),
    }
    if isinstance(selector.get("sha256"), str):
        expected.update(
            {
                "sha256_config_path": f"{plugin_path}.config.{selector['sha256']}",
                "sha256_selector": f"semantics.plugin.artifacts.{artifact_id}.sha256",
            }
        )
    _validate_origin_fields(origin, set(expected), set(expected), origin_path, problems)
    for key, value in expected.items():
        if origin.get(key) != value:
            problems.append(f"{origin_path}.{key} does not match the locked Plugin artifact selector")

    requirements = plugin.get("requirements")
    artifacts = requirements.get("artifacts") if isinstance(requirements, dict) else None
    artifact = artifacts.get(artifact_id) if isinstance(artifacts, dict) else None
    config = plugin.get("config")
    uri_present, uri_value = _locked_config_value(config, selector["uri"])
    if not isinstance(artifact, dict) or artifact.get("format") != selector["format"]:
        problems.append(f"{origin_path}.format does not join the locked Plugin artifact record")
    elif not uri_present or uri_value != artifact.get("requested_uri"):
        problems.append(f"{origin_path}.uri_config_path does not join the locked Plugin artifact URI")
    sha_selector = selector.get("sha256")
    if isinstance(artifact, dict) and isinstance(sha_selector, str):
        sha_present, sha_value = _locked_config_value(config, sha_selector)
        if sha_present and sha_value != artifact.get("sha256"):
            problems.append(f"{origin_path}.sha256_config_path does not join the locked Plugin artifact digest")


def _validate_plugin_config_scope_origin(
    origin: dict[str, Any],
    *,
    effective_path: str,
    path_parts: tuple[str, ...],
    origin_path: str,
    plugins: Any,
    component_index: dict[tuple[str, str, str], dict[str, Any]],
    problems: list[str],
) -> None:
    if len(path_parts) < 4 or path_parts[0] != "plugins":
        problems.append(f"{origin_path} is not attached to a Plugin config-derived scope")
        return
    plugin = plugins.get(path_parts[1]) if isinstance(plugins, dict) else None
    if not isinstance(plugin, dict):
        problems.append(f"{origin_path} is not attached to a locked Plugin")
        return
    expected = _expected_plugin_config_scope_origins(path_parts[1], plugin, component_index).get(effective_path)
    if expected is None:
        problems.append(f"{origin_path} does not match a locked Plugin config scope selector")
        return
    _validate_origin_fields(origin, set(expected), set(expected), origin_path, problems)
    for key, value in expected.items():
        if origin.get(key) != value:
            problems.append(f"{origin_path}.{key} does not match the locked Plugin config scope selector")


def _expected_plugin_config_scope_origins(
    plugin_name: str,
    plugin: dict[str, Any],
    component_index: dict[tuple[str, str, str], dict[str, Any]],
) -> dict[str, dict[str, Any]]:
    component = _locked_plugin_component(plugin, component_index)
    selectors = _normalized_locked_plugin_access_selectors(component)
    config = plugin.get("config")
    if component is None or selectors is None or not isinstance(config, dict):
        return {}
    component_metadata = plugin.get("component")
    if not isinstance(component_metadata, dict):
        return {}
    plugin_path = join_path("plugins", plugin_name)
    raw_origins: list[dict[str, Any]] = []
    for selector_index, selector in enumerate(selectors["observe"]):
        for value, relative_path in _select_locked_config_values(config, selector).values():
            if isinstance(value, str):
                raw_origins.append(
                    {
                        "config_path": f"{plugin_path}.config.{relative_path}",
                        "kind": "observe",
                        "selector": selector,
                        "selector_index": selector_index,
                        "value": value,
                    }
                )
    for selector_index, selector in enumerate(selectors["control"]):
        binding_values = _select_locked_config_values(config, selector["binding"])
        group_values = _select_locked_config_values(config, selector["group"])
        for key in sorted(set(binding_values) & set(group_values)):
            binding, binding_path = binding_values[key]
            group, group_path = group_values[key]
            if isinstance(binding, str) and isinstance(group, str):
                raw_origins.append(
                    {
                        "binding": binding,
                        "binding_config_path": f"{plugin_path}.config.{binding_path}",
                        "binding_selector": selector["binding"],
                        "group": group,
                        "group_config_path": f"{plugin_path}.config.{group_path}",
                        "group_selector": selector["group"],
                        "kind": "control",
                        "selector_index": selector_index,
                    }
                )
    ordered = sorted(
        raw_origins,
        key=lambda item: (
            str(item.get("kind")),
            str(item.get("binding", "")),
            str(item.get("group", item.get("value", ""))),
            str(item.get("config_path", item.get("group_config_path", ""))),
        ),
    )
    result: dict[str, dict[str, Any]] = {}
    requirements = plugin.get("requirements")
    access = plugin.get("access")
    for derived in ordered:
        details = {key: value for key, value in derived.items() if key not in {"kind", "value"}}
        expected = {
            "component": component_metadata.get("identity"),
            "kind": "plugin_config_scope_selector",
            "manifest_sha256": component_metadata.get("manifest_sha256"),
            "version": component_metadata.get("version"),
            **details,
        }
        if derived["kind"] == "observe":
            value = derived.get("value")
            for block, values in (
                (
                    "requirements.observation_channels",
                    requirements.get("observation_channels", []) if isinstance(requirements, dict) else [],
                ),
                ("access.observe", access.get("observe", []) if isinstance(access, dict) else []),
            ):
                if isinstance(values, list) and value in values:
                    result[f"{plugin_path}.{block}.{values.index(value)}"] = copy.deepcopy(expected)
        else:
            role = derived.get("binding")
            group = derived.get("group")
            requirement_control = requirements.get("control_groups") if isinstance(requirements, dict) else None
            access_control = access.get("control") if isinstance(access, dict) else None
            for block, groups in (
                (
                    "requirements.control_groups",
                    requirement_control.get(role, []) if isinstance(requirement_control, dict) else [],
                ),
                (
                    "access.control",
                    access_control.get(role, []) if isinstance(access_control, dict) else [],
                ),
            ):
                if isinstance(role, str) and isinstance(groups, list) and group in groups:
                    role_path = join_path(f"{plugin_path}.{block}", role)
                    result[join_path(role_path, groups.index(group))] = copy.deepcopy(expected)
    return result


def _locked_plugin_component(
    plugin: Any,
    component_index: dict[tuple[str, str, str], dict[str, Any]],
) -> dict[str, Any] | None:
    metadata = plugin.get("component") if isinstance(plugin, dict) else None
    if not isinstance(metadata, dict):
        return None
    values = (metadata.get("identity"), metadata.get("version"), metadata.get("variant"))
    if not all(isinstance(value, str) for value in values):
        return None
    return component_index.get(tuple(str(value) for value in values))


def _normalized_locked_plugin_access_selectors(component: Any) -> dict[str, Any] | None:
    semantics = component.get("semantics") if isinstance(component, dict) else None
    plugin_semantics = semantics.get("plugin") if isinstance(semantics, dict) else None
    if not isinstance(plugin_semantics, dict):
        return None
    access = plugin_semantics.get("access")
    if access is None:
        return {"control": [], "observe": []}
    if not isinstance(access, dict):
        return None
    selectors = access.get("selectors")
    if selectors is None:
        return {"control": [], "observe": []}
    if not isinstance(selectors, dict):
        return None
    observe = selectors.get("observe", [])
    control = selectors.get("control", [])
    if not isinstance(observe, list) or any(not isinstance(item, str) for item in observe):
        return None
    normalized_control: list[dict[str, str]] = []
    if not isinstance(control, list):
        return None
    for item in control:
        if (
            not isinstance(item, dict)
            or set(item) != {"binding", "group"}
            or not isinstance(item.get("binding"), str)
            or not isinstance(item.get("group"), str)
        ):
            return None
        normalized_control.append({"binding": item["binding"], "group": item["group"]})
    return {
        "control": sorted(normalized_control, key=lambda item: (item["binding"], item["group"])),
        "observe": sorted(observe),
    }


def _normalized_locked_plugin_artifact_selectors(component: Any) -> dict[str, dict[str, Any]] | None:
    semantics = component.get("semantics") if isinstance(component, dict) else None
    plugin_semantics = semantics.get("plugin") if isinstance(semantics, dict) else None
    if not isinstance(plugin_semantics, dict):
        return None
    artifacts = plugin_semantics.get("artifacts", {})
    if not isinstance(artifacts, dict):
        return None
    result: dict[str, dict[str, Any]] = {}
    for artifact_id, selector in sorted(artifacts.items(), key=lambda item: str(item[0])):
        if not isinstance(artifact_id, str) or not isinstance(selector, dict):
            return None
        uri = selector.get("uri")
        artifact_format = selector.get("format")
        required = selector.get("required", True)
        sha256 = selector.get("sha256")
        if not isinstance(uri, str) or not isinstance(artifact_format, str) or not isinstance(required, bool):
            return None
        if sha256 is not None and not isinstance(sha256, str):
            return None
        result[artifact_id] = {"format": artifact_format, "required": required, "uri": uri}
        if isinstance(sha256, str):
            result[artifact_id]["sha256"] = sha256
    return result


def _normalized_locked_plugin_scenario_inputs(component: Any) -> dict[str, str] | None:
    semantics = component.get("semantics") if isinstance(component, dict) else None
    plugin_semantics = semantics.get("plugin") if isinstance(semantics, dict) else None
    if not isinstance(plugin_semantics, dict):
        return None
    diagnostics: list[Diagnostic] = []
    result = compile_plugin_scenario_inputs(
        plugin_semantics.get("scenario_inputs"),
        present="scenario_inputs" in plugin_semantics,
        path="semantics.plugin.scenario_inputs",
        diagnostics=diagnostics,
    )
    return None if diagnostics else result


def _normalized_locked_plugin_recording_sources(
    component: Any,
    config: Any,
) -> tuple[bool, list[str]] | None:
    semantics = component.get("semantics") if isinstance(component, dict) else None
    plugin_semantics = semantics.get("plugin") if isinstance(semantics, dict) else None
    if not isinstance(plugin_semantics, dict):
        return None
    if "recording_sources" not in plugin_semantics:
        return False, []
    raw = plugin_semantics.get("recording_sources")
    normalized_sources = _normalized_locked_conditioned_services(
        raw,
        config,
        allowed=PLUGIN_RECORDING_SOURCE_SERVICE_KEYS,
    )
    if normalized_sources is None or not normalized_sources[0] or plugin_semantics.get("role") != "data_consumer":
        return None
    services = plugin_semantics.get("services")
    if not isinstance(services, dict):
        return None
    required = services.get("required")
    optional = services.get("optional")
    normalized_required = _normalized_locked_conditioned_services(
        required,
        config,
        allowed=PLUGIN_PUBLIC_SERVICE_KEYS,
    )
    normalized_optional = _normalized_locked_conditioned_services(
        optional,
        config,
        allowed=PLUGIN_PUBLIC_SERVICE_KEYS,
    )
    if normalized_required is None or normalized_optional is None:
        return None
    declared_source_keys, selected_sources = normalized_sources
    declared_service_keys = normalized_required[0] | normalized_optional[0]
    if not declared_source_keys <= declared_service_keys:
        return None
    return True, sorted(selected_sources)


def _normalized_locked_conditioned_services(
    declarations: Any,
    config: Any,
    *,
    allowed: frozenset[str],
    conditioned: bool = True,
) -> tuple[set[str], list[str]] | None:
    if not isinstance(declarations, list) or not isinstance(config, dict):
        return None
    declared: set[str] = set()
    selected: list[str] = []
    for declaration in declarations:
        if type(declaration) is str:
            service = declaration
            enabled = True
        elif conditioned and isinstance(declaration, dict) and set(declaration) == {"service", "when"}:
            service = declaration.get("service")
            when = declaration.get("when")
            enabled = _normalized_locked_condition_enabled(when, config)
            if type(service) is not str or enabled is None:
                return None
        else:
            return None
        if service not in allowed or service in declared:
            return None
        declared.add(service)
        if enabled:
            selected.append(service)
    return declared, selected


def _normalized_locked_condition_enabled(condition: Any, config: dict[str, Any]) -> bool | None:
    if not isinstance(condition, dict):
        return None
    if set(condition) == {"any"}:
        branches = condition.get("any")
        if not isinstance(branches, list) or not 1 <= len(branches) <= 16:
            return None
        values = [_normalized_locked_condition_enabled(branch, config) for branch in branches]
        if any(value is None for value in values):
            return None
        return any(values)
    if set(condition) != {"path", "equals"}:
        return None
    path = condition.get("path")
    equals = condition.get("equals")
    if (
        type(path) is not str
        or not 0 < len(path) <= 512
        or len(path.split(".")) > 32
        or any(_IDENTIFIER_RE.fullmatch(part) is None for part in path.split("."))
        or type(equals) not in {bool, int, float, str}
        or (type(equals) is float and not math.isfinite(equals))
    ):
        return None
    value: Any = config
    for segment in path.split("."):
        if not isinstance(value, dict) or segment not in value:
            return None
        value = value[segment]
    return type(value) is type(equals) and value == equals


def _select_locked_config_values(config: dict[str, Any], selector: str) -> dict[tuple[str, ...], tuple[Any, str]]:
    parts = selector.split(".")
    selected: dict[tuple[str, ...], tuple[Any, str]] = {}

    def walk(value: Any, index: int, wildcard_keys: tuple[str, ...], concrete: tuple[str, ...]) -> None:
        if index == len(parts):
            selected[wildcard_keys] = (value, ".".join(concrete))
            return
        segment = parts[index]
        if segment == "*":
            if not isinstance(value, dict):
                return
            for key, child in sorted(value.items(), key=lambda item: str(item[0])):
                if isinstance(key, str) and _IDENTIFIER_RE.fullmatch(key) is not None:
                    walk(child, index + 1, (*wildcard_keys, key), (*concrete, key))
            return
        if isinstance(value, dict) and segment in value:
            walk(value[segment], index + 1, wildcard_keys, (*concrete, segment))

    walk(config, 0, (), ())
    return selected


def _locked_config_value(config: Any, path: str) -> tuple[bool, Any]:
    current = config
    for segment in path.split("."):
        if not isinstance(current, dict) or segment not in current:
            return False, None
        current = current[segment]
    return True, current


def _append_config_path(root: str, dotted_path: str) -> str:
    result = root
    for segment in dotted_path.split("."):
        result = join_path(result, segment)
    return result


def _is_plugin_access_origin_path(path_parts: tuple[str, ...]) -> bool:
    return len(path_parts) == 3 and path_parts[0] == "plugins" and path_parts[2] == "access"


def _is_plugin_manifest_contract_path(path_parts: tuple[str, ...]) -> bool:
    if len(path_parts) < 3 or path_parts[0] != "plugins":
        return False
    if path_parts[2] == "requirements":
        return len(path_parts) < 4 or path_parts[3] != "artifacts"
    return path_parts[2] in {"access", "session"} and not _is_plugin_access_origin_path(path_parts)


_COMPONENT_PROVENANCE_FIELDS = frozenset({"component", "manifest_sha256", "variant", "version"})
_COMPONENT_PROVENANCE_REQUIRED_FIELDS = {
    "component_default": frozenset({"component", "manifest_sha256", "version"}),
    "component_manifest": frozenset({"component", "manifest_sha256", "variant", "version"}),
    "plugin_access_policy": frozenset({"component", "manifest_sha256"}),
    "plugin_artifact_selector": frozenset({"component", "manifest_sha256", "version"}),
    "plugin_config_component_default": frozenset({"component", "manifest_sha256", "variant", "version"}),
    "plugin_config_component_manifest": frozenset({"component", "manifest_sha256", "variant", "version"}),
    "plugin_config_preset": frozenset({"component", "manifest_sha256", "variant", "version"}),
    "plugin_config_preset_default": frozenset({"component", "manifest_sha256", "variant", "version"}),
    "plugin_config_preset_parameter": frozenset({"component", "manifest_sha256", "variant", "version"}),
    "plugin_config_scope_selector": frozenset({"component", "manifest_sha256", "version"}),
    "plugin_manifest_contract": frozenset({"component", "manifest_sha256", "variant", "version"}),
    "scenario_component_default": frozenset({"component", "manifest_sha256", "version"}),
    "scenario_component_section_absent": frozenset({"component", "manifest_sha256", "version"}),
}
_PLUGIN_COMPONENT_PROVENANCE_KINDS = frozenset(
    {
        "plugin_access_policy",
        "plugin_artifact_selector",
        "plugin_config_scope_selector",
        "plugin_manifest_contract",
    }
)
_SCENARIO_COMPONENT_PROVENANCE_KINDS = frozenset({"scenario_component_default", "scenario_component_section_absent"})
_PLUGIN_CONFIG_PRESET_PROVENANCE_KINDS = frozenset(
    {"plugin_config_preset", "plugin_config_preset_default", "plugin_config_preset_parameter"}
)
_PLUGIN_CONFIG_COMPONENT_PROVENANCE_KINDS = frozenset(
    {"plugin_config_component_default", "plugin_config_component_manifest"}
)


def _validate_component_provenance_origin(
    origin: dict[str, Any],
    *,
    effective_path: str,
    path_parts: tuple[str, ...],
    origin_path: str,
    scenario: Any,
    plugins: Any,
    component_index: dict[tuple[str, str, str], dict[str, Any]],
    problems: list[str],
) -> None:
    kind_value = origin.get("kind")
    kind = kind_value if isinstance(kind_value, str) else None
    present_fields = _COMPONENT_PROVENANCE_FIELDS & set(origin)
    required_fields = _COMPONENT_PROVENANCE_REQUIRED_FIELDS.get(kind, frozenset()) if kind is not None else frozenset()
    if kind == "derived" and "component" in present_fields:
        required_fields = frozenset({"component"})
    if kind == "explicit_override" and _is_plugin_access_origin_path(path_parts):
        required_fields = frozenset({"component", "manifest_sha256"})
    if not required_fields:
        if present_fields:
            problems.append(f"{origin_path} contains component metadata for an unsupported provenance kind")
        return
    for field in sorted(required_fields - set(origin)):
        problems.append(f"{origin_path} is missing required component metadata field {field!r}")

    component = origin.get("component")
    if "component" in origin:
        try:
            component_reference = ComponentReference.parse(component) if isinstance(component, str) else None
        except (TypeError, ValueError):
            component_reference = None
        if component_reference is None or component_reference.constraint is not None:
            problems.append(f"{origin_path}.component must be a canonical unversioned component identity")
    if "version" in origin:
        try:
            ComponentVersion.parse(origin["version"] if isinstance(origin["version"], str) else "")
        except (TypeError, ValueError):
            problems.append(f"{origin_path}.version must be a canonical MAJOR.MINOR.PATCH version")
    if "variant" in origin and (not isinstance(origin.get("variant"), str) or not origin.get("variant")):
        problems.append(f"{origin_path}.variant must be a non-empty string")
    if "manifest_sha256" in origin and (
        not isinstance(origin.get("manifest_sha256"), str) or _SHA256_RE.fullmatch(origin["manifest_sha256"]) is None
    ):
        problems.append(f"{origin_path}.manifest_sha256 must be a lowercase 64-character SHA-256 digest")

    expected = _expected_provenance_component_metadata(
        kind,
        path_parts=path_parts,
        scenario=scenario,
        plugins=plugins,
    )
    if expected is None:
        problems.append(f"{origin_path} is not attached to a canonical component-bearing effective path")
        return
    expected_key_values = (expected.get("component"), expected.get("version"), expected.get("variant"))
    if all(isinstance(item, str) for item in expected_key_values):
        resolved = component_index.get(tuple(str(item) for item in expected_key_values))
        if resolved is None or resolved.get("manifest_sha256") != expected.get("manifest_sha256"):
            problems.append(f"{origin_path} cannot join its effective component to lock.plan.components")
    for field in sorted((required_fields | present_fields) & _COMPONENT_PROVENANCE_FIELDS):
        if origin.get(field) != expected.get(field):
            problems.append(
                f"{origin_path}.{field} does not match the canonical component metadata for {effective_path}"
            )


def _expected_provenance_component_metadata(
    kind: Any,
    *,
    path_parts: tuple[str, ...],
    scenario: Any,
    plugins: Any,
) -> dict[str, Any] | None:
    if kind in _SCENARIO_COMPONENT_PROVENANCE_KINDS:
        if not path_parts or path_parts[0] != "scenario" or not isinstance(scenario, dict):
            return None
        source = scenario.get("source")
        if not isinstance(source, dict) or source.get("kind") != "component":
            return None
        return {
            "component": source.get("identity"),
            "manifest_sha256": source.get("manifest_sha256"),
            "variant": source.get("variant"),
            "version": source.get("version"),
        }

    if kind in _PLUGIN_CONFIG_PRESET_PROVENANCE_KINDS:
        return _plugin_configuration_preset_metadata(path_parts, plugins)
    if kind in _PLUGIN_CONFIG_COMPONENT_PROVENANCE_KINDS:
        return _plugin_configuration_component_metadata(path_parts, plugins)

    if kind in _PLUGIN_COMPONENT_PROVENANCE_KINDS or kind == "derived":
        return _plugin_provenance_component_metadata(path_parts, plugins)
    if kind == "explicit_override" and _is_plugin_access_origin_path(path_parts):
        return _plugin_provenance_component_metadata(path_parts, plugins)
    if kind == "component_manifest":
        if _is_plugin_component_origin_path(path_parts):
            return _plugin_provenance_component_metadata(path_parts, plugins)
        if _is_entity_component_origin_path(path_parts):
            return _entity_provenance_component_metadata(path_parts, scenario)
        return None
    if kind == "component_default":
        if path_parts and path_parts[0] == "plugins":
            return _plugin_provenance_component_metadata(path_parts, plugins)
        return _entity_provenance_component_metadata(path_parts, scenario)
    return None


def _plugin_provenance_component_metadata(path_parts: tuple[str, ...], plugins: Any) -> dict[str, Any] | None:
    if len(path_parts) < 2 or path_parts[0] != "plugins" or not isinstance(plugins, dict):
        return None
    plugin = plugins.get(path_parts[1])
    metadata = plugin.get("component") if isinstance(plugin, dict) else None
    return _normalize_provenance_component_metadata(metadata)


def _plugin_configuration_preset_metadata(
    path_parts: tuple[str, ...],
    plugins: Any,
) -> dict[str, Any] | None:
    if len(path_parts) < 2 or path_parts[0] != "plugins" or not isinstance(plugins, dict):
        return None
    plugin = plugins.get(path_parts[1])
    configuration = plugin.get("configuration") if isinstance(plugin, dict) else None
    metadata = configuration.get("preset") if isinstance(configuration, dict) else None
    return _normalize_provenance_component_metadata(metadata)


def _plugin_configuration_component_metadata(
    path_parts: tuple[str, ...],
    plugins: Any,
) -> dict[str, Any] | None:
    if len(path_parts) < 2 or path_parts[0] != "plugins" or not isinstance(plugins, dict):
        return None
    plugin = plugins.get(path_parts[1])
    configuration = plugin.get("configuration") if isinstance(plugin, dict) else None
    components = configuration.get("components") if isinstance(configuration, dict) else None
    if not isinstance(components, dict):
        return None
    component_path: str | None = None
    if len(path_parts) == 5 and path_parts[2:4] == ("configuration", "components"):
        component_path = path_parts[4]
    elif len(path_parts) >= 4 and path_parts[2] == "config":
        relative_parts = path_parts[3:]
        for candidate in components:
            if not isinstance(candidate, str):
                continue
            candidate_parts = tuple(candidate.split("."))
            if relative_parts[: len(candidate_parts)] == candidate_parts:
                component_path = candidate
                break
    metadata = components.get(component_path) if component_path is not None else None
    return _normalize_provenance_component_metadata(metadata)


def _entity_provenance_component_metadata(path_parts: tuple[str, ...], scenario: Any) -> dict[str, Any] | None:
    if len(path_parts) < 3 or path_parts[:2] != ("scenario", "scene") or not isinstance(scenario, dict):
        return None
    scene = scenario.get("scene")
    if not isinstance(scene, dict):
        return None
    if path_parts[2] == "environment":
        entity = scene.get("environment")
    elif len(path_parts) >= 4 and path_parts[2] in _SCENE_FIELDS - {"environment"}:
        group = scene.get(path_parts[2])
        entity = group.get(path_parts[3]) if isinstance(group, dict) else None
    else:
        return None
    metadata = entity.get("component") if isinstance(entity, dict) else None
    return _normalize_provenance_component_metadata(metadata)


def _normalize_provenance_component_metadata(value: Any) -> dict[str, Any] | None:
    if not isinstance(value, dict):
        return None
    return {
        "component": value.get("identity"),
        "manifest_sha256": value.get("manifest_sha256"),
        "variant": value.get("variant"),
        "version": value.get("version"),
    }


def _is_plugin_component_origin_path(path_parts: tuple[str, ...]) -> bool:
    return len(path_parts) == 3 and path_parts[0] == "plugins" and path_parts[2] == "component"


def _is_entity_component_origin_path(path_parts: tuple[str, ...]) -> bool:
    return (
        len(path_parts) == 4 and path_parts[:3] == ("scenario", "scene", "environment") and path_parts[3] == "component"
    ) or (
        len(path_parts) == 5
        and path_parts[:2] == ("scenario", "scene")
        and path_parts[2] in _SCENE_FIELDS - {"environment"}
        and path_parts[4] == "component"
    )


def _validate_scenario_plan_structure(
    scenario: dict[str, Any],
    entities: Any,
    component_index: dict[tuple[str, str, str], dict[str, Any]],
    *,
    backend: Any,
    problems: list[str],
) -> None:
    path = "lock.plan.scenario"
    _validate_exact_lock_fields(scenario, _SCENARIO_PLAN_FIELDS, path, problems)
    if scenario.get("schema") != SCENARIO_PLAN_SCHEMA:
        problems.append(f"{path}.schema must equal {SCENARIO_PLAN_SCHEMA!r}")
    scene = scenario.get("scene")
    if not isinstance(scene, dict):
        problems.append(f"{path}.scene must be a mapping")
    for section in ("behavior", "evaluation"):
        value = scenario.get(section)
        if value is not None and not isinstance(value, dict):
            problems.append(f"{path}.{section} must be null or a mapping")
    source = scenario.get("source")
    if not isinstance(source, dict):
        problems.append(f"{path}.source must be a mapping")
    else:
        kind = source.get("kind")
        expected = (
            _SCENARIO_SOURCE_INLINE_FIELDS
            if kind == "inline"
            else _SCENARIO_SOURCE_COMPONENT_FIELDS
            if kind == "component"
            else set()
        )
        if not expected:
            problems.append(f"{path}.source.kind must equal 'inline' or 'component'")
        else:
            _validate_exact_lock_fields(source, expected, f"{path}.source", problems)
            if kind == "inline" and source.get("authoring_path") != "scenario":
                problems.append(f"{path}.source.authoring_path must equal 'scenario'")
            if kind == "component":
                for field in ("identity", "requested", "variant", "version"):
                    if not isinstance(source.get(field), str) or not source.get(field):
                        problems.append(f"{path}.source.{field} must be a non-empty string")
                _validate_sha256(source.get("manifest_sha256"), f"{path}.source.manifest_sha256", problems)
                identity = source.get("identity")
                requested = source.get("requested")
                if not _is_scenario_component_reference(identity, unversioned=True):
                    problems.append(f"{path}.source.identity must be a canonical unversioned scenario:// identity")
                if not _is_scenario_component_reference(requested, unversioned=False):
                    problems.append(f"{path}.source.requested must be a valid scenario:// reference")
                version = source.get("version")
                variant = source.get("variant")
                if variant != "*":
                    problems.append(f"{path}.source.variant must equal '*' for a backend-neutral Scenario")
                if all(isinstance(item, str) for item in (identity, version, variant)):
                    resolved = component_index.get((str(identity), str(version), str(variant)))
                    if resolved is None:
                        problems.append(f"{path}.source does not reference a component in lock.plan.components")
                    elif resolved.get("kind") != "scenario" or resolved.get("manifest_sha256") != source.get(
                        "manifest_sha256"
                    ):
                        problems.append(
                            f"{path}.source identity metadata does not match the resolved Scenario component"
                        )
    _validate_sha256(scenario.get("digest"), f"{path}.digest", problems)
    scenario_without_origin = {
        "behavior": scenario.get("behavior"),
        "evaluation": scenario.get("evaluation"),
        "scene": scene,
        "schema": scenario.get("schema"),
    }
    if _is_portable_schema_value(scenario_without_origin) and scenario.get("digest") != content_digest(
        scenario_without_origin
    ):
        problems.append(f"{path}.digest does not match canonical Scenario content")
    if isinstance(scene, dict) and isinstance(entities, dict) and _flatten_entities(scene) != entities:
        problems.append("lock.plan.entities must equal the deterministic lowering of lock.plan.scenario.scene")
    if isinstance(scene, dict):
        _validate_scene_component_joins(scene, component_index, backend=backend, problems=problems)


def _validate_scene_component_joins(
    scene: dict[str, Any],
    component_index: dict[tuple[str, str, str], dict[str, Any]],
    *,
    backend: Any,
    problems: list[str],
) -> None:
    root_path = "lock.plan.scenario.scene"
    required_groups = _SCENE_FIELDS - {"environment"}
    for group in sorted(set(scene) - _SCENE_FIELDS - {"compliant_connections"}, key=str):
        problems.append(f"{root_path}.{group} is not a canonical scene group")
    for group in sorted(required_groups - set(scene), key=str):
        problems.append(f"{root_path} is missing required canonical group {group!r}")

    seen_names: dict[str, str] = {}
    if "environment" in scene:
        seen_names["environment"] = "environment"
        environment = scene["environment"]
        if not isinstance(environment, dict) or not environment:
            problems.append(f"{root_path}.environment must be a non-empty canonical entity mapping")
        else:
            _validate_locked_scene_entity(
                environment,
                entity_id="environment",
                expected_kind="environment",
                path=f"{root_path}.environment",
                component_index=component_index,
                backend=backend,
                problems=problems,
            )

    for group in sorted(required_groups):
        group_value = scene.get(group)
        group_path = f"{root_path}.{group}"
        if not isinstance(group_value, dict):
            if group in scene:
                problems.append(f"{group_path} must be a mapping")
            continue
        for name, entity in sorted(group_value.items(), key=lambda item: str(item[0])):
            entity_path = f"{group_path}.{name}"
            if not isinstance(name, str) or _IDENTIFIER_RE.fullmatch(name) is None:
                problems.append(f"{entity_path} has an invalid entity name")
                continue
            first_group = seen_names.get(name)
            if first_group is not None:
                problems.append(f"{entity_path} duplicates bare entity name already used by {first_group}")
            else:
                seen_names[name] = group
            if not isinstance(entity, dict):
                problems.append(f"{entity_path} must be a mapping")
                continue
            _validate_locked_scene_entity(
                entity,
                entity_id=f"{group}.{name}",
                expected_kind=_GROUP_KIND[group],
                path=entity_path,
                component_index=component_index,
                backend=backend,
                problems=problems,
            )
    if "compliant_connections" in scene:
        try:
            objects = scene.get("objects", {})
            rigid_ids = {
                f"objects.{name}" for name, item in objects.items()
                if isinstance(item, dict) and item.get("enabled", True)
            } if isinstance(objects, dict) else set()
            connections = normalize_connections(scene["compliant_connections"], rigid_ids)
            if not connections or connections != scene["compliant_connections"]:
                problems.append(f"{root_path}.compliant_connections is not canonical")
        except ValueError as error:
            problems.append(f"{root_path}.compliant_connections: {error}")
    _validate_locked_sensor_mounts(scene, component_index, problems)


def _validate_locked_sensor_mounts(
    scene: dict[str, Any],
    component_index: dict[tuple[str, str, str], dict[str, Any]],
    problems: list[str],
) -> None:
    aliases: dict[str, str] = {}
    entities: dict[str, dict[str, Any]] = {}
    environment = scene.get("environment")
    if isinstance(environment, dict) and environment:
        aliases["environment"] = "environment"
        entities["environment"] = environment
    for group in _SCENE_FIELDS - {"environment"}:
        group_value = scene.get(group)
        if not isinstance(group_value, dict):
            continue
        for name, entity in group_value.items():
            if not isinstance(name, str) or not isinstance(entity, dict):
                continue
            qualified = f"{group}.{name}"
            aliases[name] = qualified
            aliases[qualified] = qualified
            entities[qualified] = entity

    sensors = scene.get("sensors")
    if not isinstance(sensors, dict):
        return
    for name, sensor in sensors.items():
        if not isinstance(name, str) or not isinstance(sensor, dict):
            continue
        mount = sensor.get("mount")
        if mount is None or not isinstance(mount, str):
            continue
        mount_path = f"lock.plan.scenario.scene.sensors.{name}.mount"
        parts = mount.split(".")
        if parts[0] in _SCENE_FIELDS and len(parts) >= 2:
            alias = f"{parts[0]}.{parts[1]}"
            remainder = parts[2:]
        else:
            alias = parts[0]
            remainder = parts[1:]
        qualified = aliases.get(alias)
        if qualified is None:
            problems.append(f"{mount_path} must target an entity in the canonical scene")
            continue
        if len(remainder) < 2 or remainder[0] not in {"links", "frames"}:
            continue
        target = entities.get(qualified)
        metadata = target.get("component") if isinstance(target, dict) else None
        if not isinstance(metadata, dict):
            continue
        key_values = (metadata.get("identity"), metadata.get("version"), metadata.get("variant"))
        if not all(isinstance(item, str) for item in key_values):
            continue
        resolved = component_index.get(tuple(str(item) for item in key_values))
        semantics = resolved.get("semantics") if isinstance(resolved, dict) else None
        declared = semantics.get(remainder[0], []) if isinstance(semantics, dict) else []
        if isinstance(declared, dict):
            names = set(declared)
        elif isinstance(declared, list):
            names = {str(item) for item in declared}
        else:
            names = set()
        if remainder[1] not in names:
            problems.append(f"{mount_path} names a {remainder[0][:-1]} not declared by the target component")


def _validate_locked_scene_entity(
    entity: dict[str, Any],
    *,
    entity_id: str,
    expected_kind: str,
    path: str,
    component_index: dict[tuple[str, str, str], dict[str, Any]],
    backend: Any,
    problems: list[str],
) -> None:
    allowed_fields = _PLAN_ENTITY_FIELDS | (
        _PLAN_ENVIRONMENT_OPTIONAL_FIELDS if expected_kind == "environment" else set()
    ) | (
        _PLAN_FLUID_OPTIONAL_FIELDS if expected_kind == "fluid" else set()
    )
    for field in sorted(_PLAN_ENTITY_FIELDS - set(entity), key=str):
        problems.append(f"{path} is missing required field {field!r}")
    for field in sorted(set(entity) - allowed_fields, key=str):
        problems.append(f"{path} contains unexpected field {field!r}")
    if entity.get("id") != entity_id:
        problems.append(f"{path}.id must equal {entity_id!r}")
    if not isinstance(entity.get("enabled"), bool):
        problems.append(f"{path}.enabled must be boolean")
    if expected_kind == "environment" and not isinstance(entity.get("static", True), bool):
        problems.append(f"{path}.static must be boolean")
    if expected_kind == "fluid":
        validate_locked_fluid_declarations(entity, path, problems)
    for field in ("initial_state", "params", "pose", "semantics"):
        if not isinstance(entity.get(field), dict):
            problems.append(f"{path}.{field} must be a mapping")
    pose = entity.get("pose")
    if isinstance(pose, dict):
        pose_path = f"{path}.pose"
        _validate_exact_lock_fields(pose, {"quat_xyzw", "xyz_m"}, pose_path, problems)
        _validate_lock_numeric_vector(pose.get("xyz_m"), f"{pose_path}.xyz_m", 3, problems)
        quaternion = _validate_lock_numeric_vector(pose.get("quat_xyzw"), f"{pose_path}.quat_xyzw", 4, problems)
        if quaternion is not None:
            norm = math.sqrt(sum(item * item for item in quaternion))
            if abs(norm - 1.0) > 1e-3:
                problems.append(f"{pose_path}.quat_xyzw must be a unit quaternion within 1e-3")
    _validate_lock_numeric_vector(entity.get("scale"), f"{path}.scale", 3, problems, positive=True)
    if entity.get("mount") is not None and not isinstance(entity.get("mount"), str):
        problems.append(f"{path}.mount must be null or a string")
    if entity.get("kind") != expected_kind:
        problems.append(f"{path}.kind must equal {expected_kind!r}")
    metadata = entity.get("component")
    if not isinstance(metadata, dict):
        problems.append(f"{path}.component must be a mapping")
        return
    _validate_exact_lock_fields(metadata, _PLUGIN_COMPONENT_FIELDS, f"{path}.component", problems)
    identity = metadata.get("identity")
    version = metadata.get("version")
    variant = metadata.get("variant")
    for field in ("identity", "version", "variant"):
        if not isinstance(metadata.get(field), str) or not metadata.get(field):
            problems.append(f"{path}.component.{field} must be a non-empty string")
    _validate_sha256(metadata.get("manifest_sha256"), f"{path}.component.manifest_sha256", problems)
    if not all(isinstance(item, str) for item in (identity, version, variant)):
        return
    resolved = component_index.get((str(identity), str(version), str(variant)))
    if resolved is None:
        problems.append(f"{path}.component does not reference a component in lock.plan.components")
        return
    if resolved.get("kind") != expected_kind or resolved.get("manifest_sha256") != metadata.get("manifest_sha256"):
        problems.append(f"{path}.component identity metadata or kind does not match its resolved component")
        return
    component_resources = resolved.get("resources")
    expected_resources = (
        [_locked_semantic_resource(resource) for resource in component_resources if isinstance(resource, dict)]
        if isinstance(component_resources, list)
        else None
    )
    if entity.get("resources") != expected_resources:
        problems.append(f"{path}.resources must equal the resolved component semantic resource projection")
    if entity.get("capabilities") != resolved.get("capabilities"):
        problems.append(f"{path}.capabilities must equal the resolved component capabilities")
    if entity.get("semantics") != resolved.get("semantics"):
        problems.append(f"{path}.semantics must equal the resolved component semantics")
    params = entity.get("params")
    semantics = resolved.get("semantics")
    config_schema = resolved.get("config_schema")
    if isinstance(params, dict) and isinstance(semantics, dict) and isinstance(config_schema, dict):
        config_diagnostics: list[Diagnostic] = []
        component_identity = resolved.get("identity")
        _validate_config_schema(
            params,
            config_schema,
            f"{path}.params",
            config_diagnostics,
            component=component_identity if isinstance(component_identity, str) else "<locked-component>",
        )
        problems.extend(f"{item.code} [{item.path}]: {item.message}" for item in config_diagnostics)
        problems.extend(validate_locked_planning_capture_tolerances(
            params, entity_kind=expected_kind, component_semantics=semantics,
            component_config_schema=config_schema, path=f"{path}.params",
        ))
        compliance_diagnostics: list[Diagnostic] = []
        canonical_compliance = _compile_contact_compliance(
            params, entity_kind=expected_kind,
            run_backend=backend if isinstance(backend, str) else "",
            component_config_schema=config_schema, path=f"{path}.params", diagnostics=compliance_diagnostics,
        )
        problems.extend(f"{item.code} [{item.path}]: {item.message}" for item in compliance_diagnostics)
        if canonical_compliance is not None and not _articulation_drive_profile_is_canonical(
            params.get("contact_compliance"), canonical_compliance,
        ):
            problems.append(f"{path}.params.contact_compliance must use canonical fields and floating-point values")
        profile_diagnostics: list[Diagnostic] = []
        canonical_profile = _compile_articulation_drive_profile(
            params,
            entity_kind=expected_kind,
            run_backend=backend if isinstance(backend, str) else "",
            component_variant=str(variant),
            component_semantics=semantics,
            component_config_schema=config_schema,
            path=f"{path}.params",
            diagnostics=profile_diagnostics,
        )
        problems.extend(f"{item.code} [{item.path}]: {item.message}" for item in profile_diagnostics)
        authored_profile = params.get(_ARTICULATION_DRIVE_PARAM)
        if canonical_profile is not None and not _articulation_drive_profile_is_canonical(
            authored_profile,
            canonical_profile,
        ):
            problems.append(
                f"{path}.params.articulation_drive must use the canonical exact mapping shape "
                "and floating-point setting values"
            )


def _locked_semantic_resource(resource: dict[str, Any]) -> dict[str, Any]:
    projected: dict[str, Any] = {
        "format": resource.get("format"),
        "name": resource.get("name"),
        "role": resource.get("role"),
        "sha256": resource.get("sha256"),
    }
    dependencies = resource.get("dependencies")
    if dependencies:
        projected["dependencies"] = dependencies
    return projected


def _is_scenario_component_reference(value: Any, *, unversioned: bool) -> bool:
    if not isinstance(value, str):
        return False
    try:
        reference = ComponentReference.parse(value)
    except (TypeError, ValueError):
        return False
    return reference.scheme == "scenario" and (reference.constraint is None if unversioned else True)


def _validate_lock_numeric_vector(
    value: Any,
    path: str,
    length: int,
    problems: list[str],
    *,
    positive: bool = False,
) -> tuple[float, ...] | None:
    if (
        not isinstance(value, list)
        or len(value) != length
        or any(isinstance(item, bool) or not isinstance(item, (int, float)) for item in value)
    ):
        qualifier = "positive finite numbers" if positive else "finite numbers"
        problems.append(f"{path} must contain exactly {length} {qualifier}")
        return None
    try:
        vector = tuple(float(item) for item in value)
    except (OverflowError, TypeError, ValueError):
        qualifier = "positive finite numbers" if positive else "finite numbers"
        problems.append(f"{path} must contain exactly {length} {qualifier}")
        return None
    if any(not math.isfinite(item) for item in vector) or (positive and any(item <= 0 for item in vector)):
        qualifier = "positive finite numbers" if positive else "finite numbers"
        problems.append(f"{path} must contain exactly {length} {qualifier}")
        return None
    return vector


def _validate_plan_component_structure(component: dict[str, Any], path: str, problems: list[str]) -> None:
    _validate_exact_lock_fields(component, _PLAN_COMPONENT_FIELDS, path, problems)
    for field in ("identity", "kind", "requested", "variant", "version"):
        if not isinstance(component.get(field), str) or not component.get(field):
            problems.append(f"{path}.{field} must be a non-empty string")
    _validate_sha256(component.get("manifest_sha256"), f"{path}.manifest_sha256", problems)
    for field in ("capabilities", "requires"):
        _validate_lock_string_list(component.get(field), f"{path}.{field}", problems)
    for field in ("config_schema", "defaults", "semantics"):
        if not isinstance(component.get(field), dict):
            problems.append(f"{path}.{field} must be a mapping")
    if component.get("kind") == "scenario" and component.get("variant") != "*":
        problems.append(f"{path}.variant must equal '*' for a backend-neutral Scenario")
    kind = component.get("kind")
    semantics = component.get("semantics")
    if kind == CONFIG_COMPONENT_KIND and isinstance(semantics, dict):
        semantic_diagnostics: list[Diagnostic] = []
        compile_config_component_semantics(
            semantics,
            path=f"{path}.semantics",
            diagnostics=semantic_diagnostics,
        )
        problems.extend(f"{item.code}: {item.path}: {item.message}" for item in semantic_diagnostics)
    elif kind == CONFIG_PRESET_KIND and isinstance(semantics, dict):
        semantic_diagnostics = []
        compile_config_preset_semantics(
            semantics,
            path=f"{path}.semantics",
            diagnostics=semantic_diagnostics,
        )
        problems.extend(f"{item.code}: {item.path}: {item.message}" for item in semantic_diagnostics)
    if kind == "plugin" and isinstance(semantics, dict):
        plugin_semantics = semantics.get("plugin")
        if not isinstance(plugin_semantics, dict):
            problems.append(f"{path}.semantics.plugin must be a mapping")
        else:
            runtime_diagnostics: list[Diagnostic] = []
            runtime_path = f"{path}.semantics.plugin.runtime"
            compile_plugin_runtime(
                plugin_semantics.get("runtime"),
                present="runtime" in plugin_semantics,
                path=runtime_path,
                diagnostics=runtime_diagnostics,
            )
            compile_plugin_configuration_declaration(
                plugin_semantics.get("configuration"),
                present="configuration" in plugin_semantics,
                path=f"{path}.semantics.plugin.configuration",
                diagnostics=runtime_diagnostics,
            )
            problems.extend(f"{item.code}: {item.path}: {item.message}" for item in runtime_diagnostics)
    resources = component.get("resources")
    if not isinstance(resources, list):
        problems.append(f"{path}.resources must be a list")
        return
    resource_names: dict[str, int] = {}
    resource_dependencies: dict[str, tuple[str, ...]] = {}
    for index, resource in enumerate(resources):
        resource_path = f"{path}.resources.{index}"
        if not isinstance(resource, dict):
            problems.append(f"{resource_path} must be a mapping")
            continue
        actual_fields = set(resource)
        missing_fields = sorted(_PLAN_RESOURCE_FIELDS - actual_fields)
        unknown_fields = sorted(actual_fields - _PLAN_RESOURCE_FIELDS - _PLAN_RESOURCE_OPTIONAL_FIELDS)
        if missing_fields:
            problems.append(f"{resource_path} is missing fields: {', '.join(missing_fields)}")
        if unknown_fields:
            problems.append(f"{resource_path} has unknown fields: {', '.join(unknown_fields)}")
        for field in _PLAN_RESOURCE_FIELDS - {"sha256"}:
            if not isinstance(resource.get(field), str) or not resource.get(field):
                problems.append(f"{resource_path}.{field} must be a non-empty string")
        if not _lock_uri_is_sanitized(resource.get("requested_uri"), resolved=False):
            problems.append(f"{resource_path}.requested_uri must be a sanitized portable URI")
        resource_name = resource.get("name")
        if isinstance(resource_name, str) and resource_name:
            first_index = resource_names.get(resource_name)
            if first_index is not None:
                problems.append(
                    f"DUPLICATE_PLAN_RESOURCE [{resource_path}]: resource name duplicates "
                    f"{path}.resources.{first_index}"
                )
            else:
                resource_names[resource_name] = index
        dependencies = resource.get("dependencies", [])
        if (
            not isinstance(dependencies, list)
            or any(not isinstance(item, str) or not item for item in dependencies)
            or len(dependencies) != len(set(dependencies))
            or dependencies != sorted(dependencies)
        ):
            problems.append(f"{resource_path}.dependencies must be a sorted unique list of resource names")
        elif isinstance(resource_name, str) and resource_name:
            resource_dependencies[resource_name] = tuple(dependencies)
        _validate_sha256(resource.get("sha256"), f"{resource_path}.sha256", problems)
    for resource_name, dependencies in resource_dependencies.items():
        missing = sorted(set(dependencies) - set(resource_names))
        if missing:
            problems.append(
                f"{path}.resources.{resource_names[resource_name]}.dependencies names missing resources: "
                f"{', '.join(missing)}"
            )
    _validate_locked_resource_dependency_cycles(resource_dependencies, resource_names, path, problems)
    identity = component.get("identity")
    version = component.get("version")
    if isinstance(identity, str) and identity.startswith("inline://"):
        _validate_inline_plan_component(component, path, problems)
    elif isinstance(identity, str) and isinstance(version, str):
        expected_requested = f"{identity}@{version}"
        if component.get("requested") != expected_requested:
            problems.append(f"{path}.requested must equal canonical exact selector {expected_requested!r}")


def _validate_inline_plan_component(component: dict[str, Any], path: str, problems: list[str]) -> None:
    resources = component.get("resources")
    capabilities = component.get("capabilities")
    requires = component.get("requires")
    semantics = component.get("semantics")
    config_schema = component.get("config_schema")
    kind = component.get("kind")
    if not (
        isinstance(resources, list)
        and isinstance(capabilities, list)
        and isinstance(requires, list)
        and isinstance(semantics, dict)
        and isinstance(config_schema, dict)
        and isinstance(kind, str)
    ):
        return
    definition_resources: dict[str, Any] = {}
    for resource in resources:
        if not isinstance(resource, dict):
            return
        name = resource.get("name")
        role = resource.get("role")
        resource_format = resource.get("format")
        sha256 = resource.get("sha256")
        if not all(isinstance(value, str) and value for value in (name, role, resource_format, sha256)):
            return
        if name in definition_resources:
            return
        definition_resources[name] = {
            "format": resource_format,
            "role": role,
            "sha256": sha256,
        }
        dependencies = resource.get("dependencies")
        if dependencies:
            definition_resources[name]["dependencies"] = dependencies
    definition = {
        "capabilities": capabilities,
        "config_schema": config_schema,
        "kind": kind,
        "requires": requires,
        "resources": definition_resources,
        "semantics": semantics,
    }
    if not _is_portable_schema_value(definition):
        return
    digest = content_digest(definition)
    expected_identity = f"inline://{kind}/{digest}"
    if component.get("identity") != expected_identity:
        problems.append(f"{path}.identity does not match the canonical inline component definition")
    if component.get("requested") != expected_identity:
        problems.append(f"{path}.requested does not match the canonical inline component definition")
    if component.get("manifest_sha256") != digest:
        problems.append(f"{path}.manifest_sha256 does not match the canonical inline component definition")
    if component.get("version") != "1.0.0" or component.get("variant") != "*":
        problems.append(f"{path} inline component must use version '1.0.0' and variant '*'")
    if component.get("defaults") != {}:
        problems.append(f"{path}.defaults must be empty for an inline component")


def _validate_locked_resource_dependency_cycles(
    graph: dict[str, tuple[str, ...]],
    indices: dict[str, int],
    path: str,
    problems: list[str],
) -> None:
    state: dict[str, int] = {}

    def visit(name: str) -> None:
        marker = state.get(name, 0)
        if marker == 2:
            return
        if marker == 1:
            problems.append(
                f"{path}.resources.{indices.get(name, 0)}.dependencies participates in a resource dependency cycle"
            )
            return
        state[name] = 1
        for dependency in graph.get(name, ()):
            if dependency in graph:
                visit(dependency)
        state[name] = 2

    for resource_name in sorted(graph):
        visit(resource_name)


def _validate_plan_plugin_structure(
    plugin: dict[str, Any],
    path: str,
    component_index: dict[tuple[str, str, str], dict[str, Any]],
    scenario: Any,
    problems: list[str],
) -> None:
    for field in sorted(_PLUGIN_PLAN_REQUIRED_FIELDS - set(plugin)):
        problems.append(f"{path} is missing required field {field!r}")
    for field in sorted(set(plugin) - _PLUGIN_PLAN_REQUIRED_FIELDS - _PLUGIN_PLAN_OPTIONAL_FIELDS):
        problems.append(f"{path} contains unexpected field {field!r}")
    component = plugin.get("component")
    host_component: dict[str, Any] | None = None
    if not isinstance(component, dict):
        problems.append(f"{path}.component must be a mapping")
    else:
        _validate_exact_lock_fields(component, _PLUGIN_COMPONENT_FIELDS, f"{path}.component", problems)
        identity = component.get("identity")
        version = component.get("version")
        variant = component.get("variant")
        if not isinstance(identity, str) or _PLUGIN_IDENTITY_RE.fullmatch(identity) is None:
            problems.append(f"{path}.component.identity must be a canonical plugin:// identity")
        for field in ("variant", "version"):
            if not isinstance(component.get(field), str) or not component.get(field):
                problems.append(f"{path}.component.{field} must be a non-empty string")
        _validate_sha256(component.get("manifest_sha256"), f"{path}.component.manifest_sha256", problems)
        if all(isinstance(item, str) for item in (identity, version, variant)):
            resolved = component_index.get((str(identity), str(version), str(variant)))
            if resolved is None:
                problems.append(f"{path}.component does not reference a component in lock.plan.components")
            elif resolved.get("kind") != "plugin" or resolved.get("manifest_sha256") != component.get(
                "manifest_sha256"
            ):
                problems.append(f"{path}.component identity metadata does not match the resolved Plugin component")
            else:
                host_component = resolved

    role = plugin.get("role")
    if not isinstance(role, str) or role not in _PLUGIN_PLAN_ROLES:
        problems.append(f"{path}.role must be one of {', '.join(sorted(_PLUGIN_PLAN_ROLES))}")
    for field in ("requirements", "bindings", "access", "session", "config"):
        if not isinstance(plugin.get(field), dict):
            problems.append(f"{path}.{field} must be a mapping")
    _validate_plan_plugin_configuration(
        plugin,
        host_component=host_component,
        component_index=component_index,
        path=path,
        problems=problems,
    )
    if isinstance(plugin.get("bindings"), dict):
        for binding_role, entity in plugin["bindings"].items():
            if (
                not isinstance(binding_role, str)
                or _IDENTIFIER_RE.fullmatch(binding_role) is None
                or not isinstance(entity, str)
                or not entity
            ):
                problems.append(f"{path}.bindings must map valid roles to non-empty entity ids")
                break
    _validate_plan_plugin_requirements(plugin.get("requirements"), f"{path}.requirements", problems)
    _validate_plan_plugin_access(plugin.get("access"), f"{path}.access", problems)
    _validate_plan_plugin_session(plugin.get("session"), f"{path}.session", problems)
    if isinstance(component, dict) and isinstance(plugin.get("requirements"), dict):
        resolved = _locked_plugin_component(plugin, component_index)
        expected_inputs = _normalized_locked_plugin_scenario_inputs(resolved)
        locked_inputs = plugin["requirements"].get("scenario_inputs")
        if expected_inputs is None:
            problems.append(f"{path}.requirements.scenario_inputs cannot be derived from locked Plugin semantics")
        elif expected_inputs:
            if locked_inputs != expected_inputs:
                problems.append(f"{path}.requirements.scenario_inputs must exactly match locked Plugin semantics")
        elif locked_inputs is not None:
            problems.append(f"{path}.requirements.scenario_inputs must be absent when the Plugin Manifest omits it")
        _validate_locked_required_scenario_inputs(plugin, scenario, path, problems)
        _validate_locked_plugin_recording_sources(plugin, resolved, path, problems)


def _validate_plan_plugin_configuration(
    plugin: dict[str, Any],
    *,
    host_component: dict[str, Any] | None,
    component_index: dict[tuple[str, str, str], dict[str, Any]],
    path: str,
    problems: list[str],
) -> None:
    declaration: dict[str, Any] | None = None
    if host_component is not None:
        semantics = host_component.get("semantics")
        plugin_semantics = semantics.get("plugin") if isinstance(semantics, dict) else None
        raw_declaration = plugin_semantics.get("configuration") if isinstance(plugin_semantics, dict) else None
        semantic_diagnostics: list[Diagnostic] = []
        declaration = compile_plugin_configuration_declaration(
            raw_declaration,
            present=raw_declaration is not None,
            path=f"{path}.component.semantics.plugin.configuration",
            diagnostics=semantic_diagnostics,
        )
        problems.extend(f"{item.code}: {item.path}: {item.message}" for item in semantic_diagnostics)

    value = plugin.get("configuration")
    if declaration is None:
        if value is not None:
            problems.append(f"{path}.configuration is forbidden when the Plugin Manifest does not declare it")
        return
    if not isinstance(value, dict):
        problems.append(f"{path}.configuration must be a mapping for a configurable Plugin")
        return
    _validate_exact_lock_fields(value, _PLUGIN_CONFIGURATION_LOCK_FIELDS, f"{path}.configuration", problems)
    if value.get("schema") != PLUGIN_CONFIGURATION_LOCK_SCHEMA:
        problems.append(f"{path}.configuration.schema must equal {PLUGIN_CONFIGURATION_LOCK_SCHEMA!r}")

    preset = value.get("preset")
    if preset is not None:
        preset_component = _validate_plugin_configuration_component_metadata(
            preset,
            expected_kind=CONFIG_PRESET_KIND,
            path=f"{path}.configuration.preset",
            component_index=component_index,
            problems=problems,
        )
        if preset_component is not None:
            preset_semantics = preset_component.get("semantics")
            compiled_diagnostics: list[Diagnostic] = []
            compiled = compile_config_preset_semantics(
                preset_semantics if isinstance(preset_semantics, dict) else {},
                path=f"{path}.configuration.preset.semantics",
                diagnostics=compiled_diagnostics,
            )
            problems.extend(f"{item.code}: {item.path}: {item.message}" for item in compiled_diagnostics)
            host = plugin.get("component")
            expected_host = (
                {
                    "identity": host.get("identity"),
                    "version": host.get("version"),
                }
                if isinstance(host, dict)
                else {}
            )
            if compiled.get("host") != expected_host:
                problems.append(f"{path}.configuration.preset is locked to a different Plugin Host release")

    components = value.get("components")
    if not isinstance(components, dict):
        problems.append(f"{path}.configuration.components must be a mapping")
        return
    expected_paths = declaration.get("components", [])
    if not isinstance(expected_paths, list):
        expected_paths = []
    if set(components) != set(expected_paths):
        problems.append(f"{path}.configuration.components must match the Plugin Manifest declaration")
    config = plugin.get("config")
    if isinstance(config, dict) and host_component is not None:
        config_schema = host_component.get("config_schema")
        schema_diagnostics: list[Diagnostic] = []
        _validate_config_schema(
            config,
            config_schema if isinstance(config_schema, dict) else {},
            f"{path}.config",
            schema_diagnostics,
            component=str(host_component.get("identity", "")),
        )
        problems.extend(f"{item.code}: {item.path}: {item.message}" for item in schema_diagnostics)
    for component_path, metadata in sorted(components.items(), key=lambda item: str(item[0])):
        metadata_path = join_path(f"{path}.configuration.components", component_path)
        resolved = _validate_plugin_configuration_component_metadata(
            metadata,
            expected_kind=CONFIG_COMPONENT_KIND,
            path=metadata_path,
            component_index=component_index,
            problems=problems,
        )
        locked = _locked_config_value(config, component_path)[1] if isinstance(component_path, str) else None
        _validate_config_component_lock(
            locked,
            resolved=resolved,
            metadata=metadata,
            path=f"{path}.config.{component_path}",
            problems=problems,
        )
    if isinstance(config, dict) and ("preset" in config or "params" in config):
        problems.append(f"{path}.config must not retain compile-time preset or params authoring keys")


def _validate_plugin_configuration_component_metadata(
    value: Any,
    *,
    expected_kind: str,
    path: str,
    component_index: dict[tuple[str, str, str], dict[str, Any]],
    problems: list[str],
) -> dict[str, Any] | None:
    if not isinstance(value, dict):
        problems.append(f"{path} must be exact component identity metadata")
        return None
    _validate_exact_lock_fields(value, _PLUGIN_COMPONENT_FIELDS, path, problems)
    identity = value.get("identity")
    version = value.get("version")
    variant = value.get("variant")
    for field in ("identity", "version", "variant"):
        if not isinstance(value.get(field), str) or not value.get(field):
            problems.append(f"{path}.{field} must be a non-empty string")
    _validate_sha256(value.get("manifest_sha256"), f"{path}.manifest_sha256", problems)
    if not all(isinstance(item, str) for item in (identity, version, variant)):
        return None
    resolved = component_index.get((str(identity), str(version), str(variant)))
    if resolved is None:
        problems.append(f"{path} does not reference a component in lock.plan.components")
        return None
    if resolved.get("kind") != expected_kind or resolved.get("manifest_sha256") != value.get("manifest_sha256"):
        problems.append(f"{path} identity metadata does not match its resolved {expected_kind} component")
        return None
    return resolved


def _validate_config_component_lock(
    value: Any,
    *,
    resolved: dict[str, Any] | None,
    metadata: Any,
    path: str,
    problems: list[str],
) -> None:
    if not isinstance(value, dict):
        problems.append(f"{path} must contain one compiled config component lock")
        return
    _validate_exact_lock_fields(value, _CONFIG_COMPONENT_LOCK_FIELDS, path, problems)
    if value.get("schema") != CONFIG_COMPONENT_LOCK_SCHEMA:
        problems.append(f"{path}.schema must equal {CONFIG_COMPONENT_LOCK_SCHEMA!r}")
    if not isinstance(value.get("config"), dict):
        problems.append(f"{path}.config must be a mapping")
    _validate_sha256(value.get("manifest_sha256"), f"{path}.manifest_sha256", problems)
    if isinstance(metadata, dict):
        comparisons = {
            "identity": "identity",
            "manifest_sha256": "manifest_sha256",
            "variant": "variant",
            "version": "version",
        }
        for lock_field, metadata_field in comparisons.items():
            if value.get(lock_field) != metadata.get(metadata_field):
                problems.append(f"{path}.{lock_field} differs from its Plugin configuration join")
    if resolved is None:
        return
    semantics = resolved.get("semantics")
    semantic_diagnostics: list[Diagnostic] = []
    compiled = compile_config_component_semantics(
        semantics if isinstance(semantics, dict) else {},
        path=f"{path}.semantics",
        diagnostics=semantic_diagnostics,
    )
    problems.extend(f"{item.code}: {item.path}: {item.message}" for item in semantic_diagnostics)
    runtime = compiled.get("runtime", {})
    expected = {
        "api_version": compiled.get("api_version"),
        "capability_digest": compiled.get("capability_digest"),
        "distribution": runtime.get("distribution") if isinstance(runtime, dict) else None,
        "distribution_version": runtime.get("distribution_version") if isinstance(runtime, dict) else None,
        "entry_point_group": runtime.get("entry_point_group") if isinstance(runtime, dict) else None,
        "entry_point_name": runtime.get("entry_point_name") if isinstance(runtime, dict) else None,
        "entry_point_value": runtime.get("entry_point_value") if isinstance(runtime, dict) else None,
    }
    for field, expected_value in expected.items():
        if value.get(field) != expected_value:
            problems.append(f"{path}.{field} differs from the locked config component manifest")
    component_config = value.get("config")
    config_schema = resolved.get("config_schema")
    if isinstance(component_config, dict):
        schema_diagnostics: list[Diagnostic] = []
        _validate_config_schema(
            component_config,
            config_schema if isinstance(config_schema, dict) else {},
            f"{path}.config",
            schema_diagnostics,
            component=str(resolved.get("identity", "")),
        )
        problems.extend(f"{item.code}: {item.path}: {item.message}" for item in schema_diagnostics)


def _validate_plan_plugin_requirements(value: Any, path: str, problems: list[str]) -> None:
    if not isinstance(value, dict):
        return
    required_fields = {"bindings", "control_groups", "observation_channels", "services"}
    allowed_fields = {
        *required_fields,
        "artifacts",
        "observation_demand",
        "media_demand",
        "recording_sources",
        "scenario_inputs",
    }
    for field in sorted(required_fields - set(value), key=str):
        problems.append(f"{path} is missing required field {field!r}")
    for field in sorted(set(value) - allowed_fields, key=str):
        problems.append(f"{path} contains unexpected field {field!r}")
    for field in ("bindings", "control_groups"):
        if not isinstance(value.get(field), dict):
            problems.append(f"{path}.{field} must be a mapping")
    for field in ("observation_channels", "observation_demand", "recording_sources", "services"):
        if field == "observation_demand" and field not in value:
            continue
        if field == "recording_sources" and field not in value:
            continue
        _validate_lock_string_list(value.get(field), f"{path}.{field}", problems)
    media_demand = value.get("media_demand")
    if media_demand is not None:
        if not isinstance(media_demand, list):
            problems.append(f"{path}.media_demand must be a list")
        else:
            required_media_fields = {
                "alias",
                "source_channel",
                "encoding",
                "media_type",
                "quality",
                "color_space",
                "chroma_subsampling",
                "required",
            }
            for index, item in enumerate(media_demand):
                item_path = f"{path}.media_demand.{index}"
                if not isinstance(item, dict) or set(item) != required_media_fields:
                    problems.append(f"{item_path} must contain the exact encoded media fields")
                    continue
                if (
                    not isinstance(item.get("alias"), str)
                    or _IDENTIFIER_RE.fullmatch(item["alias"]) is None
                    or not isinstance(item.get("source_channel"), str)
                    or item.get("encoding") != "jpeg"
                    or item.get("media_type") != "image/jpeg"
                    or type(item.get("quality")) is not int
                    or not 1 <= item["quality"] <= 100
                    or item.get("color_space") != "srgb"
                    or item.get("chroma_subsampling") != "4:4:4"
                    or type(item.get("required")) is not bool
                ):
                    problems.append(f"{item_path} contains an invalid encoded media demand")
    control_groups = value.get("control_groups")
    if isinstance(control_groups, dict):
        for role, groups in control_groups.items():
            if not isinstance(role, str) or _IDENTIFIER_RE.fullmatch(role) is None:
                problems.append(f"{path}.control_groups has an invalid binding role")
                continue
            _validate_lock_string_list(groups, f"{path}.control_groups.{role}", problems)
    bindings = value.get("bindings")
    if isinstance(bindings, dict):
        allowed_fields = {"default", "kinds", "required"}
        required_fields = {"kinds", "required"}
        for role, specification in bindings.items():
            binding_path = f"{path}.bindings.{role}"
            if not isinstance(role, str) or _IDENTIFIER_RE.fullmatch(role) is None:
                problems.append(f"{binding_path} has an invalid binding role")
            if not isinstance(specification, dict):
                problems.append(f"{binding_path} must be a mapping")
                continue
            for field in sorted(required_fields - set(specification), key=str):
                problems.append(f"{binding_path} is missing required field {field!r}")
            for field in sorted(set(specification) - allowed_fields, key=str):
                problems.append(f"{binding_path} contains unexpected field {field!r}")
            default = specification.get("default")
            if default is not None and default != "control":
                problems.append(f"{binding_path}.default must be null or 'control'")
            _validate_lock_string_list(specification.get("kinds"), f"{binding_path}.kinds", problems)
            if not isinstance(specification.get("required"), bool):
                problems.append(f"{binding_path}.required must be boolean")
    artifacts = value.get("artifacts")
    if artifacts is not None:
        if not isinstance(artifacts, dict):
            problems.append(f"{path}.artifacts must be a mapping")
        else:
            for artifact_id, artifact in artifacts.items():
                artifact_path = f"{path}.artifacts.{artifact_id}"
                if not isinstance(artifact_id, str) or _IDENTIFIER_RE.fullmatch(artifact_id) is None:
                    problems.append(f"{path}.artifacts has an invalid artifact id")
                if not isinstance(artifact, dict):
                    problems.append(f"{artifact_path} must be a mapping")
                    continue
                _validate_exact_lock_fields(
                    artifact,
                    {"format", "requested_uri", "sha256"},
                    artifact_path,
                    problems,
                )
                artifact_format = artifact.get("format")
                if (
                    not isinstance(artifact_format, str)
                    or len(artifact_format) > 64
                    or _ARTIFACT_FORMAT_RE.fullmatch(artifact_format) is None
                ):
                    problems.append(f"{artifact_path}.format must be a stable artifact format")
                if not _lock_uri_is_sanitized(artifact.get("requested_uri"), resolved=False):
                    problems.append(f"{artifact_path}.requested_uri must be a sanitized portable URI")
                _validate_sha256(artifact.get("sha256"), f"{artifact_path}.sha256", problems)
    scenario_inputs = value.get("scenario_inputs")
    if scenario_inputs is not None:
        if not isinstance(scenario_inputs, dict):
            problems.append(f"{path}.scenario_inputs must be a mapping")
        else:
            _validate_exact_lock_fields(
                scenario_inputs,
                {"scene", "behavior", "evaluation"},
                f"{path}.scenario_inputs",
                problems,
            )
            for section, mode in scenario_inputs.items():
                if section in {"scene", "behavior", "evaluation"} and mode not in {
                    "required",
                    "optional",
                    "none",
                }:
                    problems.append(f"{path}.scenario_inputs.{section} must equal 'required', 'optional', or 'none'")


def _validate_locked_plugin_recording_sources(
    plugin: dict[str, Any],
    component: dict[str, Any] | None,
    path: str,
    problems: list[str],
) -> None:
    declaration = _normalized_locked_plugin_recording_sources(component, plugin.get("config"))
    if declaration is None:
        problems.append(f"{path}.requirements.recording_sources cannot be derived from locked Plugin semantics")
        return
    present, declared = declaration
    requirements = plugin.get("requirements")
    access = plugin.get("access")
    if not isinstance(requirements, dict) or not isinstance(access, dict):
        return
    locked = requirements.get("recording_sources")
    if not present:
        if locked is not None:
            problems.append(f"{path}.requirements.recording_sources must be absent when the Plugin Manifest omits it")
        return
    if not isinstance(locked, list):
        problems.append(f"{path}.requirements.recording_sources must be a list")
        return
    requirement_services = requirements.get("services")
    access_services = access.get("services")
    if not isinstance(requirement_services, list) or not isinstance(access_services, list):
        return
    expected = sorted(set(declared) & set(requirement_services) & set(access_services))
    demand = requirements.get("observation_demand")
    observe = access.get("observe")
    authorized_observation_demand = (
        set(demand) & set(observe) if isinstance(demand, list) and isinstance(observe, list) else set()
    )
    if "observations" in expected and not authorized_observation_demand:
        expected.remove("observations")
    if locked != expected:
        problems.append(f"{path}.requirements.recording_sources must equal the authorized locked Manifest declaration")
    if locked and plugin.get("role") != "data_consumer":
        problems.append(f"{path}.requirements.recording_sources requires role data_consumer")
    if "observations" in locked and not authorized_observation_demand:
        problems.append(
            f"{path}.requirements.recording_sources observations requires non-empty authorized observation_demand"
        )


def _validate_locked_required_scenario_inputs(
    plugin: dict[str, Any],
    scenario: Any,
    path: str,
    problems: list[str],
) -> None:
    requirements = plugin.get("requirements")
    access = plugin.get("access")
    inputs = requirements.get("scenario_inputs") if isinstance(requirements, dict) else None
    if not isinstance(inputs, dict):
        return
    services = access.get("services") if isinstance(access, dict) else None
    for section, mode in inputs.items():
        if mode != "required":
            continue
        if not isinstance(scenario, dict) or scenario.get(section) is None:
            problems.append(f"{path}.requirements.scenario_inputs.{section} requires a present Scenario section")
        if not isinstance(services, list) or _SCENARIO_READ_SERVICE_KEY not in services:
            problems.append(f"{path}.access.services must grant scenario.read for required Scenario inputs")


def _validate_plan_plugin_access(value: Any, path: str, problems: list[str]) -> None:
    if not isinstance(value, dict):
        return
    _validate_exact_lock_fields(
        value, {"services", "control", "observe"} | ({"planning"} if "planning" in value else set()), path, problems
    )
    if "planning" in value:
        from fastsim._planning_scope import expected_motion_scope

        try:
            expected_motion_scope(freeze(value))
        except (ValueError, TypeError) as error:
            problems.append(f"{path}.planning: {error}")
    _validate_lock_string_list(value.get("services"), f"{path}.services", problems)
    _validate_lock_string_list(value.get("observe"), f"{path}.observe", problems)
    control = value.get("control")
    if not isinstance(control, dict):
        problems.append(f"{path}.control must be a mapping")
        return
    for role, groups in control.items():
        if not isinstance(role, str) or _IDENTIFIER_RE.fullmatch(role) is None:
            problems.append(f"{path}.control has an invalid binding role")
            continue
        _validate_lock_string_list(groups, f"{path}.control.{role}", problems)


def _validate_plan_plugin_session(value: Any, path: str, problems: list[str]) -> None:
    if not isinstance(value, dict):
        return
    session_fields = {"freshness", "heartbeat", "lease"}
    for field in sorted(set(value) - session_fields, key=str):
        problems.append(f"{path} contains unexpected field {field!r}")
    definitions = {
        "freshness": "max_observation_age_sim_s",
        "heartbeat": "timeout_s",
        "lease": "timeout_s",
    }
    for group, field in definitions.items():
        if group not in value:
            continue
        group_value = value[group]
        group_path = f"{path}.{group}"
        if not isinstance(group_value, dict):
            problems.append(f"{group_path} must be a mapping")
            continue
        _validate_exact_lock_fields(group_value, {field}, group_path, problems)
        number = group_value.get(field)
        finite_number = _finite_float(number)
        if finite_number is None or finite_number <= 0:
            problems.append(f"{group_path}.{field} must be a positive finite number")


def _validate_exact_lock_fields(value: dict[str, Any], expected: set[str], path: str, problems: list[str]) -> None:
    for field in sorted(expected - set(value), key=str):
        problems.append(f"{path} is missing required field {field!r}")
    for field in sorted(set(value) - expected, key=str):
        problems.append(f"{path} contains unexpected field {field!r}")


def _validate_required_and_allowed_lock_fields(
    value: dict[str, Any],
    *,
    required: set[str],
    allowed: set[str],
    path: str,
    problems: list[str],
) -> None:
    for field in sorted(required - set(value), key=str):
        problems.append(f"{path} is missing required field {field!r}")
    for field in sorted(set(value) - allowed, key=str):
        problems.append(f"{path} contains unexpected field {field!r}")


def _validate_lock_string_list(value: Any, path: str, problems: list[str]) -> None:
    if not isinstance(value, list):
        problems.append(f"{path} must be a list")
        return
    if any(not isinstance(item, str) or not item for item in value):
        problems.append(f"{path} must contain only non-empty strings")
    if len(value) != len(set(item for item in value if isinstance(item, str))):
        problems.append(f"{path} must not contain duplicate strings")


def _validate_sha256(value: Any, path: str, problems: list[str]) -> None:
    if not isinstance(value, str) or _SHA256_RE.fullmatch(value) is None:
        problems.append(f"{path} must be a lowercase 64-character SHA-256 digest")


def _lock_local_path_is_safe(value: Any) -> bool:
    return (
        isinstance(value, str)
        and bool(value)
        and "\0" not in value
        and len(value) <= 4_096
        and Path(value).is_absolute()
    )


def _lock_uri_is_sanitized(value: Any, *, resolved: bool) -> bool:
    return _resource_uri_is_canonical(value, allow_local_path=False, resolved=resolved)


def _lock_error_verification(path: Path, error: ConfigCompileError) -> LockVerification:
    return LockVerification(
        False,
        str(path),
        "",
        0,
        tuple(f"{item.code}{f' [{item.path}]' if item.path else ''}: {item.message}" for item in error.diagnostics),
    )


def _compile_backend_capabilities(
    value: Mapping[str, set[str] | tuple[str, ...]] | None,
) -> dict[str, frozenset[str]]:
    text_budget = _TextBudget()
    try:
        return _compile_backend_capabilities_with_budget(value, text_budget=text_budget)
    finally:
        text_budget.clear()


def _compile_backend_capabilities_with_budget(
    value: Mapping[str, set[str] | tuple[str, ...]] | None,
    *,
    text_budget: _TextBudget,
) -> dict[str, frozenset[str]]:
    if value is None:
        return {}
    entries, entry_failure = _snapshot_backend_capability_mapping(value)
    if entry_failure is not None:
        value = None
        raise ConfigCompileError(
            [
                Diagnostic(
                    code="INVALID_BACKEND_CAPABILITIES",
                    message=entry_failure[0],
                    path="backend_capabilities",
                    actual=entry_failure[1],
                )
            ]
        ) from None

    normalized: dict[str, list[str]] = {}
    diagnostics: list[Diagnostic] = []
    seen_backend_names: set[str] = set()
    remaining_nodes = MAX_PORTABLE_NODES - 1 - len(entries)
    if remaining_nodes < 0:
        value = None
        entries = ()
        raise ConfigCompileError(
            [
                Diagnostic(
                    code="PORTABLE_VALUE_NODE_LIMIT_EXCEEDED",
                    message=f"portable values may contain at most {MAX_PORTABLE_NODES} nodes",
                    path="backend_capabilities",
                )
            ]
        ) from None
    for index, (backend, capabilities) in enumerate(entries):
        path = f"backend_capabilities.{index}"
        backend_name, backend_failure = _admit_backend_capability_string(
            backend,
            mapping_key=True,
            path=path,
            text_budget=text_budget,
        )
        if backend_failure is not None:
            diagnostics.append(
                Diagnostic(
                    code=backend_failure[0],
                    message=backend_failure[1],
                    path=path,
                    actual=backend_failure[2],
                )
            )
            continue
        if backend_name is None or not backend_name:
            diagnostics.append(
                Diagnostic(
                    code="INVALID_BACKEND_CAPABILITIES",
                    message="backend id must be a non-empty string",
                    path=path,
                    actual=_safe_type_name(type(backend)),
                )
            )
            continue
        if backend_name in seen_backend_names:
            diagnostics.append(
                Diagnostic(
                    code="DUPLICATE_PORTABLE_KEY",
                    message="backend ids must remain unique after portable string canonicalization",
                    path="backend_capabilities",
                    actual="str",
                )
            )
            continue
        seen_backend_names.add(backend_name)
        path = join_path("backend_capabilities", backend_name)
        items, capability_failure = _snapshot_backend_capability_collection(
            capabilities,
            remaining_nodes=remaining_nodes,
        )
        if capability_failure is not None:
            diagnostics.append(
                Diagnostic(
                    code="INVALID_BACKEND_CAPABILITIES",
                    message=capability_failure[0],
                    path=path,
                    actual=capability_failure[1],
                )
            )
            break
        remaining_nodes -= len(items)
        detached_items: list[str] = []
        item_failure: tuple[str, str, str | None] | None = None
        for capability in items:
            capability_name, detach_failure = _admit_backend_capability_string(
                capability,
                mapping_key=False,
                path=path,
                text_budget=text_budget,
            )
            if detach_failure is not None:
                item_failure = detach_failure
                break
            if capability_name is None or not capability_name:
                item_failure = (
                    "INVALID_BACKEND_CAPABILITIES",
                    "capabilities must contain only non-empty strings",
                    _safe_type_name(type(capability)),
                )
                break
            detached_items.append(capability_name)
        if item_failure is not None:
            diagnostics.append(
                Diagnostic(
                    code=item_failure[0],
                    message=item_failure[1],
                    path=path,
                    actual=item_failure[2],
                )
            )
            break
        normalized[backend_name] = sorted(set(detached_items))
    value = None
    entries = ()
    if diagnostics:
        raise ConfigCompileError(diagnostics)
    return {backend: frozenset(capabilities) for backend, capabilities in normalized.items()}


def _snapshot_backend_capability_mapping(
    value: Any,
) -> tuple[tuple[tuple[Any, Any], ...], tuple[str, str] | None]:
    actual_type = type(value)
    type_mro, failure = _static_type_mro(actual_type)
    if failure is not None:
        return (), ("backend_capabilities type could not be inspected safely", failure)
    # Pre-1.0 security boundary: accept nominal Mapping inheritance only.
    # ABC virtual-subclass checks can invoke attacker-controlled subclass hooks.
    if not any(candidate is dict or candidate is Mapping or candidate is MappingProxyType for candidate in type_mro):
        return (
            (),
            (
                "backend_capabilities must map backend ids to string collections",
                _safe_type_name(actual_type),
            ),
        )
    is_dict = any(candidate is dict for candidate in type_mro)
    try:
        source = iter(dict.items(value)) if is_dict else iter(value.items())
    except Exception as exc:
        return (), ("backend_capabilities cannot be inspected safely", _safe_type_name(type(exc)))

    entries: list[tuple[Any, Any]] = []
    while True:
        try:
            pair = next(source)
        except StopIteration:
            break
        except Exception as exc:
            return (), ("backend_capabilities cannot be inspected safely", _safe_type_name(type(exc)))
        if len(entries) >= MAX_PORTABLE_NODES - 1:
            return (), ("backend_capabilities contains too many entries", "mapping")
        try:
            backend, capabilities = pair
        except Exception as exc:
            return (), ("backend_capabilities entries cannot be inspected safely", _safe_type_name(type(exc)))
        entries.append((backend, capabilities))
    return tuple(entries), None


def _snapshot_backend_capability_collection(
    value: Any,
    *,
    remaining_nodes: int,
) -> tuple[tuple[Any, ...], tuple[str, str] | None]:
    actual_type = type(value)
    type_mro, failure = _static_type_mro(actual_type)
    if failure is not None:
        return (), ("capabilities type could not be inspected safely", failure)
    collection_kind: type[Any] | None = None
    for candidate in type_mro:
        if candidate is list or candidate is tuple or candidate is set or candidate is frozenset:
            collection_kind = candidate
            break
    if collection_kind is None:
        return (), ("capabilities must be a list, tuple, set, or frozenset of strings", _safe_type_name(actual_type))
    try:
        if collection_kind is list:
            source = list.__iter__(value)
        elif collection_kind is tuple:
            source = tuple.__iter__(value)
        elif collection_kind is set:
            source = set.__iter__(value)
        else:
            source = frozenset.__iter__(value)
    except Exception as exc:
        return (), ("capabilities cannot be inspected safely", _safe_type_name(type(exc)))

    items: list[Any] = []
    while True:
        try:
            item = next(source)
        except StopIteration:
            break
        except Exception as exc:
            return (), ("capabilities cannot be inspected safely", _safe_type_name(type(exc)))
        if len(items) >= remaining_nodes:
            return (), ("capabilities contains too many entries", "sequence")
        items.append(item)
    return tuple(items), None


def _detach_backend_capability_string(
    value: Any,
    *,
    mapping_key: bool,
) -> tuple[str | None, tuple[str, str, str | None] | None]:
    """Detach text already admitted by the shared backend text budget."""

    actual_type = type(value)
    if actual_type is str:
        nominal_string = True
        inspection_failure = None
    else:
        type_mro, inspection_failure = _static_type_mro(actual_type)
        nominal_string = inspection_failure is None and any(candidate is str for candidate in type_mro)
    if inspection_failure is not None or not nominal_string:
        value = None
        return (
            None,
            (
                "INVALID_BACKEND_CAPABILITIES",
                "backend capability text must be a string",
                inspection_failure or _safe_type_name(actual_type),
            ),
        )
    if actual_type is str:
        return value, None
    try:
        detached = str.__str__(value)
    except Exception as exc:
        return (
            None,
            (
                "INVALID_BACKEND_CAPABILITIES",
                "backend capability text could not be detached safely",
                _safe_type_name(type(exc)),
            ),
        )
    value = None
    if type(detached) is not str:
        return (
            None,
            (
                "INVALID_BACKEND_CAPABILITIES",
                "backend capability text could not be detached safely",
                _safe_type_name(type(detached)),
            ),
        )
    return detached, None


def _admit_backend_capability_string(
    value: Any,
    *,
    mapping_key: bool,
    path: str,
    text_budget: _TextBudget,
) -> tuple[str | None, tuple[str, str, str | None] | None]:
    """Classify, scan, detach, and occurrence-charge one capability string."""

    actual_type = type(value)
    if actual_type is str:
        nominal_string = True
        inspection_failure = None
    else:
        type_mro, inspection_failure = _static_type_mro(actual_type)
        nominal_string = inspection_failure is None and any(candidate is str for candidate in type_mro)
    if inspection_failure is not None or not nominal_string:
        value = None
        return (
            None,
            (
                "INVALID_BACKEND_CAPABILITIES",
                "backend capability text must be a string",
                inspection_failure or _safe_type_name(actual_type),
            ),
        )
    try:
        canonical = text_budget.canonicalize_and_admit(
            value,
            path=path,
            mapping_key=mapping_key,
        )
    except PortableValueError as exc:
        failure = (exc.code, exc.message, exc.actual)
        try:
            exc.__traceback__ = None
            exc.__cause__ = None
            exc.__context__ = None
        except BaseException:  # pragma: no cover - exact exception attributes
            pass
        value = None
        return None, failure
    value = None
    return _detach_backend_capability_string(canonical, mapping_key=mapping_key)


def _detach_portable_backend_override(
    value: Any,
) -> tuple[str | None, tuple[str, str, str | None] | None]:
    """Bound, detach, and validate one direct backend override before use."""

    actual_type = type(value)
    if actual_type is str:
        nominal_string = True
        inspection_failure = None
    else:
        type_mro, inspection_failure = _static_type_mro(actual_type)
        nominal_string = inspection_failure is None and any(candidate is str for candidate in type_mro)
    if inspection_failure is not None or not nominal_string:
        value = None
        return (
            None,
            (
                "INVALID_BACKEND",
                "backend override must be a portable string",
                inspection_failure or _safe_type_name(actual_type),
            ),
        )
    try:
        character_length = str.__len__(value)
    except Exception as exc:
        inspection_failure = _safe_type_name(type(exc))
        character_length = 0
    if inspection_failure is not None:
        value = None
        return (
            None,
            (
                "PORTABLE_VALUE_INSPECTION_FAILED",
                "backend override could not be inspected safely",
                inspection_failure,
            ),
        )
    if character_length > MAX_PORTABLE_STRING_BYTES:
        value = None
        return (
            None,
            (
                "PORTABLE_STRING_SIZE_EXCEEDED",
                f"portable strings may contain at most {MAX_PORTABLE_STRING_BYTES} UTF-8 bytes",
                "str",
            ),
        )
    if character_length > _MAX_BACKEND_ID_LENGTH:
        value = None
        return (
            None,
            (
                "INVALID_BACKEND",
                "backend override must be a lowercase provider id of at most 64 characters",
                "invalid-backend-id",
            ),
        )
    canonical: str | None = None
    failure: tuple[str, str, str | None] | None = None
    text_budget = _TextBudget()
    try:
        canonical = text_budget.canonicalize_and_admit(
            value,
            path="backend",
            mapping_key=False,
        )
    except PortableValueError as exc:
        if (
            type(exc) is PortableValueError
            and type(exc.code) is str
            and type(exc.message) is str
            and (exc.actual is None or type(exc.actual) is str)
        ):
            failure = (exc.code, exc.message, exc.actual)
        else:  # pragma: no cover - exact PortableValueError owns these fields
            failure = (
                "PORTABLE_VALUE_INSPECTION_FAILED",
                "backend override could not be inspected safely",
                "unavailable",
            )
        try:
            exc.__traceback__ = None
            exc.__cause__ = None
            exc.__context__ = None
        except BaseException:  # pragma: no cover - exact exception attributes
            pass
    except Exception as exc:
        failure = (
            "PORTABLE_VALUE_INSPECTION_FAILED",
            "backend override could not be inspected safely",
            _safe_type_name(type(exc)),
        )
    finally:
        text_budget.clear()
        value = None
    if failure is not None:
        canonical = None
        return None, failure
    # Backend identifiers are a small semantic discriminator, not arbitrary
    # portable text.  Bound the regex input and reject it before configuration
    # normalization or registry resolution can copy or echo attacker-sized data.
    if canonical is None or _BACKEND_RE.fullmatch(canonical) is None:
        canonical = None
        return (
            None,
            (
                "INVALID_BACKEND",
                "backend override must be a lowercase provider id of at most 64 characters",
                "invalid-backend-id",
            ),
        )
    return canonical, None


def _detach_portable_launch_profile_override(
    value: Any,
) -> tuple[str | None, tuple[str, str, str | None] | None]:
    """Bound and detach one direct launch-profile override before compilation."""

    actual_type = type(value)
    if actual_type is str:
        nominal_string = True
        inspection_failure = None
    else:
        type_mro, inspection_failure = _static_type_mro(actual_type)
        nominal_string = inspection_failure is None and any(candidate is str for candidate in type_mro)
    if inspection_failure is not None or not nominal_string:
        value = None
        return (
            None,
            (
                "INVALID_LAUNCH_PROFILE",
                "launch_profile override must be a portable string",
                inspection_failure or _safe_type_name(actual_type),
            ),
        )
    try:
        character_length = str.__len__(value)
    except Exception as exc:
        inspection_failure = _safe_type_name(type(exc))
        character_length = 0
    if inspection_failure is not None:
        value = None
        return (
            None,
            (
                "PORTABLE_VALUE_INSPECTION_FAILED",
                "launch_profile override could not be inspected safely",
                inspection_failure,
            ),
        )
    if character_length > _MAX_LAUNCH_PROFILE_LENGTH:
        value = None
        return (
            None,
            (
                "INVALID_LAUNCH_PROFILE",
                "launch_profile override must be visible, headless, or headless-physics",
                "invalid-launch-profile",
            ),
        )
    canonical: str | None = None
    failure: tuple[str, str, str | None] | None = None
    text_budget = _TextBudget()
    try:
        canonical = text_budget.canonicalize_and_admit(
            value,
            path="runtime.launch_profile",
            mapping_key=False,
        )
    except PortableValueError as exc:
        if (
            type(exc) is PortableValueError
            and type(exc.code) is str
            and type(exc.message) is str
            and (exc.actual is None or type(exc.actual) is str)
        ):
            failure = (exc.code, exc.message, exc.actual)
        else:  # pragma: no cover - exact PortableValueError owns these fields
            failure = (
                "PORTABLE_VALUE_INSPECTION_FAILED",
                "launch_profile override could not be inspected safely",
                "unavailable",
            )
        try:
            exc.__traceback__ = None
            exc.__cause__ = None
            exc.__context__ = None
        except BaseException:  # pragma: no cover - exact exception attributes
            pass
    except Exception as exc:
        failure = (
            "PORTABLE_VALUE_INSPECTION_FAILED",
            "launch_profile override could not be inspected safely",
            _safe_type_name(type(exc)),
        )
    finally:
        text_budget.clear()
        value = None
    if failure is not None:
        canonical = None
        return None, failure
    if canonical not in _LAUNCH_PROFILES:
        canonical = None
        return (
            None,
            (
                "INVALID_LAUNCH_PROFILE",
                "launch_profile override must be visible, headless, or headless-physics",
                "invalid-launch-profile",
            ),
        )
    return canonical, None


def _load_lock(path: str | Path) -> dict[str, Any]:
    lock_path, path_failure = _resolve_config_path(path)
    path = ""
    if path_failure is not None or lock_path is None:
        raise ConfigCompileError(
            [
                Diagnostic(
                    code="LOCK_READ_FAILED",
                    message="lock cannot be read safely",
                    path="<lock-path>",
                    actual=path_failure or "unavailable",
                )
            ]
        ) from None
    document_failure: TextDocumentError | None = None
    try:
        text = read_bounded_utf8_document(lock_path)
    except TextDocumentError as exc:
        document_failure = exc
        text = ""
    if document_failure is not None:
        code = (
            "LOCK_READ_FAILED"
            if document_failure.code in {"PORTABLE_DOCUMENT_INVALID_UTF8", "PORTABLE_DOCUMENT_READ_FAILED"}
            else document_failure.code
        )
        message = "lock cannot be read safely" if code == "LOCK_READ_FAILED" else document_failure.message
        raise ConfigCompileError(
            [
                Diagnostic(
                    code=code,
                    message=message,
                    path="<lock-path>" if code == "LOCK_READ_FAILED" else "",
                    location=SourceLocation(str(lock_path)),
                    actual=document_failure.actual,
                )
            ]
        )
    invalid_unicode_fallback = False
    try:
        parsed = _parse_bounded_config_text(
            text,
            config_format="yaml",
            source=str(lock_path),
        ).data
    except ConfigCompileError as exc:
        # Lock structural verification historically reports unsafe NUL/surrogate
        # fields at their versioned schema paths. Preserve that richer result;
        # the later portable-model check still rejects the value.
        if {item.code for item in exc.diagnostics} != {"PORTABLE_STRING_INVALID_UNICODE"}:
            raise
        parsed = _parse_bounded_yaml(text, source=str(lock_path)).data
        invalid_unicode_fallback = True
    if invalid_unicode_fallback:
        budget_failure: tuple[str, str, str, str | None] | None = None
        try:
            validate_portable_graph(
                parsed,
                allow_tuples=False,
                allow_dataclasses=False,
                _validate_unicode=False,
            )
        except PortableValueError as budget_error:
            budget_failure = (
                budget_error.code,
                budget_error.message,
                budget_error.path,
                budget_error.actual,
            )
        if budget_failure is not None:
            raise ConfigCompileError(
                [
                    Diagnostic(
                        code=budget_failure[0],
                        message=budget_failure[1],
                        path=budget_failure[2],
                        location=SourceLocation(str(lock_path)),
                        actual=budget_failure[3],
                    )
                ]
            )
    if parsed.get("schema") != LOCK_SCHEMA:
        raise ConfigCompileError(
            [
                Diagnostic(
                    code="UNSUPPORTED_LOCK_SCHEMA",
                    message=f"lock schema must be {LOCK_SCHEMA!r}",
                    path="schema",
                    actual=parsed.get("schema"),
                )
            ]
        )
    return parsed


__all__ = ("AUTHORING_SCHEMA", "EFFECTIVE_SCHEMA", "LOCK_SCHEMA", "ConfigCompiler")
