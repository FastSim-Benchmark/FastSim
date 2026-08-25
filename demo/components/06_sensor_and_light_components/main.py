"""Compile sensor and light declarations without starting a simulator."""

from pathlib import Path

from fastsim.config import load_project

RUN_FILE = Path(__file__).with_name("run.yaml")
SENSOR_IDENTITY = "sensor://fastsim/component-demo-camera"
LIGHT_IDENTITY = "light://fastsim/component-demo-sun"


def main() -> None:
    plan = load_project(RUN_FILE).compiler().compile_file(RUN_FILE).execution_plan
    components = {item.identity: item for item in plan.components}
    sensor = components[SENSOR_IDENTITY]
    light = components[LIGHT_IDENTITY]
    sensor_entity = plan.entities["sensors.overview"]
    light_entity = plan.entities["lights.key"]

    assert sensor.kind == "sensor"
    assert light.kind == "light"
    assert sensor.variant == light.variant == "*"
    assert sensor.semantics["sensor_type"] == "camera"
    assert sensor_entity["params"]["width_px"] == 1280
    assert sensor_entity["params"]["height_px"] == 720
    assert light_entity["params"]["light_type"] == "distant"
    assert light_entity["params"]["intensity"] == 3000.0

    print("Compiled declaration: sensors.overview (camera, 1280x720 RGB)")
    print("Compiled declaration: lights.key (distant, intensity=3000.0)")
    print("Runtime note: light lowering is not implemented; this case is compile-only.")


if __name__ == "__main__":
    main()
