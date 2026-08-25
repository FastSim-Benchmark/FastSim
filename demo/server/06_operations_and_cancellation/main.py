"""List, inspect, and cancel remote operations without owning the server process."""

from __future__ import annotations

import argparse
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from _shared.http_client import (
    HttpFailure,
    add_client_arguments,
    client_from_args,
    operation_id,
    print_json,
    start_run,
    stop_run,
    wait_for_operation,
)


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    add_client_arguments(parser)
    args = parser.parse_args()
    client = client_from_args(args)
    start_run(client, args.timeout)

    target = next(
        target for target in client.get_json("/api/v1/control/targets")["targets"] if target["resource_group"] == "arm"
    )
    submitted = client.post_json(
        "/api/v1/control/joint-paths",
        {
            "actor": target["binding_role"],
            "group": "arm",
            "path": [[0.8, -0.8] if index % 2 else [-0.8, 0.8] for index in range(40)],
            "dt": 0.25,
            "preempt": False,
            "timeout_s": args.timeout,
        },
        idempotency_key="server-demo-cancellable-001",
    )
    identifier = operation_id(submitted)
    print_json("Accepted operation", client.get_json(f"/api/v1/operations/{identifier}"))
    try:
        print_json("Cancellation request", client.delete_json(f"/api/v1/operations/{identifier}"))
    except HttpFailure as error:
        if error.response.status != 409:
            raise
        print("The operation reached a terminal state before cancellation arrived.")
    print_json("Terminal operation", wait_for_operation(client, identifier, timeout_s=args.timeout))
    print_json(
        "Recent control operations",
        client.get_json("/api/v1/operations?kind=control.joint_path&offset=0&limit=20"),
    )
    stop_run(client, args.timeout)


if __name__ == "__main__":
    main()
