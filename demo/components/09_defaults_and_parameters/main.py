"""Inspect manifest, backend-variant, and Run-instance configuration layers."""

from pathlib import Path

from fastsim.config import load_project
from fastsim.plan import thaw

RUN_FILE = Path(__file__).with_name("run.yaml")
IDENTITY = "object://fastsim/component-demo-tunable-box"


def main() -> None:
    project = load_project(RUN_FILE)
    selection = project.registry.resolve(IDENTITY, "pybullet")
    compiled = project.compiler().compile_file(RUN_FILE)
    component = next(item for item in compiled.execution_plan.components if item.identity == IDENTITY)
    box = compiled.execution_plan.entities["objects.box"]

    manifest_defaults = thaw(selection.manifest.defaults)
    variant_defaults = thaw(selection.variant).get("defaults", {})
    resolved_defaults = thaw(component.defaults)

    assert manifest_defaults["params"]["density_kg_m3"] == 500.0
    assert variant_defaults["params"]["density_kg_m3"] == 750.0
    assert resolved_defaults["params"]["density_kg_m3"] == 750.0
    assert box["params"]["density_kg_m3"] == 900.0
    assert box["params"]["label"] == "default-box"
    assert list(box["scale"]) == [0.3, 0.2, 0.1]

    print(f"Manifest default density: {manifest_defaults['params']['density_kg_m3']}")
    print(f"PyBullet variant density: {resolved_defaults['params']['density_kg_m3']}")
    print(f"Run instance density: {box['params']['density_kg_m3']}")
    print(f"Inherited label: {box['params']['label']}")


if __name__ == "__main__":
    main()
