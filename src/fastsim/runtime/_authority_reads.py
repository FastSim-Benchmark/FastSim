"""Private value contracts for generation-pinned authority reads.

This module is intentionally not re-exported from :mod:`fastsim.runtime`.  Only
trusted application/integration code may construct read requests; plugins receive
the later scoped service facades instead of this authority boundary.
"""

from __future__ import annotations

from dataclasses import dataclass
from enum import StrEnum
from typing import Generic, Protocol, TypeVar

from .contracts import RuntimeBackend, RuntimeSnapshot

_T = TypeVar("_T")
_AUTHORITY_READ_FAILURE_TEXT_UTF8_BYTES = 4096
_AUTHORITY_READ_OPERATION_UTF8_BYTES = 256
_AUTHORITY_READ_TRUNCATION_SUFFIX = "…"
_AUTHORITY_READ_TRUNCATION_SUFFIX_UTF8_BYTES = 3
_AUTHORITY_READ_EXCEPTION_TEXT_FALLBACK = "<unavailable exception text>"
_AUTHORITY_READ_MRO_LIMIT = 256


def _normalize_portable_utf8_text(
    value: str,
    *,
    byte_limit: int,
    truncate: bool,
) -> tuple[str | None, str | None]:
    """Validate exact text and optionally truncate it to a UTF-8 byte budget.

    Callers establish ``type(value) is str`` before entering this helper.  The
    scan computes UTF-8 width without encoding the complete input, so even a
    rejected oversized operation cannot cause an allocation proportional to
    attacker-controlled text.  A truncated result always reserves the complete
    three-byte ellipsis and ends on a Unicode code-point boundary.
    """

    if not value:
        return None, "empty"
    if not truncate and len(value) > byte_limit:
        # Every Unicode scalar occupies at least one UTF-8 byte.  This cheap
        # bound precedes both the linear scan and the later whitespace check.
        return None, "too_large"

    prefix_limit = byte_limit - _AUTHORITY_READ_TRUNCATION_SUFFIX_UTF8_BYTES
    prefix_bytes = 0
    prefix_end = 0
    prefix_open = True
    total_bytes = 0
    oversized = False
    for index in range(len(value)):
        code_point = ord(value[index])
        if code_point == 0 or 0xD800 <= code_point <= 0xDFFF:
            return None, "non_portable"
        if code_point <= 0x7F:
            width = 1
        elif code_point <= 0x7FF:
            width = 2
        elif code_point <= 0xFFFF:
            width = 3
        else:
            width = 4

        if prefix_open:
            if prefix_bytes + width <= prefix_limit:
                prefix_bytes += width
                prefix_end = index + 1
            else:
                prefix_open = False
        if not oversized:
            total_bytes += width
            if total_bytes > byte_limit:
                oversized = True
                if not truncate:
                    return None, "too_large"

    if oversized:
        return f"{value[:prefix_end]}{_AUTHORITY_READ_TRUNCATION_SUFFIX}", None
    return value, None


def _canonical_authority_read_operation(value: object) -> str:
    """Return one exact portable operation bounded to 256 UTF-8 bytes."""

    if type(value) is not str:
        value = None
        raise TypeError("authority-read operation must be an exact string") from None
    canonical, issue = _normalize_portable_utf8_text(
        value,
        byte_limit=_AUTHORITY_READ_OPERATION_UTF8_BYTES,
        truncate=False,
    )
    if issue is not None:
        value = None
        canonical = None
        if issue == "empty":
            raise ValueError("authority-read operation must be non-empty") from None
        if issue == "too_large":
            raise ValueError(
                f"authority-read operation must not exceed {_AUTHORITY_READ_OPERATION_UTF8_BYTES} UTF-8 bytes"
            ) from None
        raise ValueError("authority-read operation must contain valid portable Unicode without NUL") from None
    assert type(canonical) is str
    if not canonical.strip():
        value = None
        canonical = None
        raise ValueError("authority-read operation must be non-empty") from None
    return canonical


def _detached_expected_exception_text(value: object) -> str | None:
    """Return detached text only for a real BaseException instance.

    Calling unbound ``type.mro`` bypasses a metaclass data descriptor named
    ``__mro__``.  The exact bounded list and identity comparison prevent a
    forged-success MRO from classifying an arbitrary object as an exception.
    ``None`` is a non-throwing invalid-input signal so no helper traceback can
    retain ``value``.
    """

    try:
        actual_mro = type.mro(type(value))
    except BaseException:
        return None
    if type(actual_mro) is not list or not actual_mro or len(actual_mro) > _AUTHORITY_READ_MRO_LIMIT:
        return None
    if not any(base is BaseException for base in actual_mro):
        return None
    try:
        message = str(value)
    except BaseException:
        return "<unprintable exception>"
    if type(message) is not str:
        return "<unprintable exception>"
    return message


class _AuthorityReadFailureKind(StrEnum):
    """Stable internal categories that a provider can map to public read errors."""

    LOOKUP = "lookup"
    REPRESENTATION = "representation"
    UNAVAILABLE = "unavailable"
    INTEGRITY = "integrity"
    PAYLOAD_TOO_LARGE = "payload_too_large"
    STALE_GENERATION = "stale_generation"
    UNSUPPORTED = "unsupported"


@dataclass(frozen=True, slots=True, init=False)
class _AuthorityReadFailure:
    """Portable expected failure with no retained upstream exception object."""

    kind: _AuthorityReadFailureKind
    message: str

    def __init__(self, kind: _AuthorityReadFailureKind, message: str) -> None:
        # Validate before assigning either slot.  Rejected object inputs are
        # cleared from this traceback frame so a caught constructor error does
        # not retain a hostile kind/message object graph through ``self`` or a
        # parameter local.
        if type(kind) is not _AuthorityReadFailureKind:
            kind = None  # type: ignore[assignment]
            message = None  # type: ignore[assignment]
            raise TypeError("authority-read failure kind must be _AuthorityReadFailureKind") from None
        if type(message) is not str:
            kind = None  # type: ignore[assignment]
            message = None  # type: ignore[assignment]
            raise TypeError("authority-read failure message must be an exact string") from None
        canonical, issue = _normalize_portable_utf8_text(
            message,
            byte_limit=_AUTHORITY_READ_FAILURE_TEXT_UTF8_BYTES,
            truncate=True,
        )
        if issue is not None:
            kind = None  # type: ignore[assignment]
            message = None  # type: ignore[assignment]
            canonical = None
            if issue == "empty":
                raise ValueError("authority-read failure message must be non-empty") from None
            raise ValueError("authority-read failure message must contain valid portable Unicode without NUL") from None
        assert type(canonical) is str
        object.__setattr__(self, "kind", kind)
        object.__setattr__(self, "message", canonical)

    @classmethod
    def from_exception(
        cls,
        kind: _AuthorityReadFailureKind,
        error: BaseException,
    ) -> _AuthorityReadFailure:
        """Detach one bounded diagnostic from an expected upstream exception."""

        if type(kind) is not _AuthorityReadFailureKind:
            kind = None  # type: ignore[assignment]
            error = None  # type: ignore[assignment]
            raise TypeError("authority-read failure kind must be _AuthorityReadFailureKind") from None
        message = _detached_expected_exception_text(error)
        error = None  # type: ignore[assignment] - do not retain caller input in a rejection traceback
        if message is None:
            kind = None  # type: ignore[assignment]
            raise TypeError("authority-read expected failure requires an exception") from None
        canonical, issue = _normalize_portable_utf8_text(
            message,
            byte_limit=_AUTHORITY_READ_FAILURE_TEXT_UTF8_BYTES,
            truncate=True,
        )
        message = None  # type: ignore[assignment]
        if issue is not None:
            canonical = _AUTHORITY_READ_EXCEPTION_TEXT_FALLBACK
        assert type(canonical) is str
        return cls(kind=kind, message=canonical)


class _ExpectedAuthorityReadFailure(Exception):
    """Trusted request signal converted by RuntimeKernel into a failed outcome."""

    def __init__(self, failure: _AuthorityReadFailure) -> None:
        if type(failure) is not _AuthorityReadFailure:
            failure = None  # type: ignore[assignment]
            raise TypeError("expected authority-read failure requires _AuthorityReadFailure") from None
        self.failure = failure
        super().__init__(failure.message)


@dataclass(frozen=True, slots=True)
class _AuthorityReadSuccess(Generic[_T]):
    """A payload released only after the caller validates the current generation."""

    value: _T


@dataclass(frozen=True, slots=True)
class _AuthorityReadOutcome(Generic[_T]):
    """Generation-pinned, non-throwing settlement of one authority read.

    The payload is deliberately private.  A later provider must call ``resolve``
    with a current RuntimeSnapshot; retaining an outcome across reset therefore
    produces a typed stale-generation failure instead of releasing old data.
    """

    run_id: str
    generation: int
    _value: _T | None = None
    _failure: _AuthorityReadFailure | None = None
    _succeeded: bool = False

    def __post_init__(self) -> None:
        if type(self.run_id) is not str or not self.run_id:
            raise TypeError("authority-read run_id must be an exact non-empty string")
        if type(self.generation) is not int or self.generation <= 0:
            raise ValueError("authority-read generation must be a positive integer")
        if type(self._succeeded) is not bool:
            raise TypeError("authority-read success marker must be a boolean")
        if self._succeeded == (self._failure is not None):
            raise ValueError("authority-read outcome must contain exactly one success value or failure")

    @classmethod
    def success(cls, runtime: RuntimeSnapshot, value: _T) -> _AuthorityReadOutcome[_T]:
        if type(runtime) is not RuntimeSnapshot:
            raise TypeError("authority-read success requires RuntimeSnapshot")
        return cls(
            run_id=runtime.run_id,
            generation=runtime.generation,
            _value=value,
            _succeeded=True,
        )

    @classmethod
    def failed(
        cls,
        runtime: RuntimeSnapshot,
        failure: _AuthorityReadFailure,
    ) -> _AuthorityReadOutcome[_T]:
        if type(runtime) is not RuntimeSnapshot:
            raise TypeError("authority-read failure requires RuntimeSnapshot")
        if type(failure) is not _AuthorityReadFailure:
            raise TypeError("authority-read outcome failure must be _AuthorityReadFailure")
        return cls(
            run_id=runtime.run_id,
            generation=runtime.generation,
            _failure=failure,
        )

    @property
    def succeeded(self) -> bool:
        return self._succeeded

    @property
    def failure(self) -> _AuthorityReadFailure | None:
        return self._failure

    def resolve(
        self,
        runtime: RuntimeSnapshot,
    ) -> _AuthorityReadSuccess[_T] | _AuthorityReadFailure:
        """Release the value only when run and generation still match."""

        if type(runtime) is not RuntimeSnapshot:
            raise TypeError("authority-read resolution requires RuntimeSnapshot")
        if runtime.run_id != self.run_id or runtime.generation != self.generation:
            return _AuthorityReadFailure(
                _AuthorityReadFailureKind.STALE_GENERATION,
                "authority-read result belongs to a stale runtime generation",
            )
        if self._failure is not None:
            return self._failure
        if not self._succeeded:
            raise RuntimeError("authority-read outcome has no settlement")
        return _AuthorityReadSuccess(self._value)  # type: ignore[arg-type]


class _AuthorityReadRequest(Protocol[_T]):
    """Trusted non-mutating work executed only by the Runtime authority thread."""

    @property
    def operation(self) -> str: ...

    def execute(self, backend: RuntimeBackend, context: RuntimeSnapshot) -> _T: ...


__all__ = ()
