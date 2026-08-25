"""Inspect a running FastSim Server without starting or stopping it."""

from __future__ import annotations

import argparse
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from _shared.http_client import add_client_arguments, client_from_args, print_json


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    add_client_arguments(parser)
    args = parser.parse_args()
    client = client_from_args(args)

    live = client.get_json("/health/live")
    ready_response = client.request("GET", "/health/ready", expected=(200, 503))
    ready = ready_response.json()
    expected_cold_readiness = {
        "status": "ready",
        "application_opened": False,
        "accepting_work": True,
    }
    if ready_response.status != 200 or ready != expected_cold_readiness:
        raise RuntimeError(f"case 01 expects a fresh, unopened server; received HTTP {ready_response.status}: {ready}")
    discovery = client.get_json("/api/v1")
    capabilities = client.get_json("/api/v1/capabilities")
    openapi = client.get_json(discovery["openapi"])

    print_json("Liveness", live)
    print_json("Readiness", ready)
    print_json("Discovery", discovery)
    print_json("Capabilities", capabilities)
    print(f"OpenAPI paths: {len(openapi['paths'])}")


if __name__ == "__main__":
    main()
