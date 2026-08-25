"""Read filtered planning state and download one scoped geometry resource."""

from __future__ import annotations

import argparse
import sys
import urllib.parse
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from _shared.http_client import (
    add_client_arguments,
    client_from_args,
    print_json,
    query_path,
)


def frame_id(value: object) -> str:
    if isinstance(value, str):
        return value
    if isinstance(value, dict) and isinstance(value.get("frame_id"), str):
        return value["frame_id"]
    raise RuntimeError(f"unexpected frame descriptor: {value}")


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    add_client_arguments(parser)
    parser.add_argument(
        "--output",
        type=Path,
        default=Path(__file__).with_name("output") / "geometry.bin",
        help="destination for the first resource-backed collision geometry",
    )
    args = parser.parse_args()
    client = client_from_args(args)

    scene_catalog = client.get_json(query_path("/api/v1/scene/catalog", [("offset", 0), ("limit", 25)]))
    print_json("First scene-catalog page", scene_catalog)
    state_path = query_path("/api/v1/scene/state", [("entity_id", "objects.wedge")])
    print_json("Filtered scene state", client.get_json(state_path))

    frame_catalog = client.get_json(query_path("/api/v1/frames/catalog", [("offset", 0), ("limit", 25)]))
    print_json("First frame-catalog page", frame_catalog)
    frame_ids = [frame_id(value) for value in frame_catalog["frames"]]
    source = next(value for value in frame_ids if value != "world")
    transform_path = query_path(
        "/api/v1/frames/transform",
        [("source", source), ("target", "world")],
    )
    print_json("Frame transform", client.get_json(transform_path))

    print_json("Geometry capabilities", client.get_json("/api/v1/geometry/capabilities"))
    catalog_path = query_path(
        "/api/v1/geometry/catalog",
        [
            ("entity_id", "objects.wedge"),
            ("purpose", "collision"),
            ("offset", 0),
            ("limit", 25),
        ],
    )
    geometry = client.get_json(catalog_path)
    print_json("Filtered geometry catalog", geometry)
    print_json(
        "Filtered geometry transforms",
        client.get_json(
            query_path(
                "/api/v1/geometry/transforms",
                [("entity_id", "objects.wedge"), ("purpose", "collision")],
            )
        ),
    )

    resource = next((entry for entry in geometry["entries"] if entry.get("resource_id")), None)
    if resource is None:
        raise RuntimeError("the wedge exposes no resource-backed collision geometry")
    identifier = urllib.parse.quote(resource["geometry_id"], safe="/")
    response = client.get_bytes(
        f"/api/v1/geometry/resources/{identifier}",
        headers={"Range": "bytes=-65536"},
        expected=(206,),
    )
    if response.headers.get("accept-ranges") != "bytes" or "content-range" not in response.headers:
        raise RuntimeError("the server did not return standard byte-range metadata")
    args.output.parent.mkdir(parents=True, exist_ok=True)
    args.output.write_bytes(response.body)
    print(
        f"Saved {len(response.body)} ranged immutable geometry bytes "
        f"({response.headers['content-range']}) to {args.output}"
    )


if __name__ == "__main__":
    main()
