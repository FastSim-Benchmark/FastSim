"""Cancel a partly consumed joint-control operation explicitly."""

import asyncio
from pathlib import Path

import fastsim

RUN_FILE = Path(__file__).with_name("run.yaml")
FRAME_DT = 1.0 / 60.0
PLANNED_FRAMES = 240
CANCEL_AFTER_FRAMES = 24


def linear_path(frames: int) -> list[list[float]]:
    """Create a long two-joint path that cannot finish before cancellation."""

    return [
        [
            1.2 * index / (frames - 1),
            -0.9 * index / (frames - 1),
        ]
        for index in range(frames)
    ]


async def main() -> None:
    async with fastsim.app(RUN_FILE) as simulation:
        await simulation.start()
        await simulation.pause()

        operation = await simulation.control.submit_joints(
            actor="arm",
            group="arm",
            path=linear_path(PLANNED_FRAMES),
            dt=FRAME_DT,
            timeout=10.0,
        )

        for _ in range(CANCEL_AFTER_FRAMES + 60):
            status = await operation.status()
            if status.progress.applied_frames >= CANCEL_AFTER_FRAMES:
                break
            await simulation.single_step()
        else:
            raise RuntimeError("the long operation did not reach the cancellation point")

        applied_before_cancel = (await operation.status()).progress.applied_frames
        cancellation_accepted = await operation.cancel(timeout=5.0)
        result = await operation.result(timeout=5.0)
        await operation.release()

        if not cancellation_accepted:
            raise RuntimeError("FastSim did not accept cancellation of the active operation")
        if result.status.value != "cancelled":
            raise RuntimeError(f"expected cancelled, received {result.status.value}")
        if result.applied_frames >= result.planned_frames:
            raise RuntimeError("the operation finished before the cancellation was observed")

        print(f"Cancellation accepted: {cancellation_accepted}")
        print(f"Status: {result.status.value}")
        print(f"Frames before cancel: {applied_before_cancel}")
        print(f"Applied/planned frames: {result.applied_frames}/{result.planned_frames}")


if __name__ == "__main__":
    asyncio.run(main())
