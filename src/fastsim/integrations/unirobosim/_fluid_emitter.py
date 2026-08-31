"""Runtime-authority liquid emission, attachment and reservoir scheduler."""

from __future__ import annotations

import math
import threading
from collections.abc import Callable
from dataclasses import dataclass
from types import MappingProxyType
from typing import cast

from fastsim.plan import ExecutionPlan, FrozenDict
from fastsim.runtime import (
    AuthorityGenerationEnding,
    AuthorityGenerationStarted,
    AuthorityParticipantClose,
    AuthorityParticipantSpec,
    AuthorityPrepareContext,
    AuthorityTickCommit,
    AuthorityTickStart,
    FluidAttachment,
    FluidAuditEnvelope,
    FluidAuditHub,
    FluidAuditService,
    FluidEmissionBatch,
    FluidEmitterRequest,
    FluidEmitterService,
    FluidEmitterState,
    FluidEmitterStatus,
    FluidReplayService,
    FluidReservoirSpec,
    FluidReservoirStatus,
    FluidTrigger,
    FluidTriggerMode,
    RuntimeInvariantError,
    RuntimeSnapshot,
    RuntimeState,
)

from .adapter import _UniRoboSimAdapter
from .projection import UniRoboSimProjection

_MASK_64 = (1 << 64) - 1
_IDENTITY_XYZW = (0.0, 0.0, 0.0, 1.0)
_ZERO3 = (0.0, 0.0, 0.0)


@dataclass(slots=True)
class _Reservoir:
    spec: FluidReservoirSpec
    generation: int
    remaining_volume_ml: float


@dataclass(slots=True)
class _Emitter:
    request: FluidEmitterRequest
    generation: int
    started_tick: int
    first_particle: int
    reserved_particles: int
    rate_particles_s: float
    particle_volume_ml: float
    completion_reason: str
    emitted_particles: int = 0
    accumulator: float = 0.0
    flow_time_s: float = 0.0
    enabled: bool = True
    flowing: bool = False
    state: FluidEmitterState = FluidEmitterState.PAUSED
    stop_reason: str | None = None


@dataclass(frozen=True, slots=True)
class _OutletState:
    position_m: tuple[float, float, float]
    direction: tuple[float, float, float]
    inherited_velocity_m_s: tuple[float, float, float]


@dataclass(frozen=True, slots=True)
class _PendingBatch:
    emitter: _Emitter
    outlet: _OutletState
    indices: tuple[int, ...]
    positions: tuple[tuple[float, float, float], ...]
    velocities: tuple[tuple[float, float, float], ...]


def _configured_fluid_declarations(
    plan: ExecutionPlan,
) -> tuple[tuple[FluidReservoirSpec, ...], tuple[FluidEmitterRequest, ...]]:
    """Translate compiler-owned Scenario declarations to the existing Core API types."""

    if type(plan) is not ExecutionPlan:
        raise TypeError("configured fluid declarations require an exact ExecutionPlan")
    fluids = plan.scenario.scene.get("fluids")
    if fluids is None:
        return (), ()
    if not isinstance(fluids, FrozenDict):
        raise ValueError("compiled scenario.scene.fluids must be immutable")
    reservoirs: list[FluidReservoirSpec] = []
    emitters: list[FluidEmitterRequest] = []
    for fluid_name, entity in sorted(fluids.items()):
        if not isinstance(entity, FrozenDict):
            raise ValueError("compiled fluid entity must be immutable")
        fluid_id = f"fluids.{fluid_name}"
        configured_reservoirs = entity.get("reservoirs", FrozenDict())
        if not isinstance(configured_reservoirs, FrozenDict):
            raise ValueError("compiled fluid reservoirs must be immutable")
        for reservoir_id, spec in sorted(configured_reservoirs.items()):
            if not isinstance(spec, FrozenDict):
                raise ValueError("compiled fluid reservoir must be immutable")
            reservoirs.append(
                FluidReservoirSpec(
                    reservoir_id=reservoir_id,
                    fluid_id=fluid_id,
                    capacity_ml=spec["capacity_ml"],
                    initial_volume_ml=spec["initial_volume_ml"],
                )
            )

        configured_emitters = entity.get("emitters", FrozenDict())
        if not isinstance(configured_emitters, FrozenDict):
            raise ValueError("compiled fluid emitters must be immutable")
        for emitter_id, declaration in sorted(configured_emitters.items()):
            if not isinstance(declaration, FrozenDict):
                raise ValueError("compiled fluid emitter must be immutable")
            flow = declaration["flow"]
            limit = declaration["limit"]
            trigger = declaration["trigger"]
            bind = declaration["bind"]
            if not all(isinstance(item, FrozenDict) for item in (flow, limit, trigger)):
                raise ValueError("compiled fluid emitter sub-sections must be immutable")
            attachment = None
            if bind is not None:
                if not isinstance(bind, FrozenDict):
                    raise ValueError("compiled fluid emitter binding must be immutable")
                attachment = FluidAttachment(
                    parent=bind["entity"],
                    link_name=bind["link"],
                    position_m=declaration["position_m"],
                    orientation_xyzw=declaration["orientation_xyzw"],
                    direction_local=declaration["direction"],
                    inherit_velocity=declaration["inherit_velocity"],
                )
            emitters.append(
                FluidEmitterRequest(
                    emitter_id=emitter_id,
                    fluid_id=fluid_id,
                    position_m=declaration["position_m"],
                    direction=declaration["direction"],
                    attachment=attachment,
                    reservoir_id=declaration["reservoir"],
                    speed_m_s=flow["speed_m_s"],
                    rate_particles_s=flow["rate_particles_s"],
                    flow_rate_ml_s=flow["rate_ml_s"],
                    particle_count=limit["particle_count"],
                    volume_ml=limit["volume_ml"],
                    duration_s=limit["duration_s"],
                    spread_radius_m=flow["spread_radius_m"],
                    spray_half_angle_rad=math.radians(flow["spray_half_angle_deg"]),
                    trigger=FluidTrigger(
                        mode=FluidTriggerMode(trigger["mode"]),
                        start_angle_rad=math.radians(trigger["start_angle_deg"]),
                        stop_angle_rad=math.radians(trigger["stop_angle_deg"]),
                    ),
                    enabled=declaration["enabled"],
                    seed=declaration["seed"],
                )
            )
    return tuple(reservoirs), tuple(emitters)


class _FluidEmitterRoot:
    """Own the plugin facade and no-work-when-idle authority participant."""

    def __init__(
        self,
        projection: UniRoboSimProjection,
        adapter: _UniRoboSimAdapter,
        run_id: str,
        *,
        configured_reservoirs: tuple[FluidReservoirSpec, ...] = (),
        configured_emitters: tuple[FluidEmitterRequest, ...] = (),
        audit_hub: FluidAuditHub | None = None,
        replay_enabled: bool = False,
    ) -> None:
        self._adapter = adapter
        self._run_id = run_id
        self._capacities = {fluid.entity_id: fluid.particle_count for fluid in projection.fluids}
        self._particle_volume_ml = {
            fluid.entity_id: fluid.particle_mass_kg / fluid.rest_density_kg_m3 * 1_000_000.0
            for fluid in projection.fluids
        }
        self._particle_min_separation_m = {
            fluid.entity_id: fluid.particle_radius_m * 0.63 for fluid in projection.fluids
        }
        self._gravity_m_s2 = cast(
            tuple[float, float, float],
            tuple(float(value) for value in projection.world_spec.physics.gravity_m_s2),
        )
        gravity_norm = math.sqrt(sum(value * value for value in self._gravity_m_s2))
        self._gravity_direction = cast(
            tuple[float, float, float],
            (
                (0.0, 0.0, -1.0)
                if gravity_norm <= 1.0e-12
                else tuple(value / gravity_norm for value in self._gravity_m_s2)
            ),
        )
        self._next = {entity_id: 0 for entity_id in self._capacities}
        self._emitters: dict[str, _Emitter] = {}
        self._reservoirs: dict[str, _Reservoir] = {}
        self._configured_reservoirs = configured_reservoirs
        self._configured_emitters = configured_emitters
        if audit_hub is not None and type(audit_hub) is not FluidAuditHub:
            raise TypeError("audit_hub must be an exact FluidAuditHub or None")
        if type(replay_enabled) is not bool:
            raise TypeError("replay_enabled must be boolean")
        self._audit_hub = audit_hub
        self._replay_enabled = replay_enabled
        self._replay_schedule: tuple[FluidAuditEnvelope, ...] | None = None
        self._replay_by_tick: MappingProxyType[int, tuple[FluidAuditEnvelope, ...]] | None = None
        self._replay_generation: int | None = None
        self._snapshot: RuntimeSnapshot | None = None
        self._snapshot_provider: Callable[[], RuntimeSnapshot] | None = None
        self._dt = 0.0
        self._prepared = False
        self._closed = False
        self._lock = threading.RLock()
        self.service = FluidEmitterService(
            self._start,
            self._stop,
            self._status,
            set_enabled=self._set_enabled,
            create_reservoir=self._create_reservoir,
            reservoir_status=self._reservoir_status,
            set_reservoir_volume=self._set_reservoir_volume,
        )
        self.audit_service = (
            None
            if audit_hub is None
            else FluidAuditService(
                audit_hub.subscribe,
                lambda: audit_hub.subscriber_count,
                lambda: audit_hub.last_sequence,
            )
        )
        self.replay_service = (
            FluidReplayService(self._load_replay, lambda: self._replay_schedule is not None)
            if replay_enabled
            else None
        )

    def bind_snapshot_provider(self, provider: Callable[[], RuntimeSnapshot]) -> None:
        """Bind the composed Runtime after both roots have been constructed."""

        if not callable(provider) or self._snapshot_provider is not None:
            raise RuntimeError("fluid emitter snapshot provider can be bound exactly once")
        self._snapshot_provider = provider

    def participant_spec(self) -> AuthorityParticipantSpec:
        return AuthorityParticipantSpec("fastsim.fluid.emitters", 90, self)

    def prepare(self, context: AuthorityPrepareContext) -> None:
        if context.run_id != self._run_id:
            raise RuntimeInvariantError("fluid emitter run identity changed")
        with self._lock:
            self._prepared = True
            self._dt = context.physics_dt_seconds

    def generation_started(self, context: AuthorityGenerationStarted) -> None:
        with self._lock:
            if self._replay_schedule is not None:
                if self._replay_generation != context.runtime.generation:
                    raise RuntimeInvariantError("fluid replay supports one generation and cannot cross reset")
                self._snapshot = context.runtime
                return
            self._snapshot = context.runtime
            self._next = {entity_id: 0 for entity_id in self._capacities}
            self._emitters.clear()
            for reservoir in self._reservoirs.values():
                reservoir.generation = context.runtime.generation
                reservoir.remaining_volume_ml = reservoir.spec.initial_volume_ml
            for spec in self._configured_reservoirs:
                existing = self._reservoirs.get(spec.reservoir_id)
                if existing is None:
                    self._reservoirs[spec.reservoir_id] = _Reservoir(
                        spec,
                        context.runtime.generation,
                        spec.initial_volume_ml,
                    )
                elif existing.spec != spec:
                    raise RuntimeInvariantError("configured fluid reservoir identity changed")
            for request in self._configured_emitters:
                self._start_locked(request, context.runtime)

    def before_physics(self, context: AuthorityTickStart) -> None:
        with self._lock:
            self._snapshot = context.runtime
            replay = self._replay_by_tick
            if replay is not None:
                due = replay.get(context.next_tick, ())
                for envelope in due:
                    self._emit_replay_batch(context, envelope)
                return
            candidates = tuple(
                emitter
                for emitter in self._emitters.values()
                if emitter.state not in {FluidEmitterState.COMPLETED, FluidEmitterState.STOPPED}
            )
            if not candidates:
                return
            parents = tuple(
                sorted(
                    {
                        (
                            emitter.request.attachment.parent,
                            emitter.request.attachment.link_name,
                        )
                        for emitter in candidates
                        if emitter.request.attachment is not None
                        and emitter.request.attachment.parent is not None
                    }
                )
            )

        # One coherent provider read serves every bound emitter in this tick.
        parent_states = self._adapter._fluid_attachment_states(parents) if parents else {}
        pending: list[_PendingBatch] = []
        with self._lock:
            for emitter in candidates:
                if emitter.state in {FluidEmitterState.COMPLETED, FluidEmitterState.STOPPED}:
                    continue
                outlet = _outlet_state(emitter.request, parent_states)
                _update_flow_state(emitter, outlet.direction, self._gravity_direction)
                if not emitter.flowing:
                    continue
                reservoir = (
                    None
                    if emitter.request.reservoir_id is None
                    else self._reservoirs.get(emitter.request.reservoir_id)
                )
                if reservoir is not None and reservoir.remaining_volume_ml + 1.0e-12 < emitter.particle_volume_ml:
                    _complete(emitter, "reservoir_empty")
                    continue
                emitter.accumulator += emitter.rate_particles_s * self._dt
                remaining = emitter.reserved_particles - emitter.emitted_particles
                count = min(int(emitter.accumulator), remaining)
                if reservoir is not None:
                    count = min(count, int((reservoir.remaining_volume_ml + 1.0e-12) / emitter.particle_volume_ml))
                if count <= 0:
                    emitter.flow_time_s += self._dt
                    continue
                begin = emitter.first_particle + emitter.emitted_particles
                indices = tuple(range(begin, begin + count))
                positions, velocities = _batch_values(
                    emitter,
                    count,
                    outlet,
                    self._gravity_m_s2,
                    self._particle_min_separation_m[emitter.request.fluid_id],
                )
                pending.append(_PendingBatch(emitter, outlet, indices, positions, velocities))

        # Backend mutation happens without holding the service lock. Runtime
        # authority serializes this method with reset and tick transitions.
        for batch in pending:
            self._adapter._emit_particle_fluid(
                batch.emitter.request.fluid_id,
                batch.indices,
                batch.positions,
                batch.velocities,
            )
            sequence_offset = batch.emitter.emitted_particles
            with self._lock:
                emitter = batch.emitter
                count = len(batch.indices)
                emitter.accumulator -= count
                emitter.emitted_particles += count
                emitter.flow_time_s += self._dt
                if emitter.request.reservoir_id is not None:
                    reservoir = self._reservoirs[emitter.request.reservoir_id]
                    reservoir.remaining_volume_ml = max(
                        0.0,
                        reservoir.remaining_volume_ml - count * emitter.particle_volume_ml,
                    )
                if emitter.emitted_particles >= emitter.reserved_particles:
                    _complete(emitter, emitter.completion_reason)
                elif (
                    emitter.request.reservoir_id is not None
                    and self._reservoirs[emitter.request.reservoir_id].remaining_volume_ml + 1.0e-12
                    < emitter.particle_volume_ml
                ):
                    _complete(emitter, "reservoir_empty")
            audit_hub = self._audit_hub
            if audit_hub is not None and audit_hub.has_subscribers:
                request = batch.emitter.request
                audit_hub.publish(
                    generation=context.runtime.generation,
                    sim_tick=context.next_tick,
                    sim_time_s=context.runtime.sim_time_seconds + context.nominal_dt_seconds,
                    payload=FluidEmissionBatch(
                        emitter_id=request.emitter_id or "",
                        fluid_id=request.fluid_id,
                        first_particle_index=batch.indices[0],
                        particle_count=len(batch.indices),
                        sequence_offset=sequence_offset,
                        outlet_position_m=batch.outlet.position_m,
                        outlet_direction=batch.outlet.direction,
                        inherited_velocity_m_s=batch.outlet.inherited_velocity_m_s,
                        rate_particles_s=batch.emitter.rate_particles_s,
                        speed_m_s=request.speed_m_s,
                        spread_radius_m=request.spread_radius_m,
                        spray_half_angle_rad=request.spray_half_angle_rad,
                        seed=request.seed,
                        gravity_m_s2=self._gravity_m_s2,
                        minimum_separation_m=self._particle_min_separation_m[request.fluid_id],
                    ),
                )

    def after_commit(self, context: AuthorityTickCommit) -> None:
        with self._lock:
            self._snapshot = context.runtime

    def generation_ending(self, context: AuthorityGenerationEnding) -> None:
        with self._lock:
            for emitter in self._emitters.values():
                if emitter.state not in {FluidEmitterState.COMPLETED, FluidEmitterState.STOPPED}:
                    emitter.state = FluidEmitterState.STOPPED
                    emitter.flowing = False
                    emitter.stop_reason = context.reason.value
            self._snapshot = context.runtime

    def close(self, context: AuthorityParticipantClose) -> None:
        with self._lock:
            self._closed = True
            self._emitters.clear()
            self._reservoirs.clear()
            self._next.clear()
            self._configured_emitters = ()
            self._configured_reservoirs = ()
            self._replay_schedule = None
            self._replay_by_tick = None
            self._replay_generation = None
            self._snapshot = None
            self._snapshot_provider = None
            audit_hub = self._audit_hub
            self._audit_hub = None
        if audit_hub is not None:
            audit_hub.close()

    def _start(self, request: FluidEmitterRequest) -> FluidEmitterStatus:
        with self._lock:
            self._require_live_mutations()
            snapshot = self._usable_snapshot()
            return self._start_locked(request, snapshot)

    def _start_locked(self, request: FluidEmitterRequest, snapshot: RuntimeSnapshot) -> FluidEmitterStatus:
        assert request.emitter_id is not None
        if request.emitter_id in self._emitters:
            raise ValueError(f"fluid emitter {request.emitter_id!r} already exists")
        capacity = self._capacities.get(request.fluid_id)
        if capacity is None:
            raise ValueError(f"fluid entity {request.fluid_id!r} is not present in the scene")
        particle_volume_ml = self._particle_volume_ml[request.fluid_id]
        rate = (
            request.rate_particles_s
            if request.rate_particles_s is not None
            else request.flow_rate_ml_s / particle_volume_ml  # type: ignore[operator]
        )
        limits: list[tuple[int, str]] = [(capacity - self._next[request.fluid_id], "particle_pool_exhausted")]
        if request.particle_count is not None:
            limits.append((request.particle_count, "particle_limit_reached"))
        if request.volume_ml is not None:
            limits.append((int((request.volume_ml + 1.0e-12) / particle_volume_ml), "volume_limit_reached"))
        if request.duration_s is not None:
            limits.append((max(1, math.ceil(rate * request.duration_s - 1.0e-12)), "duration_reached"))
        reservoir = None
        if request.reservoir_id is not None:
            reservoir = self._reservoirs.get(request.reservoir_id)
            if reservoir is None:
                raise ValueError(f"fluid reservoir {request.reservoir_id!r} does not exist")
            if reservoir.spec.fluid_id != request.fluid_id:
                raise ValueError("fluid emitter and reservoir must reference the same fluid entity")
            limits.append(
                (
                    int((reservoir.remaining_volume_ml + 1.0e-12) / particle_volume_ml),
                    "reservoir_empty",
                )
            )
        reserved, completion_reason = min(limits, key=lambda item: item[0])
        if reserved <= 0:
            reason = "reservoir is empty" if reservoir is not None else "fluid particle pool is exhausted"
            raise ValueError(reason)
        first = self._next[request.fluid_id]
        emitter = _Emitter(
            request=request,
            generation=snapshot.generation,
            started_tick=snapshot.tick,
            first_particle=first,
            reserved_particles=reserved,
            rate_particles_s=rate,
            particle_volume_ml=particle_volume_ml,
            completion_reason=completion_reason,
            enabled=request.enabled,
        )
        _update_flow_state(emitter, request.direction, self._gravity_direction, initial=True)
        self._next[request.fluid_id] = first + reserved
        self._emitters[request.emitter_id] = emitter
        return self._emitter_status(emitter)

    def _stop(self, emitter_id: str) -> FluidEmitterStatus:
        with self._lock:
            self._require_live_mutations()
            emitter = self._required(emitter_id)
            if emitter.state not in {FluidEmitterState.COMPLETED, FluidEmitterState.STOPPED}:
                emitter.state = FluidEmitterState.STOPPED
                emitter.flowing = False
                emitter.stop_reason = "requested"
            return self._emitter_status(emitter)

    def _set_enabled(self, emitter_id: str, enabled: bool) -> FluidEmitterStatus:
        with self._lock:
            self._require_live_mutations()
            emitter = self._required(emitter_id)
            if emitter.state in {FluidEmitterState.COMPLETED, FluidEmitterState.STOPPED}:
                raise RuntimeError("a completed or stopped fluid emitter cannot be re-enabled")
            emitter.enabled = enabled
            if not enabled:
                emitter.flowing = False
                emitter.state = FluidEmitterState.PAUSED
            elif emitter.request.trigger.mode is FluidTriggerMode.MANUAL:
                emitter.flowing = True
                emitter.state = FluidEmitterState.ACTIVE
            else:
                emitter.state = FluidEmitterState.ARMED
            return self._emitter_status(emitter)

    def _status(self, emitter_id: str) -> FluidEmitterStatus:
        with self._lock:
            return self._emitter_status(self._required(emitter_id))

    def _create_reservoir(self, spec: FluidReservoirSpec) -> FluidReservoirStatus:
        with self._lock:
            self._require_live_mutations()
            snapshot = self._usable_snapshot()
            if spec.fluid_id not in self._capacities:
                raise ValueError(f"fluid entity {spec.fluid_id!r} is not present in the scene")
            if spec.reservoir_id in self._reservoirs:
                raise ValueError(f"fluid reservoir {spec.reservoir_id!r} already exists")
            reservoir = _Reservoir(spec, snapshot.generation, spec.initial_volume_ml)
            self._reservoirs[spec.reservoir_id] = reservoir
            return _reservoir_status(reservoir)

    def _reservoir_status(self, reservoir_id: str) -> FluidReservoirStatus:
        with self._lock:
            return _reservoir_status(self._required_reservoir(reservoir_id))

    def _set_reservoir_volume(self, reservoir_id: str, volume_ml: float) -> FluidReservoirStatus:
        with self._lock:
            self._require_live_mutations()
            reservoir = self._required_reservoir(reservoir_id)
            if volume_ml > reservoir.spec.capacity_ml:
                raise ValueError("reservoir volume cannot exceed capacity_ml")
            reservoir.remaining_volume_ml = volume_ml
            return _reservoir_status(reservoir)

    def _emitter_status(self, emitter: _Emitter) -> FluidEmitterStatus:
        reservoir = (
            None
            if emitter.request.reservoir_id is None
            else self._reservoirs.get(emitter.request.reservoir_id)
        )
        return FluidEmitterStatus(
            emitter_id=emitter.request.emitter_id or "",
            fluid_id=emitter.request.fluid_id,
            state=emitter.state,
            generation=emitter.generation,
            started_tick=emitter.started_tick,
            emitted_particles=emitter.emitted_particles,
            reserved_particles=emitter.reserved_particles,
            emitted_volume_ml=emitter.emitted_particles * emitter.particle_volume_ml,
            flowing=emitter.flowing,
            reservoir_id=emitter.request.reservoir_id,
            reservoir_remaining_ml=(None if reservoir is None else reservoir.remaining_volume_ml),
            stop_reason=emitter.stop_reason,
        )

    def _required(self, emitter_id: str) -> _Emitter:
        emitter = self._emitters.get(emitter_id)
        if emitter is None:
            raise KeyError(f"unknown fluid emitter {emitter_id!r}")
        return emitter

    def _required_reservoir(self, reservoir_id: str) -> _Reservoir:
        reservoir = self._reservoirs.get(reservoir_id)
        if reservoir is None:
            raise KeyError(f"unknown fluid reservoir {reservoir_id!r}")
        return reservoir

    def _usable_snapshot(self) -> RuntimeSnapshot:
        snapshot = self._snapshot_provider() if self._snapshot_provider is not None else self._snapshot
        if self._closed or not self._prepared or type(snapshot) is not RuntimeSnapshot:
            raise RuntimeError("fluid emitter service is unavailable")
        snapshot = cast(RuntimeSnapshot, snapshot)
        if snapshot.state not in {RuntimeState.READY, RuntimeState.RUNNING, RuntimeState.PAUSED}:
            raise RuntimeError(f"fluid emitter service is unavailable while Runtime is {snapshot.state.value}")
        return snapshot

    def _require_live_mutations(self) -> None:
        if self._replay_schedule is not None:
            raise RuntimeError("fluid emitter mutations are unavailable after replay is loaded")

    def _load_replay(self, schedule: tuple[FluidAuditEnvelope, ...]) -> None:
        with self._lock:
            if not self._replay_enabled:
                raise RuntimeError("fluid replay service is unavailable")
            snapshot = self._usable_snapshot()
            if snapshot.state is not RuntimeState.READY or snapshot.tick != 0:
                raise RuntimeError("fluid replay schedule must be loaded while Runtime is READY at tick 0")
            if self._replay_schedule is not None:
                if schedule == self._replay_schedule:
                    return
                raise RuntimeError("fluid replay schedule is immutable once loaded")
            by_tick = _validated_replay_schedule(schedule, self._capacities)
            self._emitters.clear()
            self._replay_schedule = schedule
            self._replay_by_tick = MappingProxyType(by_tick)
            self._replay_generation = snapshot.generation

    def _emit_replay_batch(self, context: AuthorityTickStart, envelope: FluidAuditEnvelope) -> None:
        payload = envelope.payload
        request = FluidEmitterRequest(
            emitter_id=payload.emitter_id,
            fluid_id=payload.fluid_id,
            position_m=payload.outlet_position_m,
            direction=payload.outlet_direction,
            rate_particles_s=payload.rate_particles_s,
            particle_count=1,
            speed_m_s=payload.speed_m_s,
            spread_radius_m=payload.spread_radius_m,
            spray_half_angle_rad=payload.spray_half_angle_rad,
            seed=payload.seed,
        )
        emitter = _Emitter(
            request=request,
            generation=context.runtime.generation,
            started_tick=0,
            first_particle=payload.first_particle_index - payload.sequence_offset,
            reserved_particles=payload.sequence_offset + payload.particle_count,
            rate_particles_s=payload.rate_particles_s,
            particle_volume_ml=0.0,
            completion_reason="replay_batch",
            emitted_particles=payload.sequence_offset,
        )
        outlet = _OutletState(
            payload.outlet_position_m,
            payload.outlet_direction,
            payload.inherited_velocity_m_s,
        )
        positions, velocities = _batch_values(
            emitter,
            payload.particle_count,
            outlet,
            payload.gravity_m_s2,
            payload.minimum_separation_m,
        )
        indices = tuple(range(payload.first_particle_index, payload.first_particle_index + payload.particle_count))
        self._adapter._emit_particle_fluid(payload.fluid_id, indices, positions, velocities)
        audit_hub = self._audit_hub
        if audit_hub is not None and audit_hub.has_subscribers:
            audit_hub.publish(
                generation=context.runtime.generation,
                sim_tick=context.next_tick,
                sim_time_s=context.runtime.sim_time_seconds + context.nominal_dt_seconds,
                payload=payload,
            )


def _reservoir_status(reservoir: _Reservoir) -> FluidReservoirStatus:
    return FluidReservoirStatus(
        reservoir_id=reservoir.spec.reservoir_id,
        fluid_id=reservoir.spec.fluid_id,
        generation=reservoir.generation,
        capacity_ml=reservoir.spec.capacity_ml,
        initial_volume_ml=reservoir.spec.initial_volume_ml,
        remaining_volume_ml=reservoir.remaining_volume_ml,
    )


def _validated_replay_schedule(
    schedule: tuple[FluidAuditEnvelope, ...],
    capacities: dict[str, int],
) -> dict[int, tuple[FluidAuditEnvelope, ...]]:
    generations = {envelope.generation for envelope in schedule}
    if len(generations) > 1:
        raise ValueError("fluid replay schedule must contain exactly one source generation")
    previous_record_sequence = 0
    previous_tick = 0
    emitter_state: dict[str, tuple[str, int, int, tuple[object, ...]]] = {}
    intervals: list[tuple[str, int, int, str]] = []
    by_tick_lists: dict[int, list[FluidAuditEnvelope]] = {}
    for expected_sequence, envelope in enumerate(schedule, start=1):
        if envelope.sequence != expected_sequence:
            raise ValueError("fluid replay source sequence must be contiguous and start at one")
        record_sequence = envelope.record_sequence
        if record_sequence is None or record_sequence <= previous_record_sequence:
            raise ValueError("fluid replay record_sequence values must be present and strictly increasing")
        if envelope.sim_tick < previous_tick:
            raise ValueError("fluid replay schedule ticks must not move backwards")
        previous_record_sequence = record_sequence
        previous_tick = envelope.sim_tick
        payload = envelope.payload
        capacity = capacities.get(payload.fluid_id)
        if capacity is None:
            raise ValueError(f"fluid replay target {payload.fluid_id!r} is absent from the current scene")
        end = payload.first_particle_index + payload.particle_count
        if end > capacity:
            raise ValueError(f"fluid replay batch for {payload.fluid_id!r} exceeds the current particle capacity")
        fixed_parameters: tuple[object, ...] = (
            payload.rate_particles_s,
            payload.speed_m_s,
            payload.spread_radius_m,
            payload.spray_half_angle_rad,
            payload.seed,
            payload.gravity_m_s2,
            payload.minimum_separation_m,
        )
        state = emitter_state.get(payload.emitter_id)
        base = payload.first_particle_index - payload.sequence_offset
        if base < 0:
            raise ValueError("fluid replay emitter-local sequence offset exceeds its target particle index")
        if state is None:
            if payload.sequence_offset != 0:
                raise ValueError("fluid replay emitter schedule must begin at sequence_offset zero")
            emitter_state[payload.emitter_id] = (
                payload.fluid_id,
                end,
                payload.particle_count,
                fixed_parameters,
            )
        else:
            fluid_id, expected_first, expected_offset, expected_parameters = state
            if (
                payload.fluid_id != fluid_id
                or payload.first_particle_index != expected_first
                or payload.sequence_offset != expected_offset
                or fixed_parameters != expected_parameters
            ):
                raise ValueError("fluid replay emitter batches are not one coherent contiguous schedule")
            emitter_state[payload.emitter_id] = (
                fluid_id,
                end,
                expected_offset + payload.particle_count,
                expected_parameters,
            )
        intervals.append((payload.fluid_id, payload.first_particle_index, end, payload.emitter_id))
        by_tick_lists.setdefault(envelope.sim_tick, []).append(envelope)

    for previous, current in zip(
        sorted(intervals, key=lambda item: (item[0], item[1], item[2])),
        sorted(intervals, key=lambda item: (item[0], item[1], item[2]))[1:],
        strict=False,
    ):
        if previous[0] == current[0] and current[1] < previous[2]:
            raise ValueError("fluid replay target particle ranges overlap")
    return {tick: tuple(envelopes) for tick, envelopes in by_tick_lists.items()}


def _complete(emitter: _Emitter, reason: str) -> None:
    emitter.state = FluidEmitterState.COMPLETED
    emitter.flowing = False
    emitter.stop_reason = reason


def _update_flow_state(
    emitter: _Emitter,
    direction: tuple[float, float, float],
    gravity_direction: tuple[float, float, float],
    *,
    initial: bool = False,
) -> None:
    if not emitter.enabled:
        emitter.flowing = False
        emitter.state = FluidEmitterState.PAUSED
        return
    trigger = emitter.request.trigger
    if trigger.mode is FluidTriggerMode.MANUAL:
        emitter.flowing = True
        emitter.state = FluidEmitterState.ACTIVE
        return
    cosine = max(-1.0, min(1.0, sum(a * b for a, b in zip(direction, gravity_direction, strict=True))))
    angle = math.acos(cosine)
    if emitter.flowing:
        emitter.flowing = angle < trigger.stop_angle_rad
    else:
        emitter.flowing = angle <= trigger.start_angle_rad
    emitter.state = FluidEmitterState.ACTIVE if emitter.flowing else FluidEmitterState.ARMED
    if initial and emitter.request.attachment is not None and emitter.request.attachment.parent is not None:
        # The actual parent orientation is only available on the first tick.
        emitter.flowing = False
        emitter.state = FluidEmitterState.ARMED


def _outlet_state(
    request: FluidEmitterRequest,
    parent_states: object,
) -> _OutletState:
    if request.attachment is None:
        return _OutletState(request.position_m, request.direction, _ZERO3)
    attachment = request.attachment
    if attachment.parent is None:
        parent_position, parent_orientation, linear, angular = _ZERO3, _IDENTITY_XYZW, _ZERO3, _ZERO3
    else:
        try:
            value = parent_states[(attachment.parent, attachment.link_name)]  # type: ignore[index]
            parent_position, parent_orientation, linear, angular = value
        except (KeyError, TypeError, ValueError):
            raise RuntimeInvariantError(
                f"fluid attachment parent {attachment.parent!r}"
                f" link {attachment.link_name!r} is unavailable in the committed scene state"
            ) from None
    offset_world = _rotate(parent_orientation, attachment.position_m)
    position = tuple(parent_position[axis] + offset_world[axis] for axis in range(3))
    outlet_orientation = _quaternion_multiply(parent_orientation, attachment.orientation_xyzw)
    direction = _rotate(outlet_orientation, attachment.direction_local)
    inherited = (
        tuple(linear[axis] + _cross(angular, offset_world)[axis] for axis in range(3))
        if attachment.inherit_velocity
        else _ZERO3
    )
    return _OutletState(position, direction, inherited)  # type: ignore[arg-type]


def _batch_values(
    emitter: _Emitter,
    count: int,
    outlet: _OutletState,
    gravity_m_s2: tuple[float, float, float],
    minimum_separation_m: float,
) -> tuple[tuple[tuple[float, float, float], ...], tuple[tuple[float, float, float], ...]]:
    request = emitter.request
    start = emitter.emitted_particles
    positions: list[tuple[float, float, float]] = []
    velocities: list[tuple[float, float, float]] = []
    minimum_separation_squared = minimum_separation_m * minimum_separation_m
    basis_u, basis_v = _orthogonal_basis(outlet.direction)
    for offset in range(count):
        sequence = start + offset
        age_s = (offset + _unit_noise(sequence, request.seed, 3)) / emitter.rate_particles_s
        particle_direction = _cone_direction(
            outlet.direction,
            basis_u,
            basis_v,
            request.spray_half_angle_rad,
            sequence,
            request.seed,
        )
        axial = request.speed_m_s * age_s
        axial_center = tuple(
            outlet.position_m[axis]
            + outlet.inherited_velocity_m_s[axis] * age_s
            + particle_direction[axis] * axial
            + 0.5 * gravity_m_s2[axis] * age_s * age_s
            for axis in range(3)
        )
        selected: tuple[float, float, float] | None = None
        best: tuple[float, float, float] | None = None
        best_clearance = -1.0
        for attempt in range(32):
            radius = request.spread_radius_m * math.sqrt(_unit_noise(sequence, request.seed, 11 + attempt * 2))
            angle = 2.0 * math.pi * _unit_noise(sequence, request.seed, 12 + attempt * 2)
            radial = tuple(
                radius * (basis_u[axis] * math.cos(angle) + basis_v[axis] * math.sin(angle))
                for axis in range(3)
            )
            candidate = tuple(axial_center[axis] + radial[axis] for axis in range(3))
            clearance = min(
                (sum((candidate[axis] - prior[axis]) ** 2 for axis in range(3)) for prior in positions),
                default=math.inf,
            )
            if clearance > best_clearance:
                best = candidate  # type: ignore[assignment]
                best_clearance = clearance
            if clearance >= minimum_separation_squared:
                selected = candidate  # type: ignore[assignment]
                break
        positions.append(selected if selected is not None else best or axial_center)  # type: ignore[arg-type]
        velocities.append(
            tuple(
                outlet.inherited_velocity_m_s[axis]
                + particle_direction[axis] * request.speed_m_s
                + gravity_m_s2[axis] * age_s
                for axis in range(3)
            )
        )
    return tuple(positions), tuple(velocities)


def _cone_direction(
    axis: tuple[float, float, float],
    basis_u: tuple[float, float, float],
    basis_v: tuple[float, float, float],
    half_angle_rad: float,
    sequence: int,
    seed: int,
) -> tuple[float, float, float]:
    """Return one deterministic direction uniformly distributed over a cone."""

    if half_angle_rad <= 0.0:
        return axis
    cosine_limit = math.cos(half_angle_rad)
    cosine = 1.0 - _unit_noise(sequence, seed, 7) * (1.0 - cosine_limit)
    sine = math.sqrt(max(0.0, 1.0 - cosine * cosine))
    azimuth = 2.0 * math.pi * _unit_noise(sequence, seed, 8)
    direction = tuple(
        axis[index] * cosine
        + basis_u[index] * sine * math.cos(azimuth)
        + basis_v[index] * sine * math.sin(azimuth)
        for index in range(3)
    )
    return direction  # type: ignore[return-value]


def _quaternion_multiply(
    left: tuple[float, float, float, float],
    right: tuple[float, float, float, float],
) -> tuple[float, float, float, float]:
    lx, ly, lz, lw = left
    rx, ry, rz, rw = right
    return (
        lw * rx + lx * rw + ly * rz - lz * ry,
        lw * ry - lx * rz + ly * rw + lz * rx,
        lw * rz + lx * ry - ly * rx + lz * rw,
        lw * rw - lx * rx - ly * ry - lz * rz,
    )


def _rotate(
    quaternion: tuple[float, float, float, float],
    vector: tuple[float, float, float],
) -> tuple[float, float, float]:
    qx, qy, qz, qw = quaternion
    uv = _cross((qx, qy, qz), vector)
    uuv = _cross((qx, qy, qz), uv)
    return tuple(vector[axis] + 2.0 * (qw * uv[axis] + uuv[axis]) for axis in range(3))  # type: ignore[return-value]


def _cross(
    left: tuple[float, float, float],
    right: tuple[float, float, float],
) -> tuple[float, float, float]:
    return (
        left[1] * right[2] - left[2] * right[1],
        left[2] * right[0] - left[0] * right[2],
        left[0] * right[1] - left[1] * right[0],
    )


def _orthogonal_basis(
    direction: tuple[float, float, float],
) -> tuple[tuple[float, float, float], tuple[float, float, float]]:
    reference = (0.0, 0.0, 1.0) if abs(direction[2]) < 0.9 else (1.0, 0.0, 0.0)
    first = _cross(direction, reference)
    norm = math.sqrt(sum(value * value for value in first))
    first = cast(tuple[float, float, float], tuple(value / norm for value in first))
    second = _cross(direction, first)
    return first, second  # type: ignore[return-value]


def _unit_noise(sequence: int, seed: int, salt: int) -> float:
    """Stable SplitMix64 sample in [0, 1), independent of call ordering."""

    value = (sequence ^ seed ^ (salt * 0xD1B54A32D192ED03)) & _MASK_64
    value = (value + 0x9E3779B97F4A7C15) & _MASK_64
    value = ((value ^ (value >> 30)) * 0xBF58476D1CE4E5B9) & _MASK_64
    value = ((value ^ (value >> 27)) * 0x94D049BB133111EB) & _MASK_64
    value ^= value >> 31
    return ((value >> 11) & ((1 << 53) - 1)) / float(1 << 53)


__all__: tuple[str, ...] = ()
