"""Record a real conditional-breakpoint Interactive Debug session."""

from __future__ import annotations

import argparse
import asyncio
import json
import time
from contextlib import suppress
from pathlib import Path

from acceptance import SceneCameraRecorder
from fastsim_plugin_interactive_debug import DebugStatus, InteractiveDebugSession
from PIL import Image

import fastsim
from fastsim.api.visualization import boxes, labels, points

RUN_FILE = Path(__file__).with_name("run.yaml")


async def main(output_dir: Path) -> None:
    output_dir.mkdir(parents=True, exist_ok=True)
    recorder = SceneCameraRecorder(output_dir / "VA-08-interactive-debug.mp4")
    stop = asyncio.Event()
    transcript: list[dict[str, object]] = []

    async with fastsim.app(RUN_FILE, planning_reads=True, timeout=120.0) as simulation:
        await simulation.start(timeout=120.0)
        camera_task = asyncio.create_task(recorder.record(simulation, stop))
        debug = InteractiveDebugSession(simulation, monitor_interval_s=0.05)
        debug.add_watch("runtime_tick", "/application/runtime/tick")
        debug.add_watch(
            "arm_joint_1",
            "/scene/entities/robots.arm/articulation/state/positions/0",
        )
        await debug.attach()
        await debug.start_monitoring(interval_s=0.05)
        await simulation.visualization.publish(
            _phase_overlay(
                "WATCHING JOINT STATE",
                _watch_summary(debug.status),
                (0.22, 0.92, 1.0, 1.0),
            ),
            event_id="interactive_debug.monitoring",
        )
        operation = await simulation.control.submit_joints(
            actor="arm",
            group="arm",
            path=_linear_path((0.0, 0.0), (1.25, -0.82), 180),
            dt=1.0 / 60.0,
            timeout=30.0,
        )
        armed = await debug.refresh(source="breakpoint_arm")
        if armed.tick is None:
            raise RuntimeError("Interactive Debug did not capture the runtime tick")
        breakpoint_tick = armed.tick + 50
        debug.add_breakpoint(
            "pause_during_control",
            watch="runtime_tick",
            operator="ge",
            expected=breakpoint_tick,
            action="pause",
        )
        try:
            await _wait_for_pause(debug, timeout_s=15.0)
            paused = debug.status
            transcript.append(_status_record("automatic_breakpoint_pause", paused))
            await simulation.visualization.publish(
                _phase_overlay(
                    "BREAKPOINT HIT  /  PAUSED",
                    _watch_summary(paused),
                    (1.0, 0.24, 0.16, 1.0),
                ),
                event_id="interactive_debug.breakpoint_hit",
            )

            await debug.step(1)
            await asyncio.sleep(1.5)
            evidence = await debug.capture_evidence(camera_entity_id="sensors.overview")
            assert evidence.screenshot is not None
            Image.frombytes(
                "RGB",
                (evidence.screenshot.metadata.width, evidence.screenshot.metadata.height),
                evidence.screenshot.rgb24,
            ).save(output_dir / "VA-08-interactive-debug-evidence.png")
            transcript.append(
                {
                    "action": "capture_evidence",
                    "watch_count": len(evidence.watches),
                    "breakpoint_hits": len(evidence.breakpoint_hits),
                    "state_history": len(evidence.states),
                    "event_history": len(evidence.events),
                    "screenshot": {
                        "entity_id": evidence.screenshot.metadata.entity_id,
                        "width": evidence.screenshot.metadata.width,
                        "height": evidence.screenshot.metadata.height,
                        "generation": evidence.screenshot.metadata.generation,
                        "tick": evidence.screenshot.metadata.tick,
                        "sha256": evidence.screenshot.metadata.sha256,
                    },
                }
            )

            await simulation.visualization.publish(
                _phase_overlay(
                    "SINGLE STEP x5",
                    _watch_summary(debug.status),
                    (1.0, 0.72, 0.18, 1.0),
                ),
                event_id="interactive_debug.single_step",
            )
            stepped = await debug.step(5)
            transcript.append(_status_record("single_step_5", stepped))
            await asyncio.sleep(1.2)

            await simulation.visualization.publish(
                _phase_overlay(
                    "RESUMED AFTER INSPECTION",
                    _watch_summary(stepped),
                    (0.20, 1.0, 0.56, 1.0),
                ),
                event_id="interactive_debug.resumed",
            )
            resumed = await debug.resume(timeout=30.0)
            transcript.append(_status_record("resume", resumed))
            with suppress(TimeoutError):
                await operation.result(timeout=8.0)
            await asyncio.sleep(2.0)
        finally:
            await operation.release()
            await debug.close()
            stop.set()
            with suppress(asyncio.TimeoutError):
                await asyncio.wait_for(camera_task, timeout=15.0)

    recorder.close()
    if recorder.frames < 90:
        raise RuntimeError(f"Interactive Debug video is unexpectedly short: {recorder.frames} frames")
    (output_dir / "VA-08-interactive-debug-transcript.json").write_text(
        json.dumps(
            {
                "schema": "fastsim-interactive-debug-acceptance/1",
                "backend": "isaaclab",
                "camera": "sensors.overview",
                "resolution": [1280, 720],
                "frames": recorder.frames,
                "breakpoint": {
                    "watch": "runtime_tick",
                    "operator": "ge",
                    "expected": breakpoint_tick,
                    "armed_after_control_submit": True,
                },
                "actions": transcript,
            },
            indent=2,
            ensure_ascii=False,
        )
        + "\n",
        encoding="utf-8",
    )


def _phase_overlay(
    text: str,
    details: str,
    color: tuple[float, float, float, float],
) -> tuple[object, ...]:
    common = {
        "layer": "interactive_debug",
        "group": "phase",
        "color_rgba": color,
        "source": "acceptance.interactive_debug",
    }
    return (
        labels(
            "debug-phase-label",
            ((-0.36, 0.14, 0.77), (-0.36, 0.14, 0.70)),
            (text, details),
            size=0.014,
            **common,
        ),
        boxes(
            "debug-phase-box",
            (((0.55, 0.20, 0.125), (0.36, 0.36, 0.34), (0.0, 0.0, 0.0, 1.0)),),
            size=0.075,
            **common,
        ),
        points(
            "debug-phase-marker",
            ((0.55, 0.20, 0.40),),
            size=0.30,
            **common,
        ),
    )


def _watch_summary(status: DebugStatus) -> str:
    values = []
    for watch in status.watches:
        value = watch.value if watch.available else "unavailable"
        rendered = f"{value:.3f}" if isinstance(value, float) else str(value)
        values.append(f"{watch.name}={rendered}")
    values.append(f"history={status.state_history_size}")
    return "   ".join(values)


def _linear_path(
    start: tuple[float, float],
    end: tuple[float, float],
    frames: int,
) -> list[list[float]]:
    return [
        [start[axis] + (end[axis] - start[axis]) * index / (frames - 1) for axis in range(2)]
        for index in range(frames)
    ]


async def _wait_for_pause(debug: InteractiveDebugSession, *, timeout_s: float) -> None:
    deadline = time.monotonic() + timeout_s
    while time.monotonic() < deadline:
        if debug.status.runtime_state == "paused" and debug.status.breakpoint_hits:
            return
        await asyncio.sleep(0.05)
    raise TimeoutError("conditional breakpoint did not pause the live Run")


def _status_record(action: str, status: DebugStatus) -> dict[str, object]:
    watches = status.watches
    hits = status.breakpoint_hits
    return {
        "action": action,
        "runtime_state": status.runtime_state,
        "generation": status.generation,
        "tick": status.tick,
        "sim_time_s": status.sim_time_s,
        "watches": [
            {
                "name": item.name,
                "path": item.path,
                "available": item.available,
                "value": item.value,
                "error": item.error,
            }
            for item in watches
        ],
        "breakpoint_hits": [
            {
                "name": item.name,
                "watch": item.watch,
                "action": item.action.value,
                "tick": item.tick,
                "value": item.value,
            }
            for item in hits
        ],
    }


def _parse_args() -> argparse.Namespace:
    parser = argparse.ArgumentParser()
    parser.add_argument("--output-dir", type=Path, default=Path("output/acceptance"))
    return parser.parse_args()


if __name__ == "__main__":
    asyncio.run(main(_parse_args().output_dir.resolve()))
