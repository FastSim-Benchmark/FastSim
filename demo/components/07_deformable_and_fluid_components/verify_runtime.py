"""Verify the visible Isaac deformable path through the public Application API."""

from __future__ import annotations

import asyncio
from pathlib import Path

import fastsim

RUN_FILE = Path(__file__).with_name("run.yaml")


async def main() -> None:
    async with fastsim.app(RUN_FILE, timeout=300.0) as simulation:
        before = await simulation.deformable("deformables.cloth", timeout=30.0)
        await simulation.start(timeout=30.0)
        await asyncio.sleep(1.0)
        await simulation.pause(timeout=30.0)
        after = await simulation.deformable("deformables.cloth", timeout=30.0)

        before_z = float(before.positions_m[:, 2].mean())
        after_z = float(after.positions_m[:, 2].mean())
        if before.node_count != 144 or after.node_count != 144:
            raise RuntimeError("the resolved cloth must expose exactly 144 nodes")
        if after_z >= before_z:
            raise RuntimeError("the visible native cloth did not move under gravity")
        print(
            f"nodes={after.node_count}\n"
            f"generation={after.generation}\n"
            f"tick={after.sim_tick}\n"
            f"centroid_z_before_m={before_z:.9f}\n"
            f"centroid_z_after_m={after_z:.9f}"
        )


if __name__ == "__main__":
    asyncio.run(main())
