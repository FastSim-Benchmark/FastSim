"""Shared local articulation-asset validation for projection and build recheck."""

from __future__ import annotations

from pathlib import Path

from ._resource_validation import local_provenance_is_lexically_consistent, streaming_file_sha256
from .aliases import BackendAlias


class LocalArticulationAssetError(ValueError):
    """A stable validation class that callers map into their own error boundary."""

    def __init__(self, code: str, detail: str = "") -> None:
        super().__init__(detail)
        self.code = code
        self.detail = detail


def validate_local_articulation_asset(
    alias: BackendAlias,
    *,
    media_type: object,
    local_path: object,
    sha256: object,
    requested_uri: object,
    resolved_uri: object,
    cache_hit: object,
) -> Path:
    """Validate and rehash one backend-profile articulation asset."""

    format_rule = alias.fastsim_articulation_asset_format(media_type)
    if format_rule is None:
        raise LocalArticulationAssetError("media_type")
    if not isinstance(local_path, str) or not local_path or "\x00" in local_path:
        raise LocalArticulationAssetError("path")
    authored = Path(local_path)
    if not authored.is_absolute():
        raise LocalArticulationAssetError("path")
    if not local_provenance_is_lexically_consistent(
        local_path=local_path,
        requested_uri=requested_uri,
        resolved_uri=resolved_uri,
        cache_hit=cache_hit,
    ):
        raise LocalArticulationAssetError("provenance")
    try:
        canonical = authored.resolve(strict=True)
    except (OSError, RuntimeError, ValueError) as error:
        raise LocalArticulationAssetError("path") from error
    if canonical != authored or canonical.suffix.lower() not in format_rule.suffixes or not canonical.is_file():
        suffixes = "/".join(format_rule.suffixes)
        detail = f"{suffixes} file for {format_rule.media_type!r}"
        raise LocalArticulationAssetError("canonical", detail)
    try:
        digest = streaming_file_sha256(canonical)
    except OSError as error:
        raise LocalArticulationAssetError("hash") from error
    if digest != sha256:
        raise LocalArticulationAssetError("digest")
    if resolved_uri != canonical.as_uri():
        raise LocalArticulationAssetError("provenance")
    return canonical


__all__ = ("LocalArticulationAssetError", "validate_local_articulation_asset")
