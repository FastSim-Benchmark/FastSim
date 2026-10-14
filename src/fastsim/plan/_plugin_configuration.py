"""Internal admission of the compiler's immutable Plugin configuration join.

The compiler and lock verifier own component selection and provenance matching.
Runtime consumers validate this versioned value boundary without deriving any
service or control authority from its contents.
"""

from __future__ import annotations

import re

from .immutable import (
    MAX_PORTABLE_KEY_BYTES,
    MAX_PORTABLE_STRING_BYTES,
    FrozenDict,
    PortableValueError,
    _frozendict_items_if_consistent,
    freeze,
)

_SCHEMA = "fastsim-plugin-configuration-lock/1"
_FIELDS = frozenset({"schema", "preset", "components"})
_COMPONENT_FIELDS = frozenset({"identity", "version", "variant", "manifest_sha256"})
_CONFIG_PATH = re.compile(r"^[A-Za-z][A-Za-z0-9_-]*(?:\.[A-Za-z][A-Za-z0-9_-]*)*$")
_COMPONENT_ID = re.compile(r"^[a-z][a-z0-9_-]*://[A-Za-z0-9][A-Za-z0-9_.-]*(?:/[A-Za-z0-9][A-Za-z0-9_.-]*)*$")
_VERSION = re.compile(r"^(?:0|[1-9][0-9]*)\.(?:0|[1-9][0-9]*)\.(?:0|[1-9][0-9]*)$")
_SHA256 = re.compile(r"^[0-9a-f]{64}$")


def _configuration_lock_is_canonical(value: object) -> bool:
    root_items = _frozendict_items_if_consistent(value, enforce_portable_key_budget=True)
    if root_items is None:
        return False
    root = dict(root_items)
    if frozenset(root) != _FIELDS or type(root["schema"]) is not str or root["schema"] != _SCHEMA:
        return False
    preset = None if root["preset"] is None else _capture_component_identity(root["preset"])
    if root["preset"] is not None and preset is None:
        return False
    component_items = _frozendict_items_if_consistent(root["components"], enforce_portable_key_budget=True)
    if not component_items:
        return False
    components: dict[str, dict[str, str]] = {}
    paths = frozenset(path for path, _ in component_items)
    for path, metadata in component_items:
        if (
            len(path) > MAX_PORTABLE_KEY_BYTES
            or _CONFIG_PATH.fullmatch(path) is None
            or path.split(".", 1)[0] in {"params", "preset"}
        ):
            return False
        ancestor = path.rpartition(".")[0]
        while ancestor:
            if ancestor in paths:
                return False
            ancestor = ancestor.rpartition(".")[0]
        captured = _capture_component_identity(metadata)
        if captured is None:
            return False
        components[path] = captured
    try:
        # Apply the central portable node/string/aggregate-text budgets only
        # to the detached exact built-ins captured above. No mutable or custom
        # container from the caller is traversed or normalized into acceptance.
        canonical = freeze({"schema": _SCHEMA, "preset": preset, "components": components})
    except PortableValueError:
        return False
    return type(canonical) is FrozenDict


def _capture_component_identity(value: object) -> dict[str, str] | None:
    items = _frozendict_items_if_consistent(value, enforce_portable_key_budget=True)
    if items is None or frozenset(key for key, _ in items) != _COMPONENT_FIELDS:
        return None
    metadata: dict[str, str] = {}
    for key, item in items:
        if type(item) is not str or not item or len(item) > MAX_PORTABLE_STRING_BYTES:
            return None
        metadata[key] = item
    if (
        _COMPONENT_ID.fullmatch(metadata["identity"]) is None
        or _VERSION.fullmatch(metadata["version"]) is None
        or _SHA256.fullmatch(metadata["manifest_sha256"]) is None
    ):
        return None
    return metadata
