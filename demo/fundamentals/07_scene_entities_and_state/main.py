"""Inspect portable scene structure and live state without native simulator handles."""

import asyncio
import math
from pathlib import Path

import fastsim

RUN_FILE = Path(__file__).with_name("run.yaml")
VISIBLE_HOLD_SECONDS = 3.0
AUTHORED_ENTITY_IDS = (
    "articulations.door",
    "objects.red_cube",
    "robots.arm",
)
EXPECTED_JOINT_NAMES = {
    "articulations.door": frozenset({"door_hinge"}),
    "robots.arm": frozenset({"joint_1", "joint_2"}),
}
INITIAL_JOINT_TOLERANCE_RAD = 0.02


async def main() -> None:
    async with fastsim.app(RUN_FILE, planning_reads=True) as simulation:
        await simulation.start()
        await simulation.pause()

        catalog = await simulation.scene.catalog()
        state = await simulation.scene.state()
        entities = {item.entity_id: item for item in catalog.entities}
        entity_states = {item.entity_id: item for item in state.entity_states}
        articulation_states = {item.entity_id: item for item in state.articulation_states}
        joint_names = {
            item.entity_id: {joint.joint_id: joint.authored_name for joint in item.joints}
            for item in catalog.articulations
        }

        print(f"Scene generation: {catalog.generation}")
        for entity_id in AUTHORED_ENTITY_IDS:
            descriptor = entities[entity_id]
            live = entity_states[entity_id]
            if not all(math.isfinite(value) for value in live.pose.xyz_m):
                raise RuntimeError(f"{entity_id} has a non-finite root position")
            print(
                f"{entity_id}: kind={descriptor.kind}, "
                f"xyz_m={live.pose.xyz_m}, groups={descriptor.control_resource_groups}"
            )

        for entity_id in ("articulations.door", "robots.arm"):
            joints = articulation_states[entity_id]
            positions = {
                joint_names[entity_id][joint_id]: position
                for joint_id, position in zip(joints.joint_ids, joints.positions, strict=True)
            }
            if frozenset(positions) != EXPECTED_JOINT_NAMES[entity_id]:
                raise RuntimeError(f"{entity_id} published unexpected joint names: {tuple(positions)}")
            if any(
                not math.isfinite(position) or abs(position) > INITIAL_JOINT_TOLERANCE_RAD
                for position in positions.values()
            ):
                raise RuntimeError(
                    f"{entity_id} initial joints exceed +/-{INITIAL_JOINT_TOLERANCE_RAD:.3f} rad: {positions}"
                )
            print(f"{entity_id} joints: {positions}")

        print(f"Initial joint gate: all values within +/-{INITIAL_JOINT_TOLERANCE_RAD:.3f} rad")

        await asyncio.sleep(VISIBLE_HOLD_SECONDS)


if __name__ == "__main__":
    asyncio.run(main())
