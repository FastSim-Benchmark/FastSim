"""Read immutable Scenario input and the identity of one live Run."""

import asyncio
from pathlib import Path

import fastsim

RUN_FILE = Path(__file__).with_name("run.yaml")


async def main() -> None:
    async with fastsim.app(RUN_FILE) as simulation:
        scenario = simulation.scenario
        await simulation.start()
        info = await simulation.run_info()

        print(f"Run name: {info.name}")
        print(f"Backend: {info.backend}")
        print(f"Run id: {info.run_id}")
        print(f"Plan digest: {info.plan_digest}")
        print(f"Scenario digest: {scenario.digest}")
        print(f"Scene sections: {sorted(scenario.scene)}")
        print(f"Behavior custom config: {scenario.behavior['plugin_custom_test']}")
        print(f"Evaluation custom config: {scenario.evaluation['plugin_custom_test']}")


if __name__ == "__main__":
    asyncio.run(main())
