from __future__ import annotations

import asyncio
import time
from types import SimpleNamespace

import pytest

from fastsim.api.recording import FinalizerRegistrationRequest, RunTerminalPolicy
from fastsim.application.composition import CompositionRoot
from fastsim.application.terminal import RunTerminalCoordinator
from fastsim.control.tickets import ControlRequest
from fastsim.runtime import RuntimeState


@pytest.mark.parametrize("budget", [0.2, 10.0])
def test_prepared_terminal_boundary_and_finalizers_receive_short_caller_budget(budget: float) -> None:
    async def scenario() -> None:
        policy = RunTerminalPolicy()
        coordinator = RunTerminalCoordinator(
            run_id="short-close", plan_digest="a" * 64, policy=policy, schedule_winner=lambda: None,
        )
        coordinator.register_finalizer(
            "record", "data_consumer", FinalizerRegistrationRequest("record", True, 60),
            token=SimpleNamespace(require_active=lambda service_id: None), service_id="fastsim.run.lifecycle@1",
        )
        before = time.monotonic()
        deadline = coordinator.begin_terminal(budget)
        root = CompositionRoot.__new__(CompositionRoot)
        root._terminal_policy = policy
        root._terminal_coordinator = coordinator
        request, future = ControlRequest.pending()
        receipt = SimpleNamespace(generation=1, sim_tick=0, sim_time_s=0)
        asyncio.get_running_loop().call_later(
            0.01, future.set_result, SimpleNamespace(result=lambda timeout: receipt),
        )
        root._bundle = SimpleNamespace(
            runtime=SimpleNamespace(state=RuntimeState.READY, committed_tick=receipt),
            control=SimpleNamespace(request_completion_boundary=lambda: request),
        )
        assert await root._settle_control_completion_boundary(deadline) is receipt
        coordinator.activate_finalizers()
        usable = coordinator.finalizer_timeouts_by_instance()["record"]
        assert 0 < usable < budget
        assert before + budget <= deadline <= time.monotonic() + budget
        assert coordinator.begin_terminal(900) == deadline
        assert coordinator.cleanup_reserve_s == pytest.approx(
            policy.cleanup_reserve_s * budget / policy.global_deadline_s
        )

    asyncio.run(scenario())
