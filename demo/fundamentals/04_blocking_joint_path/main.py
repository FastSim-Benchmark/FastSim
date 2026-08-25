"""Execute four joint targets in order and wait for the whole path."""

import asyncio
from pathlib import Path

import fastsim

RUN_FILE = Path(__file__).with_name("run.yaml")


async def main() -> None:
    async with fastsim.app(RUN_FILE) as simulation:
        await simulation.start()
        await simulation.pause()

        operation = await simulation.control.submit_joints(
            actor="arm",
            group="arm",
            path=[
                [0.0, 0.0],
                [1.0, -0.7],
                [-0.9, 0.8],
                [0.5, -0.4],
            ],
            dt=0.35,
            timeout=10.0,
        )

        await simulation.resume()
        try:
            result = await operation.result(timeout=10.0)
        finally:
            await operation.release()

        print(f"Chunk status: {result.status.value}")
        print(f"Applied frames: {result.applied_frames}/{result.planned_frames}")


if __name__ == "__main__":
    asyncio.run(main())
