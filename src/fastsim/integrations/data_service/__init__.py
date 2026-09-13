"""Direct-storage client and opt-in FastSim integration (no file relay)."""

from .client import (
    AssetsClient,
    AssetsError,
    PreparedAssets,
    bind_assets,
    create_run_binding,
    normalize_results_prefix,
    resolve_asset_references,
    result_write_prefix,
)

__all__ = [
    "AssetsClient",
    "AssetsError",
    "PreparedAssets",
    "bind_assets",
    "create_run_binding",
    "normalize_results_prefix",
    "resolve_asset_references",
    "result_write_prefix",
]
