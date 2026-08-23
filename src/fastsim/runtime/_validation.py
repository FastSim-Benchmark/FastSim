"""Shared validation for runtime wait boundaries."""

from __future__ import annotations

import math
import threading

_PRIMITIVE_NUMPY_DTYPE_KINDS = frozenset("biufcSU")


def canonical_string(value: object, label: str, *, allow_empty: bool = False) -> str:
    """Return an exact builtin string, stripping subclass side channels."""

    if not isinstance(value, str):
        raise TypeError(f"{label} must be a string")
    canonical = str.__str__(value)
    if not allow_empty and not canonical:
        raise ValueError(f"{label} must be non-empty")
    return canonical


def canonical_int(value: object, label: str) -> int:
    """Return an exact builtin integer without invoking subclass overrides."""

    if not isinstance(value, int) or isinstance(value, bool):
        raise TypeError(f"{label} must be an integer")
    return int.__int__(value)


def canonical_float(value: object, label: str) -> float:
    """Return an exact builtin float without invoking numeric overrides."""

    if isinstance(value, bool) or not isinstance(value, (int, float)):
        raise TypeError(f"{label} must be a number")
    try:
        if isinstance(value, float):
            return float.__float__(value)
        return float(int.__int__(value))
    except (OverflowError, TypeError, ValueError) as error:
        raise ValueError(f"{label} must be representable as a float") from error


def bounded_exception_text(error: BaseException, *, limit: int = 4096) -> str:
    """Render hostile exceptions as bounded exact builtin strings."""

    try:
        rendered = str(error)
    except BaseException:
        return "<unprintable exception>"
    try:
        message = canonical_string(rendered, "exception text", allow_empty=True)
    except (TypeError, ValueError):
        return "<unprintable exception>"
    if len(message) > limit:
        return f"{message[:limit]}…"
    return message


def bounded_type_name(value: object, *, fallback: str = "UnknownType", limit: int = 256) -> str:
    """Return an exact bounded class name without dispatching its metaclass."""

    try:
        name = type.__getattribute__(type(value), "__name__")
        canonical = canonical_string(name, "type name")
    except BaseException:
        return fallback
    if len(canonical) > limit:
        return f"{canonical[:limit]}…"
    return canonical


def normalize_timeout(
    value: object,
    label: str,
    *,
    allow_none: bool = True,
    positive: bool = False,
) -> float | None:
    """Return one safe platform-wait value without leaking conversion errors.

    ``threading`` accepts finite values that can still exceed the operating
    system's wait range.  Validate that boundary here, before a public runtime
    operation can allocate a thread, enqueue work, or mutate lifecycle state.
    Integer inputs are converted exactly once; already-normalized floats pass
    through unchanged when a facade delegates to a lower runtime layer.
    """

    if value is None:
        if allow_none:
            return None
        raise TypeError(f"{label} must be a number")
    if not isinstance(value, (int, float)) or isinstance(value, bool):
        suffix = " or None" if allow_none else ""
        raise TypeError(f"{label} must be a number{suffix}")
    try:
        converted = float.__float__(value) if isinstance(value, float) else float(int.__int__(value))
    except (OverflowError, TypeError, ValueError) as error:
        raise ValueError(f"{label} must be finite and within the platform wait range") from error
    if (
        not math.isfinite(converted)
        or converted > threading.TIMEOUT_MAX
        or (converted <= 0.0 if positive else converted < 0.0)
    ):
        qualifier = "positive" if positive else "non-negative"
        raise ValueError(f"{label} must be finite, {qualifier}, and within the platform wait range")
    return converted


def normalize_primitive_numpy_dtype(value: object, label: str) -> str:
    """Return a canonical non-reference NumPy dtype name.

    Object, structured, sub-array, and metadata-bearing dtypes can retain
    arbitrary Python or backend-native references.  Runtime snapshots only
    admit primitive, self-contained scalar storage.
    """

    import numpy as np

    try:
        dtype = np.dtype(value)
    except (TypeError, ValueError) as error:
        raise ValueError(f"{label} must be a valid NumPy dtype") from error
    if (
        dtype.hasobject
        or dtype.fields is not None
        or dtype.subdtype is not None
        or dtype.metadata is not None
        or dtype.kind not in _PRIMITIVE_NUMPY_DTYPE_KINDS
    ):
        raise ValueError(f"{label} must be a primitive non-reference NumPy dtype")
    return str(dtype)
