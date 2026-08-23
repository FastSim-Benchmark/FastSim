"""Stable, capability-limited artifact contracts for runtime plugins."""

from __future__ import annotations

import re
import urllib.parse
from dataclasses import dataclass
from typing import Protocol, runtime_checkable

ARTIFACT_READ_SERVICE_ID = "fastsim.artifact.read@1"

_ARTIFACT_ID = re.compile(r"^[A-Za-z][A-Za-z0-9_-]*$")
_FORMAT = re.compile(r"^[A-Za-z0-9][A-Za-z0-9+._-]*$")
_SHA256 = re.compile(r"^[0-9a-f]{64}$")
_MAX_TEXT = 4096


def _bounded_text(value: object, label: str) -> str:
    if type(value) is not str or not value or len(value) > _MAX_TEXT or "\x00" in value:
        raise TypeError(f"artifact {label} must be an exact non-empty bounded string")
    return value


def _safe_uri(value: object, label: str) -> str:
    text = _bounded_text(value, label)
    try:
        parsed = urllib.parse.urlsplit(text)
        _ = parsed.port
    except ValueError as error:
        raise ValueError(f"artifact {label} is not a valid sanitized URI") from error
    if parsed.username is not None or parsed.password is not None or parsed.query or parsed.fragment:
        raise ValueError(f"artifact {label} must not contain credentials, query parameters, or fragments")
    return text


@dataclass(frozen=True, slots=True)
class ArtifactDescriptor:
    """Path-free catalog metadata for one plugin-owned artifact."""

    artifact_id: str
    format: str
    sha256: str
    cache_hit: bool

    def __post_init__(self) -> None:
        if type(self.artifact_id) is not str or _ARTIFACT_ID.fullmatch(self.artifact_id) is None:
            raise TypeError("artifact_id must be an exact stable identifier")
        if type(self.format) is not str or _FORMAT.fullmatch(self.format) is None:
            raise TypeError("artifact format must be an exact stable identifier")
        if type(self.sha256) is not str or _SHA256.fullmatch(self.sha256) is None:
            raise TypeError("artifact sha256 must be a lowercase SHA-256 string")
        if type(self.cache_hit) is not bool:
            raise TypeError("artifact cache_hit must be an exact boolean")


@dataclass(frozen=True, slots=True)
class ResolvedArtifact(ArtifactDescriptor):
    """Artifact location returned only after an asynchronous digest check.

    The digest and byte count describe the content observed during ``resolve``.
    A returned path is a verified-at-resolution capability, not an open-file
    snapshot; callers that retain it remain inside FastSim's cooperative plugin
    trust boundary.
    """

    requested_uri: str
    resolved_uri: str
    local_path: str
    size_bytes: int

    def __post_init__(self) -> None:
        ArtifactDescriptor.__post_init__(self)
        _safe_uri(self.requested_uri, "requested_uri")
        _safe_uri(self.resolved_uri, "resolved_uri")
        local_path = _bounded_text(self.local_path, "local_path")
        if not local_path.startswith("/"):
            raise ValueError("artifact local_path must be absolute")
        if type(self.size_bytes) is not int or self.size_bytes < 0:
            raise TypeError("artifact size_bytes must be a non-negative exact integer")


@runtime_checkable
class ScopedArtifactReadService(Protocol):
    """Resolve only the artifacts compiled for one plugin instance.

    ``resolve`` revalidates the file digest outside the application loop before
    returning its path. Retaining a path after service revocation is outside
    the cooperative in-process plugin trust boundary.
    """

    @property
    def service_id(self) -> str: ...

    @property
    def descriptors(self) -> tuple[ArtifactDescriptor, ...]: ...

    async def resolve(self, artifact_id: str) -> ResolvedArtifact: ...


__all__ = (
    "ARTIFACT_READ_SERVICE_ID",
    "ArtifactDescriptor",
    "ResolvedArtifact",
    "ScopedArtifactReadService",
)
