"""Keep a real budget-limited Visualizer session open for browser acceptance."""

from __future__ import annotations

import asyncio
from pathlib import Path

from main import _static_overlays

import fastsim

RUN_FILE = Path(__file__).with_name("run.budget.yaml")


async def main() -> None:
    async with fastsim.app(RUN_FILE, planning_reads=True, timeout=120.0) as simulation:
        await simulation.start(timeout=120.0)
        await simulation.visualization.publish(
            _static_overlays(),
            event_id="acceptance.geometry_budget",
        )
        print("Budget workstation: http://127.0.0.1:8031")
        await asyncio.sleep(45.0)


if __name__ == "__main__":
    asyncio.run(main())
