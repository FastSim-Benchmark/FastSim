"""Stable contracts implemented by independently installed FastSim plugins."""

from __future__ import annotations

import re
from collections.abc import Mapping
from dataclasses import dataclass
from enum import StrEnum
from types import MappingProxyType
from typing import Protocol, runtime_checkable

import fastsim.plan.immutable as _portable
from fastsim._visualization_contract import VISUALIZATION_SERVICE_ID, VISUALIZATION_SERVICE_KEY
from fastsim.api.checkpoint import CHECKPOINT_SERVICE_ID, CHECKPOINT_SERVICE_KEY
from fastsim.api.frames import FRAME_QUERY_SERVICE_ID, FRAME_QUERY_SERVICE_KEY
from fastsim.api.geometry import SCENE_GEOMETRY_SERVICE_ID, SCENE_GEOMETRY_SERVICE_KEY
from fastsim.api.planning import (
    PLANNING_CAPTURE_SERVICE_ID,
    PLANNING_CAPTURE_SERVICE_KEY,
)
from fastsim.api.recording import RECORD_SERVICE_IDS
from fastsim.api.scene import SCENE_QUERY_SERVICE_ID, SCENE_QUERY_SERVICE_KEY
from fastsim.plan import ExecutionPlan, FrozenDict, ImmutableValue, ResolvedComponent, ResourceRecord, freeze, thaw
from fastsim.runtime.fluid_emitter import FLUID_EMITTER_SERVICE_ID, FLUID_EMITTER_SERVICE_KEY
from fastsim.runtime.fluid_recording import (
    FLUID_AUDIT_SERVICE_ID,
    FLUID_AUDIT_SERVICE_KEY,
    FLUID_REPLAY_SERVICE_ID,
    FLUID_REPLAY_SERVICE_KEY,
)
from fastsim.runtime.media import MEDIA_SERVICE_ID, MEDIA_SERVICE_KEY
from fastsim.runtime.render_state import (
    RENDER_STATE_APPLY_SERVICE_ID,
    RENDER_STATE_APPLY_SERVICE_KEY,
    RENDER_STATE_CAPTURE_SERVICE_ID,
    RENDER_STATE_CAPTURE_SERVICE_KEY,
)
from fastsim.runtime.scene_command import SCENE_COMMAND_SERVICE_ID, SCENE_COMMAND_SERVICE_KEY

PLUGIN_API_VERSION = "fastsim-plugin-runtime/1"
_PLUGIN_ID = re.compile(r"^plugin://[a-z][a-z0-9_-]*(?:/[a-z][a-z0-9_-]*)+$")
_INSTANCE = re.compile(r"^[A-Za-z][A-Za-z0-9_-]*$")
_SHA256 = re.compile(r"^[0-9a-f]{64}$")
_SERVICE_NAME = re.compile(r"^[A-Za-z][A-Za-z0-9]*(?:[._:/-][A-Za-z0-9]+)*$")
_SERVICE_NAME_SEPARATOR = re.compile(r"[._:/-]+")
_SERVICE_NAME_LIMIT = 256
_TYPE_MRO_LIMIT = 256
_MAPPING_PROXY_TYPE = type(MappingProxyType({}))
_CAPTURE_FAILED = object()
_PLAN_PLUGIN_REQUIRED_FIELDS = frozenset(
    {
        "access",
        "bindings",
        "component",
        "config",
        "requirements",
        "role",
        "session",
    }
)
_PLAN_PLUGIN_OPTIONAL_FIELDS = frozenset({"configuration"})
_COMPONENT_FIELDS = frozenset({"identity", "manifest_sha256", "variant", "version"})
_PRIVATE_ARTIFACT_FIELDS = frozenset({"cache_hit", "format", "local_path", "requested_uri", "resolved_uri", "sha256"})
_PUBLIC_SERVICE_IDS = {
    "artifact.read": "fastsim.artifact.read@1",
    "control": "fastsim.control@1",
    "control.targets": "fastsim.control.targets@1",
    CHECKPOINT_SERVICE_KEY: CHECKPOINT_SERVICE_ID,
    "event.publish": "fastsim.event.publish@1",
    FLUID_EMITTER_SERVICE_KEY: FLUID_EMITTER_SERVICE_ID,
    FLUID_AUDIT_SERVICE_KEY: FLUID_AUDIT_SERVICE_ID,
    FLUID_REPLAY_SERVICE_KEY: FLUID_REPLAY_SERVICE_ID,
    FRAME_QUERY_SERVICE_KEY: FRAME_QUERY_SERVICE_ID,
    "observations": "fastsim.observations@1",
    MEDIA_SERVICE_KEY: MEDIA_SERVICE_ID,
    RENDER_STATE_APPLY_SERVICE_KEY: RENDER_STATE_APPLY_SERVICE_ID,
    RENDER_STATE_CAPTURE_SERVICE_KEY: RENDER_STATE_CAPTURE_SERVICE_ID,
    PLANNING_CAPTURE_SERVICE_KEY: PLANNING_CAPTURE_SERVICE_ID,
    "run.info": "fastsim.run.info@1",
    SCENE_GEOMETRY_SERVICE_KEY: SCENE_GEOMETRY_SERVICE_ID,
    SCENE_COMMAND_SERVICE_KEY: SCENE_COMMAND_SERVICE_ID,
    SCENE_QUERY_SERVICE_KEY: SCENE_QUERY_SERVICE_ID,
    VISUALIZATION_SERVICE_KEY: VISUALIZATION_SERVICE_ID,
    "scenario.read": "fastsim.scenario.read@1",
    **RECORD_SERVICE_IDS,
}
PLUGIN_PUBLIC_SERVICE_KEYS = frozenset(_PUBLIC_SERVICE_IDS)

# These words identify objects whose public protocols intentionally remain on
# the composition-root side of PluginServices.  Match case-insensitively and
# inside compact spellings so punctuation or CamelCase cannot turn a reserved
# capability into an apparently unrelated alias.
_RESERVED_SERVICE_MARKERS = frozenset(
    {
        "authority",
        "backend",
        "provider",
        "session",
        "world",
    }
)
_RESERVED_SERVICE_PHRASES = frozenset(
    {
        "nativehandle",
        "runtimebackend",
        "submitauthority",
    }
)


class PluginContractError(ValueError):
    """An installed runtime plugin does not match the compiled contract."""


class PluginServiceUnavailableError(PluginContractError):
    """A public-service catalog lookup was outside the immutable grant."""

    def __init__(self, requested_service: object, available: tuple[str, ...]) -> None:
        requested_name = _detached_builtin_string(requested_service)
        valid_name = (
            requested_name is not None
            and len(requested_name) <= _SERVICE_NAME_LIMIT
            and _SERVICE_NAME.fullmatch(requested_name) is not None
        )
        canonical = requested_name if valid_name else "<invalid>"
        self.code = "SERVICE_ACCESS_DENIED"
        message = f"plugin service {canonical!r} is unavailable; available: {', '.join(available) or '<none>'}"
        self.message = message[:1024]
        self.service_id = _PUBLIC_SERVICE_IDS.get(canonical, "fastsim.plugin-services@1")
        self.run_id = None
        self.generation = None
        self.requested_service = canonical
        super().__init__(self.message)
        self.__cause__ = None
        self.__context__ = None


class PluginStopReason(StrEnum):
    """Portable reason supplied when a managed plugin is stopped."""

    COMPLETED = "completed"
    FAILED = "failed"
    RUNTIME_STOPPED = "runtime_stopped"
    SUPERSEDED = "superseded"


@dataclass(frozen=True, slots=True)
class PluginFactoryDescriptor:
    """Identity and compatibility metadata published by a runtime factory."""

    plugin_id: str
    plugin_version: str
    api_version: str = PLUGIN_API_VERSION

    def __post_init__(self) -> None:
        plugin_id = _detached_builtin_string(self.plugin_id)
        plugin_version = _detached_builtin_string(self.plugin_version)
        api_version = _detached_builtin_string(self.api_version)
        if plugin_id is None or _PLUGIN_ID.fullmatch(plugin_id) is None:
            raise PluginContractError("plugin factory id must be a canonical plugin:// identity")
        if plugin_version is None or not plugin_version.strip():
            raise PluginContractError("plugin factory version must be non-empty")
        if api_version != PLUGIN_API_VERSION:
            raise PluginContractError(f"plugin factory API must be {PLUGIN_API_VERSION!r}")
        object.__setattr__(self, "plugin_id", plugin_id)
        object.__setattr__(self, "plugin_version", plugin_version)
        object.__setattr__(self, "api_version", api_version)


@dataclass(frozen=True, slots=True)
class PluginBinding:
    """One immutable plugin instance extracted from an ExecutionPlan."""

    instance: str
    component: FrozenDict[str, ImmutableValue]
    role: str
    requirements: FrozenDict[str, ImmutableValue]
    bindings: FrozenDict[str, ImmutableValue]
    access: FrozenDict[str, ImmutableValue]
    session: FrozenDict[str, ImmutableValue]
    config: FrozenDict[str, ImmutableValue]

    def __post_init__(self) -> None:
        instance = _detached_builtin_string(self.instance)
        if instance is None or _INSTANCE.fullmatch(instance) is None:
            raise PluginContractError("plugin instance name is invalid")
        object.__setattr__(self, "instance", instance)

        component = _canonical_binding_mapping(self.component)
        if component is None:
            raise PluginContractError("plugin component must be deeply immutable")
        object.__setattr__(self, "component", component)
        component_fields = frozenset(self.component)
        if component_fields != _COMPONENT_FIELDS:
            missing = ", ".join(sorted(_COMPONENT_FIELDS - component_fields)) or "<none>"
            unexpected = ", ".join(sorted(component_fields - _COMPONENT_FIELDS)) or "<none>"
            raise PluginContractError(
                f"plugin component has invalid identity fields; missing: {missing}; unexpected: {unexpected}"
            )
        identity = self.component.get("identity")
        version = self.component.get("version")
        manifest_sha256 = self.component.get("manifest_sha256")
        variant = self.component.get("variant")
        if not all(type(value) is str for value in (identity, version, manifest_sha256, variant)):
            raise PluginContractError("plugin component has incomplete identity metadata")
        assert isinstance(identity, str)
        assert isinstance(version, str)
        assert isinstance(manifest_sha256, str)
        assert isinstance(variant, str)
        PluginFactoryDescriptor(identity, version)
        if _SHA256.fullmatch(manifest_sha256) is None:
            raise PluginContractError("plugin manifest digest must match lowercase [0-9a-f]{64}")
        if not variant:
            raise PluginContractError("plugin variant must be non-empty")
        role = _detached_builtin_string(self.role)
        if role not in {
            "control_producer",
            "data_consumer",
            "extension",
            "interface",
        }:
            raise PluginContractError("plugin role is invalid")
        assert role is not None
        object.__setattr__(self, "role", role)
        for name, value in (
            ("requirements", self.requirements),
            ("bindings", self.bindings),
            ("access", self.access),
            ("session", self.session),
            ("config", self.config),
        ):
            canonical = _canonical_binding_mapping(value)
            if canonical is None:
                raise PluginContractError(f"plugin {name} must be deeply immutable")
            object.__setattr__(self, name, canonical)

    @property
    def plugin_id(self) -> str:
        value = self.component["identity"]
        assert type(value) is str
        return value

    @property
    def plugin_version(self) -> str:
        value = self.component["version"]
        assert type(value) is str
        return value

    @property
    def manifest_sha256(self) -> str:
        value = self.component["manifest_sha256"]
        assert type(value) is str
        return value

    @property
    def variant(self) -> str:
        value = self.component["variant"]
        assert type(value) is str
        return value

    @classmethod
    def from_plan(cls, plan: ExecutionPlan, instance: str) -> PluginBinding:
        """Read a binding without exposing another plugin's private config."""

        if type(plan) is not ExecutionPlan:
            raise TypeError("plugin binding requires an ExecutionPlan")
        instance = _detached_builtin_string(instance)
        if instance is None or _INSTANCE.fullmatch(instance) is None:
            raise PluginContractError("plugin instance name is invalid")
        plugin_items = _frozendict_items_if_consistent(plan.plugins, enforce_portable_key_budget=True)
        if plugin_items is None:
            raise PluginContractError("execution plan plugin catalog is invalid")
        plugin_records = dict(plugin_items)
        raw = plugin_records.get(instance)
        if type(raw) is not FrozenDict:
            available = ", ".join(sorted(plugin_records)) or "<none>"
            raise PluginContractError(f"unknown plugin instance {instance!r}; available: {available}")
        raw_items = _frozendict_items_if_consistent(raw)
        if raw_items is None:
            raise PluginContractError(f"plugin instance {instance!r} has an invalid compiled contract")
        raw_values = dict(raw_items)
        fields = frozenset(raw_values)
        missing_fields = _PLAN_PLUGIN_REQUIRED_FIELDS - fields
        unexpected_fields = fields - _PLAN_PLUGIN_REQUIRED_FIELDS - _PLAN_PLUGIN_OPTIONAL_FIELDS
        if missing_fields or unexpected_fields:
            missing = ", ".join(sorted(missing_fields)) or "<none>"
            unexpected = ", ".join(sorted(unexpected_fields)) or "<none>"
            raise PluginContractError(
                f"plugin instance {instance!r} must contain the fixed compiled contract; "
                f"missing: {missing}; unexpected: {unexpected}"
            )
        if "configuration" in raw_values:
            # ``configuration`` is a compiler/lock-verifier join used to prove
            # the exact preset and nested component selections that produced
            # private ``config``.  Admit it through the same detached portable
            # mapping boundary as runtime-visible blocks, then deliberately
            # discard it: factories and PluginRuntimeContext receive only the
            # expanded private ``config`` mapping.
            configuration = _canonical_binding_mapping(raw_values["configuration"])
            if configuration is None:
                raise PluginContractError(
                    f"plugin instance {instance!r} compiled configuration block must be deeply immutable"
                )
        component = _canonical_binding_mapping(raw_values.get("component"))
        if component is None:
            raise PluginContractError(f"plugin instance {instance!r} has an invalid compiled component identity")
        requirements = _canonical_binding_mapping(raw_values.get("requirements"))
        bindings = _canonical_binding_mapping(raw_values.get("bindings"))
        access = _canonical_binding_mapping(raw_values.get("access"))
        session = _canonical_binding_mapping(raw_values.get("session"))
        config = _canonical_binding_mapping(raw_values.get("config"))
        blocks = {
            "requirements": requirements,
            "bindings": bindings,
            "access": access,
            "session": session,
            "config": config,
        }
        for name, value in blocks.items():
            if value is None:
                raise PluginContractError(
                    f"plugin instance {instance!r} compiled {name} block must be deeply immutable"
                )
        role = _detached_builtin_string(raw_values.get("role"))
        if role is None:
            raise PluginContractError(f"plugin instance {instance!r} has invalid role metadata")
        assert requirements is not None
        assert bindings is not None
        assert access is not None
        assert session is not None
        assert config is not None
        requirements, config = _project_artifact_binding(
            plan,
            instance=instance,
            component=component,
            requirements=requirements,
            config=config,
        )
        return cls(
            instance=instance,
            component=component,
            role=role,
            requirements=requirements,
            bindings=bindings,
            access=access,
            session=session,
            config=config,
        )


def _project_artifact_binding(
    plan: ExecutionPlan,
    *,
    instance: str,
    component: FrozenDict[str, ImmutableValue],
    requirements: FrozenDict[str, ImmutableValue],
    config: FrozenDict[str, ImmutableValue],
) -> tuple[FrozenDict[str, ImmutableValue], FrozenDict[str, ImmutableValue]]:
    artifacts = requirements.get("artifacts")
    if artifacts is None:
        return requirements, config
    if not isinstance(artifacts, FrozenDict):
        raise PluginContractError(f"plugin instance {instance!r} has invalid compiled artifact requirements")
    if not artifacts:
        return requirements, config

    projected_artifacts: dict[str, dict[str, object]] = {}
    for artifact_id, record in sorted(artifacts.items()):
        if (
            type(artifact_id) is not str
            or not isinstance(record, FrozenDict)
            or frozenset(record) != _PRIVATE_ARTIFACT_FIELDS
        ):
            raise PluginContractError(f"plugin instance {instance!r} has an invalid compiled artifact record")
        artifact_format = record.get("format")
        sha256 = record.get("sha256")
        if type(artifact_format) is not str or type(sha256) is not str or _SHA256.fullmatch(sha256) is None:
            raise PluginContractError(f"plugin instance {instance!r} has invalid artifact metadata")
        projected_artifacts[artifact_id] = {"format": artifact_format, "sha256": sha256}

    projected_requirements = thaw(requirements)
    projected_requirements["artifacts"] = projected_artifacts
    projected_config = thaw(config)
    selectors = _artifact_selectors_for_component(plan, instance=instance, component=component)
    for artifact_id in projected_artifacts:
        selector = selectors.get(artifact_id)
        if not isinstance(selector, FrozenDict):
            raise PluginContractError(
                f"plugin instance {instance!r} has no compiled selector for artifact {artifact_id!r}"
            )
        uri_path = selector.get("uri")
        if type(uri_path) is not str or not _replace_config_uri(
            projected_config,
            uri_path,
            f"artifact://{artifact_id}",
        ):
            raise PluginContractError(
                f"plugin instance {instance!r} artifact {artifact_id!r} URI selector does not match config"
            )

    frozen_requirements = freeze(projected_requirements)
    frozen_config = freeze(projected_config)
    if not isinstance(frozen_requirements, FrozenDict) or not isinstance(frozen_config, FrozenDict):
        raise PluginContractError(f"plugin instance {instance!r} artifact projection is not immutable")
    return frozen_requirements, frozen_config


def _artifact_selectors_for_component(
    plan: ExecutionPlan,
    *,
    instance: str,
    component: FrozenDict[str, ImmutableValue],
) -> FrozenDict[str, ImmutableValue]:
    identity = component.get("identity")
    version = component.get("version")
    variant = component.get("variant")
    manifest_sha256 = component.get("manifest_sha256")
    catalog = _component_artifact_catalog(plan.components)
    if catalog is None:
        raise PluginContractError(f"plugin instance {instance!r} resolved component catalog is invalid")
    matches = tuple(
        semantics
        for candidate_identity, candidate_version, candidate_variant, candidate_manifest, semantics in catalog
        if (candidate_identity, candidate_version, candidate_variant, candidate_manifest)
        == (identity, version, variant, manifest_sha256)
    )
    if len(matches) != 1:
        raise PluginContractError(
            f"plugin instance {instance!r} artifact contract requires one exact resolved component"
        )
    plugin = matches[0].get("plugin")
    if type(plugin) is not FrozenDict:
        raise PluginContractError(f"plugin instance {instance!r} resolved component has no plugin semantics")
    artifacts = plugin.get("artifacts")
    if type(artifacts) is not FrozenDict:
        raise PluginContractError(f"plugin instance {instance!r} resolved component has no artifact selectors")
    return artifacts


def _component_artifact_catalog(
    components: object,
) -> tuple[tuple[str, str, str, str, FrozenDict[str, ImmutableValue]], ...] | None:
    """Capture and centrally budget the exact component facts used by projection."""

    if type(components) is not tuple or tuple.__len__(components) >= _portable.MAX_PORTABLE_NODES:
        return None
    capture_budget = [1]
    captured_components: list[dict[str, object]] = []
    try:
        for component in tuple.__iter__(components):
            if type(component) is not ResolvedComponent:
                return None
            requested = object.__getattribute__(component, "requested")
            identity = object.__getattribute__(component, "identity")
            version = object.__getattribute__(component, "version")
            kind = object.__getattribute__(component, "kind")
            manifest_sha256 = object.__getattribute__(component, "manifest_sha256")
            manifest_source = object.__getattribute__(component, "manifest_source")
            variant = object.__getattribute__(component, "variant")
            capabilities = object.__getattribute__(component, "capabilities")
            requires = object.__getattribute__(component, "requires")
            semantics_source = object.__getattribute__(component, "semantics")
            defaults_source = object.__getattribute__(component, "defaults")
            schema_source = object.__getattribute__(component, "config_schema")
            resources = object.__getattribute__(component, "resources")
            if (
                any(
                    type(value) is not str
                    for value in (requested, identity, version, kind, manifest_sha256, manifest_source, variant)
                )
                or _SHA256.fullmatch(manifest_sha256) is None
                or not _exact_string_tuple(capabilities)
                or not _exact_string_tuple(requires)
                or type(resources) is not tuple
                or tuple.__len__(resources) >= _portable.MAX_PORTABLE_NODES
            ):
                return None

            # Capture caller-owned FrozenDict representations once.  The
            # resulting built-in graph is the only representation used by the
            # central portable transform below.
            captured_fields: dict[str, object] = {}
            for field, source in (
                ("requested", requested),
                ("identity", identity),
                ("version", version),
                ("kind", kind),
                ("manifest_sha256", manifest_sha256),
                ("manifest_source", manifest_source),
                ("variant", variant),
                ("capabilities", capabilities),
                ("requires", requires),
                ("semantics", semantics_source),
                ("defaults", defaults_source),
                ("config_schema", schema_source),
            ):
                captured = _capture_binding_value(
                    source,
                    depth=2,
                    active=set(),
                    budget=capture_budget,
                )
                if captured is _CAPTURE_FAILED:
                    return None
                captured_fields[field] = captured
            if any(type(captured_fields[field]) is not dict for field in ("semantics", "defaults", "config_schema")):
                return None

            captured_resources: list[dict[str, object]] = []
            capture_budget[0] += 1  # resources tuple
            if capture_budget[0] > _portable.MAX_PORTABLE_NODES:
                return None
            for resource in tuple.__iter__(resources):
                captured_resource = _capture_resource_record(resource, budget=capture_budget)
                if captured_resource is None:
                    return None
                captured_resources.append(captured_resource)

            capture_budget[0] += 1  # component mapping
            if capture_budget[0] > _portable.MAX_PORTABLE_NODES:
                return None
            captured_components.append(
                {
                    **captured_fields,
                    "resources": tuple(captured_resources),
                }
            )

        # One central V7 traversal shares node, depth, per-key, per-string,
        # Unicode and aggregate-text budgets across the whole component
        # catalog. It also creates the owned representation returned below.
        frozen_catalog = freeze(tuple(captured_components))
    except Exception:
        return None

    if type(frozen_catalog) is not tuple:
        return None
    catalog: list[tuple[str, str, str, str, FrozenDict[str, ImmutableValue]]] = []
    for record in tuple.__iter__(frozen_catalog):
        if type(record) is not FrozenDict:
            return None
        identity = record.get("identity")
        version = record.get("version")
        variant = record.get("variant")
        manifest_sha256 = record.get("manifest_sha256")
        semantics = record.get("semantics")
        if (
            type(identity) is not str
            or type(version) is not str
            or type(variant) is not str
            or type(manifest_sha256) is not str
            or type(semantics) is not FrozenDict
        ):
            return None
        catalog.append((identity, version, variant, manifest_sha256, semantics))
    return tuple(catalog)


def _exact_string_tuple(value: object) -> bool:
    return (
        type(value) is tuple
        and tuple.__len__(value) < _portable.MAX_PORTABLE_NODES
        and all(type(item) is str for item in tuple.__iter__(value))
    )


def _capture_resource_record(value: object, *, budget: list[int]) -> dict[str, object] | None:
    if type(value) is not ResourceRecord:
        return None
    try:
        result = {
            field: object.__getattribute__(value, field)
            for field in (
                "name",
                "role",
                "format",
                "requested_uri",
                "resolved_uri",
                "local_path",
                "sha256",
            )
        }
        result["cache_hit"] = object.__getattribute__(value, "cache_hit")
        result["dependencies"] = object.__getattribute__(value, "dependencies")
        if (
            any(type(result[field]) is not str for field in result if field not in {"cache_hit", "dependencies"})
            or _SHA256.fullmatch(result["sha256"]) is None
            or type(result["cache_hit"]) is not bool
            or not _exact_string_tuple(result["dependencies"])
        ):
            return None
        budget[0] += 1  # resource mapping
        if budget[0] > _portable.MAX_PORTABLE_NODES:
            return None
        for item in result.values():
            captured = _capture_binding_value(item, depth=4, active=set(), budget=budget)
            if captured is _CAPTURE_FAILED:
                return None
    except Exception:
        return None
    return result


def _replace_config_uri(config: dict[str, object], dotted_path: str, replacement: str) -> bool:
    if not dotted_path or "*" in dotted_path:
        return False
    current: object = config
    parts = dotted_path.split(".")
    if any(not segment for segment in parts):
        return False
    for segment in parts[:-1]:
        if not isinstance(current, dict) or segment not in current:
            return False
        current = current[segment]
    if isinstance(current, dict) and parts[-1] in current:
        current[parts[-1]] = replacement
        return True
    return False


def _detached_builtin_string(value: object) -> str | None:
    if not _type_mro_contains(type(value), str):
        return None
    try:
        detached = value if type(value) is str else str.__str__(value)
    except Exception:
        return None
    return detached if type(detached) is str else None


def _canonical_binding_mapping(value: object) -> FrozenDict[str, ImmutableValue] | None:
    """Create the one owned representation that a plugin is allowed to read."""

    budget = [0]
    captured = _capture_binding_value(value, depth=0, active=set(), budget=budget)
    if type(captured) is not dict:
        return None
    try:
        canonical = freeze(captured)
    except Exception:
        return None
    return canonical if type(canonical) is FrozenDict else None


def _capture_binding_value(
    value: object,
    *,
    depth: int,
    active: set[int],
    budget: list[int],
) -> object:
    """Copy exact immutable containers without re-reading caller storage."""

    budget[0] += 1
    if depth > _portable.MAX_PORTABLE_DEPTH or budget[0] > _portable.MAX_PORTABLE_NODES:
        return _CAPTURE_FAILED
    value_type = type(value)
    if value is None or value_type is bool or value_type in {str, int, float}:
        return value
    scalar_base: type | None = None
    for candidate in (str, int, float):
        if _type_mro_contains(value_type, candidate):
            scalar_base = candidate
            break
    if scalar_base is not None:
        try:
            if scalar_base is str:
                detached = str.__str__(value)
            elif scalar_base is int:
                detached = int.__index__(value)
            else:
                detached = float.__float__(value)
        except Exception:
            return _CAPTURE_FAILED
        return detached if type(detached) is scalar_base else _CAPTURE_FAILED
    if value_type not in {tuple, FrozenDict}:
        return _CAPTURE_FAILED

    identity = id(value)
    if identity in active:
        return _CAPTURE_FAILED
    active.add(identity)
    try:
        if value_type is tuple:
            result_items: list[object] = []
            for item in tuple.__iter__(value):
                captured = _capture_binding_value(item, depth=depth + 1, active=active, budget=budget)
                if captured is _CAPTURE_FAILED:
                    return _CAPTURE_FAILED
                result_items.append(captured)
            return tuple(result_items)

        items = _frozendict_items_if_consistent(value)
        if items is None:
            return _CAPTURE_FAILED
        result_mapping: dict[str, object] = {}
        for key, item in tuple.__iter__(items):
            captured = _capture_binding_value(item, depth=depth + 1, active=active, budget=budget)
            if captured is _CAPTURE_FAILED:
                return _CAPTURE_FAILED
            result_mapping[key] = captured
        return result_mapping
    except Exception:
        return _CAPTURE_FAILED
    finally:
        active.remove(identity)


def _frozendict_items_if_consistent(
    value: object,
    *,
    enforce_portable_key_budget: bool = False,
) -> tuple[tuple[str, object], ...] | None:
    if type(value) is not FrozenDict:
        return None
    try:
        items = object.__getattribute__(value, "_items")
        mapping = object.__getattribute__(value, "_mapping")
        if (
            type(items) is not tuple
            or type(mapping) is not _MAPPING_PROXY_TYPE
            or tuple.__len__(items) >= _portable.MAX_PORTABLE_NODES
        ):
            return None
        if tuple.__len__(items) != len(mapping):
            return None
        previous_key: str | None = None
        for pair in tuple.__iter__(items):
            if type(pair) is not tuple or tuple.__len__(pair) != 2:
                return None
            key, item = pair
            if type(key) is not str:
                return None
            if "\x00" in key or any(0xD800 <= ord(character) <= 0xDFFF for character in key):
                return None
            # FrozenDict.__init__ stores exact string keys in strictly sorted
            # order.  Requiring that invariant before any conversion prevents
            # a forged mappingproxy from making duplicate or reordered private
            # items appear like a constructor-produced snapshot.
            if previous_key is not None and key <= previous_key:
                return None
            if mapping[key] is not item:
                return None
            previous_key = key
        if object.__getattribute__(value, "_items") is not items:
            return None
        if object.__getattribute__(value, "_mapping") is not mapping:
            return None
        if enforce_portable_key_budget:
            # Validate every catalog key from the captured tuple with the same
            # V7 mapping-key and aggregate-text budget implementation used by
            # portable values. Values remain deliberately uninspected so an
            # unselected plugin record cannot execute caller protocols. Other
            # mappings are validated once when their captured graph is frozen.
            portable_keys = freeze({key: None for key, _ in tuple.__iter__(items)})
            if type(portable_keys) is not FrozenDict or tuple(portable_keys) != tuple(key for key, _ in items):
                return None
        if object.__getattribute__(value, "_items") is not items:
            return None
        if object.__getattribute__(value, "_mapping") is not mapping:
            return None
    except Exception:
        return None
    return items


def _type_mro_contains(actual_type: type, base_type: type) -> bool:
    try:
        actual_mro = type.mro(actual_type)
    except Exception:
        return False
    if type(actual_mro) is not list or list.__len__(actual_mro) > _TYPE_MRO_LIMIT:
        return False
    return any(list.__getitem__(actual_mro, index) is base_type for index in range(list.__len__(actual_mro)))


@runtime_checkable
class PluginService(Protocol):
    """Marker shared by capability-limited services exposed to plugins."""

    @property
    def service_id(self) -> str: ...


class PluginServices:
    """Immutable public-service catalog; it has no backend escape hatch."""

    __slots__ = ("_services",)

    def __init__(self, services: Mapping[str, PluginService] = ()) -> None:
        values = dict(services)
        for name, service in values.items():
            _validate_plugin_service_name(name)
            if not isinstance(service, PluginService):
                raise PluginContractError(f"plugin service {name!r} does not implement PluginService")
        self._services = MappingProxyType(values)

    def require(self, name: str) -> PluginService:
        requested_name = name if type(name) is str else _detached_builtin_string(name)
        # Do not retain a caller-owned string subtype or hostile object in the
        # public rejection traceback. Only the detached exact string reaches
        # the immutable catalog lookup.
        name = ""
        try:
            if requested_name is not None:
                return self._services[requested_name]
        except (KeyError, TypeError):
            pass
        # Construct and raise only after the private lookup handler has exited;
        # otherwise Python installs that failure as this error's __context__.
        raise PluginServiceUnavailableError(requested_name, tuple(sorted(self._services))) from None

    def __iter__(self):
        return iter(self._services)


def _validate_plugin_service_name(name: object) -> None:
    if not isinstance(name, str) or not name or len(name) > _SERVICE_NAME_LIMIT:
        raise PluginContractError("plugin service names must be non-empty strings")
    if _SERVICE_NAME.fullmatch(name) is None:
        raise PluginContractError(
            "plugin service names must be stable ASCII identifiers separated only by '.', '_', ':', '/', or '-'"
        )

    folded = name.casefold()
    words = tuple(part for part in _SERVICE_NAME_SEPARATOR.split(folded) if part)
    compact = "".join(words)
    reserved = sorted(
        marker for marker in (*_RESERVED_SERVICE_MARKERS, *_RESERVED_SERVICE_PHRASES) if marker in compact
    )
    if reserved:
        markers = ", ".join(reserved)
        raise PluginContractError(
            f"privileged or backend-affine service name {name!r} cannot be exposed to a plugin "
            f"(reserved marker: {markers})"
        )


@dataclass(frozen=True, slots=True)
class PluginRuntimeContext:
    """Context passed to one plugin instance during managed preparation."""

    run_id: str
    plan_digest: str
    binding: PluginBinding
    services: PluginServices

    def __post_init__(self) -> None:
        if not isinstance(self.run_id, str) or not self.run_id:
            raise PluginContractError("plugin context run_id must be non-empty")
        if not isinstance(self.plan_digest, str) or len(self.plan_digest) != 64:
            raise PluginContractError("plugin context plan_digest must be SHA-256")
        if not isinstance(self.binding, PluginBinding) or not isinstance(self.services, PluginServices):
            raise PluginContractError("plugin context requires canonical binding and services")


@runtime_checkable
class RuntimePlugin(Protocol):
    """Managed asynchronous lifecycle implemented by a plugin instance."""

    async def prepare(self, context: PluginRuntimeContext) -> None: ...

    async def start(self) -> None: ...

    async def stop(self, reason: PluginStopReason) -> None: ...

    async def close(self) -> None: ...


@runtime_checkable
class PluginFactory(Protocol):
    """Installed factory published through the `fastsim.plugins` entry point."""

    @property
    def descriptor(self) -> PluginFactoryDescriptor: ...

    def create(self, binding: PluginBinding) -> RuntimePlugin: ...


__all__ = (
    "PLUGIN_API_VERSION",
    "PluginBinding",
    "PluginContractError",
    "PluginFactory",
    "PluginFactoryDescriptor",
    "PluginRuntimeContext",
    "PluginService",
    "PluginServiceUnavailableError",
    "PluginServices",
    "PluginStopReason",
    "RuntimePlugin",
)
