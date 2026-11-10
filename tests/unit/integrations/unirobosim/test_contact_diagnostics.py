import threading

import pytest
import unirobosim as api
from tests.unit.integrations.unirobosim._world_proxy import ForwardingWorld
from tests.unit.integrations.unirobosim.test_unirobosim_composition import _bundle, _Provider
from unirobosim.testing.fake_backend import FakeSession

from fastsim.api import SimulationContactDiagnosticsRequest
from fastsim.runtime import SimulationQueryError, SimulationQueryErrorCode, SimulationQueryService


class ContactWorld(ForwardingWorld):
    def __init__(self, inner):
        super().__init__(inner)
        self.calls = []
        self.active = False

    def __getattr__(self, name):
        return getattr(self.inner, name)

    def start_contact_diagnostics(self, request):
        self.calls.append(("start", threading.get_ident(), request))
        assert not self.active
        self.active = True
        return 1

    def contact_diagnostics(self, epoch, after_sequence=0):
        assert self.active and epoch == 1 and after_sequence == 0
        self.calls.append(("read", threading.get_ident()))
        return api.ContactDiagnosticsBatch(self.world_id, self.generation, 1, 0, ())

    def stop_contact_diagnostics(self):
        self.calls.append(("stop", threading.get_ident()))
        self.active = False


class Session(FakeSession):
    def build(self, spec):
        self.observed = ContactWorld(super().build(spec))
        return self.observed


class Provider(_Provider):
    def open(self):
        session = Session(self.descriptor)
        self.sessions.append(session)
        return session


def selection():
    return SimulationContactDiagnosticsRequest("robots.franka", (("robots.franka", "finger"),))


def test_contact_public_service_is_default_off_authority_bound_and_detached(plan_factory):
    provider = Provider()
    bundle = _bundle(plan_factory(), provider, run_id="contact-evidence")
    try:
        snapshot = bundle.runtime.prepare(timeout=2)
        world = provider.sessions[0].observed
        assert world.calls == []
        epoch = bundle.simulation.start_contact_diagnostics(selection(), timeout=2)
        result = bundle.simulation.contact_diagnostics(epoch, timeout=2)
        assert result["run_id"] == snapshot.run_id and result["samples"] == ()
        assert result["sim_tick"] == snapshot.tick == bundle.runtime.snapshot.tick
        with pytest.raises(TypeError):
            result["epoch"] = 7
        assert all(call[1] != threading.get_ident() for call in world.calls)
        assert world.calls[0][2].partners[0].link_name == "finger"
        bundle.simulation.stop_contact_diagnostics(timeout=2)
        assert not world.active
    finally:
        bundle.close(timeout=2)


def test_missing_provider_capability_fails_explicitly(plan_factory):
    bundle = _bundle(plan_factory(), _Provider(), run_id="unsupported-contact")
    try:
        bundle.runtime.prepare(timeout=2)
        with pytest.raises(SimulationQueryError) as error:
            bundle.simulation.start_contact_diagnostics(selection(), timeout=2)
        assert error.value.code is SimulationQueryErrorCode.UNSUPPORTED
    finally:
        bundle.close(timeout=2)


@pytest.mark.parametrize("cursor", [True, -1, 1.5])
def test_invalid_cursor_rejected_before_dispatch(cursor):
    service = SimulationQueryService(camera_rgb=lambda *a: None, particle_fluid=lambda *a: None)
    with pytest.raises(ValueError):
        service.contact_diagnostics(1, cursor)


def test_unknown_entity_rejected_before_provider_access(plan_factory):
    provider = Provider()
    bundle = _bundle(plan_factory(), provider, run_id="unknown-contact")
    try:
        bundle.runtime.prepare(timeout=2)
        with pytest.raises(SimulationQueryError) as error:
            bundle.simulation.start_contact_diagnostics(
                SimulationContactDiagnosticsRequest("objects.absent", (("robots.franka", "finger"),)), timeout=2
            )
        assert error.value.code is SimulationQueryErrorCode.NOT_FOUND
        assert provider.sessions[0].observed.calls == []
    finally:
        bundle.close(timeout=2)


def test_rigid_subject_and_articulation_partner_resolve_separate_live_maps(plan_factory):
    from dataclasses import replace

    from fastsim.plan import content_digest, freeze

    plan = plan_factory()
    cup = dict(plan.entities["robots.franka"])
    cup.update(id="objects.cup", kind="object", semantics={}, initial_state={})
    component = replace(plan.components[0], identity="object://cup", kind="object", semantics=freeze({}))
    cup["component"] = {**cup["component"], "identity": component.identity}
    entities = dict(plan.entities)
    entities["objects.cup"] = cup
    plan = replace(plan, entities=freeze(entities), components=(*plan.components, component), digest="")
    plan = replace(plan, digest=content_digest(plan.to_dict(include_digest=False, portable=True)))
    provider = Provider()
    bundle = _bundle(plan, provider, run_id="rigid-contact")
    try:
        bundle.runtime.prepare(timeout=2)
        bundle.simulation.start_contact_diagnostics(
            SimulationContactDiagnosticsRequest("objects.cup", (("robots.franka", "finger"),)), timeout=2,
        )
        observed = provider.sessions[0].observed.calls[0][2]
        assert observed.subject.entity_path == api.EntityPath("/objects/cup")
        assert observed.partners[0].entity_path == api.EntityPath("/robots/franka")
    finally:
        bundle.close(timeout=2)


def test_robot_link_static_selection_reaches_provider_without_stepping(plan_factory):
    provider = Provider()
    bundle = _bundle(plan_factory(), provider, run_id="static-contact-evidence")
    try:
        snapshot = bundle.runtime.prepare(timeout=2)
        request = SimulationContactDiagnosticsRequest(
            "robots.franka", (), subject_link_name="base_link", static_geometry_ids=("geometry.wall123",),
        )
        bundle.simulation.start_contact_diagnostics(request, timeout=2)
        actual = provider.sessions[0].observed.calls[0][2]
        assert actual.subject.link_name == "base_link"
        assert actual.partners == (api.StaticContactTarget("static-0", "geometry.wall123"),)
        assert bundle.runtime.snapshot.tick == snapshot.tick
        bundle.simulation.stop_contact_diagnostics(timeout=2)
    finally:
        bundle.close(timeout=2)


@pytest.mark.parametrize(
    "geometries", [(), ("/World/wall",), ("geometry.a",) * 2, tuple(f"geometry.x{i}" for i in range(9))],
)
def test_invalid_static_selection_rejected_before_dispatch(geometries):
    with pytest.raises(ValueError):
        SimulationContactDiagnosticsRequest("robots.franka", (), static_geometry_ids=geometries)


def test_drive_readback_is_selected_immutable_and_does_not_step(plan_factory):
    from fastsim.api import SimulationArticulationDiagnosticsRequest

    class DriveWorld(ContactWorld):
        def articulation_diagnostics(self, request):
            return api.ArticulationDiagnosticsSnapshot(
                self.world_id, self.generation, self.tick.step_index, request.entity_path,
                tuple(api.ArticulationDriveEvidence(n, 0.1, 0.0, 0.5, 0.0, 16000.0, 64.0, 5000.0, 0.0)
                      for n in request.joint_names),
            )

    class DriveSession(FakeSession):
        def build(self, spec):
            return DriveWorld(super().build(spec))

    class DriveProvider(_Provider):
        def open(self):
            session = DriveSession(self.descriptor)
            self.sessions.append(session)
            return session

    bundle = _bundle(plan_factory(), DriveProvider(), run_id="drive-evidence")
    try:
        before = bundle.runtime.prepare(timeout=2)
        result = bundle.simulation.articulation_diagnostics(
            SimulationArticulationDiagnosticsRequest("robots.franka", ("joint1",)), timeout=2,
        )
        assert result["sim_tick"] == before.tick == bundle.runtime.snapshot.tick
        assert result["unsupported_fields"] == ("sleep_threshold", "sleeping")
        assert result["drives"][0]["position_target"] == 0.5
        with pytest.raises(TypeError):
            result["drives"][0]["position_target"] = 0
    finally:
        bundle.close(timeout=2)
