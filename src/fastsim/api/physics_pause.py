"""Optional, capability-scoped native physics pause for model inference.

The service belongs to one run and one control producer.  It never exposes a
simulator, RuntimeKernel, application facade, or another producer's session.
"""

from __future__ import annotations

from dataclasses import dataclass, field
from typing import Protocol, runtime_checkable

PHYSICS_PAUSE_SERVICE_KEY = "physics.pause"
PHYSICS_PAUSE_SERVICE_ID = "fastsim.physics.pause@1"


class PhysicsPauseError(RuntimeError):
    """The pause lease or its native runtime boundary is no longer usable."""


@dataclass(frozen=True, slots=True)
class PhysicsPauseSnapshot:
    run_id: str
    generation: int
    tick: int
    sim_time_s: float


@dataclass(frozen=True, slots=True)
class PhysicsPauseLease:
    run_id: str
    generation: int
    tick: int
    sim_time_s: float
    observation_channels: tuple[str, ...]
    lease_id: str = field(repr=False)


@runtime_checkable
class PhysicsPauseService(Protocol):
    @property
    def service_id(self) -> str: ...

    async def acquire(
        self,
        observation_channels: tuple[str, ...],
        *,
        generation: int | None = None,
        timeout_s: float = 30.0,
    ) -> PhysicsPauseLease: ...

    async def snapshot(self, lease: PhysicsPauseLease) -> PhysicsPauseSnapshot: ...

    async def align(
        self,
        lease: PhysicsPauseLease,
        observation_channels: tuple[str, ...] | None = None,
        *,
        timeout_s: float = 30.0,
    ) -> PhysicsPauseSnapshot: ...

    async def execute(
        self,
        lease: PhysicsPauseLease,
        session_id: str,
        chunk_id: str,
        *,
        timeout_s: float = 300.0,
    ) -> PhysicsPauseSnapshot: ...

    async def release(self, lease: PhysicsPauseLease) -> None: ...
