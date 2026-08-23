"""Strict format adapters for the format-neutral AuthoringConfig model."""

from __future__ import annotations

import json
import os
import tempfile
import tomllib
import urllib.parse
from collections.abc import Mapping
from contextlib import suppress
from pathlib import Path
from typing import Any, Literal, cast

import tomli_w
import yaml

from fastsim.diagnostics import ConfigCompileError, Diagnostic, SourceLocation
from fastsim.plan import join_path, snapshot, split_path
from fastsim.plan.documents import TextDocumentError, ensure_bounded_utf8_document, read_bounded_utf8_document
from fastsim.plan.immutable import PortableValueError, _safe_type_name, _static_type_mro
from fastsim.plan.immutable import validate_portable_value as validate_portable_graph

from ._parse_failure import _capture_parse_failure, _ParseFailure, _raise_parse_failure, _unexpected_parse_failure
from .ingress import _detach_config_path, _detach_config_source, _resolve_config_path
from .yaml_loader import ParsedYaml, _parse_bounded_yaml

ConfigFormat = Literal["json", "toml", "yaml"]

_CONFIG_FORMAT_ALLOWLIST: tuple[ConfigFormat, ...] = ("json", "toml", "yaml")

_SUFFIX_FORMATS: dict[str, ConfigFormat] = {
    ".json": "json",
    ".toml": "toml",
    ".yaml": "yaml",
    ".yml": "yaml",
}


class _DuplicateJsonKey(ValueError):
    pass


class _NonFiniteJsonNumber(ValueError):
    pass


def infer_config_format(path: str | Path) -> ConfigFormat:
    """Infer one supported authoring format from an exact file suffix."""

    raw, path_failure = _detach_config_path(path)
    path = ""
    if path_failure is not None or raw is None:
        raise ConfigCompileError(
            [
                Diagnostic(
                    code="UNSUPPORTED_CONFIG_FORMAT",
                    message="configuration path must be a bounded UTF-8 string or filesystem path",
                    path="<config-path>",
                    actual=path_failure or "unavailable",
                    suggestions=(".yaml", ".json", ".toml"),
                )
            ]
        ) from None
    try:
        parsed = urllib.parse.urlsplit(raw)
        candidate = Path(parsed.path if parsed.scheme else raw)
    except (TypeError, ValueError, OverflowError):
        raise ConfigCompileError(
            [
                Diagnostic(
                    code="UNSUPPORTED_CONFIG_FORMAT",
                    message="configuration path is malformed",
                    path="<config-path>",
                    suggestions=(".yaml", ".json", ".toml"),
                )
            ]
        ) from None
    config_format = _SUFFIX_FORMATS.get(candidate.suffix.lower())
    if config_format is None:
        raise ConfigCompileError(
            [
                Diagnostic(
                    code="UNSUPPORTED_CONFIG_FORMAT",
                    message="configuration file must use .yaml, .yml, .json, or .toml",
                    path=str(candidate),
                    actual=candidate.suffix,
                    suggestions=(".yaml", ".json", ".toml"),
                )
            ]
        )
    return config_format


def load_config_file(path: str | Path) -> ParsedYaml:
    """Load a YAML, JSON, or TOML document into the shared mapping model."""

    source_path, path_failure = _resolve_config_path(path)
    path = ""
    if path_failure is not None or source_path is None:
        raise ConfigCompileError(
            [
                Diagnostic(
                    code="CONFIG_READ_FAILED",
                    message="configuration file cannot be read safely",
                    path="<config-path>",
                    actual=path_failure or "unavailable",
                )
            ]
        ) from None
    config_format = infer_config_format(source_path)
    document_failure: TextDocumentError | None = None
    try:
        text = read_bounded_utf8_document(source_path)
    except TextDocumentError as exc:
        document_failure = exc
        text = ""
    if document_failure is not None:
        raise _config_document_error(document_failure, source=str(source_path), file_read=True)
    source = str(source_path)
    parsed, parse_failure = _parse_bounded_config_text_result(
        text,
        config_format=config_format,
        source=source,
    )
    text = ""
    source = ""
    source_path = None
    config_format = None  # type: ignore[assignment]
    if parse_failure is not None:
        parsed = None
        _raise_parse_failure(parse_failure)
    assert parsed is not None
    return parsed


def load_config_text(text: str, *, config_format: ConfigFormat, source: str = "<memory>") -> ParsedYaml:
    """Decode one supported syntax and reject values outside the portable model."""

    canonical_format, format_failure = _detach_explicit_config_format(config_format)
    config_format = None  # type: ignore[assignment]
    if format_failure is not None or canonical_format is None:
        text = ""
        source = ""
        raise _invalid_config_format(format_failure) from None
    canonical_source, source_failure = _detach_config_source(source)
    source = ""
    if source_failure is not None or canonical_source is None:
        text = ""
        raise _invalid_config_source(source_failure)
    document_failure: TextDocumentError | None = None
    try:
        canonical_text = ensure_bounded_utf8_document(text)
    except TextDocumentError as exc:
        document_failure = exc
        canonical_text = ""
    text = ""
    if document_failure is not None:
        raise _config_document_error(document_failure, source=canonical_source, file_read=False)
    parsed, parse_failure = _parse_bounded_config_text_result(
        canonical_text,
        config_format=canonical_format,
        source=canonical_source,
    )
    text = ""
    source = ""
    config_format = None  # type: ignore[assignment]
    canonical_text = ""
    canonical_source = ""
    canonical_format = None
    if parse_failure is not None:
        parsed = None
        _raise_parse_failure(parse_failure)
    assert parsed is not None
    return parsed


def _parse_bounded_config_text(
    text: str,
    *,
    config_format: ConfigFormat,
    source: str,
) -> ParsedYaml:
    """Safely parse already-admitted text for internal file consumers."""

    parsed, failure = _parse_bounded_config_text_result(
        text,
        config_format=config_format,
        source=source,
    )
    text = ""
    source = ""
    config_format = None  # type: ignore[assignment]
    if failure is not None:
        parsed = None
        _raise_parse_failure(failure)
    assert parsed is not None
    return parsed


def _parse_bounded_config_text_result(
    text: str,
    *,
    config_format: ConfigFormat,
    source: str,
) -> tuple[ParsedYaml | None, _ParseFailure | None]:
    """Unwind parser frames and return only a parsed value or detached failure."""

    parsed: ParsedYaml | None = None
    failure: _ParseFailure | None = None
    try:
        if config_format == "yaml":
            parsed = _parse_bounded_yaml(text, source=source)
        elif config_format == "json":
            parsed = _load_json(text, source)
        elif config_format == "toml":
            parsed = _load_toml(text, source)
        else:  # pragma: no cover - protected by the Literal type and CLI choices
            raise AssertionError(config_format)
        diagnostics: list[Diagnostic] = []
        _validate_portable_value(parsed.data, "", diagnostics, source)
        if diagnostics:
            parsed = None
            raise ConfigCompileError(diagnostics)
    except ConfigCompileError as exc:
        parsed = None
        failure = _capture_parse_failure(exc)
    except Exception:
        parsed = None
        failure = _unexpected_parse_failure(config_format=config_format)
    text = ""
    source = ""
    config_format = None  # type: ignore[assignment]
    return parsed, failure


def validate_config_mapping(data: Mapping[str, Any], *, source: str = "<memory>") -> None:
    """Validate a direct Python/Web/MCP mapping against the portable data model."""

    canonical_source, source_failure = _detach_config_source(source)
    source = ""
    if source_failure is not None or canonical_source is None:
        data = None
        raise _invalid_config_source(source_failure)
    diagnostics: list[Diagnostic] = []
    _validate_portable_value(data, "", diagnostics, canonical_source)
    data = None
    if diagnostics:
        raise ConfigCompileError(diagnostics)


def normalize_config_mapping(data: Mapping[str, Any], *, source: str = "<memory>") -> dict[str, Any]:
    """Take one canonical mutable snapshot of a direct in-process mapping."""

    canonical_source, source_failure = _detach_config_source(source)
    source = ""
    if source_failure is not None or canonical_source is None:
        data = None
        raise _invalid_config_source(source_failure)
    diagnostics: list[Diagnostic] = []
    try:
        normalized = snapshot(data, allow_tuples=False, allow_dataclasses=False)
    except PortableValueError as exc:
        _append_portable_diagnostic(exc, "", diagnostics, canonical_source)
        normalized = None
    except (RecursionError, TypeError, ValueError, OverflowError) as exc:
        diagnostics.append(
            Diagnostic(
                code="PORTABLE_VALUE_VALIDATION_FAILED",
                message="configuration value could not be inspected safely",
                path="",
                location=SourceLocation(canonical_source),
                actual=_safe_type_name(type(exc)),
            )
        )
        normalized = None
    data = None
    if diagnostics:
        raise ConfigCompileError(diagnostics)
    if type(normalized) is not dict:
        raise ConfigCompileError(
            [
                Diagnostic(
                    code="ROOT_MAPPING_REQUIRED",
                    message="configuration document root must be a mapping",
                    path="",
                    location=SourceLocation(canonical_source),
                )
            ]
        )
    return normalized


def dump_config(data: Mapping[str, Any], *, config_format: ConfigFormat) -> str:
    """Serialize the portable authoring model without applying FastSim defaults."""

    canonical_format, format_failure = _detach_explicit_config_format(config_format)
    config_format = None  # type: ignore[assignment]
    if format_failure is not None or canonical_format is None:
        data = None
        raise _invalid_config_format(format_failure) from None
    config_failure: tuple[Diagnostic, ...] | None = None
    try:
        value = normalize_config_mapping(data, source="<conversion>")
    except ConfigCompileError as exc:
        config_failure = _detached_config_diagnostics(exc)
        value = None
    data = None
    if config_failure is not None:
        raise ConfigCompileError(config_failure) from None
    assert value is not None
    diagnostics: list[Diagnostic] = []
    if canonical_format == "toml":
        _reject_toml_null(value, "", diagnostics)
    if diagnostics:
        raise ConfigCompileError(diagnostics)
    payload: str
    if canonical_format == "yaml":
        payload = yaml.safe_dump(value, allow_unicode=True, sort_keys=False)
    elif canonical_format == "json":
        payload = json.dumps(value, ensure_ascii=False, indent=2, sort_keys=False) + "\n"
    else:
        assert canonical_format == "toml"
        try:
            payload = tomli_w.dumps(value)
        except (TypeError, ValueError) as exc:
            raise ConfigCompileError(
                [
                    Diagnostic(
                        code="TOML_CONVERSION_UNSUPPORTED",
                        message=f"configuration cannot be represented as TOML: {exc}",
                        path="",
                    )
                ]
            ) from exc
    document_failure: TextDocumentError | None = None
    try:
        payload = ensure_bounded_utf8_document(payload)
    except TextDocumentError as exc:
        document_failure = exc
    if document_failure is not None:
        raise _config_document_error(document_failure, source="<conversion>", file_read=False)
    return payload


def write_config_file(path: str | Path, data: Mapping[str, Any], *, config_format: ConfigFormat | None = None) -> Path:
    """Atomically write one authoring document in the requested format."""

    if config_format is None:
        explicit_format = None
        format_failure = None
    else:
        explicit_format, format_failure = _detach_explicit_config_format(config_format)
    config_format = None
    if format_failure is not None:
        path = ""
        data = None
        raise _invalid_config_format(format_failure) from None
    target, path_failure = _resolve_config_path(path)
    path = ""
    if path_failure is not None or target is None:
        data = None
        raise ConfigCompileError(
            [
                Diagnostic(
                    code="CONFIG_WRITE_FAILED",
                    message="configuration output path cannot be resolved safely",
                    path="<config-output-path>",
                    actual=path_failure or "unavailable",
                )
            ]
        ) from None
    if explicit_format is None:
        inferred_failure: tuple[Diagnostic, ...] | None = None
        try:
            selected = infer_config_format(target)
        except ConfigCompileError as exc:
            inferred_failure = _detached_config_diagnostics(exc)
            selected = None
        if inferred_failure is not None:
            data = None
            raise ConfigCompileError(inferred_failure) from None
    else:
        selected = explicit_format
    assert selected is not None
    config_failure: tuple[Diagnostic, ...] | None = None
    try:
        payload = dump_config(data, config_format=selected)
    except ConfigCompileError as exc:
        config_failure = _detached_config_diagnostics(exc)
        payload = ""
    data = None
    if config_failure is not None:
        raise ConfigCompileError(config_failure) from None
    temporary_path: Path | None = None
    try:
        target.parent.mkdir(parents=True, exist_ok=True)
        with tempfile.NamedTemporaryFile(
            mode="w",
            encoding="utf-8",
            dir=target.parent,
            prefix=f".{target.name}.",
            delete=False,
        ) as temporary:
            temporary_path = Path(temporary.name)
            temporary.write(payload)
            temporary.flush()
            os.fsync(temporary.fileno())
        os.replace(temporary_path, target)
        temporary_path = None
    except (OSError, UnicodeError, TypeError, ValueError) as exc:
        raise ConfigCompileError(
            [
                Diagnostic(
                    code="CONFIG_WRITE_FAILED",
                    message=f"configuration cannot be written: {_safe_type_name(type(exc))}",
                    path=str(target),
                )
            ]
        ) from None
    finally:
        if temporary_path is not None:
            with suppress(OSError, TypeError, ValueError):
                temporary_path.unlink(missing_ok=True)
    return target


def _load_json(text: str, source: str) -> ParsedYaml:
    def pairs_hook(pairs: list[tuple[str, Any]]) -> dict[str, Any]:
        result: dict[str, Any] = {}
        for key, value in pairs:
            if key in result:
                raise _DuplicateJsonKey
            result[key] = value
        return result

    def reject_constant(value: str) -> None:
        raise _NonFiniteJsonNumber(f"non-finite JSON number {value}")

    duplicate_key = False
    try:
        data = json.loads(text, object_pairs_hook=pairs_hook, parse_constant=reject_constant)
    except _DuplicateJsonKey:
        duplicate_key = True
        data = None
    except _NonFiniteJsonNumber as exc:
        raise ConfigCompileError(
            [
                Diagnostic(
                    code="JSON_SYNTAX_ERROR",
                    message=str(exc),
                    path="",
                    location=SourceLocation(source),
                )
            ]
        ) from exc
    except (json.JSONDecodeError, RecursionError, TypeError, ValueError, OverflowError) as exc:
        is_syntax = isinstance(exc, json.JSONDecodeError)
        line = exc.lineno if is_syntax else None
        column = exc.colno if is_syntax else None
        raise ConfigCompileError(
            [
                Diagnostic(
                    code="JSON_SYNTAX_ERROR" if is_syntax else "JSON_VALUE_LIMIT_EXCEEDED",
                    message=str(exc) if is_syntax else "JSON document exceeds portable value limits",
                    path="",
                    location=SourceLocation(source, line, column),
                )
            ]
        ) from exc
    if duplicate_key:
        raise ConfigCompileError(
            [
                Diagnostic(
                    code="DUPLICATE_KEY",
                    message="JSON object contains a duplicate key",
                    path="",
                    location=SourceLocation(source),
                )
            ]
        )
    if not isinstance(data, dict):
        raise ConfigCompileError(
            [
                Diagnostic(
                    code="ROOT_MAPPING_REQUIRED",
                    message="configuration document root must be a mapping",
                    path="",
                    location=SourceLocation(source),
                )
            ]
        )
    return ParsedYaml(data=data, locations={"": SourceLocation(source)})


def _load_toml(text: str, source: str) -> ParsedYaml:
    try:
        data = tomllib.loads(text)
    except (tomllib.TOMLDecodeError, RecursionError, TypeError, ValueError, OverflowError) as exc:
        is_syntax = isinstance(exc, tomllib.TOMLDecodeError)
        raise ConfigCompileError(
            [
                Diagnostic(
                    code="TOML_SYNTAX_ERROR" if is_syntax else "TOML_VALUE_LIMIT_EXCEEDED",
                    message=str(exc) if is_syntax else "TOML document exceeds portable value limits",
                    path="",
                    location=SourceLocation(source),
                )
            ]
        ) from exc
    return ParsedYaml(data=data, locations={"": SourceLocation(source)})


def _validate_portable_value(
    value: Any,
    path: str,
    diagnostics: list[Diagnostic],
    source: str,
) -> None:
    try:
        validate_portable_graph(value, allow_tuples=False, allow_dataclasses=False)
    except PortableValueError as exc:
        _append_portable_diagnostic(exc, path, diagnostics, source)
    except (RecursionError, TypeError, ValueError, OverflowError) as exc:
        diagnostics.append(
            Diagnostic(
                code="PORTABLE_VALUE_VALIDATION_FAILED",
                message="configuration value could not be inspected safely",
                path=path,
                location=SourceLocation(source),
                actual=_safe_type_name(type(exc)),
            )
        )


def _append_portable_diagnostic(
    error: PortableValueError,
    path: str,
    diagnostics: list[Diagnostic],
    source: str,
) -> None:
    diagnostic_path = path
    for segment in split_path(error.path):
        diagnostic_path = join_path(diagnostic_path, segment)
    diagnostics.append(
        Diagnostic(
            code=error.code,
            message=error.message,
            path=diagnostic_path,
            location=SourceLocation(source),
            actual=error.actual,
        )
    )


def _config_document_error(error: TextDocumentError, *, source: str, file_read: bool) -> ConfigCompileError:
    read_failure = error.code == "PORTABLE_DOCUMENT_READ_FAILED" or (
        file_read and error.code == "PORTABLE_DOCUMENT_INVALID_UTF8"
    )
    code = "CONFIG_READ_FAILED" if read_failure else error.code
    message = "configuration file cannot be read safely" if code == "CONFIG_READ_FAILED" else error.message
    return ConfigCompileError(
        [
            Diagnostic(
                code=code,
                message=message,
                path="<config-path>" if code == "CONFIG_READ_FAILED" else "",
                location=SourceLocation(source),
                actual=error.actual,
            )
        ]
    )


def _invalid_config_source(actual: str | None) -> ConfigCompileError:
    return ConfigCompileError(
        [
            Diagnostic(
                code="INVALID_CONFIG_SOURCE",
                message="configuration source must be a non-empty UTF-8 string of at most 2048 bytes",
                path="<source>",
                actual=actual or "unavailable",
            )
        ]
    )


def _detach_explicit_config_format(value: Any) -> tuple[ConfigFormat | None, str | None]:
    """Admit only an exact allow-listed discriminator without reading subtypes."""

    actual_type = type(value)
    if actual_type is str:
        canonical = value
    else:
        type_mro, failure = _static_type_mro(actual_type)
        value = None
        if failure is not None:
            return None, failure
        if any(candidate is str for candidate in type_mro):
            # The public selector is exact-type-only. Static classification is
            # sufficient; copying a rejected subtype payload would only create
            # attacker-sized transient allocation.
            return None, "non-exact-str"
        return None, _safe_type_name(actual_type)
    value = None
    if canonical not in _CONFIG_FORMAT_ALLOWLIST:
        canonical = None
        return None, "unsupported"
    return cast(ConfigFormat, canonical), None


def _invalid_config_format(actual: str | None) -> ConfigCompileError:
    return ConfigCompileError(
        [
            Diagnostic(
                code="UNSUPPORTED_CONFIG_FORMAT",
                message="config_format must be exactly 'yaml', 'json', or 'toml'",
                path="<config-format>",
                actual=actual or "unavailable",
                suggestions=_CONFIG_FORMAT_ALLOWLIST,
            )
        ]
    )


def _detached_config_diagnostics(error: ConfigCompileError) -> tuple[Diagnostic, ...]:
    diagnostics = tuple(error.diagnostics)
    error.__traceback__ = None
    error.__cause__ = None
    error.__context__ = None
    return diagnostics


def _reject_toml_null(value: Any, path: str, diagnostics: list[Diagnostic]) -> None:
    if isinstance(value, dict):
        for key, item in value.items():
            _reject_toml_null(item, join_path(path, key), diagnostics)
    elif isinstance(value, list):
        for index, item in enumerate(value):
            _reject_toml_null(item, join_path(path, index), diagnostics)
    elif value is None:
        diagnostics.append(
            Diagnostic(
                code="TOML_NULL_UNSUPPORTED",
                message="TOML has no null value; remove it or convert to YAML/JSON",
                path=path,
            )
        )


__all__ = (
    "ConfigFormat",
    "dump_config",
    "infer_config_format",
    "load_config_file",
    "load_config_text",
    "normalize_config_mapping",
    "validate_config_mapping",
    "write_config_file",
)
