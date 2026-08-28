"""Publish Mission-style overlays, metrics and events through public FastSim APIs."""

from __future__ import annotations

import asyncio
import math
from pathlib import Path

import fastsim
from fastsim.api.visualization import (
    VisualizationLifetime,
    boxes,
    labels,
    lines,
    points,
    poses,
    trajectory,
)

RUN_FILE = Path(__file__).with_name("run.yaml")
VISIBLE_HOLD_SECONDS = 60.0


async def main() -> None:
    async with fastsim.app(RUN_FILE, planning_reads=True) as simulation:
        await simulation.start()
        await simulation.visualization.publish(_static_overlays(), event_id="mission.debug.setup")
        await simulation.visualization.event(
            "mission.pick.started",
            "Planning a collision-free approach to the selected grasp pose",
            category="mission.pick",
            metadata={"robot": "robots.arm", "object": "objects.red_cube"},
        )

        planned = _planned_path()
        for index in range(2, len(planned) + 1):
            executed = planned[:index]
            await simulation.visualization.publish(
                (
                    trajectory(
                        "executed-ee-path",
                        executed,
                        sample_times_s=tuple(0.1 * item for item in range(len(executed))),
                        layer="mission",
                        group="executed_path",
                        color_rgba=(1.0, 0.68, 0.12, 1.0),
                        size=0.045,
                        source="demo.mission",
                    ),
                    points(
                        "current-ee",
                        (executed[-1],),
                        layer="mission",
                        group="current_state",
                        color_rgba=(1.0, 0.85, 0.18, 1.0),
                        size=0.16,
                        lifetime=VisualizationLifetime.frame(),
                        source="demo.mission",
                    ),
                ),
                event_id="mission.debug.execute",
            )
            progress = (index - 1) / (len(planned) - 1)
            await simulation.visualization.metric(
                "mission.pick.progress",
                {"planned": 1.0, "executed": progress, "tracking_error": 0.008 * math.sin(index * 0.7)},
                units={"planned": "1", "executed": "1", "tracking_error": "m"},
                metadata={"action": "pick", "object": "objects.red_cube"},
            )
            await asyncio.sleep(0.18)

        await simulation.visualization.event(
            "mission.pick.completed",
            "The end effector reached the selected grasp pose",
            category="mission.pick",
            severity="info",
        )
        operation = await simulation.control.submit_joints(
            actor="arm",
            group="arm",
            path=[
                [0.0, 0.0],
                [0.55, -0.38],
                [1.10, -0.76],
                [0.35, -0.18],
                [-0.45, 0.32],
                [0.0, 0.0],
            ],
            dt=0.35,
            timeout=15.0,
        )
        try:
            await operation.result(timeout=15.0)
        finally:
            await operation.release()
        await simulation.visualization.event(
            "control.joint_path.completed",
            "Joint command and measured state are available as one comparison chart",
            category="control.arm",
            severity="info",
        )
        print("Visualizer workstation: http://127.0.0.1:8030")
        print(f"Mission overlays remain active for {VISIBLE_HOLD_SECONDS:.0f} seconds.")
        await asyncio.sleep(VISIBLE_HOLD_SECONDS)


def _static_overlays() -> tuple[object, ...]:
    grasp_candidates = (
        ((0.50, 0.20, 0.34), (0.0, 0.7071068, 0.0, 0.7071068)),
        ((0.55, 0.15, 0.30), (0.5, 0.5, 0.5, 0.5)),
        ((0.55, 0.25, 0.30), (-0.5, 0.5, -0.5, 0.5)),
    )
    selected = (grasp_candidates[0],)
    target = (((0.20, 0.55, 0.32), (0.0, 0.7071068, 0.0, 0.7071068)),)
    contacts = ((0.53, 0.18, 0.25), (0.53, 0.22, 0.25))
    normals = tuple((contact, (contact[0] - 0.08, contact[1], contact[2])) for contact in contacts)
    return (
        poses(
            "grasp-candidates",
            grasp_candidates,
            layer="mission",
            group="grasp_candidates",
            color_rgba=(0.25, 0.92, 0.58, 0.8),
            size=0.11,
            source="demo.mission",
        ),
        poses(
            "selected-grasp",
            selected,
            layer="mission",
            group="selected_grasp",
            color_rgba=(1.0, 0.28, 0.16, 1.0),
            size=0.18,
            source="demo.mission",
        ),
        poses(
            "place-target",
            target,
            layer="mission",
            group="target_pose",
            color_rgba=(0.22, 0.62, 1.0, 1.0),
            size=0.16,
            source="demo.mission",
        ),
        boxes(
            "object-bounds",
            (((0.55, 0.20, 0.125), (0.25, 0.25, 0.25), (0.0, 0.0, 0.0, 1.0)),),
            layer="planning",
            group="object_bounds",
            color_rgba=(1.0, 0.25, 0.18, 0.85),
            size=0.035,
            source="demo.mission",
        ),
        trajectory(
            "planned-ee-path",
            _planned_path(),
            sample_times_s=tuple(0.1 * item for item in range(len(_planned_path()))),
            layer="mission",
            group="planned_path",
            color_rgba=(0.15, 0.86, 1.0, 1.0),
            size=0.035,
            source="demo.mission",
        ),
        points(
            "contact-points",
            contacts,
            layer="physics",
            group="contacts",
            color_rgba=(1.0, 0.22, 0.22, 1.0),
            size=0.14,
            source="demo.mission",
        ),
        lines(
            "contact-normals",
            normals,
            layer="physics",
            group="contact_normals",
            color_rgba=(1.0, 0.74, 0.18, 1.0),
            size=0.035,
            source="demo.mission",
        ),
        labels(
            "semantic-labels",
            ((0.55, 0.20, 0.44), (0.20, 0.55, 0.44)),
            ("RED CUBE", "PLACE TARGET"),
            layer="semantics",
            group="labels",
            color_rgba=(0.94, 0.96, 1.0, 1.0),
            size=0.015,
            source="demo.mission",
        ),
    )


def _planned_path() -> tuple[tuple[float, float, float], ...]:
    return tuple(
        (
            -0.15 + 0.65 * index / 23.0,
            -0.05 + 0.25 * index / 23.0,
            0.55 - 0.21 * (index / 23.0) ** 1.4,
        )
        for index in range(24)
    )


if __name__ == "__main__":
    asyncio.run(main())
