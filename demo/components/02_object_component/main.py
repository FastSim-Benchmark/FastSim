"""Compile a rigid-object component and inspect its authored instance."""

from pathlib import Path

from fastsim.config import load_project

RUN_FILE = Path(__file__).with_name("run.yaml")
IDENTITY = "object://fastsim/component-demo-cube"


def main() -> None:
    compiled = load_project(RUN_FILE).compiler().compile_file(RUN_FILE)
    plan = compiled.execution_plan
    component = next(item for item in plan.components if item.identity == IDENTITY)
    entity = plan.entities["objects.workpiece"]

    assert component.kind == "object"
    assert component.variant == "pybullet"
    assert tuple(entity["pose"]["xyz_m"]) == (0.35, -0.10, 0.20)
    assert tuple(entity["scale"]) == (0.25, 0.25, 0.25)
    assert entity["enabled"] is True
    assert entity["component"]["identity"] == IDENTITY

    print("Entity: objects.workpiece")
    print(f"Component: {component.identity}@{component.version}")
    print(f"Pose xyz_m: {tuple(entity['pose']['xyz_m'])}")
    print(f"Scale: {tuple(entity['scale'])}")
    print(f"Resource: {component.resources[0].format}")


if __name__ == "__main__":
    main()
