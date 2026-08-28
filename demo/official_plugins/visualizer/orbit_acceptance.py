"""Record a real mounted-camera orbit around native planning geometry."""

from __future__ import annotations

import argparse
import asyncio
import json
from contextlib import suppress
from pathlib import Path

from acceptance import FPS, SceneCameraRecorder, _wait_for_camera
from main import _static_overlays

import fastsim

RUN_FILE = Path(__file__).with_name("run.orbit.yaml")


async def main(output_dir: Path) -> None:
    output_dir.mkdir(parents=True, exist_ok=True)
    video = output_dir / "VA-02-planning-geometry-orbit.mp4"
    recorder = SceneCameraRecorder(video, camera_entity_id="sensors.orbit")
    stop = asyncio.Event()

    async with fastsim.app(RUN_FILE, timeout=120.0) as simulation:
        await simulation.start(timeout=120.0)
        info = await simulation.run_info()
        camera_task = asyncio.create_task(recorder.record(simulation, stop))
        try:
            await _wait_for_camera(recorder)
            await simulation.visualization.publish(
                _static_overlays(),
                event_id="planning.geometry.orbit.visible",
            )
            await asyncio.sleep(1.0)
            operation = await simulation.control.submit_joints(
                actor="arm",
                group="arm",
                path=[
                    [-1.10 + 2.20 * index / 179.0, 0.0]
                    for index in range(180)
                ],
                dt=1.0 / 60.0,
                timeout=15.0,
            )
            try:
                await asyncio.sleep(1.5)
                recorder.screenshot(output_dir / "VA-02-planning-geometry-orbit.png")
                await operation.result(timeout=15.0)
            finally:
                await operation.release()
            await asyncio.sleep(1.0)
        finally:
            stop.set()
            with suppress(asyncio.TimeoutError):
                await asyncio.wait_for(camera_task, timeout=15.0)

    recorder.close()
    if recorder.frames < FPS * 4:
        raise RuntimeError(f"planning-geometry orbit recording is unexpectedly short: {recorder.frames}")
    metadata = {
        "schema": "fastsim-visualization-orbit-acceptance/1",
        "backend": info.backend,
        "run_name": info.name,
        "plan_digest": info.plan_digest,
        "camera": "sensors.orbit",
        "mount": "robots.arm.links.link_1",
        "resolution": [1280, 720],
        "fps": FPS,
        "frames": recorder.frames,
        "first_tick": recorder.first_tick,
        "last_tick": recorder.last_tick,
        "first_sim_time_s": recorder.first_sim_time_s,
        "last_sim_time_s": recorder.last_sim_time_s,
    }
    (output_dir / "VA-02-planning-geometry-orbit.json").write_text(
        json.dumps(metadata, indent=2) + "\n",
        encoding="utf-8",
    )
    print(json.dumps(metadata, indent=2))


def _parse_args() -> argparse.Namespace:
    parser = argparse.ArgumentParser()
    parser.add_argument("--output-dir", type=Path, required=True)
    return parser.parse_args()


if __name__ == "__main__":
    asyncio.run(main(_parse_args().output_dir.resolve()))
