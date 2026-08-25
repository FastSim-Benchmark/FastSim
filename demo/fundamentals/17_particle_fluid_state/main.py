"""Read particle-fluid snapshots before and after explicit physics steps."""

import asyncio
import math
from pathlib import Path

import fastsim

RUN_FILE = Path(__file__).with_name("run.yaml")
PHYSICS_STEPS = 60


def centroid(snapshot) -> tuple[float, float, float]:
    """Compute the world-frame centroid from an immutable particle snapshot."""

    return tuple(float(snapshot.positions_m[:, axis].mean()) for axis in range(3))


async def main() -> None:
    async with fastsim.app(RUN_FILE) as simulation:
        await simulation.start()
        await simulation.pause()

        before = await simulation.particle_fluid("fluids.water", timeout=30.0)
        for _ in range(PHYSICS_STEPS):
            await simulation.single_step()
        after = await simulation.particle_fluid("fluids.water", timeout=30.0)

        before_centroid = centroid(before)
        after_centroid = centroid(after)
        displacement = math.dist(before_centroid, after_centroid)

        if before.particle_count != after.particle_count:
            raise RuntimeError("particle count changed while the fixed-count fluid advanced")
        if after.sim_tick <= before.sim_tick:
            raise RuntimeError("physics did not advance between the two snapshots")
        if displacement <= 1.0e-6:
            raise RuntimeError("the fluid centroid did not move after 60 gravity steps")

        print(f"Particle count: {before.particle_count}")
        print(f"Ticks: {before.sim_tick} -> {after.sim_tick}")
        print(f"Centroid before (m): {before_centroid}")
        print(f"Centroid after  (m): {after_centroid}")
        print(f"Centroid displacement (m): {displacement:.6f}")


if __name__ == "__main__":
    asyncio.run(main())
