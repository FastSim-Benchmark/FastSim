"""Drive a robot arm and an articulated door in one control operation."""

import asyncio
from pathlib import Path

import fastsim
from fastsim.control import ActuatorResource, ControlFrame, ControlTrack, InterpolationMode

RUN_FILE = Path(__file__).with_name("run.yaml")
TRACK_DURATION_S = 0.6


def joint_position_space(descriptor):
    """Select the joint-position contract advertised by one public descriptor."""

    matches = tuple(
        space for space in descriptor.command_spaces if space.command_space_id == "joint.position@1"
    )
    if len(matches) != 1:
        raise RuntimeError(
            f"{descriptor.entity_id}/{descriptor.resource_group} has no unique joint.position@1 space"
        )
    return matches[0]


def target_for(group: str, axis_count: int) -> tuple[float, ...]:
    """Return the tutorial target while deriving its shape from the descriptor."""

    if group == "arm":
        return tuple(0.7 if index % 2 == 0 else -0.45 for index in range(axis_count))
    if group == "door":
        return (0.65,) * axis_count
    raise RuntimeError(f"this tutorial has no target for resource group {group!r}")


def track_from_descriptor(descriptor) -> ControlTrack:
    """Build a portable track without reading a native Isaac object."""

    space = joint_position_space(descriptor)
    axes = tuple(axis.name for axis in space.axes)
    units = tuple(axis.units[0] for axis in space.axes)
    semantics = {name: choices[0] for name, choices in space.required_semantics.items()}
    interpolation = (
        InterpolationMode.LINEAR if space.supports_linear else InterpolationMode.ZERO_ORDER_HOLD
    )
    return ControlTrack(
        track_id=f"tutorial-{descriptor.resource_group}",
        resource=ActuatorResource(descriptor.entity_id, descriptor.resource_group),
        controller=space.controller_ids[0],
        command_space=space.command_space_id,
        frames=(
            ControlFrame(0.0, axes, (0.0,) * len(axes), units),
            ControlFrame(TRACK_DURATION_S, axes, target_for(descriptor.resource_group, len(axes)), units),
        ),
        interpolation=interpolation,
        semantics=semantics,
    )


async def main() -> None:
    async with fastsim.app(RUN_FILE) as simulation:
        await simulation.start()
        await simulation.pause()

        descriptors = await simulation.control.targets()
        selected = tuple(
            descriptor for descriptor in descriptors if descriptor.resource_group in {"arm", "door"}
        )
        if len(selected) != 2 or {item.resource_group for item in selected} != {"arm", "door"}:
            raise RuntimeError("the Run must expose exactly one arm target and one door target")

        tracks = tuple(track_from_descriptor(descriptor) for descriptor in selected)
        operation = await simulation.control.submit_tracks(tracks, timeout=10.0)

        await simulation.resume()
        try:
            result = await operation.result(timeout=10.0)
        finally:
            await operation.release()

        if result.status.value != "succeeded" or len(result.track_results) != 2:
            raise RuntimeError(
                "the two-resource operation did not complete as one successful chunk: "
                f"status={result.status.value}, reason={result.reason_code}, "
                f"tracks={len(result.track_results)}, diagnostics={dict(result.diagnostics)}"
            )

        print(f"Discovered resources: {[str(track.resource) for track in tracks]}")
        print(f"Operation status: {result.status.value}")
        for track_result in result.track_results:
            print(
                f"{track_result.track_id}: "
                f"{track_result.applied_frames}/{track_result.planned_frames} frames"
            )


if __name__ == "__main__":
    asyncio.run(main())
