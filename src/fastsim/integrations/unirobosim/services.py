"""Plan-derived control admission and immutable world dependency services."""

from __future__ import annotations

from collections.abc import Callable, Mapping
from types import MappingProxyType

from fastsim.control import (
    ActuatorResource,
    CommandSpaceId,
    ControllerId,
    EmbeddedBaseJointCapability,
    ResourceCapability,
    ResourceGroupId,
    UnsupportedControlError,
    WorldDependencyError,
    WorldDependencyStamp,
)
from fastsim.runtime import EntityId

from .projection import UniRoboSimProjection

_POSITION_SPACE = CommandSpaceId("joint.position@1")
_TRAJECTORY_POINT_SPACE = CommandSpaceId("joint.trajectory_point@1")
_VELOCITY_SPACE = CommandSpaceId("joint.velocity@1")
_VELOCITY_UNITS = {"m": "m/s", "rad": "rad/s"}
_POSITION_CONTROLLER = ControllerId("joint.passthrough@1")


class PlanControlCapabilities:
    """Advertise only the controls represented by the frozen projection."""

    def __init__(self, projection: UniRoboSimProjection) -> None:
        if not isinstance(projection, UniRoboSimProjection):
            raise TypeError("projection must be UniRoboSimProjection")
        capabilities: dict[ActuatorResource, ResourceCapability] = {}
        for articulation in projection.articulations:
            for group_name, axes in articulation.groups:
                resource = ActuatorResource(EntityId(articulation.entity_id), ResourceGroupId(group_name))
                axis_units = {
                    _POSITION_SPACE: {axis: frozenset({articulation.joint_units[axis]}) for axis in axes},
                    _TRAJECTORY_POINT_SPACE: {axis: frozenset({articulation.joint_units[axis]}) for axis in axes},
                }
                # Velocity authority belongs only to the authored embedded base,
                # never to a group selected by a conventional name or axis units.
                if (articulation.embedded_base_joints is not None
                        and articulation.embedded_base_joints.group == group_name):
                    axis_units[_VELOCITY_SPACE] = {
                        axis: frozenset({_VELOCITY_UNITS[articulation.joint_units[axis]]}) for axis in axes
                    }
                capabilities[resource] = ResourceCapability(
                    resource=resource,
                    command_spaces=frozenset(axis_units),
                    controllers=frozenset({_POSITION_CONTROLLER}),
                    max_command_rate_hz=projection.control_hz,
                    axis_units=axis_units,
                    ordered_axes={space: axes for space in axis_units},
                    embedded_base_joints=(
                        None
                        if articulation.embedded_base_joints is None
                        or articulation.embedded_base_joints.group != group_name
                        else EmbeddedBaseJointCapability(
                            declaration_id=articulation.embedded_base_joints.declaration_id,
                            physical_joint_names=articulation.embedded_base_joints.physical_joint_names,
                            units=articulation.embedded_base_joints.units,
                            supported_models=articulation.embedded_base_joints.supported_models,
                            controller=_POSITION_CONTROLLER,
                        )
                    ),
                )
        self._capabilities: Mapping[ActuatorResource, ResourceCapability] = MappingProxyType(capabilities)

    @property
    def resources(self) -> tuple[ActuatorResource, ...]:
        return tuple(sorted(self._capabilities, key=str))

    def resolve(self, resource: ActuatorResource) -> ResourceCapability:
        if not isinstance(resource, ActuatorResource):
            raise UnsupportedControlError("control resource is invalid")
        try:
            return self._capabilities[resource]
        except KeyError:
            raise UnsupportedControlError(f"control resource {resource} is not represented by the Plan") from None


class PlanWorldDependencies:
    """Bind immutable Plan revisions to the adapter's current FastSim generation."""

    def __init__(
        self,
        projection: UniRoboSimProjection,
        *,
        generation: Callable[[], int],
    ) -> None:
        if not isinstance(projection, UniRoboSimProjection):
            raise TypeError("projection must be UniRoboSimProjection")
        if not callable(generation):
            raise TypeError("generation must be callable")
        self._generation = generation
        self._revision = projection.plan_digest
        self._scope_revisions = MappingProxyType(
            {articulation.entity_id: articulation.component_digest for articulation in projection.articulations}
        )

    def current(self, *, generation: int, scopes: tuple[str, ...]) -> WorldDependencyStamp:
        if not isinstance(generation, int) or isinstance(generation, bool) or generation <= 0:
            raise WorldDependencyError("world dependency generation must be positive")
        if not isinstance(scopes, tuple) or any(not isinstance(scope, str) for scope in scopes):
            raise WorldDependencyError("world dependency scopes must be a tuple of strings")
        if len(set(scopes)) != len(scopes):
            raise WorldDependencyError("world dependency scopes must be unique")
        current_generation = self._generation()
        if generation != current_generation:
            raise WorldDependencyError(
                f"world dependency generation {generation} is stale; current generation is {current_generation}"
            )
        unknown = tuple(sorted(set(scopes) - set(self._scope_revisions)))
        if unknown:
            raise WorldDependencyError(f"world dependency scopes are unknown: {', '.join(unknown)}")
        return WorldDependencyStamp(
            generation=current_generation,
            scene_revision=self._revision,
            collision_revision=self._revision,
            scoped_revisions=tuple((scope, self._scope_revisions[scope]) for scope in sorted(scopes)),
        )


__all__ = ("PlanControlCapabilities", "PlanWorldDependencies")
