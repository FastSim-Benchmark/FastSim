"""Compile one component for three backends and inspect selected resources."""

from pathlib import Path

from fastsim.config import load_project

RUN_FILE = Path(__file__).with_name("run.yaml")
IDENTITY = "object://fastsim/component-demo-portable-prop"
EXPECTED = {
    "pybullet": ("model/vnd.urdf+xml", "urdf"),
    "mujoco": ("model/vnd.urdf+xml", "urdf"),
    "isaaclab": ("model/vnd.usd", "usd"),
}


def main() -> None:
    compiler = load_project(RUN_FILE).compiler()
    digests: set[str] = set()

    for backend, (expected_format, expected_asset) in EXPECTED.items():
        compiled = compiler.compile_file(RUN_FILE, backend_override=backend)
        plan = compiled.execution_plan
        component = next(item for item in plan.components if item.identity == IDENTITY)

        assert plan.backend == backend
        assert component.variant == backend
        assert component.resources[0].format == expected_format
        assert component.semantics["selected_asset"] == expected_asset
        digests.add(plan.digest)
        print(
            f"{backend:8} variant={component.variant:8} "
            f"format={component.resources[0].format:20} asset={expected_asset}"
        )

    assert len(digests) == len(EXPECTED)
    print(f"Distinct plan digests: {len(digests)}")


if __name__ == "__main__":
    main()
