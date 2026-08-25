from __future__ import annotations

import asyncio
import hashlib
import threading
from dataclasses import replace
from types import MappingProxyType, SimpleNamespace

import pytest

import fastsim.application.composition as composition_implementation
from fastsim.api import RunOutputPolicy, RunOutputValidationReceipt
from fastsim.api.snapshots import ApplicationState
from fastsim.application.composition import CompositionRoot, CompositionStateError
from fastsim.application.ownership import ApplicationLifecycleError
from fastsim.application.services import ServiceBroker
from fastsim.control import ControlService
from fastsim.plan import ExecutionPlan, FrozenDict, ResolvedComponent, ScenarioPlan, content_digest, freeze, thaw
from fastsim.plugins import (
    PLUGIN_API_VERSION,
    PluginBinding,
    PluginFactoryDescriptor,
    PluginFactoryProvenance,
    PluginHostState,
    PluginRuntimeContext,
    PluginServices,
    PluginStopReason,
)
from fastsim.runtime import (
    BackendTick,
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


async def _compose(
    plan: ExecutionPlan,
    trace: list[str],
    *,
    broker: _TraceBroker | None = None,
    registry: _TraceRegistry | None = None,
    bundle: _TraceBundle | None = None,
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

    root = await CompositionRoot.open_plan(
        plan,
        run_id=run_id,
        runtime_bundle_factory=bundle_factory,
        broker_factory=broker_factory,
        registry_factory=lambda: selected_registry,
    )
    return root, selected_bundle, selected_broker, selected_registry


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


def test_ordered_capture_context_exists_before_bundle_and_identity_is_retained() -> None:
    async def scenario() -> None:
        trace: list[str] = []
        plan = _with_plugin_services(
            _plan({"recordA": "data_consumer", "recordB": "data_consumer"}),
            {"recordA": ["event.subscribe"], "recordB": ["run.lifecycle"]},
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


@pytest.mark.parametrize("mode", ["missing", "replacement"])
def test_ordered_capture_rejects_bundle_that_does_not_retain_exact_identity(mode: str) -> None:
    async def scenario() -> None:
        trace: list[str] = []
        plan = _with_plugin_services(
            _plan({"record": "data_consumer"}),
            {"record": ["control.audit"]},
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
        plan = _with_plugin_services(
            _plan({"record": "data_consumer"}),
            {"record": ["control.audit"]},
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

        await asyncio.sleep(0)
        residual = {
            task.get_name()
            for task in asyncio.all_tasks()
            if task is not asyncio.current_task() and not task.done() and task.get_name().startswith("fastsim-")
        }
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

        await root.close()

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
                            validation_profile="full",
                            validated_bytes=count,
                            content_sha256=hashlib.sha256(buffer).hexdigest(),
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
            assert (tmp_path / "record.fsr").read_bytes() == b"fastsim-recording"
        finally:
            await root.close(timeout=1.0)
            policy.close()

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
