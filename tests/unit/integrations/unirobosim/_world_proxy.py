from __future__ import annotations

from collections.abc import Iterable
from typing import Protocol, runtime_checkable

from unirobosim.api import (
    ArticulationCommand,
    ArticulationState,
    BuildReport,
    ContactState,
    DebugBatch,
    DebugPublishReport,
    DeformableCommand,
    DeformableState,
    EntityHandle,
    EntityPath,
    ParticleFluidCommand,
    ParticleFluidState,
    ResetResult,
    RigidBodyCommand,
    RigidBodyState,
    SensorSample,
    Tick,
    World,
    WorldState,
)


@runtime_checkable
class _PropertyProbe(Protocol):
    @property
    def marker(self) -> object: ...


class _PropertyProbeValue:
    def __init__(self) -> None:
        self.reads = 0

    @property
    def marker(self) -> object:
        self.reads += 1
        return None


_probe = _PropertyProbeValue()
if not isinstance(_probe, _PropertyProbe):  # pragma: no cover - supported runtimes accept the shape.
    raise RuntimeError("runtime Protocol property probe failed")
RUNTIME_PROTOCOL_PROPERTY_READS = _probe.reads
if RUNTIME_PROTOCOL_PROPERTY_READS not in {0, 1}:  # pragma: no cover - guards unsupported typing semantics.
    raise RuntimeError("runtime Protocol property lookup semantics are unsupported")


class ForwardingWorld:
    """Test-only World proxy with a complete static Protocol shape."""

    def __init__(self, inner: World) -> None:
        self.inner = inner

    @property
    def world_id(self) -> str:
        return self.inner.world_id

    @property
    def generation(self) -> int:
        return self.inner.generation

    @property
    def state(self) -> WorldState:
        return self.inner.state

    @property
    def tick(self) -> Tick:
        return self.inner.tick

    @property
    def build_report(self) -> BuildReport:
        return self.inner.build_report

    def resolve(self, path: EntityPath) -> EntityHandle:
        return self.inner.resolve(path)

    def reset(self, environment_indices: Iterable[int] | None = None) -> ResetResult:
        return self.inner.reset(environment_indices)

    def apply_articulation_command(self, command: ArticulationCommand) -> None:
        self.inner.apply_articulation_command(command)

    def read_articulation(self, handle: EntityHandle) -> ArticulationState:
        return self.inner.read_articulation(handle)

    def apply_rigid_body_command(self, command: RigidBodyCommand) -> None:
        self.inner.apply_rigid_body_command(command)

    def read_rigid_body(self, handle: EntityHandle) -> RigidBodyState:
        return self.inner.read_rigid_body(handle)

    def read_contact(self, handle: EntityHandle, force_threshold_n: float = 1.0e-6) -> ContactState:
        return self.inner.read_contact(handle, force_threshold_n)

    def apply_deformable_command(self, command: DeformableCommand) -> None:
        self.inner.apply_deformable_command(command)

    def read_deformable(self, handle: EntityHandle) -> DeformableState:
        return self.inner.read_deformable(handle)

    def apply_particle_fluid_command(self, command: ParticleFluidCommand) -> None:
        self.inner.apply_particle_fluid_command(command)

    def read_particle_fluid(self, handle: EntityHandle) -> ParticleFluidState:
        return self.inner.read_particle_fluid(handle)

    def read_sensor(self, handle: EntityHandle) -> SensorSample:
        return self.inner.read_sensor(handle)

    def publish_debug(self, batch: DebugBatch) -> DebugPublishReport:
        return self.inner.publish_debug(batch)

    def clear_debug(
        self,
        *,
        layer: str | None = None,
        group: str | None = None,
        primitive_id: str | None = None,
    ) -> int:
        return self.inner.clear_debug(layer=layer, group=group, primitive_id=primitive_id)

    def step(self, count: int = 1) -> Tick:
        return self.inner.step(count)

    def close(self) -> None:
        self.inner.close()
