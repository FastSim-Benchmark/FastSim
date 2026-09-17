from __future__ import annotations

import asyncio
import threading
from types import SimpleNamespace

import pytest
from tests.unit.control.test_executor_faults import (
    ControlHarness,
    GatedFailingBackend,
    _policy,
    _resource,
)

import fastsim.api.application as application_module
import fastsim.plugins.easy.client as plugin_module
from fastsim.api.application import ApplicationControlError, _ApplicationControlManager
from fastsim.control import ControlService
from fastsim.control.errors import (
    ControlRuntimeClosedError,
    ControlServiceError,
    ControlSessionError,
    ControlTicketTimeoutError,
)
from fastsim.plugins.easy.client import PluginClient
from fastsim.plugins.easy.values import PluginClientError
from fastsim.plugins.errors import PluginServiceRevokedError


class _Pacer:
    """Let the test advance heartbeat intervals without elapsed-wall sleeps."""

    def __init__(self) -> None:
        self.permits = asyncio.Semaphore(0)
        self.waiting: asyncio.Queue[None] = asyncio.Queue()

    async def sleep(self, duration: float) -> None:
        assert duration == 0.25
        self.waiting.put_nowait(None)
        await self.permits.acquire()

    async def next(self) -> None:
        await self.waiting.get()
        self.permits.release()


class _Session:
    closed = False

    def __init__(self, phase: str, failure: Exception | None = None) -> None:
        self.phase = phase
        self.failure = failure
        self.entered = asyncio.Event()
        self.release = asyncio.Event()
        self.calls: list[tuple[str, float | None]] = []
        self.close_timeouts: list[float | None] = []

    async def _wait(self, phase: str, timeout: float | None) -> None:
        self.calls.append((phase, timeout))
        if phase == self.phase:
            self.entered.set()
            await self.release.wait()
            # Model a 6.2-second healthy authority/coordination wait without
            # sleeping. A cleanup-sized caller budget would incorrectly expire.
            if timeout is not None and timeout < 6.2:
                raise ControlTicketTimeoutError("virtual healthy wait exceeded caller timeout")
            if self.failure is not None:
                raise self.failure

    async def heartbeat(self, timeout: float | None = None) -> _Session:
        await self._wait("coordination", timeout)
        return self

    async def async_result(self, timeout: float | None = None) -> None:
        await self._wait("authority", timeout)

    async def close(self, timeout: float | None = None) -> None:
        self.close_timeouts.append(timeout)
        self.closed = True


def _owner(kind: str, session: _Session, monkeypatch):
    pacer = _Pacer()
    # Replace only the consumer's module binding, not global asyncio.sleep.
    module = plugin_module if kind == "plugin" else application_module
    local_asyncio = SimpleNamespace(**vars(asyncio))
    local_asyncio.sleep = pacer.sleep
    monkeypatch.setattr(module, "asyncio", local_asyncio)
    service = SimpleNamespace(open_session_calls=0)

    async def open_session(timeout=None):
        service.open_session_calls += 1
        return session

    service.open_session = open_session
    if kind == "plugin":
        owner = object.__new__(PluginClient)
        owner._context = SimpleNamespace(binding=SimpleNamespace(instance="test"))
        owner._session_lock = asyncio.Lock()
        owner._session_value = session
        owner._control_service = service
        owner._heartbeat_task = None
        owner._heartbeat_failure = None
        owner._captures = set()
        owner._retained = set()
        owner._cleanup_failure = None
        owner._counter_lock = threading.Lock()
        owner._closed = False
        error_type = PluginClientError
    else:
        owner = _ApplicationControlManager(
            SimpleNamespace(control=service), run_id="run", aliases={},
        )
        owner._session = session
        error_type = ApplicationControlError
    return owner, pacer, service, error_type


def _start(owner, kind):
    task = asyncio.create_task(owner._heartbeat_loop())
    if kind == "plugin":
        owner._heartbeat_task = task
    else:
        owner._heartbeat = task
    return task


async def _get_session(owner, kind):
    return await (owner._session() if kind == "plugin" else owner._ensure_session(None))


@pytest.mark.parametrize("kind", ["plugin", "application"])
@pytest.mark.parametrize("phase", ["coordination", "authority"])
def test_healthy_heartbeat_wait_does_not_use_cleanup_deadline(kind, phase, monkeypatch):
    async def scenario():
        session = _Session(phase)
        owner, pacer, service, _ = _owner(kind, session, monkeypatch)
        task = _start(owner, kind)
        await pacer.next()
        await session.entered.wait()
        assert not task.done()
        session.release.set()
        await asyncio.wait_for(pacer.waiting.get(), 1.0)
        assert session.calls == [("coordination", None), ("authority", None)]
        assert await _get_session(owner, kind) is session
        assert owner._heartbeat_failure is None
        assert service.open_session_calls == 0
        await owner.close()
        assert task.cancelled()
        assert session.close_timeouts and 0 < session.close_timeouts[0] <= 5.0

    asyncio.run(scenario())


@pytest.mark.parametrize("kind", ["plugin", "application"])
@pytest.mark.parametrize("phase", ["coordination", "authority"])
@pytest.mark.parametrize("error_type", [ControlSessionError, ControlRuntimeClosedError])
def test_heartbeat_failure_is_latched_and_public_operations_do_not_reopen(
    kind, phase, error_type, monkeypatch,
):
    async def scenario():
        session = _Session(phase, error_type("authority ended the session"))
        owner, pacer, service, public_error = _owner(kind, session, monkeypatch)
        task = _start(owner, kind)
        await pacer.next()
        await session.entered.wait()
        session.release.set()
        await asyncio.wait_for(task, 1.0)
        session.closed = True
        for _ in range(2):
            with pytest.raises(public_error, match=error_type.__name__) as caught:
                if kind == "plugin":
                    await owner.capture()
                else:
                    await owner.context()
            assert caught.value.code == "HEARTBEAT_FAILED"
            with pytest.raises(public_error, match=error_type.__name__):
                await _get_session(owner, kind)
        assert service.open_session_calls == 0
        await owner.close()
        await owner.close()

    asyncio.run(scenario())


@pytest.mark.parametrize("kind", ["plugin", "application"])
@pytest.mark.parametrize("phase", ["coordination", "authority"])
def test_close_cancels_pending_maintenance_without_recording_a_failure(kind, phase, monkeypatch):
    async def scenario():
        session = _Session(phase)
        owner, pacer, _, public_error = _owner(kind, session, monkeypatch)
        task = _start(owner, kind)
        await pacer.next()
        await session.entered.wait()
        await asyncio.wait_for(owner.close(), 1.0)
        assert task.cancelled()
        assert not session.release.is_set()
        assert owner._heartbeat_failure is None
        assert session.close_timeouts and 0 < session.close_timeouts[0] <= 5.0
        with pytest.raises(public_error, match="closed"):
            await _get_session(owner, kind)

    asyncio.run(scenario())


@pytest.mark.parametrize("kind", ["plugin", "application"])
def test_locally_closed_owned_session_is_not_replaced(kind, monkeypatch):
    async def scenario():
        session = _Session("authority")
        owner, _, service, public_error = _owner(kind, session, monkeypatch)
        session.closed = True
        with pytest.raises(public_error, match="owned control session is closed") as caught:
            await _get_session(owner, kind)
        assert caught.value.code == "HEARTBEAT_FAILED"
        assert service.open_session_calls == 0
        await owner.close()

    asyncio.run(scenario())


@pytest.mark.parametrize("kind", ["plugin", "application"])
def test_session_waiter_rechecks_failure_after_acquiring_lock(kind, monkeypatch):
    async def scenario():
        session = _Session("authority")
        owner, _, service, public_error = _owner(kind, session, monkeypatch)
        await owner._session_lock.acquire()
        waiter = asyncio.create_task(_get_session(owner, kind))
        # call_soon is a scheduling barrier, not a guessed elapsed sleep.
        scheduled = asyncio.get_running_loop().create_future()
        asyncio.get_running_loop().call_soon(scheduled.set_result, None)
        await scheduled
        owner._heartbeat_failure = public_error("HEARTBEAT_FAILED", "maintenance stopped")
        owner._session_lock.release()
        with pytest.raises(public_error, match="maintenance stopped"):
            await waiter
        assert service.open_session_calls == 0
        await owner.close()

    asyncio.run(scenario())


@pytest.mark.parametrize("kind", ["plugin", "application"])
def test_maintenance_preserves_typed_service_revocation(kind, monkeypatch):
    async def scenario():
        session = _Session(
            "coordination",
            PluginServiceRevokedError(service_id="control", instance="test", reason="stopped"),
        )
        owner, pacer, service, public_error = _owner(kind, session, monkeypatch)
        task = _start(owner, kind)
        await pacer.next()
        await session.entered.wait()
        session.release.set()
        await task
        with pytest.raises(public_error) as caught:
            await _get_session(owner, kind)
        assert caught.value.code == "SERVICE_REVOKED"
        assert service.open_session_calls == 0
        await owner.close()

    asyncio.run(scenario())


@pytest.mark.parametrize("kind", ["plugin", "application"])
def test_owned_session_survives_real_authority_reset(kind, monkeypatch):
    harness = ControlHarness()

    async def scenario():
        root = ControlService(harness.executor).bind_session_factory(
            _policy("reset-owner", _resource("robots.franka")),
        ).open_session()

        class Session:
            @property
            def closed(self):
                return root.closed

            async def heartbeat(self, timeout=None):
                return await root.heartbeat_async(timeout)

            async def close(self, timeout=None):
                await root.close_async(timeout)

        session = Session()
        owner, pacer, service, _ = _owner(kind, session, monkeypatch)
        task = _start(owner, kind)
        try:
            await pacer.next()
            await asyncio.wait_for(pacer.waiting.get(), 1.0)
            generation = root.observe(1.0).generation
            harness.runtime.start(timeout=1.0)
            harness.runtime.pause(timeout=1.0)
            harness.runtime.reset(timeout=1.0)
            assert root.observe(1.0).generation == generation + 1
            assert await _get_session(owner, kind) is session
            pacer.permits.release()
            await asyncio.wait_for(pacer.waiting.get(), 1.0)
            assert owner._heartbeat_failure is None
            assert service.open_session_calls == 0
            assert not task.done()
        finally:
            await owner.close()

    try:
        asyncio.run(scenario())
    finally:
        harness.close()


def test_pending_unbounded_heartbeat_ticket_is_completed_by_real_runtime_failure():
    backend = GatedFailingBackend()
    harness = ControlHarness(backend=backend)

    async def scenario():
        root = ControlService(harness.executor).bind_session_factory(
            _policy("failed-owner", _resource("robots.franka")),
        ).open_session()
        backend.fail_next_step = True
        harness.runtime.start(timeout=1.0)
        assert backend.step_entered.wait(1.0)
        ticket = await root.heartbeat_async()
        assert not ticket.done
        waiter = asyncio.create_task(ticket.async_result())
        backend.step_release.set()
        with pytest.raises(ControlServiceError) as caught:
            await asyncio.wait_for(waiter, 1.0)
        assert caught.value.failure.operation == "control.heartbeat"
        assert caught.value.failure.chain[0].error_type == "RuntimeFailedError"
        assert ticket.done

    try:
        asyncio.run(scenario())
    finally:
        backend.step_release.set()
        harness.close()


@pytest.mark.parametrize("kind", ["plugin", "application"])
def test_close_during_session_open_closes_returned_session_without_reopening(kind, monkeypatch):
    async def scenario():
        session = _Session("authority")
        owner, _, service, public_error = _owner(kind, session, monkeypatch)
        if kind == "plugin":
            owner._session_value = None
        else:
            owner._session = None
        entered, release = asyncio.Event(), asyncio.Event()

        async def delayed_open(timeout=None):
            service.open_session_calls += 1
            entered.set()
            await release.wait()
            return session

        service.open_session = delayed_open
        opening = asyncio.create_task(_get_session(owner, kind))
        await entered.wait()
        await owner.close()
        release.set()
        with pytest.raises(public_error, match="closed"):
            await opening
        assert session.closed
        assert service.open_session_calls == 1
        assert session.close_timeouts == [5.0]
        with pytest.raises(public_error, match="closed"):
            await _get_session(owner, kind)
        task = owner._heartbeat_task if kind == "plugin" else owner._heartbeat
        assert task is None

    asyncio.run(scenario())
