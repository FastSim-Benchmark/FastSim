"""Capture a packed RGB frame from a real scene camera and save it as PNG."""

import asyncio
from pathlib import Path

from PIL import Image

import fastsim

RUN_FILE = Path(__file__).with_name("run.yaml")
OUTPUT_DIR = Path(__file__).with_name("output")
OUTPUT_FILE = OUTPUT_DIR / "overview-1280x720.png"
EXPECTED_SIZE = (1280, 720)


async def main() -> None:
    async with fastsim.app(RUN_FILE) as simulation:
        await simulation.start()
        frame = await simulation.camera_rgb("sensors.overview", timeout=30.0)

    actual_size = (frame.width_px, frame.height_px)
    if actual_size != EXPECTED_SIZE:
        raise RuntimeError(f"expected {EXPECTED_SIZE[0]}x{EXPECTED_SIZE[1]} RGB, got {actual_size[0]}x{actual_size[1]}")

    OUTPUT_DIR.mkdir(parents=True, exist_ok=True)
    image = Image.frombytes("RGB", (frame.width_px, frame.height_px), frame.data)
    image.save(OUTPUT_FILE)
    print(f"Saved {frame.width_px}x{frame.height_px} RGB frame to {OUTPUT_FILE}")


if __name__ == "__main__":
    asyncio.run(main())
