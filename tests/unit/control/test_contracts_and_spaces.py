from __future__ import annotations

from dataclasses import FrozenInstanceError, replace

import pytest

from fastsim.control.contracts import (
    ActuatorResource,
    AppliedControlFrame,
    AppliedFrameRecord,
    AppliedTrackCommand,
    ChunkExecutionPolicy,
    ChunkResult,
    ChunkStatus,
    CommandSpaceId,
    CompletionPolicy,
    ControlChunk,
    ControlEvent,
    ControlEventKind,
    ControlFrame,
    ControlLease,
    ControllerId,
    ControlObservationRef,
    ControlProvenance,
    ControlTrack,
    IdlePolicy,
    IdlePolicyKind,
    InterpolationMode,
    LeaseStatus,
    ResourceCapability,
    ResourceGroupId,
    ResourceSet,
    TrackResult,
    WorldDependencyStamp,
    uniform_track,
)
from fastsim.control.controllers import (
    ControllerDescriptor,
    ControllerOwnershipContext,
    ControllerRegistry,
    ControllerReleaseContext,
    ControllerResetContext,
    ControllerResetReason,
    PassthroughController,
    default_passthrough_registry,
    sample_track,
)
from fastsim.control.errors import ControllerLifecycleError, ControlValidationError
from fastsim.control.spaces import (
    CommandSpaceDefinition,
    CommandSpaceRegistry,
    FrameRequirement,
)
from fastsim.runtime import EntityId, ObservationSnapshot


def resource(entity: str = "robots.franka", group: str = "arm") -> ActuatorResource:
    return ActuatorResource(EntityId(entity), ResourceGroupId(group))


def joint_track(
    *,
    track_id: str = "arm",
    target: ActuatorResource | None = None,
    times: tuple[float, ...] = (0.0, 0.1, 0.25),
    interpolation: InterpolationMode = InterpolationMode.ZERO_ORDER_HOLD,
) -> ControlTrack:
    return ControlTrack(
        track_id=track_id,
        resource=target or resource(),
        controller=ControllerId("joint.passthrough@1"),
        command_space=CommandSpaceId("joint.position@1"),
        frames=tuple(
            ControlFrame(
                time_from_start_s=point,
                axes=("joint1", "joint2"),
                values=(index, index + 0.5),
                units=("rad", "rad"),
            )
            for index, point in enumerate(times)
        ),
        interpolation=interpolation,
    )


def chunk(*tracks: ControlTrack) -> ControlChunk:
    return ControlChunk(
        run_id="run-1",
        chunk_id="chunk-1",
        session_id="session-1",
        generation=1,
        dependency=WorldDependencyStamp(1, "scene-a", "collision-a", (("kitchen", "scope-a"),)),
        observation=ControlObservationRef("run-1", 1, 3, 0.025, 4, 100, "fastsim-observation/1"),
        tracks=tracks or (joint_track(),),
        provenance=ControlProvenance("tests", "v1", "trace-1", {"nested": {"value": [1, 2]}}),
    )


def test_generic_resource_set_is_canonical_atomic_and_not_robot_specific() -> None:
    appliance = resource("articulations.microwave", "door")
    arm = resource()
    resources = ResourceSet((appliance, arm))
    assert resources.values == tuple(sorted((appliance, arm)))
    assert appliance in resources
    assert ResourceSet((resource("robots.second", "arm"),)).isdisjoint(resources)
    with pytest.raises(ControlValidationError, match="duplicates"):
        ResourceSet((arm, arm))


def test_versioned_ids_and_explicit_track_timeline_are_strict() -> None:
    with pytest.raises(ControlValidationError, match="versioned"):
        CommandSpaceId("joint.position")
    with pytest.raises(ControlValidationError, match="begin"):
        joint_track(times=(0.1, 0.2))
    with pytest.raises(ControlValidationError, match="strictly increasing"):
        joint_track(times=(0.0, 0.2, 0.2))
    with pytest.raises(ControlValidationError, match="remain stable"):
        ControlTrack(
            "arm",
            resource(),
            ControllerId("joint.passthrough@1"),
            CommandSpaceId("joint.position@1"),
            (
                ControlFrame(0.0, ("j1",), (0.0,), ("rad",)),
                ControlFrame(0.1, ("j2",), (1.0,), ("rad",)),
            ),
        )


def test_control_frame_dtype_is_explicit_and_strict() -> None:
    frame = ControlFrame(0.0, ("joint1",), (0.0,), ("rad",), dtype="float64")
    assert frame.dtype == "float64"
    with pytest.raises(ControlValidationError, match="dtype"):
        ControlFrame(0.0, ("joint1",), (0.0,), ("rad",), dtype="float32")


def test_lease_snapshots_validate_observable_grant_preempt_and_reclaim_states() -> None:
    resources = ResourceSet((resource(),))
    granted = ControlLease(
        "lease-1",
        "session-1",
        "chunk-1",
        resources,
        1,
        LeaseStatus.GRANTED,
        3,
        5,
        None,
        1_000_000,
        0,
        10,
    )
    preempted = ControlLease(
        "lease-1",
        "session-1",
        "chunk-1",
        resources,
        1,
        LeaseStatus.PREEMPTED,
        4,
        5,
        8,
        1_000_000,
        0,
        10,
    )
    reclaimed = ControlLease(
        "lease-1",
        "session-1",
        "chunk-1",
        resources,
        1,
        LeaseStatus.RECLAIMED,
        5,
        5,
        9,
        1_000_000,
        0,
        10,
    )
    assert granted.event_sequence < preempted.event_sequence < reclaimed.event_sequence
    with pytest.raises(ControlValidationError, match="granted lease"):
        ControlLease(
            "lease-bad",
            "session-1",
            "chunk-1",
            resources,
            1,
            LeaseStatus.GRANTED,
            1,
            None,
            None,
            None,
            0,
            0,
        )


def test_controller_lifecycle_clears_state_on_release_reset_and_close() -> None:
    class StatefulController(PassthroughController):
        def __init__(self) -> None:
            super().__init__(
                ControllerDescriptor(
                    "joint.stateful@1",
                    frozenset({"joint.position@1"}),
                    frozenset({"hold"}),
                )
            )
            self.active: set[ActuatorResource] = set()
            self.resets: list[ControllerResetContext] = []
            self.closed = False

        def acquire(self, context: ControllerOwnershipContext) -> None:
            self.active.add(context.resource)

        def release(self, context: ControllerReleaseContext) -> None:
            self.active.discard(context.ownership.resource)

        def reset(self, context: ControllerResetContext) -> None:
            self.active.clear()
            self.resets.append(context)

        def close(self) -> None:
            self.active.clear()
            self.closed = True

    controller = StatefulController()
    registry = ControllerRegistry(CommandSpaceRegistry.with_builtins(), (controller,))
    ownership = ControllerOwnershipContext("chunk-1", "session-1", 1, resource())
    registry.acquire(controller.descriptor.controller_id, ownership)
    assert controller.active == {resource()}
    registry.release(
        controller.descriptor.controller_id,
        ControllerReleaseContext(ownership, ChunkStatus.PREEMPTED),
    )
    assert not controller.active
    registry.acquire(controller.descriptor.controller_id, ownership)
    reset = ControllerResetContext(2, ControllerResetReason.GENERATION_STARTED)
    registry.reset(reset)
    assert not controller.active and controller.resets == [reset]
    registry.acquire(controller.descriptor.controller_id, ownership)
    registry.close()
    assert not controller.active and controller.closed


def test_controller_registry_attempts_all_cleanup_and_close_is_exactly_once() -> None:
    class CleanupController(PassthroughController):
        def __init__(self, controller_id: str, *, fail: bool) -> None:
            super().__init__(
                ControllerDescriptor(
                    controller_id,
                    frozenset({"joint.position@1"}),
                    frozenset({"hold"}),
                )
            )
            self.fail = fail
            self.reset_calls = 0
            self.close_calls = 0

        def reset(self, context: ControllerResetContext) -> None:
            self.reset_calls += 1
            if self.fail:
                raise RuntimeError("reset failed")

        def close(self) -> None:
            self.close_calls += 1
            if self.fail:
                raise RuntimeError("close failed")

    failing = CleanupController("joint.a-failing@1", fail=True)
    succeeding = CleanupController("joint.z-succeeding@1", fail=False)
    registry = ControllerRegistry(
        CommandSpaceRegistry.with_builtins(),
        (failing, succeeding),
    )
    with pytest.raises(ControllerLifecycleError) as reset_error:
        registry.reset(ControllerResetContext(2, ControllerResetReason.GENERATION_STARTED))
    assert reset_error.value.operation == "reset"
    assert failing.reset_calls == succeeding.reset_calls == 1

    with pytest.raises(ControllerLifecycleError) as first_close:
        registry.close()
    assert first_close.value.operation == "close"
    assert failing.close_calls == succeeding.close_calls == 1
    with pytest.raises(ControllerLifecycleError) as second_close:
        registry.close()
    assert second_close.value is first_close.value
    assert failing.close_calls == succeeding.close_calls == 1


def test_controller_descriptor_normalizes_and_rejects_malformed_nested_values() -> None:
    descriptor = ControllerDescriptor(
        "joint.custom@1",
        frozenset({"joint.position@1"}),
        frozenset({"hold"}),
    )
    assert descriptor.command_spaces == frozenset({CommandSpaceId("joint.position@1")})
    assert descriptor.terminal_policies == frozenset({ChunkExecutionPolicy().terminal})
    with pytest.raises(ControlValidationError, match="terminal policy"):
        ControllerDescriptor(
            "joint.custom@1",
            frozenset({"joint.position@1"}),
            frozenset({"not-a-policy"}),
        )


def test_applied_command_and_frame_contracts_reject_malformed_nested_values() -> None:
    command = AppliedTrackCommand(
        "arm",
        resource(),
        "joint.passthrough@1",
        "joint.position@1",
        ("joint1",),
        (0.2,),
        ("rad",),
        None,
    )
    assert command.controller == ControllerId("joint.passthrough@1")
    with pytest.raises(ControlValidationError, match="identical lengths"):
        replace(command, values=(0.1, 0.2))
    with pytest.raises(ControlValidationError, match="dtype"):
        replace(command, dtype="float32")
    frame = AppliedControlFrame("chunk-1", "session-1", 1, 4, 0.04, 0.02, (command,))
    assert frame.commands == (command,)
    with pytest.raises(ControlValidationError, match="generation"):
        replace(frame, generation=True)
    with pytest.raises(ControlValidationError, match="resources"):
        replace(frame, commands=(command, replace(command, track_id="arm-copy")))


def test_frame_record_result_and_event_envelopes_are_strict() -> None:
    record = AppliedFrameRecord(4, 4, 0.04, 0.02, (("arm", 0),))
    assert record.track_frame_indices == (("arm", 0),)
    with pytest.raises(ControlValidationError, match="precede"):
        replace(record, commit_tick=3)
    with pytest.raises(ControlValidationError, match="unique"):
        replace(record, track_frame_indices=(("arm", 0), ("arm", 1)))

    result = ChunkResult(
        "chunk-1",
        "session-1",
        "succeeded",
        2,
        3,
        4,
        5,
        1,
        1,
        1,
        (TrackResult("arm", 1, 1, 1, 0),),
        ControlObservationRef("run-1", 1, 5, 0.05, 6, 100, "fastsim-observation/1"),
        "control.applied",
    )
    assert result.status is ChunkStatus.SUCCEEDED
    with pytest.raises(ControlValidationError, match="acceptance sequence"):
        replace(result, accepted_sequence=None)
    with pytest.raises(ControlValidationError, match="differs from track"):
        replace(result, planned_frames=2)

    event = ControlEvent(1, "lease_expired", 1, 5, 0.05, 200, "session-1", "chunk-1")
    assert event.kind is ControlEventKind.LEASE_EXPIRED
    with pytest.raises(ControlValidationError, match="generation"):
        replace(event, generation=False)
    with pytest.raises(ControlValidationError, match="receive timestamp"):
        replace(event, received_monotonic_ns=0)


def test_resource_capability_rejects_untyped_nested_identifiers() -> None:
    capability = ResourceCapability(
        resource(),
        frozenset({"joint.position@1"}),
        frozenset({"joint.passthrough@1"}),
        100.0,
        {"joint.position@1": {"joint1": frozenset({"rad"})}},
        {"joint.position@1": ("joint1",)},
    )
    assert capability.command_spaces == frozenset({CommandSpaceId("joint.position@1")})
    assert capability.max_command_rate_hz == 100.0
    with pytest.raises(ControlValidationError, match="command spaces"):
        ResourceCapability(resource(), frozenset({1}), frozenset({"joint.passthrough@1"}), 100.0)  # type: ignore[arg-type]
    with pytest.raises(ControlValidationError, match="maximum command rate"):
        replace(capability, max_command_rate_hz=0.0)
    with pytest.raises(ControlValidationError, match="maximum command rate"):
        replace(capability, max_command_rate_hz=2**2000)


def test_control_frame_rejects_unrepresentable_portable_integer_as_typed_validation() -> None:
    with pytest.raises(ControlValidationError, match="frame time_from_start_s must be finite"):
        ControlFrame(2**2000, ("joint1",), (0.0,), ("rad",))
    with pytest.raises(ControlValidationError, match="frame value must be finite"):
        ControlFrame(0.0, ("joint1",), (2**2000,), ("rad",))


def test_composite_chunk_has_shared_time_and_atomic_resource_union() -> None:
    arm = joint_track()
    base = ControlTrack(
        track_id="virtual-base",
        resource=resource("robots.franka", "base"),
        controller=ControllerId("base.passthrough@1"),
        command_space=CommandSpaceId("base.velocity@1"),
        frames=(
            ControlFrame(
                0.0,
                ("vx", "vy", "vz", "wx", "wy", "wz"),
                (0.1, 0.0, 0.0, 0.0, 0.0, 0.0),
                ("m/s", "m/s", "m/s", "rad/s", "rad/s", "rad/s"),
                "base",
            ),
            ControlFrame(
                0.3,
                ("vx", "vy", "vz", "wx", "wy", "wz"),
                (0.0, 0.0, 0.0, 0.0, 0.0, 0.0),
                ("m/s", "m/s", "m/s", "rad/s", "rad/s", "rad/s"),
                "base",
            ),
        ),
    )
    value = chunk(base, arm)
    assert value.resources == ResourceSet((base.resource, arm.resource))
    assert value.duration_s == 0.3
    assert value.planned_frame_count == 5
    with pytest.raises(ControlValidationError, match="overlapping resource"):
        chunk(arm, joint_track(track_id="duplicate"))


def test_world_stamp_is_explicit_and_snapshot_sequence_cannot_be_passed_as_revision() -> None:
    stamp = WorldDependencyStamp(2, "scene-r2", "collision-r8", (("room-a", "opaque-4"),))
    assert stamp.scopes == ("room-a",)
    with pytest.raises(ControlValidationError, match="scene revision"):
        WorldDependencyStamp(2, 9, "collision-r8")  # type: ignore[arg-type]
    with pytest.raises(ControlValidationError, match="unique"):
        WorldDependencyStamp(2, "scene", "collision", (("room", "a"), ("room", "b")))


def test_observation_reference_is_derived_from_one_committed_snapshot_envelope() -> None:
    snapshot = ObservationSnapshot(
        run_id="run-7",
        generation=3,
        sim_tick=9,
        sim_time_s=0.075,
        sequence=12,
        captured_monotonic_ns=999,
        schema_version="fastsim-observation/1",
        values={},
    )
    reference = ControlObservationRef.from_snapshot(snapshot)
    assert reference.observation_id.startswith("obs-sha256:")
    assert len(reference.observation_id) == len("obs-sha256:") + 64
    assert (reference.generation, reference.sim_tick, reference.sequence) == (3, 9, 12)
    with pytest.raises(ControlValidationError, match="observation generations"):
        ControlChunk(
            run_id="run-7",
            chunk_id="stale",
            session_id="session-1",
            generation=2,
            dependency=WorldDependencyStamp(2, "scene", "collision"),
            observation=reference,
            tracks=(joint_track(),),
        )


def test_control_values_and_nested_provenance_are_deeply_immutable() -> None:
    value = chunk(joint_track())
    with pytest.raises(FrozenInstanceError):
        value.chunk_id = "other"  # type: ignore[misc]
    with pytest.raises(TypeError):
        value.provenance.details["nested"] = {}  # type: ignore[index]
    nested = value.provenance.details["nested"]
    with pytest.raises(TypeError):
        nested["value"] = ()  # type: ignore[index]


def test_idle_and_controller_done_contracts_are_explicit() -> None:
    with pytest.raises(ControlValidationError, match="freshness horizon"):
        IdlePolicy(IdlePolicyKind.CONTINUE_LAST_VALID)
    with pytest.raises(ControlValidationError, match="duration_s"):
        ChunkExecutionPolicy(completion=CompletionPolicy.DURATION)
    assert IdlePolicy(IdlePolicyKind.CONTINUE_LAST_VALID, 0.5).continue_valid_for_sim_s == 0.5


def test_uniform_easy_constructor_expands_to_explicit_time_points() -> None:
    track = uniform_track(
        track_id="arm",
        resource=resource(),
        controller="joint.passthrough@1",
        command_space="joint.position@1",
        values=((0.0,), (1.0,), (2.0,)),
        axes=("joint1",),
        units=("rad",),
        sample_period_s=0.125,
    )
    assert tuple(frame.time_from_start_s for frame in track.frames) == (0.0, 0.125, 0.25)


def test_builtin_command_spaces_cover_required_shapes_and_reject_bad_units_or_frames() -> None:
    registry = default_passthrough_registry()
    registry.validate_track(joint_track(), terminal=ChunkExecutionPolicy().terminal)

    bad_units = ControlTrack(
        "arm",
        resource(),
        ControllerId("joint.passthrough@1"),
        CommandSpaceId("joint.position@1"),
        (ControlFrame(0.0, ("joint1",), (0.0,), ("degree",)),),
    )
    with pytest.raises(ControlValidationError, match="axis unit"):
        registry.validate_track(bad_units, terminal=ChunkExecutionPolicy().terminal)

    bad_frame = ControlTrack(
        "ee",
        resource(),
        ControllerId("ee.passthrough@1"),
        CommandSpaceId("ee.pose@1"),
        (
            ControlFrame(
                0.0,
                ("x", "y", "z", "qx", "qy", "qz", "qw"),
                (0.0, 0.0, 0.0, 0.0, 0.0, 0.0, 1.0),
                ("m", "m", "m", "dimensionless", "dimensionless", "dimensionless", "dimensionless"),
            ),
        ),
    )
    with pytest.raises(ControlValidationError, match="requires an explicit frame"):
        registry.validate_track(bad_frame, terminal=ChunkExecutionPolicy().terminal)


def test_custom_command_space_is_registered_without_core_enum_change() -> None:
    spaces = CommandSpaceRegistry.with_builtins()
    custom = CommandSpaceDefinition(
        CommandSpaceId("vehicle.steering@1"),
        FrameRequirement.FORBIDDEN,
        exact_axes=("steering", "throttle"),
        exact_units=("rad", "dimensionless"),
    )
    spaces.register(custom)
    track = ControlTrack(
        "car",
        resource("vehicles.car", "drive"),
        ControllerId("vehicle.custom@1"),
        custom.space_id,
        (ControlFrame(0.0, custom.exact_axes or (), (0.1, 0.5), custom.exact_units or ()),),
    )
    spaces.validate(track)
    assert custom.space_id in spaces.identifiers


def test_exact_command_space_axes_require_units_at_definition_time() -> None:
    with pytest.raises(ControlValidationError, match="exact command-space axes require exact units"):
        CommandSpaceDefinition(
            CommandSpaceId("vehicle.incomplete@1"),
            FrameRequirement.FORBIDDEN,
            exact_axes=("steering", "throttle"),
        )


def test_zero_order_hold_and_linear_sampling_are_deterministic() -> None:
    zoh = joint_track(times=(0.0, 0.1, 0.25))
    linear = joint_track(times=(0.0, 0.1, 0.25), interpolation=InterpolationMode.LINEAR)
    assert sample_track(zoh, 0.05) == ((0.0, 0.5), 0)
    values, index = sample_track(linear, 0.05)
    assert values == pytest.approx((0.5, 1.0))
    assert index == 0
    assert sample_track(linear, 1.0) == ((2.0, 2.5), 2)
