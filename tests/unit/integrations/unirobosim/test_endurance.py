from __future__ import annotations

import gc
import os
import threading
from collections.abc import Callable, Iterable
from dataclasses import dataclass, replace
from pathlib import Path

import pytest
from tests.unit.integrations.unirobosim._world_proxy import (
    RUNTIME_PROTOCOL_PROPERTY_READS,
    ForwardingWorld,
)
from unirobosim.api import (
    CapabilityDeclaration,
    CapabilityId,
    CapabilityIssue,
    CapabilitySet,
    EntityHandle,
    NegotiationReport,
    ProbeReport,
    ProviderDescriptor,
    ResetResult,
    RuntimeDiagnostics,
    Tick,
)
from unirobosim.testing import FAKE_CAPABILITIES
from unirobosim.testing.fake_backend import FakeSession

from fastsim.integrations.unirobosim.adapter import _UniRoboSimAdapter
from fastsim.integrations.unirobosim.composition import _compose_unirobosim_runtime
from fastsim.integrations.unirobosim.projection import project_execution_plan
from fastsim.runtime import (
    RuntimeInvariantError,
    RuntimeKernel,
    RuntimeOptions,
    RuntimeService,
    RuntimeServiceError,
    RuntimeState,
)


def _descriptor(*, provider_id: str = "bulletphysics.pybullet") -> ProviderDescriptor:
    capabilities = CapabilitySet((*FAKE_CAPABILITIES, CapabilityDeclaration(CapabilityId("runtime.diagnostics@1"))))
    return ProviderDescriptor(
        provider_id=provider_id,
        display_name="adversarial lifecycle Provider",
        version="0.9.1",
        contract_version="v0alpha5",
        capabilities=capabilities,
        supported_world_schema_versions=("unirobosim.world/v0alpha4", "unirobosim.world/v0alpha5"),
    )


class _World(ForwardingWorld):
    def __init__(self, inner, mode: str) -> None:
        super().__init__(inner)
        self.mode = mode
        self.close_calls = 0
        self.build_report_reads = 0
        self.tick_reads = 0
        self.read_calls = 0
        self.reset_calls = 0
        self.step_calls = 0
        self.after_reset = False
        self.expose_double_time = False
        self.persistent_close_released = False
        self.close_thread_ids: list[int] = []

    def __getattr__(self, name: str):
        return getattr(self.inner, name)

    @property
    def world_id(self) -> str:
        if self.mode == "build_identity_mismatch":
            return "foreign-world"
        return self.inner.world_id

    @property
    def build_report(self):
        self.build_report_reads += 1
        if self.build_report_reads > RUNTIME_PROTOCOL_PROPERTY_READS:
            if self.mode == "build_report_getter_raises":
                raise RuntimeError("injected build-report getter failure")
            if self.mode == "build_report_invalid":
                return object()
        return self.inner.build_report

    @property
    def tick(self):
        self.tick_reads += 1
        if (
            self.mode in {"initial_native_tick_raises", "initial_native_tick_invalid"}
            and self.tick_reads > RUNTIME_PROTOCOL_PROPERTY_READS
        ):
            if self.mode == "initial_native_tick_raises":
                raise RuntimeError("injected initial native tick getter failure")
            return object()
        if self.mode == "initial_state_tick_raises" and self.tick_reads > RUNTIME_PROTOCOL_PROPERTY_READS + 1:
            raise RuntimeError("injected initial state tick getter failure")
        if self.expose_double_time:
            native = self.inner.tick
            return Tick(native.step_index, native.sim_time_seconds * 2.0)
        return self.inner.tick

    def resolve(self, path):
        if self.mode == "reresolve_failure" and self.after_reset:
            raise RuntimeError("injected resolve failure after reset")
        if self.mode == "resolve_raises":
            raise RuntimeError("injected resolve failure")
        if self.mode == "resolve_invalid_handle":
            return object()
        handle = self.inner.resolve(path)
        if self.mode == "resolve_identity_mismatch":
            assert isinstance(handle, EntityHandle)
            return replace(handle, provider_id="foreign.provider")
        return handle

    def read_articulation(self, handle):
        self.read_calls += 1
        if self.mode == "initial_state_read_raises":
            raise RuntimeError("injected initial state read failure")
        if self.mode == "post_reset_state_invalid" and self.after_reset:
            return object()
        if self.mode == "same_tick_state_invalid" and self.step_calls:
            return object()
        return self.inner.read_articulation(handle)

    def reset(self, environment_indices=None):
        self.reset_calls += 1
        if self.mode == "native_reset_raises":
            raise RuntimeError("injected native reset failure")
        result = self.inner.reset(environment_indices)
        self.after_reset = True
        if self.mode == "invalid_reset_result":
            return object()
        if self.mode == "reset_tick_mismatch":
            return ResetResult(
                result.environment_indices,
                result.reset_count,
                Tick(result.tick.step_index + 1, result.tick.sim_time_seconds),
            )
        return result

    def arm_runtime_fault(self) -> None:
        if self.mode == "pre_step_external_advance":
            self.inner.step(1)

    def step(self, count=1):
        self.step_calls += 1
        if self.mode == "native_step_raises":
            raise RuntimeError("injected native step failure")
        if self.mode == "invalid_step_tick":
            self.inner.step(count)
            return object()
        if self.mode == "post_step_double_advance":
            return self.inner.step(2)
        if self.mode == "dt_mismatch":
            native = self.inner.step(count)
            self.expose_double_time = True
            return Tick(native.step_index, native.sim_time_seconds * 2.0)
        return self.inner.step(count)

    def close(self) -> None:
        self.close_calls += 1
        self.close_thread_ids.append(threading.get_ident())
        if self.mode in {"world_close_transient", "both_close_transient"} and self.close_calls == 1:
            raise RuntimeError("injected transient World close failure")
        if self.mode == "persistent_close_failure" and not self.persistent_close_released:
            raise RuntimeError("injected persistent World close failure")
        self.inner.close()

    def release_persistent_close(self) -> None:
        self.persistent_close_released = True


class _Session(FakeSession):
    def __init__(self, provider_descriptor: ProviderDescriptor, mode: str) -> None:
        super().__init__(provider_descriptor)
        self.mode = mode
        self.close_calls = 0
        self.build_calls = 0
        self.returned_world: _World | None = None
        self.close_thread_ids: list[int] = []

    @property
    def descriptor(self) -> ProviderDescriptor:
        if self.mode == "session_descriptor_mismatch":
            return _descriptor(provider_id="foreign.provider")
        return super().descriptor

    def negotiate(self, requirements: Iterable[object]) -> NegotiationReport:
        if self.mode == "negotiate_raises":
            raise RuntimeError("injected negotiate failure")
        requested = tuple(requirements)
        if self.mode == "negotiate_rejected":
            requirement = requested[0]
            issue = CapabilityIssue(
                capability=requirement.capability,
                required=True,
                reason="injected rejection",
                expected=requirement.constraints,
            )
            return NegotiationReport((), (issue,), ())
        return super().negotiate(requested)

    def build(self, spec):
        self.build_calls += 1
        if self.mode == "build_invalid_world":
            return object()
        inner = super().build(spec)
        self.returned_world = _World(inner, self.mode)
        return self.returned_world

    def close(self) -> None:
        self.close_calls += 1
        self.close_thread_ids.append(threading.get_ident())
        if self.mode in {"session_close_transient", "both_close_transient"} and self.close_calls == 1:
            raise RuntimeError("injected transient Session close failure")
        super().close()


class _Provider:
    def __init__(self, mode: str) -> None:
        self.mode = mode
        provider_id = "foreign.provider" if mode == "provider_descriptor_pin_mismatch" else "bulletphysics.pybullet"
        self._descriptor = _descriptor(provider_id=provider_id)
        self.descriptor_reads = 0
        self.probe_calls = 0
        self.open_calls = 0
        self.runtime_diagnostics_calls = 0
        self.sessions: list[_Session] = []

    @property
    def descriptor(self) -> ProviderDescriptor:
        self.descriptor_reads += 1
        if self.mode == "provider_descriptor_raises" and self.descriptor_reads > RUNTIME_PROTOCOL_PROPERTY_READS:
            raise RuntimeError("injected Provider descriptor getter failure")
        return self._descriptor

    def probe(self):
        self.probe_calls += 1
        if self.mode == "provider_probe_raises":
            raise RuntimeError("injected Provider probe failure")
        if self.mode == "provider_probe_invalid_report":
            return object()
        descriptor = self._descriptor
        if self.mode == "probe_descriptor_mismatch":
            descriptor = _descriptor(provider_id="foreign.provider")
        return ProbeReport(descriptor, True)

    def open(self):
        self.open_calls += 1
        if self.mode == "provider_open_invalid_session":
            return object()
        session = _Session(self._descriptor, self.mode)
        self.sessions.append(session)
        return session

    def runtime_diagnostics(self) -> RuntimeDiagnostics:
        self.runtime_diagnostics_calls += 1
        if self.mode == "diagnostics_after_probe_raises" and self.runtime_diagnostics_calls == 1:
            raise RuntimeError("injected diagnostics failure after probe")
        if self.mode == "diagnostics_after_open_raises" and self.runtime_diagnostics_calls == 2:
            raise RuntimeError("injected diagnostics failure after open")
        if self.mode == "diagnostics_after_build_raises" and self.runtime_diagnostics_calls == 3:
            raise RuntimeError("injected diagnostics failure after build")
        if self.mode == "diagnostics_after_reset_raises" and self.runtime_diagnostics_calls == 4:
            raise RuntimeError("injected diagnostics failure after reset")
        if self.mode == "diagnostics_after_world_close" and self.runtime_diagnostics_calls == 4:
            raise RuntimeError("injected diagnostics failure after World close")
        if self.mode == "diagnostics_after_session_close" and self.runtime_diagnostics_calls == 5:
            raise RuntimeError("injected diagnostics failure after Session close")
        if self.mode == "diagnostics_provider_cleanup" and self.runtime_diagnostics_calls in {4, 5, 6}:
            raise RuntimeError("injected diagnostics failure throughout first cleanup")
        live_worlds = sum(session.state.value == "ready" for session in self.sessions)
        return RuntimeDiagnostics(self._descriptor.provider_id, "direct", live_worlds, live_worlds)


class _Distribution:
    def __init__(self, mode: str) -> None:
        self.mode = mode

    @property
    def name(self) -> str:
        if self.mode == "discovery_metadata_getter_raises":
            raise RuntimeError("injected distribution metadata getter failure")
        return "unirobosim-pybullet"

    @property
    def version(self) -> str:
        if self.mode == "discovery_provenance_mismatch":
            return "9.9.9"
        return "0.9.1"


class _EntryPoint:
    def __init__(self, provider: object, mode: str = "normal") -> None:
        self.provider = provider
        self.mode = mode
        self.name = "pybullet"
        self.value = "unirobosim_pybullet:create_provider"
        self.group = "unirobosim.backends"
        self.dist = _Distribution(mode)
        self.load_calls = 0

    def load(self):
        self.load_calls += 1
        if self.mode == "entry_point_noncallable":
            return object()
        return lambda *, launch_profile=None: self.provider


@dataclass(frozen=True)
class _PrepareCase:
    name: str
    expected_error: str
    bad_asset_digest: bool = False


_PREPARE_CASES = (
    _PrepareCase("entry_points_enumeration_raises", "entry-point enumeration failed"),
    _PrepareCase("discovery_duplicate", "adapter installation is ambiguous"),
    _PrepareCase("discovery_metadata_getter_raises", "unirobosim.discovery.metadata"),
    _PrepareCase("discovery_provenance_mismatch", "differs from frozen alias metadata"),
    _PrepareCase("entry_point_noncallable", "entry point did not load a factory"),
    _PrepareCase("provider_protocol_invalid", "factory result is not a Provider"),
    _PrepareCase("provider_probe_raises", "unirobosim.provider.probe"),
    _PrepareCase("provider_probe_invalid_report", "probe returned an invalid report"),
    _PrepareCase("provider_descriptor_raises", "unirobosim.provider.descriptor"),
    _PrepareCase("probe_descriptor_mismatch", "probe and Provider descriptors differ"),
    _PrepareCase("provider_descriptor_pin_mismatch", "Provider descriptor differs from pinned"),
    _PrepareCase("diagnostics_after_probe_raises", "unirobosim.runtime_diagnostics"),
    _PrepareCase("provider_open_invalid_session", "Provider returned an invalid Session"),
    _PrepareCase("session_descriptor_mismatch", "Session descriptor differs"),
    _PrepareCase("diagnostics_after_open_raises", "unirobosim.runtime_diagnostics"),
    _PrepareCase("negotiate_raises", "unirobosim.session.negotiate"),
    _PrepareCase("negotiate_rejected", "required World capabilities were rejected"),
    _PrepareCase("asset_revalidation_failure", "projected asset digest changed", True),
    _PrepareCase("build_invalid_world", "Session returned an invalid World"),
    _PrepareCase("build_report_getter_raises", "unirobosim.build.report"),
    _PrepareCase("build_report_invalid", "World has no valid build report"),
    _PrepareCase("build_identity_mismatch", "live identity differs from build report"),
    _PrepareCase("diagnostics_after_build_raises", "unirobosim.runtime_diagnostics"),
    _PrepareCase("resolve_raises", "unirobosim.resolve"),
    _PrepareCase("resolve_invalid_handle", "World returned an invalid handle"),
    _PrepareCase("resolve_identity_mismatch", "resolved handle has foreign identity"),
    _PrepareCase("initial_native_tick_raises", "unirobosim.build"),
    _PrepareCase("initial_native_tick_invalid", "World tick is invalid"),
    _PrepareCase("initial_state_tick_raises", "unirobosim.state"),
    _PrepareCase("initial_state_read_raises", "unirobosim.state"),
)


def _raising_enumeration() -> tuple[object, ...]:
    raise RuntimeError("injected entry-point enumeration failure")


def _make_prepare_case(
    case: _PrepareCase,
) -> tuple[Callable[[], tuple[object, ...]], _Provider | None]:
    if case.name == "entry_points_enumeration_raises":
        return _raising_enumeration, None
    provider: _Provider | None
    if case.name == "provider_protocol_invalid":
        provider = None
        entries = (_EntryPoint(object()),)
    else:
        provider = _Provider(case.name)
        if case.name == "discovery_duplicate":
            entries = (_EntryPoint(provider), _EntryPoint(provider))
        elif case.name in {
            "discovery_metadata_getter_raises",
            "discovery_provenance_mismatch",
            "entry_point_noncallable",
        }:
            entries = (_EntryPoint(provider, case.name),)
        else:
            entries = (_EntryPoint(provider),)
    return lambda entries=entries: entries, provider


def _owned_threads(prefix: str) -> tuple[tuple[str, int | None, bool], ...]:
    return tuple(
        sorted(
            (thread.name, thread.ident, thread.daemon)
            for thread in threading.enumerate()
            if thread.is_alive() and thread.name.startswith(prefix)
        )
    )


def _assert_event_stream_closed(subscription) -> None:
    for _ in range(65):
        try:
            subscription.get(timeout=0)
        except RuntimeError as error:
            assert "closed" in str(error)
            return
        except TimeoutError:
            pytest.fail("terminal Runtime left its event subscription open")
    pytest.fail("terminal Runtime event stream did not close after its bounded backlog was drained")


@pytest.mark.parametrize("case", _PREPARE_CASES, ids=lambda case: case.name)
def test_prepare_and_initial_commit_boundaries_are_stable_across_100_composed_cycles(
    plan_factory, case: _PrepareCase
) -> None:
    """Every acquisition/prepare boundary unwinds a composed Runtime without leaks."""

    plan = plan_factory()
    projection = project_execution_plan(plan)
    if case.bad_asset_digest:
        Path(projection.articulations[0].asset_path).write_text(
            "<robot name='mutated-after-projection'/>", encoding="utf-8"
        )
    prefix = f"phase04-endurance-{case.name}-"
    gc.collect()
    baseline_fds = len(os.listdir("/proc/self/fd"))
    baseline_threads = _owned_threads(prefix)

    for cycle in range(100):
        entry_points, provider = _make_prepare_case(case)
        adapter = _UniRoboSimAdapter(projection, entry_points=entry_points)
        runtime = RuntimeKernel(
            plan,
            adapter,
            run_id=f"{case.name}-{cycle}",
            options=RuntimeOptions(step_pacing_seconds=0.0),
            thread_name=f"{prefix}{cycle}",
        )
        subscription = runtime.subscribe_events(capacity=64)

        with pytest.raises(RuntimeInvariantError) as caught:
            runtime.prepare(timeout=2)

        assert case.expected_error in str(caught.value)
        assert runtime.state is RuntimeState.FAILED
        closed = runtime.close(timeout=2)
        assert closed.state is RuntimeState.CLOSED
        assert not runtime.authority_thread_alive
        assert adapter.diagnostics["state"] == "closed"
        assert adapter.diagnostics["live_entity_count"] == 0
        assert adapter.diagnostics["state_cache_entry_count"] == 0
        assert adapter.diagnostics["persistent_target_count"] == 0
        _assert_event_stream_closed(subscription)
        with pytest.raises(RuntimeError, match="event stream is closed"):
            runtime.subscribe_events()

        if provider is not None:
            telemetry = provider.runtime_diagnostics()
            assert telemetry.live_worlds == 0
            assert telemetry.native_clients == 0
            assert all(session.state.value == "closed" for session in provider.sessions)

    gc.collect()
    assert len(os.listdir("/proc/self/fd")) == baseline_fds
    assert _owned_threads(prefix) == baseline_threads


@dataclass(frozen=True)
class _RuntimeFaultCase:
    name: str
    expected_error: str
    expected_runtime_generation: int = 1
    expected_adapter_generation: int = 1
    expected_runtime_tick: int = 0


_RESET_CASES = (
    _RuntimeFaultCase("native_reset_raises", "native reset failure"),
    _RuntimeFaultCase("invalid_reset_result", "World reset result is invalid"),
    _RuntimeFaultCase("reset_tick_mismatch", "reset result tick differs"),
    _RuntimeFaultCase("reresolve_failure", "resolve failure after reset"),
    _RuntimeFaultCase("diagnostics_after_reset_raises", "diagnostics failure after reset", 1, 2),
    _RuntimeFaultCase("post_reset_state_invalid", "articulation state envelope is invalid", 2, 2),
)


def _fault_runtime(plan, projection, mode: str, *, thread_name: str):
    provider = _Provider(mode)
    adapter = _UniRoboSimAdapter(projection, entry_points=lambda: (_EntryPoint(provider),))
    kernel = RuntimeKernel(
        plan,
        adapter,
        run_id=thread_name,
        options=RuntimeOptions(step_pacing_seconds=0.0),
        thread_name=thread_name,
    )
    return RuntimeService(kernel), kernel, adapter, provider


def _failure_text(service: RuntimeService) -> str:
    failure = service.failure
    assert failure is not None
    return " | ".join(item.message for item in failure.chain)


@pytest.mark.parametrize("case", _RESET_CASES, ids=lambda case: case.name)
def test_reset_boundaries_are_stable_across_100_composed_cycles(plan_factory, case: _RuntimeFaultCase) -> None:
    plan = plan_factory()
    projection = project_execution_plan(plan)
    prefix = f"phase04-reset-{case.name}-"
    gc.collect()
    baseline_fds = len(os.listdir("/proc/self/fd"))
    baseline_threads = _owned_threads(prefix)

    for cycle in range(100):
        service, kernel, adapter, provider = _fault_runtime(plan, projection, case.name, thread_name=f"{prefix}{cycle}")
        subscription = service.subscribe_events(capacity=64)
        service.prepare(timeout=2)
        assert service.snapshot.generation == adapter.generation == 1
        assert service.world_state.snapshot(0, generation=1).sim_tick == 0
        assert service.observations.snapshot(0, generation=1).sim_tick == 0

        with pytest.raises(RuntimeServiceError):
            service.reset(timeout=2)

        assert service.state is RuntimeState.FAILED
        assert service.failure is not None and service.failure.operation == "reset"
        assert case.expected_error in _failure_text(service)
        assert service.snapshot.generation == case.expected_runtime_generation
        assert adapter.generation == case.expected_adapter_generation
        assert adapter.diagnostics["state"] == "closed"
        assert adapter.diagnostics["live_entity_count"] == 0
        assert adapter.diagnostics["state_cache_entry_count"] == 0
        assert adapter.diagnostics["persistent_target_count"] == 0
        assert service.world_state.snapshot(0, generation=1).sim_tick == 0
        assert service.observations.snapshot(0, generation=1).sim_tick == 0
        service.wait_until_terminated(timeout=2)
        assert not service.authority_thread_alive
        assert service.close(timeout=2).state is RuntimeState.CLOSED
        _assert_event_stream_closed(subscription)
        with pytest.raises(RuntimeError, match="event stream is closed"):
            service.subscribe_events()

        assert len(provider.sessions) == 1
        session = provider.sessions[0]
        assert session.close_calls == 1
        assert session.state.value == "closed"
        assert session.returned_world is not None
        assert session.returned_world.close_calls == 1
        telemetry = provider.runtime_diagnostics()
        assert telemetry.live_worlds == telemetry.native_clients == 0
        assert kernel.failure_operation == "reset"

    gc.collect()
    assert len(os.listdir("/proc/self/fd")) == baseline_fds
    assert _owned_threads(prefix) == baseline_threads


_STEP_CASES = (
    _RuntimeFaultCase("pre_step_external_advance", "native tick changed outside FastSim step"),
    _RuntimeFaultCase("native_step_raises", "native step failure"),
    _RuntimeFaultCase("invalid_step_tick", "World.step returned an invalid Tick"),
    _RuntimeFaultCase("post_step_double_advance", "native tick did not advance exactly once"),
    _RuntimeFaultCase("dt_mismatch", "native time delta differs from Plan dt"),
    _RuntimeFaultCase("same_tick_state_invalid", "articulation state envelope is invalid", expected_runtime_tick=1),
)


@pytest.mark.parametrize("case", _STEP_CASES, ids=lambda case: case.name)
def test_step_and_commit_boundaries_are_stable_across_100_composed_cycles(
    plan_factory, case: _RuntimeFaultCase
) -> None:
    plan = plan_factory()
    projection = project_execution_plan(plan)
    prefix = f"phase04-step-{case.name}-"
    gc.collect()
    baseline_fds = len(os.listdir("/proc/self/fd"))
    baseline_threads = _owned_threads(prefix)

    for cycle in range(100):
        service, kernel, adapter, provider = _fault_runtime(plan, projection, case.name, thread_name=f"{prefix}{cycle}")
        subscription = service.subscribe_events(capacity=64)
        service.prepare(timeout=2)
        session = provider.sessions[0]
        assert session.returned_world is not None
        world = session.returned_world
        world.arm_runtime_fault()

        service.start(timeout=2)
        service.wait_until_terminated(timeout=2)

        assert service.state is RuntimeState.FAILED
        assert service.failure is not None and service.failure.operation == "step"
        assert case.expected_error in _failure_text(service)
        assert service.snapshot.tick == case.expected_runtime_tick
        assert adapter.diagnostics["state"] == "closed"
        assert adapter.diagnostics["live_entity_count"] == 0
        assert adapter.diagnostics["state_cache_entry_count"] == 0
        assert adapter.diagnostics["persistent_target_count"] == 0
        assert service.world_state.snapshot(0, generation=1).sim_tick == 0
        assert service.observations.snapshot(0, generation=1).sim_tick == 0
        assert world.step_calls == (0 if case.name == "pre_step_external_advance" else 1)
        assert world.read_calls == (2 if case.name == "same_tick_state_invalid" else 1)
        assert world.close_calls == session.close_calls == 1
        assert not service.authority_thread_alive
        assert service.close(timeout=2).state is RuntimeState.CLOSED
        _assert_event_stream_closed(subscription)
        with pytest.raises(RuntimeError, match="event stream is closed"):
            service.subscribe_events()
        telemetry = provider.runtime_diagnostics()
        assert telemetry.live_worlds == telemetry.native_clients == 0
        assert kernel.failure_operation == "step"

    gc.collect()
    assert len(os.listdir("/proc/self/fd")) == baseline_fds
    assert _owned_threads(prefix) == baseline_threads


@dataclass(frozen=True)
class _CleanupCase:
    name: str
    failed_close_calls: int
    expected_world_attempts: int
    expected_session_attempts: int


_CLEANUP_CASES = (
    _CleanupCase("world_close_transient", 1, 2, 1),
    _CleanupCase("session_close_transient", 1, 1, 2),
    _CleanupCase("both_close_transient", 1, 2, 2),
    _CleanupCase("diagnostics_after_world_close", 1, 1, 1),
    _CleanupCase("diagnostics_after_session_close", 1, 1, 1),
    _CleanupCase("diagnostics_provider_cleanup", 1, 1, 1),
    _CleanupCase("persistent_close_failure", 3, 4, 1),
)


def _platform_threads() -> tuple[tuple[str, int | None, bool], ...]:
    return tuple(
        sorted(
            (thread.name, thread.ident, thread.daemon)
            for thread in threading.enumerate()
            if thread.is_alive()
            and (thread.name.startswith("fastsim-authority-") or thread.name.startswith("fastsim-control-"))
        )
    )


@pytest.mark.parametrize("case", _CLEANUP_CASES, ids=lambda case: case.name)
def test_full_bundle_cleanup_retry_boundaries_are_stable_across_100_cycles(plan_factory, case: _CleanupCase) -> None:
    plan = plan_factory()
    gc.collect()
    baseline_fds = len(os.listdir("/proc/self/fd"))
    baseline_threads = _platform_threads()

    for cycle in range(100):
        provider = _Provider(case.name)
        bundle = _compose_unirobosim_runtime(
            plan,
            run_id=f"cleanup-{case.name}-{cycle}",
            seed=None,
            runtime_options=RuntimeOptions(step_pacing_seconds=0.0),
            executor_options=None,
            entry_points=lambda provider=provider: (_EntryPoint(provider),),
        )
        world: _World | None = None
        subscription = bundle.runtime.subscribe_events(capacity=64)
        try:
            bundle.control.start(timeout=2)
            bundle.runtime.prepare(timeout=2)
            authority_thread_id = bundle.runtime.authority_thread_id
            assert authority_thread_id is not None
            session = provider.sessions[0]
            assert session.returned_world is not None
            world = session.returned_world

            original_failure = None
            for attempt in range(case.failed_close_calls):
                with pytest.raises(RuntimeServiceError):
                    bundle.close(timeout=2)
                failure = bundle.runtime.failure
                assert failure is not None
                assert failure.operation == "close"
                if original_failure is None:
                    original_failure = failure
                    _assert_event_stream_closed(subscription)
                    with pytest.raises(RuntimeError, match="event stream is closed"):
                        bundle.runtime.subscribe_events()
                else:
                    assert failure == original_failure
                assert bundle.runtime.state is RuntimeState.FAILED
                assert bundle.runtime.authority_thread_alive
                assert bundle.diagnostics["control_closed"]
                if case.name == "persistent_close_failure":
                    assert world.close_calls == attempt + 1
                    assert bundle.diagnostics["adapter"]["state"] == "failed"

            if case.name == "persistent_close_failure":
                world.release_persistent_close()
            bundle.close(timeout=2)

            assert bundle.runtime.state is RuntimeState.CLOSED
            assert not bundle.runtime.authority_thread_alive
            assert bundle.diagnostics["control_closed"]
            assert bundle.runtime.failure == original_failure
            diagnostics = bundle.diagnostics["adapter"]
            assert diagnostics["state"] == "closed"
            assert diagnostics["live_entity_count"] == 0
            assert diagnostics["state_cache_entry_count"] == 0
            assert diagnostics["persistent_target_count"] == 0
            assert diagnostics["world_close_attempts"] == case.expected_world_attempts
            assert diagnostics["session_close_attempts"] == case.expected_session_attempts
            assert world.close_calls == case.expected_world_attempts
            assert session.close_calls == case.expected_session_attempts
            assert set(world.close_thread_ids) == {authority_thread_id}
            assert set(session.close_thread_ids) == {authority_thread_id}
            telemetry = provider.runtime_diagnostics()
            assert telemetry.live_worlds == telemetry.native_clients == 0
        finally:
            if world is not None:
                world.release_persistent_close()
            for _ in range(5):
                try:
                    bundle.close(timeout=2)
                except BaseException:
                    continue
                break

    gc.collect()
    assert len(os.listdir("/proc/self/fd")) == baseline_fds
    assert _platform_threads() == baseline_threads
