from __future__ import annotations

import math
import random
import threading
import time
import weakref
from collections import deque
from collections.abc import Mapping
from contextlib import suppress
from dataclasses import dataclass
from types import FunctionType, ModuleType, SimpleNamespace

import numpy as np
import pytest

from fastsim.plan import ExecutionPlan, FrozenDict, ScenarioPlan, content_digest
from fastsim.runtime import (
    BackendTick,
    CallbackExecutionError,
    CallbackFailurePolicy,
    EntityId,
    InvalidRuntimeStateError,
    MailboxFullError,
    ObservationDescriptor,
    ObservationKey,
    ObservationMissingError,
    ProviderFailurePolicy,
    RuntimeCommandError,
    RuntimeEventKind,
    RuntimeFailedError,
    RuntimeKernel,
    RuntimeOptions,
    RuntimeService,
    RuntimeServiceError,
    RuntimeSnapshot,
    RuntimeState,
    RuntimeTicket,
    ThreadAffinityError,
    TicketState,
    TicketTimeoutError,
)


def plan(seed: int = 17, dt: float = 0.01) -> SimpleNamespace:
    return SimpleNamespace(runtime={"seed": seed, "physics_hz": 1.0 / dt})


class FakeBackend:
    def __init__(
        self,
        dt: float = 0.01,
        *,
        step_gate: threading.Event | None = None,
        fail_prepare: bool = False,
        fail_step: int | None = None,
        close_error: bool = False,
        skip_tick: bool = False,
    ):
        self.dt = dt
        self.tick = 0
        self.sim_time = 0.0
        self.prepare_seeds: list[int] = []
        self.reset_seeds: list[int] = []
        self.thread_ids: list[int] = []
        self.close_count = 0
        self.step_gate = step_gate
        self.step_entered = threading.Event()
        self.fail_prepare = fail_prepare
        self.fail_step = fail_step
        self.close_error = close_error
        self.skip_tick = skip_tick
        self.command_order: list[int] = []
        self._rng = random.Random(0)
        self._random_value = 0.0

    def _record_thread(self) -> None:
        self.thread_ids.append(threading.get_ident())

    def prepare(self, plan: object, *, seed: int) -> BackendTick:
        self._record_thread()
        self.prepare_seeds.append(seed)
        if self.fail_prepare:
            raise RuntimeError("prepare failed")
        self._rng.seed(seed)
        self._random_value = self._rng.random()
        return BackendTick(0, 0.0)

    def reset(self, *, seed: int) -> BackendTick:
        self._record_thread()
        self.reset_seeds.append(seed)
        self.tick = 0
        self.sim_time = 0.0
        self._rng.seed(seed)
        self._random_value = self._rng.random()
        return BackendTick(0, 0.0)

    def step(self) -> BackendTick:
        self._record_thread()
        self.step_entered.set()
        if self.step_gate is not None and not self.step_gate.wait(2.0):
            raise TimeoutError("test step gate was not released")
        next_tick = self.tick + (2 if self.skip_tick else 1)
        if self.fail_step is not None and next_tick >= self.fail_step:
            raise RuntimeError("step failed")
        self.tick = next_tick
        self.sim_time += self.dt
        return BackendTick(self.tick, self.sim_time)

    def read_observation(self, entity_id: str, provider_key: str) -> object:
        self._record_thread()
        if provider_key == "clock.tick":
            return np.asarray([self.tick], dtype=np.int64)
        if provider_key == "clock.time":
            return np.asarray([self.sim_time], dtype=np.float64)
        if provider_key == "random.value":
            return np.asarray([self._random_value], dtype=np.float64)
        raise ObservationMissingError(f"no value for {entity_id}:{provider_key}")

    def close(self) -> None:
        self._record_thread()
        self.close_count += 1
        if self.close_error:
            raise RuntimeError("close failed")


class RetryingCloseBackend(FakeBackend):
    def __init__(
        self,
        *,
        close_failures: int,
        fail_step: int | None = None,
        step_gate: threading.Event | None = None,
        close_gate: threading.Event | None = None,
        gate_on_call: int | None = None,
    ) -> None:
        super().__init__(fail_step=fail_step, step_gate=step_gate)
        self.close_failures_remaining = close_failures
        self.close_gate = close_gate
        self.gate_on_call = gate_on_call
        self.close_entered = threading.Event()
        self.authority_thread_id: int | None = None
        self.max_active_closers = 0
        self._active_closers = 0
        self._close_lock = threading.Lock()

    def prepare(self, plan: object, *, seed: int) -> BackendTick:
        tick = super().prepare(plan, seed=seed)
        self.authority_thread_id = threading.get_ident()
        return tick

    def close(self) -> None:
        self._record_thread()
        if threading.get_ident() != self.authority_thread_id:
            raise AssertionError("backend close migrated away from its authority thread")
        with self._close_lock:
            self._active_closers += 1
            self.max_active_closers = max(self.max_active_closers, self._active_closers)
        try:
            self.close_count += 1
            self.close_entered.set()
            if self.close_gate is not None and self.close_count == self.gate_on_call and not self.close_gate.wait(2):
                raise TimeoutError("test close gate was not released")
            if self.close_failures_remaining:
                self.close_failures_remaining -= 1
                raise RuntimeError(f"close failure {self.close_count}")
        finally:
            with self._close_lock:
                self._active_closers -= 1


class StopFailureBackend(RetryingCloseBackend):
    def __init__(self) -> None:
        super().__init__(close_failures=0)
        self.stop_count = 0

    def stop(self) -> None:
        self._record_thread()
        self.stop_count += 1
        raise RuntimeError("stop failed before backend close")


class HostileChainError(RuntimeError):
    def __init__(self, hostile_attribute: str, world: object) -> None:
        super().__init__(f"hostile {hostile_attribute} getter")
        self.hostile_attribute = hostile_attribute
        self.world = world

    def __getattribute__(self, name: str):
        if name in {"__cause__", "__suppress_context__", "__context__"}:
            hostile = object.__getattribute__(self, "hostile_attribute")
            if name == hostile:
                raise RuntimeError(f"injected hostile {name} getter")
        return super().__getattribute__(name)


class HostileFailureBackend(FakeBackend):
    def __init__(self, hostile_attribute: str, world: object) -> None:
        super().__init__()
        self.error = HostileChainError(hostile_attribute, world)

    def prepare(self, plan: object, *, seed: int) -> BackendTick:
        del plan, seed
        self._record_thread()
        raise self.error


class BadText(RuntimeError):
    def __init__(self, world: object) -> None:
        super().__init__("unreachable text")
        self.world = world

    def __str__(self) -> str:
        raise RuntimeError("injected exception __str__ failure")


class BadTextStepBackend(FakeBackend):
    def __init__(self, world: object) -> None:
        super().__init__()
        self.error = BadText(world)

    def step(self) -> BackendTick:
        self._record_thread()
        self.step_entered.set()
        raise self.error


@dataclass
class RecordCommand:
    index: int
    entered: threading.Event | None = None
    release: threading.Event | None = None

    @property
    def operation(self) -> str:
        return f"record.{self.index}"

    def execute(self, backend: FakeBackend, context: object) -> int:
        if self.entered is not None:
            self.entered.set()
        if self.release is not None and not self.release.wait(2.0):
            raise TimeoutError("test command gate was not released")
        backend.command_order.append(self.index)
        return self.index


class FunctionProvider:
    def __init__(self, descriptor: ObservationDescriptor, function):
        self._descriptor = descriptor
        self._function = function

    @property
    def descriptor(self) -> ObservationDescriptor:
        return self._descriptor

    def sample(self, context):
        return self._function(context)


def descriptor(
    key: str,
    *,
    dtype: str,
    required: bool = False,
    max_age_ticks: int = 0,
) -> ObservationDescriptor:
    return ObservationDescriptor(
        key=ObservationKey(key),
        entity_id=EntityId("world"),
        schema="fastsim.test@1",
        shape=(1,),
        dtype=dtype,
        frame="world",
        unit="dimensionless",
        provenance={"test": "runtime"},
        required=required,
        failure_policy=(ProviderFailurePolicy.FAIL_RUNTIME if required else ProviderFailurePolicy.ISOLATE),
        max_age_ticks=max_age_ticks,
    )


def kernel_for(backend: FakeBackend, **option_overrides) -> RuntimeKernel:
    options = RuntimeOptions(step_pacing_seconds=0.0005, **option_overrides)
    return RuntimeKernel(plan(dt=backend.dt), backend, options=options)


def enter_paused_at_tick_zero(runtime: RuntimeKernel) -> None:
    runtime.start(timeout=1)
    runtime.pause(timeout=1)
    runtime.reset(timeout=1)
    assert runtime.state is RuntimeState.PAUSED
    assert runtime.snapshot.tick == 0


def test_exact_lifecycle_pause_single_step_reset_stop_close() -> None:
    backend = FakeBackend()
    runtime = kernel_for(backend)
    runtime.prepare(timeout=1)
    assert runtime.state is RuntimeState.READY
    assert runtime.snapshot.generation == 1

    runtime.start(timeout=1)
    runtime.wait_for_tick(3)
    paused = runtime.pause(timeout=1)
    assert paused.state is RuntimeState.PAUSED
    paused_tick = paused.tick
    time.sleep(0.005)
    assert runtime.snapshot.tick == paused_tick

    stepped = runtime.single_step(timeout=1)
    assert stepped.state is RuntimeState.PAUSED
    assert stepped.tick == paused_tick + 1

    reset = runtime.reset(timeout=1)
    assert reset.state is RuntimeState.PAUSED
    assert (reset.generation, reset.tick, reset.sim_time_seconds) == (2, 0, 0.0)
    assert runtime.observations.latest_snapshot().tick == 0
    assert runtime.world_state.latest_snapshot().tick == 0

    runtime.resume(timeout=1)
    runtime.wait_for_tick(2)
    stopped = runtime.stop(timeout=1)
    assert stopped.state is RuntimeState.STOPPED
    assert not runtime.authority_thread_alive
    assert backend.close_count == 1
    assert runtime.close().state is RuntimeState.CLOSED
    assert backend.close_count == 1

    kinds = [event.kind for event in runtime.event_history]
    for kind in (
        RuntimeEventKind.PREPARED,
        RuntimeEventKind.STARTED,
        RuntimeEventKind.PAUSED,
        RuntimeEventKind.RESET,
        RuntimeEventKind.RESUMED,
        RuntimeEventKind.STOPPED,
        RuntimeEventKind.CLOSED,
    ):
        assert kind in kinds
    assert [event.sequence for event in runtime.event_history] == list(range(1, len(runtime.event_history) + 1))


@pytest.mark.parametrize(
    ("timeout", "error_type"),
    [
        (True, TypeError),
        ("1", TypeError),
        (-1.0, ValueError),
        (float("nan"), ValueError),
        (float("inf"), ValueError),
    ],
)
def test_close_timeout_validation_is_typed_and_has_no_lifecycle_side_effect(timeout, error_type) -> None:
    runtime = kernel_for(FakeBackend())

    with pytest.raises(error_type):
        runtime.close(timeout=timeout)

    assert runtime.state is RuntimeState.NEW
    assert not runtime.authority_thread_alive
    assert runtime.close(timeout=1).state is RuntimeState.CLOSED


@pytest.mark.parametrize(
    "operation",
    (
        "prepare",
        "start",
        "pause",
        "resume",
        "single_step",
        "reset",
        "synchronize",
        "stop",
        "close",
        "wait_until_terminated",
        "wait_for_tick",
    ),
)
@pytest.mark.parametrize("public_service", (False, True), ids=("kernel", "service"))
def test_all_public_runtime_waits_reject_unrepresentable_timeouts_without_side_effects(
    operation: str,
    public_service: bool,
) -> None:
    backend = FakeBackend()
    runtime = kernel_for(backend)
    surface = RuntimeService(runtime) if public_service else runtime
    huge_timeout = 2**2000

    with pytest.raises(ValueError, match="platform wait range"):
        if operation == "wait_for_tick":
            surface.wait_for_tick(1, timeout=huge_timeout)
        else:
            getattr(surface, operation)(timeout=huge_timeout)

    assert runtime.state is RuntimeState.NEW
    assert not runtime.authority_thread_alive
    assert backend.prepare_seeds == []
    assert backend.close_count == 0
    assert surface.close(timeout=1).state is RuntimeState.CLOSED


@pytest.mark.parametrize("public_service", (False, True), ids=("kernel", "service"))
@pytest.mark.parametrize("carrier_kind", ("float", "int"))
def test_hostile_timeout_subclasses_are_canonicalized_before_public_runtime_side_effects(
    public_service: bool,
    carrier_kind: str,
) -> None:
    native = object()

    class HostileFloat(float):
        def __new__(cls, value: float):
            instance = float.__new__(cls, value)
            instance.native = native
            return instance

        def __float__(self) -> float:
            raise RuntimeError("hostile float conversion")

        def __gt__(self, other: object) -> bool:
            del other
            raise RuntimeError("hostile float comparison")

    class HostileInt(int):
        def __new__(cls, value: int):
            instance = int.__new__(cls, value)
            instance.native = native
            return instance

        def __int__(self) -> int:
            raise RuntimeError("hostile integer conversion")

        def __float__(self) -> float:
            raise RuntimeError("hostile integer float conversion")

    timeout = (
        HostileFloat(math.nextafter(threading.TIMEOUT_MAX, math.inf))
        if carrier_kind == "float"
        else HostileInt(2**2000)
    )
    backend = FakeBackend()
    runtime = kernel_for(backend)
    surface = RuntimeService(runtime) if public_service else runtime

    with pytest.raises(ValueError, match="platform wait range"):
        surface.prepare(timeout=timeout)

    assert runtime.state is RuntimeState.NEW
    assert runtime.mailbox_size == 0
    assert not runtime.authority_thread_alive
    assert backend.prepare_seeds == []
    assert backend.close_count == 0
    assert surface.close(timeout=1).state is RuntimeState.CLOSED


def test_runtime_ticket_timeout_canonicalization_never_retains_native_subclass() -> None:
    native = object()

    class HostileFloat(float):
        def __new__(cls, value: float):
            instance = float.__new__(cls, value)
            instance.native = native
            return instance

        def __float__(self) -> float:
            raise RuntimeError("hostile ticket timeout conversion")

        def __gt__(self, other: object) -> bool:
            del other
            raise RuntimeError("hostile ticket timeout comparison")

    ticket: RuntimeTicket[str] = RuntimeTicket(
        "hostile-timeout",
        ticket_id=1,
        submission_sequence=1,
        generation=0,
    )
    assert ticket._begin(1)
    ticket._succeed("complete")

    assert ticket.result(HostileFloat(0.0)) == "complete"
    with pytest.raises(ValueError, match="platform wait range"):
        ticket.result(HostileFloat(math.nextafter(threading.TIMEOUT_MAX, math.inf)))
    assert ticket.state is TicketState.SUCCEEDED


@pytest.mark.parametrize("argument", ("submit_timeout", "execute_deadline_seconds"))
def test_authority_submission_rejects_unrepresentable_wait_boundaries_before_enqueue(argument: str) -> None:
    backend = FakeBackend()
    runtime = kernel_for(backend)
    runtime.prepare(timeout=1)

    with pytest.raises(ValueError, match="platform wait range"):
        runtime.submit_authority(RecordCommand(1), **{argument: 2**2000})

    assert runtime.mailbox_size == 0
    assert backend.command_order == []
    runtime.close(timeout=1)


def test_ticket_and_public_subscription_waits_reject_unrepresentable_timeouts_locally() -> None:
    runtime = kernel_for(FakeBackend())
    service = RuntimeService(runtime)
    subscriptions = (
        service.subscribe_events(),
        service.observations.subscribe(),
        service.world_state.subscribe(),
    )
    runtime.prepare(timeout=1)
    ticket = runtime.request_synchronize()

    with pytest.raises(ValueError, match="platform wait range"):
        ticket.result(2**2000)
    assert ticket.result(1).state is RuntimeState.READY
    for subscription in subscriptions:
        with pytest.raises(ValueError, match="platform wait range"):
            subscription.get(2**2000)
        assert not subscription.closed

    for subscription in subscriptions:
        subscription.close()
    runtime.close(timeout=1)


def test_hundred_repeated_runs_are_bounded_and_leave_no_threads() -> None:
    prefix = "phase03-repeat-"
    before = {thread.name for thread in threading.enumerate() if thread.name.startswith(prefix)}
    backends = []
    for index in range(100):
        backend = FakeBackend()
        backends.append(backend)
        runtime = RuntimeKernel(
            plan(),
            backend,
            options=RuntimeOptions(step_pacing_seconds=0.0),
            thread_name=f"{prefix}{index}",
        )
        runtime.prepare(timeout=1)
        enter_paused_at_tick_zero(runtime)
        runtime.single_step(timeout=1)
        runtime.stop(timeout=1)
        runtime.close(timeout=1)
    after = {thread.name for thread in threading.enumerate() if thread.name.startswith(prefix)}
    assert after == before
    assert all(backend.close_count == 1 for backend in backends)


def test_hundred_resets_keep_one_authority_and_monotonic_generations() -> None:
    backend = FakeBackend()
    runtime = kernel_for(backend)
    runtime.prepare()
    enter_paused_at_tick_zero(runtime)
    authority = runtime.authority_thread_id
    for expected_generation in range(3, 103):
        reset = runtime.reset(timeout=1)
        assert reset.generation == expected_generation
        assert reset.tick == 0
        runtime.single_step(timeout=1)
    assert runtime.authority_thread_id == authority
    assert len(set(backend.thread_ids)) == 1
    runtime.close()
    assert backend.close_count == 1


def test_pause_is_applied_only_after_in_flight_tick_boundary() -> None:
    gate = threading.Event()
    backend = FakeBackend(step_gate=gate)
    runtime = kernel_for(backend)
    runtime.prepare()
    runtime.start()
    assert backend.step_entered.wait(1)
    ticket = runtime.request_pause()
    time.sleep(0.01)
    assert ticket.state is TicketState.PENDING
    assert runtime.state is RuntimeState.RUNNING
    gate.set()
    paused = ticket.result(1)
    assert paused.state is RuntimeState.PAUSED
    assert paused.tick == 1
    runtime.close()


def test_mailbox_fifo_concurrency_and_thread_affinity() -> None:
    backend = FakeBackend()
    runtime = kernel_for(backend, mailbox_capacity=32)
    runtime.prepare()

    tickets = [runtime.submit_authority(RecordCommand(index)) for index in range(16)]
    assert [ticket.result(1) for ticket in tickets] == list(range(16))
    assert backend.command_order == list(range(16))
    assert set(backend.thread_ids) == {runtime.authority_thread_id}
    with pytest.raises(ThreadAffinityError):
        runtime.assert_authority_thread()
    runtime.close()


def test_concurrent_producers_are_serialized_by_one_authority() -> None:
    backend = FakeBackend()
    runtime = kernel_for(backend, mailbox_capacity=32)
    runtime.prepare()
    tickets = []
    errors = []
    lock = threading.Lock()

    def submit(index: int) -> None:
        try:
            ticket = runtime.submit_authority(RecordCommand(index))
            with lock:
                tickets.append((index, ticket))
        except BaseException as error:
            errors.append(error)

    threads = [threading.Thread(target=submit, args=(index,)) for index in range(24)]
    for thread in threads:
        thread.start()
    for thread in threads:
        thread.join(1)
    assert not errors
    assert sorted(ticket.result(1) for _, ticket in tickets) == list(range(24))
    assert sorted(backend.command_order) == list(range(24))
    assert set(backend.thread_ids) == {runtime.authority_thread_id}
    runtime.close()


def test_bounded_mailbox_rejects_without_blocking_caller() -> None:
    backend = FakeBackend()
    runtime = kernel_for(backend, mailbox_capacity=2)
    runtime.prepare()
    entered = threading.Event()
    release = threading.Event()
    blocker = runtime.submit_authority(RecordCommand(0, entered, release))
    assert entered.wait(1)
    queued = [runtime.submit_authority(RecordCommand(index)) for index in (1, 2)]
    with pytest.raises(MailboxFullError):
        runtime.submit_authority(RecordCommand(3))
    release.set()
    assert blocker.result(1) == 0
    assert [ticket.result(1) for ticket in queued] == [1, 2]
    assert RuntimeEventKind.MAILBOX_REJECTED in [event.kind for event in runtime.event_history]
    runtime.close()


def test_pending_ticket_timeout_and_cancel_never_execute() -> None:
    backend = FakeBackend()
    runtime = kernel_for(backend, mailbox_capacity=8)
    runtime.prepare()
    entered = threading.Event()
    release = threading.Event()
    blocker = runtime.submit_authority(RecordCommand(0, entered, release))
    assert entered.wait(1)

    timed = runtime.submit_authority(RecordCommand(1))
    with pytest.raises(TicketTimeoutError):
        timed.result(0.01)
    assert timed.state is TicketState.PENDING
    assert timed.cancel()
    cancelled = runtime.submit_authority(RecordCommand(2))
    assert cancelled.cancel()
    assert cancelled.state is TicketState.CANCELLED

    release.set()
    assert blocker.result(1) == 0
    runtime.synchronize(1)
    assert backend.command_order == [0]
    runtime.close()


def test_concurrent_stop_race_closes_backend_exactly_once() -> None:
    gate = threading.Event()
    backend = FakeBackend(step_gate=gate)
    runtime = kernel_for(backend)
    runtime.prepare()
    runtime.start()
    assert backend.step_entered.wait(1)

    errors = []
    states = []

    def stop() -> None:
        try:
            states.append(runtime.stop(timeout=2).state)
        except BaseException as error:
            errors.append(error)

    threads = [threading.Thread(target=stop) for _ in range(12)]
    for thread in threads:
        thread.start()
    time.sleep(0.01)
    gate.set()
    for thread in threads:
        thread.join(2)
    assert not errors
    assert states == [RuntimeState.STOPPED] * 12
    assert backend.close_count == 1
    assert not runtime.authority_thread_alive
    runtime.close()


def test_callback_order_and_isolated_failure_policy() -> None:
    backend = FakeBackend()
    runtime = kernel_for(backend)
    order = []

    runtime.add_callback(RuntimeEventKind.STEP_COMPLETED, lambda event: order.append("late"), priority=10)
    runtime.add_callback(RuntimeEventKind.STEP_COMPLETED, lambda event: order.append("first"), priority=-10)

    def isolated(event) -> None:
        order.append("isolated")
        raise ValueError("optional callback failed")

    runtime.add_callback(
        RuntimeEventKind.STEP_COMPLETED,
        isolated,
        priority=0,
        failure_policy=CallbackFailurePolicy.ISOLATE,
        name="isolated",
    )
    runtime.prepare()
    enter_paused_at_tick_zero(runtime)
    order.clear()
    runtime.single_step()
    assert order == ["first", "isolated", "late"]
    assert runtime.state is RuntimeState.PAUSED
    failures = [event for event in runtime.event_history if event.kind is RuntimeEventKind.CALLBACK_FAILED]
    assert failures[-1].details["callback"] == "isolated"
    runtime.close()


def test_fail_fast_callback_enters_failed_and_cleans_up() -> None:
    backend = FakeBackend()
    runtime = kernel_for(backend)

    def fail(event) -> None:
        raise ValueError("critical callback failed")

    runtime.prepare()
    enter_paused_at_tick_zero(runtime)
    runtime.add_callback(RuntimeEventKind.STEP_COMPLETED, fail, name="critical")
    with pytest.raises(CallbackExecutionError):
        runtime.single_step()
    assert runtime.state is RuntimeState.FAILED
    assert backend.close_count == 1
    assert not runtime.authority_thread_alive
    runtime.close()
    assert backend.close_count == 1


def test_invalid_lifecycle_request_fails_ticket_not_runtime() -> None:
    backend = FakeBackend()
    runtime = kernel_for(backend)
    runtime.prepare()
    with pytest.raises(InvalidRuntimeStateError) as captured:
        runtime.pause()
    assert captured.value.operation == "pause"
    assert runtime.state is RuntimeState.READY
    runtime.close()


@pytest.mark.parametrize("mode", ["prepare", "step", "tick", "close"])
def test_backend_failure_always_exits_and_attempts_close_once(mode: str) -> None:
    backend = FakeBackend(
        fail_prepare=mode == "prepare",
        fail_step=1 if mode == "step" else None,
        skip_tick=mode == "tick",
        close_error=mode == "close",
    )
    runtime = kernel_for(backend)
    if mode == "prepare":
        with pytest.raises(RuntimeCommandError):
            runtime.prepare()
    else:
        runtime.prepare()
        if mode == "close":
            with pytest.raises(RuntimeCommandError):
                runtime.close()
        else:
            runtime.start()
            with pytest.raises(RuntimeFailedError):
                runtime.wait_for_tick(1, timeout=1)
    if mode == "close":
        assert runtime.state is RuntimeState.FAILED
        assert runtime.authority_thread_alive
        assert backend.close_count == 1
        backend.close_error = False
        assert runtime.close(timeout=1).state is RuntimeState.CLOSED
        assert backend.close_count == 2
        assert not runtime.authority_thread_alive
        return
    runtime.wait_until_terminated(1)
    assert runtime.state is RuntimeState.FAILED
    assert backend.close_count == 1
    assert not runtime.authority_thread_alive
    runtime.close(timeout=1)
    assert runtime.state is RuntimeState.CLOSED
    assert backend.close_count == 1


def test_terminal_close_failure_retries_on_the_original_authority_thread() -> None:
    backend = RetryingCloseBackend(close_failures=1)
    runtime = kernel_for(backend)
    runtime.prepare(timeout=1)

    with pytest.raises(RuntimeCommandError, match="close failure 1"):
        runtime.close(timeout=1)

    original_failure = runtime.failure
    assert runtime.state is RuntimeState.FAILED
    assert runtime.authority_thread_alive
    assert backend.close_count == 1

    assert runtime.close(timeout=1).state is RuntimeState.CLOSED
    assert runtime.failure is original_failure
    assert backend.close_count == 2
    assert set(backend.thread_ids) == {backend.authority_thread_id}
    assert not runtime.authority_thread_alive


def test_runtime_failure_cleanup_failure_is_retried_without_replacing_original_failure() -> None:
    backend = RetryingCloseBackend(close_failures=1, fail_step=1)
    runtime = kernel_for(backend)
    runtime.prepare(timeout=1)
    runtime.start(timeout=1)

    with pytest.raises(RuntimeFailedError):
        runtime.wait_for_tick(1, timeout=1)

    original_failure = runtime.failure
    assert isinstance(original_failure, RuntimeError)
    assert str(original_failure) == "step failed"
    assert runtime.state is RuntimeState.FAILED
    assert runtime.authority_thread_alive
    assert backend.close_count == 1

    assert runtime.close(timeout=1).state is RuntimeState.CLOSED
    assert runtime.failure is original_failure
    assert backend.close_count == 2
    assert set(backend.thread_ids) == {backend.authority_thread_id}
    assert not runtime.authority_thread_alive


def test_consecutive_cleanup_failures_remain_retryable_until_success() -> None:
    backend = RetryingCloseBackend(close_failures=3)
    runtime = kernel_for(backend)
    runtime.prepare(timeout=1)

    for attempt in range(1, 4):
        with pytest.raises(RuntimeCommandError, match=f"close failure {attempt}"):
            runtime.close(timeout=1)
        assert runtime.state is RuntimeState.FAILED
        assert runtime.authority_thread_alive
        assert backend.close_count == attempt

    assert runtime.close(timeout=1).state is RuntimeState.CLOSED
    assert backend.close_count == 4
    assert set(backend.thread_ids) == {backend.authority_thread_id}
    assert not runtime.authority_thread_alive


def test_concurrent_cleanup_retry_has_one_caller_and_one_authority_owner() -> None:
    release_close = threading.Event()
    backend = RetryingCloseBackend(
        close_failures=1,
        close_gate=release_close,
        gate_on_call=2,
    )
    runtime = kernel_for(backend)
    runtime.prepare(timeout=1)
    with pytest.raises(RuntimeCommandError, match="close failure 1"):
        runtime.close(timeout=1)
    backend.close_entered.clear()

    barrier = threading.Barrier(9)
    states: list[RuntimeState] = []
    errors: list[BaseException] = []

    def close() -> None:
        barrier.wait()
        try:
            states.append(runtime.close(timeout=2).state)
        except BaseException as error:
            errors.append(error)

    callers = [threading.Thread(target=close, name=f"cleanup-caller-{index}") for index in range(8)]
    for caller in callers:
        caller.start()
    barrier.wait()
    assert backend.close_entered.wait(1)
    assert backend.close_count == 2
    assert backend.max_active_closers == 1
    release_close.set()
    for caller in callers:
        caller.join(2)

    assert not any(caller.is_alive() for caller in callers)
    assert errors == []
    assert states == [RuntimeState.CLOSED] * 8
    assert backend.close_count == 2
    assert backend.max_active_closers == 1
    assert set(backend.thread_ids) == {backend.authority_thread_id}
    assert not runtime.authority_thread_alive


def test_pending_close_is_settled_when_in_flight_step_failure_wins() -> None:
    release_step = threading.Event()
    backend = RetryingCloseBackend(
        close_failures=0,
        fail_step=1,
        step_gate=release_step,
    )
    runtime = kernel_for(backend)
    runtime.prepare(timeout=1)
    runtime.start(timeout=1)
    assert backend.step_entered.wait(1)
    results: list[RuntimeSnapshot] = []
    errors: list[BaseException] = []

    def close_without_timeout() -> None:
        try:
            results.append(runtime.close(timeout=None))
        except BaseException as error:
            errors.append(error)

    caller = threading.Thread(target=close_without_timeout, name="close-racing-step-failure")
    caller.start()
    deadline = time.monotonic() + 1
    while runtime.terminal_operation != "close" and time.monotonic() < deadline:
        time.sleep(0.001)
    assert runtime.terminal_operation == "close"

    release_step.set()
    caller.join(2)

    assert not caller.is_alive()
    assert errors == []
    assert [snapshot.state for snapshot in results] == [RuntimeState.CLOSED]
    assert isinstance(runtime.failure, RuntimeError)
    assert str(runtime.failure) == "step failed"
    assert backend.close_count == 1
    assert set(backend.thread_ids) == {backend.authority_thread_id}
    assert not runtime.authority_thread_alive
    terminal_events = [
        event
        for event in runtime.event_history
        if event.details.get("operation") == "close"
        and event.kind in {RuntimeEventKind.COMMAND_STARTED, RuntimeEventKind.COMMAND_TERMINATED}
    ]
    assert [event.kind for event in terminal_events] == [
        RuntimeEventKind.COMMAND_STARTED,
        RuntimeEventKind.COMMAND_TERMINATED,
    ]


def test_public_failure_operation_remains_the_original_step_after_cleanup_retry() -> None:
    backend = RetryingCloseBackend(close_failures=1, fail_step=1)
    runtime = kernel_for(backend)
    service = RuntimeService(runtime)
    service.prepare(timeout=1)
    service.start(timeout=1)

    with pytest.raises(RuntimeServiceError):
        service.wait_for_tick(1, timeout=1)

    before = service.failure
    assert before is not None
    assert before.operation == "step"
    assert before.chain[0].message == "step failed"
    assert service.close(timeout=1).state is RuntimeState.CLOSED
    after = service.failure
    assert after is not None
    assert after.operation == "step"
    assert after.chain == before.chain
    assert any(
        event.kind is RuntimeEventKind.FAILED and event.details.get("operation") == "backend.close"
        for event in service.event_history
    )


def _storage_reaches(root: object, targets: tuple[object, ...]) -> bool:
    """Traverse stored values, including weakrefs, without invoking public APIs."""

    pending = [root]
    seen: set[int] = set()
    scalar = (str, bytes, int, float, bool, type(None), FunctionType, ModuleType, type)
    while pending:
        value = pending.pop()
        if any(value is target for target in targets):
            return True
        identity = id(value)
        if identity in seen or isinstance(value, scalar):
            continue
        seen.add(identity)
        if isinstance(value, weakref.ReferenceType):
            referenced = value()
            if referenced is not None:
                pending.append(referenced)
            continue
        if isinstance(value, Mapping):
            pending.extend(value.keys())
            pending.extend(value.values())
            continue
        if isinstance(value, (tuple, list, set, frozenset, deque)):
            pending.extend(value)
            continue
        try:
            storage = object.__getattribute__(value, "__dict__")
        except (AttributeError, TypeError):
            storage = None
        if isinstance(storage, dict):
            pending.extend(storage.values())
        for value_type in type(value).__mro__:
            slots = value_type.__dict__.get("__slots__", ())
            if isinstance(slots, str):
                slots = (slots,)
            for slot in slots:
                if slot in {"__dict__", "__weakref__"}:
                    continue
                with suppress(AttributeError, TypeError):
                    pending.append(object.__getattribute__(value, slot))
        if len(seen) > 10_000:
            raise AssertionError("subscription object-graph traversal exceeded its safety bound")
    return False


def test_public_subscriptions_are_detached_from_kernel_hubs_and_backend_graph() -> None:
    backend = FakeBackend()
    kernel = kernel_for(backend)
    service = RuntimeService(kernel)
    event_subscription = service.subscribe_events()
    observation_subscription = service.observations.subscribe()
    world_state_subscription = service.world_state.subscribe()
    subscriptions = (event_subscription, observation_subscription, world_state_subscription)
    try:
        service.prepare(timeout=1)
        privileged = (kernel, backend, kernel.observations, kernel.world_state)
        assert all(not _storage_reaches(subscription, privileged) for subscription in subscriptions)
    finally:
        for subscription in subscriptions:
            subscription.close()
        service.close(timeout=1)


@pytest.mark.parametrize("hostile_attribute", ("__cause__", "__suppress_context__", "__context__"))
def test_public_failure_sanitizer_contains_hostile_exception_chain_getters(hostile_attribute: str) -> None:
    world = object()
    backend = HostileFailureBackend(hostile_attribute, world)
    service = RuntimeService(kernel_for(backend))

    with pytest.raises(RuntimeServiceError) as caught:
        service.prepare(timeout=1)

    public = caught.value
    assert public.failure.operation == "prepare"
    assert public.failure.chain[0].error_type == "RuntimeCommandError"
    assert any(item.error_type == "HostileChainError" for item in public.failure.chain)
    assert public.failure.chain_truncated
    assert public.__cause__ is None
    assert public.__context__ is None
    assert not _storage_reaches(public, (world, backend.error, backend))
    assert service.close(timeout=1).state is RuntimeState.CLOSED


def test_public_failure_sanitizer_bypasses_hostile_exception_metaclass_name_getter() -> None:
    native = object()

    class HostileNameMeta(type):
        def __getattribute__(cls, name: str):
            if name == "__name__":
                error = RuntimeError("hostile exception type-name getter")
                error.native = native
                raise error
            return super().__getattribute__(name)

    class HostileNamedError(RuntimeError, metaclass=HostileNameMeta):
        pass

    class HostileNamedBackend(FakeBackend):
        def __init__(self) -> None:
            super().__init__()
            self.error = HostileNamedError("provider-origin failure")

        def prepare(self, plan: object, *, seed: int) -> BackendTick:
            del plan, seed
            self._record_thread()
            raise self.error

    backend = HostileNamedBackend()
    service = RuntimeService(kernel_for(backend))

    with pytest.raises(RuntimeServiceError) as caught:
        service.prepare(timeout=1)

    public = caught.value
    assert tuple(item.error_type for item in public.failure.chain) == (
        "RuntimeCommandError",
        "HostileNamedError",
    )
    assert all(type(item.error_type) is str for item in public.failure.chain)
    assert all(not hasattr(item.error_type, "native") for item in public.failure.chain)
    assert public.__cause__ is public.__context__ is None
    assert not _storage_reaches(public, (native, backend.error, backend))
    assert service.close(timeout=1).state is RuntimeState.CLOSED


def test_bad_exception_text_cannot_break_step_failure_cleanup_or_public_sanitization() -> None:
    world = object()
    backend = BadTextStepBackend(world)
    runtime = kernel_for(backend)
    service = RuntimeService(runtime)
    service.prepare(timeout=1)
    service.start(timeout=1)
    service.wait_until_terminated(timeout=1)

    assert service.state is RuntimeState.FAILED
    assert runtime.failure is backend.error
    assert runtime.failure_operation == "step"
    failure = service.failure
    assert failure is not None
    assert failure.operation == "step"
    assert failure.chain[0].error_type == "BadText"
    assert failure.chain[0].message == "<unprintable exception>"
    assert backend.close_count == 1
    assert not service.authority_thread_alive
    assert any(
        event.kind is RuntimeEventKind.FAILED
        and event.details.get("operation") == "step"
        and event.details.get("message") == "<unprintable exception>"
        for event in service.event_history
    )

    with pytest.raises(RuntimeServiceError) as caught:
        service.wait_for_tick(1, timeout=0.1)
    assert caught.value.__cause__ is None
    assert caught.value.__context__ is None
    assert not _storage_reaches(caught.value, (world, backend.error, backend))
    assert service.close(timeout=1).state is RuntimeState.CLOSED


def test_native_carrying_exception_text_is_canonicalized_in_events_and_public_failure() -> None:
    native = object()

    class EvilText(str):
        pass

    class NativeTextError(RuntimeError):
        def __str__(self) -> str:
            message = EvilText("native step failure")
            message.native = native
            return message

    class NativeTextBackend(FakeBackend):
        def step(self) -> BackendTick:
            self._record_thread()
            raise NativeTextError()

    runtime = kernel_for(NativeTextBackend())
    service = RuntimeService(runtime)
    service.prepare(timeout=1)
    service.start(timeout=1)
    service.wait_until_terminated(timeout=1)

    failure = service.failure
    assert failure is not None
    assert type(failure.chain[0].message) is str
    assert failure.chain[0].message == "native step failure"
    failed_event = next(event for event in service.event_history if event.kind is RuntimeEventKind.FAILED)
    assert type(failed_event.details["message"]) is str
    assert failed_event.details["message"] == "native step failure"
    assert not _storage_reaches((failure, failed_event), (native,))

    with pytest.raises(RuntimeServiceError) as caught:
        service.wait_for_tick(1, timeout=0.1)
    assert not _storage_reaches(caught.value, (native,))
    assert service.close(timeout=1).state is RuntimeState.CLOSED


def test_event_subscriptions_reject_after_failed_and_closed_public_states() -> None:
    closed_runtime = kernel_for(FakeBackend())
    closed_service = RuntimeService(closed_runtime)
    assert closed_service.close(timeout=1).state is RuntimeState.CLOSED
    with pytest.raises(RuntimeError, match="event stream is closed"):
        closed_service.subscribe_events()

    failed_runtime = kernel_for(FakeBackend(fail_step=1))
    failed_service = RuntimeService(failed_runtime)
    failed_service.prepare(timeout=1)
    failed_service.start(timeout=1)
    with pytest.raises(RuntimeServiceError):
        failed_service.wait_for_tick(1, timeout=1)
    failed_service.wait_until_terminated(timeout=1)
    assert failed_service.state is RuntimeState.FAILED
    with pytest.raises(RuntimeError, match="event stream is closed"):
        failed_service.subscribe_events()
    assert failed_service.close(timeout=1).state is RuntimeState.CLOSED


def test_subscribe_racing_close_is_either_rejected_or_closed_without_hanging() -> None:
    release_close = threading.Event()
    backend = RetryingCloseBackend(
        close_failures=0,
        close_gate=release_close,
        gate_on_call=1,
    )
    runtime = kernel_for(backend)
    service = RuntimeService(runtime)
    service.prepare(timeout=1)
    results: list[RuntimeSnapshot] = []

    closer = threading.Thread(target=lambda: results.append(service.close(timeout=2)))
    closer.start()
    assert backend.close_entered.wait(1)
    subscription = service.subscribe_events(capacity=64)
    release_close.set()
    closer.join(2)

    assert not closer.is_alive()
    assert [snapshot.state for snapshot in results] == [RuntimeState.CLOSED]
    for _ in range(65):
        try:
            subscription.get(timeout=0.1)
        except RuntimeError as error:
            assert "closed" in str(error)
            break
    else:
        pytest.fail("subscription created during close was never closed")
    with pytest.raises(RuntimeError, match="event stream is closed"):
        service.subscribe_events()


def test_stop_failure_with_closed_backend_is_latched_and_never_false_closed() -> None:
    backend = StopFailureBackend()
    runtime = kernel_for(backend)
    runtime.prepare(timeout=1)

    with pytest.raises(RuntimeCommandError, match="stop failed before backend close"):
        runtime.close(timeout=1)

    assert runtime.state is RuntimeState.FAILED
    assert backend.stop_count == 1
    assert backend.close_count == 1
    assert not runtime.authority_thread_alive
    with pytest.raises(RuntimeFailedError, match="cleanup is incomplete") as retry:
        runtime.close(timeout=1)
    assert isinstance(retry.value.__cause__, RuntimeError)
    assert str(retry.value.__cause__) == "stop failed before backend close"
    assert runtime.state is RuntimeState.FAILED
    terminal = [
        event
        for event in runtime.event_history
        if event.kind is RuntimeEventKind.FAILED and event.details.get("operation") == "cleanup.non_retryable"
    ]
    assert [event.details["stage"] for event in terminal] == ["backend.stop"]


def test_execution_plan_is_consumed_without_runtime_config_guessing() -> None:
    scenario = ScenarioPlan(
        schema="fastsim-scenario-plan/1",
        source=FrozenDict({"authoring_path": "scenario", "kind": "inline"}),
        scene=FrozenDict(),
        behavior=None,
        evaluation=None,
        digest=content_digest({"behavior": None, "evaluation": None, "scene": {}, "schema": "fastsim-scenario-plan/1"}),
    )
    execution_plan = ExecutionPlan(
        schema="fastsim-execution-plan/2",
        name="runtime-test",
        backend="fake",
        runtime=FrozenDict({"seed": 91, "physics_hz": 50.0}),
        scenario=scenario,
        entities=FrozenDict(),
        control=FrozenDict(),
        plugins=FrozenDict(),
        components=(),
        provenance=FrozenDict(),
        authoring_sha256="1" * 64,
        effective_sha256="2" * 64,
        digest="0" * 64,
    )
    backend = FakeBackend(dt=0.02)
    runtime = RuntimeKernel(execution_plan, backend)
    runtime.prepare()
    enter_paused_at_tick_zero(runtime)
    runtime.single_step()
    assert runtime.snapshot.sim_time_seconds == pytest.approx(0.02)
    runtime.close()


def test_runtime_fallback_clock_uses_60_hz_when_plan_omits_physics_rate() -> None:
    assert RuntimeKernel._plan_physics_dt(SimpleNamespace(runtime={"seed": 91})) == pytest.approx(1.0 / 60.0)


def test_deterministic_seed_hook_and_backend_values_across_instances() -> None:
    def run_trace() -> tuple[list[int], list[float]]:
        backend = FakeBackend()
        runtime = kernel_for(backend)
        runtime.observations.register(
            FunctionProvider(
                descriptor("random.value", dtype="float64"),
                lambda context: context.source.read("world", "random.value"),
            )
        )
        values = []
        runtime.prepare()
        values.append(float(runtime.observations.latest("random.value").value[0]))
        runtime.reset()
        values.append(float(runtime.observations.latest("random.value").value[0]))
        seeds = backend.prepare_seeds + backend.reset_seeds
        runtime.close()
        return seeds, values

    assert run_trace() == run_trace()


def test_publication_clock_tracks_variable_time_and_atomic_reset_without_runtime_lock() -> None:
    from fastsim.runtime import RuntimePublicationClock

    backend = FakeBackend(dt=0.013)
    runtime = kernel_for(backend)
    runtime.prepare(timeout=1)
    try:
        runtime.start(timeout=1)
        runtime.wait_for_tick(2)
        runtime.pause(timeout=1)
        backend.dt = 0.021
        state = runtime.single_step(timeout=1)
        before = runtime.publication_clock
        assert before == RuntimePublicationClock(state.generation, state.tick, state.sim_time_seconds)
        assert before.sim_time_s != before.sim_tick / 60
        # The authority lock must not be needed by an audit reader.
        clocks = []
        with runtime._state_lock:
            reader = threading.Thread(target=lambda: clocks.append(runtime.publication_clock))
            reader.start()
            reader.join(1)
            assert not reader.is_alive()
        assert clocks == [before]
        runtime.reset(timeout=1)
        assert runtime.publication_clock == RuntimePublicationClock(2, 0, 0.0)
        assert before.generation == 1  # Previously sampled immutable value is preserved.
    finally:
        runtime.close(timeout=1)
