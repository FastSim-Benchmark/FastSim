"""Compile the five-block Plugin authoring contract.

The compiler deliberately keeps the five authoring blocks separate:

``bindings`` selects scene entities, ``access`` narrows capabilities,
``session`` contains core-owned runtime policy, and ``config`` remains private
to the plugin.  This module compiles only the first three; private config is
validated against the component manifest by :mod:`fastsim.config.compiler`.
"""

from __future__ import annotations

import copy
import math
import re
from collections.abc import Iterable, Mapping
from typing import Any

from fastsim.diagnostics import Diagnostic
from fastsim.plan import ResolvedComponent, thaw
from fastsim.plan._recording_capture import (
    RECORDING_CAPTURE_SERVICE_KEYS as PLUGIN_RECORDING_SOURCE_SERVICE_KEYS,
)
from fastsim.plan.immutable import _safe_type_name

from .config_components import compile_plugin_configuration_declaration

_PLUGIN_ROLES = {"control_producer", "data_consumer", "extension", "interface"}
_PLUGIN_SEMANTIC_FIELDS = {
    "artifacts",
    "bindings",
    "control",
    "role",
    "runtime",
    "observation_demand",
    "media_demand",
    "recording_sources",
    "scenario_inputs",
    "services",
    "session",
    "configuration",
}
_PLUGIN_RUNTIME_FIELDS = {
    "api_version",
    "distribution",
    "distribution_version",
    "entry_point",
    "value",
}
_DYNAMIC_BINDING_FIELDS = {"allowed_entity_kinds", "implicit", "mode"}
_SERVICE_DECLARATION_FIELDS = {"optional", "required"}
_CONTROL_DECLARATION_FIELDS = {"target_discovery"}
_OBSERVATION_DEMAND_FIELDS = {"expansion", "selectors"}
_OBSERVATION_DEMAND_EXPANSION_FIELDS = {"selector", "values"}
_OBSERVATION_DEMAND_EXPANSIONS = frozenset({"all_numeric_scene_channels", "none"})
_MEDIA_DEMAND_FIELDS = {
    "collection",
    "source",
    "encoding",
    "quality",
    "required",
    "default_encoding",
    "default_quality",
}
# Kept private so old helpers remain import-safe while the v1 contract is
# rejected at the Registry boundary.
_BINDING_SPEC_FIELDS = {"default", "kinds", "required"}
_ACCESS_DECLARATION_FIELDS = {"allowed", "defaults", "selectors"}
_ACCESS_FIELDS = {"services", "control", "observe", "planning"}
_ACCESS_SELECTOR_FIELDS = {"control", "observe"}
_CONTROL_SELECTOR_FIELDS = {"binding", "group"}
_ARTIFACT_SELECTOR_FIELDS = {"format", "required", "sha256", "uri"}
_SESSION_FIELDS = {"freshness", "lease", "heartbeat"}
_FRESHNESS_FIELDS = {"max_observation_age_sim_s"}
_TIMEOUT_FIELDS = {"timeout_s"}
_CONTROLLABLE_KINDS = frozenset({"articulation", "robot"})
_ENTITY_GROUPS_BY_KIND = {
    "articulation": "articulations",
    "deformable": "deformables",
    "environment": "environment",
    "fluid": "fluids",
    "light": "lights",
    "object": "objects",
    "robot": "robots",
    "sensor": "sensors",
}
_ENTITY_KINDS = frozenset(_ENTITY_GROUPS_BY_KIND)
_IDENTIFIER_RE = re.compile(r"^[A-Za-z][A-Za-z0-9_-]*$")
_SCOPE_NAME_RE = re.compile(r"^[A-Za-z][A-Za-z0-9]*(?:[._:/-][A-Za-z0-9]+)*$")
_PLUGIN_IDENTITY_RE = re.compile(r"^plugin://[a-z][a-z0-9_-]*(?:/[a-z][a-z0-9_-]*)+$")
_ENTRY_POINT_RE = re.compile(r"^[A-Za-z](?:[A-Za-z0-9._-]*[A-Za-z0-9])?$")
_ENTRY_POINT_VALUE_RE = re.compile(
    r"^[A-Za-z_][A-Za-z0-9_]*(?:\.[A-Za-z_][A-Za-z0-9_]*)*:"
    r"[A-Za-z_][A-Za-z0-9_]*(?:\.[A-Za-z_][A-Za-z0-9_]*)*$"
)
_DISTRIBUTION_RE = re.compile(r"^[A-Za-z0-9](?:[A-Za-z0-9._-]*[A-Za-z0-9])?$")
_DISTRIBUTION_VERSION_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9.!+_-]*$")
_ARTIFACT_FORMAT_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9+._-]*$")
_NUMERIC_OBSERVATION_DTYPE_RE = re.compile(r"^(?:bool|u?int(?:8|16|32|64)|float(?:16|32|64))$")
_PLUGIN_RUNTIME_API_VERSION = "fastsim-plugin-runtime/1"
_SCENARIO_INPUT_SECTIONS = ("scene", "behavior", "evaluation")
_SCENARIO_INPUT_MODES = frozenset({"required", "optional", "none"})
_SCENARIO_READ_SERVICE_KEY = "scenario.read"
_PLANNING_CAPTURE_CONTROL_SERVICES = frozenset({"control", "control.targets"})
PLUGIN_PUBLIC_SERVICE_KEYS = frozenset(
    {
        "artifact.read",
        "control",
        "control.targets",
        "checkpoint",
        "event.publish",
        "fluid.emitters",
        "fluid.audit",
        "fluid.replay",
        "frame.query",
        "observations",
        "media",
        "render.state.apply",
        "render.state.capture",
        "planning.capture",
        "run.info",
        "physics.hold",
        "scenario.read",
        "scene.command",
        "scene.geometry",
        "scene.query",
        "visualization",
        "control.audit",
        "event.subscribe",
        "run.lifecycle",
        "run.manifest",
        "run.output",
    }
)
_PUBLIC_PLUGIN_SERVICES = PLUGIN_PUBLIC_SERVICE_KEYS


def _planning_capture_service_key() -> str:
    # Keep the configuration module import-safe while fastsim.api is still
    # initializing. The public constant remains the sole service-key source.
    from fastsim.api.planning import PLANNING_CAPTURE_SERVICE_KEY

    return PLANNING_CAPTURE_SERVICE_KEY


def _scene_command_service_availability(backend_capabilities: frozenset[str]) -> tuple[str, bool]:
    # Keep configuration imports acyclic while deriving the service from the
    # exact public backend capabilities locked into this compilation.
    from fastsim.api.scene_command import (
        SCENE_ATTACHMENT_COMMAND_CAPABILITY,
        SCENE_COMMAND_SERVICE_KEY,
        SCENE_DRAG_COMMAND_CAPABILITY,
        SCENE_POSE_COMMAND_CAPABILITY,
    )

    command_capabilities = frozenset(
        {
            SCENE_ATTACHMENT_COMMAND_CAPABILITY,
            SCENE_DRAG_COMMAND_CAPABILITY,
            SCENE_POSE_COMMAND_CAPABILITY,
        }
    )
    return SCENE_COMMAND_SERVICE_KEY, not command_capabilities.isdisjoint(backend_capabilities)


def compile_plugin_runtime(
    value: Any,
    *,
    present: bool,
    path: str,
    diagnostics: list[Diagnostic],
) -> dict[str, str]:
    """Validate the exact runtime-factory provenance locked by a Plugin Manifest."""

    if not present:
        diagnostics.append(
            Diagnostic(
                code="PLUGIN_RUNTIME_REQUIRED",
                message="Plugin Manifest semantics.plugin.runtime is required",
                path=path,
            )
        )
        return {}
    if not isinstance(value, dict):
        diagnostics.append(
            Diagnostic(
                code="MAPPING_REQUIRED",
                message="Plugin runtime provenance must be a mapping",
                path=path,
            )
        )
        return {}

    for field in sorted(set(value) - _PLUGIN_RUNTIME_FIELDS):
        diagnostics.append(
            Diagnostic(
                code="UNKNOWN_PLUGIN_RUNTIME_FIELD",
                message="Plugin runtime provenance contains an unknown field",
                path=f"{path}.{field}",
            )
        )
    for field in sorted(_PLUGIN_RUNTIME_FIELDS - set(value)):
        diagnostics.append(
            Diagnostic(
                code="PLUGIN_RUNTIME_FIELD_REQUIRED",
                message="Plugin runtime provenance field is required",
                path=f"{path}.{field}",
            )
        )

    validators = {
        "entry_point": (_ENTRY_POINT_RE, "a stable ASCII entry-point name"),
        "value": (_ENTRY_POINT_VALUE_RE, "an exact module:attribute without extras"),
        "distribution": (_DISTRIBUTION_RE, "a valid distribution name"),
        "distribution_version": (_DISTRIBUTION_VERSION_RE, "a stable distribution version"),
    }
    result: dict[str, str] = {}
    for field, (pattern, expected) in validators.items():
        candidate = value.get(field)
        if not isinstance(candidate, str) or len(candidate) > 512 or pattern.fullmatch(candidate) is None:
            diagnostics.append(
                Diagnostic(
                    code="INVALID_PLUGIN_RUNTIME_FIELD",
                    message=f"Plugin runtime {field} must be {expected}",
                    path=f"{path}.{field}",
                    actual=candidate,
                )
            )
            continue
        result[field] = candidate

    api_version = value.get("api_version")
    if api_version != _PLUGIN_RUNTIME_API_VERSION:
        diagnostics.append(
            Diagnostic(
                code="PLUGIN_RUNTIME_API_VERSION_MISMATCH",
                message=f"Plugin runtime api_version must be {_PLUGIN_RUNTIME_API_VERSION!r}",
                path=f"{path}.api_version",
                actual=api_version,
            )
        )
    else:
        result["api_version"] = api_version
    return {field: result[field] for field in sorted(result)}


def compile_plugin_scenario_inputs(
    value: Any,
    *,
    present: bool,
    path: str,
    diagnostics: list[Diagnostic],
) -> dict[str, str]:
    """Normalize one exact Plugin Manifest Scenario-section declaration.

    Omission is represented by an empty mapping so accepted manifests that do
    not consume Scenario remain byte-for-byte compatible in compiled Plugin
    requirements.  A present declaration is expanded to all three sections;
    omitted section keys have the normative ``none`` value.
    """

    if not present:
        return {}
    if not isinstance(value, Mapping):
        diagnostics.append(
            Diagnostic(
                code="MAPPING_REQUIRED",
                message="semantics.plugin.scenario_inputs must map Scenario sections to access modes",
                path=path,
                actual=_safe_type_name(type(value)),
            )
        )
        return {section: "none" for section in _SCENARIO_INPUT_SECTIONS}

    for section in sorted(set(value) - set(_SCENARIO_INPUT_SECTIONS), key=str):
        diagnostics.append(
            Diagnostic(
                code="UNKNOWN_PLUGIN_SCENARIO_INPUT",
                message="Plugin Scenario inputs accept only scene, behavior, and evaluation",
                path=path,
                actual=section,
                suggestions=_SCENARIO_INPUT_SECTIONS,
            )
        )

    result: dict[str, str] = {}
    for section in _SCENARIO_INPUT_SECTIONS:
        mode = value.get(section, "none")
        if type(mode) is not str or mode not in _SCENARIO_INPUT_MODES:
            diagnostics.append(
                Diagnostic(
                    code="INVALID_PLUGIN_SCENARIO_INPUT_MODE",
                    message="Plugin Scenario input mode must be required, optional, or none",
                    path=path,
                    actual={"section": section, "mode": mode},
                    suggestions=tuple(sorted(_SCENARIO_INPUT_MODES)),
                )
            )
            mode = "none"
        result[section] = mode
    return result


def compile_plugin_access_limits(
    value: Any,
    *,
    path: str,
    diagnostics: list[Diagnostic],
) -> dict[str, dict[str, Any]]:
    """Validate and normalize an exact-identity deployment allowlist."""

    if not isinstance(value, Mapping):
        diagnostics.append(
            Diagnostic(
                code="MAPPING_REQUIRED",
                message="plugin_access_limits must map exact Plugin identities to access ceilings",
                path=path,
            )
        )
        return {}
    result: dict[str, dict[str, Any]] = {}
    for identity, ceiling_value in sorted(value.items(), key=lambda item: str(item[0])):
        identity_path = f"{path}.{identity}"
        if not isinstance(identity, str) or _PLUGIN_IDENTITY_RE.fullmatch(identity) is None:
            diagnostics.append(
                Diagnostic(
                    code="INVALID_PLUGIN_ACCESS_LIMIT_IDENTITY",
                    message="access limit keys must be unversioned canonical plugin:// identities",
                    path=identity_path,
                    actual=identity,
                )
            )
            continue
        if not isinstance(ceiling_value, Mapping):
            diagnostics.append(
                Diagnostic(
                    code="MAPPING_REQUIRED",
                    message="a Plugin access ceiling must be a mapping",
                    path=identity_path,
                )
            )
            continue
        ceiling = dict(ceiling_value)
        for field in sorted(set(ceiling) - _ACCESS_FIELDS):
            diagnostics.append(
                Diagnostic(
                    code="UNKNOWN_PLUGIN_ACCESS_LIMIT_FIELD",
                    message="access ceiling only accepts services, control, and observe scopes",
                    path=f"{identity_path}.{field}",
                )
            )
        services = _access_limit_string_list(
            ceiling.get("services", []),
            path=f"{identity_path}.services",
            diagnostics=diagnostics,
        )
        observe = _access_limit_string_list(
            ceiling.get("observe", []),
            path=f"{identity_path}.observe",
            diagnostics=diagnostics,
        )
        control_value = ceiling.get("control", {})
        control: dict[str, list[str]] = {}
        if not isinstance(control_value, Mapping):
            diagnostics.append(
                Diagnostic(
                    code="MAPPING_REQUIRED",
                    message="access ceiling control must map binding roles to group lists",
                    path=f"{identity_path}.control",
                )
            )
        else:
            for role, groups_value in sorted(control_value.items(), key=lambda item: str(item[0])):
                role_path = f"{identity_path}.control.{role}"
                if not isinstance(role, str) or _IDENTIFIER_RE.fullmatch(role) is None:
                    diagnostics.append(
                        Diagnostic(
                            code="INVALID_PLUGIN_ACCESS_LIMIT_ROLE",
                            message="access ceiling control roles must be valid binding-role identifiers",
                            path=role_path,
                            actual=role,
                        )
                    )
                    continue
                control[role] = _access_limit_string_list(
                    groups_value,
                    path=role_path,
                    diagnostics=diagnostics,
                )
        result[identity] = {
            "services": services,
            "control": _sorted_role_lists(control),
            "observe": observe,
        }
        if "planning" in ceiling:
            result[identity]["planning"] = _compile_planning_scope(
                ceiling["planning"], path=f"{identity_path}.planning", diagnostics=diagnostics
            )
    return result


def apply_plugin_access_limit(
    requirements: dict[str, Any],
    defaults: dict[str, Any],
    *,
    identity: str,
    limits: dict[str, dict[str, Any]] | None,
    path: str,
    diagnostics: list[Diagnostic],
    dynamic_control_roles: frozenset[str] = frozenset(),
    dynamic_observe: bool = False,
) -> tuple[dict[str, Any], dict[str, Any], bool | None]:
    """Intersect Manifest requirements/defaults with one deployment ceiling."""

    if limits is None:
        return copy.deepcopy(requirements), copy.deepcopy(defaults), None

    listed = identity in limits
    ceiling = limits.get(identity, {"services": [], "control": {}, "observe": []})
    manifest_allowed = {
        "services": list(requirements.get("services", [])),
        "control": copy.deepcopy(requirements.get("control_groups", {})),
        "observe": list(requirements.get("observation_channels", [])),
    }
    for service in sorted(set(ceiling["services"]) - set(manifest_allowed["services"])):
        diagnostics.append(
            Diagnostic(
                code="PLUGIN_ACCESS_LIMIT_UNKNOWN_SERVICE",
                message="deployment ceiling names a service absent from the exact Plugin Manifest",
                path=f"plugin_access_limits.{identity}.services",
                actual=service,
                suggestions=tuple(manifest_allowed["services"]),
            )
        )
    for channel in sorted(set(ceiling["observe"]) - set(manifest_allowed["observe"])):
        if dynamic_observe:
            continue
        diagnostics.append(
            Diagnostic(
                code="PLUGIN_ACCESS_LIMIT_UNKNOWN_OBSERVATION",
                message="deployment ceiling names an observation absent from the exact Plugin Manifest",
                path=f"plugin_access_limits.{identity}.observe",
                actual=channel,
                suggestions=tuple(manifest_allowed["observe"]),
            )
        )
    for role, groups in ceiling["control"].items():
        allowed_groups = manifest_allowed["control"].get(role)
        if allowed_groups is None:
            if role in dynamic_control_roles:
                continue
            diagnostics.append(
                Diagnostic(
                    code="PLUGIN_ACCESS_LIMIT_UNKNOWN_CONTROL_ROLE",
                    message="deployment ceiling names a control role absent from the exact Plugin Manifest",
                    path=f"plugin_access_limits.{identity}.control.{role}",
                    suggestions=tuple(sorted(manifest_allowed["control"])),
                )
            )
            continue
        for group in sorted(set(groups) - set(allowed_groups)):
            if role in dynamic_control_roles:
                continue
            diagnostics.append(
                Diagnostic(
                    code="PLUGIN_ACCESS_LIMIT_UNKNOWN_CONTROL_GROUP",
                    message="deployment ceiling names a control group absent from the exact Plugin Manifest",
                    path=f"plugin_access_limits.{identity}.control.{role}",
                    actual=group,
                    suggestions=tuple(allowed_groups),
                )
            )

    effective_allowed = _intersect_access(manifest_allowed, ceiling)
    effective_defaults = _intersect_access(defaults, effective_allowed)
    effective_requirements = copy.deepcopy(requirements)
    effective_requirements["services"] = effective_allowed["services"]
    effective_requirements["control_groups"] = effective_allowed["control"]
    effective_requirements["observation_channels"] = effective_allowed["observe"]
    if "observation_demand" in effective_requirements:
        effective_requirements["observation_demand"] = sorted(
            set(effective_requirements["observation_demand"]) & set(effective_allowed["observe"])
        )
    if "media_demand" in effective_requirements:
        allowed_media = "media" in effective_allowed["services"]
        effective_requirements["media_demand"] = [
            item
            for item in effective_requirements["media_demand"]
            if allowed_media and item.get("source_channel") in effective_allowed["observe"]
        ]
    if "recording_sources" in effective_requirements:
        effective_requirements["recording_sources"] = sorted(
            set(effective_requirements["recording_sources"]) & set(effective_allowed["services"])
        )
    return effective_requirements, effective_defaults, listed


def _compile_plugin_semantics_v1(
    component: ResolvedComponent,
    path: str,
    diagnostics: list[Diagnostic],
) -> dict[str, Any]:
    """Normalize and validate one Plugin manifest's static contract."""

    component_semantics = thaw(component.semantics)
    plugin_semantics = component_semantics.get("plugin", {}) if isinstance(component_semantics, dict) else {}
    if not isinstance(plugin_semantics, dict):
        diagnostics.append(
            Diagnostic(
                code="INVALID_PLUGIN_SEMANTICS",
                message="component semantics.plugin must be a mapping",
                path=f"{path}.use",
            )
        )
        plugin_semantics = {}

    for field in sorted(set(plugin_semantics) - _PLUGIN_SEMANTIC_FIELDS):
        diagnostics.append(
            Diagnostic(
                code="UNKNOWN_PLUGIN_SEMANTIC_FIELD",
                message="field is not part of the versioned Plugin manifest contract",
                path=f"{path}.use",
                actual=f"semantics.plugin.{field}",
            )
        )

    compile_plugin_runtime(
        plugin_semantics.get("runtime"),
        present="runtime" in plugin_semantics,
        path=f"{path}.use",
        diagnostics=diagnostics,
    )

    role = plugin_semantics.get("role", "extension")
    if role not in _PLUGIN_ROLES:
        diagnostics.append(
            Diagnostic(
                code="INVALID_PLUGIN_ROLE",
                message=f"plugin role must be one of {', '.join(sorted(_PLUGIN_ROLES))}",
                path=f"{path}.use",
                actual=role,
            )
        )
        role = "extension"

    has_control_capability = "plugin.control_producer" in component.capabilities
    is_control_role = role == "control_producer"
    if is_control_role and not has_control_capability:
        diagnostics.append(
            Diagnostic(
                code="PLUGIN_ROLE_CAPABILITY_MISMATCH",
                message="a control_producer role must declare capability plugin.control_producer",
                path=f"{path}.use",
            )
        )

    control_groups = _plugin_control_groups(plugin_semantics, path, diagnostics)
    observation_channels = _plugin_semantic_list(
        plugin_semantics,
        "observation_channels",
        path,
        diagnostics,
    )
    scenario_inputs_present = "scenario_inputs" in plugin_semantics
    scenario_inputs = compile_plugin_scenario_inputs(
        plugin_semantics.get("scenario_inputs"),
        present=scenario_inputs_present,
        path=f"{path}.use.scenario_inputs",
        diagnostics=diagnostics,
    )
    legacy_allowed = {
        "services": [],
        "control": copy.deepcopy(control_groups),
        "observe": copy.deepcopy(observation_channels),
    }
    access_present = "access" in plugin_semantics
    declaration = plugin_semantics.get("access")
    access_selectors: dict[str, Any] = {"control": [], "observe": []}
    if not access_present:
        allowed_access = legacy_allowed
        default_access = copy.deepcopy(legacy_allowed)
    elif not isinstance(declaration, dict):
        diagnostics.append(
            Diagnostic(
                code="MAPPING_REQUIRED",
                message="semantics.plugin.access must be a mapping",
                path=f"{path}.use",
            )
        )
        allowed_access = legacy_allowed
        default_access = {"services": [], "control": {}, "observe": []}
    else:
        _unknown_manifest_fields(
            declaration,
            _ACCESS_DECLARATION_FIELDS,
            "semantics.plugin.access",
            path,
            diagnostics,
        )
        allowed_access = _compile_access_scope(
            declaration.get("allowed", {}),
            fallback=legacy_allowed,
            path=f"{path}.use",
            diagnostics=diagnostics,
            manifest_path="semantics.plugin.access.allowed",
        )
        default_access = _compile_access_scope(
            declaration.get("defaults", {}),
            fallback={"services": [], "control": {}, "observe": []},
            path=f"{path}.use",
            diagnostics=diagnostics,
            manifest_path="semantics.plugin.access.defaults",
        )
        _validate_access_subset(
            default_access,
            allowed_access,
            path=f"{path}.use",
            diagnostics=diagnostics,
            code="PLUGIN_MANIFEST_ACCESS_DEFAULT_EXCEEDS_ALLOWED",
            message="Plugin manifest access defaults must be a subset of access.allowed",
        )
        access_selectors = _compile_access_selectors(
            declaration.get("selectors"),
            present="selectors" in declaration,
            path=path,
            diagnostics=diagnostics,
        )

    if any(mode != "none" for mode in scenario_inputs.values()):
        for scope in (allowed_access, default_access):
            scope["services"] = sorted(set(scope["services"]) | {_SCENARIO_READ_SERVICE_KEY})

    # The normalized requirements are the sole allowed-universe consumed by
    # the runtime.  Legacy fields remain accepted as a compact manifest form;
    # an explicit access.allowed scope may only narrow them when they exist.
    if control_groups:
        _validate_control_subset_of_groups(
            allowed_access["control"],
            control_groups,
            path=f"{path}.use",
            diagnostics=diagnostics,
            code="PLUGIN_MANIFEST_CONTROL_EXCEEDS_REQUIREMENTS",
        )
    control_groups = copy.deepcopy(allowed_access["control"])
    if observation_channels:
        extra_observe = sorted(set(allowed_access["observe"]) - set(observation_channels))
        if extra_observe:
            diagnostics.append(
                Diagnostic(
                    code="PLUGIN_MANIFEST_OBSERVE_EXCEEDS_REQUIREMENTS",
                    message="semantics.plugin.access.allowed.observe exceeds observation_channels",
                    path=f"{path}.use",
                    actual=extra_observe,
                    suggestions=tuple(observation_channels),
                )
            )
    observation_channels = list(allowed_access["observe"])
    binding_requirements = _plugin_binding_requirements(
        plugin_semantics.get("bindings"),
        present="bindings" in plugin_semantics,
        control_groups=control_groups,
        dynamic_control=bool(access_selectors["control"]),
        path=path,
        diagnostics=diagnostics,
    )

    if is_control_role and not any(allowed_access["control"].values()) and not access_selectors["control"]:
        diagnostics.append(
            Diagnostic(
                code="PLUGIN_CONTROL_REQUIREMENTS_REQUIRED",
                message="a control-producing Plugin manifest must allow at least one control group",
                path=f"{path}.use",
            )
        )
    if allowed_access["control"] and not has_control_capability:
        diagnostics.append(
            Diagnostic(
                code="PLUGIN_CONTROL_CAPABILITY_REQUIRED",
                message="control access requires Manifest capability plugin.control_producer",
                path=f"{path}.use",
            )
        )
        allowed_access["control"] = {}
        default_access["control"] = {}
        control_groups = {}

    session_defaults = compile_plugin_session(
        None,
        present=False,
        defaults=_manifest_session_defaults(
            plugin_semantics.get("session"),
            present="session" in plugin_semantics,
            path=path,
            diagnostics=diagnostics,
        ),
        path=path,
        diagnostics=diagnostics,
    )
    artifact_selectors = _compile_artifact_selectors(
        plugin_semantics.get("artifacts"),
        present="artifacts" in plugin_semantics,
        path=path,
        diagnostics=diagnostics,
    )
    requirements = {
        "bindings": binding_requirements,
        "control_groups": _sorted_role_lists(control_groups),
        "observation_channels": sorted(observation_channels),
        "services": sorted(allowed_access["services"]),
    }
    if scenario_inputs_present:
        requirements["scenario_inputs"] = scenario_inputs
    return {
        "access_defaults": default_access,
        "access_selectors": access_selectors,
        "artifact_selectors": artifact_selectors,
        "control_capable": has_control_capability,
        "requirements": requirements,
        "role": role,
        "session_defaults": session_defaults,
    }


def _compile_plugin_bindings_v1(
    value: Any,
    *,
    present: bool,
    requirements: dict[str, Any],
    default_robot: Any,
    scene: dict[str, Any],
    entity_aliases: dict[str, str],
    path: str,
    diagnostics: list[Diagnostic],
) -> tuple[dict[str, str], set[str]]:
    """Resolve logical binding roles to qualified, enabled scene entities."""

    specs = requirements.get("bindings", {})
    if not isinstance(specs, dict):
        specs = {}
    if not present:
        author_bindings: dict[str, Any] = {}
    elif not isinstance(value, dict):
        diagnostics.append(
            Diagnostic(code="MAPPING_REQUIRED", message="bindings must be a mapping", path=f"{path}.bindings")
        )
        author_bindings = {}
    else:
        author_bindings = value

    normalized: dict[str, str] = {}
    derived: set[str] = set()
    for role, entity_ref in sorted(author_bindings.items(), key=lambda item: str(item[0])):
        role_path = f"{path}.bindings.{role}"
        if not isinstance(role, str) or _IDENTIFIER_RE.fullmatch(role) is None:
            diagnostics.append(
                Diagnostic(
                    code="INVALID_PLUGIN_BINDING_ROLE",
                    message="binding role names must be valid identifiers",
                    path=role_path,
                    actual=role,
                )
            )
            continue
        spec = specs.get(role)
        if not isinstance(spec, dict):
            diagnostics.append(
                Diagnostic(
                    code="UNKNOWN_PLUGIN_BINDING_ROLE",
                    message="binding role is not declared by the Plugin manifest",
                    path=role_path,
                    suggestions=tuple(sorted(specs)),
                )
            )
            continue
        qualified = entity_aliases.get(entity_ref) if isinstance(entity_ref, str) else None
        if qualified is None:
            diagnostics.append(
                Diagnostic(
                    code="ENTITY_REFERENCE_NOT_FOUND",
                    message="binding must name a configured scene entity",
                    path=role_path,
                    actual=entity_ref,
                    suggestions=_available_entity_names(scene, frozenset(spec.get("kinds", ()))),
                )
            )
            continue
        if not _binding_entity_is_valid(qualified, spec, scene, role_path, entity_ref, diagnostics):
            continue
        normalized[role] = qualified

    for role, spec_value in sorted(specs.items()):
        if role in normalized or not isinstance(spec_value, dict):
            continue
        if spec_value.get("default") == "control":
            inferred = _infer_control_binding(
                spec_value,
                default_robot=default_robot,
                scene=scene,
            )
            if inferred is not None:
                normalized[role] = inferred
                derived.add(role)
                continue
        if spec_value.get("required", False):
            diagnostics.append(
                Diagnostic(
                    code="PLUGIN_BINDING_REQUIRED",
                    message="required Plugin binding cannot be inferred",
                    path=f"{path}.bindings.{role}",
                    suggestions=_available_entity_names(scene, frozenset(spec_value.get("kinds", ()))),
                )
            )
    return {role: normalized[role] for role in sorted(normalized)}, derived


def _compile_plugin_access_v1(
    value: Any,
    *,
    present: bool,
    policy_mode: str,
    role: str,
    control_capable: bool,
    requirements: dict[str, Any],
    defaults: dict[str, Any],
    bindings: dict[str, str],
    path: str,
    diagnostics: list[Diagnostic],
    mandatory: dict[str, Any] | None = None,
) -> dict[str, Any]:
    """Compile a capability request and prove it is within Manifest limits."""

    allowed = {
        "services": list(requirements.get("services", [])),
        "control": copy.deepcopy(requirements.get("control_groups", {})),
        "observe": list(requirements.get("observation_channels", [])),
    }
    if not present:
        requested = copy.deepcopy(defaults)
    else:
        requested = _compile_access_scope(
            value,
            fallback={"services": [], "control": {}, "observe": []},
            path=f"{path}.access",
            diagnostics=diagnostics,
        )
    if mandatory is not None:
        requested = _union_access(requested, mandatory)

    _validate_access_subset(
        requested,
        allowed,
        path=f"{path}.access",
        diagnostics=diagnostics,
        code=(
            "PLUGIN_ACCESS_EXCEEDS_DEPLOYMENT_LIMIT"
            if policy_mode == "exact_identity_allowlist"
            else "PLUGIN_ACCESS_EXCEEDS_MANIFEST"
        ),
        message=(
            "requested Plugin access exceeds the Manifest/deployment policy intersection"
            if policy_mode == "exact_identity_allowlist"
            else "requested Plugin access exceeds the Manifest allowed scope"
        ),
    )
    if not control_capable and requested["control"]:
        diagnostics.append(
            Diagnostic(
                code="PLUGIN_CONTROL_CAPABILITY_REQUIRED",
                message="control access requires Manifest capability plugin.control_producer",
                path=f"{path}.access.control",
            )
        )
        requested["control"] = {}

    for binding_role in sorted(requested["control"]):
        if binding_role not in bindings:
            diagnostics.append(
                Diagnostic(
                    code="PLUGIN_ACCESS_BINDING_NOT_FOUND",
                    message="control access references an unresolved binding role",
                    path=f"{path}.access.control.{binding_role}",
                    suggestions=tuple(sorted(bindings)),
                )
            )
    binding_specs = requirements.get("bindings", {})
    known_binding_roles = set(binding_specs) if isinstance(binding_specs, dict) else set()
    for index, channel in enumerate(requested["observe"]):
        prefix = channel.partition(".")[0]
        if prefix in known_binding_roles and prefix not in bindings:
            diagnostics.append(
                Diagnostic(
                    code="PLUGIN_ACCESS_BINDING_NOT_FOUND",
                    message="observation access references an unresolved binding role",
                    path=f"{path}.access.observe.{index}",
                    actual=channel,
                    suggestions=tuple(sorted(bindings)),
                )
            )
    if role == "control_producer" and not any(requested["control"].values()):
        diagnostics.append(
            Diagnostic(
                code="PLUGIN_CONTROL_ACCESS_REQUIRED",
                message="a control-producing Plugin must receive at least one authorized control group",
                path=f"{path}.access.control",
            )
        )
    return _sorted_access(requested)


def derive_plugin_config_access(
    config: dict[str, Any],
    selectors: dict[str, Any],
    *,
    bindings: dict[str, str],
    scene: dict[str, Any],
    path: str,
    diagnostics: list[Diagnostic],
) -> tuple[dict[str, Any], tuple[dict[str, Any], ...]]:
    """Derive exact mandatory scope from trusted Manifest selectors.

    Selectors only walk the already merged and schema-validated private config.
    A ``*`` segment selects mapping keys; it never traverses lists or arbitrary
    object attributes.  The returned scope is still subject to deployment
    ceilings before it can reach the runtime.
    """

    observe: set[str] = set()
    control: dict[str, set[str]] = {}
    origins: list[dict[str, Any]] = []
    for selector_index, selector in enumerate(selectors.get("observe", ())):
        selected = _select_config_values(
            config,
            selector,
            path=path,
            selector_path=f"{path}.use:semantics.plugin.access.selectors.observe.{selector_index}",
            diagnostics=diagnostics,
        )
        for _, (value, relative_path) in sorted(selected.items()):
            if not isinstance(value, str) or _SCOPE_NAME_RE.fullmatch(value) is None:
                diagnostics.append(
                    Diagnostic(
                        code="INVALID_PLUGIN_CONFIG_OBSERVATION_SCOPE",
                        message="a selected observation channel must be a stable non-empty scope identifier",
                        path=f"{path}.config.{relative_path}",
                        actual=value,
                    )
                )
                continue
            observe.add(value)
            origins.append(
                {
                    "config_path": f"{path}.config.{relative_path}",
                    "kind": "observe",
                    "selector": selector,
                    "selector_index": selector_index,
                    "value": value,
                }
            )

    for selector_index, selector in enumerate(selectors.get("control", ())):
        binding_selector = selector["binding"]
        group_selector = selector["group"]
        binding_values = _select_config_values(
            config,
            binding_selector,
            path=path,
            selector_path=f"{path}.use:semantics.plugin.access.selectors.control.{selector_index}.binding",
            diagnostics=diagnostics,
        )
        group_values = _select_config_values(
            config,
            group_selector,
            path=path,
            selector_path=f"{path}.use:semantics.plugin.access.selectors.control.{selector_index}.group",
            diagnostics=diagnostics,
        )
        binding_keys = set(binding_values)
        group_keys = set(group_values)
        if binding_keys != group_keys:
            diagnostics.append(
                Diagnostic(
                    code="PLUGIN_CONFIG_CONTROL_SELECTOR_INCOMPLETE",
                    message="binding and group selector paths must resolve for the same dynamic config entries",
                    path=f"{path}.config",
                    actual={
                        "binding_only": [_selector_key(value) for value in sorted(binding_keys - group_keys)],
                        "group_only": [_selector_key(value) for value in sorted(group_keys - binding_keys)],
                    },
                )
            )
        for key in sorted(binding_keys & group_keys):
            binding, binding_path = binding_values[key]
            group, group_path = group_values[key]
            if not isinstance(binding, str) or _IDENTIFIER_RE.fullmatch(binding) is None:
                diagnostics.append(
                    Diagnostic(
                        code="INVALID_PLUGIN_CONFIG_CONTROL_BINDING",
                        message="a selected control binding must be a valid binding-role identifier",
                        path=f"{path}.config.{binding_path}",
                        actual=binding,
                    )
                )
                continue
            if binding not in bindings:
                diagnostics.append(
                    Diagnostic(
                        code="PLUGIN_CONFIG_CONTROL_BINDING_NOT_FOUND",
                        message="a selected control binding must resolve through the Plugin bindings block",
                        path=f"{path}.config.{binding_path}",
                        actual=binding,
                        suggestions=tuple(sorted(bindings)),
                    )
                )
                continue
            if not isinstance(group, str) or _SCOPE_NAME_RE.fullmatch(group) is None:
                diagnostics.append(
                    Diagnostic(
                        code="INVALID_PLUGIN_CONFIG_CONTROL_GROUP",
                        message="a selected control group must be a stable non-empty scope identifier",
                        path=f"{path}.config.{group_path}",
                        actual=group,
                    )
                )
                continue
            entity_id = bindings[binding]
            entity = _scene_entity(scene, entity_id)
            groups = entity.get("semantics", {}).get("groups", {}) if isinstance(entity, dict) else {}
            available = set(groups) if isinstance(groups, dict) else set()
            if group not in available:
                diagnostics.append(
                    Diagnostic(
                        code="ENTITY_CONTROL_GROUP_NOT_FOUND",
                        message="selected config scope names a group absent from the bound entity",
                        path=f"{path}.config.{group_path}",
                        actual={"binding": binding, "entity": entity_id, "group": group},
                        suggestions=tuple(sorted(available)),
                    )
                )
                continue
            control.setdefault(binding, set()).add(group)
            origins.append(
                {
                    "binding": binding,
                    "binding_config_path": f"{path}.config.{binding_path}",
                    "binding_selector": binding_selector,
                    "group": group,
                    "group_config_path": f"{path}.config.{group_path}",
                    "group_selector": group_selector,
                    "kind": "control",
                    "selector_index": selector_index,
                }
            )

    scope = {
        "services": [],
        "control": {role: sorted(groups) for role, groups in sorted(control.items())},
        "observe": sorted(observe),
    }
    ordered_origins = tuple(
        sorted(
            origins,
            key=lambda item: (
                str(item.get("kind")),
                str(item.get("binding", "")),
                str(item.get("group", item.get("value", ""))),
                str(item.get("config_path", item.get("group_config_path", ""))),
            ),
        )
    )
    return scope, ordered_origins


def merge_plugin_config_access(
    requirements: dict[str, Any],
    defaults: dict[str, Any],
    derived: dict[str, Any],
) -> tuple[dict[str, Any], dict[str, Any]]:
    """Add trusted config-derived scope to the Manifest universe and defaults."""

    merged_requirements = copy.deepcopy(requirements)
    allowed = {
        "services": list(merged_requirements.get("services", ())),
        "control": copy.deepcopy(merged_requirements.get("control_groups", {})),
        "observe": list(merged_requirements.get("observation_channels", ())),
    }
    allowed = _union_access(allowed, derived)
    merged_requirements["services"] = allowed["services"]
    merged_requirements["control_groups"] = allowed["control"]
    merged_requirements["observation_channels"] = allowed["observe"]
    return merged_requirements, _union_access(defaults, derived)


def compile_plugin_session(
    value: Any,
    *,
    present: bool,
    defaults: dict[str, Any],
    path: str,
    diagnostics: list[Diagnostic],
) -> dict[str, Any]:
    """Compile only session policy that the current runtime actually enforces."""

    if not present:
        merged = copy.deepcopy(defaults)
    elif not isinstance(value, dict):
        diagnostics.append(
            Diagnostic(code="MAPPING_REQUIRED", message="session must be a mapping", path=f"{path}.session")
        )
        merged = copy.deepcopy(defaults)
    else:
        merged = _deep_merge(defaults, value)

    for field in sorted(set(merged) - _SESSION_FIELDS):
        if field == "priority":
            diagnostics.append(
                Diagnostic(
                    code="PLUGIN_SESSION_PRIORITY_FORBIDDEN",
                    message="Plugin session priority is assigned by core control precedence and cannot be authored",
                    path=f"{path}.session.priority",
                )
            )
        else:
            diagnostics.append(
                Diagnostic(
                    code="UNKNOWN_PLUGIN_SESSION_FIELD",
                    message="session field is not implemented by the current core runtime",
                    path=f"{path}.session.{field}",
                )
            )

    result: dict[str, Any] = {}
    freshness = _compile_session_group(
        merged.get("freshness"),
        present="freshness" in merged,
        allowed=_FRESHNESS_FIELDS,
        path=f"{path}.session.freshness",
        diagnostics=diagnostics,
    )
    if "max_observation_age_sim_s" in freshness:
        result["freshness"] = {
            "max_observation_age_sim_s": _positive_finite(
                freshness["max_observation_age_sim_s"],
                f"{path}.session.freshness.max_observation_age_sim_s",
                diagnostics,
            )
        }
    lease = _compile_session_group(
        merged.get("lease"),
        present="lease" in merged,
        allowed=_TIMEOUT_FIELDS,
        path=f"{path}.session.lease",
        diagnostics=diagnostics,
    )
    if "timeout_s" in lease:
        result["lease"] = {
            "timeout_s": _positive_finite(
                lease["timeout_s"],
                f"{path}.session.lease.timeout_s",
                diagnostics,
            )
        }
    heartbeat = _compile_session_group(
        merged.get("heartbeat"),
        present="heartbeat" in merged,
        allowed=_TIMEOUT_FIELDS,
        path=f"{path}.session.heartbeat",
        diagnostics=diagnostics,
    )
    if "timeout_s" in heartbeat:
        result["heartbeat"] = {
            "timeout_s": _positive_finite(
                heartbeat["timeout_s"],
                f"{path}.session.heartbeat.timeout_s",
                diagnostics,
            )
        }
    return result


def validate_plugin_control_groups(
    bindings: dict[str, str],
    control_groups: dict[str, list[str]],
    scene: dict[str, Any],
    path: str,
    diagnostics: list[Diagnostic],
) -> None:
    """Close manifest role/group requirements against bound entity semantics."""

    for role, required_groups in control_groups.items():
        entity_id = bindings.get(role)
        if entity_id is None:
            diagnostics.append(
                Diagnostic(
                    code="PLUGIN_CONTROL_ROLE_NOT_BOUND",
                    message="Plugin control_groups role has no matching binding",
                    path=f"{path}.bindings.{role}",
                    actual=role,
                    suggestions=tuple(sorted(bindings)),
                )
            )
            continue
        entity = _scene_entity(scene, entity_id)
        semantic_groups = entity.get("semantics", {}).get("groups", {}) if isinstance(entity, dict) else {}
        available = set(semantic_groups) if isinstance(semantic_groups, dict) else set()
        for group in required_groups:
            if group not in available:
                diagnostics.append(
                    Diagnostic(
                        code="ENTITY_CONTROL_GROUP_NOT_FOUND",
                        message="Plugin requires a control group not declared by the bound entity",
                        path=f"{path}.bindings.{role}",
                        actual={"entity": entity_id, "group": group, "role": role},
                        suggestions=tuple(sorted(available)),
                    )
                )


def _plugin_binding_requirements(
    value: Any,
    *,
    present: bool,
    control_groups: dict[str, list[str]],
    dynamic_control: bool,
    path: str,
    diagnostics: list[Diagnostic],
) -> dict[str, dict[str, Any]]:
    if not present:
        raw: dict[str, Any] = {}
    elif not isinstance(value, dict):
        diagnostics.append(
            Diagnostic(
                code="MAPPING_REQUIRED",
                message="semantics.plugin.bindings must be a role-to-spec mapping",
                path=f"{path}.use",
            )
        )
        raw = {}
    else:
        raw = value

    result: dict[str, dict[str, Any]] = {}
    default_roles: list[str] = []
    for role, spec_value in sorted(raw.items(), key=lambda item: str(item[0])):
        if not isinstance(role, str) or _IDENTIFIER_RE.fullmatch(role) is None:
            diagnostics.append(
                Diagnostic(
                    code="INVALID_PLUGIN_SEMANTICS",
                    message="binding requirement roles must be valid identifiers",
                    path=f"{path}.use",
                    actual=role,
                )
            )
            continue
        if not isinstance(spec_value, dict):
            diagnostics.append(
                Diagnostic(
                    code="INVALID_PLUGIN_SEMANTICS",
                    message="each binding requirement must be a mapping",
                    path=f"{path}.use",
                    actual=role,
                )
            )
            continue
        _unknown_manifest_fields(
            spec_value,
            _BINDING_SPEC_FIELDS,
            f"semantics.plugin.bindings.{role}",
            path,
            diagnostics,
        )
        required = spec_value.get("required", True)
        if not isinstance(required, bool):
            diagnostics.append(
                Diagnostic(
                    code="INVALID_PLUGIN_SEMANTICS",
                    message="binding required must be boolean",
                    path=f"{path}.use",
                    actual={"role": role, "required": required},
                )
            )
            required = True
        kinds_value = spec_value.get("kinds", sorted(_CONTROLLABLE_KINDS) if role in control_groups else [])
        kinds = _validated_unique_strings(kinds_value)
        if kinds is None or not kinds or not set(kinds) <= _ENTITY_KINDS:
            diagnostics.append(
                Diagnostic(
                    code="INVALID_PLUGIN_SEMANTICS",
                    message="binding kinds must be unique supported scene entity kinds",
                    path=f"{path}.use",
                    actual={"role": role, "kinds": kinds_value},
                )
            )
            kinds = sorted(_CONTROLLABLE_KINDS) if role in control_groups else ["object"]
        default = spec_value.get("default")
        if default is not None and default != "control":
            diagnostics.append(
                Diagnostic(
                    code="INVALID_PLUGIN_SEMANTICS",
                    message="binding default currently supports only 'control'",
                    path=f"{path}.use",
                    actual={"role": role, "default": default},
                )
            )
            default = None
        if default == "control":
            if (role not in control_groups and not dynamic_control) or not set(kinds) <= _CONTROLLABLE_KINDS:
                diagnostics.append(
                    Diagnostic(
                        code="INVALID_PLUGIN_CONTROL_DEFAULT_BINDING",
                        message=(
                            "default: control is only valid on an actual control_groups role "
                            "whose kinds are robot/articulation"
                        ),
                        path=f"{path}.use",
                        actual={"role": role, "kinds": kinds},
                    )
                )
                default = None
            else:
                default_roles.append(role)
        result[role] = {"kinds": sorted(kinds), "required": required}
        if default is not None:
            result[role]["default"] = default

    for role in sorted(control_groups):
        spec = result.setdefault(
            role,
            {"kinds": sorted(_CONTROLLABLE_KINDS), "required": True},
        )
        spec["required"] = True
        if not set(spec["kinds"]) <= _CONTROLLABLE_KINDS:
            diagnostics.append(
                Diagnostic(
                    code="INVALID_PLUGIN_SEMANTICS",
                    message="a control binding role may only accept robot or articulation entities",
                    path=f"{path}.use",
                    actual={"role": role, "kinds": spec["kinds"]},
                )
            )

    if len(default_roles) > 1:
        diagnostics.append(
            Diagnostic(
                code="INVALID_PLUGIN_SEMANTICS",
                message="only one binding role may declare default: control",
                path=f"{path}.use",
                actual=sorted(default_roles),
            )
        )
    elif not default_roles and len(control_groups) == 1:
        only_role = next(iter(control_groups))
        result[only_role]["default"] = "control"
    elif not default_roles and dynamic_control:
        controllable_roles = [
            role for role, spec in result.items() if set(spec.get("kinds", ())) <= _CONTROLLABLE_KINDS
        ]
        if len(controllable_roles) == 1:
            result[controllable_roles[0]]["default"] = "control"
    return {role: result[role] for role in sorted(result)}


def _plugin_control_groups(
    semantics: dict[str, Any],
    path: str,
    diagnostics: list[Diagnostic],
) -> dict[str, list[str]]:
    value = semantics.get("control_groups", [])
    if isinstance(value, list):
        groups = _validated_unique_strings(value)
        if groups is None or any(_SCOPE_NAME_RE.fullmatch(group) is None for group in groups):
            diagnostics.append(
                Diagnostic(
                    code="INVALID_PLUGIN_SEMANTICS",
                    message="semantics.plugin.control_groups must contain unique non-empty strings",
                    path=f"{path}.use",
                )
            )
            return {}
        return {"robot": groups} if groups else {}
    if isinstance(value, dict):
        result: dict[str, list[str]] = {}
        for role, groups_value in value.items():
            if not isinstance(role, str) or _IDENTIFIER_RE.fullmatch(role) is None:
                diagnostics.append(
                    Diagnostic(
                        code="INVALID_PLUGIN_SEMANTICS",
                        message="control_groups role names must be valid identifiers",
                        path=f"{path}.use",
                        actual=role,
                    )
                )
                continue
            groups = _validated_unique_strings(groups_value)
            if groups is None or not groups or any(_SCOPE_NAME_RE.fullmatch(group) is None for group in groups):
                diagnostics.append(
                    Diagnostic(
                        code="INVALID_PLUGIN_SEMANTICS",
                        message="each control_groups role requires unique non-empty group names",
                        path=f"{path}.use",
                        actual=role,
                    )
                )
                continue
            result[role] = groups
        return _sorted_role_lists(result)
    diagnostics.append(
        Diagnostic(
            code="INVALID_PLUGIN_SEMANTICS",
            message="semantics.plugin.control_groups must be a list or role-to-list mapping",
            path=f"{path}.use",
        )
    )
    return {}


def _plugin_semantic_list(
    semantics: dict[str, Any],
    key: str,
    path: str,
    diagnostics: list[Diagnostic],
) -> list[str]:
    value = semantics.get(key, [])
    strings = _validated_unique_strings(value)
    if strings is None or any(_SCOPE_NAME_RE.fullmatch(item) is None for item in strings):
        diagnostics.append(
            Diagnostic(
                code="INVALID_PLUGIN_SEMANTICS",
                message=f"semantics.plugin.{key} must be a list of unique non-empty strings",
                path=f"{path}.use",
            )
        )
        return []
    return strings


def _manifest_session_defaults(
    value: Any,
    *,
    present: bool,
    path: str,
    diagnostics: list[Diagnostic],
) -> dict[str, Any]:
    if not present:
        return {}
    if not isinstance(value, dict):
        diagnostics.append(
            Diagnostic(
                code="MAPPING_REQUIRED",
                message="semantics.plugin.session must be a mapping",
                path=f"{path}.use",
            )
        )
        return {}
    _unknown_manifest_fields(value, {"defaults"}, "semantics.plugin.session", path, diagnostics)
    defaults = value.get("defaults", {})
    if not isinstance(defaults, dict):
        diagnostics.append(
            Diagnostic(
                code="MAPPING_REQUIRED",
                message="semantics.plugin.session.defaults must be a mapping",
                path=f"{path}.use",
            )
        )
        return {}
    return defaults


def _compile_access_selectors(
    value: Any,
    *,
    present: bool,
    path: str,
    diagnostics: list[Diagnostic],
) -> dict[str, Any]:
    if not present:
        return {"control": [], "observe": []}
    if not isinstance(value, dict):
        diagnostics.append(
            Diagnostic(
                code="MAPPING_REQUIRED",
                message="semantics.plugin.access.selectors must be a mapping",
                path=f"{path}.use",
                actual="semantics.plugin.access.selectors",
            )
        )
        return {"control": [], "observe": []}
    _unknown_manifest_fields(
        value,
        _ACCESS_SELECTOR_FIELDS,
        "semantics.plugin.access.selectors",
        path,
        diagnostics,
    )

    observe_value = value.get("observe", [])
    observe: list[str] = []
    if not isinstance(observe_value, list):
        diagnostics.append(
            Diagnostic(
                code="INVALID_PLUGIN_ACCESS_SELECTOR",
                message="observation selectors must be a list of dotted config paths",
                path=f"{path}.use",
                actual="semantics.plugin.access.selectors.observe",
            )
        )
    else:
        for index, selector in enumerate(observe_value):
            if not _valid_config_selector_path(selector):
                diagnostics.append(
                    Diagnostic(
                        code="INVALID_PLUGIN_ACCESS_SELECTOR",
                        message="selector paths accept identifiers and '*' mapping-key segments only",
                        path=f"{path}.use",
                        actual=f"semantics.plugin.access.selectors.observe.{index}",
                    )
                )
                continue
            if selector in observe:
                diagnostics.append(
                    Diagnostic(
                        code="DUPLICATE_PLUGIN_ACCESS_SELECTOR",
                        message="observation selector paths must be unique",
                        path=f"{path}.use",
                        actual=selector,
                    )
                )
                continue
            observe.append(selector)

    control_value = value.get("control", [])
    control: list[dict[str, str]] = []
    if not isinstance(control_value, list):
        diagnostics.append(
            Diagnostic(
                code="INVALID_PLUGIN_ACCESS_SELECTOR",
                message="control selectors must be a list of binding/group path pairs",
                path=f"{path}.use",
                actual="semantics.plugin.access.selectors.control",
            )
        )
    else:
        seen: set[tuple[str, str]] = set()
        for index, selector_value in enumerate(control_value):
            semantic_path = f"semantics.plugin.access.selectors.control.{index}"
            if not isinstance(selector_value, dict):
                diagnostics.append(
                    Diagnostic(
                        code="INVALID_PLUGIN_ACCESS_SELECTOR",
                        message="each control selector must map binding and group to dotted config paths",
                        path=f"{path}.use",
                        actual=semantic_path,
                    )
                )
                continue
            _unknown_manifest_fields(selector_value, _CONTROL_SELECTOR_FIELDS, semantic_path, path, diagnostics)
            if set(selector_value) != _CONTROL_SELECTOR_FIELDS:
                diagnostics.append(
                    Diagnostic(
                        code="PLUGIN_ACCESS_SELECTOR_FIELD_REQUIRED",
                        message="each control selector requires exactly binding and group paths",
                        path=f"{path}.use",
                        actual=semantic_path,
                    )
                )
                continue
            binding = selector_value.get("binding")
            group = selector_value.get("group")
            if not _valid_config_selector_path(binding) or not _valid_config_selector_path(group):
                diagnostics.append(
                    Diagnostic(
                        code="INVALID_PLUGIN_ACCESS_SELECTOR",
                        message="selector paths accept identifiers and '*' mapping-key segments only",
                        path=f"{path}.use",
                        actual=semantic_path,
                    )
                )
                continue
            assert isinstance(binding, str) and isinstance(group, str)
            binding_parts = binding.split(".")
            group_parts = group.split(".")
            if binding_parts[:-1] != group_parts[:-1] or binding_parts[-1] == group_parts[-1]:
                diagnostics.append(
                    Diagnostic(
                        code="PLUGIN_CONTROL_SELECTOR_PAIR_MISMATCH",
                        message="binding and group selectors must address sibling fields of the same config entry",
                        path=f"{path}.use",
                        actual=semantic_path,
                    )
                )
                continue
            pair = (binding, group)
            if pair in seen:
                diagnostics.append(
                    Diagnostic(
                        code="DUPLICATE_PLUGIN_ACCESS_SELECTOR",
                        message="control selector path pairs must be unique",
                        path=f"{path}.use",
                        actual=semantic_path,
                    )
                )
                continue
            seen.add(pair)
            control.append({"binding": binding, "group": group})
    return {
        "control": sorted(control, key=lambda item: (item["binding"], item["group"])),
        "observe": sorted(observe),
    }


def _compile_artifact_selectors(
    value: Any,
    *,
    present: bool,
    path: str,
    diagnostics: list[Diagnostic],
) -> dict[str, dict[str, Any]]:
    if not present:
        return {}
    if not isinstance(value, dict):
        diagnostics.append(
            Diagnostic(
                code="MAPPING_REQUIRED",
                message="semantics.plugin.artifacts must map artifact ids to selector records",
                path=f"{path}.use",
                actual="semantics.plugin.artifacts",
            )
        )
        return {}
    result: dict[str, dict[str, Any]] = {}
    for artifact_id, selector_value in sorted(value.items(), key=lambda item: str(item[0])):
        semantic_path = f"semantics.plugin.artifacts.{artifact_id}"
        if not isinstance(artifact_id, str) or _IDENTIFIER_RE.fullmatch(artifact_id) is None:
            diagnostics.append(
                Diagnostic(
                    code="INVALID_PLUGIN_ARTIFACT_ID",
                    message="artifact ids must be valid stable identifiers",
                    path=f"{path}.use",
                    actual=semantic_path,
                )
            )
            continue
        if not isinstance(selector_value, dict):
            diagnostics.append(
                Diagnostic(
                    code="INVALID_PLUGIN_ARTIFACT_SELECTOR",
                    message="each artifact selector must be a mapping",
                    path=f"{path}.use",
                    actual=semantic_path,
                )
            )
            continue
        _unknown_manifest_fields(selector_value, _ARTIFACT_SELECTOR_FIELDS, semantic_path, path, diagnostics)
        uri_path = selector_value.get("uri")
        artifact_format = selector_value.get("format")
        sha256_path = selector_value.get("sha256")
        required = selector_value.get("required", True)
        valid = True
        if not _valid_config_value_path(uri_path):
            diagnostics.append(
                Diagnostic(
                    code="INVALID_PLUGIN_ARTIFACT_SELECTOR",
                    message="artifact uri must be a dotted config path without wildcards",
                    path=f"{path}.use",
                    actual=f"{semantic_path}.uri",
                )
            )
            valid = False
        if not _valid_config_value_path(sha256_path):
            diagnostics.append(
                Diagnostic(
                    code="INVALID_PLUGIN_ARTIFACT_SELECTOR",
                    message="artifact sha256 is required and must be a dotted config path without wildcards",
                    path=f"{path}.use",
                    actual=f"{semantic_path}.sha256",
                )
            )
            valid = False
        if (
            not isinstance(artifact_format, str)
            or not artifact_format
            or len(artifact_format) > 64
            or _ARTIFACT_FORMAT_RE.fullmatch(artifact_format) is None
        ):
            diagnostics.append(
                Diagnostic(
                    code="INVALID_PLUGIN_ARTIFACT_FORMAT",
                    message="artifact format must be a stable non-empty literal",
                    path=f"{path}.use",
                    actual=f"{semantic_path}.format",
                )
            )
            valid = False
        if not isinstance(required, bool):
            diagnostics.append(
                Diagnostic(
                    code="INVALID_PLUGIN_ARTIFACT_SELECTOR",
                    message="artifact required must be boolean",
                    path=f"{path}.use",
                    actual=f"{semantic_path}.required",
                )
            )
            valid = False
        if valid:
            assert isinstance(uri_path, str) and isinstance(artifact_format, str)
            result[artifact_id] = {
                "format": artifact_format,
                "required": required,
                "uri": uri_path,
            }
            assert isinstance(sha256_path, str)
            result[artifact_id]["sha256"] = sha256_path
    return result


def _valid_config_selector_path(value: Any) -> bool:
    if not isinstance(value, str) or not value or len(value) > 512:
        return False
    parts = value.split(".")
    return (
        1 < len(parts) <= 32
        and parts[0] != "*"
        and all(part == "*" or _IDENTIFIER_RE.fullmatch(part) is not None for part in parts)
    )


def _valid_config_value_path(value: Any) -> bool:
    return (
        isinstance(value, str)
        and 0 < len(value) <= 512
        and 1 < len(value.split(".")) <= 32
        and all(_IDENTIFIER_RE.fullmatch(part) is not None for part in value.split("."))
    )


def _select_config_values(
    config: dict[str, Any],
    selector: str,
    *,
    path: str,
    selector_path: str,
    diagnostics: list[Diagnostic],
) -> dict[tuple[str, ...], tuple[Any, str]]:
    parts = selector.split(".")
    selected: dict[tuple[str, ...], tuple[Any, str]] = {}

    def walk(value: Any, index: int, wildcard_keys: tuple[str, ...], concrete: tuple[str, ...]) -> None:
        if index == len(parts):
            selected[wildcard_keys] = (value, ".".join(concrete))
            return
        segment = parts[index]
        if segment == "*":
            if not isinstance(value, dict):
                diagnostics.append(
                    Diagnostic(
                        code="PLUGIN_CONFIG_SELECTOR_MAPPING_REQUIRED",
                        message="a '*' selector segment can only traverse a config mapping",
                        path=f"{path}.config.{'.'.join(concrete)}".rstrip("."),
                        actual={"selector": selector_path, "type": _safe_type_name(type(value))},
                    )
                )
                return
            for key, child in sorted(value.items(), key=lambda item: str(item[0])):
                if not isinstance(key, str) or _IDENTIFIER_RE.fullmatch(key) is None:
                    diagnostics.append(
                        Diagnostic(
                            code="INVALID_PLUGIN_CONFIG_DYNAMIC_KEY",
                            message="selected config mapping keys must be valid stable identifiers",
                            path=f"{path}.config.{'.'.join(concrete)}".rstrip("."),
                            actual=key,
                        )
                    )
                    continue
                walk(child, index + 1, (*wildcard_keys, key), (*concrete, key))
            return
        if not isinstance(value, dict):
            diagnostics.append(
                Diagnostic(
                    code="PLUGIN_CONFIG_SELECTOR_MAPPING_REQUIRED",
                    message="a selector can only traverse config mappings",
                    path=f"{path}.config.{'.'.join(concrete)}".rstrip("."),
                    actual={"selector": selector_path, "type": _safe_type_name(type(value))},
                )
            )
            return
        if segment in value:
            walk(value[segment], index + 1, wildcard_keys, (*concrete, segment))

    walk(config, 0, (), ())
    return selected


def _selector_key(value: tuple[str, ...]) -> str:
    return ".".join(value) if value else "<root>"


def _compile_access_scope(
    value: Any,
    *,
    fallback: dict[str, Any],
    path: str,
    diagnostics: list[Diagnostic],
    manifest_path: str | None = None,
) -> dict[str, Any]:
    if not isinstance(value, dict):
        diagnostics.append(
            Diagnostic(
                code="MAPPING_REQUIRED",
                message=f"{manifest_path or 'access'} must be a mapping",
                path=path,
            )
        )
        return _sorted_access(copy.deepcopy(fallback))
    for field in sorted(set(value) - _ACCESS_FIELDS):
        diagnostics.append(
            Diagnostic(
                code="UNKNOWN_PLUGIN_SEMANTIC_FIELD" if manifest_path else "UNKNOWN_PLUGIN_ACCESS_FIELD",
                message=(
                    "field is not part of the versioned Plugin manifest contract"
                    if manifest_path
                    else "access only accepts services, control, and observe scopes"
                ),
                path=path if manifest_path else f"{path}.{field}",
                actual=f"{manifest_path}.{field}" if manifest_path else field,
            )
        )
    result = copy.deepcopy(fallback)
    for field in _ACCESS_FIELDS:
        if field not in value:
            continue
        if field == "control":
            result[field] = _role_string_lists(
                value[field],
                path=path if manifest_path else f"{path}.control",
                diagnostics=diagnostics,
                manifest_path=f"{manifest_path}.control" if manifest_path else None,
            )
        elif field == "planning":
            result[field] = _compile_planning_scope(value[field], path=f"{path}.planning", diagnostics=diagnostics)
        else:
            strings = _validated_unique_strings(value[field])
            if strings is None or any(_SCOPE_NAME_RE.fullmatch(item) is None for item in strings):
                diagnostics.append(
                    Diagnostic(
                        code="INVALID_PLUGIN_SEMANTICS" if manifest_path else "INVALID_PLUGIN_ACCESS_SCOPE",
                        message=f"{field} must contain unique, non-empty scope identifiers",
                        path=path if manifest_path else f"{path}.{field}",
                        actual=f"{manifest_path}.{field}" if manifest_path else value[field],
                    )
                )
                result[field] = []
            else:
                result[field] = strings
    return _sorted_access(result)


def _compile_planning_scope(value: Any, *, path: str, diagnostics: list[Diagnostic]) -> dict[str, Any]:
    if not isinstance(value, dict) or set(value) != {"expected_motion_entities"}:
        diagnostics.append(
            Diagnostic(
                code="INVALID_PLUGIN_PLANNING_SCOPE",
                message="planning requires only expected_motion_entities",
                path=path,
            )
        )
        return {"expected_motion_entities": []}
    names = _validated_unique_strings(value["expected_motion_entities"])
    if (
        names is None
        or len(names) > 4096
        or any(re.fullmatch(r"objects\.[A-Za-z][A-Za-z0-9_-]*", name) is None for name in names)
    ):
        diagnostics.append(
            Diagnostic(
                code="INVALID_PLUGIN_PLANNING_SCOPE",
                message="expected_motion_entities must be unique exact canonical object IDs (no patterns)",
                path=f"{path}.expected_motion_entities",
            )
        )
        return {"expected_motion_entities": []}
    return {"expected_motion_entities": sorted(names, key=str.encode)}


def _role_string_lists(
    value: Any,
    *,
    path: str,
    diagnostics: list[Diagnostic],
    manifest_path: str | None = None,
) -> dict[str, list[str]]:
    if not isinstance(value, dict):
        diagnostics.append(
            Diagnostic(
                code="INVALID_PLUGIN_SEMANTICS" if manifest_path else "MAPPING_REQUIRED",
                message="control access must map binding roles to control-group lists",
                path=path,
                actual=manifest_path or value,
            )
        )
        return {}
    result: dict[str, list[str]] = {}
    for role, groups_value in sorted(value.items(), key=lambda item: str(item[0])):
        if not isinstance(role, str) or _IDENTIFIER_RE.fullmatch(role) is None:
            diagnostics.append(
                Diagnostic(
                    code="INVALID_PLUGIN_SEMANTICS" if manifest_path else "INVALID_PLUGIN_ACCESS_ROLE",
                    message="control access roles must be valid binding-role identifiers",
                    path=path if manifest_path else f"{path}.{role}",
                    actual=role,
                )
            )
            continue
        groups = _validated_unique_strings(groups_value)
        if groups is None or any(_SCOPE_NAME_RE.fullmatch(item) is None for item in groups):
            diagnostics.append(
                Diagnostic(
                    code="INVALID_PLUGIN_SEMANTICS" if manifest_path else "INVALID_PLUGIN_ACCESS_SCOPE",
                    message="control access groups must be unique, non-empty identifiers",
                    path=path if manifest_path else f"{path}.{role}",
                    actual=groups_value,
                )
            )
            continue
        result[role] = groups
    return _sorted_role_lists(result)


def _validate_access_subset(
    requested: dict[str, Any],
    allowed: dict[str, Any],
    *,
    path: str,
    diagnostics: list[Diagnostic],
    code: str,
    message: str,
) -> None:
    extra_services = sorted(set(requested["services"]) - set(allowed["services"]))
    extra_observe = sorted(set(requested["observe"]) - set(allowed["observe"]))
    if extra_services:
        diagnostics.append(Diagnostic(code=code, message=message, path=f"{path}.services", actual=extra_services))
    if extra_observe:
        diagnostics.append(Diagnostic(code=code, message=message, path=f"{path}.observe", actual=extra_observe))
    _validate_control_subset_of_groups(
        requested["control"],
        allowed["control"],
        path=path,
        diagnostics=diagnostics,
        code=code,
        message=message,
    )


def _validate_control_subset_of_groups(
    requested: dict[str, list[str]],
    allowed: dict[str, list[str]],
    *,
    path: str,
    diagnostics: list[Diagnostic],
    code: str,
    message: str = "manifest allowed control scope exceeds declared control_groups",
) -> None:
    for role, groups in requested.items():
        if role not in allowed:
            diagnostics.append(
                Diagnostic(
                    code=code,
                    message=message,
                    path=f"{path}.control.{role}",
                    actual=groups,
                    suggestions=tuple(sorted(allowed)),
                )
            )
            continue
        extra = sorted(set(groups) - set(allowed[role]))
        if extra:
            diagnostics.append(
                Diagnostic(
                    code=code,
                    message=message,
                    path=f"{path}.control.{role}",
                    actual=extra,
                    suggestions=tuple(sorted(allowed[role])),
                )
            )


def _compile_session_group(
    value: Any,
    *,
    present: bool,
    allowed: set[str],
    path: str,
    diagnostics: list[Diagnostic],
) -> dict[str, Any]:
    if not present:
        return {}
    if not isinstance(value, dict):
        diagnostics.append(
            Diagnostic(
                code="MAPPING_REQUIRED",
                message="session policy group must be a mapping",
                path=path,
            )
        )
        return {}
    for field in sorted(set(value) - allowed):
        diagnostics.append(
            Diagnostic(
                code="UNKNOWN_PLUGIN_SESSION_FIELD",
                message="session field is not implemented by the current core runtime",
                path=f"{path}.{field}",
            )
        )
    return value


def _positive_finite(value: Any, path: str, diagnostics: list[Diagnostic]) -> float:
    number: float | None = None
    if isinstance(value, (int, float)) and not isinstance(value, bool):
        try:
            number = float(value)
        except (OverflowError, ValueError):
            number = None
    if number is None or not math.isfinite(number) or number <= 0.0:
        diagnostics.append(
            Diagnostic(
                code="POSITIVE_FINITE_NUMBER_REQUIRED",
                message="session timeout/freshness value must be a positive finite number",
                path=path,
                actual=value,
            )
        )
        return 1.0
    return number


def _infer_control_binding(
    spec: dict[str, Any],
    *,
    default_robot: Any,
    scene: dict[str, Any],
) -> str | None:
    kinds = frozenset(spec.get("kinds", ()))
    if isinstance(default_robot, str) and "robot" in kinds:
        qualified = f"robots.{default_robot}"
        entity = _scene_entity(scene, qualified)
        if entity is not None and entity.get("enabled", True):
            return qualified
    candidates = _available_qualified_entities(scene, kinds)
    return candidates[0] if len(candidates) == 1 else None


def _binding_entity_is_valid(
    qualified: str,
    spec: dict[str, Any],
    scene: dict[str, Any],
    role_path: str,
    entity_ref: Any,
    diagnostics: list[Diagnostic],
) -> bool:
    entity = _scene_entity(scene, qualified)
    if entity is None:
        diagnostics.append(
            Diagnostic(
                code="ENTITY_REFERENCE_NOT_FOUND",
                message="binding must name a configured scene entity",
                path=role_path,
                actual=entity_ref,
            )
        )
        return False
    if not entity.get("enabled", True):
        diagnostics.append(
            Diagnostic(
                code="ENTITY_REFERENCE_DISABLED",
                message="binding names a disabled scene entity",
                path=role_path,
                actual=entity_ref,
            )
        )
        return False
    kind = entity.get("kind")
    allowed_kinds = set(spec.get("kinds", ()))
    if kind not in allowed_kinds:
        diagnostics.append(
            Diagnostic(
                code="PLUGIN_BINDING_KIND_MISMATCH",
                message="bound scene entity kind is not accepted by the Plugin role",
                path=role_path,
                actual={"entity": entity_ref, "kind": kind},
                suggestions=tuple(sorted(allowed_kinds)),
            )
        )
        return False
    return True


def _scene_entity(scene: dict[str, Any], qualified: str) -> dict[str, Any] | None:
    group, separator, name = qualified.partition(".")
    if group == "environment" and not separator:
        value = scene.get("environment")
        return value if isinstance(value, dict) else None
    if not separator:
        return None
    group_value = scene.get(group)
    if not isinstance(group_value, dict):
        return None
    entity = group_value.get(name)
    return entity if isinstance(entity, dict) else None


def _available_qualified_entities(scene: dict[str, Any], kinds: frozenset[str]) -> list[str]:
    result: list[str] = []
    for kind in sorted(kinds):
        group = _ENTITY_GROUPS_BY_KIND.get(kind)
        if group is None:
            continue
        value = scene.get(group)
        if group == "environment":
            if isinstance(value, dict) and value and value.get("enabled", True):
                result.append("environment")
            continue
        if isinstance(value, dict):
            result.extend(
                f"{group}.{name}"
                for name, entity in sorted(value.items())
                if isinstance(entity, dict) and entity.get("enabled", True)
            )
    return result


def _available_entity_names(scene: dict[str, Any], kinds: frozenset[str]) -> tuple[str, ...]:
    return tuple(qualified.partition(".")[2] or qualified for qualified in _available_qualified_entities(scene, kinds))


def _unknown_manifest_fields(
    value: dict[str, Any],
    allowed: set[str],
    semantic_path: str,
    path: str,
    diagnostics: list[Diagnostic],
) -> None:
    for field in sorted(set(value) - allowed):
        diagnostics.append(
            Diagnostic(
                code="UNKNOWN_PLUGIN_SEMANTIC_FIELD",
                message="field is not part of the versioned Plugin manifest contract",
                path=f"{path}.use",
                actual=f"{semantic_path}.{field}",
            )
        )


def _validated_unique_strings(value: Any) -> list[str] | None:
    if not isinstance(value, list):
        return None
    strings = [item for item in value if isinstance(item, str)]
    if len(strings) != len(value) or any(not item for item in strings) or len(strings) != len(set(strings)):
        return None
    return sorted(strings)


def _access_limit_string_list(value: Any, *, path: str, diagnostics: list[Diagnostic]) -> list[str]:
    strings = _validated_unique_strings(value)
    if strings is None or any(_SCOPE_NAME_RE.fullmatch(item) is None for item in strings):
        diagnostics.append(
            Diagnostic(
                code="INVALID_PLUGIN_ACCESS_LIMIT_SCOPE",
                message="access ceiling scopes must be unique stable identifiers",
                path=path,
                actual=value,
            )
        )
        return []
    return strings


def _intersect_access(left: dict[str, Any], right: dict[str, Any]) -> dict[str, Any]:
    control: dict[str, list[str]] = {}
    for role in sorted(set(left.get("control", {})) & set(right.get("control", {}))):
        groups = sorted(set(left["control"][role]) & set(right["control"][role]))
        if groups:
            control[role] = groups
    return {
        "services": sorted(set(left.get("services", ())) & set(right.get("services", ()))),
        "control": control,
        "observe": sorted(set(left.get("observe", ())) & set(right.get("observe", ()))),
    }


def _union_access(left: dict[str, Any], right: dict[str, Any]) -> dict[str, Any]:
    control: dict[str, list[str]] = {}
    left_control = left.get("control", {})
    right_control = right.get("control", {})
    for role in sorted(set(left_control) | set(right_control)):
        groups = sorted(set(left_control.get(role, ())) | set(right_control.get(role, ())))
        if groups:
            control[role] = groups
    return {
        "services": sorted(set(left.get("services", ())) | set(right.get("services", ()))),
        "control": control,
        "observe": sorted(set(left.get("observe", ())) | set(right.get("observe", ()))),
    }


def _sorted_role_lists(value: dict[str, list[str]]) -> dict[str, list[str]]:
    return {role: sorted(value[role]) for role in sorted(value)}


def _sorted_access(value: dict[str, Any]) -> dict[str, Any]:
    result = {
        "services": sorted(value.get("services", [])),
        "control": _sorted_role_lists(value.get("control", {})),
        "observe": sorted(value.get("observe", [])),
    }
    if value.get("planning", {}).get("expected_motion_entities"):
        result["planning"] = {
            "expected_motion_entities": sorted(value["planning"]["expected_motion_entities"], key=str.encode)
        }
    return result


def _deep_merge(base: Any, override: Any) -> Any:
    if isinstance(base, dict) and isinstance(override, dict):
        result = copy.deepcopy(base)
        for key, value in override.items():
            result[key] = _deep_merge(result[key], value) if key in result else copy.deepcopy(value)
        return result
    return copy.deepcopy(override)


def validate_plugin_manifest_v2_semantics(
    value: Any,
    *,
    path: str,
    diagnostics: list[Diagnostic],
) -> dict[str, Any]:
    """Validate the exact ``fastsim-component/2`` Plugin semantic contract."""

    if not isinstance(value, Mapping):
        diagnostics.append(
            Diagnostic(
                code="INVALID_PLUGIN_SEMANTICS",
                message="semantics.plugin must be a mapping",
                path=path,
            )
        )
        plugin: dict[str, Any] = {}
    else:
        plugin = dict(value)
    for field in sorted(set(plugin) - _PLUGIN_SEMANTIC_FIELDS, key=str):
        diagnostics.append(
            Diagnostic(
                code="UNKNOWN_PLUGIN_SEMANTIC_FIELD",
                message="field is not part of the fastsim-component/2 Plugin contract",
                path=f"{path}.{field}",
                actual=field,
            )
        )

    runtime = compile_plugin_runtime(
        plugin.get("runtime"),
        present="runtime" in plugin,
        path=f"{path}.runtime",
        diagnostics=diagnostics,
    )
    role = plugin.get("role")
    if role is None:
        diagnostics.append(
            Diagnostic(
                code="PLUGIN_ROLE_REQUIRED",
                message="fastsim-component/2 Plugin semantics require an explicit role",
                path=f"{path}.role",
            )
        )
        role = "extension"
    elif not isinstance(role, str) or role not in _PLUGIN_ROLES:
        diagnostics.append(
            Diagnostic(
                code="INVALID_PLUGIN_ROLE",
                message=f"Plugin role must be one of {', '.join(sorted(_PLUGIN_ROLES))}",
                path=f"{path}.role",
                actual=role,
            )
        )
        role = "extension"

    scenario_inputs = compile_plugin_scenario_inputs(
        plugin.get("scenario_inputs"),
        present="scenario_inputs" in plugin,
        path=f"{path}.scenario_inputs",
        diagnostics=diagnostics,
    )
    bindings = _compile_dynamic_binding_policy(
        plugin.get("bindings"),
        present="bindings" in plugin,
        path=f"{path}.bindings",
        diagnostics=diagnostics,
    )
    services = _compile_service_dependencies(
        plugin.get("services"),
        present="services" in plugin,
        path=f"{path}.services",
        diagnostics=diagnostics,
    )
    observation_demand = _compile_observation_demand_declaration(
        plugin.get("observation_demand"),
        present="observation_demand" in plugin,
        path=f"{path}.observation_demand",
        diagnostics=diagnostics,
    )
    media_demand = _compile_media_demand_declaration(
        plugin.get("media_demand"),
        present="media_demand" in plugin,
        path=f"{path}.media_demand",
        diagnostics=diagnostics,
    )
    recording_sources = _compile_recording_sources(
        plugin.get("recording_sources"),
        present="recording_sources" in plugin,
        role=role,
        declared_services=frozenset(_service_keys((*services["required"], *services["optional"]))),
        observation_demand=observation_demand,
        path=f"{path}.recording_sources",
        diagnostics=diagnostics,
    )
    control = _compile_control_discovery(
        plugin.get("control"),
        present="control" in plugin,
        required=role == "control_producer",
        path=f"{path}.control",
        diagnostics=diagnostics,
    )
    declared_services = set(_service_keys((*services["required"], *services["optional"])))
    if any(mode != "none" for mode in scenario_inputs.values()) and _SCENARIO_READ_SERVICE_KEY not in declared_services:
        diagnostics.append(
            Diagnostic(
                code="PLUGIN_SCENARIO_READ_SERVICE_REQUIRED",
                message="accepted Scenario inputs require a declared scenario.read service dependency",
                path=f"{path}.services",
            )
        )
    if role == "control_producer":
        missing_control = sorted(
            {"control", "control.targets"} - set(_service_keys(services["required"]))
        )
        if missing_control:
            diagnostics.append(
                Diagnostic(
                    code="PLUGIN_CONTROL_SERVICE_REQUIRED",
                    message="a control_producer must require control and control.targets",
                    path=f"{path}.services.required",
                    actual=missing_control,
                )
            )

    session_defaults = compile_plugin_session(
        None,
        present=False,
        defaults=_manifest_session_defaults(
            plugin.get("session"),
            present="session" in plugin,
            path=path,
            diagnostics=diagnostics,
        ),
        path=path,
        diagnostics=diagnostics,
    )
    artifacts = _compile_artifact_selectors(
        plugin.get("artifacts"),
        present="artifacts" in plugin,
        path=path,
        diagnostics=diagnostics,
    )
    configuration = compile_plugin_configuration_declaration(
        plugin.get("configuration"),
        present="configuration" in plugin,
        path=f"{path}.configuration",
        diagnostics=diagnostics,
    )
    return {
        "artifact_selectors": artifacts,
        "binding_policy": bindings,
        "control": control,
        "configuration": configuration,
        "observation_demand": observation_demand,
        "media_demand": media_demand,
        "recording_sources": recording_sources,
        "role": role,
        "runtime": runtime,
        "scenario_inputs": scenario_inputs,
        "service_dependencies": services,
        "session_defaults": session_defaults,
    }


def _compile_recording_sources(
    value: Any,
    *,
    present: bool,
    role: str,
    declared_services: frozenset[str],
    observation_demand: dict[str, Any] | None,
    path: str,
    diagnostics: list[Diagnostic],
) -> list[str | dict[str, Any]] | None:
    """Validate explicit ownership of the one globally ordered capture."""

    if not present:
        return None
    sources = _compile_conditioned_service_items(
        value,
        allowed=PLUGIN_RECORDING_SOURCE_SERVICE_KEYS,
        path=path,
        diagnostics=diagnostics,
        invalid_code="INVALID_PLUGIN_RECORDING_SOURCES",
        unsupported_code="PLUGIN_RECORDING_SOURCE_UNSUPPORTED",
    )
    if sources is None:
        diagnostics.append(
            Diagnostic(
                code="INVALID_PLUGIN_RECORDING_SOURCES",
                message="recording_sources must be a list of unique public source-service keys",
                path=path,
                actual=value,
                suggestions=tuple(sorted(PLUGIN_RECORDING_SOURCE_SERVICE_KEYS)),
            )
        )
        sources = []
    elif not sources:
        diagnostics.append(
            Diagnostic(
                code="PLUGIN_RECORDING_SOURCES_EMPTY",
                message="recording_sources must be non-empty when declared; omit the field otherwise",
                path=path,
                actual=value,
                suggestions=tuple(sorted(PLUGIN_RECORDING_SOURCE_SERVICE_KEYS)),
            )
        )
    source_keys = set(_service_keys(sources))
    if role != "data_consumer":
        diagnostics.append(
            Diagnostic(
                code="PLUGIN_RECORDING_SOURCES_ROLE_REQUIRED",
                message="recording_sources is valid only for a data_consumer Plugin",
                path=path,
                actual=role,
                suggestions=("data_consumer",),
            )
        )
    undeclared = sorted(source_keys - declared_services)
    if undeclared:
        diagnostics.append(
            Diagnostic(
                code="PLUGIN_RECORDING_SOURCE_SERVICE_UNDECLARED",
                message="every recording source must also be declared in services.required or services.optional",
                path=path,
                actual=undeclared,
                suggestions=tuple(sorted(declared_services)),
            )
        )
        sources = [item for item in sources if _conditioned_service_key(item) not in set(undeclared)]
        source_keys = set(_service_keys(sources))
    if "observations" in source_keys and observation_demand is None:
        diagnostics.append(
            Diagnostic(
                code="PLUGIN_RECORDING_OBSERVATION_DEMAND_REQUIRED",
                message="the observations recording source requires an observation_demand declaration",
                path=path,
            )
        )
    return sources


def _compile_conditioned_service_items(
    value: Any,
    *,
    allowed: frozenset[str],
    path: str,
    diagnostics: list[Diagnostic],
    invalid_code: str,
    unsupported_code: str,
    allow_conditions: bool = True,
) -> list[str | dict[str, Any]] | None:
    """Compile static keys or config-conditioned public-service declarations."""

    if not isinstance(value, list):
        return None
    result: list[str | dict[str, Any]] = []
    seen: set[str] = set()
    for index, item in enumerate(value):
        item_path = f"{path}.{index}"
        if type(item) is str:
            service = item
            compiled: str | dict[str, Any] = item
        elif allow_conditions and isinstance(item, Mapping) and set(item) == {"service", "when"}:
            service = item.get("service")
            when = item.get("when")
            compiled_when = _compile_service_condition(when)
            if type(service) is not str or compiled_when is None:
                diagnostics.append(
                    Diagnostic(
                        code=invalid_code,
                        message=(
                            "conditioned service items require exact service and either "
                            "when: {path, equals} or when: {any: [{path, equals}, ...]}"
                        ),
                        path=item_path,
                        actual=item,
                    )
                )
                continue
            compiled = {
                "service": service,
                "when": compiled_when,
            }
        else:
            diagnostics.append(
                Diagnostic(
                    code=invalid_code,
                    message="service items must be public keys or config-conditioned declarations",
                    path=item_path,
                    actual=item,
                )
            )
            continue
        if _SCOPE_NAME_RE.fullmatch(service) is None or service not in allowed:
            diagnostics.append(
                Diagnostic(
                    code=unsupported_code,
                    message="service dependency is not in the exact public Plugin service catalog",
                    path=item_path,
                    actual=service,
                    suggestions=tuple(sorted(allowed)),
                )
            )
            continue
        if service in seen:
            diagnostics.append(
                Diagnostic(
                    code=invalid_code,
                    message="service declarations must have unique service keys",
                    path=item_path,
                    actual=service,
                )
            )
            continue
        seen.add(service)
        result.append(compiled)
    return sorted(result, key=_conditioned_service_key)


def _conditioned_service_key(item: str | Mapping[str, Any]) -> str:
    return item if type(item) is str else str(item.get("service"))


def _valid_plugin_condition_path(value: Any) -> bool:
    return (
        type(value) is str
        and 0 < len(value) <= 512
        and len(value.split(".")) <= 32
        and all(_IDENTIFIER_RE.fullmatch(part) is not None for part in value.split("."))
    )


def _compile_service_condition(value: Any) -> dict[str, Any] | None:
    if not isinstance(value, Mapping):
        return None
    if set(value) == {"path", "equals"}:
        path = value.get("path")
        equals = value.get("equals")
        if (
            not _valid_plugin_condition_path(path)
            or type(equals) not in {bool, int, float, str}
            or (type(equals) is float and not math.isfinite(equals))
        ):
            return None
        return {"path": path, "equals": equals}
    if set(value) != {"any"}:
        return None
    declarations = value.get("any")
    if not isinstance(declarations, list) or not 1 <= len(declarations) <= 16:
        return None
    conditions: list[dict[str, Any]] = []
    identities: set[tuple[str, type, Any]] = set()
    for declaration in declarations:
        condition = _compile_service_condition(declaration)
        if condition is None or "any" in condition:
            return None
        identity = (condition["path"], type(condition["equals"]), condition["equals"])
        if identity in identities:
            return None
        identities.add(identity)
        conditions.append(condition)
    conditions.sort(key=lambda item: (item["path"], type(item["equals"]).__name__, repr(item["equals"])))
    return {"any": conditions}


def _service_keys(items: Iterable[str | Mapping[str, Any]]) -> tuple[str, ...]:
    return tuple(_conditioned_service_key(item) for item in items)


def _compile_dynamic_binding_policy(
    value: Any,
    *,
    present: bool,
    path: str,
    diagnostics: list[Diagnostic],
) -> dict[str, Any]:
    fallback = {
        "allowed_entity_kinds": sorted(_CONTROLLABLE_KINDS),
        "implicit": "scenario_aliases",
        "mode": "dynamic",
    }
    if not present:
        diagnostics.append(
            Diagnostic(
                code="PLUGIN_DYNAMIC_BINDINGS_REQUIRED",
                message="fastsim-component/2 Plugin semantics require a dynamic bindings declaration",
                path=path,
            )
        )
        return fallback
    if not isinstance(value, Mapping):
        diagnostics.append(Diagnostic(code="MAPPING_REQUIRED", message="bindings must be a mapping", path=path))
        return fallback
    declaration = dict(value)
    for field in sorted(set(declaration) - _DYNAMIC_BINDING_FIELDS, key=str):
        diagnostics.append(
            Diagnostic(
                code="UNKNOWN_PLUGIN_BINDING_FIELD",
                message="dynamic bindings accept only mode, implicit, and allowed_entity_kinds",
                path=f"{path}.{field}",
            )
        )
    for field in sorted(_DYNAMIC_BINDING_FIELDS - set(declaration)):
        diagnostics.append(
            Diagnostic(
                code="PLUGIN_BINDING_FIELD_REQUIRED",
                message="dynamic binding declaration field is required",
                path=f"{path}.{field}",
            )
        )
    if declaration.get("mode") != "dynamic":
        diagnostics.append(
            Diagnostic(
                code="PLUGIN_BINDING_MODE_UNSUPPORTED",
                message="fastsim-component/2 supports only bindings.mode: dynamic",
                path=f"{path}.mode",
                actual=declaration.get("mode"),
            )
        )
    if declaration.get("implicit") != "scenario_aliases":
        diagnostics.append(
            Diagnostic(
                code="PLUGIN_BINDING_IMPLICIT_UNSUPPORTED",
                message="dynamic bindings require implicit: scenario_aliases",
                path=f"{path}.implicit",
                actual=declaration.get("implicit"),
            )
        )
    kinds = _validated_unique_strings(declaration.get("allowed_entity_kinds"))
    if kinds is None or not kinds or not set(kinds) <= _CONTROLLABLE_KINDS:
        diagnostics.append(
            Diagnostic(
                code="INVALID_PLUGIN_BINDING_ENTITY_KIND",
                message="allowed_entity_kinds must be a non-empty unique subset of articulation and robot",
                path=f"{path}.allowed_entity_kinds",
                actual=declaration.get("allowed_entity_kinds"),
                suggestions=tuple(sorted(_CONTROLLABLE_KINDS)),
            )
        )
        kinds = sorted(_CONTROLLABLE_KINDS)
    return {
        "allowed_entity_kinds": kinds,
        "implicit": "scenario_aliases",
        "mode": "dynamic",
    }


def _compile_service_dependencies(
    value: Any,
    *,
    present: bool,
    path: str,
    diagnostics: list[Diagnostic],
) -> dict[str, list[str | dict[str, Any]]]:
    if not present:
        diagnostics.append(
            Diagnostic(
                code="PLUGIN_SERVICES_REQUIRED",
                message="fastsim-component/2 Plugin semantics require services.required/optional",
                path=path,
            )
        )
        return {"optional": [], "required": []}
    if not isinstance(value, Mapping):
        diagnostics.append(Diagnostic(code="MAPPING_REQUIRED", message="services must be a mapping", path=path))
        return {"optional": [], "required": []}
    declaration = dict(value)
    for field in sorted(set(declaration) - _SERVICE_DECLARATION_FIELDS, key=str):
        diagnostics.append(
            Diagnostic(
                code="UNKNOWN_PLUGIN_SERVICE_FIELD",
                message="services accept only required and optional dependency lists",
                path=f"{path}.{field}",
            )
        )
    for field in sorted(_SERVICE_DECLARATION_FIELDS - set(declaration)):
        diagnostics.append(
            Diagnostic(
                code="PLUGIN_SERVICE_FIELD_REQUIRED",
                message="service dependency list is required",
                path=f"{path}.{field}",
            )
        )
    result: dict[str, list[str | dict[str, Any]]] = {}
    for field in ("required", "optional"):
        services = _compile_conditioned_service_items(
            declaration.get(field, []),
            allowed=_PUBLIC_PLUGIN_SERVICES,
            path=f"{path}.{field}",
            diagnostics=diagnostics,
            invalid_code="INVALID_PLUGIN_SERVICE_DEPENDENCY",
            unsupported_code="PLUGIN_SERVICE_UNSUPPORTED",
        )
        if services is None:
            diagnostics.append(
                Diagnostic(
                    code="INVALID_PLUGIN_SERVICE_DEPENDENCY",
                    message="service dependencies must be unique stable public service keys",
                    path=f"{path}.{field}",
                    actual=declaration.get(field),
                )
            )
            services = []
        result[field] = services
    required_keys = set(_service_keys(result["required"]))
    optional_keys = set(_service_keys(result["optional"]))
    duplicate = sorted(required_keys & optional_keys)
    if duplicate:
        diagnostics.append(
            Diagnostic(
                code="DUPLICATE_PLUGIN_SERVICE_DEPENDENCY",
                message="a service cannot be both required and optional",
                path=path,
                actual=duplicate,
            )
        )
        result["optional"] = [
            item for item in result["optional"] if _conditioned_service_key(item) not in set(duplicate)
        ]
    planning_capture_service = _planning_capture_service_key()
    if planning_capture_service in required_keys:
        missing = sorted(_PLANNING_CAPTURE_CONTROL_SERVICES - required_keys)
        if missing:
            diagnostics.append(
                Diagnostic(
                    code="PLUGIN_PLANNING_CAPTURE_REQUIRED_SERVICES_MISSING",
                    message="required planning.capture needs required control and control.targets dependencies",
                    path=f"{path}.required",
                    actual=missing,
                    suggestions=tuple(sorted(_PLANNING_CAPTURE_CONTROL_SERVICES)),
                )
            )
    elif planning_capture_service in optional_keys:
        declared = required_keys | optional_keys
        missing = sorted(_PLANNING_CAPTURE_CONTROL_SERVICES - declared)
        if missing:
            diagnostics.append(
                Diagnostic(
                    code="PLUGIN_PLANNING_CAPTURE_REQUIRED_SERVICES_MISSING",
                    message="optional planning.capture needs declared control and control.targets dependencies",
                    path=f"{path}.optional",
                    actual=missing,
                    suggestions=tuple(sorted(_PLANNING_CAPTURE_CONTROL_SERVICES)),
                )
            )
    return result


def _compile_observation_demand_declaration(
    value: Any,
    *,
    present: bool,
    path: str,
    diagnostics: list[Diagnostic],
) -> dict[str, Any] | None:
    """Validate one generic, config-driven observation-demand declaration."""

    if not present:
        return None
    if not isinstance(value, Mapping):
        diagnostics.append(
            Diagnostic(
                code="MAPPING_REQUIRED",
                message="observation_demand must be a mapping",
                path=path,
            )
        )
        return {"expansion": {"selector": "", "values": {}}, "selectors": []}
    declaration = dict(value)
    for field in sorted(set(declaration) - _OBSERVATION_DEMAND_FIELDS, key=str):
        diagnostics.append(
            Diagnostic(
                code="UNKNOWN_PLUGIN_OBSERVATION_DEMAND_FIELD",
                message="observation_demand accepts only selectors and expansion",
                path=f"{path}.{field}",
            )
        )
    for field in sorted(_OBSERVATION_DEMAND_FIELDS - set(declaration)):
        diagnostics.append(
            Diagnostic(
                code="PLUGIN_OBSERVATION_DEMAND_FIELD_REQUIRED",
                message="observation_demand declaration field is required",
                path=f"{path}.{field}",
            )
        )

    selectors_value = declaration.get("selectors", [])
    selectors: list[str] = []
    if not isinstance(selectors_value, list):
        diagnostics.append(
            Diagnostic(
                code="INVALID_PLUGIN_OBSERVATION_DEMAND_SELECTOR",
                message="observation demand selectors must be a list of bounded dotted config paths",
                path=f"{path}.selectors",
                actual=selectors_value,
            )
        )
    else:
        for index, selector in enumerate(selectors_value):
            selector_path = f"{path}.selectors.{index}"
            if not _valid_config_selector_path(selector):
                diagnostics.append(
                    Diagnostic(
                        code="INVALID_PLUGIN_OBSERVATION_DEMAND_SELECTOR",
                        message="selector paths accept identifiers and '*' mapping-key segments only",
                        path=selector_path,
                        actual=selector,
                    )
                )
                continue
            assert isinstance(selector, str)
            if selector in selectors:
                diagnostics.append(
                    Diagnostic(
                        code="DUPLICATE_PLUGIN_OBSERVATION_DEMAND_SELECTOR",
                        message="observation demand selector paths must be unique",
                        path=selector_path,
                        actual=selector,
                    )
                )
                continue
            selectors.append(selector)

    expansion_value = declaration.get("expansion", {})
    expansion_selector = ""
    expansion_values: dict[str, str] = {}
    if not isinstance(expansion_value, Mapping):
        diagnostics.append(
            Diagnostic(
                code="MAPPING_REQUIRED",
                message="observation demand expansion must be a mapping",
                path=f"{path}.expansion",
            )
        )
    else:
        expansion = dict(expansion_value)
        for field in sorted(set(expansion) - _OBSERVATION_DEMAND_EXPANSION_FIELDS, key=str):
            diagnostics.append(
                Diagnostic(
                    code="UNKNOWN_PLUGIN_OBSERVATION_DEMAND_EXPANSION_FIELD",
                    message="observation demand expansion accepts only selector and values",
                    path=f"{path}.expansion.{field}",
                )
            )
        for field in sorted(_OBSERVATION_DEMAND_EXPANSION_FIELDS - set(expansion)):
            diagnostics.append(
                Diagnostic(
                    code="PLUGIN_OBSERVATION_DEMAND_EXPANSION_FIELD_REQUIRED",
                    message="observation demand expansion field is required",
                    path=f"{path}.expansion.{field}",
                )
            )
        selector = expansion.get("selector")
        if not _valid_config_value_path(selector):
            diagnostics.append(
                Diagnostic(
                    code="INVALID_PLUGIN_OBSERVATION_DEMAND_EXPANSION",
                    message="expansion selector must be a bounded dotted config path without wildcards",
                    path=f"{path}.expansion.selector",
                    actual=selector,
                )
            )
        else:
            assert isinstance(selector, str)
            expansion_selector = selector
        values = expansion.get("values")
        if not isinstance(values, Mapping) or not values:
            diagnostics.append(
                Diagnostic(
                    code="INVALID_PLUGIN_OBSERVATION_DEMAND_EXPANSION",
                    message="expansion values must map config literals to supported expansion names",
                    path=f"{path}.expansion.values",
                    actual=values,
                )
            )
        else:
            for literal, expansion_name in sorted(values.items(), key=lambda item: str(item[0])):
                literal_path = f"{path}.expansion.values.{literal}"
                if (
                    not isinstance(literal, str)
                    or _IDENTIFIER_RE.fullmatch(literal) is None
                    or not isinstance(expansion_name, str)
                    or expansion_name not in _OBSERVATION_DEMAND_EXPANSIONS
                ):
                    diagnostics.append(
                        Diagnostic(
                            code="INVALID_PLUGIN_OBSERVATION_DEMAND_EXPANSION",
                            message=(
                                "expansion values require stable string keys and either none or "
                                "all_numeric_scene_channels"
                            ),
                            path=literal_path,
                            actual=expansion_name,
                            suggestions=tuple(sorted(_OBSERVATION_DEMAND_EXPANSIONS)),
                        )
                    )
                    continue
                expansion_values[literal] = expansion_name
    return {
        "expansion": {
            "selector": expansion_selector,
            "values": {key: expansion_values[key] for key in sorted(expansion_values)},
        },
        "selectors": sorted(selectors),
    }


def _compile_media_demand_declaration(
    value: Any,
    *,
    present: bool,
    path: str,
    diagnostics: list[Diagnostic],
) -> dict[str, Any] | None:
    """Validate one config-driven encoded-camera demand declaration."""

    if not present:
        return None
    if not isinstance(value, Mapping):
        diagnostics.append(Diagnostic(code="MAPPING_REQUIRED", message="media_demand must be a mapping", path=path))
        return {}
    declaration = dict(value)
    for field in sorted(set(declaration) - _MEDIA_DEMAND_FIELDS, key=str):
        diagnostics.append(
            Diagnostic(
                code="UNKNOWN_PLUGIN_MEDIA_DEMAND_FIELD",
                message="media_demand contains an unsupported field",
                path=f"{path}.{field}",
            )
        )
    for field in sorted(_MEDIA_DEMAND_FIELDS - set(declaration)):
        diagnostics.append(
            Diagnostic(
                code="PLUGIN_MEDIA_DEMAND_FIELD_REQUIRED",
                message="media_demand declaration field is required",
                path=f"{path}.{field}",
            )
        )
    collection = declaration.get("collection")
    if not _valid_config_value_path(collection):
        diagnostics.append(
            Diagnostic(
                code="INVALID_PLUGIN_MEDIA_DEMAND_COLLECTION",
                message="media_demand.collection must be a bounded dotted config path",
                path=f"{path}.collection",
                actual=collection,
            )
        )
        collection = ""
    fields: dict[str, str] = {}
    for name in ("source", "encoding", "quality", "required"):
        field = declaration.get(name)
        if not isinstance(field, str) or _IDENTIFIER_RE.fullmatch(field) is None:
            diagnostics.append(
                Diagnostic(
                    code="INVALID_PLUGIN_MEDIA_DEMAND_ITEM_FIELD",
                    message="media demand item field names must be identifiers",
                    path=f"{path}.{name}",
                    actual=field,
                )
            )
            field = ""
        fields[name] = field
    default_encoding = declaration.get("default_encoding")
    if default_encoding != "jpeg":
        diagnostics.append(
            Diagnostic(
                code="PLUGIN_MEDIA_DEMAND_ENCODING_UNSUPPORTED",
                message="the accelerated media v1 declaration default_encoding must be jpeg",
                path=f"{path}.default_encoding",
                actual=default_encoding,
            )
        )
        default_encoding = "jpeg"
    default_quality = declaration.get("default_quality")
    if type(default_quality) is not int or not 1 <= default_quality <= 100:
        diagnostics.append(
            Diagnostic(
                code="INVALID_PLUGIN_MEDIA_DEMAND_QUALITY",
                message="media_demand.default_quality must be an exact integer in [1, 100]",
                path=f"{path}.default_quality",
                actual=default_quality,
            )
        )
        default_quality = 92
    return {
        "collection": collection,
        **fields,
        "default_encoding": default_encoding,
        "default_quality": default_quality,
    }


def _compile_control_discovery(
    value: Any,
    *,
    present: bool,
    required: bool,
    path: str,
    diagnostics: list[Diagnostic],
) -> dict[str, str]:
    if not present:
        if required:
            diagnostics.append(
                Diagnostic(
                    code="PLUGIN_CONTROL_DISCOVERY_REQUIRED",
                    message="a control_producer requires control.target_discovery",
                    path=path,
                )
            )
        return {}
    if not isinstance(value, Mapping):
        diagnostics.append(Diagnostic(code="MAPPING_REQUIRED", message="control must be a mapping", path=path))
        return {}
    declaration = dict(value)
    for field in sorted(set(declaration) - _CONTROL_DECLARATION_FIELDS, key=str):
        diagnostics.append(
            Diagnostic(
                code="UNKNOWN_PLUGIN_CONTROL_FIELD",
                message="control accepts only target_discovery",
                path=f"{path}.{field}",
            )
        )
    if declaration.get("target_discovery") != "bound_entities":
        diagnostics.append(
            Diagnostic(
                code="PLUGIN_CONTROL_DISCOVERY_UNSUPPORTED",
                message="control.target_discovery must be bound_entities",
                path=f"{path}.target_discovery",
                actual=declaration.get("target_discovery"),
            )
        )
        return {}
    return {"target_discovery": "bound_entities"}


def compile_plugin_semantics(
    component: ResolvedComponent,
    path: str,
    diagnostics: list[Diagnostic],
) -> dict[str, Any]:
    """Compile one already-v2 Plugin Manifest without legacy access defaults."""

    component_semantics = thaw(component.semantics)
    plugin_semantics = component_semantics.get("plugin") if isinstance(component_semantics, dict) else None
    compiled = validate_plugin_manifest_v2_semantics(
        plugin_semantics,
        path=f"{path}.use.semantics.plugin",
        diagnostics=diagnostics,
    )
    has_control_capability = "plugin.control_producer" in component.capabilities
    if compiled["role"] == "control_producer" and not has_control_capability:
        diagnostics.append(
            Diagnostic(
                code="PLUGIN_ROLE_CAPABILITY_MISMATCH",
                message="a control_producer role must declare capability plugin.control_producer",
                path=f"{path}.use",
            )
        )
    if compiled["control"] and not has_control_capability:
        diagnostics.append(
            Diagnostic(
                code="PLUGIN_CONTROL_CAPABILITY_REQUIRED",
                message="control target discovery requires capability plugin.control_producer",
                path=f"{path}.use",
            )
        )
    return {
        "artifact_selectors": compiled["artifact_selectors"],
        "binding_policy": compiled["binding_policy"],
        "control_capable": has_control_capability,
        "control": compiled["control"],
        "configuration": compiled["configuration"],
        "observation_demand": compiled["observation_demand"],
        "media_demand": compiled["media_demand"],
        "recording_sources": compiled["recording_sources"],
        "role": compiled["role"],
        "scenario_inputs": compiled["scenario_inputs"],
        "service_dependencies": compiled["service_dependencies"],
        "session_defaults": compiled["session_defaults"],
    }


def compile_plugin_bindings(
    value: Any,
    *,
    present: bool,
    requirements: dict[str, Any],
    default_robot: Any,
    scene: dict[str, Any],
    entity_aliases: dict[str, str],
    path: str,
    diagnostics: list[Diagnostic],
) -> tuple[dict[str, str], set[str]]:
    """Resolve arbitrary author roles or derive stable Scenario-alias roles."""

    del default_robot
    allowed_kinds = frozenset(requirements.get("allowed_entity_kinds", ()))
    if not present:
        implicit_bindings = {
            qualified.partition(".")[2] or qualified: qualified
            for qualified in _available_qualified_entities(scene, allowed_kinds)
        }
        return (
            {role: implicit_bindings[role] for role in sorted(implicit_bindings)},
            set(implicit_bindings),
        )
    if not isinstance(value, Mapping):
        diagnostics.append(
            Diagnostic(code="MAPPING_REQUIRED", message="bindings must be a mapping", path=f"{path}.bindings")
        )
        return {}, set()

    normalized: dict[str, str] = {}
    spec = {"kinds": sorted(allowed_kinds)}
    for role, entity_ref in sorted(value.items(), key=lambda item: str(item[0])):
        role_path = f"{path}.bindings.{role}"
        if not isinstance(role, str) or _IDENTIFIER_RE.fullmatch(role) is None:
            diagnostics.append(
                Diagnostic(
                    code="INVALID_PLUGIN_BINDING_ROLE",
                    message="binding role names must be valid identifiers",
                    path=role_path,
                    actual=role,
                )
            )
            continue
        qualified = entity_aliases.get(entity_ref) if isinstance(entity_ref, str) else None
        if qualified is None:
            diagnostics.append(
                Diagnostic(
                    code="ENTITY_REFERENCE_NOT_FOUND",
                    message="binding must name a stable configured Scenario entity alias",
                    path=role_path,
                    actual=entity_ref,
                    suggestions=_available_entity_names(scene, allowed_kinds),
                )
            )
            continue
        if _binding_entity_is_valid(qualified, spec, scene, role_path, entity_ref, diagnostics):
            normalized[role] = qualified
    return {role: normalized[role] for role in sorted(normalized)}, set()


def materialize_plugin_requirements(
    *,
    binding_policy: dict[str, Any],
    service_dependencies: dict[str, list[str | dict[str, Any]]],
    backend_capabilities: frozenset[str],
    scenario_inputs: dict[str, str],
    control_discovery: dict[str, str],
    control_capable: bool,
    bindings: dict[str, str],
    default_robot: str | None,
    scene: dict[str, Any],
    scenario_sections: frozenset[str],
    artifacts: dict[str, dict[str, Any]],
    observation_demand: dict[str, Any] | None,
    media_demand: dict[str, Any] | None,
    recording_sources: list[str | dict[str, Any]] | None,
    backend: str,
    config: dict[str, Any],
    path: str,
    diagnostics: list[Diagnostic],
) -> dict[str, Any]:
    """Expand v2 requirements against the exact current Run universe."""

    del binding_policy
    binding_requirements: dict[str, dict[str, Any]] = {}
    control_groups: dict[str, list[str]] = {}
    for role, qualified in sorted(bindings.items()):
        entity = _scene_entity(scene, qualified)
        if not isinstance(entity, dict):
            continue
        kind = entity.get("kind")
        if isinstance(kind, str):
            binding_requirements[role] = {"kinds": [kind], "required": True}
        if control_capable and control_discovery.get("target_discovery") == "bound_entities":
            groups = entity.get("semantics", {}).get("groups", {})
            if isinstance(groups, dict) and groups:
                control_groups[role] = sorted(str(group) for group in groups)

    compiled_observation_demand = _materialize_plugin_observation_demand(
        config,
        observation_demand,
        default_robot=default_robot,
        scene=scene,
        path=path,
        diagnostics=diagnostics,
    )
    compiled_media_demand = _materialize_plugin_media_demand(
        config,
        media_demand,
        scene=scene,
        backend=backend,
        path=path,
        diagnostics=diagnostics,
    )
    observation_channels = (
        _discover_plugin_observation_channels(scene, default_robot=default_robot)
        if compiled_observation_demand is None
        else compiled_observation_demand
    )
    available_services = {
        "checkpoint",
        "control.audit",
        "event.subscribe",
        "event.publish",
        "frame.query",
        "run.lifecycle",
        "run.manifest",
        "run.output",
        "run.info",
        "physics.hold",
        "render.state.apply",
        "render.state.capture",
        "scene.geometry",
        "scene.query",
        "visualization",
    }
    scene_command_service, scene_command_available = _scene_command_service_availability(backend_capabilities)
    if scene_command_available:
        available_services.add(scene_command_service)
    if any(mode != "none" and section in scenario_sections for section, mode in scenario_inputs.items()):
        available_services.add(_SCENARIO_READ_SERVICE_KEY)
    if any(control_groups.values()):
        available_services.update({"control", "control.targets", _planning_capture_service_key()})
    if observation_channels:
        available_services.add("observations")
    if compiled_media_demand:
        available_services.add("media")
    if artifacts:
        available_services.add("artifact.read")
    fluids = scene.get("fluids", {})
    if isinstance(fluids, Mapping) and any(
        isinstance(entity, Mapping) and entity.get("enabled", True) for entity in fluids.values()
    ):
        available_services.update({"fluid.audit", "fluid.emitters", "fluid.replay"})
    available_services &= set(_PUBLIC_PLUGIN_SERVICES)

    required = set(
        _materialize_conditioned_services(
            service_dependencies.get("required", ()),
            config,
            path=f"{path}.use.semantics.plugin.services.required",
            diagnostics=diagnostics,
        )
    )
    optional = set(
        _materialize_conditioned_services(
            service_dependencies.get("optional", ()),
            config,
            path=f"{path}.use.semantics.plugin.services.optional",
            diagnostics=diagnostics,
        )
    )
    missing = sorted(required - available_services)
    for service in missing:
        diagnostics.append(
            Diagnostic(
                code="PLUGIN_REQUIRED_SERVICE_UNAVAILABLE",
                message="required Plugin service is unavailable in the exact current Run",
                path=f"{path}.use",
                actual=service,
                suggestions=tuple(sorted(available_services)),
            )
        )
    requirements: dict[str, Any] = {
        "bindings": binding_requirements,
        "control_groups": _sorted_role_lists(control_groups),
        "observation_channels": observation_channels,
        "services": sorted((required | optional) & available_services),
    }
    if scenario_inputs:
        requirements["scenario_inputs"] = copy.deepcopy(scenario_inputs)
    if artifacts:
        requirements["artifacts"] = copy.deepcopy(artifacts)
    if compiled_observation_demand is not None:
        requirements["observation_demand"] = list(compiled_observation_demand)
    if media_demand is not None:
        requirements["media_demand"] = copy.deepcopy(compiled_media_demand)
    if recording_sources is not None:
        selected_recording_sources = _materialize_conditioned_services(
            recording_sources,
            config,
            path=f"{path}.use.semantics.plugin.recording_sources",
            diagnostics=diagnostics,
        )
        effective_recording_sources = sorted(set(selected_recording_sources) & set(requirements["services"]))
        if "observations" in effective_recording_sources and not compiled_observation_demand:
            effective_recording_sources.remove("observations")
        requirements["recording_sources"] = effective_recording_sources
    return requirements


def materialize_plugin_service_dependencies(
    service_dependencies: Mapping[str, Iterable[str | Mapping[str, Any]]],
    config: Mapping[str, Any],
    *,
    path: str,
    diagnostics: list[Diagnostic],
) -> dict[str, list[str]]:
    """Select exact required and optional service keys for one Plugin config."""

    return {
        field: list(
            _materialize_conditioned_services(
                service_dependencies.get(field, ()),
                config,
                path=f"{path}.{field}",
                diagnostics=diagnostics,
            )
        )
        for field in ("required", "optional")
    }


def _materialize_conditioned_services(
    declarations: Iterable[str | Mapping[str, Any]],
    config: Mapping[str, Any],
    *,
    path: str,
    diagnostics: list[Diagnostic],
) -> tuple[str, ...]:
    selected: list[str] = []
    for index, declaration in enumerate(declarations):
        service = _conditioned_service_key(declaration)
        if type(declaration) is str:
            selected.append(service)
            continue
        when = declaration.get("when")
        if not isinstance(when, Mapping):
            continue
        if _materialize_service_condition(
            when,
            config,
            path=f"{path}.{index}.when",
            diagnostics=diagnostics,
        ):
            selected.append(service)
    return tuple(sorted(selected))


def _materialize_service_condition(
    condition: Mapping[str, Any],
    config: Mapping[str, Any],
    *,
    path: str,
    diagnostics: list[Diagnostic],
) -> bool:
    branches = condition.get("any")
    if isinstance(branches, list):
        return any(
            _materialize_service_condition(branch, config, path=f"{path}.any.{index}", diagnostics=diagnostics)
            for index, branch in enumerate(branches)
            if isinstance(branch, Mapping)
        )
    config_path = condition.get("path")
    if type(config_path) is not str:
        return False
    value: Any = config
    for segment in config_path.split("."):
        if not isinstance(value, Mapping) or segment not in value:
            diagnostics.append(
                Diagnostic(
                    code="PLUGIN_CONDITION_CONFIG_PATH_MISSING",
                    message="conditioned service path is absent from materialized Plugin config",
                    path=f"{path}.path",
                    actual=config_path,
                )
            )
            return False
        value = value[segment]
    return type(value) is type(condition.get("equals")) and value == condition.get("equals")


def _materialize_plugin_media_demand(
    config: dict[str, Any],
    declaration: dict[str, Any] | None,
    *,
    scene: dict[str, Any],
    backend: str,
    path: str,
    diagnostics: list[Diagnostic],
) -> list[dict[str, Any]]:
    if declaration is None or backend != "isaaclab":
        return []
    collection_path = declaration.get("collection")
    if not isinstance(collection_path, str) or not collection_path:
        return []
    value: Any = config
    for segment in collection_path.split("."):
        if not isinstance(value, dict) or segment not in value:
            diagnostics.append(
                Diagnostic(
                    code="PLUGIN_MEDIA_DEMAND_COLLECTION_MISSING",
                    message="media demand collection is absent from merged plugin config",
                    path=f"{path}.config.{collection_path}",
                )
            )
            return []
        value = value[segment]
    if not isinstance(value, dict):
        diagnostics.append(
            Diagnostic(
                code="PLUGIN_MEDIA_DEMAND_COLLECTION_MAPPING_REQUIRED",
                message="media demand collection must be a mapping",
                path=f"{path}.config.{collection_path}",
            )
        )
        return []
    catalog = _scene_observation_channel_descriptors(scene, default_robot=None)
    result: list[dict[str, Any]] = []
    source_field = declaration.get("source")
    encoding_field = declaration.get("encoding")
    quality_field = declaration.get("quality")
    required_field = declaration.get("required")
    for alias, raw_item in sorted(value.items(), key=lambda item: str(item[0])):
        item_path = f"{path}.config.{collection_path}.{alias}"
        if not isinstance(alias, str) or _IDENTIFIER_RE.fullmatch(alias) is None or not isinstance(raw_item, dict):
            diagnostics.append(
                Diagnostic(
                    code="INVALID_PLUGIN_MEDIA_DEMAND_ITEM",
                    message="media demand entries require stable identifier keys and mapping values",
                    path=item_path,
                )
            )
            continue
        source = raw_item.get(source_field) if isinstance(source_field, str) else None
        encoding = (
            raw_item.get(encoding_field, declaration.get("default_encoding"))
            if isinstance(encoding_field, str)
            else None
        )
        quality = (
            raw_item.get(quality_field, declaration.get("default_quality")) if isinstance(quality_field, str) else None
        )
        required = raw_item.get(required_field) if isinstance(required_field, str) else None
        descriptor = catalog.get(source) if isinstance(source, str) else None
        if descriptor is None or descriptor.get("schema") != "sensor.camera.rgb@1":
            diagnostics.append(
                Diagnostic(
                    code="PLUGIN_MEDIA_DEMAND_SOURCE_NOT_FOUND",
                    message="media demand source must select an enabled camera RGB observation channel",
                    path=f"{item_path}.{source_field}",
                    actual=source,
                )
            )
            continue
        if encoding != "jpeg":
            # PNG remains on the existing lossless CPU path in this vertical slice.
            continue
        if type(quality) is not int or not 1 <= quality <= 100 or type(required) is not bool:
            diagnostics.append(
                Diagnostic(
                    code="INVALID_PLUGIN_MEDIA_DEMAND_ITEM",
                    message="JPEG media demand requires quality [1,100] and a boolean required flag",
                    path=item_path,
                )
            )
            continue
        result.append(
            {
                "alias": alias,
                "source_channel": source,
                "encoding": "jpeg",
                "media_type": "image/jpeg",
                "quality": quality,
                "color_space": "srgb",
                "chroma_subsampling": "4:4:4",
                "required": required,
            }
        )
    return result


def _materialize_plugin_observation_demand(
    config: dict[str, Any],
    declaration: dict[str, Any] | None,
    *,
    default_robot: str | None,
    scene: dict[str, Any],
    path: str,
    diagnostics: list[Diagnostic],
) -> list[str] | None:
    if declaration is None:
        return None
    catalog = _scene_observation_channel_descriptors(scene, default_robot=default_robot)
    selected: set[str] = set()
    for index, selector in enumerate(declaration.get("selectors", ())):
        if not isinstance(selector, str):
            continue
        values = _select_config_values(
            config,
            selector,
            path=path,
            selector_path=f"semantics.plugin.observation_demand.selectors.{index}",
            diagnostics=diagnostics,
        )
        for value, concrete_path in values.values():
            if not isinstance(value, str) or value not in catalog:
                diagnostics.append(
                    Diagnostic(
                        code="PLUGIN_OBSERVATION_DEMAND_CHANNEL_NOT_FOUND",
                        message="selected observation channel is absent from the exact enabled scene",
                        path=f"{path}.config.{concrete_path}",
                        actual=value,
                        suggestions=tuple(sorted(catalog)[:64]),
                    )
                )
                continue
            selected.add(value)

    expansion = declaration.get("expansion", {})
    if isinstance(expansion, dict):
        selector = expansion.get("selector")
        values = expansion.get("values", {})
        if isinstance(selector, str) and selector and isinstance(values, dict):
            matches = _select_config_values(
                config,
                selector,
                path=path,
                selector_path="semantics.plugin.observation_demand.expansion.selector",
                diagnostics=diagnostics,
            )
            if not matches:
                diagnostics.append(
                    Diagnostic(
                        code="PLUGIN_OBSERVATION_DEMAND_EXPANSION_VALUE_MISSING",
                        message="observation demand expansion selector is absent from merged plugin config",
                        path=f"{path}.config.{selector}",
                    )
                )
            else:
                mode, concrete_path = next(iter(matches.values()))
                expansion_name = values.get(mode) if isinstance(mode, str) else None
                if expansion_name is None:
                    diagnostics.append(
                        Diagnostic(
                            code="PLUGIN_OBSERVATION_DEMAND_EXPANSION_VALUE_UNSUPPORTED",
                            message="merged plugin config value has no declared observation-demand expansion",
                            path=f"{path}.config.{concrete_path}",
                            actual=mode,
                            suggestions=tuple(sorted(values)),
                        )
                    )
                elif expansion_name == "all_numeric_scene_channels":
                    selected.update(
                        channel
                        for channel, descriptor in catalog.items()
                        if _is_finite_numeric_non_media_channel(channel, descriptor)
                    )
    return sorted(selected)


def _scene_observation_channel_descriptors(
    scene: dict[str, Any],
    *,
    default_robot: str | None,
) -> dict[str, dict[str, Any]]:
    descriptors: dict[str, dict[str, Any]] = {}
    for group in sorted(_ENTITY_GROUPS_BY_KIND.values()):
        group_value = scene.get(group)
        if group == "environment":
            entities: tuple[tuple[str, Any], ...] = (("environment", group_value),)
        elif isinstance(group_value, dict):
            entities = tuple((f"{group}.{name}", entity) for name, entity in sorted(group_value.items()))
        else:
            entities = ()
        for qualified, entity in entities:
            if not isinstance(entity, dict) or not entity.get("enabled", True):
                continue
            semantics = entity.get("semantics")
            frames = semantics.get("planning_frames", {}) if isinstance(semantics, dict) else {}
            entries = frames.get("entries", {}) if isinstance(frames, dict) else {}
            for name, entry in entries.items():
                if not isinstance(entry, dict) or not entry.get("owner_link"):
                    continue
                if entry.get("source", {}).get("kind") not in {"native_named", "link"}:
                    continue
                for suffix, size, unit in (("position", 3, "m"), ("quaternion_xyzw", 4, "dimensionless")):
                    descriptors[f"{qualified}.frames.{name}.{suffix}"] = {
                        "shape": [size],
                        "dtype": "float64",
                        "frame": "world",
                        "unit": unit,
                        "schema": f"frame.{suffix}@1",
                    }
            native_names = [
                name for name, entry in entries.items()
                if isinstance(entry, dict) and entry.get("owner_link")
                and entry.get("source", {}).get("kind") in {"native_named", "link"}
            ]
            for name in native_names:
                if entries[name].get("kind") != "ee":
                    continue
                for reference in native_names:
                    if entries[reference].get("kind") != "reference":
                        continue
                    for suffix in ("position", "quaternion_xyzw"):
                        base = descriptors[f"{qualified}.frames.{name}.{suffix}"]
                        descriptors[f"{qualified}.frames.{name}.relative_to.{reference}.{suffix}"] = {
                            **base, "frame": f"{qualified}.frames.{reference}",
                        }
            declared = semantics.get("channels") if isinstance(semantics, dict) else None
            if not isinstance(declared, dict):
                continue
            for channel, descriptor in sorted(declared.items(), key=lambda item: str(item[0])):
                if (
                    isinstance(channel, str)
                    and _SCOPE_NAME_RE.fullmatch(channel) is not None
                    and isinstance(descriptor, dict)
                ):
                    descriptors[f"{qualified}.{channel}"] = descriptor
    descriptors.update(_default_robot_joint_observation_descriptors(scene, default_robot=default_robot))
    return descriptors


def _is_finite_numeric_non_media_channel(channel: str, descriptor: dict[str, Any]) -> bool:
    shape = descriptor.get("shape")
    dtype = descriptor.get("dtype")
    if (
        not isinstance(shape, list)
        or not shape
        or any(type(size) is not int or size <= 0 for size in shape)
        or not isinstance(dtype, str)
        or _NUMERIC_OBSERVATION_DTYPE_RE.fullmatch(dtype) is None
    ):
        return False
    if descriptor.get("media") is True or isinstance(descriptor.get("media_type"), str):
        return False
    schema = descriptor.get("schema")
    if isinstance(schema, str) and any(
        marker in schema.casefold()
        for marker in ("camera.rgb", "camera.depth", "camera.normals", "segmentation", "image")
    ):
        return False
    leaf = channel.rsplit(".", 1)[-1].casefold()
    return leaf not in {"rgb", "rgba", "depth", "normals", "segmentation"}


def _discover_plugin_observation_channels(scene: dict[str, Any], *, default_robot: str | None) -> list[str]:
    channels: set[str] = set()
    for group in sorted(_ENTITY_GROUPS_BY_KIND.values()):
        group_value = scene.get(group)
        entities: tuple[tuple[str, Any], ...]
        if group == "environment":
            entities = (("environment", group_value),)
        elif isinstance(group_value, dict):
            entities = tuple(sorted(group_value.items()))
        else:
            entities = ()
        for name, entity in entities:
            if not isinstance(entity, dict) or not entity.get("enabled", True):
                continue
            semantics = entity.get("semantics")
            declared = semantics.get("channels") if isinstance(semantics, dict) else None
            if not isinstance(declared, dict):
                continue
            for channel in declared:
                if isinstance(channel, str) and _SCOPE_NAME_RE.fullmatch(channel) is not None:
                    channels.add(f"{name}.{channel}")
    channels.update(_default_robot_joint_observation_descriptors(scene, default_robot=default_robot))
    return sorted(channels)


def _default_robot_joint_observation_descriptors(
    scene: dict[str, Any],
    *,
    default_robot: str | None,
) -> dict[str, dict[str, Any]]:
    """Mirror the canonical providers emitted by the UniRoboSim projection.

    The alias is safe only after the compiler has selected an enabled
    ``control.default_robot``.  In particular, this helper never picks the
    first robot in a multi-robot scene and never treats a non-robot
    articulation as the implicit ``robot`` provider.
    """

    if not isinstance(default_robot, str):
        return {}
    robots = scene.get("robots")
    robot = robots.get(default_robot) if isinstance(robots, dict) else None
    if not isinstance(robot, dict) or not robot.get("enabled", True):
        return {}
    semantics = robot.get("semantics")
    if not isinstance(semantics, dict):
        return {}
    joints = semantics.get("joints")
    units = semantics.get("joint_units")
    if (
        not isinstance(joints, list)
        or not joints
        or any(not isinstance(joint, str) or _SCOPE_NAME_RE.fullmatch(joint) is None for joint in joints)
        or len(set(joints)) != len(joints)
        or not isinstance(units, dict)
        or set(units) != set(joints)
    ):
        return {}
    position_units = [units[joint] for joint in joints]
    if any(unit not in {"m", "rad"} for unit in position_units):
        return {}

    common = {"dtype": "float64", "frame": "none"}
    if len(set(position_units)) == 1:
        position_unit = position_units[0]
        return {
            "robot.joint_position": {
                **common,
                "schema": "robot.joint-position@1",
                "shape": [len(joints)],
                "unit": position_unit,
            },
            "robot.joint_velocity": {
                **common,
                "schema": "robot.joint-velocity@1",
                "shape": [len(joints)],
                "unit": f"{position_unit}/s",
            },
        }

    descriptors: dict[str, dict[str, Any]] = {}
    for joint, position_unit in zip(joints, position_units, strict=True):
        descriptors[f"robot.joint_position.{joint}"] = {
            **common,
            "schema": "robot.joint-position-axis@1",
            "shape": [1],
            "unit": position_unit,
        }
        descriptors[f"robot.joint_velocity.{joint}"] = {
            **common,
            "schema": "robot.joint-velocity-axis@1",
            "shape": [1],
            "unit": f"{position_unit}/s",
        }
    return descriptors


def compile_plugin_access(
    value: Any,
    *,
    present: bool,
    policy_mode: str,
    role: str,
    control_capable: bool,
    requirements: dict[str, Any],
    defaults: dict[str, Any],
    bindings: dict[str, str],
    path: str,
    diagnostics: list[Diagnostic],
    mandatory: dict[str, Any] | None = None,
    scene: dict[str, Any] | None = None,
    planning_ceiling: dict[str, Any] | None = None,
) -> dict[str, Any]:
    """Expand omission/``all`` identically, or validate an exact restriction."""

    del defaults, mandatory, role
    allowed = {
        "services": list(requirements.get("services", [])),
        "control": copy.deepcopy(requirements.get("control_groups", {})),
        "observe": list(requirements.get("observation_channels", [])),
    }
    if not present or value == "all":
        requested = copy.deepcopy(allowed)
    elif isinstance(value, str):
        diagnostics.append(
            Diagnostic(
                code="INVALID_PLUGIN_ACCESS_SHORTHAND",
                message="Plugin access string must be exactly 'all'",
                path=f"{path}.access",
                actual=value,
                suggestions=("all",),
            )
        )
        requested = {"services": [], "control": {}, "observe": []}
    else:
        requested = _compile_access_scope(
            value,
            fallback={"services": [], "control": {}, "observe": []},
            path=f"{path}.access",
            diagnostics=diagnostics,
        )
    _validate_access_subset(
        requested,
        allowed,
        path=f"{path}.access",
        diagnostics=diagnostics,
        code=(
            "PLUGIN_ACCESS_EXCEEDS_DEPLOYMENT_LIMIT"
            if policy_mode == "exact_identity_allowlist"
            else "PLUGIN_ACCESS_EXCEEDS_AVAILABLE_UNIVERSE"
        ),
        message="requested Plugin access exceeds the exact Manifest/Run/deployment intersection",
    )
    if not control_capable and requested["control"]:
        diagnostics.append(
            Diagnostic(
                code="PLUGIN_CONTROL_CAPABILITY_REQUIRED",
                message="control access requires Manifest capability plugin.control_producer",
                path=f"{path}.access.control",
            )
        )
        requested["control"] = {}
    for binding_role in sorted(requested["control"]):
        if binding_role not in bindings:
            diagnostics.append(
                Diagnostic(
                    code="PLUGIN_ACCESS_BINDING_NOT_FOUND",
                    message="control access references an unresolved binding role",
                    path=f"{path}.access.control.{binding_role}",
                    suggestions=tuple(sorted(bindings)),
                )
            )
    if _planning_capture_service_key() in requested["services"]:
        missing = sorted(_PLANNING_CAPTURE_CONTROL_SERVICES - set(requested["services"]))
        if missing:
            diagnostics.append(
                Diagnostic(
                    code="PLUGIN_PLANNING_CAPTURE_ACCESS_INCOMPLETE",
                    message="planning.capture access requires explicit control and control.targets services",
                    path=f"{path}.access.services",
                    actual=missing,
                    suggestions=tuple(sorted(_PLANNING_CAPTURE_CONTROL_SERVICES)),
                )
            )
        if not any(requested["control"].values()):
            diagnostics.append(
                Diagnostic(
                    code="PLUGIN_PLANNING_CAPTURE_CONTROL_SCOPE_REQUIRED",
                    message="planning.capture access requires at least one authorized control target",
                    path=f"{path}.access.control",
                )
            )
    expected = requested.get("planning", {}).get("expected_motion_entities", [])
    if expected and _planning_capture_service_key() not in requested["services"]:
        diagnostics.append(
            Diagnostic(
                code="PLUGIN_PLANNING_SCOPE_REQUIRES_CAPTURE",
                message="expected motion scope requires planning.capture access",
                path=f"{path}.access.planning",
            )
        )
    for entity_id in expected:
        entity = _scene_entity(scene or {}, entity_id)
        if not isinstance(entity, dict) or entity.get("kind") != "object" or not entity.get("enabled", True):
            diagnostics.append(
                Diagnostic(
                    code="PLUGIN_PLANNING_ENTITY_INVALID",
                    message="expected motion scope requires an exact enabled scene object",
                    path=f"{path}.access.planning.expected_motion_entities",
                    actual=entity_id,
                )
            )
    if planning_ceiling is not None:
        extra = sorted(set(expected) - set(planning_ceiling.get("expected_motion_entities", [])))
        if extra:
            diagnostics.append(
                Diagnostic(
                    code="PLUGIN_ACCESS_EXCEEDS_DEPLOYMENT_LIMIT",
                    message="expected motion scope exceeds deployment ceiling",
                    path=f"{path}.access.planning",
                    actual=extra,
                )
            )
    return _sorted_access(requested)


__all__ = (
    "PLUGIN_PUBLIC_SERVICE_KEYS",
    "PLUGIN_RECORDING_SOURCE_SERVICE_KEYS",
    "apply_plugin_access_limit",
    "compile_plugin_access",
    "compile_plugin_access_limits",
    "compile_plugin_bindings",
    "compile_plugin_runtime",
    "compile_plugin_scenario_inputs",
    "compile_plugin_semantics",
    "compile_plugin_session",
    "derive_plugin_config_access",
    "materialize_plugin_requirements",
    "materialize_plugin_service_dependencies",
    "merge_plugin_config_access",
    "validate_plugin_control_groups",
    "validate_plugin_manifest_v2_semantics",
)
