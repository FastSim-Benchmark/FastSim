"""Compare a Registry stable selection with an exact version selection."""

from pathlib import Path

from fastsim.config import load_project

RUN_FILE = Path(__file__).with_name("run.yaml")


def main() -> None:
    compiled = load_project(RUN_FILE).compiler().compile_file(RUN_FILE)
    plan = compiled.execution_plan
    current = plan.entities["objects.current"]
    legacy = plan.entities["objects.legacy"]

    assert current["component"]["version"] == "2.0.0"
    assert current["semantics"]["revision_label"] == "stable"
    assert legacy["component"]["version"] == "1.0.0"
    assert legacy["semantics"]["revision_label"] == "legacy"

    print(f"Versionless use selected: {current['component']['version']} (Registry stable)")
    print(f"Exact @1.0.0 selected: {legacy['component']['version']}")
    print(f"Resolved releases: {sorted(component.version for component in plan.components)}")


if __name__ == "__main__":
    main()
