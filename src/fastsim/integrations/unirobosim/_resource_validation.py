"""Integration-owned, I/O-free provenance checks and bounded file hashing."""

from __future__ import annotations

import hashlib
import re
import urllib.parse
from pathlib import Path

_MALFORMED_PERCENT_ESCAPE_RE = re.compile(r"%(?![0-9A-Fa-f]{2})")
_SCHEME_PREFIX_RE = re.compile(r"^[A-Za-z][A-Za-z0-9+.-]*:")


def requested_uri_is_canonical(value: str) -> bool:
    """Return whether a requested URI is already in the accepted safe form."""

    if (
        _MALFORMED_PERCENT_ESCAPE_RE.search(value) is not None
        or (_SCHEME_PREFIX_RE.match(value) is not None and "\\" in value)
        or any(_is_forbidden_uri_character(character) for character in value)
    ):
        return False
    try:
        parsed = urllib.parse.urlsplit(value)
        if not parsed.scheme and parsed.netloc:
            return False
        _ = parsed.port
        hostname = parsed.hostname
        canonical = _uri_without_credentials_or_suffix(parsed, value)
    except (TypeError, ValueError):
        return False
    if canonical != value:
        return False
    if parsed.netloc and (not hostname or "%" in parsed.netloc or "\\" in parsed.netloc):
        return False
    if parsed.scheme == "file":
        return not parsed.netloc and parsed.path.startswith("/")
    if parsed.scheme in {"http", "https"}:
        return bool(parsed.netloc and hostname)
    return True


def local_provenance_is_lexically_consistent(
    *,
    local_path: object,
    requested_uri: object,
    resolved_uri: object,
    cache_hit: object,
) -> bool:
    """Validate local provenance without resolving, opening, or stating the path."""

    if (
        type(local_path) is not str
        or not local_path
        or "\x00" in local_path
        or type(requested_uri) is not str
        or not requested_uri
        or type(resolved_uri) is not str
        or not resolved_uri
        or cache_hit is not True
    ):
        return False
    authored = Path(local_path)
    if not authored.is_absolute() or not requested_uri_is_canonical(requested_uri):
        return False
    try:
        expected_resolved_uri = authored.as_uri()
    except ValueError:
        return False
    return resolved_uri == expected_resolved_uri


def streaming_file_sha256(path: Path) -> str:
    """Hash a file in bounded blocks without depending on another FastSim layer."""

    digest = hashlib.sha256()
    with path.open("rb") as stream:
        for block in iter(lambda: stream.read(1024 * 1024), b""):
            digest.update(block)
    return digest.hexdigest()


def _uri_without_credentials_or_suffix(parsed: urllib.parse.SplitResult, original: str) -> str:
    if not parsed.scheme:
        return original
    if parsed.scheme == "file":
        return urllib.parse.urlunsplit(("file", "", parsed.path, "", ""))
    if not parsed.netloc:
        return urllib.parse.urlunsplit((parsed.scheme, "", parsed.path, "", ""))
    host = parsed.hostname or ""
    if ":" in host and not host.startswith("["):
        host = f"[{host}]"
    if parsed.port is not None:
        host = f"{host}:{parsed.port}"
    return urllib.parse.urlunsplit((parsed.scheme, host, parsed.path, "", ""))


def _is_forbidden_uri_character(character: str) -> bool:
    codepoint = ord(character)
    return character.isspace() or codepoint < 0x20 or 0x7F <= codepoint <= 0x9F


__all__ = (
    "local_provenance_is_lexically_consistent",
    "requested_uri_is_canonical",
    "streaming_file_sha256",
)
