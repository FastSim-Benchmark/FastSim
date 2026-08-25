"""Start FastSim and read portable status and state snapshots."""

import asyncio
from pathlib import Path

import fastsim

RUN_FILE = Path(__file__).with_name("run.yaml")


async def main() -> None:
    async with fastsim.app(RUN_FILE) as simulation:
        started = await simulation.start()
        info = await simulation.run_info()
        await simulation.pause()
        await simulation.single_step()
        state = await simulation.state()

        print(f"Application state: {started.state.value}")
        print(f"Run: {info.name} ({info.backend})")
        print(f"Generation: {state.generation}")
        print(f"Simulation tick: {state.sim_tick}")
        print(f"World fields: {sorted(state.world.values)}")


if __name__ == "__main__":
    asyncio.run(main())
