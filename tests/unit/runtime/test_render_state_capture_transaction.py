from __future__ import annotations

import threading
from types import SimpleNamespace

import pytest
from tests.unit.runtime.test_render_state import _states

from fastsim.integrations.unirobosim._render_state import _RenderStateRoot
from fastsim.integrations.unirobosim.adapter import _UniRoboSimAdapter
from fastsim.runtime import AuthorityStepMode, GeometryRenderState, RenderStateHub, RuntimeInvariantError


def _publish(hub, capture, *, geometry=None):
    states = _states()
    if geometry is None and capture.geometry_ids is not None:
        geometry = tuple(
            GeometryRenderState(item, (capture.tick, 0.0, 0.0), (0.0, 0.0, 0.0, 1.0)) for item in capture.geometry_ids
        )
    return hub.publish(
        previous_sim_tick=capture.previous_tick,
        generation=capture.generation,
        sim_tick=capture.tick,
        sim_time_s=capture.tick / 60.0,
        articulations=states[0],
        rigids=states[1],
        particle_fluids=states[2],
        geometry_states=geometry,
        capture=capture,
    )


@pytest.mark.parametrize("transition", ["join", "close_one", "close_all"])
def test_subscriber_changes_during_native_read_preserve_frozen_selection(transition):
    for _ in range(20):
        hub = RenderStateHub("run")
        first = hub.subscribe(rate_hz=30.0, geometry_ids=("g1",), geometry_rate_hz=5.0)
        second = hub.subscribe(rate_hz=30.0, geometry_ids=("g2",), geometry_rate_hz=7.0)
        capture = hub.begin_capture(1, 0, 2)
        assert capture.geometry_ids == ("g1", "g2")
        joined = []

        def mutate(hub=hub, joined=joined, first=first, second=second):
            if transition == "join":
                joined.append(hub.subscribe(rate_hz=30.0, geometry_ids=("g3",), geometry_rate_hz=5.0))
            else:
                second.close()
                if transition == "close_all":
                    first.close()

        thread = threading.Thread(target=mutate)
        thread.start()
        thread.join(timeout=1.0)
        assert not thread.is_alive()
        frame = _publish(hub, capture)
        if transition == "close_all":
            assert frame is None and hub.last_sequence == 0
        else:
            assert first.get(timeout=0) is frame
            if transition == "join":
                assert second.get(timeout=0) is frame
                assert joined[0].queued_items == 0
                following = hub.begin_capture(1, 2, 4)
                assert following.geometry_ids == ("g3",)
                next_frame = _publish(hub, following)
                assert joined[0].get(timeout=0) is next_frame
        hub.close()


def test_capture_selection_rejects_incomplete_extra_and_cross_hub_geometry():
    hub = RenderStateHub("run")
    hub.subscribe(rate_hz=30.0, geometry_ids=("g1", "g2"), geometry_rate_hz=5.0)
    capture = hub.begin_capture(1, 0, 2)
    for ids in [("g1",), ("g1", "g2", "g3")]:
        with pytest.raises(RuntimeInvariantError, match="selection"):
            _publish(
                hub,
                capture,
                geometry=tuple(GeometryRenderState(item, (0.0, 0.0, 0.0), (0.0, 0.0, 0.0, 1.0)) for item in ids),
            )
        assert hub.last_sequence == 0
    other = RenderStateHub("run")
    with pytest.raises(RuntimeInvariantError, match="different hub"):
        _publish(other, capture)
    frame = _publish(hub, capture)
    assert frame.sequence == 1
    with pytest.raises(RuntimeInvariantError, match="consumed"):
        _publish(hub, capture)


@pytest.mark.parametrize("transition", ["invalidate", "generation", "close"])
def test_reset_terminal_cut_and_close_invalidate_pending_capture(transition):
    hub = RenderStateHub("run")
    sub = hub.subscribe(rate_hz=30.0, geometry_ids=("g1",), geometry_rate_hz=5.0)
    capture = hub.begin_capture(1, 0, 2)
    if transition == "generation":
        following = hub.begin_capture(2, 0, 2)
    elif transition == "close":
        hub.close()
    else:
        hub.invalidate_captures()
    assert _publish(hub, capture) is None
    assert sub.queued_items == hub.last_sequence == 0
    if transition != "close":
        if transition == "invalidate":
            following = hub.begin_capture(1, 0, 2)
        assert following.geometry_ids == ("g1",)
        frame = _publish(hub, following)
        assert sub.get(timeout=0) is frame


def test_overflow_keeps_clock_and_sequence_uncommitted():
    hub = RenderStateHub("run")
    sub = hub.subscribe(capacity=1, rate_hz=30.0, geometry_ids=("g1",), geometry_rate_hz=5.0)
    _publish(hub, hub.begin_capture(1, 0, 2))
    capture = hub.begin_capture(1, 2, 12)
    assert capture.geometry_ids == ("g1",)
    with pytest.raises(RuntimeInvariantError, match="overflow"):
        _publish(hub, capture)
    assert hub.last_sequence == 1
    sub.get(timeout=0)
    frame = _publish(hub, capture)
    assert sub.get(timeout=0) is frame
    assert hub.begin_capture(1, 12, 14).geometry_ids is None


def test_root_freezes_selection_before_first_native_read(monkeypatch):
    hub = RenderStateHub("run")
    first = hub.subscribe(rate_hz=30.0, geometry_ids=("g1",), geometry_rate_hz=5.0)
    adapter = object.__new__(_UniRoboSimAdapter)
    joined = []
    reads = []

    def capture_states(runtime):
        joined.append(hub.subscribe(rate_hz=30.0, geometry_ids=("g2",), geometry_rate_hz=5.0))
        return (*_states(), ())

    def capture_geometry(runtime, ids, rigids, *, applied_frame=None):
        assert applied_frame is None
        reads.append(ids)
        return tuple(GeometryRenderState(item, (runtime.tick, 0.0, 0.0), (0.0, 0.0, 0.0, 1.0)) for item in ids)

    monkeypatch.setattr(adapter, "_capture_recorded_render_state", capture_states)
    monkeypatch.setattr(adapter, "_capture_recorded_geometry", capture_geometry)
    root = _RenderStateRoot(run_id="run", adapter=adapter, capture_hub=hub, apply_enabled=False)
    context = SimpleNamespace(
        runtime=SimpleNamespace(generation=1, tick=2, sim_time_seconds=2 / 60.0),
        start=SimpleNamespace(mode=AuthorityStepMode.SINGLE_STEP, runtime=SimpleNamespace(tick=0)),
    )
    root.after_commit(context)
    assert reads == [("g1",)]
    assert first.get(timeout=0).geometry_states[0].geometry_id == "g1"
    assert joined[0].queued_items == 0


def test_105_geometry_ids_preserve_authority_clock_and_independent_due_sets():
    hub = RenderStateHub("run")
    ids = tuple(f"geometry.{index:03d}" for index in range(105))
    slow = hub.subscribe(rate_hz=30., geometry_ids=ids[:50], geometry_rate_hz=5.)
    fast = hub.subscribe(rate_hz=30., geometry_ids=ids[50:], geometry_rate_hz=7.)
    captured = {"slow": [], "fast": []}
    for tick in range(1, 61):
        capture = hub.begin_capture(1, tick - 1, tick)
        if capture is None:
            continue
        frame = _publish(hub, capture)
        assert slow.get(timeout=0) is fast.get(timeout=0) is frame
        assert (frame.generation, frame.sim_tick, frame.sim_time_s) == (1, tick, tick / 60.)
        if frame.geometry_states is not None:
            assert tuple(item.geometry_id for item in frame.geometry_states) == capture.geometry_ids
            assert all(item.position_m == (float(tick), 0., 0.) for item in frame.geometry_states)
            if ids[0] in capture.geometry_ids:
                captured["slow"].append(tick)
            if ids[-1] in capture.geometry_ids:
                captured["fast"].append(tick)
    assert captured["slow"] == [2, 12, 24, 36, 48, 60]
    assert captured["fast"] == [2, 10, 18, 26, 36, 44, 52, 60]


def test_recorded_geometry_keeps_portable_catalog_identifier_grammar():
    hub = RenderStateHub("run")
    ids = ("geometry:robot/link",)
    subscription = hub.subscribe(rate_hz=30., geometry_ids=ids, geometry_rate_hz=5.)
    frame = _publish(hub, hub.begin_capture(1, 0, 2))
    assert subscription.get(timeout=0) is frame
    assert tuple(item.geometry_id for item in frame.geometry_states) == ids
