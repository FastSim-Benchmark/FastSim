"""Public structural contract for startup-only UniRoboSim Provider discovery."""

from __future__ import annotations

from collections.abc import Callable, Iterable
from typing import Final, Protocol, TypeAlias

PROVIDER_ENTRY_POINT_GROUP: Final = "unirobosim.backends"
# The only package entry-point group accepted for UniRoboSim Providers.


class ProviderEntryPointDistribution(Protocol):
    """Installed distribution identity attached to a Provider entry point."""

    @property
    def name(self) -> str: ...

    @property
    def version(self) -> str: ...


class ProviderEntryPoint(Protocol):
    """Structural Provider entry point consumed during Runtime preparation.

    An :class:`importlib.metadata.EntryPoint` satisfies this shape. Embedding
    applications may supply a structurally equivalent record, but FastSim still
    checks every field against the backend identity frozen in the ExecutionPlan.
    """

    @property
    def name(self) -> str: ...

    @property
    def value(self) -> str: ...

    @property
    def group(self) -> str: ...

    @property
    def dist(self) -> ProviderEntryPointDistribution | None: ...

    def load(self) -> object: ...


ProviderEntryPointSource: TypeAlias = Callable[[], Iterable[ProviderEntryPoint]]


__all__ = (
    "PROVIDER_ENTRY_POINT_GROUP",
    "ProviderEntryPoint",
    "ProviderEntryPointDistribution",
    "ProviderEntryPointSource",
)
