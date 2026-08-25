"""Read Run, Scenario, and plugin information from another process."""

from __future__ import annotations

import argparse
import sys
import urllib.parse
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from _shared.http_client import HttpFailure, add_client_arguments, client_from_args, print_json


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    add_client_arguments(parser)
    parser.add_argument(
        "--plugin-instance",
        default=None,
        help="optional exact plugin instance to inspect; otherwise use the first configured instance",
    )
    args = parser.parse_args()
    client = client_from_args(args)

    paths = (
        "/api/v1/run",
        "/api/v1/run/snapshot",
        "/api/v1/scenario",
        "/api/v1/scenario/source",
        "/api/v1/scenario/scene",
        "/api/v1/scenario/behavior",
        "/api/v1/scenario/evaluation",
    )
    for path in paths:
        print_json(path, client.get_json(path))

    host_document = client.get_json("/api/v1/plugins/status")
    print_json("Plugin host and all instances", host_document)
    host_status = host_document.get("status")
    instances = host_status.get("instances", []) if isinstance(host_status, dict) else []
    selected = args.plugin_instance
    if selected is None and instances:
        first = instances[0]
        selected = first.get("instance") if isinstance(first, dict) else None
    if selected is None:
        print("This demo configures no plugin instance, so there is no exact instance status to read.")
    else:
        encoded = urllib.parse.quote(selected, safe="")
        try:
            exact = client.get_json(f"/api/v1/plugins/{encoded}/status")
        except HttpFailure as error:
            detail = error.response.json()
            code = detail.get("error", {}).get("code")
            if error.response.status != 404 or code not in {
                "plugin_host_unavailable",
                "plugin_not_found",
            }:
                raise
            print(f"Plugin instance {selected!r} is unavailable: {code}")
        else:
            print_json(f"Exact plugin instance: {selected}", exact)

    print_json(
        "First plugin-event page",
        client.get_json("/api/v1/plugins/events?after_sequence=0&limit=20"),
    )


if __name__ == "__main__":
    main()
