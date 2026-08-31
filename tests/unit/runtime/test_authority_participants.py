from __future__ import annotations

import gc
import os
import queue
import threading
import time
from dataclasses import fields

import pytest

import fastsim.runtime as runtime_api
from fastsim.runtime import (
    AuthorityParticipantExecutionError,
    AuthorityParticipantRegistrationError,
    BackendTick,
    RuntimeEventKind,
    RuntimeFailedError,
    RuntimeGenerationChangedError,
    RuntimeKernel,
    RuntimeOptions,
    RuntimeState,
    TicketCancelledError,
)
from fastsim.runtime.participants import (
    AuthorityGenerationEnding,
    AuthorityGenerationEndReason,
    AuthorityGenerationStarted,
    AuthorityParticipantClose,
    AuthorityParticipantSpec,
    AuthorityPostCommitDirective,
    AuthorityPrepareContext,
    AuthorityStepMode,
    AuthorityTickCommit,
    AuthorityTickStart,
)

from .test_runtime_kernel import FakeBackend, RecordCommand, plan


class RecordingParticipant:
    def __init__(
        self,
        label: str,
        trace: list[str],
        *,
        fail_phases: set[str] | None = None,
        pause_at_tick: int | None = None,
    ):
        self.label = label
        self.trace = trace
        self.fail_phases = set() if fail_phases is None else fail_phases
        self.pause_at_tick = pause_at_tick
        self.thread_ids: list[int] = []
        self.prepare_contexts: list[AuthorityPrepareContext] = []
        self.generation_starts: list[AuthorityGenerationStarted] = []
        self.tick_starts: list[AuthorityTickStart] = []
        self.tick_commits: list[AuthorityTickCommit] = []
        self.generation_ends: list[AuthorityGenerationEnding] = []
        self.close_contexts: list[AuthorityParticipantClose] = []

    def _record(self, phase: str, value: str) -> None:
        self.thread_ids.append(threading.get_ident())
        self.trace.append(value)
        if phase in self.fail_phases:
            raise RuntimeError(f"{self.label} failed during {phase}")

    def prepare(self, context: AuthorityPrepareContext) -> None:
        self.prepare_contexts.append(context)
        self._record("prepare", f"{self.label}.prepare")

    def generation_started(self, context: AuthorityGenerationStarted) -> None:
        self.generation_starts.append(context)
        self._record(
            "generation_started",
            f"{self.label}.start:{context.runtime.generation}:{context.reason.value}",
        )

    def before_physics(self, context: AuthorityTickStart) -> None:
        self.tick_starts.append(context)
        self._record(
            "before_physics",
            f"{self.label}.pre:{context.runtime.generation}:{context.next_tick}:{context.mode.value}",
        )

    def after_commit(self, context: AuthorityTickCommit) -> AuthorityPostCommitDirective | None:
        self.tick_commits.append(context)
        self._record(
            "after_commit",
            f"{self.label}.post:{context.runtime.generation}:{context.runtime.tick}",
        )
        if self.pause_at_tick == context.runtime.tick:
            return AuthorityPostCommitDirective.PAUSE
        return None

    def generation_ending(self, context: AuthorityGenerationEnding) -> None:
        self.generation_ends.append(context)
        self._record(
            "generation_ending",
            f"{self.label}.end:{context.runtime.generation}:{context.reason.value}",
        )

    def close(self, context: AuthorityParticipantClose) -> None:
        self.close_contexts.append(context)
        self._record("close", f"{self.label}.close:{context.reason.value}")


class TraceBackend(FakeBackend):
    def __init__(self, trace: list[str], **kwargs):
        super().__init__(**kwargs)
        self.trace = trace

    def prepare(self, plan: object, *, seed: int) -> BackendTick:
        self.trace.append("backend.prepare")
        return super().prepare(plan, seed=seed)

    def reset(self, *, seed: int) -> BackendTick:
        self.trace.append("backend.reset")
        return super().reset(seed=seed)

    def step(self) -> BackendTick:
        self.trace.append(f"backend.step:{self.tick + 1}")
        return super().step()

    def close(self) -> None:
        self.trace.append("backend.close")
        super().close()


class BlockingEachStepBackend(TraceBackend):
    def __init__(self, trace: list[str]):
        super().__init__(trace)
        self.step_entries: queue.Queue[int] = queue.Queue()
        self.step_permits = threading.Semaphore(0)

    def step(self) -> BackendTick:
        self._record_thread()
        next_tick = self.tick + 1
        self.trace.append(f"backend.step:{next_tick}")
        self.step_entries.put(next_tick)
        if not self.step_permits.acquire(timeout=2.0):
            raise TimeoutError("test did not release the per-step backend gate")
        self.tick = next_tick
        self.sim_time += self.dt
        return BackendTick(self.tick, self.sim_time)


def participant_spec(
    participant_id: str,
    order: int,
    participant: RecordingParticipant,
) -> AuthorityParticipantSpec:
    return AuthorityParticipantSpec(participant_id, order, participant)


def runtime_for(
    backend: FakeBackend,
    participants: tuple[AuthorityParticipantSpec, ...],
    *,
    pacing: float = 0.0,
) -> RuntimeKernel:
    return RuntimeKernel(
        plan(dt=backend.dt),
        backend,
        options=RuntimeOptions(step_pacing_seconds=pacing),
        authority_participants=participants,
    )


def wait_for_state(runtime: RuntimeKernel, state: RuntimeState, timeout: float = 1.0) -> None:
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        if runtime.state is state:
            return
        time.sleep(0.0005)
    raise TimeoutError(f"runtime did not reach {state.value}; current state is {runtime.state.value}")


def pause_and_reset_to_tick_zero(runtime: RuntimeKernel) -> None:
    runtime.start(timeout=1)
    if runtime.state is RuntimeState.RUNNING:
        runtime.pause(timeout=1)
    runtime.reset(timeout=1)
    assert runtime.state is RuntimeState.PAUSED
    assert runtime.snapshot.tick == 0


def test_start_paused_render_frames_commit_non_contiguous_source_clock_without_physics() -> None:
    trace: list[str] = []
    backend = TraceBackend(trace)
    participant = RecordingParticipant("observer", trace)
    runtime = RuntimeKernel(
        plan(dt=backend.dt),
        backend,
        authority_participants=(participant_spec("observer", 10, participant),),
        start_paused=True,
    )
    runtime.prepare(timeout=1)
    started = runtime.start(timeout=1)
    assert started.state is RuntimeState.PAUSED
    assert backend.tick == 0

    assert runtime.submit_render_frame(
        RecordCommand(2),
        source_tick=2,
        source_sim_time_seconds=2.0 / 60.0,
    ).result(1) == 2
    assert runtime.submit_render_frame(
        RecordCommand(4),
        source_tick=4,
        source_sim_time_seconds=4.0 / 60.0,
    ).result(1) == 4

    assert runtime.snapshot.tick == 4
    assert backend.tick == 0
    assert not any(item.startswith("backend.step") for item in trace)
    assert participant.tick_starts == []
    assert [item.start.mode for item in participant.tick_commits] == [
        AuthorityStepMode.RENDER_FRAME,
        AuthorityStepMode.RENDER_FRAME,
    ]
    runtime.close(timeout=1)


def test_participant_contracts_are_public_and_contexts_expose_no_backend_or_kernel() -> None:
    public_names = {
        "AuthorityCloseReason",
        "AuthorityGenerationEnding",
        "AuthorityGenerationEndReason",
        "AuthorityGenerationStarted",
        "AuthorityGenerationStartReason",
        "AuthorityParticipantClose",
        "AuthorityParticipantError",
        "AuthorityParticipantExecutionError",
        "AuthorityParticipantRegistrationError",
        "AuthorityParticipantSpec",
        "AuthorityPostCommitDirective",
        "AuthorityPrepareContext",
        "AuthorityStepMode",
        "AuthorityTickCommit",
        "AuthorityTickParticipant",
        "AuthorityTickStart",
    }
    assert public_names <= set(runtime_api.__all__)
    assert all(hasattr(runtime_api, name) for name in public_names)
    context_types = (
        AuthorityPrepareContext,
        AuthorityGenerationStarted,
        AuthorityGenerationEnding,
        AuthorityTickStart,
        AuthorityTickCommit,
        AuthorityParticipantClose,
    )
    for context_type in context_types:
        names = {field.name for field in fields(context_type)}
        assert "backend" not in names
        assert "kernel" not in names


def test_constructor_seals_sorted_unique_participants_and_copies_the_input() -> None:
    trace: list[str] = []
    late = RecordingParticipant("late", trace)
    early = RecordingParticipant("early", trace)
    supplied = [participant_spec("late", 20, late), participant_spec("early", 10, early)]
    runtime = RuntimeKernel(plan(), FakeBackend(), authority_participants=supplied)
    supplied.clear()
    assert runtime.authority_participant_ids == ("early", "late")
    runtime.close()
    assert trace == []

    participant = RecordingParticipant("one", [])
    with pytest.raises(AuthorityParticipantRegistrationError, match="duplicate authority participant IDs"):
        RuntimeKernel(
            plan(),
            FakeBackend(),
            authority_participants=(
                participant_spec("same", 1, participant),
                participant_spec("same", 2, RecordingParticipant("two", [])),
            ),
        )
    with pytest.raises(AuthorityParticipantRegistrationError, match="duplicate authority participant orders"):
        RuntimeKernel(
            plan(),
            FakeBackend(),
            authority_participants=(
                participant_spec("one", 1, participant),
                participant_spec("two", 1, RecordingParticipant("two", [])),
            ),
        )
    with pytest.raises(AuthorityParticipantRegistrationError, match="does not implement"):
        AuthorityParticipantSpec("invalid", 1, object())  # type: ignore[arg-type]


def test_lifecycle_order_is_forward_for_start_and_reverse_for_end_and_close() -> None:
    trace: list[str] = []
    backend = TraceBackend(trace)
    first = RecordingParticipant("first", trace)
    second = RecordingParticipant("second", trace)
    runtime = runtime_for(
        backend,
        (participant_spec("second", 20, second), participant_spec("first", 10, first)),
    )

    runtime.prepare(timeout=1)
    assert trace == [
        "backend.prepare",
        "first.prepare",
        "second.prepare",
        "first.start:1:initial",
        "second.start:1:initial",
    ]

    runtime.reset(timeout=1)
    assert trace[-5:] == [
        "second.end:1:reset",
        "first.end:1:reset",
        "backend.reset",
        "first.start:2:reset",
        "second.start:2:reset",
    ]

    runtime.close(timeout=1)
    assert trace[-5:] == [
        "second.end:2:close",
        "first.end:2:close",
        "second.close:close",
        "first.close:close",
        "backend.close",
    ]
    authority = runtime.authority_thread_id
    assert authority is not None
    assert set(first.thread_ids + second.thread_ids + backend.thread_ids) == {authority}
    assert backend.close_count == 1


def test_prepare_partial_failure_closes_entered_participants_in_reverse_exactly_once() -> None:
    trace: list[str] = []
    backend = TraceBackend(trace)
    first = RecordingParticipant("first", trace)
    failing = RecordingParticipant("failing", trace, fail_phases={"prepare"})
    never_entered = RecordingParticipant("never", trace)
    runtime = runtime_for(
        backend,
        (
            participant_spec("first", 10, first),
            participant_spec("failing", 20, failing),
            participant_spec("never", 30, never_entered),
        ),
    )

    with pytest.raises(AuthorityParticipantExecutionError) as captured:
        runtime.prepare(timeout=1)
    assert (captured.value.participant_id, captured.value.phase) == ("failing", "prepare")
    runtime.wait_until_terminated(timeout=1)
    assert runtime.state is RuntimeState.FAILED
    assert trace == [
        "backend.prepare",
        "first.prepare",
        "failing.prepare",
        "failing.close:failure",
        "first.close:failure",
        "backend.close",
    ]
    assert never_entered.thread_ids == []
    runtime.close(timeout=1)
    assert backend.close_count == 1
    assert trace.count("failing.close:failure") == 1


def test_generation_start_partial_failure_unwinds_entered_generation_then_all_prepared() -> None:
    trace: list[str] = []
    backend = TraceBackend(trace)
    first = RecordingParticipant("first", trace)
    failing = RecordingParticipant("failing", trace, fail_phases={"generation_started"})
    prepared_only = RecordingParticipant("prepared_only", trace)
    runtime = runtime_for(
        backend,
        (
            participant_spec("first", 10, first),
            participant_spec("failing", 20, failing),
            participant_spec("prepared_only", 30, prepared_only),
        ),
    )

    with pytest.raises(AuthorityParticipantExecutionError) as captured:
        runtime.prepare(timeout=1)
    assert (captured.value.participant_id, captured.value.phase) == ("failing", "generation_started")
    runtime.wait_until_terminated(timeout=1)
    assert trace[-6:] == [
        "failing.end:1:failure",
        "first.end:1:failure",
        "prepared_only.close:failure",
        "failing.close:failure",
        "first.close:failure",
        "backend.close",
    ]
    assert prepared_only.generation_starts == []
    assert len(first.generation_ends) == len(failing.generation_ends) == 1
    runtime.close(timeout=1)


def test_tick_hooks_wrap_physics_and_receive_the_actual_same_tick_snapshots() -> None:
    trace: list[str] = []
    backend = TraceBackend(trace)
    first = RecordingParticipant("first", trace)
    second = RecordingParticipant("second", trace)
    runtime = runtime_for(
        backend,
        (participant_spec("first", 10, first), participant_spec("second", 20, second)),
        pacing=0.001,
    )
    runtime.prepare(timeout=1)
    pause_and_reset_to_tick_zero(runtime)
    trace.clear()
    first.tick_starts.clear()
    first.tick_commits.clear()
    second.tick_starts.clear()
    second.tick_commits.clear()

    stepped = runtime.single_step(timeout=1)
    assert stepped.tick == 1
    assert trace == [
        "first.pre:2:1:single_step",
        "second.pre:2:1:single_step",
        "backend.step:1",
        "first.post:2:1",
        "second.post:2:1",
    ]
    start = first.tick_starts[0]
    commit = first.tick_commits[0]
    assert start.mode is AuthorityStepMode.SINGLE_STEP
    assert (start.runtime.tick, start.world_state.sim_tick, start.observation.sim_tick) == (0, 0, 0)
    assert (commit.runtime.tick, commit.world_state.sim_tick, commit.observation.sim_tick) == (1, 1, 1)
    assert commit.world_state is runtime.world_state.snapshot(1, generation=2)
    assert commit.observation is runtime.observations.snapshot(1, generation=2)
    assert commit.world_state.captured_monotonic_ns == commit.observation.captured_monotonic_ns
    runtime.close(timeout=1)


def test_before_physics_failure_never_steps_backend_and_cleans_every_participant() -> None:
    trace: list[str] = []
    backend = TraceBackend(trace)
    first = RecordingParticipant("first", trace)
    failing = RecordingParticipant("failing", trace)
    runtime = runtime_for(
        backend,
        (participant_spec("first", 10, first), participant_spec("failing", 20, failing)),
        pacing=0.001,
    )
    runtime.prepare(timeout=1)
    pause_and_reset_to_tick_zero(runtime)
    trace.clear()
    first.tick_commits.clear()
    failing.tick_commits.clear()
    failing.fail_phases.add("before_physics")

    with pytest.raises(AuthorityParticipantExecutionError) as captured:
        runtime.single_step(timeout=1)
    assert captured.value.phase == "before_physics"
    runtime.wait_until_terminated(timeout=1)
    assert runtime.state is RuntimeState.FAILED
    assert runtime.snapshot.tick == 0
    assert backend.tick == 0
    assert not any(item.startswith("backend.step") for item in trace)
    assert first.tick_commits == [] and failing.tick_commits == []
    assert first.close_contexts[-1].reason.value == "failure"
    assert failing.close_contexts[-1].reason.value == "failure"
    runtime.close(timeout=1)
    assert backend.close_count == 1


def test_after_commit_failure_preserves_committed_tick_then_fails_and_closes() -> None:
    trace: list[str] = []
    backend = TraceBackend(trace)
    first = RecordingParticipant("first", trace)
    failing = RecordingParticipant("failing", trace)
    runtime = runtime_for(
        backend,
        (participant_spec("first", 10, first), participant_spec("failing", 20, failing)),
        pacing=0.001,
    )
    runtime.prepare(timeout=1)
    pause_and_reset_to_tick_zero(runtime)
    trace.clear()
    first.tick_commits.clear()
    failing.tick_commits.clear()
    failing.fail_phases.add("after_commit")

    with pytest.raises(AuthorityParticipantExecutionError) as captured:
        runtime.single_step(timeout=1)
    assert captured.value.phase == "after_commit"
    runtime.wait_until_terminated(timeout=1)
    assert runtime.state is RuntimeState.FAILED
    assert (runtime.snapshot.tick, backend.tick) == (1, 1)
    assert runtime.world_state.latest_snapshot().sim_tick == 1
    assert runtime.observations.latest_snapshot().sim_tick == 1
    assert "backend.step:1" in trace
    assert "first.post:2:1" in trace and "failing.post:2:1" in trace
    failed_events = [event for event in runtime.event_history if event.kind is RuntimeEventKind.PARTICIPANT_FAILED]
    assert failed_events[-1].details["phase"] == "after_commit"
    runtime.close(timeout=1)
    assert backend.close_count == 1


def test_post_commit_pause_directive_stops_zero_pacing_without_one_extra_tick() -> None:
    trace: list[str] = []
    backend = TraceBackend(trace)
    participant = RecordingParticipant("driver", trace, pause_at_tick=50)
    runtime = runtime_for(
        backend,
        (participant_spec("control", 100, participant),),
        pacing=0.0,
    )
    runtime.prepare(timeout=1)
    runtime.start(timeout=1)
    wait_for_state(runtime, RuntimeState.PAUSED)

    assert runtime.snapshot.tick == 50
    assert backend.tick == 50
    assert [context.next_tick for context in participant.tick_starts] == list(range(1, 51))
    assert [context.runtime.tick for context in participant.tick_commits] == list(range(1, 51))
    time.sleep(0.01)
    assert (runtime.snapshot.tick, backend.tick) == (50, 50)
    paused = [event for event in runtime.event_history if event.kind is RuntimeEventKind.PAUSED]
    assert paused[-1].details == {
        "reason": "authority_participant",
        "participant_ids": ("control",),
    }
    runtime.close(timeout=1)


def test_paused_runtime_runs_no_tick_hook_and_single_step_runs_exactly_one() -> None:
    trace: list[str] = []
    backend = TraceBackend(trace)
    participant = RecordingParticipant("driver", trace, pause_at_tick=1)
    runtime = runtime_for(
        backend,
        (participant_spec("control", 100, participant),),
        pacing=0.0,
    )
    runtime.prepare(timeout=1)
    runtime.start(timeout=1)
    wait_for_state(runtime, RuntimeState.PAUSED)
    before_count = len(participant.tick_starts)

    mutation = runtime.submit_authority(RecordCommand(7))
    assert mutation.result(timeout=1) == 7
    time.sleep(0.005)
    assert len(participant.tick_starts) == before_count
    assert backend.tick == 1

    participant.pause_at_tick = 2
    stepped = runtime.single_step(timeout=1)
    assert (stepped.state, stepped.tick) == (RuntimeState.PAUSED, 2)
    assert len(participant.tick_starts) == before_count + 1
    assert participant.tick_starts[-1].mode is AuthorityStepMode.SINGLE_STEP
    time.sleep(0.005)
    assert backend.tick == 2
    runtime.close(timeout=1)


def test_reset_rejects_pending_and_cancelled_mutations_before_reverse_generation_end() -> None:
    trace: list[str] = []
    backend = BlockingEachStepBackend(trace)
    participant = RecordingParticipant("driver", trace)
    runtime = runtime_for(
        backend,
        (participant_spec("control", 100, participant),),
        pacing=0.0,
    )
    runtime.prepare(timeout=1)
    runtime.start(timeout=1)
    assert backend.step_entries.get(timeout=1) == 1

    cancelled = runtime.submit_authority(RecordCommand(7))
    assert cancelled.cancel()
    stale = runtime.submit_authority(RecordCommand(8))
    reset = runtime.request_reset()
    backend.step_permits.release()
    assert reset.result(timeout=1).generation == 2
    with pytest.raises(TicketCancelledError):
        cancelled.result(timeout=1)
    with pytest.raises(RuntimeGenerationChangedError):
        stale.result(timeout=1)
    assert backend.command_order == []

    assert backend.step_entries.get(timeout=1) == 1
    pause = runtime.request_pause()
    backend.step_permits.release()
    assert pause.result(timeout=1).state is RuntimeState.PAUSED
    end_index = trace.index("driver.end:1:reset")
    reset_index = trace.index("backend.reset")
    start_index = trace.index("driver.start:2:reset")
    assert end_index < reset_index < start_index
    assert participant.generation_ends[0].reason is AuthorityGenerationEndReason.RESET
    assert participant.generation_starts[-1].runtime.tick == 0
    runtime.close(timeout=1)


def test_nonretryable_participant_cleanup_failure_is_latched_without_false_closed() -> None:
    trace: list[str] = []
    backend = TraceBackend(trace)
    first = RecordingParticipant("first", trace)
    failing = RecordingParticipant(
        "failing",
        trace,
        fail_phases={"generation_ending", "close"},
    )
    runtime = runtime_for(
        backend,
        (participant_spec("first", 10, first), participant_spec("failing", 20, failing)),
    )
    runtime.prepare(timeout=1)

    with pytest.raises(AuthorityParticipantExecutionError) as captured:
        runtime.close(timeout=1)
    assert captured.value.phase == "generation_ending"
    assert runtime.state is RuntimeState.FAILED
    assert trace[-5:] == [
        "failing.end:1:close",
        "first.end:1:close",
        "failing.close:close",
        "first.close:close",
        "backend.close",
    ]
    assert backend.close_count == 1
    assert len(failing.close_contexts) == len(first.close_contexts) == 1
    with pytest.raises(RuntimeFailedError, match="cleanup is incomplete") as retry:
        runtime.close(timeout=1)
    assert isinstance(retry.value.__cause__, AuthorityParticipantExecutionError)
    assert runtime.state is RuntimeState.FAILED
    assert backend.close_count == 1
    assert len(failing.close_contexts) == len(first.close_contexts) == 1
    assert not runtime.authority_thread_alive
    terminal = [
        event
        for event in runtime.event_history
        if event.kind is RuntimeEventKind.FAILED and event.details.get("operation") == "cleanup.non_retryable"
    ]
    assert [event.details["stage"] for event in terminal] == [
        "participant.generation_ending",
        "participant.close",
    ]


class FileDescriptorParticipant(RecordingParticipant):
    def __init__(self, label: str, trace: list[str]):
        super().__init__(label, trace)
        self.descriptors: tuple[int, int] | None = None

    def prepare(self, context: AuthorityPrepareContext) -> None:
        self.descriptors = os.pipe()
        super().prepare(context)

    def close(self, context: AuthorityParticipantClose) -> None:
        descriptors, self.descriptors = self.descriptors, None
        if descriptors is not None:
            for descriptor in descriptors:
                os.close(descriptor)
        super().close(context)


def test_hundred_participant_lifecycle_cycles_restore_fd_and_thread_baselines() -> None:
    prefix = "phase04-participant-resource-"
    before_fds = len(tuple(os.scandir("/proc/self/fd")))
    before_threads = {
        thread.name for thread in threading.enumerate() if not thread.daemon and thread.name.startswith(prefix)
    }
    for index in range(100):
        trace: list[str] = []
        participant = FileDescriptorParticipant("resource", trace)
        backend = FakeBackend()
        runtime = RuntimeKernel(
            plan(seed=index),
            backend,
            options=RuntimeOptions(step_pacing_seconds=0.0),
            thread_name=f"{prefix}{index}",
            authority_participants=(participant_spec("resource", 10, participant),),
        )
        runtime.prepare(timeout=1)
        runtime.close(timeout=1)
        assert participant.descriptors is None
        assert len(participant.prepare_contexts) == len(participant.close_contexts) == 1
        assert backend.close_count == 1
        assert not runtime.authority_thread_alive
    gc.collect()
    after_fds = len(tuple(os.scandir("/proc/self/fd")))
    after_threads = {
        thread.name for thread in threading.enumerate() if not thread.daemon and thread.name.startswith(prefix)
    }
    assert after_fds == before_fds
    assert after_threads == before_threads
