from __future__ import annotations

import base64
import dataclasses
import importlib
import inspect
import json
import pickle
import subprocess
import sys
from pathlib import Path

import pytest

from fastsim.plan import fluid
from fastsim.runtime import FluidEmitterService, FluidEmitterState, FluidEmitterStatus, FluidReservoirStatus

_FIXTURE = Path(__file__).parent / "fixtures" / "fluid_values_837321b.json"
_VALUE_NAMES = (
    "FluidAttachment",
    "FluidEmitterRequest",
    "FluidReservoirSpec",
    "FluidTrigger",
    "FluidTriggerMode",
)


@pytest.mark.parametrize("name", _VALUE_NAMES)
def test_shared_fluid_values_preserve_historical_exact_class_identity(name: str) -> None:
    value_type = getattr(fluid, name)
    assert getattr(importlib.import_module("fastsim.runtime"), name) is value_type
    assert getattr(importlib.import_module("fastsim.runtime.fluid_emitter"), name) is value_type
    assert value_type.__module__ == "fastsim.runtime.fluid_emitter"


@pytest.mark.parametrize("name", _VALUE_NAMES)
def test_trusted_pre_extraction_pickle_and_public_shape_are_unchanged(name: str) -> None:
    # Repository-owned fixture generated from explicit local test values at the
    # recorded published commit. Never substitute external/untrusted pickles.
    fixture = json.loads(_FIXTURE.read_text(encoding="utf-8"))
    assert fixture["provenance"]["source_commit"] == "837321bdc3fae6d2e3f0929ca9e9c7fb0a5612cf"
    record = fixture["records"][name]
    payload = base64.b64decode(record["pickle_protocol_4_b64"], validate=True)
    value = pickle.loads(payload)
    value_type = getattr(fluid, name)

    assert type(value) is value_type
    python_minor = f"{sys.version_info.major}.{sys.version_info.minor}"
    assert str(inspect.signature(value_type)) == record["signatures"][python_minor]
    assert repr(value) == record["repr"]
    actual = dataclasses.asdict(value) if dataclasses.is_dataclass(value) else value.value
    assert json.loads(json.dumps(actual)) == record["value"]
    assert pickle.dumps(value, protocol=4) == payload
    assert pickle.loads(pickle.dumps(value, protocol=pickle.HIGHEST_PROTOCOL)) == value


def test_shared_fluid_import_does_not_load_runtime() -> None:
    # The top-level fastsim package deliberately exports runtime APIs. Execute
    # this standalone shared module to isolate its own dependency graph from
    # those existing package-level exports.
    completed = subprocess.run(
        [sys.executable, "-c", (
            "import runpy, sys; runpy.run_path(sys.argv[1]); "
            "assert not any(name == 'fastsim.runtime' or name.startswith('fastsim.runtime.') "
            "for name in sys.modules)"
        ), fluid.__file__],
        capture_output=True,
        text=True,
        check=False,
    )
    assert completed.returncode == 0, completed.stderr


def test_shared_requests_cross_runtime_facade_without_relaxing_exact_type_checks() -> None:
    started = []
    reservoirs = []
    status = FluidEmitterStatus(
        emitter_id="spout", fluid_id="fluids.water", state=FluidEmitterState.ARMED,
        generation=0, started_tick=0, emitted_particles=0, reserved_particles=0,
        emitted_volume_ml=0.0, flowing=False,
    )
    reservoir_status = FluidReservoirStatus("water", "fluids.water", 0, 100.0, 20.0, 20.0)

    def start(request):
        started.append(request)
        return status

    def create_reservoir(spec):
        reservoirs.append(spec)
        return reservoir_status

    service = FluidEmitterService(
        start, lambda _: status, lambda _: status,
        set_enabled=lambda *_: status,
        create_reservoir=create_reservoir,
        reservoir_status=lambda _: reservoir_status,
        set_reservoir_volume=lambda *_: reservoir_status,
    )
    request = fluid.FluidEmitterRequest(
        fluid_id="fluids.water", rate_particles_s=10.0, particle_count=5, emitter_id="spout"
    )
    spec = fluid.FluidReservoirSpec("water", "fluids.water", 100.0, 20.0)
    assert service.start(request) is status
    assert service.create_reservoir(spec) is reservoir_status
    assert started == [request]
    assert reservoirs == [spec]

    class RequestSubclass(fluid.FluidEmitterRequest):
        pass

    class ReservoirSubclass(fluid.FluidReservoirSpec):
        pass

    with pytest.raises(TypeError, match="exact FluidEmitterRequest"):
        service.start(RequestSubclass(
            fluid_id="fluids.water", rate_particles_s=10.0, particle_count=5, emitter_id="other"
        ))
    with pytest.raises(TypeError, match="exact FluidReservoirSpec"):
        service.create_reservoir(ReservoirSubclass("other", "fluids.water", 100.0, 20.0))
    assert started == [request]
    assert reservoirs == [spec]


@pytest.mark.parametrize("mode", ["manual", "gravity_pour", True, None])
def test_shared_trigger_rejects_non_enum_modes(mode: object) -> None:
    with pytest.raises(TypeError, match="exact FluidTriggerMode"):
        fluid.FluidTrigger(mode=mode)
