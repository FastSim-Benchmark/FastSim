"""Inspect coherent simulation state and discover control targets."""

from __future__ import annotations

import argparse
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from _shared.http_client import (
    add_client_arguments,
    client_from_args,
    print_json,
    require_succeeded,
    wait_for_operation,
)


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    add_client_arguments(parser)
    args = parser.parse_args()
    client = client_from_args(args)

    started = client.post_json("/api/v1/run/start")
    require_succeeded(wait_for_operation(client, started, timeout_s=args.timeout))
    print_json("Coherent World and Observation state", client.get_json("/api/v1/state"))
    print_json("Control targets", client.get_json("/api/v1/control/targets"))
    print_json(
        "Control state",
        client.get_json(f"/api/v1/control/state?timeout_s={args.timeout:g}"),
    )
    stopped = client.post_json("/api/v1/run/stop")
    require_succeeded(wait_for_operation(client, stopped, timeout_s=args.timeout))


if __name__ == "__main__":
    main()
