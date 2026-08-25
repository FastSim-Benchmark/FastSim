"""Discover portable frame IDs and look up one live world-frame transform."""

import asyncio
import math
from pathlib import Path

import fastsim

RUN_FILE = Path(__file__).with_name("run.yaml")
VISIBLE_HOLD_SECONDS = 3.0


async def main() -> None:
    async with fastsim.app(RUN_FILE, planning_reads=True) as simulation:
        await simulation.start()
        await simulation.pause()

        catalog = await simulation.frames.catalog()
        world = next(frame for frame in catalog.frames if frame.kind.value == "world")
        arm_frames = [frame for frame in catalog.frames if frame.owner_entity_id == "robots.arm"]
        arm_links = [
            frame
            for frame in arm_frames
            if frame.kind.value == "link"
        ]
        parent_frame_ids = {frame.parent_frame_id for frame in arm_frames if frame.parent_frame_id is not None}
        leaf_links = [frame for frame in arm_links if frame.frame_id not in parent_frame_ids]
        if len(leaf_links) != 1:
            raise RuntimeError(f"expected exactly one arm leaf link, found {len(leaf_links)}")
        source = leaf_links[0]
        world_from_source = await simulation.frames.transform(source.frame_id, world.frame_id)
        translation = world_from_source.target_T_source.xyz_m
        quaternion = world_from_source.target_T_source.quat_xyzw
        if not all(math.isfinite(value) for value in (*translation, *quaternion)):
            raise RuntimeError("leaf-link transform contains a non-finite value")
        quaternion_norm = math.sqrt(sum(value * value for value in quaternion))
        if abs(quaternion_norm - 1.0) > 1.0e-4:
            raise RuntimeError(f"leaf-link quaternion norm is {quaternion_norm}, expected 1")

        print("Arm frame graph:")
        for frame in arm_links:
            print(f"  {frame.frame_id} <- parent {frame.parent_frame_id}")
        print(f"Selected leaf link: {source.frame_id}")
        print(f"Lookup meaning: {world_from_source.target_frame}_T_{world_from_source.source_frame}")
        print(f"Translation (m): {translation}")
        print(f"Quaternion (xyzw): {quaternion}, norm={quaternion_norm:.6f}")

        await asyncio.sleep(VISIBLE_HOLD_SECONDS)


if __name__ == "__main__":
    asyncio.run(main())
