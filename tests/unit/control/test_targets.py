from __future__ import annotations

from dataclasses import FrozenInstanceError

import pytest

from fastsim.control import (
    ActuatorResource,
    CommandSpaceDefinition,
    CommandSpaceId,
    CommandSpaceRegistry,
    ControlChunkExecutor,
    ControlFrame,
    ControllerDescriptor,
    ControllerId,
    ControllerRegistry,
    ControlService,
    ControlTrack,
    FrameRequirement,
    InterpolationMode,
    PassthroughController,
    ResourceCapability,
    ResourceGroupId,
    TerminalPolicy,
    UnitRule,
    UnsupportedControlError,
    WorldDependencyStamp,
    default_passthrough_registry,
    describe_control_target,
    normalize_control_target_track,
)
from fastsim.control.errors import ControlValidationError
from fastsim.runtime import EntityId


class _Capabilities:
    def __init__(self, capability: ResourceCapability) -> None:
        self.capability = capability

    def resolve(self, resource: ActuatorResource) -> ResourceCapability:
        if resource != self.capability.resource:
            raise UnsupportedControlError("unknown test resource")
        return self.capability


class _Dependencies:
    def current(self, *, generation: int, scopes: tuple[str, ...]) -> WorldDependencyStamp:
        return WorldDependencyStamp(generation, "scene", "collision", tuple((scope, "revision") for scope in scopes))


def _resource(entity: str = "articulations.microwave", group: str = "door") -> ActuatorResource:
    return ActuatorResource(EntityId(entity), ResourceGroupId(group))


def test_generic_articulation_target_preserves_declared_axis_order_and_units() -> None:
    capability = ResourceCapability(
        resource=_resource(),
        command_spaces=frozenset(
            {
                CommandSpaceId("articulation.velocity@1"),
                CommandSpaceId("articulation.position@1"),
            }
        ),
        controllers=frozenset({ControllerId("articulation.passthrough@1")}),
        max_command_rate_hz=240.0,
        axis_units={
            "articulation.position@1": {
                "hinge": frozenset({"rad"}),
                "latch": frozenset({"m"}),
            },
            "articulation.velocity@1": {
                "hinge": frozenset({"rad/s"}),
                "latch": frozenset({"m/s"}),
            },
        },
        ordered_axes={
            "articulation.position@1": ("latch", "hinge"),
            "articulation.velocity@1": ("latch", "hinge"),
        },
    )

    descriptor = describe_control_target(capability, default_passthrough_registry())

    assert descriptor.resource == _resource()
    assert descriptor.controller_ids == (ControllerId("articulation.passthrough@1"),)
    assert tuple(item.controller_id for item in descriptor.controller_executions) == descriptor.controller_ids
    assert descriptor.controller_executions[0].terminal_policies == tuple(sorted(TerminalPolicy))
    assert descriptor.controller_executions[0].supports_convergence is False
    assert [item.command_space_id.value for item in descriptor.command_spaces] == [
        "articulation.position@1",
        "articulation.velocity@1",
    ]
    position, velocity = descriptor.command_spaces
    assert position.unit_rule is UnitRule.PER_AXIS
    assert [(axis.name, axis.units) for axis in position.axes] == [
        ("latch", ("m",)),
        ("hinge", ("rad",)),
    ]
    assert [(axis.name, axis.units) for axis in velocity.axes] == [
        ("latch", ("m/s",)),
        ("hinge", ("rad/s",)),
    ]
    assert position.allowed_frames == ()
    assert position.default_frame is None
    assert descriptor.max_command_rate_hz == pytest.approx(240.0)

    mixed_axis_units = ControlTrack(
        track_id="axis-specific-units",
        resource=capability.resource,
        controller=ControllerId("articulation.passthrough@1"),
        command_space=CommandSpaceId("articulation.position@1"),
        frames=(ControlFrame(0.0, ("latch", "hinge"), (0.0, 0.0), ("m", "rad")),),
    )
    normalized = normalize_control_target_track(
        capability,
        default_passthrough_registry(),
        mixed_axis_units,
    )
    default_passthrough_registry().validate_track(normalized, terminal=TerminalPolicy.HOLD)


def _uniform_unit_contract() -> tuple[
    ResourceCapability,
    ControllerRegistry,
    CommandSpaceId,
    ControllerId,
]:
    space = CommandSpaceId("test.uniform_position@1")
    controller = ControllerId("test.uniform_passthrough@1")
    controllers = ControllerRegistry(
        CommandSpaceRegistry(
            (
                CommandSpaceDefinition(
                    space,
                    FrameRequirement.FORBIDDEN,
                    allowed_uniform_units=frozenset({"m", "rad"}),
                ),
            )
        ),
        (
            PassthroughController(
                ControllerDescriptor(
                    controller,
                    frozenset({space}),
                    frozenset(TerminalPolicy),
                )
            ),
        ),
    )
    controllers.seal()
    capability = ResourceCapability(
        resource=_resource("robots.uniform", "arm"),
        command_spaces=frozenset({space}),
        controllers=frozenset({controller}),
        max_command_rate_hz=100.0,
        axis_units={
            space: {
                "axis_a": frozenset({"m", "rad"}),
                "axis_b": frozenset({"rad"}),
            }
        },
        ordered_axes={space: ("axis_a", "axis_b")},
    )
    return capability, controllers, space, controller


def test_uniform_unit_descriptor_only_advertises_jointly_legal_choices() -> None:
    capability, controllers, space, controller = _uniform_unit_contract()

    command = describe_control_target(capability, controllers).command_spaces[0]

    assert command.unit_rule is UnitRule.UNIFORM
    assert [(axis.name, axis.units) for axis in command.axes] == [
        ("axis_a", ("rad",)),
        ("axis_b", ("rad",)),
    ]
    legal = ControlTrack(
        track_id="uniform-legal",
        resource=capability.resource,
        controller=controller,
        command_space=space,
        frames=(ControlFrame(0.0, ("axis_a", "axis_b"), (0.0, 0.0), ("rad", "rad")),),
    )
    normalized = normalize_control_target_track(capability, controllers, legal)
    controllers.validate_track(normalized, terminal=TerminalPolicy.HOLD)


def test_uniform_unit_mixture_is_rejected_by_normalization_and_admission_contract() -> None:
    capability, controllers, space, controller = _uniform_unit_contract()
    capability = ResourceCapability(
        resource=capability.resource,
        command_spaces=capability.command_spaces,
        controllers=capability.controllers,
        max_command_rate_hz=capability.max_command_rate_hz,
        axis_units={
            space: {
                "axis_a": frozenset({"m", "rad"}),
                "axis_b": frozenset({"m", "rad"}),
            }
        },
        ordered_axes={space: ("axis_a", "axis_b")},
    )
    command = describe_control_target(capability, controllers).command_spaces[0]
    assert command.unit_rule is UnitRule.UNIFORM
    assert all(axis.units == ("m", "rad") for axis in command.axes)
    mixed = ControlTrack(
        track_id="uniform-mixed-illegal",
        resource=capability.resource,
        controller=controller,
        command_space=space,
        frames=(ControlFrame(0.0, ("axis_a", "axis_b"), (0.0, 0.0), ("m", "rad")),),
    )

    with pytest.raises(ControlValidationError, match="requires one uniform unit"):
        normalize_control_target_track(capability, controllers, mixed)
    with pytest.raises(ControlValidationError, match="requires one uniform unit"):
        controllers.validate_track(mixed, terminal=TerminalPolicy.HOLD)


def test_uniform_unit_descriptor_fails_when_resource_axes_have_no_shared_choice() -> None:
    capability, controllers, space, _ = _uniform_unit_contract()
    incompatible = ResourceCapability(
        resource=capability.resource,
        command_spaces=capability.command_spaces,
        controllers=capability.controllers,
        max_command_rate_hz=capability.max_command_rate_hz,
        axis_units={
            space: {
                "axis_a": frozenset({"m"}),
                "axis_b": frozenset({"rad"}),
            }
        },
        ordered_axes={space: ("axis_a", "axis_b")},
    )

    with pytest.raises(UnsupportedControlError, match="no shared uniform unit"):
        describe_control_target(incompatible, controllers)


def test_ee_target_uses_registered_exact_axes_semantics_and_declared_frames() -> None:
    space = CommandSpaceId("ee.delta_pose@1")
    capability = ResourceCapability(
        resource=_resource("robots.mobile_manipulator", "left_arm"),
        command_spaces=frozenset({space}),
        controllers=frozenset({ControllerId("ee.passthrough@1")}),
        max_command_rate_hz=60.0,
        allowed_frames={space: ("world", "robot.base")},
        default_frames={space: "robot.base"},
    )

    descriptor = describe_control_target(capability, default_passthrough_registry())
    command = descriptor.command_spaces[0]

    assert [axis.name for axis in command.axes] == ["x", "y", "z", "qx", "qy", "qz", "qw"]
    assert [axis.units for axis in command.axes] == [
        ("m",),
        ("m",),
        ("m",),
        ("dimensionless",),
        ("dimensionless",),
        ("dimensionless",),
        ("dimensionless",),
    ]
    assert command.frame_requirement.value == "required"
    assert command.allowed_frames == ("robot.base", "world")
    assert command.default_frame == "robot.base"
    assert command.unit_rule is UnitRule.EXACT
    assert command.supports_linear is False
    assert dict(command.required_semantics) == {
        "composition": ("measured_pose", "previous_target"),
        "rotation_representation": ("quaternion_xyzw",),
        "scale_semantics": ("physical_si",),
    }
    with pytest.raises(TypeError):
        command.required_semantics["extra"] = ("forbidden",)  # type: ignore[index]
    with pytest.raises(FrozenInstanceError):
        command.default_frame = "world"  # type: ignore[misc]


def test_non_linear_target_rejects_linear_track_in_normalization_and_admission() -> None:
    space = CommandSpaceId("ee.pose@1")
    capability = ResourceCapability(
        resource=_resource("robots.mobile_manipulator", "left_arm"),
        command_spaces=frozenset({space}),
        controllers=frozenset({ControllerId("ee.passthrough@1")}),
        max_command_rate_hz=60.0,
        allowed_frames={space: ("world",)},
        default_frames={space: "world"},
    )
    controllers = default_passthrough_registry()
    track = ControlTrack(
        track_id="linear-ee-pose",
        resource=capability.resource,
        controller=ControllerId("ee.passthrough@1"),
        command_space=space,
        frames=(
            ControlFrame(
                0.0,
                ("x", "y", "z", "qx", "qy", "qz", "qw"),
                (0.0, 0.0, 0.0, 0.0, 0.0, 0.0, 1.0),
                ("m", "m", "m", "dimensionless", "dimensionless", "dimensionless", "dimensionless"),
                frame="world",
            ),
            ControlFrame(
                0.1,
                ("x", "y", "z", "qx", "qy", "qz", "qw"),
                (0.1, 0.0, 0.0, 0.0, 0.0, 0.0, 1.0),
                ("m", "m", "m", "dimensionless", "dimensionless", "dimensionless", "dimensionless"),
                frame="world",
            ),
        ),
        interpolation=InterpolationMode.LINEAR,
    )

    with pytest.raises(ControlValidationError, match="does not support linear interpolation"):
        normalize_control_target_track(capability, controllers, track)
    with pytest.raises(ControlValidationError, match="does not support linear interpolation"):
        controllers.validate_track(track, terminal=TerminalPolicy.HOLD)


def test_one_resource_joint_ee_and_gripper_descriptor_round_trips_to_legal_tracks() -> None:
    joint_space = CommandSpaceId("joint.position@1")
    ee_space = CommandSpaceId("ee.pose@1")
    gripper_space = CommandSpaceId("gripper.position@1")
    capability = ResourceCapability(
        resource=_resource("robots.mobile_manipulator", "arm"),
        command_spaces=frozenset({joint_space, ee_space, gripper_space}),
        controllers=frozenset(
            {
                ControllerId("joint.passthrough@1"),
                ControllerId("ee.passthrough@1"),
                ControllerId("gripper.passthrough@1"),
            }
        ),
        max_command_rate_hz=100.0,
        axis_units={
            joint_space: {"joint1": frozenset({"rad"})},
            gripper_space: {
                "left_finger": frozenset({"m"}),
                "right_finger": frozenset({"m"}),
            },
        },
        ordered_axes={
            joint_space: ("joint1",),
            gripper_space: ("left_finger", "right_finger"),
        },
        allowed_frames={ee_space: ("robot.base", "world")},
        default_frames={ee_space: "robot.base"},
    )

    controllers = default_passthrough_registry()
    descriptor = describe_control_target(capability, controllers)
    commands = {item.command_space_id: item for item in descriptor.command_spaces}

    joint = commands[joint_space]
    ee = commands[ee_space]
    gripper = commands[gripper_space]
    assert joint.command_space_id == joint_space
    assert [(axis.name, axis.units) for axis in joint.axes] == [("joint1", ("rad",))]
    assert ee.command_space_id == ee_space
    assert tuple(axis.name for axis in ee.axes) == ("x", "y", "z", "qx", "qy", "qz", "qw")
    assert ee.allowed_frames == ("robot.base", "world")
    assert tuple(axis.name for axis in gripper.axes) == ("left_finger", "right_finger")

    for index, command in enumerate(descriptor.command_spaces):
        track = ControlTrack(
            track_id=f"roundtrip-{index}",
            resource=descriptor.resource,
            controller=command.controller_ids[0],
            command_space=command.command_space_id,
            frames=(
                ControlFrame(
                    0.0,
                    tuple(axis.name for axis in command.axes),
                    tuple(0.0 for _ in command.axes),
                    tuple(axis.units[0] for axis in command.axes),
                ),
            ),
            semantics={key: choices[0] for key, choices in command.required_semantics.items()},
        )

        normalized = normalize_control_target_track(capability, controllers, track)

        controllers.validate_track(normalized, terminal=TerminalPolicy.HOLD)
        assert normalized.frames[0].frame == command.default_frame


def test_normalization_rejects_frame_outside_the_discovered_set() -> None:
    space = CommandSpaceId("ee.pose@1")
    capability = ResourceCapability(
        resource=_resource("robots.mobile_manipulator", "arm"),
        command_spaces=frozenset({space}),
        controllers=frozenset({ControllerId("ee.passthrough@1")}),
        max_command_rate_hz=100.0,
        allowed_frames={space: ("robot.base", "world")},
        default_frames={space: "robot.base"},
    )
    track = ControlTrack(
        track_id="illegal-frame",
        resource=capability.resource,
        controller=ControllerId("ee.passthrough@1"),
        command_space=space,
        frames=(
            ControlFrame(
                0.0,
                ("x", "y", "z", "qx", "qy", "qz", "qw"),
                (0.0, 0.0, 0.0, 0.0, 0.0, 0.0, 1.0),
                ("m", "m", "m", "dimensionless", "dimensionless", "dimensionless", "dimensionless"),
                frame="map",
            ),
        ),
    )

    with pytest.raises(UnsupportedControlError, match="outside the advertised frame set"):
        normalize_control_target_track(capability, default_passthrough_registry(), track)


def test_required_frame_without_provider_metadata_fails_closed() -> None:
    capability = ResourceCapability(
        resource=_resource("vehicles.car", "base"),
        command_spaces=frozenset({CommandSpaceId("base.velocity@1")}),
        controllers=frozenset({ControllerId("base.passthrough@1")}),
        max_command_rate_hz=50.0,
    )

    with pytest.raises(UnsupportedControlError, match="requires an explicit allowed-frame declaration"):
        describe_control_target(capability, default_passthrough_registry())


def test_optional_frame_contract_must_be_explicit_and_can_allow_frameless_commands() -> None:
    space = CommandSpaceId("tool.scalar@1")
    controller = ControllerId("tool.passthrough@1")
    controllers = ControllerRegistry(
        CommandSpaceRegistry(
            (
                CommandSpaceDefinition(
                    space,
                    FrameRequirement.OPTIONAL,
                    exact_axes=("value",),
                    exact_units=("dimensionless",),
                ),
            )
        ),
        (PassthroughController(ControllerDescriptor(controller, frozenset({space}), frozenset(TerminalPolicy))),),
    )
    implicit = ResourceCapability(
        resource=_resource("tools.scalar", "value"),
        command_spaces=frozenset({space}),
        controllers=frozenset({controller}),
        max_command_rate_hz=50.0,
    )

    with pytest.raises(UnsupportedControlError, match="requires an explicit allowed-frame declaration"):
        describe_control_target(implicit, controllers)

    explicit = ResourceCapability(
        resource=implicit.resource,
        command_spaces=implicit.command_spaces,
        controllers=implicit.controllers,
        max_command_rate_hz=implicit.max_command_rate_hz,
        allowed_frames={space: ()},
    )
    track = ControlTrack(
        track_id="frameless-optional",
        resource=explicit.resource,
        controller=controller,
        command_space=space,
        frames=(ControlFrame(0.0, ("value",), (0.5,), ("dimensionless",)),),
    )

    command = describe_control_target(explicit, controllers).command_spaces[0]
    assert command.frame_requirement is FrameRequirement.OPTIONAL
    assert command.allowed_frames == ()
    assert normalize_control_target_track(explicit, controllers, track) is track


def test_resource_capability_rejects_incomplete_axis_and_frame_metadata() -> None:
    with pytest.raises(ControlValidationError, match="requires explicit ordered axes"):
        ResourceCapability(
            resource=_resource(),
            command_spaces=frozenset({CommandSpaceId("articulation.position@1")}),
            controllers=frozenset({ControllerId("articulation.passthrough@1")}),
            max_command_rate_hz=100.0,
            axis_units={"articulation.position@1": {"hinge": frozenset({"rad"})}},
        )
    with pytest.raises(ControlValidationError, match="cover axis units exactly"):
        ResourceCapability(
            resource=_resource(),
            command_spaces=frozenset({CommandSpaceId("articulation.position@1")}),
            controllers=frozenset({ControllerId("articulation.passthrough@1")}),
            max_command_rate_hz=100.0,
            axis_units={"articulation.position@1": {"hinge": frozenset({"rad"})}},
            ordered_axes={"articulation.position@1": ()},
        )
    with pytest.raises(ControlValidationError, match="belong to its declared allowed frames"):
        ResourceCapability(
            resource=_resource("robots.any", "arm"),
            command_spaces=frozenset({CommandSpaceId("ee.pose@1")}),
            controllers=frozenset({ControllerId("ee.passthrough@1")}),
            max_command_rate_hz=100.0,
            default_frames={CommandSpaceId("ee.pose@1"): "world"},
        )


def test_description_rejects_inconsistent_controller_space_pairs() -> None:
    capability = ResourceCapability(
        resource=_resource(),
        command_spaces=frozenset({CommandSpaceId("articulation.position@1")}),
        controllers=frozenset({ControllerId("joint.passthrough@1")}),
        max_command_rate_hz=100.0,
        axis_units={"articulation.position@1": {"hinge": frozenset({"rad"})}},
        ordered_axes={"articulation.position@1": ("hinge",)},
    )

    with pytest.raises(UnsupportedControlError, match="no compatible controller"):
        describe_control_target(capability, default_passthrough_registry())


def test_control_chunk_executor_and_root_control_service_expose_only_read_only_target_metadata() -> None:
    capability = ResourceCapability(
        resource=_resource("robots.any_shape", "locomotion"),
        command_spaces=frozenset({CommandSpaceId("joint.position@1")}),
        controllers=frozenset({ControllerId("joint.passthrough@1")}),
        max_command_rate_hz=120.0,
        axis_units={
            "joint.position@1": {
                "left_track": frozenset({"rad"}),
                "right_track": frozenset({"rad"}),
            }
        },
        ordered_axes={"joint.position@1": ("left_track", "right_track")},
    )
    executor = ControlChunkExecutor(
        "target-test",
        controller_registry=default_passthrough_registry(),
        dependency_provider=_Dependencies(),
        capability_provider=_Capabilities(capability),
    )
    root = ControlService(executor)

    descriptor = root.describe_target(capability.resource)

    assert descriptor.resource == capability.resource
    assert [axis.name for axis in descriptor.command_spaces[0].axes] == ["left_track", "right_track"]
    assert descriptor.command_spaces[0].supports_linear is True
    assert tuple(item.controller_id for item in descriptor.controller_executions) == descriptor.controller_ids
    with pytest.raises(FrozenInstanceError):
        descriptor.controller_executions[0].supports_convergence = True  # type: ignore[misc]
    assert not hasattr(descriptor.command_spaces[0], "terminal_policies")
    assert not hasattr(descriptor.command_spaces[0], "supports_convergence")
    assert {"authority", "backend", "native_handle", "provider"}.isdisjoint(
        name.casefold() for name in dir(descriptor) if not name.startswith("_")
    )
    root.close(0.1)
