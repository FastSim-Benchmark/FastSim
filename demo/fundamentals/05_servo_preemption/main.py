"""Replace a partly consumed control chunk, as a model servo loop would."""

import asyncio
from pathlib import Path

import fastsim

RUN_FILE = Path(__file__).with_name("run.yaml")
FRAME_DT = 1.0 / 60.0


def linear_path(start: tuple[float, float], end: tuple[float, float], frames: int) -> list[list[float]]:
    return [
        [
            start[axis] + (end[axis] - start[axis]) * index / (frames - 1)
            for axis in range(2)
        ]
        for index in range(frames)
    ]


async def main() -> None:
    async with fastsim.app(RUN_FILE) as simulation:
        await simulation.start()
        await simulation.pause()

        old_chunk = await simulation.control.submit_joints(
            actor="arm",
            group="arm",
            path=linear_path((0.0, 0.0), (1.2, -0.9), frames=40),
            dt=FRAME_DT,
            preempt=True,
        )

        for _ in range(60):
            if (await old_chunk.status()).progress.applied_frames >= 20:
                break
            await simulation.single_step()
        else:
            raise RuntimeError("old chunk did not apply 20 frames within 60 physics steps")

        new_chunk = await simulation.control.submit_joints(
            actor="arm",
            group="arm",
            path=linear_path((0.6, -0.45), (-1.0, 0.7), frames=40),
            dt=FRAME_DT,
        )

        for _ in range(80):
            if (await new_chunk.status()).done:
                break
            await simulation.single_step()
        else:
            raise RuntimeError("new chunk did not finish within 80 physics steps")

        old_result = await old_chunk.result(timeout=5.0)
        new_result = await new_chunk.result(timeout=5.0)
        await old_chunk.release()
        await new_chunk.release()

        print(f"Old chunk: {old_result.status.value}, applied={old_result.applied_frames}/40")
        print(f"New chunk: {new_result.status.value}, applied={new_result.applied_frames}/40")


if __name__ == "__main__":
    asyncio.run(main())
