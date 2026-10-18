"""Pure inspection of the Run-owned runtime settings before resource resolution."""

from __future__ import annotations

from collections.abc import Mapping
from typing import Any

from fastsim.diagnostics import ConfigCompileError, Diagnostic

from .codecs import normalize_config_mapping
from .compiler import (
    _TOP_LEVEL_FIELDS,
    AUTHORING_SCHEMA,
    _apply_authoring_overrides,
    _compile_runtime,
    _reject_forbidden_keys,
    _unknown_fields,
)


def inspect_launch_profile(authoring: Mapping[str, Any]) -> str:
    """Return the authored Run's effective launch profile without resource I/O.

    Apply the same authoring overrides, runtime validation and defaults as
    ``ConfigCompiler``. In fastsim/2, runtime belongs to the Run and is compiled
    before Scenario/component resolution; plugin presets cannot change it.
    Unsupported inheritance/root fields are rejected rather than guessed.

    This is a runtime inspection, not validation that the entire Run can execute:
    component existence, plugin configuration and backend capabilities still need
    normal compilation. It neither resolves resources nor loads a backend, and
    does not mutate the input. Per-launch API/CLI overrides are not applied here.
    """
    source = "<runtime-inspection>"
    raw = normalize_config_mapping(authoring, source=source)
    diagnostics: list[Diagnostic] = []
    _reject_forbidden_keys(raw, diagnostics, {}, source=source)
    _unknown_fields(raw, _TOP_LEVEL_FIELDS, "", diagnostics, {}, source)
    if raw.get("schema") != AUTHORING_SCHEMA:
        diagnostics.append(
            Diagnostic(
                code="UNSUPPORTED_SCHEMA",
                message=f"configuration schema must be {AUTHORING_SCHEMA!r}; legacy FastSim YAML is not supported",
                path="schema",
                actual=raw.get("schema"),
            )
        )
    runtime_raw = raw.get("runtime", {})
    if not isinstance(runtime_raw, dict):
        diagnostics.append(Diagnostic(code="MAPPING_REQUIRED", message="runtime must be a mapping", path="runtime"))
    overrides = raw.get("overrides", [])
    if not isinstance(overrides, list):
        diagnostics.append(
            Diagnostic(code="OVERRIDE_LIST_REQUIRED", message="overrides must be a list", path="overrides")
        )
    if diagnostics:
        raise ConfigCompileError(diagnostics)
    _apply_authoring_overrides(raw, overrides, diagnostics, source=source)
    backend = raw.get("backend")
    runtime = _compile_runtime(
        raw.get("runtime", {}),
        diagnostics,
        {},
        source,
        backend=backend if isinstance(backend, str) else None,
    )
    if diagnostics:
        raise ConfigCompileError(diagnostics)
    return runtime["launch_profile"]
