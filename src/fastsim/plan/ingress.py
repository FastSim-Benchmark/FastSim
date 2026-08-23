"""Callback-isolated scalar and filesystem-path ingress primitives."""

from __future__ import annotations

import os
from pathlib import Path
from typing import Any

from .immutable import _admit_bounded_text, _AdmittedText, _bounded_utf8_byte_length, _safe_type_name

MAX_PORTABLE_PATH_BYTES = 4_096


def _detach_exact_string(
    value: Any,
    *,
    max_bytes: int | None = None,
) -> tuple[str | None, str | None]:
    admitted, failure = _detach_exact_string_with_length(value, max_bytes=max_bytes)
    if failure is not None or admitted is None:
        return None, failure or "unavailable"
    return admitted.canonical, None


def _detach_exact_string_with_length(
    value: Any,
    *,
    max_bytes: int | None = None,
) -> tuple[_AdmittedText | None, str | None]:
    if max_bytes is None:
        try:
            max_bytes = str.__len__(value) * 4
        except Exception as exc:
            return None, _safe_type_name(type(exc))
    admitted, failure = _admit_bounded_text(value, max_bytes=max_bytes)
    if failure == "invalid_unicode":
        return None, "UnicodeEncodeError"
    return admitted, failure


def _strict_utf8_length(value: str, *, max_bytes: int | None = None) -> tuple[int | None, str | None]:
    if max_bytes is None:
        max_bytes = str.__len__(value) * 4
    byte_length, failure = _bounded_utf8_byte_length(value, max_bytes=max_bytes)
    if failure == "invalid_unicode":
        return None, "UnicodeEncodeError"
    return byte_length, failure


def _detach_bounded_path(value: Any, *, max_bytes: int) -> tuple[str | None, str | None]:
    """Return exact path text after an isolated optional ``os.fspath`` call."""

    admitted, failure = _detach_exact_string_with_length(value, max_bytes=max_bytes)
    if failure == "not_string":
        try:
            candidate = os.fspath(value)
        except Exception as exc:
            failure = _safe_type_name(type(exc))
            candidate = None
        else:
            failure = None
        value = None
        if failure is None:
            admitted, failure = _detach_exact_string_with_length(candidate, max_bytes=max_bytes)
        candidate = None
    else:
        value = None
    if failure is not None or admitted is None:
        return None, failure or "unavailable"
    text = admitted.canonical
    if not text:
        return None, "invalid"
    return text, None


def _resolve_bounded_path(value: Any, *, max_bytes: int) -> tuple[Path | None, str | None]:
    """Resolve detached path text while keeping native exceptions private."""

    text, failure = _detach_bounded_path(value, max_bytes=max_bytes)
    value = None
    if failure is not None or text is None:
        return None, failure or "unavailable"
    try:
        resolved = Path(text).resolve()
    except (OSError, TypeError, ValueError) as exc:
        return None, _safe_type_name(type(exc))
    return resolved, None
