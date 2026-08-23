"""Canonical paths for compiled values and their provenance."""

from __future__ import annotations


class DottedPathEscapeError(ValueError):
    """A dotted path contains a non-canonical escape sequence."""

    code = "INVALID_DOTTED_PATH_ESCAPE"


def encode_path_segment(segment: str | int) -> str:
    """Escape one mapping key or sequence index for a canonical dotted path."""

    text = str(segment)
    return text.replace("\\", "\\\\").replace(".", "\\.")


def join_path(path: str, segment: str | int) -> str:
    """Append one literal segment without changing existing simple paths."""

    encoded = encode_path_segment(segment)
    return f"{path}.{encoded}" if path else encoded


def split_path(path: str) -> tuple[str, ...]:
    r"""Decode a canonical dotted path into literal segments.

    ``\.`` names a literal dot and ``\\\\`` names a literal backslash.
    Unknown escapes and a trailing escape character are rejected so one path
    spelling cannot ambiguously select another value.
    """

    if not isinstance(path, str):
        raise TypeError("path must be a string")
    if not path:
        return ()

    parts: list[str] = []
    current: list[str] = []
    index = 0
    while index < len(path):
        character = path[index]
        if character == ".":
            parts.append("".join(current))
            current = []
            index += 1
            continue
        if character == "\\":
            if index + 1 >= len(path):
                raise DottedPathEscapeError("dotted path cannot end with an escape character")
            escaped = path[index + 1]
            if escaped not in {".", "\\"}:
                raise DottedPathEscapeError("dotted path escapes may encode only '.' or '\\'")
            current.append(escaped)
            index += 2
            continue
        current.append(character)
        index += 1
    parts.append("".join(current))
    return tuple(parts)


__all__ = ("DottedPathEscapeError", "encode_path_segment", "join_path", "split_path")
