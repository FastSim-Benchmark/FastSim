"""Detached scalar ingress used by configuration-facing public APIs."""

from __future__ import annotations

from pathlib import Path
from typing import Any

from fastsim.plan.ingress import (
    MAX_PORTABLE_PATH_BYTES,
    _detach_bounded_path,
    _detach_exact_string_with_length,
    _resolve_bounded_path,
)

MAX_CONFIG_PATH_BYTES = MAX_PORTABLE_PATH_BYTES
MAX_CONFIG_SOURCE_BYTES = 2_048


def _detach_config_source(value: Any) -> tuple[str | None, str | None]:
    """Return one exact bounded source label without leaking hostile metadata."""

    admitted, failure = _detach_exact_string_with_length(value, max_bytes=MAX_CONFIG_SOURCE_BYTES)
    value = None
    if failure is not None or admitted is None:
        return None, failure or "unavailable"
    text = admitted.canonical
    if not text:
        return None, "invalid"
    return text, None


def _detach_config_path(value: Any) -> tuple[str | None, str | None]:
    """Return one exact bounded path using an isolated ``os.fspath`` callback."""

    return _detach_bounded_path(value, max_bytes=MAX_CONFIG_PATH_BYTES)


def _resolve_config_path(value: Any) -> tuple[Path | None, str | None]:
    """Resolve a detached path while keeping native exceptions private."""

    return _resolve_bounded_path(value, max_bytes=MAX_CONFIG_PATH_BYTES)


__all__ = ("MAX_CONFIG_PATH_BYTES", "MAX_CONFIG_SOURCE_BYTES")
