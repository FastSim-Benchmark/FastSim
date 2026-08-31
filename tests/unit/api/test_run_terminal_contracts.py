from __future__ import annotations

import math

import pytest

from fastsim.api.recording import (
    FinalizerCompletionReceipt,
    FinalizerRegistrationRequest,
    FinalizerResult,
    FinalizerSnapshot,
    RunCompletionReceipt,
    RunCompletionRequest,
    RunCompletionSnapshot,
    RunCompletionWinner,
    RunFinalOutcome,
    RunTerminalPolicy,
    TerminalSemanticCut,
)
from fastsim.plan.immutable import PortableValueError


def test_terminal_contracts_normalize_only_portable_immutable_values() -> None:
    request = RunCompletionRequest("done", "succeeded", "TASK_COMPLETED", {"episodes": [1, 2]})
    winner = RunCompletionWinner(
        "done",
        "mission",
        1,
        "succeeded",
        "TASK_COMPLETED",
        {"episodes": [1, 2]},
    )
    finalizer = FinalizerResult("record", "succeeded", "OUTPUT_COMMITTED", {"bytes": 7})
    snapshot = FinalizerSnapshot("record", "recorder", True, 10, 3.5, True, finalizer)
    cut = TerminalSemanticCut("run-1", 0, 4, 0, 0, 1)
    outcome = RunFinalOutcome(
        "succeeded",
        "TASK_COMPLETED",
        "completed",
        False,
        "completion_request",
    )
    completion = RunCompletionSnapshot("terminal", winner, (snapshot,), cut, outcome)

    assert request.outcome.value == "succeeded"
    assert request.summary["episodes"] == (1, 2)
    assert winner.summary["episodes"] == (1, 2)
    assert finalizer.summary["bytes"] == 7
    assert completion.final_outcome is outcome
    # Zero is the explicit no-ordered-capture sentinel.  The lifecycle marker
    # itself always has a positive source sequence.
    assert cut.record_sequence == 0
    assert cut.lifecycle_sequence == 4
    assert cut.fluid_audit_sequence == 0


@pytest.mark.parametrize(
    "factory",
    (
        lambda: RunCompletionRequest("done", True, "DONE", {}),
        lambda: RunCompletionRequest("done", "succeeded", "not_upper", {}),
        lambda: RunCompletionRequest("done", "succeeded", "DONE", {"bad": math.nan}),
        lambda: RunCompletionReceipt("done", "source", 1, 1, "source", 1),
        lambda: RunCompletionReceipt("done", "source", 2, False, "source", None),
        lambda: RunCompletionReceipt("done", "source", 2, False, None, None),
        lambda: RunCompletionReceipt("done", "source", 2, False, "winner", 2),
        lambda: RunCompletionWinner("done", "source", True, "succeeded", "DONE", {}),
        lambda: FinalizerRegistrationRequest("record", 1, 1.0),
        lambda: FinalizerCompletionReceipt("record", "recorder", True),
        lambda: FinalizerCompletionReceipt("record", "recorder", 1, accepted=False),
        lambda: FinalizerSnapshot("record", "recorder", True, 1.0, 2.0, False, None),
        lambda: FinalizerSnapshot(
            "record",
            "recorder",
            True,
            1.0,
            1.0,
            False,
            FinalizerResult("record", "succeeded", "DONE"),
        ),
        lambda: TerminalSemanticCut("run", 0, 0, 0, 0, 0),
        lambda: TerminalSemanticCut("run", False, 1, 0, 0, 0),
        lambda: TerminalSemanticCut("run", 0, 1, 0, 0, 0, fluid_audit_sequence=False),
        lambda: RunFinalOutcome("succeeded", "DONE", "failed", False, "completion_request"),
        lambda: RunFinalOutcome("failed", "FAILED", "failed", False, "required_finalizer"),
        lambda: RunFinalOutcome("succeeded", "DONE", "completed", True, "completion_request"),
        lambda: RunCompletionSnapshot(
            "open", None, (), None, RunFinalOutcome("cancelled", "STOPPED", "runtime_stopped", False, "user_api")
        ),
        lambda: RunCompletionSnapshot("terminal", None, (), None, None),
        lambda: RunTerminalPolicy(global_deadline_s=True),
        lambda: RunTerminalPolicy(global_deadline_s=10, cleanup_reserve_s=10),
    ),
)
def test_terminal_contracts_reject_hostile_and_cross_field_invalid_values(factory) -> None:
    with pytest.raises((TypeError, ValueError, PortableValueError)):
        factory()


def test_terminal_contract_schema_values_are_fixed_by_construction() -> None:
    assert RunCompletionRequest("done", "succeeded", "DONE").schema == "fastsim-run-completion-request/1"
    assert FinalizerResult("record", "succeeded", "DONE").schema == "fastsim-plugin-finalizer-result/1"
    assert TerminalSemanticCut("run", 0, 1, 0, 0, 0).schema == "fastsim-terminal-semantic-cut/1"
    assert TerminalSemanticCut("run", 0, 1, 0, 0, 0, fluid_audit_sequence=7).fluid_audit_sequence == 7
