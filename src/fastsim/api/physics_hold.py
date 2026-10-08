"""Generation-scoped physics holds; lifecycle and mailbox remain responsive."""

from dataclasses import dataclass
from typing import Protocol, runtime_checkable

PHYSICS_HOLD_SERVICE_KEY = "physics.hold"
PHYSICS_HOLD_SERVICE_ID = "fastsim.physics.hold@1"


@dataclass(frozen=True, slots=True)
class PhysicsHold:
    token: str
    run_id: str
    generation: int
    tick: int
    sim_time_s: float


@runtime_checkable
class PhysicsHoldService(Protocol):
    service_id: str

    async def acquire(self, channels: tuple[str, ...] = ()) -> PhysicsHold: ...
    async def snapshot(self, hold: PhysicsHold) -> PhysicsHold: ...
    async def execute(self, hold: PhysicsHold, session_id: str, chunk_id: str) -> PhysicsHold: ...
    async def abort(self, hold: PhysicsHold) -> None: ...
