"""Compile a robot component and inspect its portable control vocabulary."""

from pathlib import Path

from fastsim.config import load_project

RUN_FILE = Path(__file__).with_name("run.yaml")
IDENTITY = "robot://fastsim/component-demo-arm"


def main() -> None:
    plan = load_project(RUN_FILE).compiler().compile_file(RUN_FILE).execution_plan
    component = next(item for item in plan.components if item.identity == IDENTITY)
    entity = plan.entities["robots.arm"]

    assert component.kind == "robot"
    assert tuple(component.semantics["joints"]) == ("joint_1", "joint_2")
    assert tuple(component.semantics["links"]) == ("base_link", "link_1", "link_2")
    assert tuple(component.semantics["frames"]) == ("base_link", "link_2")
    assert tuple(component.semantics["groups"]["arm"]) == ("joint_1", "joint_2")
    assert entity["initial_state"]["joints"] == {"joint_1": 0.20, "joint_2": -0.40}

    print("Entity: robots.arm")
    print(f"Joints: {tuple(component.semantics['joints'])}")
    print(f"Links: {tuple(component.semantics['links'])}")
    print(f"Frames: {tuple(component.semantics['frames'])}")
    print(f"Group 'arm': {tuple(component.semantics['groups']['arm'])}")


if __name__ == "__main__":
    main()
