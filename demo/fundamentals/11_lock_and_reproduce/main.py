"""Create, verify, and consume a content-addressed FastSim Run lock."""

from pathlib import Path

from fastsim.config import load_project

RUN_FILE = Path(__file__).with_name("run.yaml")
LOCK_FILE = Path(__file__).with_name("output") / "run.lock.yaml"


def main() -> None:
    project = load_project(RUN_FILE)
    compiler = project.compiler()

    compiled = compiler.compile_file(RUN_FILE)
    compiled.write_lock(LOCK_FILE)

    verification = compiler.verify_lock(LOCK_FILE)
    locked = compiler.compile_locked(RUN_FILE, LOCK_FILE)

    print(f"Lock file: {LOCK_FILE}")
    print(f"Valid: {verification.valid}")
    print(f"Checked resources: {verification.checked_resources}")
    print(f"Same plan: {locked.execution_plan.digest == compiled.execution_plan.digest}")


if __name__ == "__main__":
    main()
