from __future__ import annotations

import asyncio
import contextvars
import pickle
import threading
import time

import pytest

from fastsim.api.output import RunOutputCommitReceipt
from fastsim.api.recording import (
    FinalizerRegistrationError,
    FinalizerRegistrationRequest,
    FinalizerResult,
    FinalizerResultError,
    RunCompletionConflictError,
    RunCompletionRequest,
    RunLifecycleContractError,
    RunTerminalPolicy,
    TerminalSemanticCut,
)
from fastsim.application.terminal import RunTerminalCoordinator


class _ActiveToken:
    def __init__(self) -> None:
        self.active = True

    def require_active(self, service_id: str) -> None:
        assert service_id == "fastsim.run.lifecycle@1"
        if not self.active:
            raise RuntimeError("revoked")


def _coordinator(schedule_winner, *, policy: RunTerminalPolicy | None = None) -> RunTerminalCoordinator:
    return RunTerminalCoordinator(
        run_id="run-terminal",
        plan_digest="a" * 64,
        policy=RunTerminalPolicy() if policy is None else policy,
        schedule_winner=schedule_winner,
    )


def test_completion_admission_is_thread_safe_idempotent_and_scheduled_in_clean_context() -> None:
    async def scenario() -> None:
        leaked = contextvars.ContextVar("plugin-secret", default="clean")
        scheduled: list[str] = []
        coordinator = _coordinator(lambda: scheduled.append(leaked.get()))
        barrier = threading.Barrier(12)
        receipts = []
        failures: list[BaseException] = []
        lock = threading.Lock()

        def submit(index: int) -> None:
            try:
                leaked.set(f"secret-{index}")
                barrier.wait(1.0)
                receipt = coordinator.request_completion(
                    f"producer-{index}",
                    RunCompletionRequest(f"request-{index}", "succeeded", "TASK_COMPLETED"),
                )
                with lock:
                    receipts.append(receipt)
            except BaseException as error:
                with lock:
                    failures.append(error)

        threads = [threading.Thread(target=submit, args=(index,)) for index in range(12)]
        for thread in threads:
            thread.start()
        for thread in threads:
            thread.join(2.0)
        await asyncio.sleep(0)

        assert not failures
        assert len(receipts) == 12
        assert sum(receipt.won for receipt in receipts) == 1
        assert sorted(receipt.completion_sequence for receipt in receipts) == list(range(1, 13))
        winner_receipt = next(receipt for receipt in receipts if receipt.won)
        assert all(
            receipt.winning_instance == winner_receipt.requester_instance
            and receipt.winning_sequence == winner_receipt.completion_sequence
            for receipt in receipts
        )
        assert scheduled == ["clean"]

        exact = RunCompletionRequest("retry", "failed", "SOURCE_FAILED", {"code": 3})
        first = coordinator.request_completion("later", exact)
        assert coordinator.request_completion("later", exact) is first
        with pytest.raises(RunCompletionConflictError, match="different immutable content"):
            coordinator.request_completion(
                "later",
                RunCompletionRequest("retry", "cancelled", "SOURCE_CANCELLED", {"code": 4}),
            )
        assert coordinator.fatal_reason == "COMPLETION_IDEMPOTENCY_CONFLICT"

    asyncio.run(scenario())


def test_finalizer_capability_scope_budget_idempotency_and_outcome_precedence() -> None:
    async def scenario() -> None:
        coordinator = _coordinator(
            lambda: None,
            policy=RunTerminalPolicy(global_deadline_s=10, per_consumer_cap_s=4, cleanup_reserve_s=2),
        )
        token = _ActiveToken()
        request = FinalizerRegistrationRequest("primary", True, 8)
        handle = coordinator.register_finalizer(
            "record",
            "data_consumer",
            request,
            token=token,
            service_id="fastsim.run.lifecycle@1",
        )
        assert (
            coordinator.register_finalizer(
                "record",
                "data_consumer",
                request,
                token=token,
                service_id="fastsim.run.lifecycle@1",
            )
            is handle
        )
        with pytest.raises(TypeError, match="cannot be pickled"):
            pickle.dumps(handle)
        with pytest.raises(FinalizerResultError, match="not active"):
            handle.complete(FinalizerResult("primary", "succeeded", "OUTPUT_COMMITTED"))
        with pytest.raises(FinalizerRegistrationError, match="only data_consumer"):
            coordinator.register_finalizer(
                "ui",
                "interface",
                FinalizerRegistrationRequest("ui", False, 1),
                token=token,
                service_id="fastsim.run.lifecycle@1",
            )

        before = time.monotonic()
        deadline = coordinator.begin_terminal()
        assert before + 9.9 <= deadline <= time.monotonic() + 10.0
        coordinator.activate_finalizers()
        assert handle.effective_timeout_s == 4.0
        coordinator.close_registration()
        with pytest.raises(FinalizerRegistrationError, match="during plugin prepare"):
            coordinator.register_finalizer(
                "late",
                "data_consumer",
                FinalizerRegistrationRequest("late", False, 1),
                token=token,
                service_id="fastsim.run.lifecycle@1",
            )

        output = RunOutputCommitReceipt(
            run_id="run-terminal",
            plugin_instance="record",
            transaction_id="tx-1",
            logical_name="run.fsr",
            format="fastsim-recording/1",
            bytes_written=7,
            integrity="sha256",
            sha256="b" * 64,
            committed_monotonic_ns=1,
        )
        result = FinalizerResult(
            "primary",
            "succeeded",
            "OUTPUT_COMMITTED",
            output_commit_receipts=(output,),
        )
        receipt = handle.complete(result)
        assert handle.complete(result) is receipt
        conflicting = FinalizerResult("primary", "failed", "WRITE_FAILED")
        with pytest.raises(FinalizerResultError, match="conflicting results"):
            handle.complete(conflicting)
        assert coordinator.snapshot().finalizers[0].result is result
        assert coordinator.fatal_reason == "FINALIZER_RESULT_CONFLICT"

        coordinator.set_terminal_cut(TerminalSemanticCut("run-terminal", 0, 1, 0, 0, 0))
        outcome = coordinator.finalize_outcome()
        assert outcome.outcome.value == "failed"
        assert outcome.reason_code == "FINALIZER_RESULT_CONFLICT"
        assert outcome.source == "runtime_core"
        assert coordinator.finalize_outcome() is outcome

        token.active = False
        with pytest.raises(RuntimeError, match="revoked"):
            _ = handle.effective_timeout_s

    asyncio.run(scenario())


def test_required_and_optional_finalizer_failures_have_frozen_precedence() -> None:
    async def scenario() -> None:
        required = _coordinator(lambda: None)
        token = _ActiveToken()
        required.register_finalizer(
            "record",
            "data_consumer",
            FinalizerRegistrationRequest("primary", True, 1),
            token=token,
            service_id="fastsim.run.lifecycle@1",
        )
        required.request_completion(
            "mission",
            RunCompletionRequest("done", "succeeded", "TASK_COMPLETED"),
        )
        required.begin_terminal()
        required.activate_finalizers()
        required.synthesize_unfinished("record", "FINALIZER_TIMEOUT")
        fatal = required.finalize_outcome()
        assert fatal.outcome.value == "failed"
        assert fatal.source == "required_finalizer"
        assert fatal.required_finalizer_failures == ("record/primary",)

        optional = _coordinator(lambda: None)
        optional.register_finalizer(
            "post",
            "data_consumer",
            FinalizerRegistrationRequest("video", False, 1),
            token=token,
            service_id="fastsim.run.lifecycle@1",
        )
        optional.request_completion(
            "mission",
            RunCompletionRequest("done", "succeeded", "TASK_COMPLETED"),
        )
        optional.begin_terminal()
        optional.activate_finalizers()
        optional.synthesize_unfinished("post", "FINALIZER_STOP_FAILED")
        degraded = optional.finalize_outcome()
        assert degraded.outcome.value == "succeeded"
        assert degraded.degraded
        assert degraded.optional_finalizer_failures == ("post/video",)

    asyncio.run(scenario())


def test_completion_admission_is_closed_once_terminal_protocol_has_started_without_a_winner() -> None:
    async def scenario() -> None:
        coordinator = _coordinator(lambda: None)
        coordinator.begin_terminal()

        with pytest.raises(RunLifecycleContractError, match="completion admission is closed"):
            coordinator.request_completion(
                "late-producer",
                RunCompletionRequest("late", "succeeded", "TOO_LATE"),
            )

        assert coordinator.winner is None

    asyncio.run(scenario())
