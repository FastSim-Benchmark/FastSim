"""Compile a non-robot articulation and inspect its joint semantics."""

from pathlib import Path

from fastsim.config import load_project

RUN_FILE = Path(__file__).with_name("run.yaml")
IDENTITY = "articulation://fastsim/component-demo-door"


def main() -> None:
    plan = load_project(RUN_FILE).compiler().compile_file(RUN_FILE).execution_plan
    component = next(item for item in plan.components if item.identity == IDENTITY)
    entity = plan.entities["articulations.cabinet_door"]

    assert component.kind == "articulation"
    assert tuple(component.semantics["joints"]) == ("door_hinge",)
    assert tuple(component.semantics["groups"]["door"]) == ("door_hinge",)
    assert component.semantics["joint_units"]["door_hinge"] == "rad"
    assert entity["initial_state"]["joints"]["door_hinge"] == 0.35

    print("Entity: articulations.cabinet_door")
    print(f"Kind: {component.kind}")
    print(f"Joints: {tuple(component.semantics['joints'])}")
    print(f"Control group 'door': {tuple(component.semantics['groups']['door'])}")
    print(f"Initial door_hinge: {entity['initial_state']['joints']['door_hinge']} rad")


if __name__ == "__main__":
    main()
