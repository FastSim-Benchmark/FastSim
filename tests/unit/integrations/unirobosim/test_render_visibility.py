import asyncio
from types import SimpleNamespace
import pytest
from unirobosim import EntityPath, RenderVisibilityReceipt
from fastsim.runtime.render_state import RenderStateApplyService, RecordedRenderStateEnvelope, ArticulationRenderState
from fastsim.integrations.unirobosim.adapter import _UniRoboSimAdapter

REQUEST = {
    "entity_id": "environment",
    "relative_prim_path": "ceilings",
    "expected_visibility": "invisible",
    "visibility": "inherited",
}


def frame():
    return RecordedRenderStateEnvelope(
        sequence=1,
        record_sequence=None,
        run_id="source",
        generation=1,
        sim_tick=1,
        sim_time_s=1 / 60,
        articulations=(ArticulationRenderState("robots.arm", ("j",), (0.0,), (0.0,), ("rad",), ("rad/s",)),),
        rigids=(),
        particle_fluids=(),
        estimated_size_bytes=1,
    )


def test_service_forwards_explicit_request_and_empty_remains_unchanged():
    calls = []

    async def port(f, t, **kw):
        calls.append(kw)

    service = RenderStateApplyService(lambda *a: None, port, supports_render_visibility=lambda: True)
    asyncio.run(service.load_async(frame()))
    assert calls == [{}]
    asyncio.run(service.load_async(frame(), visibility_overrides=(REQUEST,)))
    assert dict(calls[-1]["visibility_overrides"][0]) == REQUEST
    with pytest.raises(TypeError):
        calls[-1]["visibility_overrides"][0]["visibility"] = "invisible"


def test_unsupported_fails_before_port():
    async def port(*a, **k):
        raise AssertionError("called")

    with pytest.raises(RuntimeError, match="does not support"):
        asyncio.run(RenderStateApplyService(lambda *a: None, port).load_async(frame(), visibility_overrides=(REQUEST,)))


@pytest.mark.parametrize(
    "change",
    [{"entity_id": "robots.g2"}, {"relative_prim_path": "../ceilings"}, {"visibility": "invisible"}, {"extra": True}],
)
def test_invalid_requests_never_reach_port(change):
    async def port(*a, **k):
        raise AssertionError("called")

    service = RenderStateApplyService(lambda *a: None, port, supports_render_visibility=lambda: True)
    with pytest.raises(ValueError):
        asyncio.run(service.load_async(frame(), visibility_overrides=({**REQUEST, **change},)))


def test_core_maps_only_environment_and_checks_receipt_and_clock():
    class World:
        tick = 9

        def apply_render_visibility(self, overrides):
            assert overrides[0].entity_path == EntityPath("/environment")
            return (
                RenderVisibilityReceipt(
                    overrides[0],
                    "/World/env_0/environment/ceilings",
                    "invisible",
                    "invisible",
                    "inherited",
                    "inherited",
                ),
            )

    world = World()
    adapter = SimpleNamespace(
        _supports_render_visibility=lambda: True,
        _projection=SimpleNamespace(
            entity=lambda key: SimpleNamespace(entity_kind="environment", path=EntityPath("/environment"))
        ),
        _required_world=lambda: world,
    )
    result = _UniRoboSimAdapter._apply_render_visibility(adapter, (REQUEST,))
    assert result[0]["before_effective_visibility"] == "invisible"
    assert result[0]["effective_visibility"] == "inherited"
    assert world.tick == 9


def test_structural_overrides_rejected_before_dispatch():
    async def port(*a, **k):
        raise AssertionError("called")

    service = RenderStateApplyService(lambda *a: None, port, supports_render_visibility=lambda: True)
    with pytest.raises(ValueError, match="strict"):
        asyncio.run(service.load_async(frame(), structural_compatibility=True, visibility_overrides=(REQUEST,)))


def test_result_rejects_unproven_receipts():
    from fastsim.runtime.render_state import RenderStateApplyResult, RenderStateApplyStatus, RenderStateErrorCode

    fields = dict(
        status=RenderStateApplyStatus.APPLIED,
        source_run_id="source",
        source_generation=1,
        source_sim_tick=1,
        target_run_id="target",
        target_generation=1,
        target_sim_tick=1,
        applied_entity_count=1,
    )
    with pytest.raises(ValueError):
        RenderStateApplyResult(**fields, render_visibility_overrides=({"bad": "receipt"},))
    receipt = {
        **REQUEST,
        "native_prim_path": "/World/env_0/environment/ceilings",
        "before_visibility": "invisible",
        "before_effective_visibility": "invisible",
        "effective_visibility": "inherited",
    }
    with pytest.raises(ValueError, match="rejected"):
        RenderStateApplyResult(
            **{
                **fields,
                "status": RenderStateApplyStatus.REJECTED,
                "applied_entity_count": 0,
                "error_code": RenderStateErrorCode.INVALID_REQUEST,
                "message": "bad",
            },
            render_visibility_overrides=(receipt,),
        )


def test_real_adapter_flow_orders_visibility_after_appearance_before_frame(plan_factory, monkeypatch):
    from tests.unit.integrations.unirobosim.test_runtime_render_quality import _adapter
    from fastsim.runtime import RuntimeSnapshot, RuntimeState

    plan = plan_factory(backend="isaaclab", launch_profile="visible")
    adapter, calls, projection = _adapter(plan)
    order = []
    receipt = {
        **REQUEST,
        "native_prim_path": "/World/env_0/environment/ceilings",
        "before_visibility": "invisible",
        "before_effective_visibility": "invisible",
        "effective_visibility": "inherited",
    }
    try:
        adapter.prepare(plan, seed=projection.initial_generation_seed)
        axes = projection.articulations[0].joint_names
        sample = RecordedRenderStateEnvelope(
            1,
            None,
            "source",
            1,
            1,
            1 / 60,
            (
                ArticulationRenderState(
                    "robots.franka",
                    axes,
                    (0.0,) * len(axes),
                    (0.0,) * len(axes),
                    ("rad",) * len(axes),
                    ("rad/s",) * len(axes),
                ),
            ),
            (),
            (),
            1024,
        )
        monkeypatch.setattr(adapter, "_apply_appearance", lambda appearance: order.append("appearance") or ())
        monkeypatch.setattr(
            adapter, "_apply_render_visibility", lambda overrides: order.append("visibility") or (receipt,)
        )
        writer = adapter._world.apply_render_state
        monkeypatch.setattr(adapter._world, "apply_render_state", lambda frame: order.append("frame") or writer(frame))
        result = adapter._apply_recorded_render_state(
            sample,
            RuntimeSnapshot("target", RuntimeState.PAUSED, 0, 0.0, 0.0, 1),
            1,
            appearance={},
            visibility_overrides=(REQUEST,),
        )
        assert order == ["appearance", "visibility", "frame"]
        assert dict(result.render_visibility_overrides[0]) == receipt
    finally:
        adapter.close()
