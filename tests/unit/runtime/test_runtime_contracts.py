from __future__ import annotations

import threading
import time
from dataclasses import dataclass
from types import MappingProxyType

import numpy as np
import pytest

from fastsim.runtime import (
    BackendTick,
    EntityId,
    Freshness,
    InvalidRuntimeStateError,
    MailboxOverflowPolicy,
    MailboxSubmitTimeoutError,
    ObservationDescriptor,
    ObservationError,
    ObservationKey,
    ObservationSchemaError,
    ProviderFailurePolicy,
    RequiredObservationError,
    RuntimeCommandError,
    RuntimeEventKind,
    RuntimeFailedError,
    RuntimeGenerationChangedError,
    RuntimeKernel,
    RuntimeOptions,
    RuntimeState,
    TerminalOperationSupersededError,
    TicketExpiredError,
    TicketState,
    TicketTimeoutError,
    WorldStateFieldSchema,
    WorldStateHistoryUnavailableError,
    WorldStateHub,
    WorldStateMissingError,
    WorldStateSchemaError,
    WorldStateStaleError,
    WorldStateValue,
)
from fastsim.runtime.observations import freeze_observation_value

from .test_runtime_kernel import (
    FakeBackend,
    FunctionProvider,
    RecordCommand,
    _storage_reaches,
    descriptor,
    enter_paused_at_tick_zero,
    kernel_for,
    plan,
)


class EvilWorldArray(np.ndarray):
    """Numeric ndarray subclass carrying a backend-native object out of band."""

    native: object

    def __new__(cls, values: object, native: object):
        instance = np.asarray(values, dtype=np.float64).view(cls)
        instance.native = native
        return instance

    def __array_finalize__(self, source: object | None) -> None:
        if source is not None:
            self.native = getattr(source, "native", None)


def world_value(path: str, value: object, *, max_age_ticks: int = 0) -> WorldStateValue:
    array = np.asarray(value)
    return WorldStateValue(
        WorldStateFieldSchema(
            path=path,
            dtype=str(array.dtype),
            shape=tuple(array.shape),
            unit="dimensionless",
            frame="world",
            provider="tests.trace-backend",
            provider_version="1",
            schema_version="1",
            max_age_ticks=max_age_ticks,
        ),
        value,
    )


class TraceBackend(FakeBackend):
    def __init__(self, *, trace: list[str] | None = None, **kwargs):
        super().__init__(**kwargs)
        self.trace = [] if trace is None else trace

    def prepare(self, plan: object, *, seed: int) -> BackendTick:
        self.trace.append("prepare")
        return super().prepare(plan, seed=seed)

    def reset(self, *, seed: int) -> BackendTick:
        self.trace.append("reset")
        return super().reset(seed=seed)

    def step(self) -> BackendTick:
        self.trace.append("physics")
        return super().step()

    def read_world_state(self):
        self.trace.append("world-read")
        return {"robot.joint_position": world_value("robot.joint_position", np.asarray([self.tick]))}

    def read_observation(self, entity_id: str, provider_key: str) -> object:
        self.trace.append("observation-read")
        return super().read_observation(entity_id, provider_key)


@dataclass
class TraceCommand:
    trace: list[str]
    marker: str = "mutation"

    @property
    def operation(self) -> str:
        return "trace.mutation"

    def execute(self, backend: FakeBackend, context: object) -> str:
        self.trace.append(self.marker)
        return self.marker


def test_prepare_and_reset_publish_same_envelope_tick_zero_world_and_observation() -> None:
    backend = TraceBackend()
    runtime = kernel_for(backend)
    runtime.observations.register(
        FunctionProvider(
            descriptor("clock.tick", dtype="int64"),
            lambda context: context.source.read("world", "clock.tick"),
        )
    )
    prepared = runtime.prepare()
    assert (prepared.generation, prepared.tick) == (1, 0)

    for generation in (1, 2):
        if generation == 2:
            reset = runtime.reset()
            assert (reset.state, reset.generation, reset.tick) == (RuntimeState.READY, 2, 0)
        world = runtime.world_state.snapshot(0, generation=generation)
        observations = runtime.observations.snapshot(0, generation=generation)
        assert world.run_id == observations.run_id == prepared.run_id
        assert (world.generation, world.sim_tick, world.sim_time_s) == (generation, 0, 0.0)
        assert (observations.generation, observations.sim_tick, observations.sim_time_s) == (
            generation,
            0,
            0.0,
        )
        assert world.captured_monotonic_ns == observations.captured_monotonic_ns
        assert world.schema_version and observations.schema_version
        joint = world.values["robot.joint_position"]
        assert (
            joint.schema.path,
            joint.schema.dtype,
            joint.schema.shape,
            joint.schema.unit,
            joint.schema.frame,
            joint.schema.provider,
            joint.schema.schema_version,
        ) == (
            "robot.joint_position",
            "int64",
            (1,),
            "dimensionless",
            "world",
            "tests.trace-backend",
            "1",
        )
    event_kinds = [event.kind for event in runtime.event_history]
    before = event_kinds.index(RuntimeEventKind.BEFORE_RESET)
    world_commit = event_kinds.index(RuntimeEventKind.WORLD_STATE_COMMITTED, before)
    observation_commit = event_kinds.index(RuntimeEventKind.OBSERVATION_COMMITTED, world_commit)
    after = event_kinds.index(RuntimeEventKind.AFTER_RESET, observation_commit)
    complete = event_kinds.index(RuntimeEventKind.RESET, after)
    assert before < world_commit < observation_commit < after < complete
    runtime.close()


def test_world_state_typed_history_missing_stale_and_explicit_allow_stale() -> None:
    hub = WorldStateHub(history_capacity=2, run_id="world-query-test")
    hub.begin_generation(1)
    for tick in range(3):
        hub.commit(
            generation=1,
            sim_tick=tick,
            sim_time_s=tick * 0.01,
            values={"object.pose": world_value("object.pose", np.asarray([tick]), max_age_ticks=0)},
        )
    with pytest.raises(WorldStateHistoryUnavailableError):
        hub.snapshot(0, generation=1)
    with pytest.raises(WorldStateMissingError, match=r"object\.pose"):
        hub.latest("not.present")
    with pytest.raises(WorldStateStaleError):
        hub.latest("object.pose", current_tick=3)
    stale = hub.latest("object.pose", current_tick=3, allow_stale=True)
    assert (stale.freshness, stale.age_ticks) == (Freshness.STALE, 1)
    hub.close()


def test_world_state_subscription_context_manager_closes_deterministically() -> None:
    hub = WorldStateHub(history_capacity=2, run_id="context-managed-subscription")
    hub.begin_generation(1)
    with hub.subscribe(capacity=1) as subscription:
        hub.commit(
            generation=1,
            sim_tick=0,
            sim_time_s=0.0,
            values={"clock.tick": world_value("clock.tick", np.asarray([0]))},
        )
        assert subscription.get(1).sim_tick == 0
    with pytest.raises(RuntimeError, match="closed"):
        subscription.get(0)
    hub.close()


def test_schema_rejects_unknown_frame_unit_nonfinite_and_opaque_value() -> None:
    with pytest.raises(ObservationSchemaError, match="unknown"):
        ObservationDescriptor(
            key=ObservationKey("bad.frame"),
            entity_id=EntityId("world"),
            schema="tests@1",
            shape=(1,),
            dtype="float64",
            frame="mars",
            unit="m",
        )
    with pytest.raises(WorldStateSchemaError, match="unknown"):
        WorldStateFieldSchema(
            path="bad.frame",
            dtype="float64",
            shape=(1,),
            unit="m",
            frame="mars",
            provider="tests",
            provider_version="1",
        )
    with pytest.raises(ObservationSchemaError, match="unit"):
        ObservationDescriptor(
            key=ObservationKey("bad.unit"),
            entity_id=EntityId("world"),
            schema="tests@1",
            shape=(1,),
            dtype="float64",
            frame="world",
            unit="feet",
        )
    with pytest.raises(WorldStateSchemaError, match="non-finite"):
        world_value("bad.nan", np.asarray([np.nan]))

    class Opaque:
        pass

    with pytest.raises(WorldStateSchemaError, match="primitive non-reference"):
        world_value("bad.opaque", Opaque())


def test_nested_freezer_values_are_recursively_immutable() -> None:
    @dataclass
    class Payload:
        points: np.ndarray

    class Custom:
        def __fastsim_freeze__(self):
            return {"labels": ["a", "b"]}

    values = {
        "nested.mapping": {"items": [np.asarray([1, 2], dtype=np.int64)]},
        "nested.dataclass": Payload(np.asarray([3], dtype=np.int64)),
        "nested.custom": Custom(),
    }
    frozen = {key: freeze_observation_value(value) for key, value in values.items()}
    mapping = frozen["nested.mapping"]
    assert isinstance(mapping, MappingProxyType)
    assert isinstance(mapping["items"], tuple)
    with pytest.raises(TypeError):
        mapping["new"] = 1
    with pytest.raises(ValueError):
        mapping["items"][0][0] = 99
    dataclass_value = frozen["nested.dataclass"]
    assert isinstance(dataclass_value, MappingProxyType)
    custom = frozen["nested.custom"]
    assert custom["labels"] == ("a", "b")


def test_camera_freezer_reuses_only_arrays_owned_by_exact_immutable_bytes() -> None:
    packed = bytes(range(24))
    camera = np.frombuffer(packed, dtype=np.uint8).reshape(2, 4, 3)
    assert camera.flags.writeable is False

    frozen_camera = freeze_observation_value(camera)

    assert frozen_camera is camera
    mutable_owner = np.arange(24, dtype=np.uint8).reshape(2, 4, 3)
    mutable_owner.setflags(write=False)
    frozen_mutable_owner = freeze_observation_value(mutable_owner)
    assert frozen_mutable_owner is not mutable_owner
    assert frozen_mutable_owner.flags.writeable is False
    np.testing.assert_array_equal(frozen_mutable_owner, mutable_owner)


@pytest.mark.parametrize(
    ("builtin_type", "value"),
    ((str, "value"), (bytes, b"value"), (int, 7), (float, 1.25), (complex, 1 + 2j)),
    ids=("str", "bytes", "int", "float", "complex"),
)
def test_builtin_scalar_subclasses_are_canonicalized_without_native_identity(builtin_type, value) -> None:
    native = object()
    hostile_type = type(f"Evil{builtin_type.__name__.title()}", (builtin_type,), {})
    hostile = hostile_type(value)
    hostile.native = native

    frozen = freeze_observation_value(hostile)

    assert type(frozen) is builtin_type
    assert frozen == value
    assert not hasattr(frozen, "native")
    assert not _storage_reaches(frozen, (native,))


@pytest.mark.parametrize(
    ("builtin_type", "value", "hostile_methods"),
    (
        (str, "value", ("__str__",)),
        (bytes, b"value", ("__bytes__", "__getitem__")),
        (int, 7, ("__int__",)),
        (float, 1.25, ("__float__",)),
        (complex, 1 + 2j, ("__complex__", "__add__")),
    ),
    ids=("str", "bytes", "int", "float", "complex"),
)
def test_scalar_canonicalization_bypasses_hostile_conversion_overrides(
    builtin_type,
    value,
    hostile_methods,
) -> None:
    def interrupt(*_args, **_kwargs):
        raise KeyboardInterrupt("subclass conversion must not execute")

    hostile_type = type(
        f"Hostile{builtin_type.__name__.title()}",
        (builtin_type,),
        {method: interrupt for method in hostile_methods},
    )
    hostile = hostile_type(value)
    hostile.native = object()

    frozen = freeze_observation_value(hostile)

    assert type(frozen) is builtin_type
    assert frozen == value


def test_string_subclass_mapping_key_is_rejected_before_it_can_enter_a_snapshot() -> None:
    native = object()
    evil_string = type("EvilStr", (str,), {})
    key = evil_string("native-key")
    key.native = native

    with pytest.raises(ObservationSchemaError, match="exact builtin string keys"):
        freeze_observation_value({key: 1})


def test_reference_dtypes_are_rejected_by_world_schema_and_value_boundaries() -> None:
    with pytest.raises(WorldStateSchemaError, match="primitive non-reference"):
        WorldStateFieldSchema(
            path="unsafe.schema",
            dtype="object",
            shape=(1,),
            unit="dimensionless",
            frame="world",
            provider="tests",
            provider_version="1",
        )

    safe_schema = WorldStateFieldSchema(
        path="unsafe.value",
        dtype="float64",
        shape=(1,),
        unit="dimensionless",
        frame="world",
        provider="tests",
        provider_version="1",
    )
    native = object()
    with pytest.raises(WorldStateSchemaError, match="primitive non-reference"):
        WorldStateValue(safe_schema, np.asarray([native], dtype=object))


def test_object_field_numpy_scalar_is_rejected_by_freezer_and_world_value_boundary() -> None:
    native = object()
    structured = np.asarray([(native,)], dtype=[("native", object)])[0]
    assert isinstance(structured, np.void)

    with pytest.raises(ObservationSchemaError, match="primitive non-reference"):
        freeze_observation_value(structured)

    schema = WorldStateFieldSchema(
        path="unsafe.scalar",
        dtype="float64",
        shape=(),
        unit="dimensionless",
        frame="world",
        provider="tests",
        provider_version="1",
    )
    with pytest.raises(WorldStateSchemaError, match="primitive non-reference"):
        WorldStateValue(schema, structured)


def test_world_state_hub_lowers_numeric_array_subclass_without_native_side_channel() -> None:
    native = object()
    value = WorldStateValue(
        WorldStateFieldSchema(
            path="robot.joints",
            dtype="float64",
            shape=(2,),
            unit="rad",
            frame="world",
            provider="tests",
            provider_version="1",
        ),
        EvilWorldArray([0.1, 0.2], native),
    )
    hub = WorldStateHub(history_capacity=2, run_id="array-subclass-lowering")
    hub.begin_generation(1)
    snapshot = hub.commit(
        generation=1,
        sim_tick=0,
        sim_time_s=0.0,
        values={"robot.joints": value},
    )

    frozen = snapshot.values["robot.joints"].value
    assert type(frozen) is np.ndarray
    assert not frozen.flags.writeable
    assert not hasattr(frozen, "native")
    assert not _storage_reaches(snapshot, (native,))
    hub.close()


def test_world_state_schema_and_snapshot_canonicalize_string_subclasses() -> None:
    native = object()

    class EvilStr(str):
        def __str__(self) -> str:
            raise KeyboardInterrupt("string conversion override must not execute")

    class EvilInt(int):
        def __int__(self) -> int:
            raise KeyboardInterrupt("integer conversion override must not execute")

    class EvilFloat(float):
        def __float__(self) -> float:
            raise KeyboardInterrupt("float conversion override must not execute")

    def evil(value: str) -> EvilStr:
        result = EvilStr(value)
        result.native = native
        return result

    def evil_int(value: int) -> EvilInt:
        result = EvilInt(value)
        result.native = native
        return result

    def evil_float(value: float) -> EvilFloat:
        result = EvilFloat(value)
        result.native = native
        return result

    schema = WorldStateFieldSchema(
        path=evil("robot.joints"),
        dtype=evil("float64"),
        shape=(evil_int(2),),
        unit=evil("rad"),
        frame=evil("robot.base"),
        provider=evil("tests.provider"),
        provider_version=evil("1"),
        schema_version=evil("1"),
        max_age_ticks=evil_int(0),
    )
    value = WorldStateValue(schema, np.asarray([0.1, 0.2], dtype=np.float64))
    hub = WorldStateHub(history_capacity=2, run_id=evil("world-state-run"))
    hub.begin_generation(evil_int(1))
    snapshot = hub.commit(
        generation=evil_int(1),
        sim_tick=evil_int(0),
        sim_time_s=evil_float(0.0),
        values={"robot.joints": value},
        captured_monotonic_ns=evil_int(1),
    )

    assert not _storage_reaches(schema, (native,))
    assert not _storage_reaches(snapshot, (native,))
    for field in (
        schema.path,
        schema.dtype,
        schema.unit,
        schema.frame,
        schema.provider,
        schema.provider_version,
        schema.schema_version,
        snapshot.run_id,
        snapshot.schema_version,
    ):
        assert type(field) is str
    for field in (
        schema.shape[0],
        schema.max_age_ticks,
        snapshot.generation,
        snapshot.sim_tick,
        snapshot.sequence,
        snapshot.captured_monotonic_ns,
    ):
        assert type(field) is int
    assert type(snapshot.sim_time_s) is float
    hub.close()


def test_world_state_snapshot_rejects_string_subclass_keys() -> None:
    schema = WorldStateFieldSchema(
        path="robot.joints",
        dtype="float64",
        shape=(1,),
        unit="rad",
        frame="world",
        provider="tests",
        provider_version="1",
    )
    value = WorldStateValue(schema, np.asarray([0.1], dtype=np.float64))
    key_type = type("EvilStr", (str,), {})
    key = key_type("robot.joints")
    key.native = object()
    hub = WorldStateHub(run_id="world-key-rejection")
    hub.begin_generation(1)

    with pytest.raises(WorldStateSchemaError, match="exact builtin string keys"):
        hub.commit(
            generation=1,
            sim_tick=0,
            sim_time_s=0.0,
            values={key: value},
        )
    hub.close()


class LifecycleProvider(FunctionProvider):
    def __init__(self, key: str, trace: list[tuple[str, int | None]], *, close_error: bool = False):
        super().__init__(descriptor(key, dtype="int64"), lambda context: np.asarray([context.tick]))
        self.trace = trace
        self.close_error = close_error

    def prepare(self, context) -> None:
        self.trace.append((f"{self.descriptor.key}.prepare", context.generation))

    def reset(self, context) -> None:
        self.trace.append((f"{self.descriptor.key}.reset", context.generation))

    def close(self) -> None:
        self.trace.append((f"{self.descriptor.key}.close", None))
        if self.close_error:
            raise RuntimeError("provider close failed")


def test_provider_lifecycle_generation_alignment_reverse_close_and_close_once() -> None:
    trace: list[tuple[str, int | None]] = []
    runtime = kernel_for(FakeBackend())
    runtime.observations.register(LifecycleProvider("provider.first", trace))
    runtime.observations.register(LifecycleProvider("provider.second", trace))
    runtime.prepare()
    runtime.reset()
    runtime.reset()
    runtime.close()
    runtime.close()
    assert trace == [
        ("provider.first.prepare", 1),
        ("provider.second.prepare", 1),
        ("provider.first.reset", 2),
        ("provider.second.reset", 2),
        ("provider.first.reset", 3),
        ("provider.second.reset", 3),
        ("provider.second.close", None),
        ("provider.first.close", None),
    ]


def test_provider_close_fault_is_observable_but_other_cleanup_continues() -> None:
    trace: list[tuple[str, int | None]] = []
    backend = FakeBackend()
    runtime = kernel_for(backend)
    runtime.observations.register(LifecycleProvider("provider.first", trace))
    runtime.observations.register(LifecycleProvider("provider.failing", trace, close_error=True))
    runtime.prepare()
    with pytest.raises(RuntimeCommandError, match=r"provider\.failing"):
        runtime.close(timeout=1)
    assert runtime.state is RuntimeState.FAILED
    assert trace[-2:] == [
        ("provider.failing.close", None),
        ("provider.first.close", None),
    ]
    assert backend.close_count == 1
    with pytest.raises(RuntimeFailedError, match="cleanup is incomplete") as retry:
        runtime.close(timeout=1)
    assert isinstance(retry.value.__cause__, ObservationError)
    assert runtime.state is RuntimeState.FAILED
    assert backend.close_count == 1
    assert not runtime.authority_thread_alive
    terminal = [
        event
        for event in runtime.event_history
        if event.kind is RuntimeEventKind.FAILED and event.details.get("operation") == "cleanup.non_retryable"
    ]
    assert [event.details["stage"] for event in terminal] == ["observations.close"]


def test_running_tick_trace_places_mutation_between_before_step_and_physics() -> None:
    trace: list[str] = []
    backend = TraceBackend(trace=trace)
    runtime = RuntimeKernel(
        plan(dt=backend.dt),
        backend,
        options=RuntimeOptions(step_pacing_seconds=0.002),
    )
    runtime.observations.register(
        FunctionProvider(
            descriptor("clock.tick", dtype="int64"),
            lambda context: context.source.read("world", "clock.tick"),
        )
    )
    runtime.add_callback(RuntimeEventKind.BEFORE_STEP, lambda event: trace.append("before-step"))
    runtime.add_callback(RuntimeEventKind.AFTER_STEP, lambda event: trace.append("after-step"))
    runtime.prepare()
    trace.clear()
    runtime.start()
    ticket = runtime.submit_authority(TraceCommand(trace))
    assert ticket.result(1) == "mutation"
    runtime.pause()
    index = trace.index("mutation")
    assert trace[index - 1 : index + 5] == [
        "before-step",
        "mutation",
        "physics",
        "world-read",
        "observation-read",
        "after-step",
    ]
    runtime.close()


def test_reset_barrier_rejects_pre_reset_mutation_instead_of_crossing_generation() -> None:
    backend = FakeBackend()
    runtime = kernel_for(backend)
    runtime.prepare()
    entered = threading.Event()
    release = threading.Event()
    blocker = runtime.submit_authority(RecordCommand(0, entered, release))
    assert entered.wait(1)
    reset = runtime.request_reset()
    stale = runtime.submit_authority(RecordCommand(1))
    release.set()
    assert blocker.result(1) == 0
    assert reset.result(1).generation == 2
    with pytest.raises(RuntimeGenerationChangedError):
        stale.result(1)
    assert stale.state is TicketState.FAILED
    assert backend.command_order == [0]
    runtime.close()


def test_execute_deadline_expiry_is_distinct_from_nonmutating_wait_timeout() -> None:
    backend = FakeBackend()
    runtime = kernel_for(backend)
    runtime.prepare()
    entered = threading.Event()
    release = threading.Event()
    blocker = runtime.submit_authority(RecordCommand(0, entered, release))
    assert entered.wait(1)
    expiring = runtime.submit_authority(RecordCommand(1), execute_deadline_seconds=0.01)
    waiting = runtime.submit_authority(RecordCommand(2))
    with pytest.raises(TicketTimeoutError):
        waiting.result(0.005)
    assert waiting.state is TicketState.PENDING
    time.sleep(0.02)
    release.set()
    assert blocker.result(1) == 0
    with pytest.raises(TicketExpiredError):
        expiring.result(1)
    assert expiring.state is TicketState.EXPIRED
    assert waiting.result(1) == 2
    assert backend.command_order == [0, 2]
    runtime.close()


def test_blocking_mailbox_overflow_has_bounded_submit_timeout() -> None:
    backend = FakeBackend()
    runtime = RuntimeKernel(
        plan(),
        backend,
        options=RuntimeOptions(
            mailbox_capacity=1,
            mailbox_overflow_policy=MailboxOverflowPolicy.BLOCK_WITH_TIMEOUT,
            mailbox_submit_timeout_seconds=0.02,
            step_pacing_seconds=0.0,
        ),
    )
    runtime.prepare()
    entered = threading.Event()
    release = threading.Event()
    blocker = runtime.submit_authority(RecordCommand(0, entered, release))
    assert entered.wait(1)
    queued = runtime.submit_authority(RecordCommand(1))
    started = time.monotonic()
    with pytest.raises(MailboxSubmitTimeoutError):
        runtime.submit_authority(RecordCommand(2))
    elapsed = time.monotonic() - started
    assert 0.015 <= elapsed < 0.2
    assert runtime.mailbox_size <= 1
    release.set()
    assert blocker.result(1) == 0
    assert queued.result(1) == 1
    runtime.close()


def test_provider_failure_defaults_fail_fast_and_isolation_is_explicit() -> None:
    backend = FakeBackend()
    runtime = kernel_for(backend)
    runtime.observations.register(
        FunctionProvider(
            ObservationDescriptor(
                key=ObservationKey("default.failure"),
                entity_id=EntityId("world"),
                schema="tests@1",
                shape=(1,),
                dtype="float64",
                frame="world",
                unit="dimensionless",
                required=False,
            ),
            lambda context: (_ for _ in ()).throw(RuntimeError("provider failed")),
        )
    )
    with pytest.raises(RequiredObservationError):
        runtime.prepare()
    runtime.wait_until_terminated(1)
    assert runtime.state is RuntimeState.FAILED
    event = next(event for event in runtime.event_history if event.kind is RuntimeEventKind.PROVIDER_FAILED)
    assert event.details["failure_policy"] == "fail_runtime"
    runtime.close()

    isolated = kernel_for(FakeBackend())
    isolated.observations.register(
        FunctionProvider(
            ObservationDescriptor(
                key=ObservationKey("explicit.isolate"),
                entity_id=EntityId("world"),
                schema="tests@1",
                shape=(1,),
                dtype="float64",
                frame="world",
                unit="dimensionless",
                failure_policy=ProviderFailurePolicy.ISOLATE,
            ),
            lambda context: (_ for _ in ()).throw(RuntimeError("isolated")),
        )
    )
    isolated.prepare()
    assert isolated.state is RuntimeState.READY
    assert isolated.observations.latest_snapshot().values["explicit.isolate"].freshness is Freshness.ERROR
    with pytest.raises(ObservationError, match="isolated"):
        isolated.observations.latest("explicit.isolate")
    isolated.close()


def test_callback_dispatch_snapshot_is_stable_and_slow_callback_is_observable() -> None:
    runtime = RuntimeKernel(
        plan(),
        FakeBackend(),
        options=RuntimeOptions(step_pacing_seconds=0.0, callback_budget_seconds=0.001),
    )
    runtime.prepare()
    enter_paused_at_tick_zero(runtime)
    calls: list[str] = []
    token_b = 0

    def callback_a(event) -> None:
        calls.append("A")
        runtime.remove_callback(token_b)
        time.sleep(0.002)

    runtime.add_callback(RuntimeEventKind.BEFORE_STEP, callback_a)
    token_b = runtime.add_callback(
        RuntimeEventKind.BEFORE_STEP,
        lambda event: calls.append("B"),
    )
    runtime.single_step()
    runtime.single_step()
    assert calls == ["A", "B", "A"]
    slow = [event for event in runtime.event_history if event.kind is RuntimeEventKind.CALLBACK_SLOW]
    assert len(slow) == 2
    assert all(event.details["callback"] == "callback_a" for event in slow)
    runtime.close()


def test_blocked_callback_close_timeout_is_bounded_then_terminal_completes() -> None:
    entered = threading.Event()
    release = threading.Event()
    backend = FakeBackend()
    runtime = RuntimeKernel(
        plan(),
        backend,
        options=RuntimeOptions(step_pacing_seconds=0.0, callback_budget_seconds=0.001),
    )
    runtime.prepare()
    enter_paused_at_tick_zero(runtime)

    def blocking_callback(event) -> None:
        entered.set()
        assert release.wait(1)

    runtime.add_callback(RuntimeEventKind.BEFORE_STEP, blocking_callback, name="blocking")
    worker_errors: list[BaseException] = []

    def step() -> None:
        try:
            runtime.single_step(timeout=1)
        except BaseException as error:
            worker_errors.append(error)

    worker = threading.Thread(target=step)
    worker.start()
    assert entered.wait(1)
    started = time.monotonic()
    with pytest.raises((TicketTimeoutError, TimeoutError)):
        runtime.close(timeout=0.02)
    assert time.monotonic() - started < 0.15
    release.set()
    worker.join(1)
    runtime.wait_until_terminated(1)
    assert not worker_errors
    assert runtime.state is RuntimeState.CLOSED
    assert backend.close_count == 1


def test_concurrent_snapshot_readers_never_observe_torn_tick_envelopes() -> None:
    runtime = kernel_for(FakeBackend(), observation_history_capacity=128)
    runtime.observations.register(
        FunctionProvider(
            descriptor("clock.tick", dtype="int64"),
            lambda context: context.source.read("world", "clock.tick"),
        )
    )
    runtime.prepare()
    enter_paused_at_tick_zero(runtime)
    stop = threading.Event()
    errors: list[str] = []

    def read() -> None:
        while not stop.is_set():
            observation = runtime.observations.latest_snapshot()
            world = runtime.world_state.latest_snapshot()
            sample = observation.values["clock.tick"]
            if int(sample.value[0]) != observation.sim_tick:
                errors.append("observation tick torn")
            if int(world.values["runtime.sim_tick"].value) != world.sim_tick:
                errors.append("world tick torn")

    readers = [threading.Thread(target=read) for _ in range(4)]
    for reader in readers:
        reader.start()
    for _ in range(50):
        runtime.single_step()
    stop.set()
    for reader in readers:
        reader.join(1)
    assert not errors
    runtime.close()


@pytest.mark.parametrize("target_state", ["new", "failed", "stopped", "closed"])
def test_stop_illegal_states_are_typed_and_have_zero_side_effects(target_state: str) -> None:
    backend = FakeBackend(fail_prepare=target_state == "failed")
    runtime = kernel_for(backend)
    if target_state == "failed":
        with pytest.raises(RuntimeCommandError):
            runtime.prepare()
        runtime.wait_until_terminated(1)
    elif target_state == "stopped":
        runtime.prepare()
        runtime.stop()
    elif target_state == "closed":
        runtime.close()
    before = runtime.snapshot
    backend_counts = (
        len(backend.prepare_seeds),
        len(backend.reset_seeds),
        backend.tick,
        backend.close_count,
        tuple(backend.command_order),
    )
    with pytest.raises(InvalidRuntimeStateError) as captured:
        runtime.stop(timeout=0.01)
    after = runtime.snapshot
    assert captured.value.operation == "stop"
    assert captured.value.current_state == target_state
    assert captured.value.allowed_states == ("ready", "running", "paused")
    assert (after.state, after.generation, after.tick, after.sim_time_seconds) == (
        before.state,
        before.generation,
        before.tick,
        before.sim_time_seconds,
    )
    assert (
        len(backend.prepare_seeds),
        len(backend.reset_seeds),
        backend.tick,
        backend.close_count,
        tuple(backend.command_order),
    ) == backend_counts
    if runtime.state is not RuntimeState.CLOSED:
        runtime.close()


def test_close_terminal_explicitly_subsumes_later_stop_request() -> None:
    gate = threading.Event()
    backend = FakeBackend(step_gate=gate)
    runtime = kernel_for(backend)
    runtime.prepare()
    runtime.start()
    assert backend.step_entered.wait(1)
    close_result: list[object] = []

    def close() -> None:
        try:
            close_result.append(runtime.close(timeout=1))
        except BaseException as error:
            close_result.append(error)

    closer = threading.Thread(target=close)
    closer.start()
    deadline = time.monotonic() + 1
    while runtime.terminal_operation != "close" and time.monotonic() < deadline:
        time.sleep(0.001)
    assert runtime.terminal_operation == "close"
    with pytest.raises(TerminalOperationSupersededError) as captured:
        runtime.stop(timeout=0.1)
    assert captured.value.requested_operation == "stop"
    assert captured.value.winning_operation == "close"
    gate.set()
    closer.join(1)
    assert len(close_result) == 1
    assert not isinstance(close_result[0], BaseException)
    assert close_result[0].state is RuntimeState.CLOSED
    assert backend.close_count == 1


def test_stop_then_close_has_linearized_stopped_and_closed_results() -> None:
    gate = threading.Event()
    backend = FakeBackend(step_gate=gate)
    runtime = kernel_for(backend)
    runtime.prepare()
    runtime.start()
    assert backend.step_entered.wait(1)
    stop_result: list[object] = []

    def stop() -> None:
        try:
            stop_result.append(runtime.stop(timeout=1))
        except BaseException as error:
            stop_result.append(error)

    stopper = threading.Thread(target=stop)
    stopper.start()
    deadline = time.monotonic() + 1
    while runtime.terminal_operation != "stop" and time.monotonic() < deadline:
        time.sleep(0.001)
    assert runtime.terminal_operation == "stop"
    close_result: list[object] = []

    def close() -> None:
        try:
            close_result.append(runtime.close(timeout=1))
        except BaseException as error:
            close_result.append(error)

    closer = threading.Thread(target=close)
    closer.start()
    gate.set()
    stopper.join(1)
    closer.join(1)
    assert stop_result[0].state is RuntimeState.STOPPED
    assert close_result[0].state is RuntimeState.CLOSED
    assert runtime.state is RuntimeState.CLOSED
    assert backend.close_count == 1


_INVALID_STABLE_TRANSITIONS = [
    *[("new", operation) for operation in ("start", "pause", "resume", "single_step", "reset", "stop", "synchronize")],
    *[("ready", operation) for operation in ("prepare", "pause", "resume", "single_step")],
    *[("paused", operation) for operation in ("prepare", "start", "pause")],
    *[
        ("stopped", operation)
        for operation in ("prepare", "start", "pause", "resume", "single_step", "reset", "stop", "synchronize")
    ],
    *[
        ("failed", operation)
        for operation in ("prepare", "start", "pause", "resume", "single_step", "reset", "stop", "synchronize")
    ],
    *[
        ("closed", operation)
        for operation in ("prepare", "start", "pause", "resume", "single_step", "reset", "stop", "synchronize")
    ],
]


@pytest.mark.parametrize(("target_state", "operation"), _INVALID_STABLE_TRANSITIONS)
def test_full_stable_state_invalid_transition_matrix_has_zero_side_effects(
    target_state: str,
    operation: str,
) -> None:
    backend = FakeBackend(fail_prepare=target_state == "failed")
    runtime = kernel_for(backend)
    if target_state == "ready":
        runtime.prepare()
    elif target_state == "paused":
        runtime.prepare()
        enter_paused_at_tick_zero(runtime)
    elif target_state == "stopped":
        runtime.prepare()
        runtime.stop()
    elif target_state == "failed":
        with pytest.raises(RuntimeCommandError):
            runtime.prepare()
        runtime.wait_until_terminated(1)
    elif target_state == "closed":
        runtime.close()
    before = runtime.snapshot
    before_counts = (
        len(backend.prepare_seeds),
        len(backend.reset_seeds),
        len(backend.thread_ids),
        backend.tick,
        backend.close_count,
        tuple(backend.command_order),
    )
    with pytest.raises(InvalidRuntimeStateError) as captured:
        getattr(runtime, operation)(timeout=0.1)
    after = runtime.snapshot
    assert captured.value.operation == operation
    assert captured.value.current_state == target_state
    assert captured.value.allowed_states
    assert (after.state, after.generation, after.tick, after.sim_time_seconds) == (
        before.state,
        before.generation,
        before.tick,
        before.sim_time_seconds,
    )
    assert (
        len(backend.prepare_seeds),
        len(backend.reset_seeds),
        len(backend.thread_ids),
        backend.tick,
        backend.close_count,
        tuple(backend.command_order),
    ) == before_counts
    if runtime.state is not RuntimeState.CLOSED:
        runtime.close()


@pytest.mark.parametrize("operation", ["prepare", "start", "resume", "single_step"])
def test_running_invalid_transition_matrix_has_zero_operation_side_effects(operation: str) -> None:
    gate = threading.Event()
    backend = FakeBackend(step_gate=gate)
    runtime = kernel_for(backend)
    runtime.prepare()
    runtime.start()
    assert backend.step_entered.wait(1)
    before = runtime.snapshot
    before_counts = (
        len(backend.prepare_seeds),
        len(backend.reset_seeds),
        len(backend.thread_ids),
        backend.tick,
        backend.close_count,
    )
    with pytest.raises(InvalidRuntimeStateError) as captured:
        getattr(runtime, operation)(timeout=0.1)
    after = runtime.snapshot
    assert captured.value.operation == operation
    assert captured.value.current_state == "running"
    assert (after.state, after.generation, after.tick, after.sim_time_seconds) == (
        before.state,
        before.generation,
        before.tick,
        before.sim_time_seconds,
    )
    assert (
        len(backend.prepare_seeds),
        len(backend.reset_seeds),
        len(backend.thread_ids),
        backend.tick,
        backend.close_count,
    ) == before_counts
    pause = runtime.request_pause()
    gate.set()
    assert pause.result(1).state is RuntimeState.PAUSED
    runtime.close()
