"""Measure one short, real Isaac Lab Visualizer performance case."""

from __future__ import annotations

import argparse
import asyncio
import json
import time
from pathlib import Path

import fastsim


async def main(config: Path, output: Path, warmup_s: float, sample_s: float) -> None:
    opened = time.monotonic()
    async with fastsim.app(config, timeout=120.0) as simulation:
        await simulation.start(timeout=120.0)
        started = time.monotonic()
        run_info = await simulation.run_info()
        await asyncio.sleep(warmup_s)
        before = await simulation.snapshot()
        measured = time.monotonic()
        await asyncio.sleep(sample_s)
        after = await simulation.snapshot()
        ended = time.monotonic()
        wall_s = ended - measured
        tick_delta = after.runtime.tick - before.runtime.tick
        sim_time_delta_s = after.runtime.sim_time_seconds - before.runtime.sim_time_seconds
        payload = {
            "schema": "fastsim-visualizer-performance-case/1",
            "config": config.name,
            "run_name": run_info.name,
            "backend": run_info.backend,
            "launch_profile": "visible",
            "physics_hz": 60,
            "startup_wall_s": started - opened,
            "warmup_wall_s": measured - started,
            "sample_wall_s": wall_s,
            "tick_delta": tick_delta,
            "sim_time_delta_s": sim_time_delta_s,
            "ticks_per_wall_s": tick_delta / wall_s,
            "rtf": sim_time_delta_s / wall_s,
        }
    output.parent.mkdir(parents=True, exist_ok=True)
    output.write_text(json.dumps(payload, indent=2) + "\n", encoding="utf-8")
    print(json.dumps(payload, indent=2))


def _args() -> argparse.Namespace:
    parser = argparse.ArgumentParser()
    parser.add_argument("config", type=Path)
    parser.add_argument("--output", type=Path, required=True)
    parser.add_argument("--warmup-s", type=float, default=2.0)
    parser.add_argument("--sample-s", type=float, default=5.0)
    return parser.parse_args()


if __name__ == "__main__":
    arguments = _args()
    asyncio.run(
        main(
            arguments.config.resolve(),
            arguments.output.resolve(),
            arguments.warmup_s,
            arguments.sample_s,
        )
    )
