from __future__ import annotations

import asyncio
import threading
import time
from dataclasses import replace
from types import MappingProxyType, SimpleNamespace

import numpy as np
import pytest

import fastsim.application.composition as composition_implementation
import fastsim.application.ownership as ownership_implementation
from fastsim.api import (
    FinalizerRegistrationRequest,
    FinalizerResult,
    RunCompletionRequest,
    RunOutputPolicy,
    RunOutputValidationReceipt,
    RunTerminalPolicy,
)
from fastsim.api.snapshots import ApplicationState
from fastsim.application.composition import CompositionRoot, CompositionStateError
from fastsim.application.ownership import ApplicationLifecycleError, CleanupOrder, OwnershipLedger
from fastsim.application.services import ServiceBroker
from fastsim.control import (
    ActuatorResource,
    AuthorityActuationPort,
    ChunkExecutionPolicy,
    ChunkStatus,
    ControlAuditHub,
    ControlAuditKind,
    ControlAuthorityDriver,
    ControlChunk,
    ControlChunkExecutor,
    ControlCompletionBoundaryReceipt,
    ControlFrame,
    ControlOperationTicket,
    ControlRunCompletingError,
    ControlService,
    ControlTrack,
    PreemptionPolicy,
    ResourceCapability,
    ResourceGroupId,
    ResourceSet,
    SessionPolicy,
    TerminalPolicy,
    WorldDependencyStamp,
    default_passthrough_registry,
)
from fastsim.control.tickets import ControlRequest
from fastsim.plan import ExecutionPlan, FrozenDict, ResolvedComponent, ScenarioPlan, content_digest, freeze, thaw
from fastsim.plugins import (
    PLUGIN_API_VERSION,
    PluginBinding,
    PluginFactoryDescriptor,
    PluginFactoryProvenance,
    PluginHostState,
    PluginRuntimeContext,
    PluginServiceRevokedError,
    PluginServices,
    PluginStopReason,
)
from fastsim.runtime import (
    BackendTick,
    EntityId,
    ObservationContext,
    ObservationDescriptor,
    ObservationKey,
    RecordingCaptureContext,
    RecordingSource,
    RuntimeEvent,
    RuntimeEventKind,
    RuntimeEventSubscription,
    RuntimeFailureCause,
    RuntimeFailureRecord,
    RuntimeKernel,
    RuntimeOptions,
    RuntimeService,
    RuntimeSnapshot,
    RuntimeState,
)
from fastsim.runtime.participants import (
    AuthorityGenerationEnding,
    AuthorityGenerationStarted,
    AuthorityParticipantClose,
    AuthorityParticipantSpec,
    AuthorityPostCommitDirective,
    AuthorityPrepareContext,
    AuthorityTickCommit,
    AuthorityTickStart,
)


class _InjectedFailure(RuntimeError):
    pass


def test_ownership_ledger_uses_one_absolute_deadline_for_multiple_blocked_closers(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    async def scenario() -> None:
        real_monotonic = time.monotonic
        real_started = real_monotonic()

        def fake_monotonic() -> float:
            return 1000.0 + (real_monotonic() - real_started)

        monkeypatch.setattr(ownership_implementation.time, "monotonic", fake_monotonic)
        ledger = OwnershipLedger()
        never = asyncio.Event()
        entered: list[tuple[str, float | None]] = []

        async def blocked(name: str, deadline: float | None) -> None:
            entered.append((name, deadline))
            await never.wait()

        for name in ("first", "second", "third"):
            ledger.register(
                name,
                CleanupOrder.BROKER_CLOSE,
                lambda deadline, name=name: blocked(name, deadline),
                deadline_aware=True,
            )

        deadline = fake_monotonic() + 0.03
        wall_started = real_monotonic()
        failures = await ledger.close_all(deadline=deadline)
        elapsed = real_monotonic() - wall_started

        assert elapsed < 0.15
        assert entered == [("third", deadline)]
        assert [failure.operation for failure in failures] == ["third", "second", "first"]
        assert all(failure.error_type == "TimeoutError" for failure in failures)
        assert await ledger.close_all(deadline=fake_monotonic() + 1.0) is failures

    asyncio.run(scenario())


class _TraceRuntime(RuntimeService):
    __slots__ = (
        "_event_sequence",
        "_failure",
        "_generation",
        "_run_id",
        "_state",
        "_subscription",
        "_tick",
        "_trace",
    )

    def __init__(self, run_id: str, trace: list[str]) -> None:
        self._run_id = run_id
        self._trace = trace
        self._state = RuntimeState.NEW
        self._tick = 0
        self._generation = 0
        self._failure: RuntimeFailureRecord | None = None
        self._subscription: RuntimeEventSubscription | None = None
        self._event_sequence = 0

    @property
    def state(self) -> RuntimeState:
        return self._state

    @property
    def snapshot(self) -> RuntimeSnapshot:
        return RuntimeSnapshot(
            run_id=self._run_id,
            state=self._state,
            tick=self._tick,
            sim_time_seconds=float(self._tick) * 0.01,
            wall_time_seconds=0.0,
            generation=self._generation,
        )

    @property
    def failure(self) -> RuntimeFailureRecord | None:
        return self._failure

    def subscribe_events(self, capacity: int = 64) -> RuntimeEventSubscription:
        assert self._subscription is None
        self._subscription = RuntimeEventSubscription(capacity)
        return self._subscription

    def emit_authority_failure(self) -> None:
        self._state = RuntimeState.FAILED
        self._failure = RuntimeFailureRecord(
            operation="authority_step",
            chain=(RuntimeFailureCause("FakeAuthorityError", "portable authority failure"),),
        )
        self._event_sequence += 1
        assert self._subscription is not None
        self._subscription._publish(
            RuntimeEvent(
                sequence=self._event_sequence,
                run_id=self._run_id,
                kind=RuntimeEventKind.FAILED,
                state=RuntimeState.FAILED,
                tick=self._tick,
                sim_time_seconds=float(self._tick) * 0.01,
                wall_time_seconds=0.0,
                generation=self._generation,
            )
        )

    def emit_terminal(self, kind: RuntimeEventKind) -> None:
        assert kind in {RuntimeEventKind.STOPPED, RuntimeEventKind.CLOSED}
        self._state = RuntimeState.STOPPED if kind is RuntimeEventKind.STOPPED else RuntimeState.CLOSED
        self._event_sequence += 1
        assert self._subscription is not None
        self._subscription._publish(
            RuntimeEvent(
                sequence=self._event_sequence,
                run_id=self._run_id,
                kind=kind,
                state=self._state,
                tick=self._tick,
                sim_time_seconds=float(self._tick) * 0.01,
                wall_time_seconds=0.0,
                generation=self._generation,
            )
        )

    def emit_participant_pause(self) -> None:
        self._tick += 1
        self._state = RuntimeState.PAUSED
        self._event_sequence += 1
        assert self._subscription is not None
        self._subscription._publish(
            RuntimeEvent(
                sequence=self._event_sequence,
                run_id=self._run_id,
                kind=RuntimeEventKind.PAUSED,
                state=RuntimeState.PAUSED,
                tick=self._tick,
                sim_time_seconds=float(self._tick) * 0.01,
                wall_time_seconds=0.0,
                generation=self._generation,
                details={"reason": "authority_participant", "participant_ids": ("control",)},
            )
        )

    def prepare(self, timeout: float | None = None) -> RuntimeSnapshot:
        del timeout
        self._trace.append("runtime.prepare")
        self._state = RuntimeState.READY
        self._generation = 1
        return self.snapshot

    def start(self, timeout: float | None = None) -> RuntimeSnapshot:
        del timeout
        self._trace.append("runtime.start")
        self._state = RuntimeState.RUNNING
        return self.snapshot

    def pause(self, timeout: float | None = None) -> RuntimeSnapshot:
        del timeout
        self._trace.append("runtime.pause")
        self._state = RuntimeState.PAUSED
        return self.snapshot

    def resume(self, timeout: float | None = None) -> RuntimeSnapshot:
        del timeout
        self._trace.append("runtime.resume")
        self._state = RuntimeState.RUNNING
        return self.snapshot

    def single_step(self, timeout: float | None = None) -> RuntimeSnapshot:
        del timeout
        self._trace.append("runtime.single_step")
        self._tick += 1
        self._state = RuntimeState.PAUSED
        return self.snapshot

    def reset(self, timeout: float | None = None) -> RuntimeSnapshot:
        del timeout
        self._trace.append("runtime.reset")
        previous = self._state
        self._generation += 1
        self._tick = 0
        self._state = RuntimeState.PAUSED if previous is RuntimeState.PAUSED else previous
        return self.snapshot

    def close(self, timeout: float | None = None) -> RuntimeSnapshot:
        del timeout
        self._trace.append("runtime.close")
        self._state = RuntimeState.CLOSED
        return self.snapshot


class _TraceControl(ControlService):
    __slots__ = ("_closed", "_run_id", "_trace")

    def __init__(self, run_id: str, trace: list[str]) -> None:
        self._run_id = run_id
        self._trace = trace
        self._closed = False

    @property
    def run_id(self) -> str:
        return self._run_id

    def start(self, timeout: float | None = None) -> None:
        del timeout
        self._trace.append("control.start")

    def close(self, timeout: float | None = None) -> None:
        del timeout
        self._trace.append("control.close")
        self._closed = True


class _AuditGateControl(_TraceControl):
    def __init__(self, run_id: str, trace: list[str], subscriber_count: int) -> None:
        super().__init__(run_id, trace)
        self._subscriber_count = subscriber_count

    @property
    def audit_subscriber_count(self) -> int:
        return self._subscriber_count


class _FailingPrepareRuntime(_TraceRuntime):
    def prepare(self, timeout: float | None = None) -> RuntimeSnapshot:
        snapshot = super().prepare(timeout)
        raise _InjectedFailure(f"runtime prepare failed at {snapshot.state.value}")


class _FailingStartControl(_TraceControl):
    def start(self, timeout: float | None = None) -> None:
        super().start(timeout)
        raise _InjectedFailure("control start failed")


class _TraceBundle:
    def __init__(
        self,
        run_id: str,
        trace: list[str],
        *,
        fail_close: bool = False,
    ) -> None:
        self.runtime = _TraceRuntime(run_id, trace)
        self.control = _TraceControl(run_id, trace)
        self._trace = trace
        self._fail_close = fail_close

    @property
    def diagnostics(self):
        self._trace.append("bundle.diagnostics")
        return MappingProxyType({"kind": "fake"})

    def close(self, timeout: float | None = None) -> None:
        self.runtime.close(timeout)
        self.control.close(timeout)
        if self._fail_close:
            raise _InjectedFailure("bundle close failed")


class _TickBackend:
    def __init__(self) -> None:
        self.tick = 0
        self.sim_time_seconds = 0.0
        self.closed = False

    def prepare(self, plan: object, *, seed: int) -> BackendTick:
        del plan, seed
        self.tick = 0
        self.sim_time_seconds = 0.0
        return BackendTick(0, 0.0)

    def reset(self, *, seed: int) -> BackendTick:
        del seed
        self.tick = 0
        self.sim_time_seconds = 0.0
        return BackendTick(0, 0.0)

    def step(self) -> BackendTick:
        self.tick += 1
        self.sim_time_seconds = float(self.tick) / 60.0
        return BackendTick(self.tick, self.sim_time_seconds)

    def read_observation(self, entity_id: str, provider_key: str) -> object:
        raise AssertionError(f"unexpected observation read: {entity_id}.{provider_key}")

    def close(self) -> None:
        self.closed = True


class _BlockingSparseObservationProvider:
    descriptor = ObservationDescriptor(
        key=ObservationKey("sensor.sparse"),
        entity_id=EntityId("sensors.test"),
        schema="fastsim.test.sparse@1",
        shape=(1,),
        dtype="int64",
        frame="sensor:test",
    )

    def __init__(self, *, block_tick: int = 2) -> None:
        self._block_tick = block_tick
        self.entered = threading.Event()
        self.release = threading.Event()

    def sample(self, context: ObservationContext) -> object:
        tick = context.sim_tick
        if tick == self._block_tick:
            self.entered.set()
            if not self.release.wait(2.0):
                raise TimeoutError("test did not release sparse observation collection")
        return np.asarray([tick], dtype=np.int64)


class _PauseParticipant:
    def __init__(self, pause_at_tick: int | None) -> None:
        self.pause_at_tick = pause_at_tick

    def prepare(self, context: AuthorityPrepareContext) -> None:
        del context

    def generation_started(self, context: AuthorityGenerationStarted) -> None:
        del context

    def before_physics(self, context: AuthorityTickStart) -> None:
        del context

    def after_commit(self, context: AuthorityTickCommit) -> AuthorityPostCommitDirective | None:
        if context.runtime.tick == self.pause_at_tick:
            return AuthorityPostCommitDirective.PAUSE
        return None

    def generation_ending(self, context: AuthorityGenerationEnding) -> None:
        del context

    def close(self, context: AuthorityParticipantClose) -> None:
        del context


class _ParticipantBundle:
    def __init__(
        self,
        run_id: str,
        trace: list[str],
        plan: ExecutionPlan,
        participant: _PauseParticipant,
    ) -> None:
        self.backend = _TickBackend()
        self.kernel = RuntimeKernel(
            plan,
            self.backend,
            run_id=run_id,
            options=RuntimeOptions(step_pacing_seconds=0.001),
            authority_participants=(AuthorityParticipantSpec("control", 100, participant),),
        )
        self.runtime = RuntimeService(self.kernel)
        self.control = _TraceControl(run_id, trace)

    @property
    def diagnostics(self):
        return MappingProxyType({"kind": "authority-participant-test"})

    def close(self, timeout: float | None = None) -> None:
        self.runtime.close(timeout)
        self.control.close(timeout)


class _LeaseService:
    def __init__(self, instance: str) -> None:
        self.instance = instance
        self.active = True

    @property
    def service_id(self) -> str:
        return "fastsim.test@1"


class _TraceBroker:
    def __init__(
        self,
        trace: list[str],
        *,
        fail_grant: str | None = None,
        fail_revoke_all: bool = False,
        fail_close: bool = False,
    ) -> None:
        self.trace = trace
        self.fail_grant = fail_grant
        self.fail_revoke_all = fail_revoke_all
        self.fail_close = fail_close
        self.services: dict[str, _LeaseService] = {}
        self.revoked: set[str] = set()
        self.planning_generations: list[tuple[int, float | None]] = []
        self.closed_event = asyncio.Event()

    def grant(self, binding: PluginBinding) -> PluginServices:
        self.trace.append(f"grant:{binding.instance}")
        if binding.instance == self.fail_grant:
            raise _InjectedFailure(f"grant failed for {binding.instance}")
        service = _LeaseService(binding.instance)
        self.services[binding.instance] = service
        return PluginServices({"test": service})

    async def revoke(self, instance: str, reason: str = "plugin stopped") -> None:
        del reason
        self.trace.append(f"revoke:{instance}")
        self.revoked.add(instance)
        if instance in self.services:
            self.services[instance].active = False

    async def revoke_all(self, reason: str = "plugin host stopped") -> None:
        del reason
        self.trace.append("broker.revoke_all")
        for instance, service in reversed(tuple(self.services.items())):
            self.revoked.add(instance)
            service.active = False
        if self.fail_revoke_all:
            raise _InjectedFailure("broker revoke failed")

    async def revoke_application(
        self,
        reason: str = "application terminal cleanup",
        *,
        deadline: float | None = None,
    ) -> None:
        del reason, deadline
        self.trace.append("revoke:fastsim.application")

    def synchronize_planning_generation(
        self,
        generation: int,
        timeout: float | None = None,
    ) -> None:
        self.planning_generations.append((generation, timeout))

    async def close(self, reason: str = "service broker closed") -> None:
        del reason
        self.trace.append("broker.close")
        self.closed_event.set()
        if self.fail_close:
            raise _InjectedFailure("broker close failed")


class _TracePlugin:
    def __init__(
        self,
        instance: str,
        trace: list[str],
        fail_phases: frozenset[str],
    ) -> None:
        self.instance = instance
        self.trace = trace
        self.fail_phases = fail_phases
        self.context: PluginRuntimeContext | None = None

    def _record(self, phase: str) -> None:
        self.trace.append(f"{phase}:{self.instance}")
        if phase in self.fail_phases:
            raise _InjectedFailure(f"{phase} failed for {self.instance}")

    async def prepare(self, context: PluginRuntimeContext) -> None:
        self.context = context
        self._record("prepare")

    async def start(self) -> None:
        self._record("start")

    async def stop(self, reason: PluginStopReason) -> None:
        assert reason in {PluginStopReason.FAILED, PluginStopReason.RUNTIME_STOPPED}
        self._record("stop")

    async def close(self) -> None:
        self._record("close")


class _TraceFactory:
    def __init__(
        self,
        plugin_id: str,
        trace: list[str],
        *,
        fail_phases: frozenset[str] = frozenset(),
    ) -> None:
        self._descriptor = PluginFactoryDescriptor(plugin_id, "1.0.0")
        self.trace = trace
        self.fail_phases = fail_phases
        self.instances: list[_TracePlugin] = []

    @property
    def descriptor(self) -> PluginFactoryDescriptor:
        return self._descriptor

    def create(self, binding: PluginBinding) -> _TracePlugin:
        self.trace.append(f"create:{binding.instance}")
        if "create" in self.fail_phases:
            raise _InjectedFailure(f"create failed for {binding.instance}")
        plugin = _TracePlugin(binding.instance, self.trace, self.fail_phases)
        self.instances.append(plugin)
        return plugin


class _BackgroundPlugin(_TracePlugin):
    def __init__(self, instance: str, trace: list[str]) -> None:
        super().__init__(instance, trace, frozenset())
        self.fail_now = asyncio.Event()
        self.sibling_cancelled = asyncio.Event()
        self.tasks: tuple[asyncio.Task[None], ...] = ()

    async def start(self) -> None:
        self._record("start")
        self.tasks = (
            asyncio.create_task(self._failer(), name=f"failer:{self.instance}"),
            asyncio.create_task(self._sibling(), name=f"sibling:{self.instance}"),
        )

    async def _failer(self) -> None:
        await self.fail_now.wait()
        raise _InjectedFailure(f"background failure for {self.instance}")

    async def _sibling(self) -> None:
        try:
            await asyncio.Future()
        finally:
            self.sibling_cancelled.set()


class _BackgroundFactory(_TraceFactory):
    def create(self, binding: PluginBinding) -> _BackgroundPlugin:
        self.trace.append(f"create:{binding.instance}")
        plugin = _BackgroundPlugin(binding.instance, self.trace)
        self.instances.append(plugin)
        return plugin


class _TraceRegistry:
    def __init__(
        self,
        trace: list[str],
        factories: dict[str, _TraceFactory],
        *,
        fail_load: bool = False,
    ) -> None:
        self.trace = trace
        self.factories = factories
        self.fail_load = fail_load

    def load_selected(self, plan: ExecutionPlan) -> None:
        del plan
        self.trace.append("registry.load_selected")
        if self.fail_load:
            raise _InjectedFailure("registry load failed")

    def resolve(self, binding: PluginBinding):
        self.trace.append(f"registry.resolve:{binding.instance}")
        return SimpleNamespace(
            factory=self.factories[binding.instance],
            provenance=_provenance(binding.instance),
        )


def _provenance(instance: str) -> PluginFactoryProvenance:
    normalized = instance.lower()
    return PluginFactoryProvenance(
        distribution=f"fastsim-plugin-{normalized}",
        distribution_version="1.0.0",
        entry_point=f"fastsim.{normalized}",
        entry_point_value=f"fastsim_{normalized}.plugin:create_factory",
        api_version=PLUGIN_API_VERSION,
    )


def _plan(plugins: dict[str, str]) -> ExecutionPlan:
    plugin_values = freeze(
        {
            instance: {
                "access": {"control": {}, "observe": [], "services": []},
                "bindings": {},
                "component": {
                    "identity": f"plugin://test/{instance.lower()}",
                    "manifest_sha256": "a" * 64,
                    "variant": "*",
                    "version": "1.0.0",
                },
                "config": {"private": f"secret-{instance}"},
                "requirements": {
                    "artifacts": {},
                    "control_groups": {},
                    "observation_channels": [],
                    "services": [],
                },
                "role": role,
                "session": {},
            }
            for instance, role in plugins.items()
        }
    )
    assert isinstance(plugin_values, FrozenDict)
    scenario = ScenarioPlan(
        schema="fastsim-scenario-plan/1",
        source=FrozenDict({"authoring_path": "scenario", "kind": "inline"}),
        scene=FrozenDict(),
        behavior=None,
        evaluation=None,
        digest=content_digest(
            {
                "behavior": None,
                "evaluation": None,
                "scene": {},
                "schema": "fastsim-scenario-plan/1",
            }
        ),
    )
    provisional = ExecutionPlan(
        schema="fastsim-execution-plan/2",
        name="composition-test",
        backend="pybullet",
        runtime=FrozenDict(),
        scenario=scenario,
        entities=FrozenDict(),
        control=FrozenDict(),
        plugins=plugin_values,
        components=(),
        provenance=FrozenDict(),
        authoring_sha256="b" * 64,
        effective_sha256="c" * 64,
        digest="0" * 64,
    )
    digest = content_digest(provisional.to_dict(include_digest=False, portable=True))
    return replace(provisional, digest=digest)


def _with_plugin_services(plan: ExecutionPlan, services: dict[str, list[str]]) -> ExecutionPlan:
    values = thaw(plan.plugins)
    for instance, selected in services.items():
        values[instance]["access"]["services"] = list(selected)
        values[instance]["requirements"]["services"] = list(selected)
    provisional = replace(plan, plugins=freeze(values), digest="0" * 64)
    return replace(
        provisional,
        digest=content_digest(provisional.to_dict(include_digest=False, portable=True)),
    )


def _with_recording_sources(
    plan: ExecutionPlan,
    instance: str,
    sources: list[str],
) -> ExecutionPlan:
    values = thaw(plan.plugins)
    values[instance]["requirements"]["recording_sources"] = sorted(sources)
    provisional = replace(plan, plugins=freeze(values), digest="0" * 64)
    return replace(
        provisional,
        digest=content_digest(provisional.to_dict(include_digest=False, portable=True)),
    )


async def _compose(
    plan: ExecutionPlan,
    trace: list[str],
    *,
    broker: _TraceBroker | None = None,
    registry: _TraceRegistry | None = None,
    bundle: _TraceBundle | None = None,
    terminal_policy: RunTerminalPolicy | None = None,
) -> tuple[CompositionRoot, _TraceBundle, _TraceBroker, _TraceRegistry]:
    run_id = "composition-test-run"
    selected_bundle = bundle or _TraceBundle(run_id, trace)
    selected_broker = broker or _TraceBroker(trace)
    factories = {instance: _TraceFactory(f"plugin://test/{instance.lower()}", trace) for instance in plan.plugins}
    selected_registry = registry or _TraceRegistry(trace, factories)

    def bundle_factory(compiled: ExecutionPlan, *, run_id: str):
        assert compiled is plan
        assert run_id == "composition-test-run"
        trace.append("bundle.compose")
        return selected_bundle

    def broker_factory(plan_arg, runtime, control, *, planning_reads):
        assert plan_arg is plan
        assert runtime is selected_bundle.runtime
        assert control is selected_bundle.control
        assert planning_reads is None
        trace.append("broker.create")
        return selected_broker

    open_options: dict[str, object] = {}
    if terminal_policy is not None:
        open_options["terminal_policy"] = terminal_policy
    root = await CompositionRoot.open_plan(
        plan,
        run_id=run_id,
        runtime_bundle_factory=bundle_factory,
        broker_factory=broker_factory,
        registry_factory=lambda: selected_registry,
        **open_options,
    )
    return root, selected_bundle, selected_broker, selected_registry


def test_terminal_policy_deadline_bounds_owned_cleanup_and_reports_failure() -> None:
    async def scenario() -> None:
        trace: list[str] = []

        class BlockingBroker(_TraceBroker):
            async def close(self, reason: str = "service broker closed") -> None:
                del reason
                self.trace.append("broker.close")
                await asyncio.Event().wait()

        root, _, _, _ = await _compose(
            _plan({}),
            trace,
            broker=BlockingBroker(trace),
            terminal_policy=RunTerminalPolicy(
                global_deadline_s=0.03,
                per_consumer_cap_s=0.01,
                cleanup_reserve_s=0.005,
            ),
        )
        await root.prepare()
        started = time.monotonic()
        with pytest.raises(ApplicationLifecycleError) as caught:
            await root.close()
        elapsed = time.monotonic() - started

        assert elapsed < 0.15
        assert tuple(failure.operation for failure in caught.value.failures) == ("service_broker.close",)
        assert caught.value.failures[0].error_type == "TimeoutError"
        assert root.snapshot.state is ApplicationState.FAILED
        assert trace.count("broker.close") == 1

    asyncio.run(scenario())


def test_preflight_is_native_free_and_lifecycle_order_is_exact() -> None:
    async def scenario() -> None:
        trace: list[str] = []
        plan = _plan(
            {
                "zProducer": "control_producer",
                "betaData": "data_consumer",
                "web": "interface",
                "AlphaData": "data_consumer",
                "middleExtension": "extension",
            }
        )
        root, bundle, _, _ = await _compose(plan, trace)
        order = ["AlphaData", "betaData", "web", "middleExtension", "zProducer"]

        assert root.snapshot.state is ApplicationState.NEW
        assert bundle.runtime.state is RuntimeState.NEW
        assert trace == [
            "bundle.compose",
            "bundle.diagnostics",
            "registry.load_selected",
            *(f"registry.resolve:{instance}" for instance in order),
        ]

        trace.clear()
        prepared = await root.prepare()
        assert prepared.state is ApplicationState.READY
        assert trace == [
            "control.start",
            "runtime.prepare",
            "broker.create",
            *(f"grant:{instance}" for instance in order),
            *(f"create:{instance}" for instance in order),
            *(f"prepare:{instance}" for instance in order),
        ]

        trace.clear()
        started = await root.start()
        assert started.state is ApplicationState.RUNNING
        assert trace == [*(f"start:{instance}" for instance in order), "runtime.start"]

        trace.clear()
        stopped = await root.stop()
        assert stopped.state is ApplicationState.STOPPED
        assert stopped.runtime.state is RuntimeState.CLOSED
        assert stopped.plugins is not None
        assert stopped.plugins.state is PluginHostState.CLOSED
        assert trace == [
            *(f"stop:{instance}" for instance in reversed(order)),
            "broker.revoke_all",
            *(f"close:{instance}" for instance in reversed(order)),
            "runtime.close",
            "control.close",
            "broker.close",
        ]

        trace.clear()
        assert (await root.stop()).state is ApplicationState.STOPPED
        assert (await root.close()).state is ApplicationState.CLOSED
        assert (await root.close()).state is ApplicationState.CLOSED
        assert trace == []

    asyncio.run(scenario())


def test_render_apply_runtime_starts_before_replay_plugin() -> None:
    async def scenario() -> None:
        trace: list[str] = []
        plan = _plan({"replay": "control_producer"})
        root, bundle, _, _ = await _compose(plan, trace)
        bundle.render_state_apply = object()

        await root.prepare()
        trace.clear()
        await root.start()

        assert trace == ["runtime.start", "start:replay"]
        await root.close()

    asyncio.run(scenario())


def test_ordered_capture_context_exists_before_bundle_and_identity_is_retained() -> None:
    async def scenario() -> None:
        trace: list[str] = []
        plan = _with_recording_sources(
            _with_plugin_services(
                _plan({"recordA": "data_consumer", "recordB": "data_consumer"}),
                {
                    "recordA": ["event.subscribe", "run.lifecycle"],
                    "recordB": ["run.info"],
                },
            ),
            "recordA",
            ["event.subscribe", "run.lifecycle"],
        )
        received: list[RecordingCaptureContext] = []

        class CaptureBundle(_TraceBundle):
            def __init__(self, run_id: str, capture: RecordingCaptureContext) -> None:
                super().__init__(run_id, trace)
                self.recording_capture = capture

        def bundle_factory(
            compiled: ExecutionPlan,
            *,
            run_id: str,
            recording_capture: RecordingCaptureContext,
        ) -> CaptureBundle:
            assert compiled is plan
            assert recording_capture.run_id == run_id
            assert recording_capture.last_sequence == 0
            assert recording_capture.selected_sources == {
                RecordingSource.LIFECYCLE,
                RecordingSource.PLUGIN_EVENT,
            }
            received.append(recording_capture)
            return CaptureBundle(run_id, recording_capture)

        root = await CompositionRoot.open_plan(
            plan,
            run_id="ordered-capture-run",
            runtime_bundle_factory=bundle_factory,
            registry_factory=lambda: _TraceRegistry(
                trace,
                {instance: _TraceFactory(f"plugin://test/{instance.lower()}", trace) for instance in plan.plugins},
            ),
        )
        assert len(received) == 1
        await root.close()

    asyncio.run(scenario())


def test_multiple_capture_owners_are_rejected_before_runtime_bundle_creation() -> None:
    async def scenario() -> None:
        plan = _with_plugin_services(
            _plan({"recordA": "data_consumer", "recordB": "data_consumer"}),
            {"recordA": ["control.audit"], "recordB": ["run.lifecycle"]},
        )
        plan = _with_recording_sources(plan, "recordA", ["control.audit"])
        plan = _with_recording_sources(plan, "recordB", ["run.lifecycle"])
        bundle_calls = 0

        def forbidden_bundle_factory(compiled: ExecutionPlan, *, run_id: str):
            nonlocal bundle_calls
            del compiled, run_id
            bundle_calls += 1
            raise AssertionError("ambiguous capture must fail before runtime composition")

        with pytest.raises(ValueError, match="multiple ordered recording capture owners"):
            await CompositionRoot.open_plan(
                plan,
                run_id="multiple-capture-owners",
                runtime_bundle_factory=forbidden_bundle_factory,
            )
        assert bundle_calls == 0

    asyncio.run(scenario())


@pytest.mark.parametrize("mode", ["missing", "replacement"])
def test_ordered_capture_rejects_bundle_that_does_not_retain_exact_identity(mode: str) -> None:
    async def scenario() -> None:
        trace: list[str] = []
        plan = _with_recording_sources(
            _with_plugin_services(
                _plan({"record": "data_consumer"}),
                {"record": ["control.audit"]},
            ),
            "record",
            ["control.audit"],
        )

        def bundle_factory(
            compiled: ExecutionPlan,
            *,
            run_id: str,
            recording_capture: RecordingCaptureContext,
        ) -> _TraceBundle:
            del compiled, recording_capture
            bundle = _TraceBundle(run_id, trace)
            if mode == "replacement":
                bundle.recording_capture = RecordingCaptureContext(run_id)
            return bundle

        with pytest.raises(ApplicationLifecycleError, match="open_plan"):
            await CompositionRoot.open_plan(
                plan,
                run_id="ordered-capture-run",
                runtime_bundle_factory=bundle_factory,
                registry_factory=lambda: _TraceRegistry(trace, {}),
            )

    asyncio.run(scenario())


def test_interface_only_ordered_service_preserves_legacy_bundle_factory_signature() -> None:
    async def scenario() -> None:
        trace: list[str] = []
        plan = _with_plugin_services(
            _plan({"web": "interface"}),
            {"web": ["control.audit"]},
        )
        bundle = _TraceBundle("interface-only-run", trace)

        def legacy_factory(compiled: ExecutionPlan, *, run_id: str) -> _TraceBundle:
            assert compiled is plan
            assert run_id == "interface-only-run"
            return bundle

        root = await CompositionRoot.open_plan(
            plan,
            run_id="interface-only-run",
            runtime_bundle_factory=legacy_factory,
            registry_factory=lambda: _TraceRegistry(
                trace,
                {"web": _TraceFactory("plugin://test/web", trace)},
            ),
        )
        await root.close()

    asyncio.run(scenario())


@pytest.mark.parametrize("subscriber_count", [0, 1])
def test_ordered_control_capture_gates_producer_start_until_prepare_subscribes(
    subscriber_count: int,
) -> None:
    async def scenario() -> None:
        trace: list[str] = []
        plan = _with_recording_sources(
            _with_plugin_services(
                _plan({"record": "data_consumer"}),
                {"record": ["control.audit"]},
            ),
            "record",
            ["control.audit"],
        )
        capture_ref: list[RecordingCaptureContext] = []

        def bundle_factory(
            compiled: ExecutionPlan,
            *,
            run_id: str,
            recording_capture: RecordingCaptureContext,
        ) -> _TraceBundle:
            assert compiled is plan
            bundle = _TraceBundle(run_id, trace)
            bundle.control = _AuditGateControl(run_id, trace, subscriber_count)
            bundle.recording_capture = recording_capture
            capture_ref.append(recording_capture)
            return bundle

        broker = _TraceBroker(trace)

        def broker_factory(
            compiled: ExecutionPlan,
            runtime: RuntimeService,
            control: ControlService,
            *,
            planning_reads: object,
            recording_capture: RecordingCaptureContext,
        ) -> _TraceBroker:
            del runtime, control, planning_reads
            assert compiled is plan
            assert recording_capture is capture_ref[0]
            broker.recording_capture = recording_capture
            return broker

        root = await CompositionRoot.open_plan(
            plan,
            run_id="ordered-control-gate",
            runtime_bundle_factory=bundle_factory,
            broker_factory=broker_factory,
            registry_factory=lambda: _TraceRegistry(
                trace,
                {"record": _TraceFactory("plugin://test/record", trace)},
            ),
        )
        await root.prepare()
        if subscriber_count == 0:
            with pytest.raises(ApplicationLifecycleError, match="prepared subscriber"):
                await root.start()
            assert "start:record" not in trace
        else:
            assert (await root.start()).state is ApplicationState.RUNNING
            assert "start:record" in trace
            await root.close()

    asyncio.run(scenario())


def test_unrelated_data_consumer_service_allocates_no_capture_infrastructure(monkeypatch) -> None:
    class ForbiddenCapture:
        def __init__(self, *_: object, **__: object) -> None:
            pytest.fail("unrelated data consumer demand must not allocate RecordingCaptureContext")

    monkeypatch.setattr(composition_implementation, "RecordingCaptureContext", ForbiddenCapture)

    async def scenario() -> None:
        trace: list[str] = []
        plan = _with_plugin_services(
            _plan({"manifestReader": "data_consumer"}),
            {"manifestReader": ["run.manifest"]},
        )
        bundle = _TraceBundle("unrelated-consumer-run", trace)

        def legacy_factory(compiled: ExecutionPlan, *, run_id: str) -> _TraceBundle:
            assert compiled is plan
            assert run_id == "unrelated-consumer-run"
            return bundle

        root = await CompositionRoot.open_plan(
            plan,
            run_id="unrelated-consumer-run",
            runtime_bundle_factory=legacy_factory,
            registry_factory=lambda: _TraceRegistry(
                trace,
                {
                    "manifestReader": _TraceFactory(
                        "plugin://test/manifestreader",
                        trace,
                    )
                },
            ),
        )
        await root.close()

    asyncio.run(scenario())


def test_direct_application_without_planning_opt_in_prepares_without_raw_provider() -> None:
    class _ApplicationBroker(_TraceBroker):
        def grant_application(self, authority):
            self.trace.append("grant:fastsim.application")
            return SimpleNamespace(authority=authority)

    async def scenario() -> None:
        trace: list[str] = []
        plan = _plan({})
        run_id = "composition-test-run"
        bundle = _TraceBundle(run_id, trace)
        broker = _ApplicationBroker(trace)
        registry = _TraceRegistry(trace, {})

        def bundle_factory(compiled, *, run_id, application_planning_reads):
            assert compiled is plan
            assert run_id == "composition-test-run"
            assert application_planning_reads is False
            trace.append("bundle.compose:no-planning")
            return bundle

        def broker_factory(
            compiled,
            runtime,
            control,
            *,
            planning_reads,
            application_enabled,
            application_planning_reads,
        ):
            assert compiled is plan
            assert runtime is bundle.runtime
            assert control is bundle.control
            assert planning_reads is None
            assert application_enabled is True
            assert application_planning_reads is False
            trace.append("broker.create:no-planning")
            return broker

        root = await CompositionRoot.open_plan(
            plan,
            run_id=run_id,
            runtime_bundle_factory=bundle_factory,
            broker_factory=broker_factory,
            registry_factory=lambda: registry,
            application_enabled=True,
            application_planning_reads=False,
        )
        try:
            prepared = await root.prepare()
            assert prepared.state is ApplicationState.READY
            assert "broker.create:no-planning" in trace
            assert "grant:fastsim.application" in trace
        finally:
            await root.close()

    asyncio.run(scenario())


def test_direct_application_planning_opt_in_still_fails_closed_without_raw_provider() -> None:
    async def scenario() -> None:
        trace: list[str] = []
        plan = _plan({})
        bundle = _TraceBundle("composition-test-run", trace)

        def bundle_factory(compiled, *, run_id, application_planning_reads):
            assert compiled is plan
            assert run_id == "composition-test-run"
            assert application_planning_reads is True
            return bundle

        def forbidden_broker_factory(*args, **kwargs):
            raise AssertionError((args, kwargs))

        root = await CompositionRoot.open_plan(
            plan,
            run_id="composition-test-run",
            runtime_bundle_factory=bundle_factory,
            broker_factory=forbidden_broker_factory,
            registry_factory=lambda: _TraceRegistry(trace, {}),
            application_enabled=True,
            application_planning_reads=True,
        )
        with pytest.raises(ApplicationLifecycleError, match="exposed no raw provider"):
            await root.prepare()
        assert root.snapshot.state is ApplicationState.FAILED
        assert trace.count("runtime.close") == 1

    asyncio.run(scenario())


def test_composition_rejects_execution_plan_1_before_opening_a_runtime_bundle() -> None:
    async def scenario() -> None:
        candidate = replace(_plan({}), schema="fastsim-execution-plan/1", digest="")
        legacy = replace(
            candidate,
            digest=content_digest(candidate.to_dict(include_digest=False, portable=True)),
        )
        calls = 0

        def forbidden_bundle_factory(plan: ExecutionPlan, *, run_id: str):
            nonlocal calls
            del plan, run_id
            calls += 1
            raise AssertionError("legacy Plan reached runtime composition")

        with pytest.raises(ValueError, match="ExecutionPlan schema is unsupported"):
            await CompositionRoot.open_plan(legacy, runtime_bundle_factory=forbidden_bundle_factory)
        assert calls == 0

    asyncio.run(scenario())


def test_r1_plugin_context_does_not_expose_scenario_or_scenario_service() -> None:
    async def scenario() -> None:
        trace: list[str] = []
        root, _, _, registry = await _compose(_plan({"web": "interface"}), trace)
        try:
            await root.prepare()
            context = registry.factories["web"].instances[0].context
            assert context is not None
            assert not hasattr(context, "scenario")
            assert not hasattr(context, "scenario_plan")
            assert tuple(context.services) == ("test",)
            assert all("scenario" not in service_id.casefold() for service_id in context.services)
        finally:
            await root.close()

    asyncio.run(scenario())


def test_pause_preserves_world_plugins_and_grants_for_debug() -> None:
    async def scenario() -> None:
        trace: list[str] = []
        root, _, broker, _ = await _compose(_plan({"web": "interface"}), trace)
        await root.start()
        service = broker.services["web"]
        trace.clear()

        paused = await root.pause()
        assert paused.state is ApplicationState.PAUSED
        assert paused.runtime.state is RuntimeState.PAUSED
        assert paused.plugins is not None and paused.plugins.state is PluginHostState.STARTED
        assert service.active
        assert trace == ["runtime.pause"]

        stepped = await root.single_step()
        assert stepped.state is ApplicationState.PAUSED
        assert stepped.runtime.tick == 1
        reset = await root.reset()
        assert reset.runtime.generation == 2
        assert reset.runtime.tick == 0
        assert broker.planning_generations == []
        resumed = await root.resume()
        assert resumed.state is ApplicationState.RUNNING
        assert service.active
        assert "broker.revoke_all" not in trace
        await root.close()

    asyncio.run(scenario())


def test_participant_pause_reconciles_application_state_and_stale_event_cannot_undo_resume() -> None:
    async def wait_for_cached_state(root: CompositionRoot, state: ApplicationState) -> None:
        for _ in range(200):
            if root.snapshot.state is state:
                return
            await asyncio.sleep(0.001)
        pytest.fail(f"application cache did not reach {state.value!r}")

    async def scenario() -> None:
        trace: list[str] = []
        root, bundle, _, _ = await _compose(_plan({}), trace)
        try:
            await root.start()

            bundle.runtime.emit_participant_pause()
            await wait_for_cached_state(root, ApplicationState.PAUSED)
            paused = root.snapshot
            assert paused.state is ApplicationState.PAUSED
            assert paused.runtime.state is RuntimeState.PAUSED
            assert root._internal_state.value == "paused"

            resumed = await root.resume()
            assert resumed.state is ApplicationState.RUNNING
            assert resumed.runtime.state is RuntimeState.RUNNING

            # Repeat the adversarial ordering where the application resumes before
            # its monitor consumes the participant's PAUSED event.  A stale event
            # must reconcile from the live Runtime snapshot rather than overwrite
            # the newer RUNNING state carried by resume().
            for _ in range(64):
                bundle.runtime.emit_participant_pause()
                resumed = await root.resume()
                assert resumed.state is ApplicationState.RUNNING
                assert resumed.runtime.state is RuntimeState.RUNNING
            await asyncio.sleep(0.02)
            current = await root.snapshot_async()
            assert current.state is ApplicationState.RUNNING
            assert current.runtime.state is RuntimeState.RUNNING
            assert root._internal_state.value == "running"
        finally:
            await root.close()

    asyncio.run(scenario())


def test_real_authority_participant_pause_is_visible_and_resumable_at_composition_boundary() -> None:
    async def scenario() -> None:
        trace: list[str] = []
        plan = _plan({})
        participant = _PauseParticipant(pause_at_tick=1)
        bundle = _ParticipantBundle("composition-test-run", trace, plan, participant)
        root, _, _, _ = await _compose(plan, trace, bundle=bundle)  # type: ignore[arg-type]
        try:
            await root.start()
            for _ in range(200):
                if root.snapshot.state is ApplicationState.PAUSED:
                    break
                await asyncio.sleep(0.001)
            else:
                pytest.fail("real authority-participant pause did not reach the application cache")

            paused = root.snapshot
            assert paused.state is ApplicationState.PAUSED
            assert paused.runtime.state is RuntimeState.PAUSED
            assert paused.runtime.tick == 1
            assert bundle.backend.tick == 1

            participant.pause_at_tick = None
            resumed = await root.resume()
            assert resumed.state is ApplicationState.RUNNING
            assert resumed.runtime.state is RuntimeState.RUNNING
        finally:
            await root.close()
        assert bundle.backend.closed

    asyncio.run(scenario())


def test_committed_state_is_atomic_while_a_sparse_observation_is_being_collected() -> None:
    async def scenario() -> None:
        trace: list[str] = []
        base = _plan({})
        provisional = replace(
            base,
            runtime=freeze(
                {
                    "physics_hz": 60.0,
                    "rate_policy": "exact",
                    "seed": 7,
                    "sensor_hz": {"sensor.sparse": 30.0},
                }
            ),
            digest="0" * 64,
        )
        plan = replace(
            provisional,
            digest=content_digest(provisional.to_dict(include_digest=False, portable=True)),
        )
        participant = _PauseParticipant(pause_at_tick=None)
        bundle = _ParticipantBundle("composition-test-run", trace, plan, participant)
        provider = _BlockingSparseObservationProvider()
        bundle.kernel.observations.register(provider)
        root, _, _, _ = await _compose(plan, trace, bundle=bundle)  # type: ignore[arg-type]
        try:
            await root.start()
            entered = await asyncio.to_thread(provider.entered.wait, 1.0)
            assert entered, "60 Hz authority never entered the scheduled 30 Hz tick-2 collection window"

            states = await asyncio.gather(*(root.committed_state_async() for _ in range(32)))
            assert {(world.generation, world.sim_tick) for world, _ in states} == {(1, 1)}
            assert all(
                (world.run_id, world.generation, world.sim_tick, world.sim_time_s)
                == (observation.run_id, observation.generation, observation.sim_tick, observation.sim_time_s)
                for world, observation in states
            )

            provider.release.set()
            await asyncio.to_thread(bundle.kernel.wait_for_tick, 4, 1.0)
            await root.pause()
            await root.reset()
            world, observation = await root.committed_state_async()
            assert (world.generation, world.sim_tick, world.sim_time_s) == (2, 0, 0.0)
            assert (observation.generation, observation.sim_tick, observation.sim_time_s) == (2, 0, 0.0)
        finally:
            provider.release.set()
            await root.close()

        world, observation = bundle.runtime.committed_state  # type: ignore[attr-defined]
        assert (world.generation, world.sim_tick) == (2, 0)
        assert (observation.generation, observation.sim_tick) == (2, 0)

    asyncio.run(scenario())


def test_preflight_failure_cleans_bundle_without_allocating_broker_or_native_prepare() -> None:
    async def scenario() -> None:
        trace: list[str] = []
        plan = _plan({"web": "interface"})
        broker = _TraceBroker(trace)
        registry = _TraceRegistry(trace, {}, fail_load=True)
        with pytest.raises(ApplicationLifecycleError) as caught:
            await _compose(plan, trace, broker=broker, registry=registry)

        assert caught.value.failures[0].operation == "compose.preflight"
        assert caught.value.__cause__ is caught.value.__context__ is None
        assert "control.start" not in trace
        assert "runtime.prepare" not in trace
        assert "broker.revoke_all" not in trace
        assert "broker.close" not in trace
        assert trace[-2:] == ["runtime.close", "control.close"]

    asyncio.run(scenario())


@pytest.mark.parametrize("failure_phase", ("create", "prepare", "start"))
def test_plugin_startup_partial_failure_releases_every_layer(failure_phase: str) -> None:
    async def scenario() -> None:
        trace: list[str] = []
        plan = _plan({"alpha": "extension", "beta": "extension"})
        run_id = "composition-test-run"
        bundle = _TraceBundle(run_id, trace)
        broker = _TraceBroker(trace)
        factories = {
            "alpha": _TraceFactory("plugin://test/alpha", trace),
            "beta": _TraceFactory(
                "plugin://test/beta",
                trace,
                fail_phases=frozenset({failure_phase}),
            ),
        }
        registry = _TraceRegistry(trace, factories)

        root = await CompositionRoot.open_plan(
            plan,
            run_id=run_id,
            runtime_bundle_factory=lambda plan, *, run_id: bundle,
            broker_factory=lambda plan, runtime, control, *, planning_reads: broker,
            registry_factory=lambda: registry,
        )
        with pytest.raises(ApplicationLifecycleError):
            await root.start()

        assert root.snapshot.state is ApplicationState.FAILED
        assert bundle.runtime.state is RuntimeState.CLOSED
        assert trace.count("broker.revoke_all") == 1
        assert trace.count("runtime.close") == 1
        assert trace.count("control.close") == 1
        assert trace.count("broker.close") == 1
        assert trace.index("broker.revoke_all") < trace.index("runtime.close") < trace.index("broker.close")

    asyncio.run(scenario())


@pytest.mark.parametrize("failure_boundary", ("control.start", "runtime.prepare", "broker.grant"))
def test_prepare_boundary_failure_runs_complete_terminal_ledger(failure_boundary: str) -> None:
    async def scenario() -> None:
        trace: list[str] = []
        plan = _plan({"alpha": "extension"})
        run_id = "composition-test-run"
        bundle = _TraceBundle(run_id, trace)
        broker = _TraceBroker(trace, fail_grant="alpha" if failure_boundary == "broker.grant" else None)
        if failure_boundary == "control.start":
            bundle.control = _FailingStartControl(run_id, trace)
        elif failure_boundary == "runtime.prepare":
            bundle.runtime = _FailingPrepareRuntime(run_id, trace)
        registry = _TraceRegistry(
            trace,
            {"alpha": _TraceFactory("plugin://test/alpha", trace)},
        )
        root = await CompositionRoot.open_plan(
            plan,
            run_id=run_id,
            runtime_bundle_factory=lambda plan, *, run_id: bundle,
            broker_factory=lambda plan, runtime, control, *, planning_reads: broker,
            registry_factory=lambda: registry,
        )

        with pytest.raises(ApplicationLifecycleError) as caught:
            await root.prepare()
        assert caught.value.failures[0].operation == "prepare"
        assert root.snapshot.state is ApplicationState.FAILED
        assert root.snapshot.runtime.state is RuntimeState.CLOSED
        broker_was_created = failure_boundary == "broker.grant"
        assert trace.count("broker.revoke_all") == int(broker_was_created)
        assert trace.count("runtime.close") == 1
        assert trace.count("control.close") == 1
        assert trace.count("broker.close") == int(broker_was_created)
        if broker_was_created:
            assert trace.index("broker.revoke_all") < trace.index("runtime.close") < trace.index("broker.close")

    asyncio.run(scenario())


def test_every_terminal_failure_is_aggregated_and_no_closer_is_repeated() -> None:
    async def scenario() -> None:
        trace: list[str] = []
        plan = _plan({"closeFail": "extension", "stopFail": "extension"})
        run_id = "composition-test-run"
        bundle = _TraceBundle(run_id, trace, fail_close=True)
        broker = _TraceBroker(trace, fail_revoke_all=True, fail_close=True)
        factories = {
            "closeFail": _TraceFactory(
                "plugin://test/closefail",
                trace,
                fail_phases=frozenset({"close"}),
            ),
            "stopFail": _TraceFactory(
                "plugin://test/stopfail",
                trace,
                fail_phases=frozenset({"stop"}),
            ),
        }
        registry = _TraceRegistry(trace, factories)
        root = await CompositionRoot.open_plan(
            plan,
            run_id=run_id,
            runtime_bundle_factory=lambda plan, *, run_id: bundle,
            broker_factory=lambda plan, runtime, control, *, planning_reads: broker,
            registry_factory=lambda: registry,
        )
        await root.start()
        trace.clear()

        with pytest.raises(ApplicationLifecycleError) as caught:
            await root.stop()
        assert tuple(failure.operation for failure in caught.value.failures) == (
            "plugin_host.stop",
            "plugin_grants.revoke",
            "plugin_host.close",
            "runtime_bundle.close",
            "service_broker.close",
        )
        assert trace.index("broker.revoke_all") < trace.index("runtime.close") < trace.index("broker.close")
        terminal_trace = tuple(trace)

        with pytest.raises(ApplicationLifecycleError):
            await root.close()
        assert tuple(trace) == terminal_trace
        for marker in ("broker.revoke_all", "runtime.close", "control.close", "broker.close"):
            assert trace.count(marker) == 1

    asyncio.run(scenario())


def test_concurrent_terminal_calls_have_one_cleanup_owner() -> None:
    async def scenario() -> None:
        trace: list[str] = []
        root, _, _, _ = await _compose(_plan({"web": "interface"}), trace)
        await root.start()
        trace.clear()

        await asyncio.gather(root.stop(), root.stop(), root.close())
        assert root.snapshot.state is ApplicationState.CLOSED
        for marker in (
            "stop:web",
            "broker.revoke_all",
            "close:web",
            "runtime.close",
            "control.close",
            "broker.close",
        ):
            assert trace.count(marker) == 1

    asyncio.run(scenario())


@pytest.mark.parametrize(
    ("failed_role", "expected_state", "expected_runtime_state"),
    (
        ("interface", ApplicationState.DEGRADED, RuntimeState.RUNNING),
        ("extension", ApplicationState.FAILED, RuntimeState.PAUSED),
    ),
)
def test_background_fault_revokes_only_failed_instance_and_applies_role_policy(
    failed_role: str,
    expected_state: ApplicationState,
    expected_runtime_state: RuntimeState,
) -> None:
    async def scenario() -> None:
        trace: list[str] = []
        plan = _plan({"broken": failed_role, "healthy": "interface"})
        run_id = "composition-test-run"
        bundle = _TraceBundle(run_id, trace)
        broker = _TraceBroker(trace)
        factories = {instance: _BackgroundFactory(f"plugin://test/{instance}", trace) for instance in plan.plugins}
        registry = _TraceRegistry(trace, factories)
        root = await CompositionRoot.open_plan(
            plan,
            run_id=run_id,
            runtime_bundle_factory=lambda plan, *, run_id: bundle,
            broker_factory=lambda plan, runtime, control, *, planning_reads: broker,
            registry_factory=lambda: registry,
        )
        await root.start()
        broken = factories["broken"].instances[0]
        healthy = factories["healthy"].instances[0]
        assert isinstance(broken, _BackgroundPlugin)
        assert isinstance(healthy, _BackgroundPlugin)

        broken.fail_now.set()
        await asyncio.wait_for(broken.sibling_cancelled.wait(), timeout=1.0)
        snapshot = await root.snapshot_async()
        for _ in range(100):
            instances = {} if snapshot.plugins is None else {item.instance: item for item in snapshot.plugins.instances}
            if (
                snapshot.state is expected_state
                and "broken" in broker.revoked
                and instances.get("broken") is not None
                and instances["broken"].active_task_count == 0
            ):
                break
            await asyncio.sleep(0)
            snapshot = await root.snapshot_async()
        else:
            pytest.fail("failed plugin instance did not become quiescent within 100 loop turns")

        assert snapshot.state is expected_state
        assert snapshot.runtime.state is expected_runtime_state
        assert broker.services["broken"].active is False
        assert broker.services["healthy"].active is True
        assert broken.sibling_cancelled.is_set()
        assert not healthy.sibling_cancelled.is_set()
        assert snapshot.plugins is not None
        instances = {item.instance: item for item in snapshot.plugins.instances}
        assert instances["broken"].active_task_count == 0
        assert instances["healthy"].active_task_count == 2
        assert trace.count("revoke:broken") == 1
        assert "revoke:healthy" not in trace
        if failed_role == "interface":
            assert "runtime.pause" not in trace
        else:
            assert trace.count("runtime.pause") == 1
            with pytest.raises(CompositionStateError):
                await root.resume()

        await root.close()
        assert healthy.sibling_cancelled.is_set()

    asyncio.run(scenario())


def test_async_runtime_authority_failure_triggers_exact_terminal_cleanup_without_residual_work() -> None:
    before_workers = {
        thread.ident
        for thread in threading.enumerate()
        if thread.name.startswith("asyncio") and thread.ident is not None
    }

    async def scenario() -> None:
        trace: list[str] = []
        root, bundle, broker, _ = await _compose(
            _plan({"consumer": "data_consumer", "web": "interface"}),
            trace,
        )
        await root.start()
        trace.clear()

        bundle.runtime.emit_authority_failure()
        await asyncio.wait_for(broker.closed_event.wait(), timeout=1.0)
        snapshot = await root.snapshot_async()
        for _ in range(200):
            if snapshot.state is ApplicationState.FAILED and snapshot.runtime.state is RuntimeState.CLOSED:
                break
            await asyncio.sleep(0)
            snapshot = await root.snapshot_async()
        else:
            pytest.fail("Runtime authority failure was not supervised within 200 application-loop turns")

        assert snapshot.failures[0].operation == "runtime.authority_step"
        assert snapshot.failures[0].error_type == "FakeAuthorityError"
        assert snapshot.failures[0].message == "portable authority failure"
        assert snapshot.plugins is not None
        assert snapshot.plugins.state is PluginHostState.CLOSED
        assert broker.revoked == {"consumer", "web"}
        assert trace == [
            "stop:web",
            "stop:consumer",
            "broker.revoke_all",
            "close:web",
            "close:consumer",
            "runtime.close",
            "control.close",
            "broker.close",
        ]

        for _ in range(200):
            await asyncio.sleep(0)
            residual = {
                task.get_name()
                for task in asyncio.all_tasks()
                if task is not asyncio.current_task() and not task.done() and task.get_name().startswith("fastsim-")
            }
            if not residual:
                break
        assert residual == set()

        terminal_trace = tuple(trace)
        assert (await root.stop()).state is ApplicationState.FAILED
        assert (await root.close()).state is ApplicationState.CLOSED
        assert tuple(trace) == terminal_trace

    asyncio.run(scenario())
    after_workers = {
        thread.ident
        for thread in threading.enumerate()
        if thread.name.startswith("asyncio") and thread.ident is not None
    }
    assert after_workers <= before_workers


@pytest.mark.parametrize("monitor_first", [False, True])
@pytest.mark.parametrize("chain_truncated", [False, True])
def test_terminal_cleanup_latches_runtime_cause_chain_despite_plugin_close_race(
    monitor_first: bool, chain_truncated: bool
) -> None:
    from fastsim.plugins.events import PluginEventKind, PluginFailureRecord, PluginHostEvent, PluginLifecyclePhase

    async def scenario() -> None:
        trace: list[str] = []
        root, bundle, broker, _ = await _compose(_plan({}), trace)
        await root.start()
        trace.clear()

        if not monitor_first:
            # Both tasks legally queue ahead of the runtime monitor's fault
            # supervisor. Closing stops that monitor before it can report.
            await root._lifecycle_lock.acquire()
            plugin_failure = PluginFailureRecord(
                None, None, PluginLifecyclePhase.TASK, "PluginTaskError", "observation subscription is closed", True
            )
            plugin_event = PluginHostEvent(
                root.run_id, root.plan_digest, 1, time.monotonic_ns(),
                PluginEventKind.PLUGIN_TASK_FAILED, PluginLifecyclePhase.TASK, threading.get_ident(),
                None, None, None, None, None, None, plugin_failure,
            )
            plugin_task = asyncio.create_task(root._supervise_plugin_fault(plugin_event))
            close_task = asyncio.create_task(root.close())
            await asyncio.sleep(0)

        bundle.runtime.emit_authority_failure()
        bundle.runtime._failure = RuntimeFailureRecord(
            "authority_step",
            (
                RuntimeFailureCause("RuntimeStepError", "step wrapper"),
                RuntimeFailureCause("NativeBackendError", "original native cause"),
                RuntimeFailureCause("ValueError", "invalid geometry"),
            ),
            chain_truncated=chain_truncated,
        )
        if monitor_first:
            await asyncio.wait_for(broker.closed_event.wait(), timeout=1)
        else:
            async def wait_for_supervisor() -> None:
                while not root._supervisor_tasks:
                    await asyncio.sleep(0.001)

            try:
                await asyncio.wait_for(wait_for_supervisor(), timeout=1)
            finally:
                root._lifecycle_lock.release()
            await asyncio.gather(plugin_task, close_task)

        for _ in range(200):
            if not root._supervisor_tasks:
                break
            await asyncio.sleep(0.001)
        assert not root._supervisor_tasks
        snapshot = await root.snapshot_async()
        records = tuple(failure for failure in snapshot.failures if failure.operation.startswith("runtime."))
        assert [(record.operation, record.error_type, record.message) for record in records[:3]] == [
            ("runtime.authority_step", "RuntimeStepError", "step wrapper"),
            ("runtime.cause[1].authority_step", "NativeBackendError", "original native cause"),
            ("runtime.cause[2].authority_step", "ValueError", "invalid geometry"),
        ]
        assert all(record.fatal for record in records)
        assert len(records) == (4 if chain_truncated else 3)
        if chain_truncated:
            assert records[-1].operation == "runtime.cause_truncated.authority_step"
            assert records[-1].error_type == "RuntimeFailureChainTruncated"
        if not monitor_first:
            assert snapshot.failures[0].operation == "plugin.task"
            assert snapshot.failures[0].message == "observation subscription is closed"
        for marker in ("runtime.close", "control.close", "broker.close"):
            assert trace.count(marker) == 1
        failures_before_repeat = snapshot.failures
        trace_before_repeat = tuple(trace)
        assert (await root.close()).failures == failures_before_repeat
        assert (await root.close()).failures == failures_before_repeat
        assert tuple(trace) == trace_before_repeat

    asyncio.run(scenario())


def test_latched_runtime_causes_keep_public_text_bounds_and_distinct_labels() -> None:
    failure = RuntimeFailureRecord(
        "long_operation_" * 20,
        (
            RuntimeFailureCause("OuterError", "outer"),
            RuntimeFailureCause("NativeError" * 30, "native message " * 400),
            RuntimeFailureCause("ValueError", "inner"),
        ),
    )
    records = composition_implementation._runtime_failure_records(failure)
    assert len(records) == 3
    assert records[1].operation.startswith("runtime.cause[1].")
    assert records[2].operation.startswith("runtime.cause[2].")
    assert len({record.operation for record in records}) == 3
    assert all(len(record.operation) <= 128 for record in records)
    assert all(len(record.error_type) <= 128 for record in records)
    assert all(len(record.message) <= 1024 for record in records)
    assert records[1].message.endswith("…")


def test_normal_close_wakes_runtime_monitor_and_leaves_no_residual_work() -> None:
    before_workers = {
        thread.ident
        for thread in threading.enumerate()
        if thread.name.startswith("asyncio") and thread.ident is not None
    }

    async def scenario() -> None:
        trace: list[str] = []
        root, bundle, _, _ = await _compose(_plan({}), trace)
        subscription = bundle.runtime._subscription
        assert subscription is not None and not subscription.closed

        snapshot = await root.close()

        assert snapshot.failures == ()
        assert subscription.closed
        await asyncio.sleep(0)
        residual = {
            task.get_name()
            for task in asyncio.all_tasks()
            if task is not asyncio.current_task() and not task.done() and task.get_name().startswith("fastsim-")
        }
        assert residual == set()

    asyncio.run(scenario())
    after_workers = {
        thread.ident
        for thread in threading.enumerate()
        if thread.name.startswith("asyncio") and thread.ident is not None
    }
    assert after_workers <= before_workers


@pytest.mark.parametrize("terminal_kind", (RuntimeEventKind.STOPPED, RuntimeEventKind.CLOSED))
def test_unexpected_runtime_terminal_event_is_fatal_and_fully_cleaned(
    terminal_kind: RuntimeEventKind,
) -> None:
    async def scenario() -> None:
        trace: list[str] = []
        root, bundle, broker, _ = await _compose(_plan({}), trace)
        await root.start()
        trace.clear()

        bundle.runtime.emit_terminal(terminal_kind)
        await asyncio.wait_for(broker.closed_event.wait(), timeout=1.0)
        snapshot = await root.snapshot_async()

        assert snapshot.state is ApplicationState.FAILED
        assert snapshot.runtime.state is RuntimeState.CLOSED
        assert snapshot.failures[0].operation == "runtime.event_stream"
        assert snapshot.failures[0].error_type == "UnexpectedRuntimeTermination"
        assert terminal_kind.value in snapshot.failures[0].message
        assert trace == [
            "broker.revoke_all",
            "runtime.close",
            "control.close",
            "broker.close",
        ]

        terminal_trace = tuple(trace)
        assert (await root.close()).state is ApplicationState.CLOSED
        assert tuple(trace) == terminal_trace

    asyncio.run(scenario())


def _output_plan() -> ExecutionPlan:
    provisional = _plan({"record": "data_consumer"})
    plugins = thaw(provisional.plugins)
    plugins["record"]["access"]["services"] = ["run.output"]
    plugins["record"]["requirements"]["services"] = ["run.output"]
    component = ResolvedComponent(
        requested="plugin://test/record",
        identity="plugin://test/record",
        version="1.0.0",
        kind="plugin",
        manifest_sha256="a" * 64,
        manifest_source="<run-output-wiring-test>",
        variant="*",
        capabilities=(),
        requires=(),
        semantics=freeze({"plugin": {}}),
        defaults=FrozenDict(),
        config_schema=FrozenDict(),
        resources=(),
    )
    candidate = replace(provisional, plugins=freeze(plugins), components=(component,), digest="0" * 64)
    return replace(candidate, digest=content_digest(candidate.to_dict(include_digest=False, portable=True)))


def test_run_output_policy_is_preflighted_and_wired_to_a_real_broker(tmp_path) -> None:
    async def scenario() -> None:
        plan = _output_plan()
        bundle_calls = 0

        def forbidden_bundle_factory(compiled: ExecutionPlan, *, run_id: str):
            nonlocal bundle_calls
            del compiled, run_id
            bundle_calls += 1
            raise AssertionError("runtime composition must not start without output policy")

        with pytest.raises(ValueError, match="trusted deployment RunOutputPolicy"):
            await CompositionRoot.open_plan(
                plan,
                run_id="composition-test-run",
                runtime_bundle_factory=forbidden_bundle_factory,
            )
        assert bundle_calls == 0

        trace: list[str] = []
        bundle = _TraceBundle("composition-test-run", trace)
        bundle.runtime = RuntimeService(RuntimeKernel(plan, _TickBackend(), run_id="composition-test-run"))
        registry = _TraceRegistry(trace, {"record": _TraceFactory("plugin://test/record", trace)})
        captured: list[ServiceBroker] = []

        def bundle_factory(compiled: ExecutionPlan, *, run_id: str):
            assert compiled is plan
            assert run_id == "composition-test-run"
            return bundle

        def broker_factory(compiled, runtime, control, *, planning_reads, output_manager):
            broker = ServiceBroker(
                compiled,
                runtime,
                control,
                planning_reads=planning_reads,
                output_manager=output_manager,
            )
            captured.append(broker)
            return broker

        policy = RunOutputPolicy(tmp_path)
        root = await CompositionRoot.open_plan(
            plan,
            run_id="composition-test-run",
            runtime_bundle_factory=bundle_factory,
            broker_factory=broker_factory,
            registry_factory=lambda: registry,
            output_policy=policy,
        )
        try:
            await root.prepare()
            assert len(captured) == 1
            plugin = registry.factories["record"].instances[0]
            assert plugin.context is not None
            output = plugin.context.services.require("run.output")
            transaction = output.begin_primary(
                "record.fsr",
                "fastsim-recording/1",
                "composition-attempt-1",
            )
            lease = transaction.open_stream()
            worker_errors: list[BaseException] = []

            def write_recording() -> None:
                try:
                    lease.handoff_to_worker(threading.get_ident())
                    lease.write(memoryview(b"fastsim-recording"))
                    lease.flush()
                    lease.close()
                except BaseException as error:
                    worker_errors.append(error)

            worker = threading.Thread(target=write_recording, name="record-writer")
            worker.start()
            worker.join(timeout=1.0)
            assert not worker.is_alive()
            assert worker_errors == []
            transaction.seal(lease)
            readback = transaction.open_readback()
            validation_receipts: list[RunOutputValidationReceipt] = []

            def validate_recording() -> None:
                try:
                    readback.handoff_to_worker(threading.get_ident())
                    buffer = bytearray(readback.size_bytes)
                    count = readback.readinto(memoryview(buffer))
                    assert count == len(buffer)
                    assert readback.readinto(memoryview(bytearray(1))) == 0
                    readback.close()
                    validation_receipts.append(
                        RunOutputValidationReceipt(
                            validator_schema="composition-validator/1",
                            validation_profile="structural-container",
                            integrity="structural",
                            validated_bytes=count,
                            content_sha256=None,
                            footer_identity="composition-footer-v1",
                        )
                    )
                except BaseException as error:
                    worker_errors.append(error)

            validator = threading.Thread(target=validate_recording, name="record-validator")
            validator.start()
            validator.join(timeout=1.0)
            assert not validator.is_alive()
            assert worker_errors == []
            transaction.confirm_validation(readback, validation_receipts[0])
            receipt = transaction.commit()
            assert receipt.logical_name == "record.fsr"
            assert receipt.bytes_written == len(b"fastsim-recording")
            assert receipt.integrity == "structural"
            assert receipt.sha256 is None
            assert (tmp_path / "record.fsr").read_bytes() == b"fastsim-recording"
        finally:
            await root.close(timeout=1.0)
            policy.close()

    asyncio.run(scenario())


@pytest.mark.parametrize("fail_after_successful_finalizer", (False, True))
def test_completion_request_runs_boundary_cut_finalizer_and_outcome_vertical(
    fail_after_successful_finalizer: bool,
) -> None:
    async def scenario() -> None:
        trace: list[str] = []
        plan = _with_recording_sources(
            _with_plugin_services(
                _plan({"record": "data_consumer"}),
                {"record": ["run.lifecycle"]},
            ),
            "record",
            ["run.lifecycle"],
        )
        component = ResolvedComponent(
            requested="plugin://test/record",
            identity="plugin://test/record",
            version="1.0.0",
            kind="plugin",
            manifest_sha256="a" * 64,
            manifest_source="<terminal-vertical-test>",
            variant="*",
            capabilities=(),
            requires=(),
            semantics=freeze({"plugin": {}}),
            defaults=FrozenDict(),
            config_schema=FrozenDict(),
            resources=(),
        )
        provisional = replace(plan, components=(component,), digest="0" * 64)
        plan = replace(
            provisional,
            digest=content_digest(provisional.to_dict(include_digest=False, portable=True)),
        )

        class TerminalControl(ControlService):
            __slots__ = ("_run_id", "_runtime")

            def __init__(self, runtime: RuntimeService, run_id: str) -> None:
                self._runtime = runtime
                self._run_id = run_id

            @property
            def run_id(self) -> str:
                return self._run_id

            @property
            def audit_sequence(self) -> int:
                return 0

            @property
            def audit_subscriber_count(self) -> int:
                return 0

            def start(self, timeout: float | None = None) -> None:
                del timeout

            def request_completion_boundary(self):
                committed = self._runtime.committed_tick
                assert committed is not None
                receipt = ControlCompletionBoundaryReceipt(
                    run_id=self._run_id,
                    generation=committed.generation,
                    sim_tick=committed.sim_tick,
                    sim_time_s=committed.sim_time_s,
                    queued_cancelled=0,
                    active_cancelled=0,
                    held_resource_count=0,
                    terminal_result_count=0,
                    last_audit_sequence=0,
                )
                operation = ControlOperationTicket("test.completion")
                operation._succeed(receipt)
                return ControlRequest.completed(operation, "test.completion")

            def close(self, timeout: float | None = None) -> None:
                del timeout

        class Bundle:
            def __init__(self, run_id: str, capture: RecordingCaptureContext) -> None:
                self.backend = _TickBackend()
                self.kernel = RuntimeKernel(
                    plan,
                    self.backend,
                    run_id=run_id,
                    options=RuntimeOptions(step_pacing_seconds=1.0),
                    record_sequence_allocator=capture.allocator_for(RecordingSource.LIFECYCLE),
                )
                self.runtime = RuntimeService(self.kernel)
                self.control = TerminalControl(self.runtime, run_id)
                self.recording_capture = capture

            @property
            def diagnostics(self):
                return MappingProxyType({"kind": "terminal-vertical"})

            def close(self, timeout: float | None = None) -> None:
                self.runtime.close(timeout)
                self.control.close(timeout)

        class RecordPlugin:
            def __init__(self) -> None:
                self.lifecycle = None
                self.finalizer = None

            async def prepare(self, context: PluginRuntimeContext) -> None:
                self.lifecycle = context.services.require("run.lifecycle")
                self.finalizer = self.lifecycle.register_finalizer(FinalizerRegistrationRequest("record", True, 1.0))

            async def start(self) -> None:
                receipt = self.lifecycle.request_completion(
                    RunCompletionRequest("done", "succeeded", "TASK_COMPLETED", {})
                )
                assert receipt.won

            async def stop(self, reason: PluginStopReason) -> None:
                trace.append(f"stop:{reason.value}")
                self.finalizer.complete(FinalizerResult("record", "succeeded", "OUTPUT_COMMITTED", {}))
                if fail_after_successful_finalizer:
                    raise RuntimeError("record stop failed after committing its finalizer result")

            async def close(self) -> None:
                trace.append("close:record")

        class RecordFactory:
            descriptor = PluginFactoryDescriptor("plugin://test/record", "1.0.0")

            def create(self, binding: PluginBinding) -> RecordPlugin:
                del binding
                return RecordPlugin()

        capture_ref: list[RecordingCaptureContext] = []

        def bundle_factory(
            compiled: ExecutionPlan,
            *,
            run_id: str,
            recording_capture: RecordingCaptureContext,
        ) -> Bundle:
            assert compiled is plan
            capture_ref.append(recording_capture)
            return Bundle(run_id, recording_capture)

        root = await CompositionRoot.open_plan(
            plan,
            run_id="terminal-vertical-run",
            runtime_bundle_factory=bundle_factory,
            registry_factory=lambda: _TraceRegistry(
                trace,
                {"record": RecordFactory()},
            ),
        )
        await root.start()
        for _ in range(200):
            if root.snapshot.state in {ApplicationState.STOPPED, ApplicationState.FAILED}:
                break
            await asyncio.sleep(0.005)
        assert root.snapshot.state is (
            ApplicationState.FAILED if fail_after_successful_finalizer else ApplicationState.STOPPED
        )
        coordinator = root._terminal_coordinator
        assert coordinator is not None
        completion = coordinator.snapshot()
        assert completion.terminal_cut is not None
        assert completion.terminal_cut.record_sequence > 0
        assert not capture_ref[0].is_selected(RecordingSource.OBSERVATION)
        assert completion.terminal_cut.observation_sequence == 0
        assert completion.final_outcome is not None
        assert completion.final_outcome.outcome.value == ("failed" if fail_after_successful_finalizer else "succeeded")
        if fail_after_successful_finalizer:
            assert completion.final_outcome.source == "runtime_core"
            assert completion.final_outcome.reason_code == "DATA_CONSUMER_STOP_FAILED"
        assert trace[-2:] == ["stop:completed", "close:record"]
        cut_event = next(
            event
            for event in root._bundle.runtime.event_history
            if event.kind is RuntimeEventKind.TERMINAL_SEMANTIC_CUT
        )
        assert set(cut_event.details) == {
            "last_record_sequence",
            "last_lifecycle_sequence",
            "last_control_audit_sequence",
            "last_plugin_event_sequence",
            "last_observation_sequence",
                "last_media_sequence",
                "last_fluid_audit_sequence",
                "last_render_state_sequence",
            }
        assert cut_event.details["last_observation_sequence"] == 0
        assert cut_event.details["last_media_sequence"] == 0
        assert cut_event.details["last_fluid_audit_sequence"] == 0
        if fail_after_successful_finalizer:
            with pytest.raises(ApplicationLifecycleError):
                await root.close()
        else:
            await root.close()

    asyncio.run(scenario())


def test_terminal_semantic_cut_fences_the_last_fluid_audit_sequence() -> None:
    capture = RecordingCaptureContext(
        "fluid-terminal",
        (RecordingSource.FLUID_AUDIT, RecordingSource.LIFECYCLE),
    )
    for _ in range(3):
        capture.next_sequence()
    published: list[dict[str, object]] = []

    class Runtime:
        _last_event_sequence = 8
        _last_observation_recording_sequence = 0

        def _publish_application_event(self, kind, details):
            assert kind is RuntimeEventKind.TERMINAL_SEMANTIC_CUT
            published.append(dict(details))
            return SimpleNamespace(sequence=9, record_sequence=capture.next_sequence())

    root = object.__new__(CompositionRoot)
    root._bundle = SimpleNamespace(
        runtime=Runtime(),
        control=SimpleNamespace(audit_sequence=0),
        media=None,
        fluid_audit_sequence=3,
    )
    root._recording_capture = capture
    root._run_id = "fluid-terminal"
    root._broker = SimpleNamespace(event_sequence=0)

    cut = root._publish_terminal_cut(SimpleNamespace())

    assert cut.record_sequence == 4
    assert cut.fluid_audit_sequence == 3
    assert published == [
        {
            "last_record_sequence": 4,
            "last_lifecycle_sequence": 9,
            "last_control_audit_sequence": 0,
            "last_plugin_event_sequence": 0,
            "last_observation_sequence": 0,
                "last_media_sequence": 0,
                "last_fluid_audit_sequence": 3,
                "last_render_state_sequence": 0,
            }
    ]


@pytest.mark.parametrize("fail_final_outcome_publish", (False, True))
def test_real_control_completion_drains_priority_pause_barrier_at_one_committed_tick(
    fail_final_outcome_publish: bool,
) -> None:
    async def scenario() -> None:
        run_id = "terminal-real-control-run"
        arm = ActuatorResource(EntityId("robots.droid"), ResourceGroupId("arm"))
        trace: list[str] = []
        plan = _with_recording_sources(
            _with_plugin_services(
                _plan(
                    {
                        "record": "data_consumer",
                        "terminal_ui": "interface",
                        "extension": "extension",
                        "driver": "control_producer",
                    }
                ),
                {
                    "record": ["run.lifecycle", "event.publish"],
                    "terminal_ui": ["run.lifecycle", "event.publish"],
                    "extension": ["event.publish"],
                },
            ),
            "record",
            ["run.lifecycle"],
        )
        provisional_control = replace(
            plan,
            control=freeze({"default_robot": None, "precedence": []}),
            digest="0" * 64,
        )
        plan = replace(
            provisional_control,
            digest=content_digest(provisional_control.to_dict(include_digest=False, portable=True)),
        )
        components = tuple(
            ResolvedComponent(
                requested=f"plugin://test/{instance}",
                identity=f"plugin://test/{instance}",
                version="1.0.0",
                kind="plugin",
                manifest_sha256="a" * 64,
                manifest_source=f"<terminal-{instance}-test>",
                variant="*",
                capabilities=(),
                requires=(),
                semantics=freeze({"plugin": {}}),
                defaults=FrozenDict(),
                config_schema=FrozenDict(),
                resources=(),
            )
            for instance in ("record", "terminal_ui", "extension", "driver")
        )
        provisional = replace(plan, components=components, digest="0" * 64)
        plan = replace(
            provisional,
            digest=content_digest(provisional.to_dict(include_digest=False, portable=True)),
        )

        class GatedBackend:
            def __init__(self) -> None:
                self.tick = 0
                self.sim_time_s = 0.0
                self.step_count = 0
                self.step_entered = threading.Event()
                self.step_release = threading.Event()

            def prepare(self, compiled: object, *, seed: int) -> BackendTick:
                del compiled, seed
                return BackendTick(0, 0.0)

            def reset(self, *, seed: int) -> BackendTick:
                del seed
                self.tick = 0
                self.sim_time_s = 0.0
                return BackendTick(0, 0.0)

            def step(self) -> BackendTick:
                self.step_entered.set()
                if not self.step_release.wait(2.0):
                    raise TimeoutError("test did not release the in-flight physics tick")
                self.step_count += 1
                self.tick += 1
                self.sim_time_s = self.tick * 0.01
                return BackendTick(self.tick, self.sim_time_s)

            def read_observation(self, entity_id: str, provider_key: str) -> object:
                raise AssertionError((entity_id, provider_key))

            def close(self) -> None:
                return None

        class DependencyProvider:
            def current(self, *, generation: int, scopes: tuple[str, ...]) -> WorldDependencyStamp:
                return WorldDependencyStamp(
                    generation,
                    "scene-static",
                    "collision-static",
                    tuple((scope, f"revision-{scope}") for scope in scopes),
                )

        class CapabilityProvider:
            @property
            def resources(self) -> tuple[ActuatorResource, ...]:
                return (arm,)

            def resolve(self, resource: ActuatorResource) -> ResourceCapability:
                assert resource == arm
                return ResourceCapability(
                    resource=arm,
                    command_spaces=frozenset({"joint.position@1"}),
                    controllers=frozenset({"joint.passthrough@1"}),
                    max_command_rate_hz=100.0,
                    axis_units={"joint.position@1": {"joint1": frozenset({"rad"})}},
                    ordered_axes={"joint.position@1": ("joint1",)},
                )

        class Actuation(AuthorityActuationPort):
            def __init__(self) -> None:
                self.frames = []
                self.terminals: list[tuple[ResourceSet, TerminalPolicy]] = []

            def apply_control(self, frame) -> None:
                self.frames.append(frame)

            def apply_terminal(self, resources: ResourceSet, policy: TerminalPolicy) -> None:
                self.terminals.append((resources, policy))

            def controller_converged(self, controller, resource) -> bool:
                del controller, resource
                return False

        class ObservedControl(ControlService):
            def __init__(self, executor: ControlChunkExecutor) -> None:
                super().__init__(executor)
                self.completion_outer = None

            def request_completion_boundary(self):
                outer = super().request_completion_boundary()
                self.completion_outer = outer
                return outer

        class ObservedRuntime(RuntimeService):
            __slots__ = ("final_outcome_attempts",)

            def __init__(self, kernel: RuntimeKernel) -> None:
                super().__init__(kernel)
                self.final_outcome_attempts = 0

            def _publish_application_event(self, kind, details):
                if kind is RuntimeEventKind.FINAL_OUTCOME:
                    self.final_outcome_attempts += 1
                    if fail_final_outcome_publish:
                        raise RuntimeError("injected final outcome publication failure")
                return super()._publish_application_event(kind, details)

        class Bundle:
            def __init__(self, capture: RecordingCaptureContext) -> None:
                self.backend = GatedBackend()
                self.actuation = Actuation()
                self.audit_hub = ControlAuditHub()
                holder: dict[str, RuntimeKernel] = {}
                self.completion_command_submitted = threading.Event()

                def submit_authority(command, **kwargs):
                    ticket = holder["kernel"].submit_authority(command, **kwargs)
                    if command.operation == "control.completion_boundary":
                        self.completion_command_submitted.set()
                    return ticket

                self.executor = ControlChunkExecutor(
                    run_id,
                    controller_registry=default_passthrough_registry(),
                    dependency_provider=DependencyProvider(),
                    capability_provider=CapabilityProvider(),
                    authority_submitter=submit_authority,
                    audit_hub=self.audit_hub,
                )
                self.kernel = RuntimeKernel(
                    plan,
                    self.backend,
                    run_id=run_id,
                    options=RuntimeOptions(
                        mailbox_batch_limit=1,
                        step_pacing_seconds=None,
                    ),
                    authority_participants=(ControlAuthorityDriver(self.executor, self.actuation).participant_spec(),),
                    record_sequence_allocator=capture.allocator_for(RecordingSource.LIFECYCLE),
                )
                holder["kernel"] = self.kernel
                self.runtime = ObservedRuntime(self.kernel)
                self.control = ObservedControl(self.executor)
                self.recording_capture = capture

            @property
            def diagnostics(self):
                return MappingProxyType({"kind": "real-control-terminal-vertical"})

            def close(self, timeout: float | None = None) -> None:
                self.runtime.close(timeout)
                self.control.close(timeout)

        class MarkerCommand:
            def __init__(self, name: str) -> None:
                self.operation = f"tests.{name}"
                self.name = name

            def execute(self, backend: object, context: RuntimeSnapshot) -> None:
                del backend
                trace.append(f"marker:{self.name}:tick{context.tick}")

        class DriverPlugin:
            async def prepare(self, context: PluginRuntimeContext) -> None:
                del context

            async def start(self) -> None:
                trace.append("driver:start")

            async def stop(self, reason: PluginStopReason) -> None:
                trace.append(f"driver:stop:{reason.value}")

            async def close(self) -> None:
                trace.append("driver:close")

        class DriverFactory:
            descriptor = PluginFactoryDescriptor("plugin://test/driver", "1.0.0")

            def create(self, binding: PluginBinding) -> DriverPlugin:
                del binding
                return DriverPlugin()

        class ExtensionPlugin:
            def __init__(self) -> None:
                self.publisher = None

            async def prepare(self, context: PluginRuntimeContext) -> None:
                self.publisher = context.services.require("event.publish")

            async def start(self) -> None:
                trace.append("extension:start")

            async def stop(self, reason: PluginStopReason) -> None:
                trace.append(f"extension:stop:{reason.value}")
                self.publisher.publish("terminal", {"phase": "extension.stop"})

            async def close(self) -> None:
                trace.append("extension:close")

        class ExtensionFactory:
            descriptor = PluginFactoryDescriptor("plugin://test/extension", "1.0.0")

            def create(self, binding: PluginBinding) -> ExtensionPlugin:
                del binding
                return ExtensionPlugin()

        class InterfacePlugin:
            def __init__(self) -> None:
                self.lifecycle = None
                self.publisher = None
                self.observed_outcome = None

            async def prepare(self, context: PluginRuntimeContext) -> None:
                self.lifecycle = context.services.require("run.lifecycle")
                self.publisher = context.services.require("event.publish")

            async def start(self) -> None:
                trace.append("interface:start")

            async def stop(self, reason: PluginStopReason) -> None:
                trace.append(f"interface:stop:{reason.value}")
                with pytest.raises(PluginServiceRevokedError):
                    self.publisher.publish("too-late", {})
                with pytest.raises(PluginServiceRevokedError, match="read-only"):
                    self.lifecycle.request_completion(RunCompletionRequest("too-late", "cancelled", "UI_CANCELLED"))
                self.observed_outcome = self.lifecycle.snapshot.final_outcome

            async def close(self) -> None:
                trace.append("interface:close")

        class InterfaceFactory:
            descriptor = PluginFactoryDescriptor("plugin://test/terminal_ui", "1.0.0")

            def __init__(self) -> None:
                self.plugin: InterfacePlugin | None = None

            def create(self, binding: PluginBinding) -> InterfacePlugin:
                del binding
                self.plugin = InterfacePlugin()
                return self.plugin

        class RecordPlugin:
            def __init__(self) -> None:
                self.lifecycle = None
                self.finalizer = None
                self.publisher = None

            async def prepare(self, context: PluginRuntimeContext) -> None:
                self.lifecycle = context.services.require("run.lifecycle")
                self.publisher = context.services.require("event.publish")
                self.finalizer = self.lifecycle.register_finalizer(FinalizerRegistrationRequest("record", True, 1.0))

            async def start(self) -> None:
                trace.append("record:start")

            async def stop(self, reason: PluginStopReason) -> None:
                trace.append(f"record:stop:{reason.value}")
                with pytest.raises(PluginServiceRevokedError):
                    self.publisher.publish("too-late", {})
                self.finalizer.complete(FinalizerResult("record", "succeeded", "OUTPUT_COMMITTED"))

            async def close(self) -> None:
                trace.append("record:close")

        class RecordFactory:
            descriptor = PluginFactoryDescriptor("plugin://test/record", "1.0.0")

            def __init__(self) -> None:
                self.plugin: RecordPlugin | None = None

            def create(self, binding: PluginBinding) -> RecordPlugin:
                del binding
                self.plugin = RecordPlugin()
                return self.plugin

        record_factory = RecordFactory()
        interface_factory = InterfaceFactory()
        bundles: list[Bundle] = []

        def bundle_factory(
            compiled: ExecutionPlan,
            *,
            run_id: str,
            recording_capture: RecordingCaptureContext,
            application_planning_reads: bool,
        ) -> Bundle:
            assert compiled is plan
            assert run_id == "terminal-real-control-run"
            assert not application_planning_reads
            bundle = Bundle(recording_capture)
            bundles.append(bundle)
            return bundle

        root = await CompositionRoot.open_plan(
            plan,
            run_id=run_id,
            runtime_bundle_factory=bundle_factory,
            registry_factory=lambda: _TraceRegistry(
                trace,
                {
                    "record": record_factory,
                    "terminal_ui": interface_factory,
                    "extension": ExtensionFactory(),
                    "driver": DriverFactory(),
                },
            ),
            application_enabled=True,
        )
        bundle = bundles[0]
        gate_errors: list[BaseException] = []
        releaser: threading.Thread | None = None
        audit = bundle.audit_hub.subscribe(256, 16 * 1024 * 1024)
        try:
            await root.prepare()
            application = await root.application_services_async()
            assert application.control is not None
            bound = bundle.control.bind_session_factory(
                SessionPolicy(
                    principal_id="test:driver",
                    source_id="driver",
                    allowed_resources=ResourceSet((arm,)),
                    observation_channels=(),
                    precedence_tier=0,
                )
            )
            session = bound.open_session()
            context = session.observe(timeout=1.0)

            def chunk(chunk_id: str) -> ControlChunk:
                return ControlChunk(
                    run_id=run_id,
                    chunk_id=chunk_id,
                    session_id=session.session_id,
                    generation=context.generation,
                    dependency=context.dependency,
                    observation=context.observation_ref,
                    tracks=(
                        ControlTrack(
                            track_id="arm",
                            resource=arm,
                            controller="joint.passthrough@1",
                            command_space="joint.position@1",
                            frames=(
                                ControlFrame(0.0, ("joint1",), (0.1,), ("rad",)),
                                ControlFrame(10.0, ("joint1",), (0.9,), ("rad",)),
                            ),
                        ),
                    ),
                    execution=ChunkExecutionPolicy(
                        preemption=PreemptionPolicy.DENY,
                        terminal=TerminalPolicy.ZERO,
                    ),
                )

            active = session.submit(chunk("active"))
            queued = session.submit(chunk("queued"))
            active.wait_admitted(1.0)
            queued.wait_admitted(1.0)

            await root.start()
            assert bundle.backend.step_entered.wait(1.0)
            first_marker = bundle.kernel.submit_authority(MarkerCommand("before-completion-1"))
            second_marker = bundle.kernel.submit_authority(MarkerCommand("before-completion-2"))

            record_plugin = record_factory.plugin
            assert record_plugin is not None and record_plugin.lifecycle is not None
            admitted = record_plugin.lifecycle.request_completion(
                RunCompletionRequest("done", "succeeded", "TASK_COMPLETED")
            )
            assert admitted.won

            broker = root._broker
            assert isinstance(broker, ServiceBroker)

            def release_after_gate() -> None:
                try:
                    if not bundle.executor._completion_requested.wait(1.0):
                        raise TimeoutError("control completion gate did not close")
                    application_record = broker._application_record
                    assert application_record is not None
                    assert not application_record.token.active
                    with pytest.raises(PluginServiceRevokedError):
                        asyncio.run(application.control.open_session(1.0))
                    with pytest.raises(ControlRunCompletingError, match=r"^RUN_COMPLETING$"):
                        bound.open_session()
                    # Exercise the explicit mailbox ordering path. If physics is
                    # released at gate publication alone, after_commit may settle
                    # the outcome before coordination submits, legitimately
                    # eliminating this command. That fast path is covered by
                    # test_completion_operation_is_published_before_gate_can_win_success_race.
                    if not bundle.completion_command_submitted.wait(1.0):
                        raise TimeoutError("completion authority command was not submitted")
                except BaseException as error:
                    gate_errors.append(error)
                finally:
                    bundle.backend.step_release.set()

            releaser = threading.Thread(target=release_after_gate, name="terminal-gate-releaser")
            releaser.start()
            for _ in range(400):
                if root.snapshot.state in {ApplicationState.STOPPED, ApplicationState.FAILED}:
                    break
                await asyncio.sleep(0.005)
            releaser.join(1.0)
            assert not releaser.is_alive()
            assert not gate_errors
            expected_state = ApplicationState.FAILED if fail_final_outcome_publish else ApplicationState.STOPPED
            assert root.snapshot.state is expected_state
            terminal_stops = [
                item
                for item in trace
                if item.startswith(("driver:stop", "extension:stop", "record:stop", "interface:stop"))
            ]
            assert terminal_stops == [
                "driver:stop:completed",
                "extension:stop:completed",
                "record:stop:completed",
                f"interface:stop:{'failed' if fail_final_outcome_publish else 'completed'}",
            ]
            interface_plugin = interface_factory.plugin
            assert interface_plugin is not None
            assert interface_plugin.observed_outcome["outcome"] == (
                "failed" if fail_final_outcome_publish else "succeeded"
            )
            coordinator = root._terminal_coordinator
            assert coordinator is not None and coordinator.final_outcome is not None
            if fail_final_outcome_publish:
                assert coordinator.final_outcome.reason_code == "FINAL_OUTCOME_EVENT_FAILED"
                assert coordinator.final_outcome.source == "runtime_core"
            assert bundle.runtime.final_outcome_attempts == 1
            final_markers = [
                event for event in bundle.kernel.event_history if event.kind is RuntimeEventKind.FINAL_OUTCOME
            ]
            assert len(final_markers) == (0 if fail_final_outcome_publish else 1)

            first_marker.result(0.0)
            second_marker.result(0.0)
            marker_trace = [item for item in trace if item.startswith("marker:")]
            assert marker_trace == [
                "marker:before-completion-1:tick1",
                "marker:before-completion-2:tick1",
            ], marker_trace

            outer = bundle.control.completion_outer
            assert outer is not None
            operation = outer.result(0.0)
            receipt = operation.result(0.0)
            committed = bundle.runtime.committed_tick
            assert committed is not None
            assert (
                (receipt.generation, receipt.sim_tick, receipt.sim_time_s)
                == (
                    committed.generation,
                    committed.sim_tick,
                    committed.sim_time_s,
                )
                == (1, 1, 0.01)
            )
            assert bundle.backend.step_count == 1
            assert active.wait_result(0.0).status is ChunkStatus.CANCELLED
            assert queued.wait_result(0.0).status is ChunkStatus.CANCELLED
            assert active.wait_result(0.0).finished_tick == queued.wait_result(0.0).finished_tick == 1
            assert receipt.active_cancelled == receipt.queued_cancelled == 1
            assert receipt.terminal_result_count == 2
            assert len(bundle.actuation.terminals) == 1

            accepted = {
                event.details["operation"]: event.details["submission_sequence"]
                for event in bundle.kernel.event_history
                if event.kind is RuntimeEventKind.COMMAND_ACCEPTED
                and event.details.get("operation")
                in {
                    "tests.before-completion-1",
                    "tests.before-completion-2",
                    "control.completion_boundary",
                    "pause",
                }
            }
            assert accepted["tests.before-completion-1"] < accepted["tests.before-completion-2"]
            completion_mailbox_sequences = {
                key: value for key, value in accepted.items() if key in {"control.completion_boundary", "pause"}
            }
            # The admission gate and pause barrier linearize together under
            # Runtime's pause lock.  Coordination may publish the Control
            # mutation on either side of the pause ticket: an earlier mutation
            # is drained by the barrier, while a later one executes after the
            # Runtime is paused.  Both orders retain the same committed cut.
            assert set(completion_mailbox_sequences) == {"control.completion_boundary", "pause"}
            assert accepted["tests.before-completion-2"] < min(completion_mailbox_sequences.values())
            paused = [event for event in bundle.kernel.event_history if event.kind is RuntimeEventKind.PAUSED]
            assert paused and paused[0].tick == 1
            assert paused[0].details == {
                "reason": "authority_participant",
                "participant_ids": ("fastsim.control",),
            }

            completion_snapshot = coordinator.snapshot()
            cut = completion_snapshot.terminal_cut
            assert cut is not None
            assert cut.run_id == run_id
            assert not bundle.recording_capture.is_selected(RecordingSource.OBSERVATION)
            assert cut.observation_sequence == 0
            assert cut.control_audit_sequence == receipt.last_audit_sequence
            application_record = broker._application_record
            assert application_record is not None
            assert not application_record.token.active
            cut_events = [
                event for event in bundle.kernel.event_history if event.kind is RuntimeEventKind.TERMINAL_SEMANTIC_CUT
            ]
            assert len(cut_events) == 1
            assert cut.lifecycle_sequence == cut_events[0].sequence
            assert cut.record_sequence == cut_events[0].record_sequence

            audit_items = []
            while not audit_items or audit_items[-1].sequence < receipt.last_audit_sequence:
                audit_items.append(audit.get(1.0))
            results = [item.payload.chunk_id for item in audit_items if item.kind is ControlAuditKind.CHUNK_RESULT]
            cancellations = [
                item.payload.chunk_id
                for item in audit_items
                if item.kind is ControlAuditKind.CONTROL_EVENT and item.payload.kind.value == "chunk_cancelled"
            ]
            assert results[-2:] == ["active", "queued"]
            assert cancellations[-2:] == ["active", "queued"]
            assert audit_items[-1].sequence == receipt.last_audit_sequence
        finally:
            bundle.backend.step_release.set()
            if releaser is not None:
                releaser.join(1.0)
            audit.close()
            if fail_final_outcome_publish:
                with pytest.raises(ApplicationLifecycleError):
                    await root.close()
            else:
                await root.close()

    asyncio.run(scenario())


def test_output_policy_without_service_demand_allocates_no_output_manager(
    tmp_path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    async def scenario() -> None:
        plan = _plan({})
        trace: list[str] = []
        bundle = _TraceBundle("composition-test-run", trace)
        policy = RunOutputPolicy(tmp_path)

        def forbidden_manager(*args, **kwargs):
            raise AssertionError((args, kwargs))

        monkeypatch.setattr("fastsim.application.composition.RunOutputManager", forbidden_manager)
        root = await CompositionRoot.open_plan(
            plan,
            run_id="composition-test-run",
            runtime_bundle_factory=lambda compiled, *, run_id: bundle,
            registry_factory=lambda: _TraceRegistry(trace, {}),
            output_policy=policy,
        )
        try:
            assert root.snapshot.state is ApplicationState.NEW
        finally:
            await root.close(timeout=1.0)
            policy.close()

    asyncio.run(scenario())
