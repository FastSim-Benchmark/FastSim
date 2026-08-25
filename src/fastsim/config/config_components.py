"""Generic compile-time component composition for Plugin private configuration.

The contract in this module deliberately knows nothing about Model, Teleop, or
any other Plugin product.  A Plugin Manifest opts in by declaring the config
paths which contain installable component selectors.  Those selectors and an
optional preset are resolved before an ApplicationRuntime is constructed.
"""

from __future__ import annotations

import re
from collections.abc import Mapping
from typing import Any

from fastsim.diagnostics import Diagnostic

CONFIG_COMPONENT_KIND = "config_component"
CONFIG_PRESET_KIND = "config_preset"
CONFIG_COMPONENT_SEMANTICS_SCHEMA = "fastsim-config-component/1"
CONFIG_PRESET_SEMANTICS_SCHEMA = "fastsim-config-preset/1"
PLUGIN_CONFIGURATION_SCHEMA = "fastsim-plugin-configuration/1"
CONFIG_COMPONENT_LOCK_SCHEMA = "fastsim-config-component-lock/1"
PLUGIN_CONFIGURATION_LOCK_SCHEMA = "fastsim-plugin-configuration-lock/1"

_CONFIG_COMPONENT_ROOT_FIELDS = {"config_component"}
_CONFIG_COMPONENT_FIELDS = {"api_version", "capability_digest", "runtime", "schema"}
_CONFIG_COMPONENT_RUNTIME_FIELDS = {
    "distribution",
    "distribution_version",
    "entry_point_group",
    "entry_point_name",
    "entry_point_value",
}
_CONFIG_PRESET_ROOT_FIELDS = {"config_preset"}
_CONFIG_PRESET_FIELDS = {"host", "parameters", "schema"}
_CONFIG_PRESET_HOST_FIELDS = {"identity", "version"}
_PLUGIN_CONFIGURATION_FIELDS = {"components", "schema"}

_CAPABILITY_DIGEST_RE = re.compile(r"^sha256:[0-9a-f]{64}$")
_DISTRIBUTION_RE = re.compile(r"^[A-Za-z0-9](?:[A-Za-z0-9._-]*[A-Za-z0-9])?$")
_DISTRIBUTION_VERSION_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9.!+_-]*$")
_ENTRY_POINT_GROUP_RE = re.compile(r"^[A-Za-z](?:[A-Za-z0-9._-]*[A-Za-z0-9])?$")
_ENTRY_POINT_NAME_RE = re.compile(r"^[A-Za-z0-9](?:[A-Za-z0-9_.:/-]*[A-Za-z0-9])?$")
_ENTRY_POINT_VALUE_RE = re.compile(
    r"^[A-Za-z_][A-Za-z0-9_]*(?:\.[A-Za-z_][A-Za-z0-9_]*)*:"
    r"[A-Za-z_][A-Za-z0-9_]*(?:\.[A-Za-z_][A-Za-z0-9_]*)*$"
)
_API_VERSION_RE = re.compile(r"^[a-z][a-z0-9._-]*/[1-9][0-9]*$")
_IDENTIFIER_RE = re.compile(r"^[A-Za-z][A-Za-z0-9_-]*$")
_CONFIG_PATH_SEGMENT_RE = re.compile(r"^[A-Za-z][A-Za-z0-9_-]*$")
_COMPONENT_ID_RE = re.compile(
    r"^[a-z][a-z0-9_-]*://[A-Za-z0-9][A-Za-z0-9_.-]*(?:/[A-Za-z0-9][A-Za-z0-9_.-]*)*$"
)
_PLUGIN_ID_RE = re.compile(r"^plugin://[a-z][a-z0-9_-]*(?:/[a-z][a-z0-9_-]*)+$")
_COMPONENT_VERSION_RE = re.compile(r"^(?:0|[1-9][0-9]*)\.(?:0|[1-9][0-9]*)\.(?:0|[1-9][0-9]*)$")


def validate_config_component_manifest_semantics(
    kind: str,
    semantics: Mapping[str, Any],
    diagnostics: list[Diagnostic],
    *,
    path: str = "semantics",
) -> None:
    """Validate the generic Registry metadata for a config component or preset."""

    if kind == CONFIG_COMPONENT_KIND:
        _compile_config_component_semantics(semantics, path=path, diagnostics=diagnostics)
    elif kind == CONFIG_PRESET_KIND:
        _compile_config_preset_semantics(semantics, path=path, diagnostics=diagnostics)


def compile_config_component_semantics(
    semantics: Mapping[str, Any],
    *,
    path: str,
    diagnostics: list[Diagnostic],
) -> dict[str, Any]:
    """Return normalized runtime provenance for one resolved config component."""

    return _compile_config_component_semantics(semantics, path=path, diagnostics=diagnostics)


def compile_config_preset_semantics(
    semantics: Mapping[str, Any],
    *,
    path: str,
    diagnostics: list[Diagnostic],
) -> dict[str, Any]:
    """Return normalized host and parameter bindings for one resolved preset."""

    return _compile_config_preset_semantics(semantics, path=path, diagnostics=diagnostics)


def compile_plugin_configuration_declaration(
    value: Any,
    *,
    present: bool,
    path: str,
    diagnostics: list[Diagnostic],
) -> dict[str, Any] | None:
    """Compile a Plugin Manifest's generic private-config composition declaration."""

    if not present:
        return None
    if not isinstance(value, Mapping):
        diagnostics.append(
            Diagnostic(
                code="MAPPING_REQUIRED",
                message="Plugin configuration composition must be a mapping",
                path=path,
            )
        )
        return {"schema": PLUGIN_CONFIGURATION_SCHEMA, "components": []}
    declaration = dict(value)
    _unknown_fields(
        declaration,
        _PLUGIN_CONFIGURATION_FIELDS,
        path=path,
        code="UNKNOWN_PLUGIN_CONFIGURATION_FIELD",
        diagnostics=diagnostics,
    )
    if declaration.get("schema") != PLUGIN_CONFIGURATION_SCHEMA:
        diagnostics.append(
            Diagnostic(
                code="UNSUPPORTED_PLUGIN_CONFIGURATION_SCHEMA",
                message=f"Plugin configuration schema must equal {PLUGIN_CONFIGURATION_SCHEMA!r}",
                path=f"{path}.schema",
                actual=declaration.get("schema"),
            )
        )
    raw_components = declaration.get("components")
    components: list[str] = []
    if not isinstance(raw_components, list) or not raw_components:
        diagnostics.append(
            Diagnostic(
                code="PLUGIN_CONFIGURATION_COMPONENTS_REQUIRED",
                message="Plugin configuration components must be a non-empty list of config paths",
                path=f"{path}.components",
                actual=raw_components,
            )
        )
    else:
        for index, raw_path in enumerate(raw_components):
            item_path = f"{path}.components.{index}"
            if not _valid_config_path(raw_path):
                diagnostics.append(
                    Diagnostic(
                        code="INVALID_PLUGIN_CONFIGURATION_COMPONENT_PATH",
                        message="component paths must contain one or more identifier segments",
                        path=item_path,
                        actual=raw_path,
                    )
                )
                continue
            assert isinstance(raw_path, str)
            if raw_path.split(".", 1)[0] in {"params", "preset"}:
                diagnostics.append(
                    Diagnostic(
                        code="RESERVED_PLUGIN_CONFIGURATION_COMPONENT_PATH",
                        message="component paths cannot be rooted at the preset authoring keys",
                        path=item_path,
                        actual=raw_path,
                    )
                )
                continue
            if raw_path in components:
                diagnostics.append(
                    Diagnostic(
                        code="DUPLICATE_PLUGIN_CONFIGURATION_COMPONENT_PATH",
                        message="component paths must be unique",
                        path=item_path,
                        actual=raw_path,
                    )
                )
                continue
            components.append(raw_path)
    ordered = sorted(components)
    for index, left in enumerate(ordered):
        for right in ordered[index + 1 :]:
            if right.startswith(f"{left}."):
                diagnostics.append(
                    Diagnostic(
                        code="OVERLAPPING_PLUGIN_CONFIGURATION_COMPONENT_PATH",
                        message="one component path cannot contain another component path",
                        path=f"{path}.components",
                        actual={"ancestor": left, "descendant": right},
                    )
                )
    return {"schema": PLUGIN_CONFIGURATION_SCHEMA, "components": ordered}


def _compile_config_component_semantics(
    semantics: Mapping[str, Any],
    *,
    path: str,
    diagnostics: list[Diagnostic],
) -> dict[str, Any]:
    root = dict(semantics) if isinstance(semantics, Mapping) else {}
    _unknown_fields(
        root,
        _CONFIG_COMPONENT_ROOT_FIELDS,
        path=path,
        code="UNKNOWN_CONFIG_COMPONENT_SEMANTIC_FIELD",
        diagnostics=diagnostics,
    )
    value = root.get("config_component")
    component_path = f"{path}.config_component"
    if not isinstance(value, Mapping):
        diagnostics.append(
            Diagnostic(
                code="CONFIG_COMPONENT_SEMANTICS_REQUIRED",
                message="config_component semantics must be a mapping",
                path=component_path,
            )
        )
        return {}
    component = dict(value)
    _unknown_fields(
        component,
        _CONFIG_COMPONENT_FIELDS,
        path=component_path,
        code="UNKNOWN_CONFIG_COMPONENT_FIELD",
        diagnostics=diagnostics,
    )
    _missing_fields(
        component,
        _CONFIG_COMPONENT_FIELDS,
        path=component_path,
        code="CONFIG_COMPONENT_FIELD_REQUIRED",
        diagnostics=diagnostics,
    )
    if component.get("schema") != CONFIG_COMPONENT_SEMANTICS_SCHEMA:
        diagnostics.append(
            Diagnostic(
                code="UNSUPPORTED_CONFIG_COMPONENT_SCHEMA",
                message=f"config component schema must equal {CONFIG_COMPONENT_SEMANTICS_SCHEMA!r}",
                path=f"{component_path}.schema",
                actual=component.get("schema"),
            )
        )
    api_version = _matched_text(
        component.get("api_version"),
        _API_VERSION_RE,
        code="INVALID_CONFIG_COMPONENT_API_VERSION",
        message="config component api_version must be a stable name with a numeric major",
        path=f"{component_path}.api_version",
        diagnostics=diagnostics,
    )
    capability_digest = _matched_text(
        component.get("capability_digest"),
        _CAPABILITY_DIGEST_RE,
        code="INVALID_CONFIG_COMPONENT_CAPABILITY_DIGEST",
        message="config component capability_digest must use sha256:<lowercase-hex>",
        path=f"{component_path}.capability_digest",
        diagnostics=diagnostics,
    )
    runtime = _compile_component_runtime(
        component.get("runtime"),
        path=f"{component_path}.runtime",
        diagnostics=diagnostics,
    )
    return {
        "schema": CONFIG_COMPONENT_SEMANTICS_SCHEMA,
        "api_version": api_version,
        "capability_digest": capability_digest,
        "runtime": runtime,
    }


def _compile_component_runtime(value: Any, *, path: str, diagnostics: list[Diagnostic]) -> dict[str, str]:
    if not isinstance(value, Mapping):
        diagnostics.append(
            Diagnostic(code="MAPPING_REQUIRED", message="config component runtime must be a mapping", path=path)
        )
        return {}
    runtime = dict(value)
    _unknown_fields(
        runtime,
        _CONFIG_COMPONENT_RUNTIME_FIELDS,
        path=path,
        code="UNKNOWN_CONFIG_COMPONENT_RUNTIME_FIELD",
        diagnostics=diagnostics,
    )
    _missing_fields(
        runtime,
        _CONFIG_COMPONENT_RUNTIME_FIELDS,
        path=path,
        code="CONFIG_COMPONENT_RUNTIME_FIELD_REQUIRED",
        diagnostics=diagnostics,
    )
    definitions = {
        "distribution": (_DISTRIBUTION_RE, "a valid distribution name"),
        "distribution_version": (_DISTRIBUTION_VERSION_RE, "a stable distribution version"),
        "entry_point_group": (_ENTRY_POINT_GROUP_RE, "a stable entry-point group"),
        "entry_point_name": (_ENTRY_POINT_NAME_RE, "a stable entry-point name"),
        "entry_point_value": (_ENTRY_POINT_VALUE_RE, "an exact module:attribute reference"),
    }
    result: dict[str, str] = {}
    for field, (pattern, expected) in definitions.items():
        normalized = _matched_text(
            runtime.get(field),
            pattern,
            code="INVALID_CONFIG_COMPONENT_RUNTIME_FIELD",
            message=f"config component runtime {field} must be {expected}",
            path=f"{path}.{field}",
            diagnostics=diagnostics,
        )
        if normalized:
            result[field] = normalized
    return {field: result[field] for field in sorted(result)}


def _compile_config_preset_semantics(
    semantics: Mapping[str, Any],
    *,
    path: str,
    diagnostics: list[Diagnostic],
) -> dict[str, Any]:
    root = dict(semantics) if isinstance(semantics, Mapping) else {}
    _unknown_fields(
        root,
        _CONFIG_PRESET_ROOT_FIELDS,
        path=path,
        code="UNKNOWN_CONFIG_PRESET_SEMANTIC_FIELD",
        diagnostics=diagnostics,
    )
    value = root.get("config_preset")
    preset_path = f"{path}.config_preset"
    if not isinstance(value, Mapping):
        diagnostics.append(
            Diagnostic(
                code="CONFIG_PRESET_SEMANTICS_REQUIRED",
                message="config_preset semantics must be a mapping",
                path=preset_path,
            )
        )
        return {}
    preset = dict(value)
    _unknown_fields(
        preset,
        _CONFIG_PRESET_FIELDS,
        path=preset_path,
        code="UNKNOWN_CONFIG_PRESET_FIELD",
        diagnostics=diagnostics,
    )
    _missing_fields(
        preset,
        _CONFIG_PRESET_FIELDS,
        path=preset_path,
        code="CONFIG_PRESET_FIELD_REQUIRED",
        diagnostics=diagnostics,
    )
    if preset.get("schema") != CONFIG_PRESET_SEMANTICS_SCHEMA:
        diagnostics.append(
            Diagnostic(
                code="UNSUPPORTED_CONFIG_PRESET_SCHEMA",
                message=f"config preset schema must equal {CONFIG_PRESET_SEMANTICS_SCHEMA!r}",
                path=f"{preset_path}.schema",
                actual=preset.get("schema"),
            )
        )
    host = _compile_preset_host(preset.get("host"), path=f"{preset_path}.host", diagnostics=diagnostics)
    parameters = _compile_parameter_bindings(
        preset.get("parameters"),
        path=f"{preset_path}.parameters",
        diagnostics=diagnostics,
    )
    return {
        "schema": CONFIG_PRESET_SEMANTICS_SCHEMA,
        "host": host,
        "parameters": parameters,
    }


def _compile_preset_host(value: Any, *, path: str, diagnostics: list[Diagnostic]) -> dict[str, str]:
    if not isinstance(value, Mapping):
        diagnostics.append(Diagnostic(code="MAPPING_REQUIRED", message="preset host must be a mapping", path=path))
        return {}
    host = dict(value)
    _unknown_fields(
        host,
        _CONFIG_PRESET_HOST_FIELDS,
        path=path,
        code="UNKNOWN_CONFIG_PRESET_HOST_FIELD",
        diagnostics=diagnostics,
    )
    _missing_fields(
        host,
        _CONFIG_PRESET_HOST_FIELDS,
        path=path,
        code="CONFIG_PRESET_HOST_FIELD_REQUIRED",
        diagnostics=diagnostics,
    )
    identity = _matched_text(
        host.get("identity"),
        _PLUGIN_ID_RE,
        code="INVALID_CONFIG_PRESET_HOST",
        message="preset host identity must be an unversioned plugin:// identity",
        path=f"{path}.identity",
        diagnostics=diagnostics,
    )
    version = _matched_text(
        host.get("version"),
        _COMPONENT_VERSION_RE,
        code="INVALID_CONFIG_PRESET_HOST",
        message="preset host version must be an exact MAJOR.MINOR.PATCH release",
        path=f"{path}.version",
        diagnostics=diagnostics,
    )
    return {"identity": identity, "version": version}


def _compile_parameter_bindings(value: Any, *, path: str, diagnostics: list[Diagnostic]) -> dict[str, str]:
    if not isinstance(value, Mapping):
        diagnostics.append(
            Diagnostic(code="MAPPING_REQUIRED", message="preset parameters must map names to config paths", path=path)
        )
        return {}
    bindings: dict[str, str] = {}
    targets: dict[str, str] = {}
    for name, target in sorted(value.items(), key=lambda item: str(item[0])):
        parameter_path = f"{path}.{name}"
        if not isinstance(name, str) or _IDENTIFIER_RE.fullmatch(name) is None:
            diagnostics.append(
                Diagnostic(
                    code="INVALID_CONFIG_PRESET_PARAMETER",
                    message="preset parameter names must be identifiers",
                    path=parameter_path,
                    actual=name,
                )
            )
            continue
        if not _valid_config_path(target) or str(target).split(".", 1)[0] in {"params", "preset"}:
            diagnostics.append(
                Diagnostic(
                    code="INVALID_CONFIG_PRESET_PARAMETER_TARGET",
                    message="preset parameter targets must be ordinary dotted Host config paths",
                    path=parameter_path,
                    actual=target,
                )
            )
            continue
        assert isinstance(target, str)
        previous = targets.get(target)
        if previous is not None:
            diagnostics.append(
                Diagnostic(
                    code="CONFLICTING_CONFIG_PRESET_PARAMETER_TARGET",
                    message="two preset parameters cannot write the same Host config path",
                    path=parameter_path,
                    actual={"first": previous, "target": target},
                )
            )
            continue
        targets[target] = name
        bindings[name] = target
    return {name: bindings[name] for name in sorted(bindings)}


def _matched_text(
    value: Any,
    pattern: re.Pattern[str],
    *,
    code: str,
    message: str,
    path: str,
    diagnostics: list[Diagnostic],
) -> str:
    if type(value) is not str or len(value) > 512 or pattern.fullmatch(value) is None:
        diagnostics.append(Diagnostic(code=code, message=message, path=path, actual=value))
        return ""
    return value


def _unknown_fields(
    value: Mapping[str, Any],
    expected: set[str],
    *,
    path: str,
    code: str,
    diagnostics: list[Diagnostic],
) -> None:
    for field in sorted(set(value) - expected, key=str):
        diagnostics.append(
            Diagnostic(
                code=code,
                message="field is outside the versioned configuration contract",
                path=f"{path}.{field}",
            )
        )


def _missing_fields(
    value: Mapping[str, Any],
    expected: set[str],
    *,
    path: str,
    code: str,
    diagnostics: list[Diagnostic],
) -> None:
    for field in sorted(expected - set(value)):
        diagnostics.append(
            Diagnostic(
                code=code,
                message="configuration contract field is required",
                path=f"{path}.{field}",
            )
        )


def _valid_config_path(value: Any) -> bool:
    if type(value) is not str or not value or len(value) > 512:
        return False
    parts = value.split(".")
    return len(parts) <= 32 and all(_CONFIG_PATH_SEGMENT_RE.fullmatch(part) is not None for part in parts)


def is_component_identity(value: Any) -> bool:
    """Return whether a value is a canonical, unversioned component identity."""

    return type(value) is str and _COMPONENT_ID_RE.fullmatch(value) is not None


__all__ = (
    "CONFIG_COMPONENT_KIND",
    "CONFIG_COMPONENT_LOCK_SCHEMA",
    "CONFIG_COMPONENT_SEMANTICS_SCHEMA",
    "CONFIG_PRESET_KIND",
    "CONFIG_PRESET_SEMANTICS_SCHEMA",
    "PLUGIN_CONFIGURATION_LOCK_SCHEMA",
    "PLUGIN_CONFIGURATION_SCHEMA",
    "compile_config_component_semantics",
    "compile_config_preset_semantics",
    "compile_plugin_configuration_declaration",
    "is_component_identity",
    "validate_config_component_manifest_semantics",
)
