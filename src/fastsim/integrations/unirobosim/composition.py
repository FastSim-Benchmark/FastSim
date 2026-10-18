"""Composition root for one FastSim-owned UniRoboSim lifecycle."""

from __future__ import annotations

import copy
import threading
from collections.abc import Mapping
from types import MappingProxyType
from typing import Any, cast

from fastsim.control import (
    CommandSpaceId,
    CommandSpaceRegistry,
    ControlAuditHub,
    ControlAuthorityDriver,
    ControlChunkExecutor,
    ControlChunkExecutorOptions,
    ControllerDescriptor,
    ControllerId,
    ControllerRegistry,
    ControlService,
    PassthroughController,
    ScheduleRatePolicy,
    TerminalPolicy,
)
from fastsim.plan import ExecutionPlan
from fastsim.plan._recording_capture import recording_capture_owner
from fastsim.runtime import (
    AuthorityGenerationEnding,
    AuthorityGenerationStarted,
    AuthorityParticipantClose,
    AuthorityParticipantSpec,
    AuthorityPostCommitDirective,
    AuthorityPrepareContext,
    AuthorityTickCommit,
    AuthorityTickStart,
    FluidAuditHub,
    MediaHub,
    RecordingCaptureContext,
    RecordingSource,
    RenderStateHub,
    RuntimeKernel,
    RuntimeOptions,
    RuntimeService,
    SimulationQueryService,
)

from ._checkpoint import _CheckpointRoot
from ._fluid_emitter import _configured_fluid_declarations, _FluidEmitterRoot
from ._render_state import _RenderStateRoot
from ._scene_command import _SceneCommandRoot
from ._simulation_query import _SimulationQueryRoot
from ._visualization import _VisualizationRoot
from .adapter import _UniRoboSimAdapter
from .discovery import ProviderEntryPointSource
from .projection import UniRoboSimProjection, observation_providers, project_execution_plan
from .services import PlanControlCapabilities, PlanWorldDependencies


class _EncodedMediaParticipant:
    """Publish adapter-owned compressed frames after the matching committed tick."""

    def __init__(
        self,
        adapter: _UniRoboSimAdapter,
        hub: MediaHub,
        *,
        publish_generation_start: bool = True,
    ) -> None:
        if type(publish_generation_start) is not bool:
            raise TypeError("publish_generation_start must be boolean")
        self._adapter = adapter
        self._hub = hub
        self._publish_generation_start = publish_generation_start

    def participant_spec(self) -> AuthorityParticipantSpec:
        return AuthorityParticipantSpec("fastsim.media", 110, self)

    def prepare(self, context: AuthorityPrepareContext) -> None:
        del context

    def generation_started(self, context: AuthorityGenerationStarted) -> None:
        self._hub.begin_generation(context.runtime.generation)
        if self._publish_generation_start:
            self._publish(context.runtime.generation, context.runtime.tick, context.runtime.sim_time_seconds)

    def before_physics(self, context: AuthorityTickStart) -> None:
        del context

    def after_commit(self, context: AuthorityTickCommit) -> AuthorityPostCommitDirective | None:
        self._publish(context.runtime.generation, context.runtime.tick, context.runtime.sim_time_seconds)
        return None

    def generation_ending(self, context: AuthorityGenerationEnding) -> None:
        del context

    def close(self, context: AuthorityParticipantClose) -> None:
        del context
        self._hub.close()

    def _publish(self, generation: int, tick: int, sim_time_s: float) -> None:
        payloads = self._adapter._capture_encoded_media(tick=tick)
        if payloads:
            self._hub.publish(
                generation=generation,
                sim_tick=tick,
                sim_time_s=sim_time_s,
                payloads=payloads,
            )


class UniRoboSimRuntimeBundle:
    """Public Runtime and Control services for one composed simulation Run."""

    __slots__ = (
        "__adapter",
        "__checkpoint_root",
        "__close_lock",
        "__executor",
        "__fluid_emitter_root",
        "__kernel",
        "__media",
        "__planning_raw",
        "__projection_evidence",
        "__recording_capture",
        "__render_state_root",
        "__scene_command_root",
        "__simulation_root",
        "__visualization_root",
        "checkpoint",
        "control",
        "fluid_audit",
        "fluid_emitters",
        "fluid_replay",
        "media",
        "render_state_apply",
        "render_state_capture",
        "runtime",
        "scene_command",
        "simulation",
        "visualization",
    )

    def __init__(
        self,
        *,
        runtime: RuntimeKernel,
        control: ControlService,
        projection: UniRoboSimProjection,
        adapter: _UniRoboSimAdapter,
        executor: ControlChunkExecutor,
        checkpoint_root: _CheckpointRoot,
        fluid_emitter_root: _FluidEmitterRoot,
        planning_raw: object | None,
        scene_command_root: _SceneCommandRoot,
        simulation_root: _SimulationQueryRoot,
        visualization_root: _VisualizationRoot,
        recording_capture: RecordingCaptureContext | None,
        render_state_root: _RenderStateRoot | None,
        media: MediaHub | None = None,
    ) -> None:
        self.__kernel = runtime
        self.runtime = RuntimeService(runtime)
        self.control = control
        self.__adapter = adapter
        self.__executor = executor
        self.__checkpoint_root = checkpoint_root
        self.__fluid_emitter_root = fluid_emitter_root
        self.__planning_raw = planning_raw
        self.__scene_command_root = scene_command_root
        self.__simulation_root = simulation_root
        self.__visualization_root = visualization_root
        self.__recording_capture = recording_capture
        self.__render_state_root = render_state_root
        self.__media = media
        self.simulation: SimulationQueryService = simulation_root.service
        self.checkpoint = checkpoint_root.service
        self.scene_command = scene_command_root.service
        self.visualization = visualization_root.service
        self.fluid_emitters = fluid_emitter_root.service if projection.fluids else None
        self.fluid_audit = fluid_emitter_root.audit_service if projection.fluids else None
        self.fluid_replay = fluid_emitter_root.replay_service if projection.fluids else None
        self.media = media
        self.render_state_capture = None if render_state_root is None else render_state_root.capture_service
        self.render_state_apply = None if render_state_root is None else render_state_root.apply_service
        self.__projection_evidence = _portable_projection_evidence(projection)
        self.__close_lock = threading.Lock()

    @property
    def planning_raw(self) -> object | None:
        """Return the private detached Uni planning root for CompositionRoot."""

        return self.__planning_raw

    @property
    def recording_capture(self) -> RecordingCaptureContext | None:
        """Return the exact optional capture identity supplied by composition."""

        return self.__recording_capture

    def _stage_startup_checkpoint(self, handle: object) -> None:
        """Internal application-composition hook used before Runtime prepare."""

        self.__checkpoint_root._stage_startup(cast(Any, handle))

    def _complete_startup_checkpoint(self) -> object:
        """Publish the startup restore marker after restored tick zero commits."""

        return self.__checkpoint_root._complete_startup()

    @property
    def fluid_audit_sequence(self) -> int:
        """Return the last accepted compact emission source sequence."""

        service = self.fluid_audit
        return 0 if service is None else service.last_sequence

    @property
    def fluid_audit_subscriber_count(self) -> int:
        service = self.fluid_audit
        return 0 if service is None else service.subscriber_count

    @property
    def render_state_capture_sequence(self) -> int:
        service = self.render_state_capture
        return 0 if service is None else service.last_sequence

    @property
    def render_state_capture_subscriber_count(self) -> int:
        service = self.render_state_capture
        return 0 if service is None else service.subscriber_count

    @property
    def diagnostics(self) -> Mapping[str, object]:
        """Return a portable snapshot without exposing lifecycle-owned objects."""

        return MappingProxyType(
            {
                "run_id": self.runtime.snapshot.run_id,
                "runtime_state": self.runtime.state.value,
                "projection": copy.deepcopy(self.__projection_evidence),
                "adapter": dict(self.__adapter.diagnostics),
                "control_closed": self.__executor.closed,
                "control_events": tuple(
                    {
                        "sequence": event.sequence,
                        "kind": event.kind.value,
                        "generation": event.generation,
                        "sim_tick": event.sim_tick,
                        "sim_time_s": event.sim_time_s,
                        "session_id": event.session_id,
                        "chunk_id": event.chunk_id,
                        "details": dict(event.details),
                    }
                    for event in self.__executor.events
                ),
            }
        )

    def close(self, timeout: float | None = None) -> None:
        """Attempt Runtime cleanup before stopping the control coordinator."""

        with self.__close_lock:
            failures: list[BaseException] = []
            scene_command_root = getattr(self, "_UniRoboSimRuntimeBundle__scene_command_root", None)
            if scene_command_root is not None:
                scene_command_root._close()
            visualization_root = getattr(self, "_UniRoboSimRuntimeBundle__visualization_root", None)
            if visualization_root is not None:
                visualization_root._close()
            render_state_root = getattr(self, "_UniRoboSimRuntimeBundle__render_state_root", None)
            if render_state_root is not None:
                render_state_root._close()
            checkpoint_root = getattr(self, "_UniRoboSimRuntimeBundle__checkpoint_root", None)
            if checkpoint_root is not None:
                checkpoint_root._close()
            try:
                self.runtime.close(timeout=timeout)
            except BaseException as error:
                failures.append(error)
            simulation_root = getattr(self, "_UniRoboSimRuntimeBundle__simulation_root", None)
            if simulation_root is not None:
                simulation_root._close()
            try:
                self.control.close(timeout=timeout)
            except BaseException as error:
                failures.append(error)
            if failures:
                first = failures[0]
                for extra in failures[1:]:
                    try:
                        first.add_note(f"additional close failure: {_safe_exception_summary(extra)}")
                    except BaseException:
                        continue
                raise first

    def __enter__(self) -> UniRoboSimRuntimeBundle:
        return self

    def __exit__(self, *_: object) -> None:
        self.close()


def compose_unirobosim_runtime(
    plan: ExecutionPlan,
    *,
    run_id: str,
    seed: int | None = None,
    runtime_options: RuntimeOptions | None = None,
    executor_options: ControlChunkExecutorOptions | None = None,
    provider_entry_point_source: ProviderEntryPointSource | None = None,
    application_planning_reads: bool = False,
    recording_capture: RecordingCaptureContext | None = None,
) -> UniRoboSimRuntimeBundle:
    """Compose public FastSim services without opening a native simulator.

    ``provider_entry_point_source`` is an optional startup-only discovery seam
    for embedding applications and acceptance harnesses.  It is called during
    :meth:`RuntimeService.prepare`, exactly where installed backend discovery
    normally occurs.  ``None`` preserves normal discovery through the
    ``unirobosim.backends`` package entry-point group.

    Each injected item may be an :class:`importlib.metadata.EntryPoint` or a
    structurally equivalent :class:`ProviderEntryPoint`. It must have the exact
    group ``unirobosim.backends`` and still match the alias, distribution,
    value and version pinned in ``plan``. Enumeration, metadata, provenance,
    load and factory failures therefore fail before ``Provider.open``. The
    source is never consulted by reset, control submission or simulation ticks.
    """

    if provider_entry_point_source is not None and not callable(provider_entry_point_source):
        raise TypeError("provider_entry_point_source must be callable or None")
    if type(application_planning_reads) is not bool:
        raise TypeError("application_planning_reads must be boolean")
    if recording_capture is not None and type(recording_capture) is not RecordingCaptureContext:
        raise TypeError("recording_capture must be an exact RecordingCaptureContext or None")
    if recording_capture is not None and recording_capture.run_id != run_id:
        raise ValueError("recording_capture and runtime must share run_id")
    capture_owner = recording_capture_owner(plan)
    if capture_owner is None and recording_capture is not None:
        raise ValueError("recording_capture requires one explicit ExecutionPlan capture owner")
    if capture_owner is not None and recording_capture is None:
        raise ValueError("ExecutionPlan capture owner requires a composition-owned recording_capture")
    if (
        capture_owner is not None
        and recording_capture is not None
        and recording_capture.selected_sources != frozenset(RecordingSource(source) for source in capture_owner.sources)
    ):
        raise ValueError("recording_capture selected_sources do not match the locked capture owner")

    return _compose_unirobosim_runtime(
        plan,
        run_id=run_id,
        seed=seed,
        runtime_options=runtime_options,
        executor_options=executor_options,
        entry_points=provider_entry_point_source,
        application_planning_reads=application_planning_reads,
        recording_capture=recording_capture,
    )


def _compose_unirobosim_runtime(
    plan: ExecutionPlan,
    *,
    run_id: str,
    seed: int | None,
    runtime_options: RuntimeOptions | None,
    executor_options: ControlChunkExecutorOptions | None,
    entry_points: ProviderEntryPointSource | None,
    application_planning_reads: bool = False,
    recording_capture: RecordingCaptureContext | None = None,
) -> UniRoboSimRuntimeBundle:
    projection = project_execution_plan(
        plan,
        base_seed=seed,
        planning_read_demand=(True if application_planning_reads else None),
    )
    expected_rate_policy = ScheduleRatePolicy(projection.rate_policy)
    if executor_options is None:
        executor_options = ControlChunkExecutorOptions(rate_policy=expected_rate_policy)
    elif executor_options.rate_policy is not expected_rate_policy:
        raise ValueError("executor_options.rate_policy must equal ExecutionPlan.runtime.rate_policy")

    adapter = _UniRoboSimAdapter(projection, entry_points=entry_points)
    simulation_root = _SimulationQueryRoot(run_id=run_id, projection=projection)
    capabilities = PlanControlCapabilities(projection)
    dependencies = PlanWorldDependencies(projection, generation=lambda: adapter.generation)
    control_audit_allocator = (
        None if recording_capture is None else recording_capture.allocator_for(RecordingSource.CONTROL_AUDIT)
    )
    audit_hub = (
        ControlAuditHub(record_sequence_allocator=control_audit_allocator)
        if _plan_requests_control_audit(plan)
        else None
    )
    executor = ControlChunkExecutor(
        run_id,
        controller_registry=_controller_registry(),
        dependency_provider=dependencies,
        plan_digest=projection.plan_digest,
        capability_provider=capabilities,
        options=executor_options,
        audit_hub=audit_hub,
    )
    driver = ControlAuthorityDriver(executor, adapter)
    configured_reservoirs, configured_emitters = _configured_fluid_declarations(plan)
    fluid_audit_hub = (
        FluidAuditHub(
            run_id,
            record_sequence_allocator=(
                None
                if recording_capture is None
                else recording_capture.allocator_for(RecordingSource.FLUID_AUDIT)
            ),
        )
        if projection.fluids and _plan_requests_service(plan, "fluid.audit")
        else None
    )
    fluid_emitter_root = _FluidEmitterRoot(
        projection,
        adapter,
        run_id,
        configured_reservoirs=configured_reservoirs,
        configured_emitters=configured_emitters,
        audit_hub=fluid_audit_hub,
        replay_enabled=bool(projection.fluids) and _plan_requests_service(plan, "fluid.replay"),
    )
    planning_raw: object | None = None
    participants = [driver.participant_spec()]
    if projection.fluids:
        participants.insert(0, fluid_emitter_root.participant_spec())
    if projection.planning_services_demanded:
        from ._planning_raw import _RawPlanningBridge, _RawPlanningRoot

        planning_raw = _RawPlanningRoot(run_id=run_id, plan_digest=projection.plan_digest)
        planning_bridge = _RawPlanningBridge(
            adapter._planning_capture,
            adapter._planning_delta,
            adapter._planning_revoke_resources,
            planning_raw,
            provider_id=projection.backend.provider_id,
            world_id=projection.world_spec.world_id,
        )
        participants.append(planning_bridge.participant_spec())
    capture_render_state = _plan_requests_service(plan, "render.state.capture")
    apply_render_state = _plan_requests_service(plan, "render.state.apply")
    media = None
    if projection.media_demand:
        media = MediaHub(
            run_id,
            projection.media_demand,
            record_sequence_allocator=(
                None if recording_capture is None else recording_capture.allocator_for(RecordingSource.MEDIA)
            ),
        )
        participants.append(
            _EncodedMediaParticipant(
                adapter,
                media,
                publish_generation_start=not apply_render_state,
            ).participant_spec()
        )
    render_state_root: _RenderStateRoot | None = None
    if capture_render_state or apply_render_state:
        render_state_hub = (
            RenderStateHub(
                run_id,
                physics_hz=projection.physics_hz,
                record_sequence_allocator=(
                    None
                    if recording_capture is None
                    or not recording_capture.is_selected(RecordingSource.RENDER_STATE)
                    else recording_capture.allocator_for(RecordingSource.RENDER_STATE)
                ),
            )
            if capture_render_state
            else None
        )
        render_state_root = _RenderStateRoot(
            run_id=run_id,
            adapter=adapter,
            capture_hub=render_state_hub,
            apply_enabled=apply_render_state,
        )
        if capture_render_state:
            participants.append(render_state_root.participant_spec())
    scene_command_root = _SceneCommandRoot(
        run_id=run_id,
        mark_scene_mutated=(None if planning_raw is None else cast(Any, planning_raw)._mark_scene_mutated),
    )
    visualization_root = _VisualizationRoot(
        run_id,
        native_overlay_available=projection.launch_profile != "headless-physics",
    )
    checkpoint_root = _CheckpointRoot(
        run_id=run_id,
        plan_digest=projection.plan_digest,
        adapter=adapter,
        executor=executor,
        mark_planning_dirty=(None if planning_raw is None else cast(Any, planning_raw)._mark_scene_mutated),
    )
    recording_observation_demand = (
        _recording_observation_demand(plan)
        if recording_capture is not None and recording_capture.is_selected(RecordingSource.OBSERVATION)
        else ()
    )
    observation_allocator = (
        None if recording_capture is None else recording_capture.allocator_for(RecordingSource.OBSERVATION)
    )
    # Pure numeric recording is snapshot-atomic: one globally ordered Record
    # item per simulation tick, regardless of how many numeric channels the
    # scene exposes. Camera recording keeps per-channel ordering because RGB
    # and calibration values target independent FSR streams.
    channel_capture = _recording_requires_channel_capture(projection, recording_observation_demand)
    runtime = RuntimeKernel(
        plan,
        adapter,
        run_id=run_id,
        seed=seed,
        options=runtime_options,
        authority_participants=tuple(participants),
        record_sequence_allocator=(
            None if recording_capture is None else recording_capture.allocator_for(RecordingSource.LIFECYCLE)
        ),
        observation_record_sequence_allocator=(None if channel_capture else observation_allocator),
        observation_channel_record_sequence_allocator=(observation_allocator if channel_capture else None),
        observation_channel_capture_keys=recording_observation_demand,
        observation_once_channels=projection.observation_once_channels,
        start_paused=apply_render_state,
    )
    if projection.fluids:
        fluid_emitter_root.bind_snapshot_provider(lambda: runtime.snapshot)
    if planning_raw is not None:
        cast(Any, planning_raw)._bind_authority_reads(runtime.submit_authority_read, lambda: runtime.snapshot)
    simulation_root._bind_authority_reads(runtime.submit_authority_read, lambda: runtime.snapshot)
    scene_command_root._bind_authority(runtime.submit_authority, lambda: runtime.snapshot)
    visualization_root._bind_authority(runtime.submit_authority, lambda: runtime.snapshot)
    checkpoint_root._bind_authority(
        runtime.submit_authority,
        lambda: runtime.snapshot,
        RuntimeService(runtime)._publish_application_event,
    )
    if render_state_root is not None:
        render_state_root._bind_authority(runtime.submit_render_frame, lambda: runtime.snapshot, runtime.submit_authority_read)
    executor.bind_audit_clock_provider(lambda: runtime.publication_clock)
    executor.bind_authority_submitter(runtime.submit_authority)
    for provider in observation_providers(projection):
        runtime.observations.register(provider)
    return UniRoboSimRuntimeBundle(
        runtime=runtime,
        control=ControlService(executor),
        projection=projection,
        adapter=adapter,
        executor=executor,
        checkpoint_root=checkpoint_root,
        fluid_emitter_root=fluid_emitter_root,
        planning_raw=planning_raw,
        scene_command_root=scene_command_root,
        simulation_root=simulation_root,
        visualization_root=visualization_root,
        recording_capture=recording_capture,
        render_state_root=render_state_root,
        media=media,
    )


def _recording_observation_demand(plan: ExecutionPlan) -> tuple[str, ...]:
    """Return only the explicit capture owner's authorized channel demand."""

    owner = recording_capture_owner(plan)
    if owner is None or RecordingSource.OBSERVATION.value not in owner.sources:
        return ()
    return owner.observation_demand


def _recording_requires_channel_capture(
    projection: UniRoboSimProjection,
    demand: tuple[str, ...],
) -> bool:
    """Use per-channel ordering only for selected scene-camera RGB streams."""

    if not demand:
        return False
    demanded = frozenset(demand)
    return any(f"{camera.entity_id}.camera.rgb" in demanded for camera in projection.cameras)


def _plan_requests_control_audit(plan: ExecutionPlan) -> bool:
    return _plan_requests_service(plan, "control.audit")


def _plan_requests_service(plan: ExecutionPlan, service_key: str) -> bool:
    for instance, record in plan.plugins.items():
        if not isinstance(record, Mapping):
            raise ValueError(f"compiled plugin {instance!r} is not a mapping")
        access = record.get("access")
        if not isinstance(access, Mapping):
            raise ValueError(f"compiled plugin {instance!r} has no immutable access mapping")
        services = access.get("services")
        if not isinstance(services, tuple) or any(type(item) is not str for item in services):
            raise ValueError(f"compiled plugin {instance!r} has malformed service access")
        if service_key in services:
            return True
    return False


def _controller_registry() -> ControllerRegistry:
    spaces = CommandSpaceRegistry.with_builtins()
    controller = PassthroughController(
        ControllerDescriptor(
            controller_id=ControllerId("joint.passthrough@1"),
            command_spaces=frozenset(
                {
                    CommandSpaceId("joint.position@1"),
                    CommandSpaceId("joint.trajectory_point@1"),
                    CommandSpaceId("joint.velocity@1"),
                }
            ),
            terminal_policies=frozenset({TerminalPolicy.HOLD, TerminalPolicy.ZERO}),
            supports_convergence=True,
        )
    )
    registry = ControllerRegistry(spaces, (controller,))
    registry.seal()
    return registry


def _portable_projection_evidence(projection: UniRoboSimProjection) -> dict[str, object]:
    return {
        "plan_digest": projection.plan_digest,
        "plan_content_digest": projection.plan_content_digest,
        "physics_dt_seconds": projection.physics_dt_seconds,
        "control_hz": projection.control_hz,
        "launch_profile": projection.launch_profile,
        "max_command_rate_hz": projection.control_hz,
        "rate_policy": projection.rate_policy,
        "planning_reads_demanded": projection.planning_reads_demanded,
        "backend": {
            "alias": projection.backend.alias,
            "distribution": projection.backend.distribution,
            "entry_point_value": projection.backend.entry_point_value,
            "provider_id": projection.backend.provider_id,
            "provider_version": projection.backend.provider_version,
            "contract_version": projection.backend.contract_version,
            "required_capabilities": projection.backend.required_capabilities,
            "runtime_connection_mode": projection.backend.runtime_connection_mode,
            "native_clients_per_environment": projection.backend.native_clients_per_environment,
        },
        "world_spec": copy.deepcopy(projection.world_spec.to_dict()),
        "articulations": tuple(
            {
                "entity_id": articulation.entity_id,
                "path": articulation.path.value,
                "joints": tuple(articulation.joint_names),
                "groups": tuple(
                    {"name": group_name, "joints": tuple(joints)} for group_name, joints in articulation.groups
                ),
                "component_digest": articulation.component_digest,
                "resource_digest": articulation.asset_sha256,
            }
            for articulation in projection.articulations
        ),
    }


def _safe_exception_summary(error: BaseException, *, limit: int = 1024) -> str:
    try:
        message = str.__str__(str(error))
    except BaseException:
        message = "<unprintable exception>"
    if len(message) > limit:
        message = f"{message[:limit]}…"
    return f"{type(error).__name__}: {message}"


__all__ = (
    "ProviderEntryPointSource",
    "UniRoboSimRuntimeBundle",
    "compose_unirobosim_runtime",
)
