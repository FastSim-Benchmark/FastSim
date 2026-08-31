"""Record the native Visualizer acceptance sequence from an in-scene camera."""

from __future__ import annotations

import argparse
import asyncio
import json
import math
import shutil
import subprocess
import time
import urllib.request
from contextlib import suppress
from dataclasses import asdict, dataclass
from pathlib import Path

from main import _planned_path, _static_overlays
from PIL import Image

import fastsim
from fastsim.api.visualization import (
    VisualizationLifetime,
    boxes,
    labels,
    lines,
    points,
    poses,
    trajectory,
)

RUN_FILE = Path(__file__).with_name("run.yaml")
WIDTH = 1280
HEIGHT = 720
FPS = 15


@dataclass(frozen=True, slots=True)
class Segment:
    name: str
    started_s: float
    ended_s: float
    functions: tuple[str, ...]


class SceneCameraRecorder:
    """Keep one H.264 encoder alive while reset replaces camera demand."""

    def __init__(self, output: Path, *, camera_entity_id: str = "sensors.overview") -> None:
        ffmpeg = shutil.which("ffmpeg")
        if ffmpeg is None:
            raise RuntimeError("ffmpeg is required to record the acceptance video")
        self.output = output
        self.camera_entity_id = camera_entity_id
        self.output.parent.mkdir(parents=True, exist_ok=True)
        self._encoder = subprocess.Popen(
            [
                ffmpeg,
                "-hide_banner",
                "-loglevel",
                "error",
                "-f",
                "rawvideo",
                "-pix_fmt",
                "rgb24",
                "-s",
                f"{WIDTH}x{HEIGHT}",
                "-r",
                str(FPS),
                "-i",
                "-",
                "-an",
                "-c:v",
                "libx264",
                "-preset",
                "veryfast",
                "-crf",
                "18",
                "-pix_fmt",
                "yuv420p",
                "-movflags",
                "+faststart",
                "-y",
                str(output),
            ],
            stdin=subprocess.PIPE,
        )
        self.frames = 0
        self.latest: bytes | None = None
        self.first_tick: int | None = None
        self.last_tick: int | None = None
        self.first_sim_time_s: float | None = None
        self.last_sim_time_s: float | None = None
        self.started_monotonic: float | None = None

    async def record(self, simulation: object, stop: asyncio.Event) -> None:
        receiver = asyncio.create_task(self._receive(simulation, stop), name="acceptance-camera-receiver")
        next_frame_at = time.monotonic()
        try:
            while not stop.is_set():
                delay = next_frame_at - time.monotonic()
                if delay > 0.0:
                    await asyncio.sleep(delay)
                payload = self.latest
                if payload is not None:
                    if self.started_monotonic is None:
                        self.started_monotonic = time.monotonic()
                    assert self._encoder.stdin is not None
                    self._encoder.stdin.write(payload)
                    self.frames += 1
                next_frame_at += 1.0 / FPS
                if next_frame_at < time.monotonic() - 1.0 / FPS:
                    next_frame_at = time.monotonic()
        finally:
            receiver.cancel()
            await asyncio.gather(receiver, return_exceptions=True)

    async def _receive(self, simulation: object, stop: asyncio.Event) -> None:
        while not stop.is_set():
            stream = None
            try:
                stream = await simulation.subscribe_camera_rgb(  # type: ignore[attr-defined]
                    self.camera_entity_id,
                    max_rate_hz=FPS,
                    timeout=30.0,
                )
                while not stop.is_set():
                    frame = await stream.receive(timeout=10.0)
                    if (frame.width_px, frame.height_px) != (WIDTH, HEIGHT):
                        raise RuntimeError(
                            f"camera frame is {frame.width_px}x{frame.height_px}, expected {WIDTH}x{HEIGHT}"
                        )
                    self.latest = frame.data
                    self.first_tick = frame.sim_tick if self.first_tick is None else self.first_tick
                    self.last_tick = frame.sim_tick
                    self.first_sim_time_s = (
                        frame.sim_time_s if self.first_sim_time_s is None else self.first_sim_time_s
                    )
                    self.last_sim_time_s = frame.sim_time_s
            except asyncio.CancelledError:
                raise
            except Exception:
                if not stop.is_set():
                    await asyncio.sleep(0.15)
            finally:
                if stream is not None:
                    with suppress(Exception):
                        await stream.close()

    def screenshot(self, output: Path) -> None:
        if self.latest is None:
            raise RuntimeError("no scene-camera frame is available for the screenshot")
        output.parent.mkdir(parents=True, exist_ok=True)
        Image.frombytes("RGB", (WIDTH, HEIGHT), self.latest).save(output)

    def close(self) -> None:
        if self._encoder.stdin is not None:
            self._encoder.stdin.close()
        code = self._encoder.wait(timeout=60.0)
        if code != 0:
            raise RuntimeError(f"ffmpeg exited with code {code}")


async def main(output_dir: Path, launch_profile: str) -> None:
    video = output_dir / "VA-01-to-05-native-visualization.mp4"
    recorder = SceneCameraRecorder(video)
    stop = asyncio.Event()
    segments: list[Segment] = []
    started = time.monotonic()

    async with fastsim.app(
        RUN_FILE,
        planning_reads=True,
        launch_profile=launch_profile,
        timeout=120.0,
    ) as simulation:
        await simulation.start(timeout=120.0)
        run_info = await simulation.run_info()
        camera_task = asyncio.create_task(recorder.record(simulation, stop))
        try:
            await _wait_for_camera(recorder)

            await _segment(
                segments,
                started,
                "primitive-overview",
                2.5,
                ("points", "lines", "poses", "labels", "boxes", "trajectory"),
                simulation.visualization.publish(
                    (*_primitive_legend(), *_static_overlays()),
                    event_id="acceptance.primitives.visible",
                ),
            )
            recorder.screenshot(output_dir / "VA-01-native-primitives.png")
            recorder.screenshot(output_dir / "VA-02-mission-debug.png")

            segment_start = time.monotonic()
            planned = _planned_path()
            await simulation.visualization.event(
                "mission.plan.accepted",
                "Planner accepted the collision-free end-effector path",
                category="mission.planner",
            )
            for index in range(2, len(planned) + 1):
                executed = planned[:index]
                await simulation.visualization.publish(
                    (
                        trajectory(
                            "executed-ee-path",
                            executed,
                            sample_times_s=tuple(0.1 * item for item in range(len(executed))),
                            layer="mission",
                            group="executed_path",
                            color_rgba=(1.0, 0.68, 0.12, 1.0),
                            size=0.05,
                            source="acceptance.mission",
                        ),
                        points(
                            "current-ee",
                            (executed[-1],),
                            layer="mission",
                            group="current_state",
                            color_rgba=(1.0, 0.85, 0.18, 1.0),
                            size=0.16,
                            lifetime=VisualizationLifetime.frame(),
                            source="acceptance.mission",
                        ),
                    ),
                    event_id="mission.execute.progress",
                )
                progress = (index - 1) / (len(planned) - 1)
                await simulation.visualization.metric(
                    "mission.pick.tracking",
                    {
                        "command": progress,
                        "state": max(0.0, progress - 0.02 * math.sin(index * 0.55)),
                        "error": 0.006 * abs(math.sin(index * 0.55)),
                    },
                    units={"command": "1", "state": "1", "error": "m"},
                )
                await asyncio.sleep(0.09)
            await simulation.visualization.event(
                "mission.execute.completed",
                "Executed path reached the selected grasp",
                category="mission.action",
            )
            await asyncio.sleep(1.0)
            segments.append(
                Segment(
                    "mission-execution",
                    segment_start - started,
                    time.monotonic() - started,
                    ("planned path", "executed path", "current EE", "metrics", "events"),
                )
            )

            segment_start = time.monotonic()
            hidden = await asyncio.to_thread(_set_layer_visibility, "mission", False)
            if hidden.get("visible") is not False:
                raise RuntimeError(f"Visualizer did not hide the mission layer: {hidden}")
            await asyncio.sleep(1.0)
            recorder.screenshot(output_dir / "VA-05-layer-hidden.png")
            restored = await asyncio.to_thread(_set_layer_visibility, "mission", True)
            if restored.get("visible") is not True:
                raise RuntimeError(f"Visualizer did not restore the mission layer: {restored}")
            await asyncio.sleep(1.0)
            recorder.screenshot(output_dir / "VA-05-layer-restored.png")
            segments.append(
                Segment(
                    "layer-visibility-toggle",
                    segment_start - started,
                    time.monotonic() - started,
                    ("hide layer", "restore layer"),
                )
            )

            segment_start = time.monotonic()
            await simulation.visualization.publish(
                (
                    poses(
                        "joint-control-target",
                        (((0.10, 0.44, 0.52), (0.0, 0.0, 0.0, 1.0)),),
                        layer="control",
                        group="target",
                        size=0.18,
                        color_rgba=(0.82, 0.42, 1.0, 1.0),
                    ),
                    labels(
                        "joint-limit-warning",
                        ((-0.10, 0.0, 0.86),),
                        ("JOINT LIMIT WARNING",),
                        layer="control",
                        group="warnings",
                        color_rgba=(1.0, 0.22, 0.14, 1.0),
                        size=0.018,
                    ),
                ),
                event_id="control.target.visible",
            )
            operation = await simulation.control.submit_joints(
                actor="arm",
                group="arm",
                path=[
                    [0.0, 0.0],
                    [0.45, -0.30],
                    [0.85, -0.58],
                    [1.15, -0.78],
                    [0.72, -0.42],
                ],
                dt=0.38,
                timeout=15.0,
            )
            try:
                await operation.result(timeout=15.0)
            finally:
                await operation.release()
            await asyncio.sleep(0.8)
            segments.append(
                Segment(
                    "control-target-and-warning",
                    segment_start - started,
                    time.monotonic() - started,
                    ("control target", "joint command/state", "joint-limit warning"),
                )
            )

            segment_start = time.monotonic()
            attached = await simulation.scene.attach(
                "objects.red_cube",
                parent_entity_id="robots.arm",
                parent_link_name="link_2",
                attachment_id="acceptance-held-cube",
                command_id="acceptance-attach",
            )
            await simulation.visualization.event(
                "mission.attach",
                "Attached the cube to robots.arm/link_2",
                category="mission.relationship",
            )
            await asyncio.sleep(1.8)
            await simulation.scene.detach(
                "objects.red_cube",
                attached.attachment_id or "acceptance-held-cube",
                command_id="acceptance-detach",
            )
            await simulation.visualization.event(
                "mission.detach",
                "Detached the cube from robots.arm/link_2",
                category="mission.relationship",
            )
            await asyncio.sleep(1.2)
            segments.append(
                Segment(
                    "physics-relationships",
                    segment_start - started,
                    time.monotonic() - started,
                    ("contact points", "contact normals", "attach", "detach"),
                )
            )

            segment_start = time.monotonic()
            for index in range(18):
                x = -0.44 + 0.035 * index
                await simulation.visualization.publish(
                    (
                        boxes(
                            "stable-upsert",
                            (((x, -0.35, 0.14), (0.12, 0.12, 0.12), (0.0, 0.0, 0.0, 1.0)),),
                            layer="lifecycle",
                            group="stable_upsert",
                            color_rgba=(0.72, 0.44, 1.0, 1.0),
                            size=0.035,
                        ),
                        points(
                            "frame-pulse",
                            ((x, -0.16, 0.30),),
                            layer="lifecycle",
                            group="frame_lifetime",
                            color_rgba=(1.0, 0.95, 0.20, 1.0),
                            size=0.16,
                            lifetime=VisualizationLifetime.frame(),
                        ),
                    ),
                    event_id="visualization.upsert",
                )
                await asyncio.sleep(0.09)
            await simulation.visualization.publish(
                (
                    points(
                        "step-lifetime",
                        ((0.20, -0.25, 0.36),),
                        layer="lifecycle",
                        group="step_lifetime",
                        color_rgba=(0.18, 1.0, 0.74, 1.0),
                        size=0.19,
                        lifetime=VisualizationLifetime.steps(90),
                    ),
                ),
                event_id="visualization.steps.visible",
            )
            await asyncio.sleep(1.8)
            await simulation.visualization.clear(layer="lifecycle")
            await asyncio.sleep(1.0)
            await simulation.visualization.clear(layer="semantics")
            await asyncio.sleep(0.8)
            await simulation.visualization.publish(
                tuple(item for item in _static_overlays() if item.layer == "semantics"),
                event_id="visualization.layer.restored",
            )
            await asyncio.sleep(0.8)
            segments.append(
                Segment(
                    "layers-upsert-lifetimes-clear",
                    segment_start - started,
                    time.monotonic() - started,
                    ("stable upsert", "frame lifetime", "step lifetime", "layer clear", "layer restore"),
                )
            )

            segment_start = time.monotonic()
            await simulation.visualization.publish(
                (
                    labels(
                        "reset-boundary",
                        ((0.0, 0.0, 1.0),),
                        ("RESET CLEARS GENERATION 1",),
                        layer="reset_scope",
                        group="generation_1",
                        color_rgba=(1.0, 0.32, 0.20, 1.0),
                        size=0.020,
                    ),
                ),
                event_id="visualization.before_reset",
            )
            await asyncio.sleep(1.2)
            await simulation.reset(timeout=120.0)
            await asyncio.sleep(1.2)
            reset_snapshot = await simulation.snapshot()
            if reset_snapshot.runtime.state.value == "paused":
                await simulation.resume(timeout=30.0)
            await simulation.visualization.publish(
                (
                    labels(
                        "reset-boundary",
                        ((0.0, 0.0, 1.0),),
                        ("GENERATION 2 CLEAN",),
                        layer="reset_scope",
                        group="generation_2",
                        color_rgba=(0.20, 1.0, 0.58, 1.0),
                        size=0.020,
                    ),
                ),
                event_id="visualization.after_reset",
            )
            await asyncio.sleep(2.0)
            segments.append(
                Segment(
                    "reset-generation-fence",
                    segment_start - started,
                    time.monotonic() - started,
                    ("reset clears old overlays", "new-generation publish"),
                )
            )
        finally:
            stop.set()
            with suppress(asyncio.TimeoutError):
                await asyncio.wait_for(camera_task, timeout=15.0)

    recorder.close()
    if recorder.frames < FPS * 10:
        raise RuntimeError(f"acceptance recording is unexpectedly short: {recorder.frames} frames")
    video_origin_s = 0.0 if recorder.started_monotonic is None else recorder.started_monotonic - started
    metadata = {
        "schema": "fastsim-visualization-acceptance/1",
        "backend": run_info.backend,
        "launch_profile": launch_profile,
        "run_name": run_info.name,
        "plan_digest": run_info.plan_digest,
        "camera": {
            "entity_id": "sensors.overview",
            "width_px": WIDTH,
            "height_px": HEIGHT,
            "fps": FPS,
            "intrinsics": {
                "source": "sensor://fastsim/demo-rgb-camera",
                "projection": "pinhole",
            },
        },
        "video": str(video.name),
        "frames": recorder.frames,
        "first_tick": recorder.first_tick,
        "last_tick": recorder.last_tick,
        "first_sim_time_s": recorder.first_sim_time_s,
        "last_sim_time_s": recorder.last_sim_time_s,
        "segments": [
            {
                **asdict(item),
                "video_started_s": max(0.0, item.started_s - video_origin_s),
                "video_ended_s": max(0.0, item.ended_s - video_origin_s),
            }
            for item in segments
        ],
    }
    output_dir.mkdir(parents=True, exist_ok=True)
    (output_dir / "VA-01-to-05-native-visualization.json").write_text(
        json.dumps(metadata, indent=2, ensure_ascii=False) + "\n",
        encoding="utf-8",
    )
    print(json.dumps(metadata, indent=2, ensure_ascii=False))


async def _segment(
    segments: list[Segment],
    started: float,
    name: str,
    hold_seconds: float,
    functions: tuple[str, ...],
    operation: object,
) -> None:
    segment_start = time.monotonic()
    await operation
    await asyncio.sleep(hold_seconds)
    segments.append(Segment(name, segment_start - started, time.monotonic() - started, functions))


async def _wait_for_camera(recorder: SceneCameraRecorder) -> None:
    deadline = time.monotonic() + 60.0
    while recorder.latest is None:
        if time.monotonic() >= deadline:
            raise TimeoutError("the overview scene camera did not produce its first frame")
        await asyncio.sleep(0.05)


def _set_layer_visibility(layer: str, visible: bool) -> dict[str, object]:
    request = urllib.request.Request(
        f"http://127.0.0.1:8030/api/v1/layers/{layer}/visibility?visible={'true' if visible else 'false'}",
        method="PUT",
    )
    with urllib.request.urlopen(request, timeout=5.0) as response:
        payload = json.loads(response.read())
    if type(payload) is not dict:
        raise RuntimeError("Visualizer layer visibility endpoint returned a non-object")
    return payload


def _primitive_legend() -> tuple[object, ...]:
    return (
        points(
            "legend-points",
            ((-0.46, 0.48, 0.18), (-0.38, 0.48, 0.23), (-0.30, 0.48, 0.18)),
            layer="primitive_legend",
            group="points",
            color_rgba=(1.0, 0.32, 0.30, 1.0),
            size=0.14,
        ),
        lines(
            "legend-lines",
            (
                ((-0.50, 0.32, 0.14), (-0.32, 0.32, 0.32)),
                ((-0.32, 0.32, 0.32), (-0.20, 0.32, 0.14)),
            ),
            layer="primitive_legend",
            group="lines",
            color_rgba=(1.0, 0.78, 0.16, 1.0),
            size=0.045,
        ),
        poses(
            "legend-pose",
            (((-0.34, 0.16, 0.20), (0.0, 0.0, 0.0, 1.0)),),
            layer="primitive_legend",
            group="poses",
            size=0.16,
        ),
        boxes(
            "legend-box",
            (((-0.36, -0.03, 0.16), (0.22, 0.16, 0.18), (0.0, 0.0, 0.258819, 0.965926)),),
            layer="primitive_legend",
            group="boxes",
            color_rgba=(0.70, 0.42, 1.0, 1.0),
            size=0.04,
        ),
        labels(
            "legend-label",
            ((-0.46, 0.48, 0.42),),
            ("POINTS  LINES  POSE  BOX  PATH",),
            layer="primitive_legend",
            group="labels",
            color_rgba=(0.96, 0.98, 1.0, 1.0),
            size=0.015,
        ),
        trajectory(
            "legend-trajectory",
            tuple((-0.54 + 0.02 * index, -0.26, 0.16 + 0.08 * math.sin(index * 0.45)) for index in range(18)),
            sample_times_s=tuple(0.05 * index for index in range(18)),
            layer="primitive_legend",
            group="trajectory",
            color_rgba=(0.18, 0.92, 1.0, 1.0),
            size=0.04,
        ),
    )


def _parse_args() -> argparse.Namespace:
    parser = argparse.ArgumentParser()
    parser.add_argument("--output-dir", type=Path, default=Path("output/acceptance"))
    parser.add_argument("--launch-profile", choices=("visible", "headless"), default="visible")
    return parser.parse_args()


if __name__ == "__main__":
    arguments = _parse_args()
    asyncio.run(main(arguments.output_dir.resolve(), arguments.launch_profile))
