from __future__ import annotations

import math
import sys

import pytest

from fastsim.runtime.fluid_emitter import FluidAttachment, FluidEmitterRequest


@pytest.mark.parametrize(
    "direction,expected",
    [
        ((1.0e308, 0.0, 0.0), (1.0, 0.0, 0.0)),
        ((sys.float_info.max,) * 3, (1 / math.sqrt(3),) * 3),
        ((-sys.float_info.max, sys.float_info.max, 0.0), (-1 / math.sqrt(2), 1 / math.sqrt(2), 0.0)),
        ((3.0, 4.0, 0.0), (0.6, 0.8, 0.0)),
        ((8.0e-13,) * 3, (1 / math.sqrt(3),) * 3),
        ((math.nextafter(1.0e-12, math.inf), 0.0, 0.0), (1.0, 0.0, 0.0)),
    ],
)
def test_finite_fluid_directions_keep_unit_length_without_overflow(direction, expected) -> None:
    attachment = FluidAttachment(direction_local=direction)
    request = FluidEmitterRequest(
        fluid_id="fluids.water",
        direction=direction,
        rate_particles_s=10,
        particle_count=3,
    )
    for normalized in (attachment.direction_local, request.direction):
        assert math.hypot(*normalized) == pytest.approx(1.0)
        assert normalized == pytest.approx(expected)


@pytest.mark.parametrize(
    "direction",
    [
        (0.0, 0.0, 0.0),
        (1.0e-12, 0.0, 0.0),
        (1.0e-300, 0.0, 0.0),
        (math.ulp(0.0),) * 3,
        (math.nan, 0.0, 0.0),
        (math.inf, 0.0, 0.0),
    ],
)
def test_fluid_directions_still_reject_nonfinite_zero_and_subthreshold_inputs(direction) -> None:
    with pytest.raises(ValueError):
        FluidAttachment(direction_local=direction)
    with pytest.raises(ValueError):
        FluidEmitterRequest(
            fluid_id="fluids.water",
            direction=direction,
            rate_particles_s=10,
            particle_count=3,
        )
