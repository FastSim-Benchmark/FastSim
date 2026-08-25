"""Compile a Run whose complete Scenario comes from one component."""

from pathlib import Path

from fastsim.config import load_project

RUN_FILE = Path(__file__).with_name("run.yaml")


def main() -> None:
    compiled = load_project(RUN_FILE).compiler().compile_file(RUN_FILE)
    plan = compiled.execution_plan
    scenario = plan.scenario
    cube = plan.entities["objects.cube"]

    assert scenario.source["kind"] == "component"
    assert scenario.source["identity"] == "scenario://fastsim/component-demo-tabletop"
    assert cube["component"]["identity"] == "object://fastsim/component-demo-cube"
    assert scenario.behavior is not None
    assert scenario.evaluation is not None
    assert scenario.behavior["description"] == "Move the cube to a requested target."
    assert list(scenario.evaluation["target_xyz_m"]) == [0.65, 0.0, 0.5]

    print(f"Scenario component: {scenario.source['identity']}@{scenario.source['version']}")
    print(f"Nested scene entity: {cube['id']}")
    print(f"Behavior: {scenario.behavior['description']}")
    print(f"Scenario digest: {scenario.digest}")


if __name__ == "__main__":
    main()
