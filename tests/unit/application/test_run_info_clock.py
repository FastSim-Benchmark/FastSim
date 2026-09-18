from __future__ import annotations

import asyncio
import math
from dataclasses import FrozenInstanceError, replace

import pytest
from tests.unit.application.test_service_broker import _broker, _plan, _plugin
from tests.unit.control.test_executor_scheduling import track

from fastsim.api import FastSimApplication, RunInfoSnapshot
from fastsim.control.errors import ControlValidationError
from fastsim.control.scheduling import compile_track_schedule
from fastsim.plan import freeze
from fastsim.plugins import PluginBinding, PluginServiceRevokedError


@pytest.mark.parametrize("physics_hz,policy", [(60, "exact"), (240, "exact"), (75.5, "accumulate")])
def test_broker_and_facade_copy_frozen_clock_not_command_rate(monkeypatch, physics_hz, policy):
    plan = replace(
        _plan({"reader": _plugin("plugin://example/reader", services=["run.info"])}),
        runtime=freeze({"physics_hz": physics_hz, "control_hz": 30, "rate_policy": policy, "seed": 7}),
    )
    broker, _, _ = _broker(plan)
    services = broker.grant(PluginBinding.from_plan(plan, "reader"))
    grant = services.require("run.info")
    info = grant.get()
    assert grant.snapshot is info
    assert info.physics_hz == physics_hz and type(info.physics_hz) is float
    assert info.rate_policy == policy
    assert not hasattr(info, "runtime") and not hasattr(info, "plan")
    with pytest.raises(FrozenInstanceError):
        info.physics_hz = 999

    async def already_open(self, timeout=None):
        return self

    monkeypatch.setattr(FastSimApplication, "open", already_open)
    # No backend or runtime query is needed: both producers read the frozen Plan.
    app = FastSimApplication(plan)
    app._root = type("Identity", (), {"run_id": info.run_id})()
    actual = asyncio.run(app.run_info())
    assert actual == info
    asyncio.run(broker.revoke("reader", "test teardown"))
    with pytest.raises(PluginServiceRevokedError):
        grant.get()


def test_legacy_constructor_and_incomplete_plan_do_not_invent_clock():
    old = RunInfoSnapshot("r", "a" * 64, "name", "backend")
    assert old.physics_hz is None and old.rate_policy is None
    plan = _plan({"reader": _plugin("plugin://example/reader", services=["run.info"])})
    broker, _, _ = _broker(replace(plan, runtime=freeze({"seed": 7})))
    services = broker.grant(PluginBinding.from_plan(plan, "reader"))
    try:
        info = services.require("run.info").get()
        assert info.physics_hz is None and info.rate_policy is None
    finally:
        asyncio.run(broker.revoke("reader", "test teardown"))


@pytest.mark.parametrize("value", [True, "60", 0, -1, float("nan"), float("inf"), 10**400])
def test_clock_rejects_invalid_frequency(value):
    with pytest.raises((TypeError, ValueError)):
        RunInfoSnapshot("r", "a" * 64, "name", "backend", physics_hz=value)


@pytest.mark.parametrize("value", [True, 1, "", "EXACT", "guess"])
def test_clock_rejects_invalid_policy(value):
    with pytest.raises(ValueError):
        RunInfoSnapshot("r", "a" * 64, "name", "backend", rate_policy=value)


def test_public_clock_drives_quantization_without_relaxing_exact():
    plan = replace(
        _plan({"reader": _plugin("plugin://example/reader", services=["run.info"])}),
        runtime=freeze({"physics_hz": 60, "control_hz": 30, "rate_policy": "exact", "seed": 7}),
    )
    broker, _, _ = _broker(plan)
    services = broker.grant(PluginBinding.from_plan(plan, "reader"))
    try:
        info = services.require("run.info").get()
        duration = 1.6004020387862334
        with pytest.raises(ControlValidationError, match="physics tick grid"):
            compile_track_schedule(
                track("raw", times=(0.0, duration)),
                physics_dt_seconds=1 / info.physics_hz,
                rate_policy=info.rate_policy,
            )
        aligned = math.ceil(duration * info.physics_hz) / info.physics_hz
        assert aligned >= duration
        result = compile_track_schedule(
            track("aligned", times=(0.0, aligned)),
            physics_dt_seconds=1 / info.physics_hz,
            rate_policy=info.rate_policy,
        )
        assert result.due_tick_offsets == (0, 97)
    finally:
        asyncio.run(broker.revoke("reader", "test teardown"))
