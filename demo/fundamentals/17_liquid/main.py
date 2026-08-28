"""Record a pipe stream and a link-bound gravity-triggered kettle pour."""

from __future__ import annotations

import asyncio
import math
import os
import subprocess
from pathlib import Path

import fastsim
from fastsim import (
    FluidAttachment,
    FluidEmitterRequest,
    FluidReservoirSpec,
    FluidTrigger,
)

HERE = Path(__file__).resolve().parent
RUN_FILE = HERE / "run.yaml"
OUTPUT = HERE / "output" / "17-liquid-stream-and-spray-1280x720.mp4"
FPS = 24
VIDEO_SECONDS = 11.0


def _configure_fluid_surface() -> None:
    os.environ["UNIROBOSIM_ISAACLAB_FLUID_RENDER_MODE"] = "isosurface"
    os.environ["UNIROBOSIM_ISAACLAB_FLUID_SURFACE_DISTANCE_SCALE"] = "3.0"
    os.environ["UNIROBOSIM_ISAACLAB_FLUID_SURFACE_SMOOTHING_SCALE"] = "3.5"
    os.environ["UNIROBOSIM_ISAACLAB_FLUID_DAMPING"] = "0.25"
    os.environ["UNIROBOSIM_ISAACLAB_FLUID_COHESION"] = "0.08"
    os.environ["UNIROBOSIM_ISAACLAB_FLUID_ADHESION"] = "0.03"
    os.environ["UNIROBOSIM_ISAACLAB_FLUID_FRICTION"] = "0.5"
    os.environ["UNIROBOSIM_ISAACLAB_FLUID_CFL"] = "0.5"
    os.environ["UNIROBOSIM_ISAACLAB_FLUID_MAX_VELOCITY"] = "2.0"
    os.environ["UNIROBOSIM_ISAACLAB_FLUID_MAX_DEPENETRATION_VELOCITY"] = "0.5"


def _encoder() -> subprocess.Popen[bytes]:
    OUTPUT.parent.mkdir(parents=True, exist_ok=True)
    return subprocess.Popen(
        [
            "ffmpeg",
            "-y",
            "-loglevel",
            "error",
            "-f",
            "rawvideo",
            "-pix_fmt",
            "rgb24",
            "-s",
            "1280x720",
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
            str(OUTPUT),
        ],
        stdin=subprocess.PIPE,
    )


async def main() -> None:
    _configure_fluid_surface()
    encoder = _encoder()
    operation = None
    try:
        async with fastsim.app(RUN_FILE, timeout=300.0) as simulation:
            await simulation.start(timeout=300.0)
            await simulation.pause(timeout=60.0)
            await simulation.create_fluid_reservoir(
                FluidReservoirSpec(
                    reservoir_id="kettle-reservoir",
                    fluid_id="fluids.kettle_water",
                    capacity_ml=150.0,
                    initial_volume_ml=120.0,
                )
            )
            pipe = await simulation.start_fluid_emitter(
                FluidEmitterRequest(
                    emitter_id="pipe-coffee",
                    fluid_id="fluids.pipe_coffee",
                    position_m=(0.0, 0.0, 0.52),
                    direction=(0.0, 0.0, -1.0),
                    speed_m_s=0.35,
                    rate_particles_s=2000.0,
                    particle_count=18_000,
                    duration_s=9.0,
                    spread_radius_m=0.008,
                    spray_half_angle_rad=0.0,
                    seed=20260828,
                )
            )
            kettle = await simulation.start_fluid_emitter(
                FluidEmitterRequest(
                    emitter_id="kettle-spout",
                    fluid_id="fluids.kettle_water",
                    attachment=FluidAttachment(
                        parent="robots.pour_arm",
                        link_name="kettle_link",
                        position_m=(0.405, 0.0, 0.085),
                        direction_local=(1.0, 0.0, 0.0),
                        inherit_velocity=True,
                    ),
                    reservoir_id="kettle-reservoir",
                    flow_rate_ml_s=22.0,
                    speed_m_s=0.90,
                    spread_radius_m=0.005,
                    spray_half_angle_rad=math.radians(40.0),
                    trigger=FluidTrigger.gravity_pour(
                        start_angle_deg=28.0,
                        stop_angle_deg=38.0,
                    ),
                    seed=20260829,
                )
            )
            stream = await simulation.subscribe_camera_rgb(
                "sensors.overview", max_rate_hz=FPS, timeout=60.0
            )
            await simulation.resume(timeout=60.0)
            start_time = None
            frames = 0
            try:
                while True:
                    frame = await stream.receive(timeout=60.0)
                    if start_time is None:
                        start_time = frame.sim_time_s
                    elapsed = frame.sim_time_s - start_time
                    if operation is None and elapsed >= 2.0:
                        # The terminal target is persistent, so six explicit
                        # motion frames are sufficient; holding does not need
                        # dozens of duplicate commands.
                        path = [[value] for value in (0.0, 0.22, 0.48, 0.78, 1.05, 1.25)]
                        operation = await simulation.control.submit_joints(
                            actor="pour_arm",
                            group="pour",
                            path=path,
                            dt=0.1,
                            timeout=15.0,
                        )
                    assert encoder.stdin is not None
                    encoder.stdin.write(frame.data)
                    frames += 1
                    if elapsed >= VIDEO_SECONDS:
                        break
            finally:
                await stream.close()
            if operation is not None:
                result = await operation.result(timeout=20.0)
                await operation.release()
                if result.applied_frames != result.planned_frames:
                    raise RuntimeError("the articulated pour path did not apply every frame")
            pipe_status = await simulation.fluid_emitter_status(pipe.emitter_id)
            kettle_status = await simulation.fluid_emitter_status(kettle.emitter_id)
            reservoir = await simulation.fluid_reservoir_status("kettle-reservoir")
            pipe_particles = await simulation.particle_fluid("fluids.pipe_coffee", timeout=30.0)
            kettle_particles = await simulation.particle_fluid("fluids.kettle_water", timeout=30.0)
            if pipe_status.emitted_particles <= 0 or kettle_status.emitted_particles <= 0:
                raise RuntimeError("both the pipe and articulated kettle must emit visible liquid")
            print(
                f"video={OUTPUT}\nframes={frames}\n"
                f"pipe={pipe_status.emitted_particles}/{pipe_status.reserved_particles}\n"
                f"kettle={kettle_status.emitted_particles}/{kettle_status.reserved_particles}\n"
                f"kettle_state={kettle_status.state.value}\n"
                f"reservoir_remaining_ml={reservoir.remaining_volume_ml:.6f}\n"
                f"pipe_pool_particles={pipe_particles.particle_count}\n"
                f"kettle_pool_particles={kettle_particles.particle_count}"
            )
    finally:
        if encoder.stdin is not None:
            encoder.stdin.close()
        code = encoder.wait(timeout=60.0)
        if code != 0:
            raise RuntimeError(f"ffmpeg exited with code {code}")


if __name__ == "__main__":
    asyncio.run(main())
