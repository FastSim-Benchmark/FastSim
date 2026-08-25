"""Drive the asynchronous lifecycle of one remote FastSim Run."""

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


def apply(client, action: str, timeout_s: float, body: object | None = None) -> None:
    submitted = client.post_json(f"/api/v1/run/{action}", body)
    terminal = require_succeeded(wait_for_operation(client, submitted, timeout_s=timeout_s))
    print(f"{action:>7}: {terminal['state']} ({terminal['operation_id']})")


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    add_client_arguments(parser)
    args = parser.parse_args()
    client = client_from_args(args)

    apply(client, "prepare", args.timeout)
    apply(client, "start", args.timeout)
    apply(client, "pause", args.timeout)
    apply(client, "step", args.timeout, {"count": 3})
    apply(client, "resume", args.timeout)
    apply(client, "pause", args.timeout)
    apply(client, "reset", args.timeout)
    apply(client, "stop", args.timeout)
    print_json("Run after stop", client.get_json("/api/v1/run"))


if __name__ == "__main__":
    main()
