"""Download raw RGB24 and PNG from a 1280x720 camera inside the scene."""

from __future__ import annotations

import argparse
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from _shared.http_client import (
    add_client_arguments,
    client_from_args,
    start_run,
    stop_run,
)

EXPECTED_SIZE = (1280, 720)


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    add_client_arguments(parser)
    parser.add_argument(
        "--output-dir",
        type=Path,
        default=Path(__file__).with_name("output"),
        help="directory for overview.rgb24 and overview.png",
    )
    args = parser.parse_args()
    client = client_from_args(args)
    start_run(client, args.timeout)
    expected_run_id = client.get_json("/api/v1/run").get("run_id")
    if not isinstance(expected_run_id, str):
        raise RuntimeError("the Run did not publish a stable run_id")

    query = f"?timeout_s={args.timeout:g}"
    raw = client.get_bytes(f"/api/v1/cameras/sensors.overview/rgb{query}", expected=(200,))
    size = (int(raw.headers["x-fastsim-width"]), int(raw.headers["x-fastsim-height"]))
    if size != EXPECTED_SIZE or len(raw.body) != size[0] * size[1] * 3:
        raise RuntimeError(f"expected packed 1280x720 RGB24, received {size} and {len(raw.body)} bytes")
    png = client.get_bytes(f"/api/v1/cameras/sensors.overview/png{query}", expected=(200,))
    if not png.body.startswith(b"\x89PNG\r\n\x1a\n"):
        raise RuntimeError("the PNG endpoint did not return a PNG signature")
    for label, response in (("RGB24", raw), ("PNG", png)):
        identity = (
            response.headers.get("x-fastsim-run-id"),
            response.headers.get("x-fastsim-entity-id"),
        )
        if identity != (expected_run_id, "sensors.overview"):
            raise RuntimeError(f"{label} identity mismatch: {identity}")
        if "x-fastsim-sim-time-s" not in response.headers:
            raise RuntimeError(f"{label} response has no simulation timestamp")

    args.output_dir.mkdir(parents=True, exist_ok=True)
    raw_path = args.output_dir / "overview-1280x720.rgb24"
    png_path = args.output_dir / "overview-1280x720.png"
    raw_path.write_bytes(raw.body)
    png_path.write_bytes(png.body)
    print(f"Saved {size[0]}x{size[1]} scene-camera RGB24 to {raw_path}")
    print(f"Saved browser-ready scene-camera PNG to {png_path}")
    print(f"Run/entity identity: {expected_run_id}/sensors.overview")
    print(f"Frame generation/tick: {raw.headers['x-fastsim-generation']}/{raw.headers['x-fastsim-tick']}")
    stop_run(client, args.timeout)


if __name__ == "__main__":
    main()
