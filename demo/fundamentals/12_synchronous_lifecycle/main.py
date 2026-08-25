"""Use FastSim's blocking facade in an ordinary synchronous Python program."""

from pathlib import Path

import fastsim

RUN_FILE = Path(__file__).with_name("run.yaml")


def show(label: str, snapshot) -> None:
    print(
        f"{label:>11}: state={snapshot.state.value}, "
        f"tick={snapshot.runtime.tick}, generation={snapshot.runtime.generation}"
    )


def main() -> None:
    with fastsim.open(RUN_FILE) as simulation:
        show("start", simulation.start())
        show("pause", simulation.pause())
        show("step", simulation.single_step())
        show("reset", simulation.reset())


if __name__ == "__main__":
    main()
