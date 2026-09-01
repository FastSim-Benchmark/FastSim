"""Secure local and HTTPS content-addressed resource resolution."""

from __future__ import annotations

import hashlib
import ipaddress
import os
import re
import tempfile
import urllib.error
import urllib.parse
import urllib.request
from collections.abc import Mapping
from dataclasses import dataclass
from pathlib import Path

from fastsim.diagnostics import ConfigCompileError, Diagnostic

_MAX_RESOURCE_URI_CHARACTERS = 2_048
_URI_SCHEME_RE = re.compile(r"^[a-z][a-z0-9+.-]*$")
_URI_HOST_LABEL_RE = re.compile(r"^[a-z0-9](?:[a-z0-9-]{0,61}[a-z0-9])?$")
_MALFORMED_PERCENT_ESCAPE_RE = re.compile(r"%(?![0-9A-Fa-f]{2})")
_INVALID_RESOURCE_URI_ACTUAL = "<invalid-resource-uri>"


class _ResourceUriLexicalError(ValueError):
    """A value cannot be admitted as a portable resource URI or local path."""


def _canonicalize_resource_uri(
    value: object,
    *,
    allow_local_path: bool,
    resolved: bool = False,
) -> str:
    """Admit one resource locator without touching files, caches, or networks.

    Authoring local paths are a separate lexical class: ordinary spaces, Unicode,
    and native separators remain path data until resolution.  Anything with a URI
    scheme must already be an ASCII, secret-free canonical URI.  Resolved
    provenance is narrower and may only be a canonical ``file`` or ``https`` URI.
    """

    if type(value) is not str or not value or str.__len__(value) > _MAX_RESOURCE_URI_CHARACTERS:
        raise _ResourceUriLexicalError("resource locator must be a non-empty bounded string")
    if _looks_like_windows_drive_path(value):
        if not allow_local_path or _local_path_has_forbidden_text(value):
            raise _ResourceUriLexicalError("local resource path is not portable")
        return value
    try:
        parsed = urllib.parse.urlsplit(value)
        _ = parsed.port
    except (TypeError, ValueError, UnicodeError):
        raise _ResourceUriLexicalError("resource URI cannot be parsed safely") from None
    if not parsed.scheme:
        if parsed.netloc or not allow_local_path or _local_path_has_forbidden_text(value):
            raise _ResourceUriLexicalError("local resource path is not portable")
        return value

    if (
        any(
            character.isspace() or ord(character) < 0x20 or 0x7F <= ord(character) <= 0x9F or ord(character) > 0x7F
            for character in value
        )
        or "\\" in value
        or _MALFORMED_PERCENT_ESCAPE_RE.search(value) is not None
        or _URI_SCHEME_RE.fullmatch(parsed.scheme) is None
        or parsed.query
        or parsed.fragment
        or parsed.username is not None
        or parsed.password is not None
        or "@" in parsed.netloc
        or "%" in parsed.netloc
    ):
        raise _ResourceUriLexicalError("resource URI is not canonical")

    scheme = parsed.scheme
    if resolved and scheme not in {"file", "https"}:
        raise _ResourceUriLexicalError("resolved resource URI must use file or https")
    if scheme == "file":
        if parsed.netloc or not parsed.path.startswith("/"):
            raise _ResourceUriLexicalError("file resource URI must contain one absolute local path")
    elif parsed.netloc:
        if not _authority_is_canonical(parsed):
            raise _ResourceUriLexicalError("resource URI authority is not canonical")
    elif scheme in {"http", "https"}:
        raise _ResourceUriLexicalError("network resource URI requires a canonical authority")

    if urllib.parse.urlunsplit(parsed) != value:
        raise _ResourceUriLexicalError("resource URI is not an exact canonical spelling")
    return value


def _resource_uri_is_canonical(value: object, *, allow_local_path: bool, resolved: bool = False) -> bool:
    try:
        canonical = _canonicalize_resource_uri(
            value,
            allow_local_path=allow_local_path,
            resolved=resolved,
        )
    except _ResourceUriLexicalError:
        return False
    return canonical == value


# Public spellings for the shared, side-effect-free Resource URI policy.  The
# underscored names remain available for the current internal callers while the
# configuration ingress surfaces migrate to the public contract.
ResourceUriLexicalError = _ResourceUriLexicalError
canonicalize_resource_uri = _canonicalize_resource_uri
resource_uri_is_canonical = _resource_uri_is_canonical


def _local_path_has_forbidden_text(value: str) -> bool:
    return any(
        ord(character) < 0x20 or 0x7F <= ord(character) <= 0x9F or (character.isspace() and character != " ")
        for character in value
    )


def _looks_like_windows_drive_path(value: str) -> bool:
    return len(value) >= 3 and value[0].isalpha() and value[1] == ":" and value[2] in {"/", "\\"}


def _authority_is_canonical(parsed: urllib.parse.SplitResult) -> bool:
    hostname = parsed.hostname
    if hostname is None or not hostname or hostname != hostname.lower():
        return False
    if ":" in hostname:
        try:
            ipaddress.IPv6Address(hostname)
        except ValueError:
            return False
        canonical_host = f"[{hostname}]"
    else:
        try:
            hostname.encode("ascii", errors="strict")
        except UnicodeError:
            return False
        if not _hostname_is_valid(hostname):
            return False
        canonical_host = hostname
    if parsed.port is not None:
        canonical_host = f"{canonical_host}:{parsed.port}"
    return parsed.netloc == canonical_host


def _hostname_is_valid(hostname: str) -> bool:
    if len(hostname) > 253:
        return False
    candidate = hostname[:-1] if hostname.endswith(".") else hostname
    if not candidate:
        return False
    try:
        ipaddress.IPv4Address(candidate)
    except ValueError:
        return all(_URI_HOST_LABEL_RE.fullmatch(label) is not None for label in candidate.split("."))
    return True


def file_sha256(path: Path) -> str:
    """Hash a file without reading it into memory at once."""

    digest = hashlib.sha256()
    with path.open("rb") as stream:
        for block in iter(lambda: stream.read(1024 * 1024), b""):
            digest.update(block)
    return digest.hexdigest()


def sanitize_uri(uri: str) -> str:
    """Remove credentials and query/fragment secrets from a URI."""

    parsed = urllib.parse.urlsplit(uri)
    if not parsed.scheme:
        return uri
    if parsed.scheme == "file":
        return urllib.parse.urlunsplit(("file", "", parsed.path, "", ""))
    if not parsed.netloc:
        return urllib.parse.urlunsplit((parsed.scheme, "", parsed.path, "", ""))
    host = parsed.hostname or ""
    if ":" in host and not host.startswith("["):
        host = f"[{host}]"
    port = parsed.port
    if port is not None:
        host = f"{host}:{port}"
    return urllib.parse.urlunsplit((parsed.scheme, host, parsed.path, "", ""))


@dataclass(frozen=True, slots=True)
class ResolvedResource:
    """Resolved immutable resource metadata."""

    requested_uri: str
    resolved_uri: str
    local_path: Path
    sha256: str
    cache_hit: bool


class ResourceResolver:
    """Resolve explicit resources without scanning arbitrary filesystem trees."""

    def __init__(
        self,
        *,
        trusted_roots: tuple[Path, ...] | list[Path],
        cache_dir: Path,
        offline: bool = False,
        timeout_seconds: float = 30.0,
        max_download_bytes: int = 2 * 1024 * 1024 * 1024,
        bearer_tokens_by_origin: Mapping[str, str] | None = None,
    ) -> None:
        roots = tuple(Path(root).resolve() for root in trusted_roots)
        if not roots:
            raise ValueError("at least one trusted root is required")
        self._trusted_roots = roots
        self._cache_dir = Path(cache_dir).resolve()
        self._offline = offline
        self._timeout_seconds = timeout_seconds
        self._max_download_bytes = max_download_bytes
        self._bearer_tokens_by_origin = _validate_bearer_tokens(bearer_tokens_by_origin or {})

    def resolve(
        self,
        uri: str,
        *,
        base_dir: Path,
        expected_sha256: str | None = None,
    ) -> ResolvedResource:
        try:
            canonical_uri = _canonicalize_resource_uri(uri, allow_local_path=True)
        except _ResourceUriLexicalError:
            raise self._error(
                "INVALID_RESOURCE_URI",
                "resource URI must be a canonical secret-free URI or a portable local path",
                _INVALID_RESOURCE_URI_ACTUAL,
            ) from None
        uri = canonical_uri
        parsed = urllib.parse.urlsplit(uri)
        if parsed.scheme in {"http", "https"}:
            if parsed.scheme != "https":
                raise self._error("INSECURE_RESOURCE_URI", "remote resources must use HTTPS", uri)
            return self._resolve_https(uri, expected_sha256)
        if parsed.scheme == "file":
            if (parsed.netloc and parsed.hostname is None) or parsed.hostname not in {None, "localhost"}:
                raise self._error(
                    "RESOURCE_FILE_HOST_FORBIDDEN",
                    "file resources only accept an empty host or localhost",
                    uri,
                )
            candidate = Path(urllib.request.url2pathname(parsed.path))
        elif parsed.scheme:
            raise self._error("UNSUPPORTED_RESOURCE_URI", f"unsupported resource scheme {parsed.scheme!r}", uri)
        else:
            candidate = Path(uri)
            if not candidate.is_absolute():
                candidate = Path(base_dir) / candidate
        return self._resolve_local(uri, candidate, expected_sha256)

    def _resolve_local(self, requested: str, candidate: Path, expected: str | None) -> ResolvedResource:
        if expected is not None and not _valid_sha256(expected):
            raise self._error("INVALID_RESOURCE_DIGEST", "resource SHA-256 must contain 64 hex digits", requested)
        resolved = candidate.resolve(strict=False)
        if not any(resolved.is_relative_to(root) for root in self._trusted_roots):
            raise self._error(
                "RESOURCE_OUTSIDE_TRUSTED_ROOT",
                "resource resolves outside all trusted roots",
                requested,
            )
        if not resolved.is_file():
            raise self._error("RESOURCE_NOT_FOUND", "resource file does not exist", requested)
        actual = file_sha256(resolved)
        if expected is not None and actual != expected.lower():
            raise self._error("RESOURCE_DIGEST_MISMATCH", "resource SHA-256 does not match manifest", requested)
        return ResolvedResource(
            requested_uri=resolved.as_uri(),
            resolved_uri=resolved.as_uri(),
            local_path=resolved,
            sha256=actual,
            cache_hit=True,
        )

    def _resolve_https(self, uri: str, expected: str | None) -> ResolvedResource:
        if expected is None or not _valid_sha256(expected):
            raise self._error(
                "REMOTE_DIGEST_REQUIRED",
                "HTTPS resources require an exact SHA-256",
                uri,
            )
        expected = expected.lower()
        target = self._cache_dir / "sha256" / expected[:2] / expected
        if target.is_file() and file_sha256(target) == expected:
            return ResolvedResource(uri, uri, target, expected, True)
        if self._offline:
            raise self._error("OFFLINE_RESOURCE_MISS", "resource is not present in the digest cache", uri)
        target.parent.mkdir(parents=True, exist_ok=True)
        request_headers = {"User-Agent": "FastSim-ConfigCompiler/1"}
        origin = _https_origin(uri)
        token = self._bearer_tokens_by_origin.get(origin)
        if token is not None:
            request_headers["Authorization"] = f"Bearer {token}"
        request = urllib.request.Request(uri, headers=request_headers)
        open_request = urllib.request.urlopen
        if token is not None:
            open_request = urllib.request.build_opener(_CredentialSafeRedirectHandler()).open
        temporary_path: Path | None = None
        try:
            with open_request(request, timeout=self._timeout_seconds) as response:
                final_uri = response.geturl()
                try:
                    canonical_final_uri = _canonicalize_resource_uri(final_uri, allow_local_path=False)
                except _ResourceUriLexicalError:
                    canonical_final_uri = ""
                if not canonical_final_uri.startswith("https://"):
                    raise self._error(
                        "INSECURE_RESOURCE_REDIRECT",
                        "remote resource redirected outside canonical HTTPS",
                        _INVALID_RESOURCE_URI_ACTUAL,
                    )
                declared_length = response.headers.get("Content-Length")
                if declared_length and int(declared_length) > self._max_download_bytes:
                    raise self._error("RESOURCE_TOO_LARGE", "remote resource exceeds download limit", uri)
                digest = hashlib.sha256()
                total = 0
                with tempfile.NamedTemporaryFile(dir=target.parent, delete=False) as temporary:
                    temporary_path = Path(temporary.name)
                    while block := response.read(1024 * 1024):
                        total += len(block)
                        if total > self._max_download_bytes:
                            raise self._error("RESOURCE_TOO_LARGE", "remote resource exceeds download limit", uri)
                        digest.update(block)
                        temporary.write(block)
            if digest.hexdigest() != expected:
                raise self._error("RESOURCE_DIGEST_MISMATCH", "downloaded SHA-256 does not match manifest", uri)
            assert temporary_path is not None
            os.replace(temporary_path, target)
            temporary_path = None
        except ConfigCompileError:
            raise
        except (OSError, ValueError, urllib.error.URLError) as exc:
            raise self._error(
                "RESOURCE_DOWNLOAD_FAILED", f"resource download failed: {type(exc).__name__}", uri
            ) from exc
        finally:
            if temporary_path is not None:
                temporary_path.unlink(missing_ok=True)
        return ResolvedResource(uri, uri, target, expected, False)

    @staticmethod
    def _error(code: str, message: str, uri: object) -> ConfigCompileError:
        return ConfigCompileError(
            [Diagnostic(code=code, message=message, path="resource", actual=_safe_sanitize_uri(uri))]
        )


def _safe_sanitize_uri(uri: object) -> str:
    if uri == _INVALID_RESOURCE_URI_ACTUAL:
        return _INVALID_RESOURCE_URI_ACTUAL
    if not isinstance(uri, str):
        return f"<{type(uri).__name__}>"
    try:
        return sanitize_uri(uri)
    except (TypeError, ValueError):
        return "<invalid-uri>"


def _valid_sha256(value: str) -> bool:
    return len(value) == 64 and all(character in "0123456789abcdefABCDEF" for character in value)


def _https_origin(uri: str) -> str:
    parsed = urllib.parse.urlsplit(uri)
    return urllib.parse.urlunsplit((parsed.scheme, parsed.netloc, "", "", ""))


def _validate_bearer_tokens(values: Mapping[str, str]) -> dict[str, str]:
    result: dict[str, str] = {}
    for origin, token in values.items():
        if type(origin) is not str or type(token) is not str:
            raise ValueError("bearer token origins and values must be bounded canonical HTTPS deployment data")
        parsed = urllib.parse.urlsplit(origin)
        canonical = urllib.parse.urlunsplit((parsed.scheme, parsed.netloc, "", "", ""))
        if (
            parsed.scheme != "https"
            or not parsed.hostname
            or origin != canonical
            or not token
            or len(token) > 4096
            or any(ord(character) < 0x20 or ord(character) == 0x7F for character in token)
        ):
            raise ValueError("bearer token origins and values must be bounded canonical HTTPS deployment data")
        result[origin] = token
    return result


class _CredentialSafeRedirectHandler(urllib.request.HTTPRedirectHandler):
    """Strip Authorization whenever an HTTPS redirect changes origin."""

    def redirect_request(self, req, fp, code, msg, headers, newurl):
        redirected = super().redirect_request(req, fp, code, msg, headers, newurl)
        if redirected is not None and _https_origin(req.full_url) != _https_origin(newurl):
            redirected.remove_header("Authorization")
        return redirected


__all__ = (
    "ResolvedResource",
    "ResourceResolver",
    "ResourceUriLexicalError",
    "canonicalize_resource_uri",
    "file_sha256",
    "resource_uri_is_canonical",
    "sanitize_uri",
)
