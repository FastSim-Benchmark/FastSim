"""The single private composition root for one FastSim application run."""

from __future__ import annotations

import asyncio
import contextvars
import inspect
import math
import re
import threading
import time
import uuid
from collections import deque
from collections.abc import Callable, Iterable, Mapping
from contextlib import suppress
from dataclasses import dataclass, replace
from enum import StrEnum
from pathlib import Path
from typing import Protocol

from fastsim.api.authority import ApplicationAuthority, normalize_application_authority
from fastsim.api.kinematics import DEFAULT_KINEMATICS_SOLVER_ID
from fastsim.api.output import RUN_OUTPUT_SERVICE_KEY, RunOutputPolicy
from fastsim.api.recording import (
    RUN_LIFECYCLE_SERVICE_KEY,
    RunCompletionOutcome,
    RunTerminalPolicy,
    TerminalSemanticCut,
)
from fastsim.api.services import PublishedPluginEvent
from fastsim.api.snapshots import (
    ApplicationFailureRecord,
    ApplicationSnapshot,
    ApplicationState,
)
from fastsim.control import ControlService
from fastsim.integrations.unirobosim.composition import compose_unirobosim_runtime
from fastsim.plan import ExecutionPlan, content_digest
from fastsim.plan._recording_capture import recording_capture_owner
from fastsim.plugins.discovery import InstalledPluginRegistry
from fastsim.plugins.events import (
    PluginFactoryProvenance,
    PluginHostEvent,
    PluginHostSnapshot,
    PluginHostState,
)
from fastsim.plugins.host import PluginHost, PluginHostOptions, PluginHostRegistration
from fastsim.plugins.spi import PluginBinding, PluginFactory, PluginServices, PluginStopReason
from fastsim.runtime import (
    ObservationSnapshot,
    RecordingCaptureContext,
    RecordingSource,
    RuntimeEvent,
    RuntimeEventKind,
    RuntimeEventSubscription,
    RuntimeFailureRecord,
    RuntimeService,
    RuntimeSnapshot,
    RuntimeState,
    SimulationPerformanceSnapshot,
    SimulationQueryError,
    SimulationQueryErrorCode,
    SimulationQueryService,
    WorldStateSnapshot,
)

from ._planning_services import (
    PlanningReadProvider,
    planning_read_demand,
    validate_planning_read_provider,
)
from .camera_stream import (
    _CameraRgbBroker,
    _CameraRgbBrokerMetrics,
    _CameraRgbRegistration,
)
from .kinematics import ApplicationKinematicsService, KinematicsSolveValues
from .output import RunOutputManager
from .ownership import (
    ApplicationLifecycleError,
    CleanupOrder,
    OwnershipLedger,
)
from .performance import _PerformanceObservationLeases
from .services import ApplicationServiceGrant, ServiceBroker
from .terminal import RunTerminalCoordinator

_SHA256 = re.compile(r"^[0-9a-f]{64}$")
_ROLE_ORDER = {
    "data_consumer": 0,
    "interface": 1,
    "extension": 2,
    "control_producer": 3,
}
_FAILURE_LIMIT = 128
_RUNTIME_MONITOR_CLOSE_TIMEOUT_SECONDS = 5.0


class CompositionStateError(RuntimeError):
    """A private composition lifecycle operation is invalid in this state."""


class CompositionThreadAffinityError(RuntimeError):
    """A private composition operation left its application asyncio loop."""


class _CompositionState(StrEnum):
    PREFLIGHTED = "preflighted"
    PREPARING = "preparing"
    READY = "ready"
    STARTING = "starting"
    RUNNING = "running"
    PAUSING = "pausing"
    PAUSED = "paused"
    RESUMING = "resuming"
    RESETTING = "resetting"
    SINGLE_STEPPING = "single_stepping"
    DEGRADED = "degraded"
    FAILED = "failed"
    STOPPING = "stopping"
    STOPPED = "stopped"
    CLOSING = "closing"
    CLOSED = "closed"


class RuntimeBundle(Protocol):
    """Narrow private boundary supplied by the UniRoboSim integration."""

    runtime: RuntimeService
    control: ControlService
    checkpoint: object
    simulation: object
    scene_command: object
    visualization: object
    fluid_audit: object
    fluid_emitters: object
    fluid_replay: object
    render_state_apply: object
    render_state_capture: object

    @property
    def fluid_audit_sequence(self) -> int: ...

    @property
    def fluid_audit_subscriber_count(self) -> int: ...

    @property
    def render_state_capture_sequence(self) -> int: ...

    @property
    def render_state_capture_subscriber_count(self) -> int: ...

    @property
    def planning_raw(self) -> object | None: ...

    @property
    def recording_capture(self) -> RecordingCaptureContext | None: ...

    @property
    def diagnostics(self) -> Mapping[str, object]: ...

    def _stage_startup_checkpoint(self, handle: object) -> None: ...

    def _complete_startup_checkpoint(self) -> object: ...

    def close(self, timeout: float | None = None) -> None: ...


class RuntimeBundleFactory(Protocol):
    def __call__(
        self,
        plan: ExecutionPlan,
        *,
        run_id: str,
        application_planning_reads: bool = False,
        recording_capture: RecordingCaptureContext | None = None,
    ) -> RuntimeBundle: ...


class _SelectedRegistry(Protocol):
    def load_selected(self, plan: ExecutionPlan) -> None: ...

    def resolve(self, binding: PluginBinding) -> object: ...


class _ServiceBroker(Protocol):
    @property
    def events(self) -> tuple[PublishedPluginEvent, ...]: ...

    @property
    def recording_capture(self) -> RecordingCaptureContext | None: ...

    @property
    def event_sequence(self) -> int: ...

    def grant(self, binding: PluginBinding) -> PluginServices: ...

    def grant_application(self, authority: ApplicationAuthority) -> ApplicationServiceGrant: ...

    async def revoke_application(
        self,
        reason: str = "application terminal cleanup",
        *,
        deadline: float | None = None,
    ) -> None: ...

    async def revoke(self, instance: str, reason: str = "plugin stopped") -> None: ...

    async def revoke_all(
        self,
        reason: str = "plugin host stopped",
        *,
        deadline: float | None = None,
    ) -> None: ...

    async def revoke_terminal_instance(self, instance: str, reason: str, deadline: float) -> None: ...

    async def restrict_interfaces_to_terminal_observer(self, *, deadline: float | None = None) -> None: ...

    async def revoke_role_service(
        self,
        role: str,
        service: str,
        *,
        deadline: float | None = None,
    ) -> None: ...

    def synchronize_planning_generation(
        self,
        generation: int,
        timeout: float | None = None,
    ) -> None: ...

    async def close(
        self,
        reason: str = "service broker closed",
        *,
        deadline: float | None = None,
    ) -> None: ...


class _ServiceBrokerFactory(Protocol):
    def __call__(
        self,
        plan: ExecutionPlan,
        runtime: RuntimeService,
        control: ControlService,
        *,
        planning_reads: PlanningReadProvider | None,
        application_enabled: bool = False,
        application_planning_reads: bool = False,
        output_manager: RunOutputManager | None = None,
        recording_capture: RecordingCaptureContext | None = None,
        terminal_coordinator: RunTerminalCoordinator | None = None,
        application_state: Callable[[], str] | None = None,
        fluid_audit: object | None = None,
        fluid_emitters: object | None = None,
        fluid_replay: object | None = None,
        render_state_apply: object | None = None,
        render_state_capture: object | None = None,
    ) -> _ServiceBroker: ...


@dataclass(frozen=True, slots=True)
class _SelectedPlugin:
    binding: PluginBinding
    factory: PluginFactory
    provenance: PluginFactoryProvenance


class CompositionRoot:
    """Own Runtime, Control, scoped grants and PluginHost on one app loop.

    This class is deliberately absent from public package exports.  Callers use
    :class:`fastsim.api.run.FastSimRun`, while plugins only see scoped services.
    """

    __slots__ = (
        "_application_authority",
        "_application_enabled",
        "_application_grant",
        "_application_planning_reads",
        "_application_thread_id",
        "_broker",
        "_broker_factory",
        "_bundle",
        "_camera_rgb_broker",
        "_completion_task",
        "_failures",
        "_host",
        "_host_factory",
        "_host_options",
        "_internal_state",
        "_kinematics",
        "_ledger",
        "_lifecycle_lock",
        "_loop",
        "_output_manager",
        "_performance_observation",
        "_plan",
        "_public_state",
        "_recording_capture",
        "_run_id",
        "_runtime_event_subscription",
        "_runtime_monitor_stopping",
        "_runtime_monitor_task",
        "_selected",
        "_snapshot_cache",
        "_startup_checkpoint",
        "_stop_reason",
        "_supervisor_tasks",
        "_terminal_complete",
        "_terminal_coordinator",
        "_terminal_deadline_ref",
        "_terminal_failures",
        "_terminal_policy",
        "_terminal_timeout",
        "_terminal_timeout_ref",
    )

    def __init__(
        self,
        *,
        plan: ExecutionPlan,
        run_id: str,
        bundle: RuntimeBundle,
        broker_factory: _ServiceBrokerFactory,
        selected: tuple[_SelectedPlugin, ...],
        ledger: OwnershipLedger,
        host_factory: Callable[..., PluginHost],
        host_options: PluginHostOptions | None,
        terminal_deadline_ref: list[float],
        terminal_timeout_ref: list[float | None],
        application_enabled: bool,
        application_planning_reads: bool,
        application_authority: ApplicationAuthority | None,
        application_kinematics_solver: str,
        application_kinematics_config: Mapping[str, object] | None,
        application_kinematics_entry_points: Callable[[], Iterable[object]] | None,
        output_manager: RunOutputManager | None,
        recording_capture: RecordingCaptureContext | None,
        terminal_policy: RunTerminalPolicy,
        startup_checkpoint: Path | None,
    ) -> None:
        self._loop = asyncio.get_running_loop()
        self._application_thread_id = threading.get_ident()
        self._plan = plan
        self._output_manager = output_manager
        self._recording_capture = recording_capture
        self._terminal_policy = terminal_policy
        self._startup_checkpoint = startup_checkpoint
        self._terminal_coordinator: RunTerminalCoordinator | None = None
        self._completion_task: asyncio.Task[None] | None = None
        self._application_enabled = application_enabled
        self._application_planning_reads = application_planning_reads
        self._application_authority = application_authority
        self._application_grant: ApplicationServiceGrant | None = None
        self._run_id = run_id
        self._runtime_event_subscription: RuntimeEventSubscription | None = None
        self._runtime_monitor_stopping = False
        self._runtime_monitor_task: asyncio.Task[None] | None = None
        self._bundle = bundle
        self._ledger = ledger
        self._performance_observation: _PerformanceObservationLeases | None = None
        self._kinematics = (
            ApplicationKinematicsService(
                plan,
                bundle.runtime,
                run_id=run_id,
                solver_id=application_kinematics_solver,
                solver_config=application_kinematics_config,
                entry_points=application_kinematics_entry_points,
            )
            if application_enabled
            else None
        )
        if self._kinematics is not None:
            self._ledger.register(
                "application_kinematics.close",
                CleanupOrder.APPLICATION_KINEMATICS_CLOSE,
                self._kinematics.close,
                deadline_aware=True,
            )
        self._camera_rgb_broker = (
            _CameraRgbBroker(
                run_id=run_id,
                runtime=bundle.runtime,
                service_port=lambda: bundle.simulation,
            )
            if application_enabled
            else None
        )
        if self._camera_rgb_broker is not None:
            self._ledger.register(
                "camera_rgb_broker.close",
                CleanupOrder.RUNTIME_MONITOR_STOP,
                self._camera_rgb_broker.close,
            )
        self._broker: _ServiceBroker | None = None
        self._broker_factory = broker_factory
        self._selected = selected
        self._host_factory = host_factory
        self._host_options = host_options
        self._host: PluginHost | None = None
        self._internal_state = _CompositionState.PREFLIGHTED
        self._public_state = ApplicationState.NEW
        self._failures: deque[ApplicationFailureRecord] = deque(maxlen=_FAILURE_LIMIT)
        self._stop_reason = PluginStopReason.RUNTIME_STOPPED
        self._terminal_timeout: float | None = None
        self._terminal_deadline_ref = terminal_deadline_ref
        self._terminal_timeout_ref = terminal_timeout_ref
        self._terminal_failures: tuple[ApplicationFailureRecord, ...] = ()
        self._terminal_complete = False
        self._lifecycle_lock = asyncio.Lock()
        self._supervisor_tasks: set[asyncio.Task[None]] = set()
        self._snapshot_cache = self._build_snapshot()

    @classmethod
    async def open_plan(
        cls,
        plan: ExecutionPlan,
        *,
        run_id: str | None = None,
        runtime_bundle_factory: RuntimeBundleFactory = compose_unirobosim_runtime,
        registry_factory: Callable[[], _SelectedRegistry] = InstalledPluginRegistry,
        broker_factory: _ServiceBrokerFactory = ServiceBroker,
        host_factory: Callable[..., PluginHost] = PluginHost,
        host_options: PluginHostOptions | None = None,
        application_enabled: bool = False,
        application_planning_reads: bool = False,
        application_authority: ApplicationAuthority | str | None = None,
        application_kinematics_solver: str = DEFAULT_KINEMATICS_SOLVER_ID,
        application_kinematics_config: Mapping[str, object] | None = None,
        application_kinematics_entry_points: Callable[[], Iterable[object]] | None = None,
        output_policy: RunOutputPolicy | None = None,
        terminal_policy: RunTerminalPolicy | None = None,
        startup_checkpoint: Path | None = None,
    ) -> CompositionRoot:
        """Preflight one immutable Plan without opening a native simulator."""

        _validate_plan(plan)
        canonical_run_id = _run_id(uuid.uuid4().hex if run_id is None else run_id)
        if not callable(runtime_bundle_factory):
            raise TypeError("runtime bundle factory must be callable")
        if not callable(registry_factory) or not callable(broker_factory) or not callable(host_factory):
            raise TypeError("composition factories must be callable")
        if host_options is not None and type(host_options) is not PluginHostOptions:
            raise TypeError("host_options must be PluginHostOptions or None")
        if type(application_enabled) is not bool:
            raise TypeError("application_enabled must be boolean")
        if type(application_planning_reads) is not bool:
            raise TypeError("application_planning_reads must be boolean")
        if application_planning_reads and not application_enabled:
            raise ValueError("application_planning_reads requires application_enabled=True")
        if application_enabled:
            canonical_application_authority = normalize_application_authority(
                ApplicationAuthority.EXCLUSIVE if application_authority is None else application_authority
            )
        else:
            if application_authority is not None:
                raise ValueError("application_authority requires application_enabled=True")
            canonical_application_authority = None
        if output_policy is not None and type(output_policy) is not RunOutputPolicy:
            raise TypeError("output_policy must be an exact RunOutputPolicy or None")
        if terminal_policy is not None and type(terminal_policy) is not RunTerminalPolicy:
            raise TypeError("terminal_policy must be an exact RunTerminalPolicy or None")
        if startup_checkpoint is not None:
            if not isinstance(startup_checkpoint, Path) or startup_checkpoint.suffix.casefold() != ".fsc":
                raise TypeError("startup_checkpoint must be a .fsc Path or None")
            startup_checkpoint = startup_checkpoint.expanduser().resolve()
        selected_terminal_policy = RunTerminalPolicy() if terminal_policy is None else terminal_policy
        output_demanded = _plan_requests_output(plan)
        selected_recording_sources = _plan_recording_sources(plan)
        if output_demanded and output_policy is None:
            raise ValueError("run.output requires a trusted deployment RunOutputPolicy")

        ledger = OwnershipLedger()
        recording_capture = (
            RecordingCaptureContext(canonical_run_id, selected_recording_sources)
            if selected_recording_sources
            else None
        )
        bundle_error: BaseException | None = None
        try:
            bundle_options: dict[str, object] = {"run_id": canonical_run_id}
            if application_enabled:
                bundle_options["application_planning_reads"] = application_planning_reads
            if recording_capture is not None:
                bundle_options["recording_capture"] = recording_capture
            bundle = runtime_bundle_factory(plan, **bundle_options)
        except BaseException as error:
            bundle_error = error
            bundle = None
        if bundle_error is not None:
            failure = ApplicationFailureRecord.from_exception(
                bundle_error,
                operation="compose.runtime_bundle",
                fatal=True,
            )
            bundle_error = None
            raise ApplicationLifecycleError("open_plan", (failure,)) from None
        assert bundle is not None

        if recording_capture is not None:
            try:
                bundle_capture = bundle.recording_capture
            except BaseException as error:
                failure = ApplicationFailureRecord.from_exception(
                    error,
                    operation="compose.recording_capture_identity",
                    fatal=True,
                )
                with suppress(BaseException):
                    bundle.close(timeout=None)
                raise ApplicationLifecycleError("open_plan", (failure,)) from None
            if bundle_capture is not recording_capture:
                failure = ApplicationFailureRecord(
                    operation="compose.recording_capture_identity",
                    error_type="RecordingCaptureIdentityError",
                    message="runtime bundle did not retain the exact composition-owned recording capture context",
                    fatal=True,
                )
                with suppress(BaseException):
                    bundle.close(timeout=None)
                raise ApplicationLifecycleError("open_plan", (failure,)) from None

        terminal_timeout: list[float | None] = [None]
        terminal_deadline: list[float] = [math.inf]
        try:
            bundle_close = bundle.close
        except BaseException:
            bundle_close = None
        if callable(bundle_close):
            ledger.register(
                "runtime_bundle.close",
                CleanupOrder.RUNTIME_BUNDLE_CLOSE,
                lambda deadline: bundle_close(timeout=_remaining_cleanup_timeout(deadline)),
                deadline_aware=True,
            )

        output_manager: RunOutputManager | None = None
        if output_demanded:
            assert output_policy is not None
            try:
                output_manager = RunOutputManager(
                    output_policy,
                    run_id=canonical_run_id,
                    run_name=plan.name,
                )
            except BaseException as error:
                primary = ApplicationFailureRecord.from_exception(
                    error,
                    operation="compose.run_output",
                    fatal=True,
                )
                cleanup = await ledger.close_all()
                raise ApplicationLifecycleError("open_plan", (primary, *cleanup)) from None
            ledger.register(
                "run_output.close",
                CleanupOrder.BROKER_CLOSE,
                lambda deadline: output_manager.close(deadline=math.inf if deadline is None else deadline),
                deadline_aware=True,
            )

        try:
            _bundle_services(bundle, canonical_run_id)
            diagnostics = bundle.diagnostics
            if not isinstance(diagnostics, Mapping):
                raise TypeError("runtime bundle diagnostics must be a portable mapping")
            registry = registry_factory()
            registry.load_selected(plan)
            selected = _select_plugins(plan, registry)
            root = cls(
                plan=plan,
                run_id=canonical_run_id,
                bundle=bundle,
                broker_factory=broker_factory,
                selected=selected,
                ledger=ledger,
                host_factory=host_factory,
                host_options=host_options,
                terminal_deadline_ref=terminal_deadline,
                terminal_timeout_ref=terminal_timeout,
                application_enabled=application_enabled,
                application_planning_reads=application_planning_reads,
                application_authority=canonical_application_authority,
                application_kinematics_solver=application_kinematics_solver,
                application_kinematics_config=application_kinematics_config,
                application_kinematics_entry_points=application_kinematics_entry_points,
                output_manager=output_manager,
                recording_capture=recording_capture,
                terminal_policy=selected_terminal_policy,
                startup_checkpoint=startup_checkpoint,
            )
            root._start_runtime_monitor()
            return root
        except BaseException as error:
            primary = ApplicationFailureRecord.from_exception(
                error,
                operation="compose.preflight",
                fatal=True,
            )
        cleanup = await ledger.close_all()
        raise ApplicationLifecycleError("open_plan", (primary, *cleanup)) from None

    @property
    def run_id(self) -> str:
        return self._run_id

    @property
    def plan_digest(self) -> str:
        return self._plan.digest

    @property
    def snapshot(self) -> ApplicationSnapshot:
        """Return the last atomically published immutable application snapshot."""

        return self._snapshot_cache

    @property
    def plugin_snapshot(self) -> PluginHostSnapshot | None:
        host = self._host
        return None if host is None else host.snapshot

    async def snapshot_async(self) -> ApplicationSnapshot:
        self._require_owner_loop()
        runtime_snapshot = self._bundle.runtime.snapshot
        self._reconcile_stable_runtime_state(runtime_snapshot)
        self._publish_snapshot(runtime_snapshot)
        return self.snapshot

    async def plugin_status_async(self) -> PluginHostSnapshot | None:
        self._require_owner_loop()
        return self.plugin_snapshot

    async def plugin_events_async(self) -> tuple[PublishedPluginEvent, ...]:
        """Return the broker journal snapshot without exposing its private owner."""

        self._require_owner_loop()
        broker = self._broker
        return () if broker is None else broker.events

    async def committed_state_async(self) -> tuple[WorldStateSnapshot, ObservationSnapshot]:
        """Return one latest committed portable state envelope."""

        self._require_owner_loop()
        snapshots = self._bundle.runtime.committed_state
        if snapshots is None:
            raise CompositionStateError("committed state requires a prepared Run")
        world, observation = snapshots
        world_envelope = (world.run_id, world.generation, world.sim_tick, world.sim_time_s)
        observation_envelope = (
            observation.run_id,
            observation.generation,
            observation.sim_tick,
            observation.sim_time_s,
        )
        if world_envelope != observation_envelope:
            raise CompositionStateError("runtime returned snapshots outside one committed tick")
        return world, observation

    async def application_services_async(self) -> ApplicationServiceGrant:
        """Return the one private direct-application grant after prepare."""

        self._require_owner_loop()
        if not self._application_enabled:
            raise CompositionStateError("direct application services were not enabled for this Run")
        grant = self._application_grant
        if grant is None:
            raise CompositionStateError("direct application services require a prepared Run")
        return grant

    async def simulation_query_async(self) -> SimulationQueryService:
        """Return only the portable SimulationQueryService held by the bundle."""

        self._require_owner_loop()
        try:
            service = self._bundle.simulation
        except BaseException as error:
            raise RuntimeError("simulation query capability is unavailable") from error
        if not isinstance(service, SimulationQueryService):
            raise RuntimeError("simulation query capability is unavailable")
        return service

    async def performance_async(self, timeout: float | None = None) -> SimulationPerformanceSnapshot:
        """Read authority-owned timings plus owner-loop shared capture/fanout counters."""

        self._require_owner_loop()
        try:
            service = await self.simulation_query_async()
        except RuntimeError:
            raise SimulationQueryError(
                SimulationQueryErrorCode.UNSUPPORTED,
                "simulation performance query capability is unavailable",
                run_id=self._run_id,
            ) from None
        value = service.performance(timeout)
        current = self._bundle.runtime.snapshot
        if value.run_id != current.run_id or value.generation != current.generation:
            raise SimulationQueryError(
                SimulationQueryErrorCode.STALE_GENERATION,
                "simulation performance generation changed while reading counters",
                run_id=current.run_id,
                generation=current.generation,
            ) from None
        broker = self._camera_rgb_broker
        if broker is None or not value.enabled:
            return value
        counters = broker.performance_counters(value.generation, value.epoch)
        return replace(value, counters=value.counters + counters)

    async def observe_performance_async(
        self, observer_id: str, lease_seconds: float, timeout: float | None = None
    ) -> None:
        self._require_owner_loop()
        current = self._bundle.runtime.snapshot
        if current.state not in {RuntimeState.READY, RuntimeState.RUNNING, RuntimeState.PAUSED}:
            raise SimulationQueryError(
                SimulationQueryErrorCode.UNAVAILABLE,
                "performance observation requires an already prepared Run",
                run_id=current.run_id,
                generation=current.generation,
            ) from None
        observation = self._performance_observation
        if observation is None:
            observation = _PerformanceObservationLeases(
                loop=self._loop,
                snapshot=lambda: self._bundle.runtime.snapshot,
                control=self._set_performance_enabled,
                report_failure=self._performance_observation_failed,
            )
            self._ledger.register(
                "performance_observation.close",
                CleanupOrder.RUNTIME_MONITOR_STOP,
                observation.close,
                deadline_aware=True,
            )
            self._performance_observation = observation
        observation.observe(observer_id, lease_seconds, timeout)

    async def stop_performance_observation_async(self, observer_id: str, timeout: float | None = None) -> None:
        self._require_owner_loop()
        observation = self._performance_observation
        if observation is not None:
            observation.stop(observer_id, timeout)

    def _set_performance_enabled(self, enabled: bool, timeout: float | None) -> None:
        self._require_owner_loop()
        broker = self._camera_rgb_broker
        if not enabled and broker is not None:
            broker.set_performance_enabled(False, self._bundle.runtime.snapshot.generation)
        service = getattr(self._bundle, "simulation", None)
        if type(service) is not SimulationQueryService:
            raise SimulationQueryError(
                SimulationQueryErrorCode.UNSUPPORTED, "simulation performance observation is unavailable"
            ) from None
        service._set_performance_enabled(enabled, timeout)
        if enabled and broker is not None:
            broker.set_performance_enabled(True, self._bundle.runtime.snapshot.generation)

    def _performance_observation_failed(self, error: BaseException) -> None:
        self._append_failures((
            ApplicationFailureRecord.from_exception(
                error, operation="performance_observation.control", fatal=False,
            ),
        ))
        self._publish_snapshot()

    async def scene_command_async(self) -> object:
        """Return only the portable SceneCommandService held by the bundle."""

        self._require_owner_loop()
        try:
            service = self._bundle.scene_command
        except BaseException as error:
            raise RuntimeError("scene command capability is unavailable") from error
        from fastsim.runtime.scene_command import SceneCommandService

        if type(service) is not SceneCommandService:
            raise RuntimeError("scene command capability is unavailable")
        return service

    async def visualization_async(self) -> object:
        """Return only the portable VisualizationService held by the bundle."""

        self._require_owner_loop()
        try:
            service = self._bundle.visualization
        except BaseException as error:
            raise RuntimeError("visualization capability is unavailable") from error
        from fastsim._visualization_contract import VisualizationService

        if type(service) is not VisualizationService:
            raise RuntimeError("visualization capability is unavailable")
        return service

    async def fluid_emitter_async(self) -> object:
        """Return only the portable FluidEmitterService held by the bundle."""

        self._require_owner_loop()
        try:
            service = self._bundle.fluid_emitters
        except BaseException as error:
            raise RuntimeError("fluid emitter capability is unavailable") from error
        from fastsim.runtime import FluidEmitterService

        if type(service) is not FluidEmitterService:
            raise RuntimeError("fluid emitter capability is unavailable")
        return service

    async def subscribe_camera_rgb_async(
        self,
        *,
        token: str,
        entity_id: str,
        max_rate_hz: float,
        timeout: float | None,
        publish: Callable[[object], None],
    ) -> _CameraRgbRegistration:
        """Admit one owner-loop camera subscription after Runtime prepare."""

        self._require_owner_loop()
        broker = self._camera_rgb_broker
        if broker is None:
            raise CompositionStateError("camera RGB subscriptions require a direct application Run")
        return broker.subscribe(
            token=token,
            entity_id=entity_id,
            max_rate_hz=max_rate_hz,
            timeout=timeout,
            publish=publish,
        )

    async def unsubscribe_camera_rgb_async(self, token: str) -> bool:
        """Remove one camera capture demand; repeated removal is harmless."""

        self._require_owner_loop()
        broker = self._camera_rgb_broker
        return False if broker is None else broker.unsubscribe(token)

    async def camera_rgb_broker_metrics_async(self) -> _CameraRgbBrokerMetrics:
        """Return immutable counters for deterministic pay-for-play gates."""

        self._require_owner_loop()
        broker = self._camera_rgb_broker
        if broker is None:
            return _CameraRgbBrokerMetrics(0, 0, 0, 0, 0, 0, 0, 0)
        return broker.metrics

    async def kinematics_descriptor_async(self) -> object:
        """Return the selected optional kinematics provider descriptor."""

        self._require_owner_loop()
        service = self._kinematics
        if service is None:
            raise CompositionStateError("kinematics solving requires a direct application Run")
        return await service.descriptor()

    async def kinematics_solve_values_async(self, values: KinematicsSolveValues) -> object:
        """Resolve one beginner solve request against authoritative Run state."""

        self._require_owner_loop()
        service = self._kinematics
        if service is None:
            raise CompositionStateError("kinematics solving requires a direct application Run")
        return await service.solve_values(values)

    async def kinematics_solve_async(self, request: object) -> object:
        """Execute one canonical optional-SPI solve request."""

        self._require_owner_loop()
        service = self._kinematics
        if service is None:
            raise CompositionStateError("kinematics solving requires a direct application Run")
        return await service.solve(request)

    async def prepare(self, timeout: float | None = None) -> ApplicationSnapshot:
        self._require_owner_loop()
        normalized_timeout = _timeout(timeout)
        async with self._lifecycle_lock:
            if self._internal_state in {
                _CompositionState.READY,
                _CompositionState.RUNNING,
                _CompositionState.PAUSED,
                _CompositionState.DEGRADED,
            }:
                return self.snapshot
            if self._internal_state is not _CompositionState.PREFLIGHTED:
                raise self._state_error("prepare")
            return await self._prepare_locked(normalized_timeout)

    async def start(self, timeout: float | None = None) -> ApplicationSnapshot:
        self._require_owner_loop()
        normalized_timeout = _timeout(timeout)
        async with self._lifecycle_lock:
            if self._internal_state in {_CompositionState.RUNNING, _CompositionState.DEGRADED}:
                return self.snapshot
            if self._internal_state is _CompositionState.PREFLIGHTED:
                await self._prepare_locked(normalized_timeout)
            if self._internal_state is not _CompositionState.READY:
                raise self._state_error("start")
            self._internal_state = _CompositionState.STARTING
            lifecycle_error: BaseException | None = None
            try:
                host = self._require_host()
                if (
                    self._recording_capture is not None
                    and self._recording_capture.is_selected(RecordingSource.CONTROL_AUDIT)
                    and self._bundle.control.audit_subscriber_count <= 0
                ):
                    raise RuntimeError(
                        "ordered control.audit capture requires a prepared subscriber before producers start"
                    )
                if (
                    self._recording_capture is not None
                    and self._recording_capture.is_selected(RecordingSource.FLUID_AUDIT)
                    and self._bundle.fluid_audit_subscriber_count <= 0
                ):
                    raise RuntimeError(
                        "ordered fluid.audit capture requires a prepared subscriber before producers start"
                    )
                if (
                    self._recording_capture is not None
                    and self._recording_capture.is_selected(RecordingSource.RENDER_STATE)
                    and self._bundle.render_state_capture_subscriber_count <= 0
                ):
                    raise RuntimeError(
                        "ordered render.state.capture requires a prepared subscriber before producers start"
                    )
                render_apply_active = getattr(self._bundle, "render_state_apply", None) is not None
                if render_apply_active:
                    # Replay may schedule its first load as soon as Plugin start runs.
                    # Expose the target only after Runtime has atomically entered PAUSED.
                    self._bundle.runtime.start(timeout=normalized_timeout)
                await host.start(timeout_seconds=normalized_timeout)
                if not render_apply_active:
                    self._bundle.runtime.start(timeout=normalized_timeout)
            except BaseException as error:
                lifecycle_error = error
            if lifecycle_error is not None:
                primary = ApplicationFailureRecord.from_exception(
                    lifecycle_error,
                    operation="start",
                    fatal=True,
                )
                lifecycle_error = None
                return await self._fail_and_cleanup_locked("start", primary, normalized_timeout)
            runtime_snapshot = self._bundle.runtime.snapshot
            if host.snapshot.state is PluginHostState.DEGRADED:
                self._internal_state = _CompositionState.DEGRADED
                self._public_state = ApplicationState.DEGRADED
            else:
                self._internal_state, self._public_state = _stable_state_for_runtime(runtime_snapshot.state)
            self._publish_snapshot(runtime_snapshot)
            return self.snapshot

    async def pause(self, timeout: float | None = None) -> ApplicationSnapshot:
        return await self._runtime_lifecycle("pause", timeout)

    async def resume(self, timeout: float | None = None) -> ApplicationSnapshot:
        return await self._runtime_lifecycle("resume", timeout)

    async def single_step(self, timeout: float | None = None) -> ApplicationSnapshot:
        return await self._runtime_lifecycle("single_step", timeout)

    async def reset(self, timeout: float | None = None) -> ApplicationSnapshot:
        return await self._runtime_lifecycle("reset", timeout)

    async def stop(self, timeout: float | None = None) -> ApplicationSnapshot:
        """Perform the complete terminal cleanup while leaving the app loop alive."""

        self._require_owner_loop()
        normalized_timeout = _timeout(timeout)
        async with self._lifecycle_lock:
            if self._internal_state in {_CompositionState.STOPPED, _CompositionState.CLOSED}:
                return self.snapshot
            if self._terminal_complete:
                return self.snapshot
            self._internal_state = _CompositionState.STOPPING
            self._stop_reason = PluginStopReason.RUNTIME_STOPPED
            failures = await self._terminal_cleanup_locked(normalized_timeout)
            if failures:
                self._public_state = ApplicationState.FAILED
                self._internal_state = _CompositionState.FAILED
                self._publish_snapshot()
                raise ApplicationLifecycleError("stop", failures) from None
            terminal_outcome = None if self._terminal_coordinator is None else self._terminal_coordinator.final_outcome
            if any(failure.fatal for failure in self._failures) or (
                terminal_outcome is not None and terminal_outcome.outcome is RunCompletionOutcome.FAILED
            ):
                self._public_state = ApplicationState.FAILED
                self._internal_state = _CompositionState.FAILED
            else:
                self._public_state = ApplicationState.STOPPED
                self._internal_state = _CompositionState.STOPPED
            self._publish_snapshot()
            return self.snapshot

    async def close(self, timeout: float | None = None) -> ApplicationSnapshot:
        """Idempotently release every resource and publish the terminal state."""

        self._require_owner_loop()
        normalized_timeout = _timeout(timeout)
        async with self._lifecycle_lock:
            if self._internal_state is _CompositionState.CLOSED:
                return self.snapshot
            self._internal_state = _CompositionState.CLOSING
            failures = await self._terminal_cleanup_locked(normalized_timeout)
            if failures:
                self._public_state = ApplicationState.FAILED
                self._internal_state = _CompositionState.FAILED
                self._publish_snapshot()
                raise ApplicationLifecycleError("close", failures) from None
            self._public_state = ApplicationState.CLOSED
            self._internal_state = _CompositionState.CLOSED
            self._publish_snapshot()
            return self.snapshot

    async def _prepare_locked(self, timeout: float | None) -> ApplicationSnapshot:
        self._internal_state = _CompositionState.PREPARING
        lifecycle_error: BaseException | None = None
        try:
            startup_handle = None
            if self._startup_checkpoint is not None:
                checkpoint_service = getattr(self._bundle, "checkpoint", None)
                stage_startup = getattr(self._bundle, "_stage_startup_checkpoint", None)
                if checkpoint_service is None or not callable(stage_startup):
                    raise RuntimeError("startup checkpoint staging is unavailable")
                startup_handle = await checkpoint_service.load(self._startup_checkpoint)
                stage_startup(startup_handle)
            self._bundle.control.start(timeout=timeout)
            self._bundle.runtime.prepare(timeout=timeout)
            if startup_handle is not None:
                complete_startup = getattr(self._bundle, "_complete_startup_checkpoint", None)
                if not callable(complete_startup):
                    raise RuntimeError("startup checkpoint completion is unavailable")
                complete_startup()
            runtime_snapshot = self._bundle.runtime.snapshot
            if self._terminal_coordinator is None and _plan_requests_lifecycle(self._plan):
                self._terminal_coordinator = RunTerminalCoordinator(
                    run_id=self._run_id,
                    plan_digest=self._plan.digest,
                    policy=self._terminal_policy,
                    schedule_winner=self._schedule_completion_winner,
                )
            raw_root = _bundle_planning_raw(self._bundle)
            demanded = self._application_planning_reads or planning_read_demand(self._plan)
            if demanded != (raw_root is not None):
                if demanded:
                    raise ValueError(
                        "planning-read services are demanded but the prepared runtime exposed no raw provider"
                    )
                raise ValueError("the prepared runtime exposed a planning raw provider without locked service demand")
            planning_candidate: PlanningReadProvider | None = None
            if raw_root is not None:
                from ._planning_provider import create_planning_read_provider

                planning_candidate = create_planning_read_provider(self._plan, raw_root)
                self._ledger.register(
                    "planning_mapper.close",
                    CleanupOrder.BROKER_CLOSE,
                    planning_candidate.close,
                )
            planning_reads = validate_planning_read_provider(
                self._plan,
                planning_candidate,
                run_id=self._run_id,
                generation=runtime_snapshot.generation,
                demanded=demanded,
            )
            fluid_audit = getattr(self._bundle, "fluid_audit", None)
            fluid_emitters = getattr(self._bundle, "fluid_emitters", None)
            fluid_replay = getattr(self._bundle, "fluid_replay", None)
            render_state_apply = getattr(self._bundle, "render_state_apply", None)
            render_state_capture = getattr(self._bundle, "render_state_capture", None)
            scene_command = getattr(self._bundle, "scene_command", None)
            visualization = getattr(self._bundle, "visualization", None)
            checkpoint = getattr(self._bundle, "checkpoint", None)
            media = getattr(self._bundle, "media", None)
            if self._application_enabled:
                broker_options: dict[str, object] = {
                    "planning_reads": planning_reads,
                    "application_enabled": True,
                    "application_planning_reads": self._application_planning_reads,
                }
                if _accepts_keyword(self._broker_factory, "fluid_emitters"):
                    broker_options["fluid_emitters"] = fluid_emitters
                if _accepts_keyword(self._broker_factory, "fluid_audit"):
                    broker_options["fluid_audit"] = fluid_audit
                if _accepts_keyword(self._broker_factory, "fluid_replay"):
                    broker_options["fluid_replay"] = fluid_replay
                if _accepts_keyword(self._broker_factory, "render_state_apply"):
                    broker_options["render_state_apply"] = render_state_apply
                if _accepts_keyword(self._broker_factory, "render_state_capture"):
                    broker_options["render_state_capture"] = render_state_capture
                if _accepts_keyword(self._broker_factory, "scene_command"):
                    broker_options["scene_command"] = scene_command
                if _accepts_keyword(self._broker_factory, "visualization"):
                    broker_options["visualization"] = visualization
                if _accepts_keyword(self._broker_factory, "checkpoint"):
                    broker_options["checkpoint"] = checkpoint
                if _accepts_keyword(self._broker_factory, "media"):
                    broker_options["media"] = media
                if self._output_manager is not None:
                    broker_options["output_manager"] = self._output_manager
                if self._recording_capture is not None:
                    broker_options["recording_capture"] = self._recording_capture
                if self._terminal_coordinator is not None and _accepts_keyword(
                    self._broker_factory,
                    "terminal_coordinator",
                ):
                    broker_options["terminal_coordinator"] = self._terminal_coordinator
                    broker_options["application_state"] = lambda: self._public_state.value
                broker = self._broker_factory(
                    self._plan,
                    self._bundle.runtime,
                    self._bundle.control,
                    **broker_options,
                )
            else:
                broker_options = {"planning_reads": planning_reads}
                if _accepts_keyword(self._broker_factory, "fluid_emitters"):
                    broker_options["fluid_emitters"] = fluid_emitters
                if _accepts_keyword(self._broker_factory, "fluid_audit"):
                    broker_options["fluid_audit"] = fluid_audit
                if _accepts_keyword(self._broker_factory, "fluid_replay"):
                    broker_options["fluid_replay"] = fluid_replay
                if _accepts_keyword(self._broker_factory, "render_state_apply"):
                    broker_options["render_state_apply"] = render_state_apply
                if _accepts_keyword(self._broker_factory, "render_state_capture"):
                    broker_options["render_state_capture"] = render_state_capture
                if _accepts_keyword(self._broker_factory, "scene_command"):
                    broker_options["scene_command"] = scene_command
                if _accepts_keyword(self._broker_factory, "visualization"):
                    broker_options["visualization"] = visualization
                if _accepts_keyword(self._broker_factory, "checkpoint"):
                    broker_options["checkpoint"] = checkpoint
                if _accepts_keyword(self._broker_factory, "media"):
                    broker_options["media"] = media
                if self._output_manager is not None:
                    broker_options["output_manager"] = self._output_manager
                if self._recording_capture is not None:
                    broker_options["recording_capture"] = self._recording_capture
                if self._terminal_coordinator is not None and _accepts_keyword(
                    self._broker_factory,
                    "terminal_coordinator",
                ):
                    broker_options["terminal_coordinator"] = self._terminal_coordinator
                    broker_options["application_state"] = lambda: self._public_state.value
                broker = self._broker_factory(
                    self._plan,
                    self._bundle.runtime,
                    self._bundle.control,
                    **broker_options,
                )
            _validate_broker(
                broker,
                require_planning_sync=planning_reads is not None,
                require_application_grant=self._application_enabled,
                recording_capture=self._recording_capture,
                require_terminal=(
                    self._terminal_coordinator is not None
                    and _accepts_keyword(self._broker_factory, "terminal_coordinator")
                ),
            )
            self._broker = broker
            self._ledger.register(
                "service_broker.close",
                CleanupOrder.BROKER_CLOSE,
                lambda deadline: _broker_close_at(broker, "application terminal cleanup", deadline),
                deadline_aware=True,
            )
            self._ledger.register(
                "plugin_grants.revoke",
                CleanupOrder.PLUGIN_GRANTS_REVOKE,
                lambda deadline: _broker_revoke_all_at(broker, "application terminal cleanup", deadline),
                deadline_aware=True,
            )
            if self._application_enabled:
                if self._application_authority is None:
                    raise RuntimeError("application authority is unavailable")
                self._application_grant = broker.grant_application(self._application_authority)
            registrations: list[PluginHostRegistration] = []
            for selected in self._selected:
                services = broker.grant(selected.binding)
                registrations.append(
                    PluginHostRegistration(
                        binding=selected.binding,
                        services=services,
                        factory=selected.factory,
                        provenance=selected.provenance,
                    )
                )
            host = self._host_factory(
                tuple(registrations),
                run_id=self._run_id,
                plan_digest=self._plan.digest,
                options=self._host_options,
                fault_sink=self._on_plugin_fault,
            )
            self._host = host
            self._ledger.register(
                "plugin_host.close",
                CleanupOrder.PLUGIN_HOST_CLOSE,
                lambda deadline: host.close(self._stop_reason, deadline=deadline),
                deadline_aware=True,
            )
            self._ledger.register(
                "plugin_host.stop",
                CleanupOrder.PLUGIN_HOST_STOP,
                lambda deadline: host.stop(self._stop_reason, deadline=deadline),
                deadline_aware=True,
            )
            await host.create()
            await host.prepare(timeout_seconds=timeout)
            if self._terminal_coordinator is not None:
                self._terminal_coordinator.close_registration()
        except BaseException as error:
            lifecycle_error = error
        if lifecycle_error is not None:
            primary = ApplicationFailureRecord.from_exception(
                lifecycle_error,
                operation="prepare",
                fatal=True,
            )
            lifecycle_error = None
            return await self._fail_and_cleanup_locked("prepare", primary, timeout)
        runtime_snapshot = self._bundle.runtime.snapshot
        self._internal_state = _CompositionState.READY
        self._public_state = ApplicationState.READY
        self._publish_snapshot(runtime_snapshot)
        return self.snapshot

    async def _runtime_lifecycle(
        self,
        operation: str,
        timeout: float | None,
    ) -> ApplicationSnapshot:
        self._require_owner_loop()
        normalized_timeout = _timeout(timeout)
        async with self._lifecycle_lock:
            if self._internal_state in {
                _CompositionState.FAILED,
                _CompositionState.STOPPING,
                _CompositionState.STOPPED,
                _CompositionState.CLOSING,
                _CompositionState.CLOSED,
            }:
                raise self._state_error(operation)
            runtime_state = self._bundle.runtime.state
            degraded = self._public_state is ApplicationState.DEGRADED
            allowed = {
                "pause": {RuntimeState.RUNNING},
                "resume": {RuntimeState.PAUSED},
                "single_step": {RuntimeState.PAUSED},
                "reset": {RuntimeState.READY, RuntimeState.RUNNING, RuntimeState.PAUSED},
            }[operation]
            if runtime_state not in allowed:
                raise self._state_error(operation)
            transition = {
                "pause": _CompositionState.PAUSING,
                "resume": _CompositionState.RESUMING,
                "single_step": _CompositionState.SINGLE_STEPPING,
                "reset": _CompositionState.RESETTING,
            }[operation]
            self._internal_state = transition
            lifecycle_error: BaseException | None = None
            try:
                getattr(self._bundle.runtime, operation)(timeout=normalized_timeout)
                if operation == "reset" and self._kinematics is not None:
                    self._kinematics.fence_generation(self._bundle.runtime.snapshot.generation)
                if operation == "reset" and self._camera_rgb_broker is not None:
                    self._camera_rgb_broker.fence_generation(self._bundle.runtime.snapshot.generation)
                if operation == "reset" and self._performance_observation is not None:
                    self._performance_observation.fence_generation(self._bundle.runtime.snapshot.generation)
                if operation == "reset" and (self._application_enabled or planning_read_demand(self._plan)):
                    broker = self._broker
                    if broker is None:
                        raise RuntimeError("service broker is unavailable during reset")
                    broker.synchronize_planning_generation(
                        self._bundle.runtime.snapshot.generation,
                        normalized_timeout,
                    )
            except BaseException as error:
                lifecycle_error = error
            if lifecycle_error is not None:
                primary = ApplicationFailureRecord.from_exception(
                    lifecycle_error,
                    operation=operation,
                    fatal=True,
                )
                lifecycle_error = None
                return await self._fail_and_cleanup_locked(operation, primary, normalized_timeout)
            runtime_snapshot = self._bundle.runtime.snapshot
            runtime_state = runtime_snapshot.state
            if degraded:
                self._internal_state = _CompositionState.DEGRADED
                self._public_state = ApplicationState.DEGRADED
            else:
                self._internal_state, self._public_state = _stable_state_for_runtime(runtime_state)
            self._publish_snapshot(runtime_snapshot)
            return self.snapshot

    async def _fail_and_cleanup_locked(
        self,
        operation: str,
        primary: ApplicationFailureRecord,
        timeout: float | None,
    ) -> ApplicationSnapshot:
        self._append_failures((primary,))
        self._public_state = ApplicationState.FAILED
        self._internal_state = _CompositionState.STOPPING
        self._stop_reason = PluginStopReason.FAILED
        cleanup = await self._terminal_cleanup_locked(timeout)
        self._internal_state = _CompositionState.FAILED
        self._publish_snapshot()
        raise ApplicationLifecycleError(operation, (primary, *cleanup)) from None

    async def _terminal_cleanup_locked(
        self,
        timeout: float | None,
    ) -> tuple[ApplicationFailureRecord, ...]:
        # Runtime may already have failed and closed observation streams while
        # its event supervisor is still waiting for this lifecycle lock. A
        # plugin fault or caller close can win that race and stop the monitor.
        # Retain the portable cause chain before cleanup makes it unreachable.
        runtime_failure = self._bundle.runtime.failure
        if runtime_failure is not None:
            self._append_failures(
                tuple(record for record in _runtime_failure_records(runtime_failure) if record not in self._failures)
            )
        if self._terminal_complete:
            return self._terminal_failures
        self._terminal_timeout = timeout
        coordinator = self._terminal_coordinator
        protocol_failures: tuple[ApplicationFailureRecord, ...] = ()
        if coordinator is not None and self._host is not None and self._broker is not None:
            deadline = coordinator.begin_terminal(timeout)
            self._terminal_deadline_ref[0] = deadline
            self._terminal_timeout_ref[0] = max(0.0, deadline - time.monotonic())
            protocol_failures = await self._terminal_protocol_locked(coordinator, deadline)
        else:
            budget = (
                self._terminal_policy.global_deadline_s
                if timeout is None
                else min(
                    self._terminal_policy.global_deadline_s,
                    timeout,
                )
            )
            self._terminal_deadline_ref[0] = time.monotonic() + budget
            self._terminal_timeout_ref[0] = budget
        cleanup_failures = await self._ledger.close_all(deadline=self._terminal_deadline_ref[0])
        failures = (*protocol_failures, *cleanup_failures)
        self._terminal_complete = True
        self._terminal_failures = failures
        self._append_failures(failures)
        return failures

    def _schedule_completion_winner(self) -> None:
        if self._terminal_complete or self._completion_task is not None:
            return
        coroutine = self._supervise_completion_winner()
        try:
            task = self._loop.create_task(
                coroutine,
                name=f"fastsim-run-completion:{self._run_id}",
                context=contextvars.Context(),
            )
        except BaseException:
            coroutine.close()
            return
        self._completion_task = task
        self._supervisor_tasks.add(task)
        task.add_done_callback(self._supervisor_done)

    async def _supervise_completion_winner(self) -> None:
        async with self._lifecycle_lock:
            if self._terminal_complete:
                return
            coordinator = self._terminal_coordinator
            if coordinator is None or coordinator.winner is None:
                return
            self._internal_state = _CompositionState.STOPPING
            self._stop_reason = _stop_reason_for_winner(coordinator.winner.outcome)
            failures = await self._terminal_cleanup_locked(None)
            outcome = coordinator.final_outcome
            if failures or (outcome is not None and outcome.outcome is RunCompletionOutcome.FAILED):
                self._internal_state = _CompositionState.FAILED
                self._public_state = ApplicationState.FAILED
            else:
                self._internal_state = _CompositionState.STOPPED
                self._public_state = ApplicationState.STOPPED
            self._publish_snapshot()

    async def _terminal_protocol_locked(
        self,
        coordinator: RunTerminalCoordinator,
        deadline: float,
    ) -> tuple[ApplicationFailureRecord, ...]:
        """Execute the frozen role-segmented terminal sequence once."""

        host = self._require_host()
        broker = self._require_broker()
        failures: list[ApplicationFailureRecord] = []

        def capture(error: BaseException, operation: str, reason_code: str) -> None:
            failures.append(ApplicationFailureRecord.from_exception(error, operation=operation, fatal=True))
            coordinator.mark_fatal(reason_code)

        winner = coordinator.winner
        if winner is not None:
            try:
                self._bundle.runtime._publish_application_event(
                    RuntimeEventKind.COMPLETION_REQUESTED,
                    {
                        "request_id": winner.request_id,
                        "requester_instance": winner.requester_instance,
                        "completion_sequence": winner.completion_sequence,
                        "outcome": winner.outcome.value,
                        "reason_code": winner.reason_code,
                    },
                )
            except BaseException as error:
                capture(error, "terminal.completion_event", "COMPLETION_EVENT_FAILED")

        try:
            await broker.revoke_application(
                "application control fenced for terminal cut",
                deadline=deadline,
            )
        except BaseException as error:
            capture(error, "terminal.application_revoke", "APPLICATION_CONTROL_REVOKE_FAILED")

        try:
            await self._settle_control_completion_boundary(deadline)
        except BaseException as error:
            capture(error, "terminal.control_boundary", "CONTROL_BOUNDARY_FAILED")

        for role in ("control_producer", "extension"):
            try:
                report = await host.stop_role(
                    role,
                    _stop_reason_for_coordinator(coordinator),
                    deadline=deadline,
                    cleanup_reserve_seconds=coordinator.cleanup_reserve_s,
                )
                for outcome in report.outcomes:
                    if outcome.failure is not None:
                        failures.append(
                            ApplicationFailureRecord(
                                operation=f"plugin.{role}.stop",
                                error_type=outcome.failure.error_type,
                                message=outcome.failure.message,
                                fatal=True,
                            )
                        )
                        coordinator.mark_fatal("PLUGIN_STOP_FAILED")
                await self._revoke_role_in_host_order(role, "terminal role stopped", deadline)
            except BaseException as error:
                capture(error, f"terminal.{role}.stop", "PLUGIN_STOP_FAILED")

        try:
            await broker.restrict_interfaces_to_terminal_observer(deadline=deadline)
        except BaseException as error:
            capture(error, "terminal.interface_readonly", "TERMINAL_OBSERVER_RESTRICTION_FAILED")

        try:
            await broker.revoke_role_service(
                "data_consumer",
                "event.publish",
                deadline=deadline,
            )
        except BaseException as error:
            capture(error, "terminal.data_consumer_publish_revoke", "DATA_CONSUMER_RESTRICTION_FAILED")

        try:
            cut = self._publish_terminal_cut(coordinator)
            coordinator.set_terminal_cut(cut)
        except BaseException as error:
            capture(error, "terminal.semantic_cut", "TERMINAL_CUT_FAILED")

        coordinator.activate_finalizers()
        data_report = None
        try:
            data_report = await host.stop_role(
                "data_consumer",
                _stop_reason_for_coordinator(coordinator),
                timeout_by_instance=coordinator.finalizer_timeouts_by_instance(),
                deadline=deadline,
                cleanup_reserve_seconds=coordinator.cleanup_reserve_s,
            )
        except BaseException as error:
            capture(error, "terminal.data_consumer.stop", "DATA_CONSUMER_STOP_FAILED")
        if data_report is not None:
            for outcome in data_report.outcomes:
                if outcome.failure is None:
                    coordinator.synthesize_unfinished(outcome.instance, "FINALIZER_RESULT_MISSING")
                    continue
                reason = (
                    "FINALIZER_TIMEOUT"
                    if outcome.failure.error_type == "PluginHookTimeoutError"
                    else "FINALIZER_STOP_FAILED"
                )
                coordinator.synthesize_unfinished(outcome.instance, reason)
                failures.append(
                    ApplicationFailureRecord(
                        operation="plugin.data_consumer.stop",
                        error_type=outcome.failure.error_type,
                        message=outcome.failure.message,
                        fatal=True,
                    )
                )
                coordinator.mark_fatal("DATA_CONSUMER_STOP_FAILED")
        for finalizer in coordinator.snapshot().finalizers:
            if finalizer.result is None:
                coordinator.synthesize_unfinished(finalizer.instance, "FINALIZER_RESULT_MISSING")
        try:
            self._publish_finalizer_results(coordinator)
        except BaseException as error:
            capture(error, "terminal.finalizer_events", "FINALIZER_EVENT_FAILED")
        try:
            await self._revoke_role_in_host_order("data_consumer", "data consumer finalized", deadline)
        except BaseException as error:
            capture(error, "terminal.data_consumer.revoke", "DATA_CONSUMER_REVOKE_FAILED")

        provisional_outcome = coordinator.preview_outcome()
        final_outcome = provisional_outcome
        try:
            self._bundle.runtime._publish_application_event(
                RuntimeEventKind.FINAL_OUTCOME,
                {
                    "outcome": provisional_outcome.outcome.value,
                    "reason_code": provisional_outcome.reason_code,
                    "stop_reason": provisional_outcome.stop_reason,
                    "degraded": provisional_outcome.degraded,
                    "source": provisional_outcome.source,
                    "required_finalizer_failures": provisional_outcome.required_finalizer_failures,
                    "optional_finalizer_failures": provisional_outcome.optional_finalizer_failures,
                },
            )
        except BaseException as error:
            capture(error, "terminal.final_outcome_event", "FINAL_OUTCOME_EVENT_FAILED")
            final_outcome = coordinator.finalize_outcome()
        else:
            final_outcome = coordinator.finalize_outcome(expected=provisional_outcome)
        self._stop_reason = PluginStopReason(final_outcome.stop_reason)

        try:
            interface_report = await host.stop_role(
                "interface",
                self._stop_reason,
                deadline=deadline,
                cleanup_reserve_seconds=coordinator.cleanup_reserve_s,
            )
            for outcome in interface_report.outcomes:
                if outcome.failure is not None:
                    failures.append(
                        ApplicationFailureRecord(
                            operation="plugin.interface.stop",
                            error_type=outcome.failure.error_type,
                            message=outcome.failure.message,
                            fatal=True,
                        )
                    )
            await self._revoke_role_in_host_order("interface", "terminal observer stopped", deadline)
        except BaseException as error:
            capture(error, "terminal.interface.stop", "TERMINAL_OBSERVER_STOP_FAILED")
        return tuple(failures)

    async def _settle_control_completion_boundary(self, deadline: float) -> object:
        # Pause and both Control tickets wait on other threads. Keep the owner
        # loop available for plugin work and snapshot delivery throughout the
        # boundary, while retaining one absolute deadline for every wait.
        worker = asyncio.create_task(
            asyncio.to_thread(self._settle_control_completion_boundary_blocking, deadline),
        )
        cancelled: asyncio.CancelledError | None = None
        while True:
            try:
                receipt = await asyncio.shield(worker)
                break
            except asyncio.CancelledError as error:
                if worker.cancelled():
                    raise
                # Cancelling a thread wait cannot cancel the authority work.
                # Keep ownership until it settles (or its original deadline
                # expires), so plugin cleanup cannot overtake HOLD/audit.
                cancelled = error
        if cancelled is not None:
            raise cancelled
        return receipt

    def _settle_control_completion_boundary_blocking(self, deadline: float) -> object:
        coordinator = self._terminal_coordinator
        cleanup_reserve_s = (
            self._terminal_policy.cleanup_reserve_s if coordinator is None else coordinator.cleanup_reserve_s
        )
        remaining = _semantic_remaining(deadline, cleanup_reserve_s)
        runtime = self._bundle.runtime
        if runtime.state is RuntimeState.RUNNING:
            outer, _ = runtime._pause_with_fence(
                self._bundle.control.request_completion_boundary,
                remaining,
            )
        else:
            outer = self._bundle.control.request_completion_boundary()
        operation = outer.result(_semantic_remaining(deadline, cleanup_reserve_s))
        receipt = operation.result(_semantic_remaining(deadline, cleanup_reserve_s))
        if runtime.state is RuntimeState.RUNNING:
            runtime.pause(timeout=_semantic_remaining(deadline, cleanup_reserve_s))
        if runtime.state not in {RuntimeState.READY, RuntimeState.PAUSED}:
            raise RuntimeError("Runtime did not settle at READY/PAUSED after the control completion boundary")
        committed = runtime.committed_tick
        if committed is not None and (
            committed.generation != receipt.generation
            or committed.sim_tick != receipt.sim_tick
            or committed.sim_time_s != receipt.sim_time_s
        ):
            raise RuntimeError("control completion receipt differs from the Runtime committed boundary")
        return receipt

    async def _revoke_role_in_host_order(self, role: str, reason: str, deadline: float) -> None:
        broker = self._require_broker()
        instances = tuple(
            item.instance for item in reversed(self._require_host().snapshot.instances) if item.role == role
        )
        for instance in instances:
            await broker.revoke_terminal_instance(instance, reason, deadline)

    def _publish_terminal_cut(self, coordinator: RunTerminalCoordinator) -> TerminalSemanticCut:
        runtime = self._bundle.runtime
        capture = self._recording_capture
        record_sequence = 0
        if capture is not None:
            record_sequence = capture.last_sequence
            if capture.is_selected(RecordingSource.LIFECYCLE):
                record_sequence += 1
        lifecycle_sequence = runtime._last_event_sequence + 1
        observation_sequence = (
            runtime._last_observation_recording_sequence
            if capture is not None and capture.is_selected(RecordingSource.OBSERVATION)
            else 0
        )
        control_audit_sequence = self._bundle.control.audit_sequence
        plugin_event_sequence = self._require_broker().event_sequence
        media = getattr(self._bundle, "media", None)
        media_sequence = (
            media.last_sequence
            if media is not None and capture is not None and capture.is_selected(RecordingSource.MEDIA)
            else 0
        )
        fluid_audit_sequence = (
            self._bundle.fluid_audit_sequence
            if capture is not None and capture.is_selected(RecordingSource.FLUID_AUDIT)
            else 0
        )
        render_state_sequence = (
            self._bundle.render_state_capture_sequence
            if capture is not None and capture.is_selected(RecordingSource.RENDER_STATE)
            else 0
        )
        details = {
            "last_record_sequence": record_sequence,
            "last_lifecycle_sequence": lifecycle_sequence,
            "last_control_audit_sequence": control_audit_sequence,
            "last_plugin_event_sequence": plugin_event_sequence,
            "last_observation_sequence": observation_sequence,
            "last_media_sequence": media_sequence,
            "last_fluid_audit_sequence": fluid_audit_sequence,
            "last_render_state_sequence": render_state_sequence,
        }
        event = runtime._publish_application_event(RuntimeEventKind.TERMINAL_SEMANTIC_CUT, details)
        actual_record_sequence = 0 if event.record_sequence is None else event.record_sequence
        if event.sequence != lifecycle_sequence or actual_record_sequence != record_sequence:
            raise RuntimeError("TerminalSemanticCut source sequences changed during publication")
        return TerminalSemanticCut(
            run_id=self._run_id,
            record_sequence=actual_record_sequence,
            lifecycle_sequence=event.sequence,
            control_audit_sequence=control_audit_sequence,
            plugin_event_sequence=plugin_event_sequence,
            observation_sequence=observation_sequence,
            media_sequence=media_sequence,
            fluid_audit_sequence=fluid_audit_sequence,
            render_state_sequence=render_state_sequence,
        )

    def _publish_finalizer_results(self, coordinator: RunTerminalCoordinator) -> None:
        for finalizer in coordinator.snapshot().finalizers:
            result = finalizer.result
            if result is None:
                continue
            self._bundle.runtime._publish_application_event(
                RuntimeEventKind.FINALIZER_RESULT,
                {
                    "instance": finalizer.instance,
                    "finalizer_id": finalizer.finalizer_id,
                    "required": finalizer.required,
                    "status": result.status.value,
                    "reason_code": result.reason_code,
                    "output_commit_count": len(result.output_commit_receipts),
                },
            )

    def _start_runtime_monitor(self) -> None:
        """Subscribe without opening native state and start one reader task."""

        subscription: RuntimeEventSubscription | None = None
        coroutine = None
        try:
            subscription = self._bundle.runtime.subscribe_events(capacity=64)
            if not isinstance(subscription, RuntimeEventSubscription):
                raise TypeError("RuntimeService returned an invalid event subscription")
            self._runtime_event_subscription = subscription
            coroutine = self._monitor_runtime_events(subscription)
            task = self._loop.create_task(
                coroutine,
                name=f"fastsim-runtime-monitor:{self._run_id}",
                context=contextvars.Context(),
            )
            self._runtime_monitor_task = task
            self._ledger.register(
                "runtime_monitor.close",
                CleanupOrder.RUNTIME_MONITOR_STOP,
                self._close_runtime_monitor,
                deadline_aware=True,
            )
        except BaseException:
            if coroutine is not None:
                coroutine.close()
            if subscription is not None:
                with suppress(BaseException):
                    subscription.close()
            self._runtime_event_subscription = None
            self._runtime_monitor_task = None
            raise

    async def _monitor_runtime_events(self, subscription: RuntimeEventSubscription) -> None:
        while not self._runtime_monitor_stopping:
            event: RuntimeEvent | None = None
            stream_error: BaseException | None = None
            try:
                event = await asyncio.to_thread(subscription.get)
            except BaseException as error:
                stream_error = error
            if self._runtime_monitor_stopping:
                return
            if stream_error is not None:
                failure = ApplicationFailureRecord.from_exception(
                    stream_error,
                    operation="runtime.event_stream",
                    fatal=True,
                )
                stream_error = None
                self._schedule_runtime_failure(failure)
                return
            assert event is not None
            if event.kind is RuntimeEventKind.OBSERVATION_COMMITTED:
                broker = self._camera_rgb_broker
                if broker is not None:
                    broker.publish_latest_committed()
                continue
            if event.kind is RuntimeEventKind.FAILED:
                self._schedule_runtime_failure(_runtime_failure_record(self._bundle.runtime.failure))
                return
            if event.kind in {RuntimeEventKind.PAUSED, RuntimeEventKind.RESUMED}:
                # PAUSED may originate inside an authority participant after a
                # committed tick, outside an Application lifecycle call.  Always
                # reconcile from the live Runtime snapshot: the queued event can
                # be stale if resume() won before this monitor consumed it.
                runtime_snapshot = self._bundle.runtime.snapshot
                self._reconcile_stable_runtime_state(runtime_snapshot)
                self._publish_snapshot(runtime_snapshot)
                continue
            if event.kind in {RuntimeEventKind.STOPPED, RuntimeEventKind.CLOSED}:
                self._schedule_runtime_failure(
                    ApplicationFailureRecord(
                        operation="runtime.event_stream",
                        error_type="UnexpectedRuntimeTermination",
                        message=(
                            f"Runtime emitted terminal event {event.kind.value!r} outside application terminal cleanup"
                        ),
                        fatal=True,
                    )
                )
                return

    def _schedule_runtime_failure(self, failure: ApplicationFailureRecord) -> None:
        if self._runtime_monitor_stopping or self._terminal_complete:
            return
        coroutine = self._supervise_runtime_failure(failure)
        try:
            task = self._loop.create_task(
                coroutine,
                name=f"fastsim-runtime-fault:{self._run_id}",
                context=contextvars.Context(),
            )
        except BaseException:
            coroutine.close()
            return
        self._supervisor_tasks.add(task)
        task.add_done_callback(self._supervisor_done)

    async def _supervise_runtime_failure(self, failure: ApplicationFailureRecord) -> None:
        async with self._lifecycle_lock:
            if self._terminal_complete or self._internal_state in {
                _CompositionState.STOPPING,
                _CompositionState.STOPPED,
                _CompositionState.CLOSING,
                _CompositionState.CLOSED,
            }:
                return
            self._append_failures((failure,))
            self._public_state = ApplicationState.FAILED
            self._internal_state = _CompositionState.STOPPING
            self._stop_reason = PluginStopReason.FAILED
            await self._terminal_cleanup_locked(None)
            self._internal_state = _CompositionState.FAILED
            self._public_state = ApplicationState.FAILED
            self._publish_snapshot()

    async def _close_runtime_monitor(self, deadline: float | None = None) -> None:
        self._runtime_monitor_stopping = True
        subscription = self._runtime_event_subscription
        failures: list[Exception] = []
        if subscription is not None:
            try:
                subscription.close()
            except Exception as error:
                failures.append(error)
        self._runtime_event_subscription = None
        task = self._runtime_monitor_task
        if task is None or task is asyncio.current_task():
            self._runtime_monitor_task = None
            if failures:
                raise ExceptionGroup("Runtime event monitor cleanup failed", failures)
            return
        try:
            if not task.done():
                done, _ = await asyncio.wait(
                    (task,),
                    timeout=_remaining_cleanup_timeout(
                        deadline,
                        cap=_RUNTIME_MONITOR_CLOSE_TIMEOUT_SECONDS,
                    ),
                )
                if not done:
                    task.cancel()
                    done, _ = await asyncio.wait(
                        (task,),
                        timeout=_remaining_cleanup_timeout(
                            deadline,
                            cap=_RUNTIME_MONITOR_CLOSE_TIMEOUT_SECONDS,
                        ),
                    )
                    if not done:
                        failures.append(
                            TimeoutError("Runtime event monitor did not stop within its bounded cleanup budget")
                        )
            if task.done() and not task.cancelled():
                try:
                    task.result()
                except Exception as error:
                    failures.append(error)
        finally:
            self._runtime_monitor_task = None
        if failures:
            raise ExceptionGroup("Runtime event monitor cleanup failed", failures)

    def _on_plugin_fault(self, event: PluginHostEvent) -> None:
        """Non-blocking Host sink; clear plugin ContextVar inheritance."""

        if type(event) is not PluginHostEvent or event.failure is None:
            return
        if self._internal_state in {
            _CompositionState.STOPPING,
            _CompositionState.STOPPED,
            _CompositionState.CLOSING,
            _CompositionState.CLOSED,
        }:
            return
        coroutine = self._supervise_plugin_fault(event)
        try:
            task = self._loop.create_task(
                coroutine,
                name=f"fastsim-plugin-fault:{event.instance or 'host'}",
                context=contextvars.Context(),
            )
        except BaseException:
            coroutine.close()
            return
        self._supervisor_tasks.add(task)
        task.add_done_callback(self._supervisor_done)

    async def _supervise_plugin_fault(self, event: PluginHostEvent) -> None:
        async with self._lifecycle_lock:
            if self._terminal_complete or self._internal_state in {
                _CompositionState.STOPPING,
                _CompositionState.STOPPED,
                _CompositionState.CLOSING,
                _CompositionState.CLOSED,
            }:
                return
            assert event.failure is not None
            failure = ApplicationFailureRecord(
                operation=f"plugin.{event.failure.phase.value}",
                error_type=event.failure.error_type,
                message=event.failure.message,
                fatal=event.failure.fatal,
            )
            self._append_failures((failure,))
            fatal = event.failure.fatal
            if event.instance is not None:
                try:
                    await self._require_broker().revoke(
                        event.instance,
                        "plugin background task failed",
                    )
                except BaseException as error:
                    revoke_failure = ApplicationFailureRecord.from_exception(
                        error,
                        operation="plugin_grant.revoke",
                        fatal=True,
                    )
                    self._append_failures((revoke_failure,))
                    fatal = True
            if fatal:
                if self._bundle.runtime.state is RuntimeState.RUNNING:
                    try:
                        self._bundle.runtime.pause(timeout=None)
                    except BaseException as error:
                        self._append_failures(
                            (
                                ApplicationFailureRecord.from_exception(
                                    error,
                                    operation="runtime.pause_after_plugin_fault",
                                    fatal=True,
                                ),
                            )
                        )
                self._internal_state = _CompositionState.FAILED
                self._public_state = ApplicationState.FAILED
            else:
                self._internal_state = _CompositionState.DEGRADED
                self._public_state = ApplicationState.DEGRADED
            self._publish_snapshot()

    def _supervisor_done(self, task: asyncio.Task[None]) -> None:
        self._supervisor_tasks.discard(task)
        if task.cancelled():
            return
        try:
            error = task.exception()
        except BaseException:
            return
        if error is None:
            return
        failure = ApplicationFailureRecord.from_exception(
            error,
            operation="plugin_fault_supervisor",
            fatal=True,
        )
        self._append_failures((failure,))
        self._internal_state = _CompositionState.FAILED
        self._public_state = ApplicationState.FAILED
        self._publish_snapshot()

    def _build_snapshot(self, runtime_snapshot: RuntimeSnapshot | None = None) -> ApplicationSnapshot:
        return ApplicationSnapshot(
            run_id=self._run_id,
            plan_digest=self._plan.digest,
            state=self._public_state,
            runtime=self._bundle.runtime.snapshot if runtime_snapshot is None else runtime_snapshot,
            plugins=self.plugin_snapshot,
            failures=tuple(self._failures),
            application_thread_id=self._application_thread_id,
        )

    def _publish_snapshot(self, runtime_snapshot: RuntimeSnapshot | None = None) -> None:
        self._snapshot_cache = self._build_snapshot(runtime_snapshot)

    def _reconcile_stable_runtime_state(self, runtime_snapshot: RuntimeSnapshot) -> None:
        """Mirror an out-of-band stable Runtime transition into Application.

        Application lifecycle mutations and this method are all confined to the
        owned asyncio loop.  The Runtime snapshot itself is immutable, so the
        state decision and the subsequently published snapshot share one exact
        point-in-time value without another cross-thread read.
        """

        if runtime_snapshot.run_id != self._run_id:
            raise CompositionStateError("runtime state reconciliation changed run ID")
        if self._public_state in {
            ApplicationState.DEGRADED,
            ApplicationState.FAILED,
            ApplicationState.STOPPED,
            ApplicationState.CLOSED,
        }:
            return
        if self._internal_state not in {
            _CompositionState.READY,
            _CompositionState.RUNNING,
            _CompositionState.PAUSED,
        }:
            return
        if runtime_snapshot.state not in {
            RuntimeState.READY,
            RuntimeState.RUNNING,
            RuntimeState.PAUSED,
        }:
            return
        self._internal_state, self._public_state = _stable_state_for_runtime(runtime_snapshot.state)

    def _append_failures(self, failures: tuple[ApplicationFailureRecord, ...]) -> None:
        self._failures.extend(failures)

    def _require_host(self) -> PluginHost:
        host = self._host
        if host is None:
            raise CompositionStateError("PluginHost has not been composed")
        return host

    def _require_broker(self) -> _ServiceBroker:
        broker = self._broker
        if broker is None:
            raise CompositionStateError("ServiceBroker has not been composed")
        return broker

    def _require_owner_loop(self) -> None:
        try:
            loop = asyncio.get_running_loop()
        except RuntimeError:
            loop = None
        if loop is not self._loop or threading.get_ident() != self._application_thread_id:
            raise CompositionThreadAffinityError(
                "CompositionRoot lifecycle methods must run on the application asyncio loop"
            )

    def _state_error(self, operation: str) -> CompositionStateError:
        return CompositionStateError(
            f"application {operation} is invalid while composition state is {self._internal_state.value}"
        )


def _plan_requests_output(plan: ExecutionPlan) -> bool:
    for instance, record in plan.plugins.items():
        if not isinstance(record, Mapping):
            raise ValueError(f"compiled plugin {instance!r} is not a mapping")
        access = record.get("access")
        if not isinstance(access, Mapping):
            raise ValueError(f"compiled plugin {instance!r} has no immutable access mapping")
        services = access.get("services")
        if not isinstance(services, tuple) or any(type(item) is not str for item in services):
            raise ValueError(f"compiled plugin {instance!r} has malformed service access")
        if RUN_OUTPUT_SERVICE_KEY in services:
            return True
    return False


def _plan_requests_lifecycle(plan: ExecutionPlan) -> bool:
    for instance, record in plan.plugins.items():
        if not isinstance(record, Mapping):
            raise ValueError(f"compiled plugin {instance!r} is not a mapping")
        access = record.get("access")
        if not isinstance(access, Mapping):
            raise ValueError(f"compiled plugin {instance!r} has no immutable access mapping")
        services = access.get("services")
        if not isinstance(services, tuple) or any(type(item) is not str for item in services):
            raise ValueError(f"compiled plugin {instance!r} has malformed service access")
        if RUN_LIFECYCLE_SERVICE_KEY in services:
            return True
    return False


def _accepts_keyword(factory: object, name: str) -> bool:
    """Inspect only the private factory seam; unknown callables fail closed."""

    try:
        signature = inspect.signature(factory)
    except (TypeError, ValueError):
        return factory is ServiceBroker
    return name in signature.parameters or any(
        parameter.kind is inspect.Parameter.VAR_KEYWORD for parameter in signature.parameters.values()
    )


def _broker_revoke_all_at(broker: _ServiceBroker, reason: str, deadline: float | None) -> object:
    revoke_all = broker.revoke_all
    if _accepts_keyword(revoke_all, "deadline"):
        return revoke_all(reason, deadline=deadline)
    return revoke_all(reason)


def _broker_close_at(broker: _ServiceBroker, reason: str, deadline: float | None) -> object:
    close = broker.close
    if _accepts_keyword(close, "deadline"):
        return close(reason, deadline=deadline)
    return close(reason)


def _plan_recording_sources(plan: ExecutionPlan) -> frozenset[RecordingSource]:
    owner = recording_capture_owner(plan)
    return frozenset() if owner is None else frozenset(RecordingSource(source) for source in owner.sources)


def _validate_plan(plan: object) -> None:
    if type(plan) is not ExecutionPlan:
        raise TypeError("open_plan requires an exact immutable ExecutionPlan")
    if plan.schema != "fastsim-execution-plan/2":
        raise ValueError("ExecutionPlan schema is unsupported")
    if type(plan.digest) is not str or _SHA256.fullmatch(plan.digest) is None:
        raise ValueError("ExecutionPlan digest must be a lowercase SHA-256 string")
    actual = content_digest(plan.to_dict(include_digest=False, portable=True))
    if actual != plan.digest:
        raise ValueError("ExecutionPlan digest does not match its portable content")


def _run_id(value: object) -> str:
    if type(value) is not str or not value or len(value) > 256 or "\x00" in value:
        raise TypeError("run_id must be an exact non-empty bounded string")
    return value


def _bundle_services(bundle: object, run_id: str) -> tuple[RuntimeService, ControlService]:
    try:
        runtime = bundle.runtime
        control = bundle.control
        close = bundle.close
    except BaseException as error:
        raise TypeError("runtime bundle does not expose its narrow public services") from error
    if not isinstance(runtime, RuntimeService) or not isinstance(control, ControlService):
        raise TypeError("runtime bundle must expose RuntimeService and root ControlService")
    if not callable(close):
        raise TypeError("runtime bundle close must be callable")
    if runtime.snapshot.run_id != run_id or control.run_id != run_id:
        raise ValueError("runtime bundle services do not share the composition run_id")
    return runtime, control


def _bundle_planning_raw(bundle: object) -> object | None:
    try:
        return getattr(bundle, "planning_raw", None)
    except BaseException as error:
        raise TypeError("runtime bundle planning_raw property cannot be inspected") from error


def _validate_broker(
    broker: object,
    *,
    require_planning_sync: bool,
    require_application_grant: bool = False,
    recording_capture: RecordingCaptureContext | None = None,
    require_terminal: bool = False,
) -> None:
    names = ["grant", "revoke", "revoke_all", "close"]
    if require_planning_sync:
        names.append("synchronize_planning_generation")
    if require_application_grant:
        names.extend(("grant_application", "revoke_application"))
    if require_terminal:
        names.extend(
            (
                "restrict_interfaces_to_terminal_observer",
                "revoke_role_service",
                "revoke_terminal_instance",
            )
        )
    for name in names:
        try:
            value = getattr(broker, name)
        except BaseException as error:
            raise TypeError("service broker does not implement the private grant protocol") from error
        if not callable(value):
            raise TypeError("service broker does not implement the private grant protocol")
    if recording_capture is not None:
        try:
            broker_capture = broker.recording_capture
        except BaseException as error:
            raise TypeError("service broker does not expose its recording capture identity") from error
        if broker_capture is not recording_capture:
            raise ValueError("service broker did not retain the composition-owned recording capture context")


def _select_plugins(plan: ExecutionPlan, registry: _SelectedRegistry) -> tuple[_SelectedPlugin, ...]:
    bindings = tuple(
        sorted(
            (PluginBinding.from_plan(plan, instance) for instance in plan.plugins),
            key=lambda binding: (_ROLE_ORDER[binding.role], binding.instance),
        )
    )
    selected: list[_SelectedPlugin] = []
    for binding in bindings:
        installed = registry.resolve(binding)
        try:
            factory = installed.factory
            provenance = installed.provenance
        except BaseException as error:
            raise TypeError("selected plugin registry returned an invalid factory record") from error
        if not isinstance(factory, PluginFactory) or type(provenance) is not PluginFactoryProvenance:
            raise TypeError("selected plugin registry returned an invalid factory record")
        selected.append(_SelectedPlugin(binding, factory, provenance))
    return tuple(selected)


def _stable_state_for_runtime(runtime_state: RuntimeState) -> tuple[_CompositionState, ApplicationState]:
    if runtime_state is RuntimeState.READY:
        return _CompositionState.READY, ApplicationState.READY
    if runtime_state is RuntimeState.RUNNING:
        return _CompositionState.RUNNING, ApplicationState.RUNNING
    if runtime_state is RuntimeState.PAUSED:
        return _CompositionState.PAUSED, ApplicationState.PAUSED
    raise CompositionStateError(f"runtime did not return a stable application state: {runtime_state.value}")


def _runtime_failure_record(failure: RuntimeFailureRecord | None) -> ApplicationFailureRecord:
    if failure is None or not failure.chain:
        return ApplicationFailureRecord(
            operation="runtime.authority",
            error_type="RuntimeAuthorityFailure",
            message="Runtime authority entered FAILED without a portable failure cause",
            fatal=True,
        )
    primary = failure.chain[0]
    return ApplicationFailureRecord(
        operation=f"runtime.{failure.operation}",
        error_type=primary.error_type,
        message=primary.message,
        fatal=True,
    )


def _runtime_failure_records(failure: RuntimeFailureRecord) -> tuple[ApplicationFailureRecord, ...]:
    """Keep each portable cause within the existing public failure schema."""

    records = [_runtime_failure_record(failure)]
    records.extend(
        ApplicationFailureRecord(
            # Keep the index before the operation so bounded text truncation
            # cannot make different causes' operation labels indistinguishable.
            operation=f"runtime.cause[{index}].{failure.operation}",
            error_type=cause.error_type,
            message=cause.message,
            fatal=True,
        )
        for index, cause in enumerate(failure.chain[1:], 1)
    )
    if failure.chain_truncated:
        records.append(
            ApplicationFailureRecord(
                operation=f"runtime.cause_truncated.{failure.operation}",
                error_type="RuntimeFailureChainTruncated",
                message="Runtime portable failure cause chain was truncated.",
                fatal=True,
            )
        )
    return tuple(records)


def _timeout(value: object | None) -> float | None:
    if value is None:
        return None
    if type(value) not in {int, float}:
        raise TypeError("application lifecycle timeout must be finite and non-negative")
    result = float(value)
    if not math.isfinite(result) or result < 0.0:
        raise ValueError("application lifecycle timeout must be finite and non-negative")
    return result


def _semantic_remaining(deadline: float, cleanup_reserve_s: float) -> float:
    return max(0.0, deadline - time.monotonic() - cleanup_reserve_s)


def _remaining_cleanup_timeout(deadline: float | None, *, cap: float | None = None) -> float | None:
    remaining = None if deadline is None else max(0.0, deadline - time.monotonic())
    if cap is None:
        return remaining
    return cap if remaining is None else min(cap, remaining)


def _stop_reason_for_winner(outcome: RunCompletionOutcome) -> PluginStopReason:
    return {
        RunCompletionOutcome.SUCCEEDED: PluginStopReason.COMPLETED,
        RunCompletionOutcome.FAILED: PluginStopReason.FAILED,
        RunCompletionOutcome.CANCELLED: PluginStopReason.SUPERSEDED,
    }[outcome]


def _stop_reason_for_coordinator(coordinator: RunTerminalCoordinator) -> PluginStopReason:
    if coordinator.fatal_reason is not None:
        return PluginStopReason.FAILED
    winner = coordinator.winner
    return PluginStopReason.RUNTIME_STOPPED if winner is None else _stop_reason_for_winner(winner.outcome)


__all__ = (
    "CompositionRoot",
    "CompositionStateError",
    "CompositionThreadAffinityError",
    "RuntimeBundle",
    "RuntimeBundleFactory",
)
