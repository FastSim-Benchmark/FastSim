"""Detached parse failures that never carry parser or document objects."""

from __future__ import annotations

from dataclasses import dataclass

from fastsim.diagnostics import ConfigCompileError, Diagnostic, DiagnosticSeverity, SourceLocation
from fastsim.plan.immutable import _MAX_PORTABLE_DIAGNOSTIC_PATH_BYTES, _bounded_utf8_byte_length

_MAX_PARSE_CODE_BYTES = 128
_MAX_PARSE_MESSAGE_BYTES = 4_096
_MAX_PARSE_SOURCE_BYTES = 4_096
_MAX_PARSE_ACTUAL_BYTES = 256
_MAX_PARSE_SUGGESTION_BYTES = 256
_MAX_PARSE_DIAGNOSTICS = 64
_MAX_PARSE_SUGGESTIONS = 16


@dataclass(frozen=True, slots=True)
class _ParseFailure:
    """Only exact, bounded diagnostic values may cross the parser boundary."""

    diagnostics: tuple[Diagnostic, ...]


def _capture_parse_failure(error: ConfigCompileError) -> _ParseFailure:
    fallback = _ParseFailure(
        (
            Diagnostic(
                code="CONFIG_PARSE_FAILED",
                message="configuration document could not be parsed safely",
            ),
        )
    )
    try:
        if type(error) is not ConfigCompileError:
            return fallback
        raw_diagnostics = error.diagnostics
        if type(raw_diagnostics) is not tuple or not raw_diagnostics or len(raw_diagnostics) > _MAX_PARSE_DIAGNOSTICS:
            return fallback
        diagnostics = tuple(_copy_parse_diagnostic(item) for item in tuple.__iter__(raw_diagnostics))
        return _ParseFailure(diagnostics)
    except Exception:
        return fallback
    finally:
        try:
            error.__traceback__ = None
            error.__cause__ = None
            error.__context__ = None
        except BaseException:
            pass


def _unexpected_parse_failure(*, config_format: str) -> _ParseFailure:
    format_name = config_format if config_format in {"yaml", "json", "toml"} else "configuration"
    return _ParseFailure(
        (
            Diagnostic(
                code="CONFIG_PARSE_FAILED",
                message=f"{format_name} document could not be parsed safely",
            ),
        )
    )


def _raise_parse_failure(failure: _ParseFailure) -> None:
    """Raise only after all raw-parser frames and caller inputs have unwound."""

    raise ConfigCompileError(failure.diagnostics) from None


def _copy_parse_diagnostic(value: Diagnostic) -> Diagnostic:
    if type(value) is not Diagnostic:
        raise TypeError
    code = _bounded_exact_text(value.code, max_bytes=_MAX_PARSE_CODE_BYTES)
    message = _bounded_exact_text(value.message, max_bytes=_MAX_PARSE_MESSAGE_BYTES)
    path = _bounded_exact_text(value.path, max_bytes=_MAX_PORTABLE_DIAGNOSTIC_PATH_BYTES)
    if type(value.severity) is not DiagnosticSeverity:
        raise TypeError
    location = _copy_parse_location(value.location)
    actual = _copy_optional_scalar(value.actual, max_bytes=_MAX_PARSE_ACTUAL_BYTES)
    expected = _copy_optional_scalar(value.expected, max_bytes=_MAX_PARSE_ACTUAL_BYTES)
    if type(value.suggestions) is not tuple:
        raise TypeError
    if len(value.suggestions) > _MAX_PARSE_SUGGESTIONS:
        raise ValueError
    suggestions = tuple(_bounded_exact_text(item, max_bytes=_MAX_PARSE_SUGGESTION_BYTES) for item in value.suggestions)
    return Diagnostic(
        code=code,
        message=message,
        path=path,
        location=location,
        severity=value.severity,
        expected=expected,
        actual=actual,
        suggestions=suggestions,
    )


def _copy_parse_location(value: SourceLocation | None) -> SourceLocation | None:
    if value is None:
        return None
    if type(value) is not SourceLocation:
        raise TypeError
    source = _bounded_exact_text(value.source, max_bytes=_MAX_PARSE_SOURCE_BYTES)
    line = _copy_optional_position(value.line)
    column = _copy_optional_position(value.column)
    return SourceLocation(source=source, line=line, column=column)


def _copy_optional_position(value: int | None) -> int | None:
    if value is None:
        return None
    if type(value) is not int or value < 1 or value > 2**31 - 1:
        raise TypeError
    return value


def _copy_optional_scalar(value: object, *, max_bytes: int) -> object:
    if value is None or type(value) is bool:
        return value
    if type(value) is str:
        return _bounded_exact_text(value, max_bytes=max_bytes)
    raise TypeError


def _bounded_exact_text(value: object, *, max_bytes: int) -> str:
    if type(value) is not str:
        raise TypeError
    byte_length, failure = _bounded_utf8_byte_length(value, max_bytes=max_bytes)
    if failure is not None or byte_length is None:
        raise ValueError
    return value


__all__ = ("_ParseFailure", "_capture_parse_failure", "_raise_parse_failure", "_unexpected_parse_failure")
