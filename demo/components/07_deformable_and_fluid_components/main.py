"""Compile deformable and fluid component instances without starting a backend."""

from pathlib import Path

from fastsim.config import load_project

RUN_FILE = Path(__file__).with_name("run.yaml")


def main() -> None:
    compiled = load_project(RUN_FILE).compiler().compile_file(RUN_FILE)
    plan = compiled.execution_plan
    cloth = plan.entities["deformables.cloth"]
    water = plan.entities["fluids.water"]

    assert cloth["component"]["identity"] == "deformable://fastsim/component-demo-cloth"
    assert cloth["params"]["source"]["type"] == "surface_grid"
    assert "soft_body" in cloth["capabilities"]
    assert water["component"]["identity"] == "fluid://fastsim/component-demo-water"
    assert water["params"]["source"]["type"] == "box_grid"
    assert "fluid" in water["capabilities"]

    print(f"Backend selection: {plan.backend}")
    print(f"Cloth source: {cloth['params']['source']['type']}")
    print(f"Fluid source: {water['params']['source']['type']}")
    print(f"Plan digest: {plan.digest}")


if __name__ == "__main__":
    main()
