"""Compile one USD environment component for the Isaac Lab backend."""

from pathlib import Path

from fastsim.config import load_project

RUN_FILE = Path(__file__).with_name("run.yaml")
IDENTITY = "scene://fastsim/component-demo-room"


def main() -> None:
    plan = load_project(RUN_FILE).compiler().compile_file(RUN_FILE).execution_plan
    component = next(item for item in plan.components if item.identity == IDENTITY)
    entity = plan.entities["environment"]
    resource = next(item for item in component.resources if item.name == "model")

    assert plan.backend == "isaaclab"
    assert component.kind == "environment"
    assert component.variant == "isaaclab"
    assert resource.format == "model/vnd.usd"
    assert tuple(entity["scale"]) == (0.1, 0.2, 0.15)
    assert entity["component"]["identity"] == IDENTITY

    print("Entity: environment")
    print(f"Component: {component.identity}@{component.version}")
    print(f"Backend variant: {component.variant}")
    print(f"Scene resource: {resource.format}")
    print(f"Resolved file: {Path(resource.local_path).name}")


if __name__ == "__main__":
    main()
