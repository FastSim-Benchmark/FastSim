from dataclasses import replace

import pytest

from fastsim.integrations.unirobosim.projection import project_execution_plan
from fastsim.plan import content_digest, freeze, thaw
from fastsim.plan.immutable import PortableValueError
from fastsim.runtime import RuntimeInvariantError


def _plan(plan_factory, profile=None, *, backend="isaaclab", omit=False):
    plan = plan_factory(backend=backend)
    component = replace(
        plan.components[0], requested="object://target", identity="object://target", kind="object", semantics=freeze({})
    )
    entities = thaw(plan.entities)
    entity = next(iter(entities.values()))
    entity.update(
        id="objects.target",
        kind="object",
        initial_state={},
        semantics={},
        params={} if omit else {"contact_compliance": profile},
    )
    entity["component"]["identity"] = component.identity
    scenario = replace(plan.scenario, scene=freeze({"objects": {"target": entity}}))
    plan = replace(
        plan,
        entities=freeze({"objects.target": entity}),
        components=(component,),
        control=freeze({"default_robot": None, "precedence": []}),
        scenario=scenario,
    )
    return replace(plan, digest=content_digest(plan.to_dict(include_digest=False, portable=True)))


def _profile():
    return {
        "stiffness_n_m": 1000.0,
        "damping_n_s_m": 2.0,
        "stiffness_combine_mode": "max",
        "damping_combine_mode": "max",
    }


def test_projects_exact_typed_contact_contract_and_capability(plan_factory):
    projection = project_execution_plan(_plan(plan_factory, _profile()))
    spec = projection.world_spec.entities[0]
    assert spec.contact_compliance.to_dict() == _profile()
    assert "contact_compliance" not in spec.metadata
    assert "physics.contact.compliant@1" in {item.capability.value for item in projection.world_spec.requirements}


def test_default_off_does_not_require_new_capability(plan_factory):
    projection = project_execution_plan(_plan(plan_factory, omit=True))
    assert projection.world_spec.entities[0].contact_compliance is None
    assert "physics.contact.compliant@1" not in projection.backend.required_capabilities


@pytest.mark.parametrize("backend", ["pybullet", "mujoco"])
def test_projection_rejects_unsupported_backend_even_for_constructed_plan(plan_factory, backend):
    with pytest.raises(RuntimeInvariantError, match="requires the isaaclab backend"):
        project_execution_plan(_plan(plan_factory, _profile(), backend=backend))


@pytest.mark.parametrize(
    "mutate",
    [
        lambda profile: profile.update(stiffness_n_m=1000),
        lambda profile: profile.update(stiffness_n_m=True),
        lambda profile: profile.update(stiffness_n_m=-1.0),
        lambda profile: profile.update(damping_n_s_m=float("nan")),
        lambda profile: profile.update(damping_combine_mode="bad"),
        lambda profile: profile.pop("stiffness_combine_mode"),
        lambda profile: profile.update(unknown=1),
    ],
)
def test_constructed_plan_cannot_bypass_canonical_validation(plan_factory, mutate):
    profile = _profile()
    mutate(profile)
    with pytest.raises((RuntimeInvariantError, PortableValueError), match=r"contact_compliance|finite"):
        project_execution_plan(_plan(plan_factory, profile))
