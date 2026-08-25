"""Compile one FastSim Run without starting a simulator."""

from pathlib import Path

from fastsim.config import load_project

RUN_FILE = Path(__file__).with_name("run.yaml")


def main() -> None:
    project = load_project(RUN_FILE)
    compiled = project.compiler().compile_file(RUN_FILE)
    plan = compiled.execution_plan

    print(f"Run name: {plan.name}")
    print(f"Backend: {plan.backend}")
    print(f"Plan digest: {plan.digest}")
    print(f"Resolved components: {len(plan.components)}")


if __name__ == "__main__":
    main()
