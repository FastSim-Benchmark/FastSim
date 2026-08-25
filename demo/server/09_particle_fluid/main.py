"""Decode remote particle positions and velocities using only Python's standard library."""

from __future__ import annotations

import argparse
import struct
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from _shared.http_client import (
    add_client_arguments,
    client_from_args,
    require_succeeded,
    start_run,
    stop_run,
    wait_for_operation,
)


def centroid(payload: bytes, particle_count: int) -> tuple[float, float, float]:
    position_bytes = particle_count * 3 * 8
    expected_bytes = position_bytes * 2
    if len(payload) != expected_bytes:
        raise RuntimeError(f"expected {expected_bytes} particle bytes, received {len(payload)}")
    sums = [0.0, 0.0, 0.0]
    for point in struct.iter_unpack("<ddd", payload[:position_bytes]):
        for axis, value in enumerate(point):
            sums[axis] += value
    return tuple(value / particle_count for value in sums)


def read_fluid(
    client,
    timeout_s: float,
    expected_run_id: str,
) -> tuple[int, int, float, tuple[float, float, float]]:
    response = client.get_bytes(
        f"/api/v1/fluids/fluids.water/particles?timeout_s={timeout_s:g}",
        expected=(200,),
    )
    if response.headers["x-fastsim-layout"] != "positions_xyz_then_velocities_xyz":
        raise RuntimeError("the server returned an unknown particle layout")
    identity = (
        response.headers.get("x-fastsim-run-id"),
        response.headers.get("x-fastsim-entity-id"),
    )
    if identity != (expected_run_id, "fluids.water"):
        raise RuntimeError(f"particle-fluid identity mismatch: {identity}")
    count = int(response.headers["x-fastsim-particle-count"])
    tick = int(response.headers["x-fastsim-tick"])
    sim_time_s = float(response.headers["x-fastsim-sim-time-s"])
    return count, tick, sim_time_s, centroid(response.body, count)


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    add_client_arguments(parser)
    args = parser.parse_args()
    client = client_from_args(args)
    start_run(client, args.timeout)
    expected_run_id = client.get_json("/api/v1/run").get("run_id")
    if not isinstance(expected_run_id, str):
        raise RuntimeError("the Run did not publish a stable run_id")
    paused = client.post_json("/api/v1/run/pause")
    require_succeeded(wait_for_operation(client, paused, timeout_s=args.timeout))

    before = read_fluid(client, args.timeout, expected_run_id)
    stepped = client.post_json("/api/v1/run/step", {"count": 60})
    require_succeeded(wait_for_operation(client, stepped, timeout_s=args.timeout))
    after = read_fluid(client, args.timeout, expected_run_id)
    if before[0] != after[0] or after[1] <= before[1]:
        raise RuntimeError(f"unexpected particle continuity: before={before}, after={after}")
    print(f"Particle count: {before[0]}")
    print(f"Simulation tick: {before[1]} -> {after[1]}")
    print(f"Simulation time (s): {before[2]} -> {after[2]}")
    print(f"Run/entity identity: {expected_run_id}/fluids.water")
    print(f"Centroid before (m): {before[3]}")
    print(f"Centroid after  (m): {after[3]}")
    stop_run(client, args.timeout)


if __name__ == "__main__":
    main()
