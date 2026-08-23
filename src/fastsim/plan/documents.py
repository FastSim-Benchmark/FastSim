"""Bounded UTF-8 document ingress shared by portable-data interfaces."""

from __future__ import annotations

from pathlib import Path
from typing import BinaryIO

from .immutable import _admit_bounded_text, _safe_type_name
from .ingress import MAX_PORTABLE_PATH_BYTES, _resolve_bounded_path

MAX_RAW_DOCUMENT_BYTES = 16 * 1024 * 1024
# Every successful progress read contributes at least one byte to the bounded
# payload.  Keeping the guard tied to the raw byte budget admits a conforming
# one-byte short-read transport all the way to the 16 MiB boundary while still
# placing a deterministic ceiling on adversarial progressing reads.
_MAX_DOCUMENT_READ_CALLS = MAX_RAW_DOCUMENT_BYTES


class TextDocumentError(Exception):
    """A stable rejection from the raw portable-document boundary."""

    def __init__(self, code: str, message: str, *, actual: str | None = None) -> None:
        self.code = code
        self.message = message
        self.actual = actual
        super().__init__(message)


def ensure_bounded_utf8_document(text: str) -> str:
    """Return exact ``str`` text only when it fits the shared raw budget."""

    failure: tuple[str, str, str | None] | None = None
    try:
        canonical = _ensure_bounded_utf8_document(text)
    except TextDocumentError as exc:
        failure = _detached_text_document_failure(exc)
        canonical = ""
    except Exception as exc:
        failure = (
            "PORTABLE_DOCUMENT_INSPECTION_FAILED",
            "portable document text could not be inspected safely",
            _safe_type_name(type(exc)),
        )
        canonical = ""
    text = ""
    if failure is not None:
        _raise_text_document_failure(failure)
    return canonical


def _ensure_bounded_utf8_document(text: str) -> str:
    """Implementation whose traceback never crosses the public boundary."""

    admitted, failure = _admit_bounded_text(
        text,
        max_bytes=MAX_RAW_DOCUMENT_BYTES,
    )
    if failure == "not_string":
        raise TextDocumentError(
            "PORTABLE_DOCUMENT_TEXT_REQUIRED",
            "portable documents must be supplied as UTF-8 text",
            actual=_safe_type_name(type(text)),
        )
    if failure == "too_large":
        _raise_document_size()
    if failure == "invalid_unicode":
        raise TextDocumentError(
            "PORTABLE_DOCUMENT_INVALID_UTF8",
            "portable documents must contain valid UTF-8 text",
            actual="str",
        )
    if failure is not None:
        raise TextDocumentError(
            "PORTABLE_DOCUMENT_INSPECTION_FAILED",
            "portable document text could not be inspected safely",
            actual=failure,
        )
    if admitted is None:  # pragma: no cover - failure/result invariant
        raise TextDocumentError(
            "PORTABLE_DOCUMENT_INSPECTION_FAILED",
            "portable document text could not be inspected safely",
            actual="unavailable",
        )
    return admitted.canonical


def decode_bounded_utf8_document(payload: bytes) -> str:
    """Decode an already bounded request/file payload with the shared profile."""

    failure: tuple[str, str, str | None] | None = None
    try:
        text = _decode_bounded_utf8_document(payload)
    except TextDocumentError as exc:
        failure = _detached_text_document_failure(exc)
        text = ""
    except Exception as exc:
        failure = (
            "PORTABLE_DOCUMENT_READ_FAILED",
            "portable document payload could not be decoded safely",
            _safe_type_name(type(exc)),
        )
        text = ""
    payload = b""
    if failure is not None:
        _raise_text_document_failure(failure)
    return text


def _decode_bounded_utf8_document(payload: bytes, *, nul_checked: bool = False) -> str:
    """Implementation whose traceback never crosses the public boundary.

    ``nul_checked`` is private trust metadata used only after this module has
    admitted every exact stream chunk. Public callers cannot bypass the NUL
    scan exposed by :func:`decode_bounded_utf8_document`.
    """

    if type(payload) is not bytes:
        raise TextDocumentError(
            "PORTABLE_DOCUMENT_BYTES_REQUIRED",
            "portable document payloads must be exact bytes",
            actual=_safe_type_name(type(payload)),
        )
    if len(payload) > MAX_RAW_DOCUMENT_BYTES:
        _raise_document_size()
    if not nul_checked and _payload_contains_nul(payload):
        _raise_document_unicode(actual="bytes")
    try:
        text = bytes.decode(payload, "utf-8", "strict")
    except UnicodeDecodeError:
        invalid = True
        text = ""
    else:
        invalid = False
    if invalid:
        _raise_document_unicode(actual="bytes")
    return text


def read_bounded_utf8_document(path: str | Path) -> str:
    """Read at most the shared limit plus one byte, then decode strict UTF-8."""

    failure: tuple[str, str, str | None] | None = None
    source_path, path_failure = _resolve_bounded_path(path, max_bytes=MAX_PORTABLE_PATH_BYTES)
    path = ""
    if path_failure is not None or source_path is None:
        failure = (
            "PORTABLE_DOCUMENT_READ_FAILED",
            "portable document path could not be resolved safely",
            path_failure or "unavailable",
        )
        text = ""
    else:
        try:
            with source_path.open("rb") as stream:
                text = read_bounded_utf8_stream(stream)
        except TextDocumentError as exc:
            failure = _detached_text_document_failure(exc)
            text = ""
        except (OSError, TypeError, ValueError) as exc:
            failure = (
                "PORTABLE_DOCUMENT_READ_FAILED",
                "portable document could not be read safely",
                _safe_type_name(type(exc)),
            )
            text = ""
    if failure is not None:
        _raise_text_document_failure(failure)
    return text


def read_bounded_utf8_stream(stream: BinaryIO) -> str:
    """Bound and decode one binary stream, including streams that short-read."""

    failure: tuple[str, str, str | None] | None = None
    try:
        text = _read_bounded_utf8_stream(stream)
    except TextDocumentError as exc:
        failure = _detached_text_document_failure(exc)
        text = ""
    except Exception as exc:
        failure = (
            "PORTABLE_DOCUMENT_READ_FAILED",
            "portable document could not be read safely",
            _safe_type_name(type(exc)),
        )
        text = ""
    stream = None
    if failure is not None:
        _raise_text_document_failure(failure)
    return text


def _read_bounded_utf8_stream(stream: BinaryIO) -> str:
    """Implementation whose traceback never crosses the public boundary."""

    payload = bytearray()
    progressing_reads = 0
    while True:
        remaining = MAX_RAW_DOCUMENT_BYTES + 1 - bytearray.__len__(payload)
        try:
            chunk = stream.read(remaining)
        except Exception as exc:
            failure = _safe_type_name(type(exc))
            chunk = None
        else:
            failure = None
        if failure is not None:
            raise TextDocumentError(
                "PORTABLE_DOCUMENT_READ_FAILED",
                "portable document could not be read safely",
                actual=failure,
            )
        if type(chunk) is not bytes:
            raise TextDocumentError(
                "PORTABLE_DOCUMENT_READ_FAILED",
                "portable document reader did not return exact bytes",
                actual=_safe_type_name(type(chunk)),
            )
        chunk_size = bytes.__len__(chunk)
        if chunk_size > remaining:
            _raise_document_size()
        if chunk_size == 0:
            admitted_payload = bytes(payload)
            payload.clear()
            return _decode_bounded_utf8_document(admitted_payload, nul_checked=True)
        if bytearray.__len__(payload) + chunk_size > MAX_RAW_DOCUMENT_BYTES:
            _raise_document_size()
        if _payload_contains_nul(chunk):
            payload.clear()
            chunk = b""
            _raise_document_unicode(actual="bytes")
        progressing_reads += 1
        bytearray.extend(payload, chunk)
        if bytearray.__len__(payload) > MAX_RAW_DOCUMENT_BYTES:
            _raise_document_size()
        if progressing_reads > _MAX_DOCUMENT_READ_CALLS:
            raise TextDocumentError(
                "PORTABLE_DOCUMENT_READ_FAILED",
                "portable document reader made insufficient progress",
            )


def _raise_document_size() -> None:
    raise TextDocumentError(
        "PORTABLE_DOCUMENT_SIZE_EXCEEDED",
        f"portable documents may contain at most {MAX_RAW_DOCUMENT_BYTES} UTF-8 bytes",
    )


def _raise_document_unicode(*, actual: str) -> None:
    raise TextDocumentError(
        "PORTABLE_DOCUMENT_INVALID_UTF8",
        "portable documents must contain valid UTF-8 text without NUL",
        actual=actual,
    )


def _payload_contains_nul(payload: bytes) -> bool:
    """Perform the one NUL-admission scan assigned to these exact bytes."""

    return bytes.__contains__(payload, 0)


def _detached_text_document_failure(error: TextDocumentError) -> tuple[str, str, str | None]:
    fallback = (
        "PORTABLE_DOCUMENT_INSPECTION_FAILED",
        "portable document could not be inspected safely",
        "unavailable",
    )
    if type(error) is TextDocumentError:
        code = error.code
        message = error.message
        actual = error.actual
        if type(code) is str and type(message) is str and (actual is None or type(actual) is str):
            failure = (code, message, actual)
        else:
            failure = fallback
    else:
        failure = fallback
    try:
        error.__traceback__ = None
        error.__cause__ = None
        error.__context__ = None
    except BaseException:
        pass
    return failure


def _raise_text_document_failure(failure: tuple[str, str, str | None]) -> None:
    raise TextDocumentError(failure[0], failure[1], actual=failure[2]) from None


__all__ = (
    "MAX_RAW_DOCUMENT_BYTES",
    "TextDocumentError",
    "decode_bounded_utf8_document",
    "ensure_bounded_utf8_document",
    "read_bounded_utf8_document",
    "read_bounded_utf8_stream",
)
