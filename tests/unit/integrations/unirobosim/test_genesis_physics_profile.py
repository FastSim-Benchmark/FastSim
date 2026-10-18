from dataclasses import replace

import pytest

from fastsim.integrations.unirobosim.projection import project_execution_plan
from fastsim.plan import content_digest, freeze, thaw
from fastsim.runtime import RuntimeInvariantError


def _plan(plan_factory, backend, profile, hz):
    plan = plan_factory(backend="isaaclab" if backend == "genesis" else backend)
    runtime = thaw(plan.runtime) | {
        "physics_hz": hz, "control_hz": hz, "sensor_hz": {}, "physics_profile": profile,
    }
    plan = replace(plan, backend=backend, runtime=freeze(runtime))
    return replace(plan, digest=content_digest(plan.to_dict(include_digest=False, portable=True)))


@pytest.mark.parametrize("profile", ["balanced", "accurate"])
@pytest.mark.parametrize("hz,substeps", [(30, 16), (60, 8), (100, 5), (120, 4), (240, 2), (480, 1), (1000, 1)])
def test_genesis_integration_policy_preserves_authored_outer_clock(plan_factory, profile, hz, substeps):
    plan = _plan(plan_factory, "genesis", profile, hz)
    projection = project_execution_plan(plan)
    physics = projection.world_spec.physics
    assert physics.time_step_seconds == 1 / hz
    assert physics.substeps == substeps
    assert physics.time_step_seconds / substeps <= 1 / 480
    assert plan.runtime["physics_hz"] == plan.runtime["control_hz"] == hz
    assert plan.runtime["sensor_hz"] == freeze({})
    assert projection.world_spec.metadata["fastsim_physics_integration"].to_dict() == {
        "policy": "genesis-native-minimum-480hz-v1",
        "requested_profile": profile,
        "effective_profile": "balanced",
        "substeps": substeps,
        "native_time_step_seconds": 1 / hz / substeps,
    }
    assert projection.world_spec_dict()["physics"]["substeps"] == substeps


@pytest.mark.parametrize("backend", ["isaaclab", "mujoco", "pybullet"])
@pytest.mark.parametrize("profile", ["balanced", "accurate"])
def test_genesis_policy_does_not_change_other_backend_substeps(plan_factory, backend, profile):
    projection = project_execution_plan(_plan(plan_factory, backend, profile, 60))
    assert projection.world_spec.physics.substeps == 1
    assert projection.world_spec.physics.time_step_seconds == 1 / 60
    assert "fastsim_physics_integration" not in projection.world_spec.metadata


def test_isaac_explicit_substeps_preserve_outer_clock_and_publish_integration_metadata(plan_factory):
    plan = _plan(plan_factory, "isaaclab", "balanced", 60)
    runtime = thaw(plan.runtime) | {"physics_substeps": 4}
    plan = replace(plan, runtime=freeze(runtime))
    plan = replace(plan, digest=content_digest(plan.to_dict(include_digest=False, portable=True)))

    projection = project_execution_plan(plan)

    assert projection.world_spec.physics.time_step_seconds == 1 / 60
    assert projection.world_spec.physics.substeps == 4
    assert projection.physics_hz == projection.control_hz == 60
    assert projection.world_spec.metadata["fastsim_physics_integration"].to_dict() == {
        "policy": "explicit-native-substeps-v1",
        "requested_substeps": 4,
        "effective_substeps": 4,
        "world_step_dt_seconds": 1 / 60,
        "native_time_step_seconds": 1 / 240,
        "native_integration_hz": 240.0,
    }


@pytest.mark.parametrize("backend", ["genesis", "mujoco", "pybullet"])
def test_projection_defensively_rejects_explicit_substeps_for_unsupported_backends(plan_factory, backend):
    plan = _plan(plan_factory, backend, "balanced", 60)
    runtime = thaw(plan.runtime) | {"physics_substeps": 4}
    plan = replace(plan, runtime=freeze(runtime))
    plan = replace(plan, digest=content_digest(plan.to_dict(include_digest=False, portable=True)))

    with pytest.raises(RuntimeInvariantError, match="supported only by isaaclab"):
        project_execution_plan(plan)
