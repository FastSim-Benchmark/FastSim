"""Trace one ``use`` reference into an immutable ExecutionPlan."""

from pathlib import Path

from fastsim.config import load_project

RUN_FILE = Path(__file__).with_name("run.yaml")
IDENTITY = "object://fastsim/component-demo-cube"


def main() -> None:
    project = load_project(RUN_FILE)
    compiled = project.compiler().compile_file(RUN_FILE)
    plan = compiled.execution_plan
    component = next(item for item in plan.components if item.identity == IDENTITY)
    resource = next(item for item in component.resources if item.name == "model")

    assert component.requested == f"{IDENTITY}@1.0.0"
    assert component.version == "1.0.0"
    assert len(component.manifest_sha256) == 64
    assert component.variant == "pybullet"
    assert resource.format == "model/vnd.urdf+xml"
    assert len(resource.sha256) == 64
    assert len(plan.digest) == 64

    print(f"use       -> {IDENTITY}")
    print(f"release   -> {component.identity}@{component.version}")
    print(f"manifest  -> sha256:{component.manifest_sha256[:12]}...")
    print(f"variant   -> {component.variant}")
    print(f"resource  -> {resource.name} ({resource.format})")
    print(f"plan      -> sha256:{plan.digest[:12]}...")


if __name__ == "__main__":
    main()
