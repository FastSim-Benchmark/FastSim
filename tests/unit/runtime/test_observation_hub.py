from __future__ import annotations

import threading

import numpy as np
import pytest

from fastsim.runtime import (
    EntityId,
    Freshness,
    ObservationChannelEnvelope,
    ObservationChannelGenerationBarrier,
    ObservationDescriptor,
    ObservationGenerationBarrier,
    ObservationHistoryUnavailableError,
    ObservationHub,
    ObservationKey,
    ObservationMissingError,
    ObservationSchemaError,
    ObservationSnapshot,
    ObservationStaleError,
    RequiredObservationError,
    RuntimeEventKind,
    RuntimeKernel,
    RuntimeOptions,
    RuntimeService,
    RuntimeState,
    SubscriptionOverflowPolicy,
)

from .test_runtime_kernel import (
    FakeBackend,
    FunctionProvider,
    _storage_reaches,
    descriptor,
    enter_paused_at_tick_zero,
    kernel_for,
)


class EvilArray(np.ndarray):
    """Numeric ndarray subclass carrying a backend-native object out of band."""

    native: object

    def __new__(cls, values: object, native: object):
        instance = np.asarray(values, dtype=np.float64).view(cls)
        instance.native = native
        return instance

    def __array_finalize__(self, source: object | None) -> None:
        if source is not None:
            self.native = getattr(source, "native", None)


class MutableDescriptorProvider:
    def __init__(self, registered_descriptor, sample):
        self._registered_descriptor = registered_descriptor
        self._sample = sample
        self.reject_descriptor_reads = False

    @property
    def descriptor(self):
        if self.reject_descriptor_reads:
            raise RuntimeError("descriptor must not be queried after registration")
        return self._registered_descriptor

    def sample(self, context):
        return self._sample(context)


def test_same_tick_atomic_snapshot_metadata_and_immutable_values() -> None:
    backend = FakeBackend()
    runtime = kernel_for(backend)
    runtime.observations.register(
        FunctionProvider(
            descriptor("clock.tick", dtype="int64"),
            lambda context: context.source.read("world", "clock.tick"),
        )
    )
    runtime.observations.register(
        FunctionProvider(
            descriptor("clock.time", dtype="float64"),
            lambda context: context.source.read("world", "clock.time"),
        )
    )
    runtime.prepare()
    enter_paused_at_tick_zero(runtime)
    runtime.single_step()

    snapshot = runtime.observations.latest_snapshot()
    assert snapshot is not None
    assert (snapshot.tick, snapshot.generation) == (1, 2)
    assert list(snapshot.values) == ["clock.tick", "clock.time"]
    assert {sample.tick for sample in snapshot.values.values()} == {1}
    assert {sample.generation for sample in snapshot.values.values()} == {2}
    assert {sample.sim_time_seconds for sample in snapshot.values.values()} == {0.01}
    tick_sample = snapshot.values["clock.tick"]
    assert tick_sample.schema == "fastsim.test@1"
    assert tick_sample.shape == (1,)
    assert tick_sample.dtype == "int64"
    assert tick_sample.frame == "world"
    assert tick_sample.unit == "dimensionless"
    assert tick_sample.provider == "clock.tick"
    assert tick_sample.provider_version == "1"
    assert tick_sample.schema_version == "1"
    assert snapshot.run_id == runtime.snapshot.run_id
    assert snapshot.captured_monotonic_ns > 0
    assert tick_sample.provenance["provider_key"] == "clock.tick"
    with pytest.raises(ValueError):
        tick_sample.value[0] = 99
    with pytest.raises(TypeError):
        snapshot.values["new"] = tick_sample
    runtime.close()


def test_object_array_is_isolated_without_leaking_native_identity_into_observation_snapshot() -> None:
    native = object()
    provider = FunctionProvider(
        descriptor("unsafe.object-array", dtype="float64"),
        lambda context: np.asarray([native], dtype=object),
    )
    hub = ObservationHub(run_id="object-array-isolation")
    hub.register(provider)
    hub.begin_generation(1)

    result = hub.collect(
        tick=0,
        sim_time_seconds=0.0,
        generation=1,
        read=lambda *_: None,
    )

    sample = result.snapshot.values["unsafe.object-array"]
    assert sample.freshness is Freshness.ERROR
    assert sample.value is None
    assert result.failures[0].code == "schema"
    assert "primitive non-reference" in result.failures[0].message
    assert not _storage_reaches(result.snapshot, (native,))
    hub.close()


def test_object_field_numpy_scalar_is_isolated_without_leaking_native_identity() -> None:
    native = object()
    structured = np.asarray([(native,)], dtype=[("native", object)])[0]
    scalar_descriptor = descriptor("unsafe.object-scalar", dtype="float64")
    provider = FunctionProvider(scalar_descriptor, lambda context: structured)
    hub = ObservationHub(run_id="object-scalar-isolation")
    hub.register(provider)
    hub.begin_generation(1)

    result = hub.collect(
        tick=0,
        sim_time_seconds=0.0,
        generation=1,
        read=lambda *_: None,
    )

    sample = result.snapshot.values["unsafe.object-scalar"]
    assert isinstance(structured, np.void)
    assert sample.freshness is Freshness.ERROR
    assert sample.value is None
    assert "primitive non-reference" in result.failures[0].message
    assert not _storage_reaches(result.snapshot, (native,))
    hub.close()


def test_numeric_ndarray_subclass_is_lowered_to_readonly_base_array_without_side_channel() -> None:
    native = object()
    provider = FunctionProvider(
        descriptor("safe.numeric-array", dtype="float64"),
        lambda context: EvilArray([1.0], native),
    )
    hub = ObservationHub(run_id="array-subclass-lowering")
    hub.register(provider)
    hub.begin_generation(1)

    result = hub.collect(
        tick=0,
        sim_time_seconds=0.0,
        generation=1,
        read=lambda *_: None,
    )

    value = result.snapshot.values["safe.numeric-array"].value
    assert type(value) is np.ndarray
    assert not value.flags.writeable
    assert not hasattr(value, "native")
    assert not _storage_reaches(result.snapshot, (native,))
    hub.close()


def test_provider_descriptor_is_cached_and_bad_exception_text_remains_isolated() -> None:
    class BadText(RuntimeError):
        def __str__(self) -> str:
            raise RuntimeError("injected __str__ failure")

    cached = descriptor("cached.descriptor", dtype="float64")
    provider = MutableDescriptorProvider(cached, lambda context: (_ for _ in ()).throw(BadText()))
    hub = ObservationHub(run_id="cached-descriptor")
    hub.register(provider)
    provider.reject_descriptor_reads = True
    hub.begin_generation(1)

    result = hub.collect(
        tick=0,
        sim_time_seconds=0.0,
        generation=1,
        read=lambda *_: None,
    )

    assert hub.descriptors == (cached,)
    assert result.snapshot.values["cached.descriptor"].freshness is Freshness.ERROR
    assert result.snapshot.values["cached.descriptor"].error_message == "<unprintable exception>"
    assert result.failures[0].message == "<unprintable exception>"
    hub.close()


def test_isolated_provider_error_text_is_canonicalized_without_native_identity() -> None:
    native = object()

    class EvilText(str):
        pass

    class NativeTextError(RuntimeError):
        def __str__(self) -> str:
            message = EvilText("provider failed")
            message.native = native
            return message

    hub = ObservationHub(run_id="native-text-isolation")
    hub.register(
        FunctionProvider(
            descriptor("isolated.failure", dtype="float64"),
            lambda context: (_ for _ in ()).throw(NativeTextError()),
        )
    )
    hub.begin_generation(1)

    result = hub.collect(
        tick=0,
        sim_time_seconds=0.0,
        generation=1,
        read=lambda *_: None,
    )

    sample = result.snapshot.values["isolated.failure"]
    assert type(sample.error_message) is str
    assert sample.error_message == "provider failed"
    assert type(result.failures[0].message) is str
    assert not _storage_reaches(result, (native,))
    hub.close()


def test_public_descriptor_and_snapshot_canonicalize_all_string_subclasses() -> None:
    native = object()

    class EvilStr(str):
        def __str__(self) -> str:
            raise KeyboardInterrupt("string conversion override must not execute")

    class EvilInt(int):
        def __int__(self) -> int:
            raise KeyboardInterrupt("integer conversion override must not execute")

    def evil(value: str) -> EvilStr:
        result = EvilStr(value)
        result.native = native
        return result

    evil_size = EvilInt(1)
    evil_size.native = native
    evil_age = EvilInt(0)
    evil_age.native = native

    public_descriptor = ObservationDescriptor(
        key=ObservationKey(evil("sensor.value")),
        entity_id=EntityId(evil("robot")),
        schema=evil("tests.scalar@1"),
        shape=(evil_size,),
        dtype=evil("float64"),
        frame=evil("robot.sensor"),
        unit=evil("dimensionless"),
        provider=evil("tests.provider"),
        provider_version=evil("1"),
        schema_version=evil("1"),
        provenance={"source": evil("backend")},
        max_age_ticks=evil_age,
    )
    runtime = kernel_for(FakeBackend())
    service = RuntimeService(runtime)
    runtime.observations.register(
        FunctionProvider(public_descriptor, lambda context: np.asarray([1.0], dtype=np.float64))
    )

    assert service.observations.descriptors == (public_descriptor,)
    assert not _storage_reaches(service.observations.descriptors, (native,))
    service.prepare(timeout=1)
    snapshot = service.observations.latest_snapshot()
    assert not _storage_reaches(snapshot, (native,))
    sample = snapshot.values["sensor.value"]
    for value in (
        sample.key.value,
        sample.entity_id.value,
        sample.schema,
        sample.dtype,
        sample.frame,
        sample.unit,
        sample.provider,
        sample.provider_version,
        sample.schema_version,
        sample.run_id,
        sample.provenance["source"],
    ):
        assert type(value) is str
    assert type(sample.shape[0]) is int
    assert type(public_descriptor.max_age_ticks) is int
    service.close(timeout=1)


def test_observation_provenance_rejects_string_subclass_keys() -> None:
    key_type = type("EvilStr", (str,), {})
    key = key_type("native")
    key.native = object()

    with pytest.raises(ObservationSchemaError, match="exact builtin string keys"):
        ObservationDescriptor(
            key=ObservationKey("sensor.value"),
            entity_id=EntityId("robot"),
            schema="tests@1",
            shape=(1,),
            dtype="float64",
            provenance={key: "value"},
        )


@pytest.mark.parametrize("unsafe_dtype", ("object", "V8"))
def test_observation_descriptor_rejects_reference_and_nonprimitive_dtypes(unsafe_dtype: str) -> None:
    with pytest.raises(ObservationSchemaError, match="primitive non-reference"):
        descriptor("unsafe.dtype", dtype=unsafe_dtype)


def test_generation_isolation_by_tick_and_freshness_query() -> None:
    backend = FakeBackend()
    runtime = kernel_for(backend)
    runtime.observations.register(
        FunctionProvider(
            descriptor("clock.tick", dtype="int64", max_age_ticks=0),
            lambda context: context.source.read("world", "clock.tick"),
        )
    )
    runtime.prepare()
    generation_one = runtime.observations.snapshot(0, generation=1)
    assert generation_one is not None
    with pytest.raises(ObservationStaleError):
        runtime.observations.latest("clock.tick", current_tick=2)
    stale = runtime.observations.latest("clock.tick", current_tick=2, allow_stale=True)
    assert stale.freshness is Freshness.STALE
    assert stale.age_ticks == 2

    runtime.reset()
    assert runtime.snapshot.generation == 2
    assert runtime.observations.latest_snapshot().tick == 0
    with pytest.raises(ObservationHistoryUnavailableError):
        runtime.observations.snapshot(1)
    assert runtime.observations.snapshot(0, generation=1) is generation_one
    generation_two = runtime.observations.snapshot(0)
    assert generation_two is not None
    assert generation_two.generation == 2
    runtime.close()


def test_missing_and_optional_provider_errors_are_explicit_but_isolated() -> None:
    backend = FakeBackend()
    runtime = kernel_for(backend)
    runtime.observations.register(
        FunctionProvider(
            descriptor("missing.value", dtype="float64"),
            lambda context: (_ for _ in ()).throw(ObservationMissingError("not produced")),
        )
    )
    runtime.observations.register(
        FunctionProvider(
            descriptor("wrong.shape", dtype="float64"),
            lambda context: np.asarray([1.0, 2.0], dtype=np.float64),
        )
    )
    runtime.prepare()
    snapshot = runtime.observations.latest_snapshot()
    assert snapshot.values["missing.value"].freshness is Freshness.MISSING
    assert snapshot.values["missing.value"].error_code == "missing"
    assert snapshot.values["wrong.shape"].freshness is Freshness.ERROR
    assert snapshot.values["wrong.shape"].error_code == "schema"
    provider_events = [event for event in runtime.event_history if event.kind is RuntimeEventKind.PROVIDER_FAILED]
    assert [event.details["provider_key"] for event in provider_events] == ["missing.value", "wrong.shape"]
    assert runtime.state is RuntimeState.READY
    runtime.close()


def test_required_provider_failure_publishes_atomic_error_then_fails_and_cleans() -> None:
    backend = FakeBackend()
    runtime = kernel_for(backend)
    fail = {"enabled": False}
    runtime.observations.register(
        FunctionProvider(
            descriptor("required.value", dtype="float64", required=True),
            lambda context: (
                np.asarray([0.0], dtype=np.float64)
                if not fail["enabled"]
                else (_ for _ in ()).throw(RuntimeError("sensor disconnected"))
            ),
        )
    )
    runtime.prepare()
    enter_paused_at_tick_zero(runtime)
    fail["enabled"] = True
    with pytest.raises(RequiredObservationError):
        runtime.single_step()
    snapshot = runtime.observations.snapshot(1, generation=2)
    assert snapshot is not None
    assert snapshot.values["required.value"].freshness is Freshness.ERROR
    assert runtime.state is RuntimeState.FAILED
    assert backend.close_count == 1
    runtime.wait_until_terminated(1)
    assert not runtime.authority_thread_alive
    runtime.close()
    assert runtime.state is RuntimeState.CLOSED


def test_subscription_history_is_bounded_and_reports_drops() -> None:
    backend = FakeBackend()
    runtime = RuntimeKernel(
        type("Plan", (), {"runtime": {"seed": 1, "physics_hz": 100.0}})(),
        backend,
        options=RuntimeOptions(observation_history_capacity=2, step_pacing_seconds=0.0),
    )
    runtime.observations.register(
        FunctionProvider(
            descriptor("clock.tick", dtype="int64"),
            lambda context: context.source.read("world", "clock.tick"),
        )
    )
    subscription = runtime.observations.subscribe(
        capacity=2,
        overflow=SubscriptionOverflowPolicy.DROP_OLDEST,
    )
    runtime.prepare()
    runtime.reset()
    runtime.reset()
    runtime.reset()
    # Subscription capacity counts typed stream items.  With capacity two the
    # final reset barrier and its tick-0 snapshot are retained as one causal pair.
    assert subscription.dropped == 5
    barrier = subscription.get(1)
    snapshot = subscription.get(1)
    assert isinstance(barrier, ObservationGenerationBarrier)
    assert (barrier.previous_generation, barrier.generation) == (3, 4)
    assert isinstance(snapshot, ObservationSnapshot)
    assert (snapshot.generation, snapshot.tick) == (4, 0)
    with pytest.raises(ObservationHistoryUnavailableError):
        runtime.observations.snapshot(0, generation=1)
    assert runtime.observations.snapshot(0, generation=3) is not None
    subscription.close()
    runtime.close()


def test_long_lived_subscription_retains_only_latest_delivered_generation() -> None:
    hub = ObservationHub(history_capacity=1, run_id="long-lived-subscription")
    subscription = hub.subscribe(capacity=2, overflow=SubscriptionOverflowPolicy.DROP_OLDEST)

    hub.begin_generation(1)
    hub.collect(tick=0, sim_time_seconds=0.0, generation=1, read=lambda *_: None)
    first = subscription.get(1)
    assert isinstance(first, ObservationSnapshot)

    for generation in range(2, 10_001):
        hub.begin_generation(generation)
        hub.collect(tick=0, sim_time_seconds=0.0, generation=generation, read=lambda *_: None)
        barrier = subscription.get(1)
        snapshot = subscription.get(1)
        assert isinstance(barrier, ObservationGenerationBarrier)
        assert barrier.generation == generation
        assert isinstance(snapshot, ObservationSnapshot)
        assert snapshot.generation == generation

    assert subscription._delivered_generation == 10_000
    assert not any(isinstance(value, set) for value in vars(subscription).values())
    subscription.close()
    hub.close()


def test_provider_sampling_and_backend_reads_stay_on_authority_thread() -> None:
    backend = FakeBackend()
    runtime = kernel_for(backend)
    provider_threads = []

    def sample(context):
        provider_threads.append(threading.get_ident())
        assert not hasattr(context.source, "step")
        assert not hasattr(context.source, "reset")
        assert not hasattr(context.source, "close")
        return context.source.read("world", "clock.tick")

    runtime.observations.register(FunctionProvider(descriptor("clock.tick", dtype="int64"), sample))
    runtime.prepare()
    assert set(provider_threads) == {runtime.authority_thread_id}
    assert set(backend.thread_ids) == {runtime.authority_thread_id}
    runtime.close()


def test_provider_registry_is_ordered_unique_and_sealed_after_prepare() -> None:
    backend = FakeBackend()
    runtime = kernel_for(backend)
    first = FunctionProvider(descriptor("clock.tick", dtype="int64"), lambda context: np.asarray([1]))
    second = FunctionProvider(descriptor("clock.time", dtype="float64"), lambda context: np.asarray([1.0]))
    runtime.observations.register(first)
    runtime.observations.register(second)
    assert [item.key.value for item in runtime.observations.descriptors] == ["clock.tick", "clock.time"]
    with pytest.raises(ValueError):
        runtime.observations.register(first)
    runtime.prepare()
    with pytest.raises(RuntimeError):
        runtime.observations.register(
            FunctionProvider(descriptor("late.value", dtype="float64"), lambda context: np.asarray([1.0]))
        )
    runtime.close()


def test_exact_channel_cadence_keeps_sparse_snapshots_and_latest_cache_separate() -> None:
    sampled: list[int] = []
    hub = ObservationHub(
        run_id="exact-cadence",
        physics_hz=60.0,
        sensor_hz={"sensor.rgb": 30.0},
        rate_policy="exact",
    )
    hub.register(
        FunctionProvider(
            descriptor("sensor.rgb", dtype="int64", max_age_ticks=10),
            lambda context: sampled.append(context.sim_tick) or np.asarray([context.sim_tick], dtype=np.int64),
        )
    )
    hub.begin_generation(1)

    snapshots = [
        hub.collect(
            tick=tick,
            sim_time_seconds=tick / 60.0,
            generation=1,
            read=lambda *_: None,
        ).snapshot
        for tick in range(6)
    ]

    assert sampled == [0, 2, 4]
    assert [tuple(snapshot.values) for snapshot in snapshots] == [
        ("sensor.rgb",),
        (),
        ("sensor.rgb",),
        (),
        ("sensor.rgb",),
        (),
    ]
    latest = hub.latest("sensor.rgb", current_tick=5, allow_stale=True)
    assert latest.sim_tick == 4
    assert latest.age_ticks == 1
    hub.close()


def test_accumulate_cadence_is_drift_free_and_restarts_at_tick_zero() -> None:
    sampled: list[tuple[int, int]] = []
    hub = ObservationHub(
        run_id="fractional-cadence",
        physics_hz=60.0,
        sensor_hz={"sensor.value": 24.0},
        rate_policy="accumulate",
    )
    hub.register(
        FunctionProvider(
            descriptor("sensor.value", dtype="int64"),
            lambda context: (
                sampled.append((context.generation, context.sim_tick)) or np.asarray([context.sim_tick], dtype=np.int64)
            ),
        )
    )
    hub.begin_generation(1)
    for tick in range(11):
        hub.collect(tick=tick, sim_time_seconds=tick / 60.0, generation=1, read=lambda *_: None)
    hub.begin_generation(2)
    hub.reset(generation=2, seed=7)
    for tick in range(4):
        hub.collect(tick=tick, sim_time_seconds=tick / 60.0, generation=2, read=lambda *_: None)

    assert [tick for generation, tick in sampled if generation == 1] == [0, 3, 5, 8, 10]
    assert [tick for generation, tick in sampled if generation == 2] == [0, 3]
    hub.close()


def test_channel_capture_orders_each_due_channel_and_reset_barrier_without_global_holes() -> None:
    last = 0

    def allocate() -> int:
        nonlocal last
        last += 1
        return last

    hub = ObservationHub(
        run_id="channel-capture",
        channel_record_sequence_allocator=allocate,
        channel_capture_keys=("sensor.a", "sensor.b"),
        physics_hz=60.0,
        sensor_hz={"sensor.a": 30.0, "sensor.b": 60.0},
    )
    for key in ("sensor.a", "sensor.b"):
        hub.register(
            FunctionProvider(
                descriptor(key, dtype="int64"),
                lambda context: np.asarray([context.sim_tick], dtype=np.int64),
            )
        )
    subscription = hub.subscribe_channels(capacity=16)
    hub.begin_generation(1)
    first = hub.collect(tick=0, sim_time_seconds=0.0, generation=1, read=lambda *_: None)
    second = hub.collect(tick=1, sim_time_seconds=1 / 60.0, generation=1, read=lambda *_: None)
    hub.begin_generation(2)
    hub.reset(generation=2, seed=1)
    reset = hub.collect(tick=0, sim_time_seconds=0.0, generation=2, read=lambda *_: None)

    assert first.snapshot.record_sequence is None
    assert [item.sample.key.value for item in first.channels] == ["sensor.a", "sensor.b"]
    assert [item.sample.key.value for item in second.channels] == ["sensor.b"]
    assert [item.sample.key.value for item in reset.channels] == ["sensor.a", "sensor.b"]
    items = [subscription.get(1) for _ in range(6)]
    assert [item.channel_sequence for item in items] == [1, 2, 3, 4, 5, 6]
    assert [item.capture_sequence for item in items] == [1, 2, 3, 4, 5, 6]
    assert [item.record_sequence for item in items] == [1, 2, 3, 4, 5, 6]
    assert isinstance(items[3], ObservationChannelGenerationBarrier)
    assert all(isinstance(item, (ObservationChannelEnvelope, ObservationChannelGenerationBarrier)) for item in items)
    assert hub.recording_sequence == 6
    subscription.close()
    hub.close()


def test_recording_capture_does_not_hide_uncaptured_channels_from_live_subscribers() -> None:
    last = 0

    def allocate() -> int:
        nonlocal last
        last += 1
        return last

    keys = ("robot.joint_position", "camera.rgb", "diagnostics.temperature")
    hub = ObservationHub(
        run_id="capture-with-live-consumer",
        channel_record_sequence_allocator=allocate,
        channel_capture_keys=keys[:2],
    )
    for index, key in enumerate(keys):
        hub.register(
            FunctionProvider(
                descriptor(key, dtype="int64"),
                lambda context, value=index: np.asarray([value + context.sim_tick], dtype=np.int64),
            )
        )
    live = hub.subscribe_channels(capacity=8)
    hub.begin_generation(1)
    hub.collect(tick=0, sim_time_seconds=0.0, generation=1, read=lambda *_: None)

    items = [live.get(1) for _ in keys]
    assert [item.sample.key.value for item in items] == list(keys)
    assert [item.channel_sequence for item in items] == [1, 2, 3]
    assert [item.capture_sequence for item in items] == [1, 2, None]
    assert [item.record_sequence for item in items] == [1, 2, None]
    assert {item.schema_version for item in items} == {"fastsim.observation-channel-envelope/v2"}
    assert hub.recording_sequence == 2

    replay = hub.subscribe_channels(capacity=8, replay_history=True, from_record_sequence=1)
    captured = [replay.get(1), replay.get(1)]
    assert [item.sample.key.value for item in captured] == list(keys[:2])
    assert [item.capture_sequence for item in captured] == [1, 2]
    assert [item.record_sequence for item in captured] == [1, 2]
    with pytest.raises(TimeoutError):
        replay.get(0)

    filtered_replay = hub.subscribe_channels(
        capacity=1,
        replay_history=True,
        from_record_sequence=1,
        _filter_keys=("camera.rgb",),
    )
    filtered = filtered_replay.get(1)
    assert filtered.sample.key.value == "camera.rgb"
    assert filtered.capture_sequence == 2
    assert filtered.record_sequence == 2
    assert filtered_replay.dropped == 0
    with pytest.raises(TimeoutError):
        filtered_replay.get(0)

    live.close()
    replay.close()
    filtered_replay.close()
    hub.close()


def test_channel_subscription_rejects_string_overflow_instead_of_silently_changing_policy() -> None:
    hub = ObservationHub(run_id="strict-channel-overflow")

    with pytest.raises(TypeError, match="must be SubscriptionOverflowPolicy"):
        hub.subscribe_channels(overflow="drop_oldest")  # type: ignore[arg-type]

    hub.close()


def test_once_channel_is_sampled_again_only_after_generation_reset() -> None:
    sampled: list[tuple[int, int]] = []
    hub = ObservationHub(run_id="once", physics_hz=60.0, once_channels=("camera.intrinsics",))
    hub.register(
        FunctionProvider(
            descriptor("camera.intrinsics", dtype="float64"),
            lambda context: (
                sampled.append((context.generation, context.sim_tick)) or np.asarray([1.0], dtype=np.float64)
            ),
        )
    )
    hub.begin_generation(1)
    for tick in range(3):
        hub.collect(tick=tick, sim_time_seconds=tick / 60.0, generation=1, read=lambda *_: None)
    hub.begin_generation(2)
    hub.reset(generation=2, seed=1)
    for tick in range(2):
        hub.collect(tick=tick, sim_time_seconds=tick / 60.0, generation=2, read=lambda *_: None)

    assert sampled == [(1, 0), (2, 0)]
    hub.close()
