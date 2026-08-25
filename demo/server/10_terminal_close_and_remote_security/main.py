"""Terminally close one remote Run while leaving its HTTP operation history readable."""

from __future__ import annotations

import argparse
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from _shared.http_client import (
    add_client_arguments,
    client_from_args,
    operation_id,
    print_json,
    require_succeeded,
    start_run,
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
    control = client.post_json(
        "/api/v1/control/joint-paths",
        {
            "actor": target["binding_role"],
            "group": "arm",
            "path": [[0.7, -0.7] if index % 2 else [-0.7, 0.7] for index in range(40)],
            "dt": 0.25,
            "preempt": False,
            "timeout_s": args.timeout,
        },
        idempotency_key="server-demo-close-control-001",
    )
    close = client.post_json(
        "/api/v1/run/close",
        idempotency_key="server-demo-terminal-close-001",
    )
    close_terminal = require_succeeded(wait_for_operation(client, close, timeout_s=args.timeout))
    print_json("Close operation", close_terminal)
    print_json(
        "Control operation after close",
        wait_for_operation(client, operation_id(control), timeout_s=args.timeout),
    )
    print_json("Run after close", client.get_json("/api/v1/run"))
    print_json(
        "Readiness after close",
        client.request("GET", "/health/ready", expected=(503,)).json(),
    )

    repeated = client.post_json(
        "/api/v1/run/close",
        idempotency_key="server-demo-terminal-close-001",
    )
    if operation_id(repeated) != operation_id(close):
        raise RuntimeError("idempotent close replay returned a different operation")
    print("The same close key replayed the original operation. Stop the server with Ctrl+C when finished.")


if __name__ == "__main__":
    main()
