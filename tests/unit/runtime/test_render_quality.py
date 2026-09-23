import asyncio

import pytest

from fastsim.application.services import _RenderStateApplyGrant, _RevocationToken
from fastsim.runtime import RenderStateApplyService, RenderStateHub, RigidRenderState


def frame():
    hub = RenderStateHub("source", physics_hz=60.0)
    sub = hub.subscribe(rate_hz=60.0)
    value = hub.publish(
        previous_sim_tick=0,
        generation=1,
        sim_tick=1,
        sim_time_s=1 / 60,
        articulations=(),
        rigids=(
            RigidRenderState("objects.box", (0.0, 0.0, 0.0), (0.0, 0.0, 0.0, 1.0), (0.0, 0.0, 0.0), (0.0, 0.0, 0.0)),
        ),
        particle_fluids=(),
    )
    assert sub.get(timeout=0) is value
    return value


@pytest.mark.parametrize("gi,ao", [(True, True), (False, True), (True, False), (False, False)])
def test_quality_sync_async_and_revocable_grant_forward(gi, ao):
    calls = []

    def sync(f, t, **kw):
        calls.append(kw)
        return "result"

    async def asynchronous(f, t, **kw):
        return sync(f, t, **kw)

    service = RenderStateApplyService(sync, asynchronous, supports_render_quality=lambda: True)
    grant = _RenderStateApplyGrant(service, _RevocationToken("replay"))
    assert grant.supports_render_quality
    args = dict(enable_global_illumination=gi, enable_ambient_occlusion=ao)
    grant.load(frame(), **args)
    asyncio.run(grant.load_async(frame(), **args))
    grant.apply(frame(), **args)
    assert calls == [args] * 3
    grant.load(frame())
    assert calls[-1] == {}


@pytest.mark.parametrize(
    "kw",
    [
        {"enable_global_illumination": True},
        {"enable_ambient_occlusion": False},
        {"enable_global_illumination": 1, "enable_ambient_occlusion": False},
    ],
)
def test_partial_or_non_boolean_options_do_not_enter_authority(kw):
    def forbidden(*args, **kwargs):
        raise AssertionError("submitted invalid request")

    service = RenderStateApplyService(forbidden, forbidden)
    assert not service.supports_render_quality
    with pytest.raises(TypeError, match="both"):
        service.load(frame(), **kw)
    with pytest.raises(TypeError, match="both"):
        asyncio.run(service.load_async(frame(), **kw))
