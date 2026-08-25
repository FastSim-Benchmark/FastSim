"""Pause, step, resume, and reset one live FastSim application."""

import asyncio
from pathlib import Path

import fastsim

RUN_FILE = Path(__file__).with_name("run.yaml")


def show(label: str, snapshot) -> None:
    runtime = snapshot.runtime
    print(
        f"{label:>12}: state={snapshot.state.value}, "
        f"tick={runtime.tick}, generation={runtime.generation}"
    )


async def main() -> None:
    async with fastsim.app(RUN_FILE) as simulation:
        show("start", await simulation.start())
        show("pause", await simulation.pause())
        show("single step", await simulation.single_step())
        show("resume", await simulation.resume())
        show("pause again", await simulation.pause())
        show("reset", await simulation.reset())


if __name__ == "__main__":
    asyncio.run(main())
