"""Pinned backend aliases used before a Provider may be loaded."""

from __future__ import annotations

from dataclasses import dataclass
from types import MappingProxyType

from fastsim._backend_releases import GENESIS_COMPILER_CAPABILITIES, GENESIS_PROVIDER_VERSION
from fastsim.runtime import RuntimeInvariantError


@dataclass(frozen=True, slots=True)
class ArticulationAssetFormat:
    """One media type and its explicitly accepted local filename suffixes."""

    media_type: str
    suffixes: tuple[str, ...]


@dataclass(frozen=True, slots=True)
class BackendAlias:
    """Static metadata for one externally installed UniRoboSim adapter."""

    alias: str
    distribution: str
    entry_point_value: str
    provider_id: str
    provider_version: str
    contract_version: str
    provider_articulation_asset_formats: tuple[str, ...]
    fastsim_articulation_asset_formats: tuple[ArticulationAssetFormat, ...]
    required_capabilities: tuple[str, ...] = ()
    runtime_connection_mode: str | None = None
    native_clients_per_environment: int | None = None

    def fastsim_articulation_asset_format(self, media_type: object) -> ArticulationAssetFormat | None:
        """Return the one frozen FastSim format rule matching an exact media type."""

        matches = tuple(item for item in self.fastsim_articulation_asset_formats if media_type == item.media_type)
        return matches[0] if len(matches) == 1 else None

    def __post_init__(self) -> None:
        provider_formats = self.provider_articulation_asset_formats
        if (
            not provider_formats
            or any(not isinstance(value, str) or not value for value in provider_formats)
            or len(set(provider_formats)) != len(provider_formats)
        ):
            raise ValueError("provider articulation asset formats must be non-empty and unique")
        profile_formats = self.fastsim_articulation_asset_formats
        if not profile_formats or any(not isinstance(item, ArticulationAssetFormat) for item in profile_formats):
            raise ValueError("FastSim articulation asset formats must use explicit format rules")
        profile_media_types = tuple(item.media_type for item in profile_formats)
        if len(set(profile_media_types)) != len(profile_media_types) or any(
            media_type not in provider_formats for media_type in profile_media_types
        ):
            raise ValueError("FastSim articulation asset formats must be a unique provider-supported subset")
        for item in profile_formats:
            if (
                not isinstance(item.media_type, str)
                or not item.media_type
                or not item.suffixes
                or any(
                    not isinstance(suffix, str) or not suffix.startswith(".") or suffix != suffix.lower()
                    for suffix in item.suffixes
                )
                or len(set(item.suffixes)) != len(item.suffixes)
            ):
                raise ValueError("FastSim articulation asset suffix rules must be explicit and unique")


_URDF = ArticulationAssetFormat("model/vnd.urdf+xml", (".urdf",))
_USD = ArticulationAssetFormat("model/vnd.usd", (".usd", ".usda", ".usdc"))


_ALIASES = MappingProxyType(
    {
        "pybullet": BackendAlias(
            alias="pybullet",
            distribution="unirobosim-pybullet",
            entry_point_value="unirobosim_pybullet:create_provider",
            provider_id="bulletphysics.pybullet",
            provider_version="0.9.4",
            contract_version="v0alpha5",
            provider_articulation_asset_formats=("model/vnd.urdf+xml",),
            fastsim_articulation_asset_formats=(_URDF,),
            required_capabilities=("runtime.diagnostics@1",),
            runtime_connection_mode="direct",
            native_clients_per_environment=1,
        ),
        "mujoco": BackendAlias(
            alias="mujoco",
            distribution="unirobosim-mujoco",
            entry_point_value="unirobosim_mujoco:create_provider",
            provider_id="google-deepmind.mujoco",
            provider_version="0.9.4",
            contract_version="v0alpha5",
            provider_articulation_asset_formats=(
                "application/xml",
                "model/vnd.mujoco.mjcf+xml",
                "model/vnd.urdf+xml",
            ),
            fastsim_articulation_asset_formats=(_URDF,),
        ),
        "isaaclab": BackendAlias(
            alias="isaaclab",
            distribution="unirobosim-isaaclab",
            entry_point_value="unirobosim_isaaclab:create_easy_provider",
            provider_id="nvidia.isaaclab",
            provider_version="0.10.29.post1",
            contract_version="v0alpha6",
            provider_articulation_asset_formats=("model/vnd.usd",),
            fastsim_articulation_asset_formats=(_USD,),
        ),
        "genesis": BackendAlias(
            alias="genesis",
            distribution="unirobosim-genesis",
            entry_point_value="unirobosim_genesis:create_provider",
            provider_id="genesis-world.genesis",
            provider_version=GENESIS_PROVIDER_VERSION,
            contract_version="v0alpha6",
            provider_articulation_asset_formats=("model/vnd.urdf+xml", "model/vnd.usd"),
            fastsim_articulation_asset_formats=(_URDF, _USD),
            required_capabilities=GENESIS_COMPILER_CAPABILITIES,
        ),
    }
)


def backend_alias(alias: str) -> BackendAlias:
    """Resolve an exact configured alias without importing an adapter."""

    if not isinstance(alias, str) or not alias:
        raise RuntimeInvariantError("unirobosim.discovery: backend alias must be non-empty")
    try:
        return _ALIASES[alias]
    except KeyError:
        choices = ", ".join(sorted(_ALIASES))
        raise RuntimeInvariantError(
            f"unirobosim.discovery: backend alias {alias!r} is unsupported; expected one of [{choices}]"
        ) from None


__all__ = ("ArticulationAssetFormat", "BackendAlias", "backend_alias")
