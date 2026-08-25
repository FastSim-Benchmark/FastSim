"""Send a simple joint path and a generic multi-resource Track request."""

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
    start_run,
    stop_run,
    wait_for_operation,
)


def joint_space(target: dict) -> dict:
    matches = [space for space in target["command_spaces"] if space["command_space_id"] == "joint.position@1"]
    if len(matches) != 1:
        raise RuntimeError(f"no unique joint.position@1 space for {target['entity_id']}")
    return matches[0]


def track(target: dict, final_value: float) -> dict:
    space = joint_space(target)
    axes = [axis["name"] for axis in space["axes"]]
    units = [axis["units"][0] for axis in space["axes"]]
    semantics = {name: choices[0] for name, choices in space["required_semantics"].items()}
    return {
        "entity_id": target["entity_id"],
        "resource_group": target["resource_group"],
        "controller": space["controller_ids"][0],
        "command_space": space["command_space_id"],
        "interpolation": "linear" if space["supports_linear"] else "zero_order_hold",
        "frames": [
            {"time_from_start_s": 0.0, "axes": axes, "values": [0.0] * len(axes), "units": units},
            {
                "time_from_start_s": 0.6,
                "axes": axes,
                "values": [final_value] * len(axes),
                "units": units,
            },
        ],
        "semantics": semantics,
    }


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    add_client_arguments(parser)
    args = parser.parse_args()
    client = client_from_args(args)
    start_run(client, args.timeout)

    targets = client.get_json("/api/v1/control/targets")["targets"]
    arm = next(target for target in targets if target["resource_group"] == "arm")
    path = {
        "actor": arm["binding_role"],
        "group": arm["resource_group"],
        "path": [[0.0, 0.0], [0.8, -0.5], [-0.6, 0.4], [0.3, -0.2]],
        "dt": 0.35,
        "preempt": False,
        "timeout_s": args.timeout,
    }
    submitted = client.post_json(
        "/api/v1/control/joint-paths",
        path,
        idempotency_key="server-demo-joint-path-001",
    )
    print_json(
        "Joint-path result",
        require_succeeded(wait_for_operation(client, submitted, timeout_s=args.timeout)),
    )

    selected = [target for target in targets if target["resource_group"] in {"arm", "door"}]
    if {target["resource_group"] for target in selected} != {"arm", "door"}:
        raise RuntimeError("this Run must expose both arm and door resource groups")
    submitted = client.post_json(
        "/api/v1/control/tracks",
        {
            "tracks": [track(target, 0.45 if target["resource_group"] == "arm" else 0.65) for target in selected],
            "preempt": False,
            "timeout_s": args.timeout,
        },
        idempotency_key="server-demo-tracks-001",
    )
    print_json(
        "Multi-resource Track result",
        require_succeeded(wait_for_operation(client, submitted, timeout_s=args.timeout)),
    )
    stop_run(client, args.timeout)


if __name__ == "__main__":
    main()
