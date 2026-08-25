"""Verify a multi-resource component, its dependency DAG, and a Run lock."""

from pathlib import Path
from tempfile import TemporaryDirectory

from fastsim.config import load_project

RUN_FILE = Path(__file__).with_name("run.yaml")
IDENTITY = "object://fastsim/component-demo-resource-bundle"


def main() -> None:
    compiler = load_project(RUN_FILE).compiler()
    compiled = compiler.compile_file(RUN_FILE)
    component = next(item for item in compiled.execution_plan.components if item.identity == IDENTITY)
    resources = {resource.name: resource for resource in component.resources}

    assert set(resources) == {"collision", "material", "visual"}
    assert resources["visual"].dependencies == ("material",)
    assert resources["collision"].dependencies == ()
    assert all(len(resource.sha256) == 64 for resource in resources.values())

    with TemporaryDirectory(prefix="fastsim-component-lock-") as temporary:
        lock_file = compiled.write_lock(Path(temporary) / "run.lock.yaml")
        verification = compiler.verify_lock(lock_file)
        assert verification.valid
        assert verification.checked_resources == 3

    for name, resource in sorted(resources.items()):
        dependency_text = ",".join(resource.dependencies) or "none"
        print(f"{name:9} depends_on={dependency_text:8} sha256={resource.sha256[:12]}...")
    print(f"Lock valid: {verification.valid}")
    print(f"Checked resources: {verification.checked_resources}")


if __name__ == "__main__":
    main()
