"""Move a hinged door through the same generic joint API used for any articulation."""

import asyncio
import math
from pathlib import Path

import fastsim

RUN_FILE = Path(__file__).with_name("run.yaml")
VISIBLE_HOLD_SECONDS = 3.0
EXPECTED_FRAMES = 3
FINAL_TARGET_RAD = 0.20
FINAL_TOLERANCE_RAD = 0.08


async def main() -> None:
    async with fastsim.app(RUN_FILE, planning_reads=True) as simulation:
        await simulation.start()
        await asyncio.sleep(1.0)

        targets = await simulation.control.targets()
        door_target = next(item for item in targets if item.entity_id == "articulations.door")
        print(f"Controlling {door_target.entity_id}/{door_target.resource_group}")

        result = await simulation.control.joints(
            actor="door",
            group="door",
            path=[[0.0], [0.75], [0.20]],
            dt=0.75,
            timeout=20.0,
        )

        await simulation.pause()
        state = await simulation.scene.state()
        door_state = next(item for item in state.articulation_states if item.entity_id == "articulations.door")
        if result.status.value != "succeeded":
            raise RuntimeError(f"door chunk did not succeed: {result.status.value}")
        if (result.applied_frames, result.planned_frames) != (EXPECTED_FRAMES, EXPECTED_FRAMES):
            raise RuntimeError(
                f"expected {EXPECTED_FRAMES}/{EXPECTED_FRAMES} applied frames, "
                f"got {result.applied_frames}/{result.planned_frames}"
            )
        if len(door_state.positions) != 1 or door_state.position_units != ("rad",):
            raise RuntimeError("door state does not contain exactly one radian joint")
        final_angle = door_state.positions[0]
        final_error = abs(final_angle - FINAL_TARGET_RAD)
        if not math.isfinite(final_angle) or final_error > FINAL_TOLERANCE_RAD:
            raise RuntimeError(
                f"final door angle {final_angle!r} is outside "
                f"{FINAL_TARGET_RAD:.2f} +/- {FINAL_TOLERANCE_RAD:.2f} rad"
            )

        print(f"Chunk status: {result.status.value}")
        print(f"Applied frames: {result.applied_frames}/{result.planned_frames}")
        print(f"Final door angle: {final_angle:.3f} rad (error={final_error:.3f}, tolerance={FINAL_TOLERANCE_RAD:.3f})")

        await asyncio.sleep(VISIBLE_HOLD_SECONDS)


if __name__ == "__main__":
    asyncio.run(main())
