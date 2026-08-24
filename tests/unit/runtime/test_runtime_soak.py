from __future__ import annotations

import gc
import json
import os
import subprocess
import sys
import threading
import time
from pathlib import Path

import numpy as np
import pytest

from fastsim.runtime import (
    MailboxOverflowPolicy,
    ObservationHub,
    RuntimeEventKind,
    RuntimeKernel,
    RuntimeOptions,
    RuntimeState,
    SubscriptionOverflowPolicy,
    TicketCancelledError,
    TicketExpiredError,
    TicketState,
    TicketTimeoutError,
    WorldStateHub,
)

from .test_runtime_contracts import world_value
from .test_runtime_kernel import (
    FakeBackend,
    FunctionProvider,
    RecordCommand,
    descriptor,
    enter_paused_at_tick_zero,
    plan,
)


def test_hundred_rounds_of_sixteen_producers_have_no_lost_or_duplicate_mutations() -> None:
    for round_index in range(100):
        backend = FakeBackend()
        runtime = RuntimeKernel(
            plan(seed=round_index),
            backend,
            options=RuntimeOptions(mailbox_capacity=32, step_pacing_seconds=0.0),
            thread_name=f"phase03-concurrency-soak-{round_index}",
        )
        runtime.prepare()
        barrier = threading.Barrier(17)
        tickets = []
        errors: list[BaseException] = []
        lock = threading.Lock()

        def produce(
            index: int,
            *,
            local_barrier=barrier,
            local_runtime=runtime,
            local_lock=lock,
            local_tickets=tickets,
            local_errors=errors,
        ) -> None:
            try:
                local_barrier.wait(timeout=1)
                ticket = local_runtime.submit_authority(RecordCommand(index))
                with local_lock:
                    local_tickets.append(ticket)
            except BaseException as error:
                local_errors.append(error)

        threads = [threading.Thread(target=produce, args=(index,)) for index in range(16)]
        for thread in threads:
            thread.start()
        barrier.wait(timeout=1)
        for thread in threads:
            thread.join(1)
        assert not errors
        assert sorted(ticket.result(1) for ticket in tickets) == list(range(16))
        assert sorted(backend.command_order) == list(range(16))
        runtime.close()
        assert backend.close_count == 1
        assert not runtime.authority_thread_alive


def test_hundred_pause_reset_stop_close_races_terminate_without_leaks_or_double_close() -> None:
    for round_index in range(100):
        gate = threading.Event()
        backend = FakeBackend(step_gate=gate)
        runtime = RuntimeKernel(
            plan(seed=round_index),
            backend,
            options=RuntimeOptions(step_pacing_seconds=0.0),
            thread_name=f"phase03-terminal-race-{round_index}",
        )
        runtime.prepare()
        runtime.start()
        assert backend.step_entered.wait(1)
        barrier = threading.Barrier(5)
        outcomes: list[object] = []

        def invoke(operation, *, local_barrier=barrier, local_outcomes=outcomes) -> None:
            local_barrier.wait(timeout=1)
            try:
                local_outcomes.append(operation(timeout=1))
            except BaseException as error:
                local_outcomes.append(error)

        threads = [
            threading.Thread(target=invoke, args=(runtime.pause,)),
            threading.Thread(target=invoke, args=(runtime.reset,)),
            threading.Thread(target=invoke, args=(runtime.stop,)),
            threading.Thread(target=invoke, args=(runtime.close,)),
        ]
        for thread in threads:
            thread.start()
        barrier.wait(timeout=1)
        gate.set()
        for thread in threads:
            thread.join(2)
            assert not thread.is_alive()
        assert len(outcomes) == 4
        if runtime.authority_thread_alive:
            runtime.wait_until_terminated(1)
        runtime.close(timeout=1)
        assert runtime.state is RuntimeState.CLOSED
        assert backend.close_count == 1
        assert not runtime.authority_thread_alive


def test_hundred_callback_changes_and_slow_subscription_commits_remain_bounded() -> None:
    runtime = RuntimeKernel(
        plan(),
        FakeBackend(),
        options=RuntimeOptions(step_pacing_seconds=0.0, observation_history_capacity=128),
    )
    runtime.prepare()
    enter_paused_at_tick_zero(runtime)
    calls: list[int] = []
    for index in range(100):
        token = runtime.add_callback(
            RuntimeEventKind.BEFORE_STEP,
            lambda event, index=index: calls.append(index),
        )
        runtime.single_step()
        assert runtime.remove_callback(token)
    assert calls == list(range(100))
    runtime.close()

    hub = WorldStateHub(history_capacity=4, run_id="subscription-soak")
    slow = hub.subscribe(capacity=2, overflow=SubscriptionOverflowPolicy.DROP_OLDEST)
    fast = hub.subscribe(capacity=2, overflow=SubscriptionOverflowPolicy.DROP_OLDEST)
    disconnected = hub.subscribe(capacity=1, overflow=SubscriptionOverflowPolicy.DISCONNECT)
    hub.begin_generation(1)
    for tick in range(100):
        hub.commit(
            generation=1,
            sim_tick=tick,
            sim_time_s=tick * 0.01,
            values={"clock.tick": world_value("clock.tick", np.asarray([tick]))},
        )
        assert fast.get(1).sim_tick == tick
    assert slow.dropped == 98
    assert fast.dropped == 0
    assert disconnected.dropped == 1
    with pytest.raises(RuntimeError, match="closed"):
        disconnected.get(0)
    assert [slow.get(1).sim_tick, slow.get(1).sim_tick] == [98, 99]
    slow.close()
    fast.close()
    disconnected.close()
    hub.close()


def test_one_runtime_accepts_1600_operations_from_sixteen_threads_exactly_once() -> None:
    backend = FakeBackend()
    runtime = RuntimeKernel(
        plan(),
        backend,
        options=RuntimeOptions(
            mailbox_capacity=128,
            mailbox_overflow_policy=MailboxOverflowPolicy.BLOCK_WITH_TIMEOUT,
            mailbox_submit_timeout_seconds=2.0,
            step_pacing_seconds=0.0,
        ),
    )
    runtime.prepare()
    barrier = threading.Barrier(17)
    tickets = []
    errors: list[BaseException] = []
    lock = threading.Lock()

    def produce(producer: int) -> None:
        try:
            barrier.wait(timeout=2)
            local = [runtime.submit_authority(RecordCommand(producer * 100 + offset)) for offset in range(100)]
            with lock:
                tickets.extend(local)
        except BaseException as error:
            errors.append(error)

    threads = [threading.Thread(target=produce, args=(producer,)) for producer in range(16)]
    for thread in threads:
        thread.start()
    barrier.wait(timeout=2)
    for thread in threads:
        thread.join(5)
        assert not thread.is_alive()
    assert not errors
    results = [ticket.result(5) for ticket in tickets]
    assert len(results) == 1600
    assert sorted(results) == list(range(1600))
    assert sorted(backend.command_order) == list(range(1600))
    assert all(ticket.state is TicketState.SUCCEEDED for ticket in tickets)
    runtime.close()


def test_hundred_rounds_sixteen_threads_cover_cancel_wait_timeout_and_execute_expiry() -> None:
    for round_index in range(100):
        backend = FakeBackend()
        runtime = RuntimeKernel(
            plan(seed=round_index),
            backend,
            options=RuntimeOptions(mailbox_capacity=128, step_pacing_seconds=0.0),
            thread_name=f"phase03-ticket-soak-{round_index}",
        )
        runtime.prepare()
        entered = threading.Event()
        release = threading.Event()
        blocker = runtime.submit_authority(RecordCommand(-1, entered, release))
        assert entered.wait(1)
        barrier = threading.Barrier(17)
        records: list[tuple[object, object, object, object]] = []
        errors: list[BaseException] = []
        lock = threading.Lock()

        def submit(
            index: int,
            *,
            local_barrier=barrier,
            local_runtime=runtime,
            local_lock=lock,
            local_records=records,
            local_errors=errors,
        ) -> None:
            try:
                local_barrier.wait(timeout=1)
                normal = local_runtime.submit_authority(RecordCommand(index))
                cancelled = local_runtime.submit_authority(RecordCommand(100 + index))
                assert cancelled.cancel()
                waiting = local_runtime.submit_authority(RecordCommand(200 + index))
                try:
                    waiting.result(0.0001)
                except TicketTimeoutError:
                    pass
                else:
                    raise AssertionError("caller wait unexpectedly completed")
                assert waiting.state is TicketState.PENDING
                expiring = local_runtime.submit_authority(
                    RecordCommand(300 + index),
                    execute_deadline_seconds=0.001,
                )
                with local_lock:
                    local_records.append((normal, cancelled, waiting, expiring))
            except BaseException as error:
                local_errors.append(error)

        threads = [threading.Thread(target=submit, args=(index,)) for index in range(16)]
        for thread in threads:
            thread.start()
        barrier.wait(timeout=1)
        for thread in threads:
            thread.join(2)
            assert not thread.is_alive()
        assert not errors
        assert len(records) == 16
        time.sleep(0.003)
        release.set()
        assert blocker.result(1) == -1
        for normal, cancelled, waiting, expiring in records:
            assert normal.result(1) in range(16)
            with pytest.raises(TicketCancelledError):
                cancelled.result(1)
            assert waiting.result(1) in range(200, 216)
            with pytest.raises(TicketExpiredError):
                expiring.result(1)
            assert (
                normal.state,
                cancelled.state,
                waiting.state,
                expiring.state,
            ) == (
                TicketState.SUCCEEDED,
                TicketState.CANCELLED,
                TicketState.SUCCEEDED,
                TicketState.EXPIRED,
            )
        expected = {-1, *range(16), *range(200, 216)}
        assert set(backend.command_order) == expected
        assert len(backend.command_order) == len(expected)
        runtime.close()
        assert backend.close_count == 1
        assert not runtime.authority_thread_alive


def test_hundred_rounds_multithreaded_callback_add_remove_dispatch_has_stable_snapshots() -> None:
    runtime = RuntimeKernel(
        plan(),
        FakeBackend(),
        options=RuntimeOptions(step_pacing_seconds=0.0),
    )
    runtime.prepare()
    enter_paused_at_tick_zero(runtime)
    counts: dict[tuple[int, int], int] = {}
    counts_lock = threading.Lock()
    for round_index in range(100):
        barrier = threading.Barrier(17)
        errors: list[BaseException] = []

        def register_and_remove(
            index: int,
            *,
            local_round=round_index,
            local_barrier=barrier,
            local_errors=errors,
        ) -> None:
            identity = (local_round, index)

            def callback(event) -> None:
                with counts_lock:
                    counts[identity] = counts.get(identity, 0) + 1

            try:
                local_barrier.wait(timeout=1)
                token = runtime.add_callback(RuntimeEventKind.BEFORE_STEP, callback)
                runtime.remove_callback(token)
            except BaseException as error:
                local_errors.append(error)

        threads = [threading.Thread(target=register_and_remove, args=(index,)) for index in range(16)]
        for thread in threads:
            thread.start()
        barrier.wait(timeout=1)
        runtime.single_step()
        for thread in threads:
            thread.join(1)
            assert not thread.is_alive()
        assert not errors
    # A callback can be absent from the dispatch snapshot or occur once; it can
    # never be duplicated within a dispatch or survive its completed removal.
    assert all(count in (0, 1) for count in counts.values())
    before = dict(counts)
    runtime.single_step()
    assert counts == before
    runtime.close()


def test_hundred_rounds_observation_multi_readers_and_slow_subscriber_never_tear() -> None:
    for round_index in range(100):
        hub = ObservationHub(history_capacity=8, run_id=f"reader-soak-{round_index}")
        hub.register(
            FunctionProvider(
                descriptor("clock.tick", dtype="int64"),
                lambda context: np.asarray([context.tick], dtype=np.int64),
            )
        )
        slow = hub.subscribe(capacity=2, overflow=SubscriptionOverflowPolicy.DROP_OLDEST)
        hub.begin_generation(1)
        hub.collect(tick=0, sim_time_seconds=0.0, generation=1, read=lambda *_: None)
        stop = threading.Event()
        errors: list[str] = []

        def read(*, local_stop=stop, local_hub=hub, local_errors=errors) -> None:
            while not local_stop.is_set():
                snapshot = local_hub.latest_snapshot()
                sample = snapshot.values["clock.tick"]
                if int(sample.value[0]) != snapshot.sim_tick:
                    local_errors.append("torn snapshot")

        readers = [threading.Thread(target=read) for _ in range(4)]
        for reader in readers:
            reader.start()
        for tick in range(1, 11):
            hub.collect(
                tick=tick,
                sim_time_seconds=tick * 0.01,
                generation=1,
                read=lambda *_: None,
            )
        stop.set()
        for reader in readers:
            reader.join(1)
            assert not reader.is_alive()
        assert not errors
        assert slow.dropped == 9
        assert [slow.get(1).sim_tick, slow.get(1).sim_tick] == [9, 10]
        slow.close()
        hub.close()


_DETERMINISM_PROGRAM = r"""
import json
import random
import sys
import threading

assert sys.dont_write_bytecode

import numpy as np
from fastsim.runtime import BackendTick, EntityId, ObservationDescriptor, ObservationKey, RuntimeKernel, RuntimeOptions

class Backend:
    def __init__(self):
        self.tick = 0
        self.time = 0.0
        self.rng = random.Random()
        self.value = 0.0
        self.first_step_entered = threading.Event()
        self.release_first_step = threading.Event()
    def prepare(self, plan, *, seed):
        self.rng.seed(seed); self.tick = 0; self.time = 0.0; self.value = self.rng.random()
        return BackendTick(0, 0.0)
    def reset(self, *, seed):
        self.rng.seed(seed); self.tick = 0; self.time = 0.0; self.value = self.rng.random()
        return BackendTick(0, 0.0)
    def step(self):
        if self.tick == 0 and not self.release_first_step.is_set():
            self.first_step_entered.set()
            if not self.release_first_step.wait(2):
                raise TimeoutError("first step gate")
        self.tick += 1; self.time = self.tick * 0.01; self.value = self.rng.random()
        return BackendTick(self.tick, self.time)
    def read_observation(self, entity_id, provider_key):
        return np.asarray([self.value], dtype=np.float64)
    def close(self):
        pass

class Provider:
    descriptor = ObservationDescriptor(
        key=ObservationKey("random.value"), entity_id=EntityId("world"),
        schema="determinism@1", shape=(1,), dtype="float64", frame="world",
        unit="dimensionless",
    )
    def sample(self, context):
        return context.source.read("world", "random.value")

seed = int(sys.argv[1])
backend = Backend()
runtime = RuntimeKernel(
    {"runtime": {"seed": seed, "physics_hz": 100.0}}, backend,
    options=RuntimeOptions(step_pacing_seconds=0.0), run_id="deterministic-run",
)
runtime.observations.register(Provider())
runtime.prepare(); runtime.start()
if not backend.first_step_entered.wait(2):
    raise TimeoutError("authority did not enter first step")
pause = runtime.request_pause(); backend.release_first_step.set(); pause.result(2); runtime.reset()
values = []
for _ in range(100):
    runtime.single_step()
    snapshot = runtime.observations.latest_snapshot()
    values.append(float(snapshot.values["random.value"].value[0]))
events = [(event.kind.value, event.generation, event.tick) for event in runtime.event_history]
runtime.close()
print(json.dumps({"values": values, "events": events}, sort_keys=True))
"""


def _run_determinism_process(seed: int) -> dict[str, object]:
    source = Path(__file__).resolve().parents[2]
    environment = os.environ.copy()
    environment["PYTHONDONTWRITEBYTECODE"] = "1"
    environment["PYTHONPATH"] = str(source)
    command = (sys.executable, "-B", "-c", _DETERMINISM_PROGRAM, str(seed))
    assert command[:3] == (sys.executable, "-B", "-c")
    output = subprocess.check_output(
        command,
        cwd=source,
        env=environment,
        text=True,
        timeout=15,
    )
    return json.loads(output)


def test_two_independent_processes_match_for_100_ticks_and_different_seed_diverges() -> None:
    first = _run_determinism_process(31001)
    second = _run_determinism_process(31001)
    different = _run_determinism_process(31002)
    assert first == second
    assert first["values"] != different["values"]
    assert first["events"] == different["events"]


def test_hundred_runtime_resource_cycles_restore_fd_and_nondaemon_thread_baselines() -> None:
    warmup = RuntimeKernel(plan(), FakeBackend(), options=RuntimeOptions(step_pacing_seconds=0.0))
    warmup.prepare()
    warmup.close()
    prefix = "phase03-resource-baseline-"
    before_threads = {
        thread.name for thread in threading.enumerate() if not thread.daemon and thread.name.startswith(prefix)
    }
    before_fds = len(tuple(Path("/proc/self/fd").iterdir()))
    for index in range(100):
        runtime = RuntimeKernel(
            plan(seed=index),
            FakeBackend(),
            options=RuntimeOptions(step_pacing_seconds=0.0),
            thread_name=f"{prefix}{index}",
        )
        runtime.prepare()
        runtime.close()
    gc.collect()
    after_threads = {
        thread.name for thread in threading.enumerate() if not thread.daemon and thread.name.startswith(prefix)
    }
    after_fds = len(tuple(Path("/proc/self/fd").iterdir()))
    assert after_threads == before_threads
    assert after_fds == before_fds
