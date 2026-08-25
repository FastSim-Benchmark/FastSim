"""Compile one Run for three backends without starting a simulator."""

from pathlib import Path

from fastsim.config import load_project

RUN_FILE = Path(__file__).with_name("run.yaml")
BACKENDS = ("pybullet", "mujoco", "isaaclab")


def main() -> None:
    project = load_project(RUN_FILE)
    compiler = project.compiler()

    for backend in BACKENDS:
        compiled = compiler.compile_file(RUN_FILE, backend_override=backend)
        plan = compiled.execution_plan
        robot = next(component for component in plan.components if component.kind == "robot")
        origin = compiled.explain("backend").origin

        if plan.backend != backend or robot.variant != backend or origin["kind"] != "api_override":
            raise RuntimeError(f"backend override was not applied completely for {backend}")

        print(
            f"{backend:8} variant={robot.variant:8} "
            f"format={robot.resources[0].format:20} digest={plan.digest[:12]}"
        )


if __name__ == "__main__":
    main()
