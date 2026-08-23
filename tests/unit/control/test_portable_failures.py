from __future__ import annotations

import asyncio

import pytest

from fastsim.control import (
    ControlBackendError,
    ControllerLifecycleError,
    ControlOperationTicket,
    ControlServiceError,
)
from fastsim.control.tickets import ControlRequest


class HostileNativeError(RuntimeError):
    def __init__(self, world: object, message: str = "native failure") -> None:
        self.world = world
        super().__init__(message)


class UnprintableNativeError(RuntimeError):
    def __init__(self, world: object) -> None:
        self.world = world

    def __str__(self) -> str:
        raise RuntimeError("hostile __str__")


class NativeString(str):
    def __new__(cls, value: str, native: object):
        instance = super().__new__(cls, value)
        instance.native = native
        return instance


class NativeStringError(RuntimeError):
    def __init__(self, native: object) -> None:
        self.text = NativeString("native string payload", native)

    def __str__(self) -> str:
        return self.text


_TYPE_NAME_NATIVE = object()


class HostileErrorMeta(type):
    def __getattribute__(cls, name: str):
        if name == "__name__":
            failure = RuntimeError("hostile error type name")
            failure.native = _TYPE_NAME_NATIVE
            raise failure
        return super().__getattribute__(name)


class HostileTypeNameError(RuntimeError, metaclass=HostileErrorMeta):
    pass


def test_operation_ticket_converts_cyclic_hostile_chain_to_bounded_values() -> None:
    world = object()
    first = UnprintableNativeError(world)
    second = HostileNativeError(world, "second native failure")
    first.__cause__ = second
    second.__cause__ = first
    ticket: ControlOperationTicket[None] = ControlOperationTicket("control.hostile")

    assert ticket._fail(first) is True
    with pytest.raises(ControlServiceError) as captured:
        ticket.result()

    public = captured.value
    assert public.__cause__ is None
    assert public.__context__ is None
    assert public.failure.operation == "control.hostile"
    assert public.failure.chain_truncated is True
    assert [(cause.error_type, cause.message) for cause in public.failure.chain] == [
        ("UnprintableNativeError", "<unprintable exception>"),
        ("HostileNativeError", "second native failure"),
    ]
    assert all(not hasattr(cause, "world") for cause in public.failure.chain)
    assert world not in public.failure.chain


def test_portable_control_error_canonicalizes_str_subclass_message() -> None:
    native = object()
    ticket: ControlOperationTicket[None] = ControlOperationTicket("control.native-string")
    assert ticket._fail(NativeStringError(native)) is True

    with pytest.raises(ControlServiceError) as captured:
        ticket.result()

    message = captured.value.failure.chain[0].message
    assert type(message) is str
    assert message == "native string payload"
    assert not hasattr(message, "native")


def test_portable_control_error_bypasses_hostile_exception_type_name_getter() -> None:
    ticket: ControlOperationTicket[None] = ControlOperationTicket("control.hostile-type-name")
    assert ticket._fail(HostileTypeNameError("source failure")) is True

    with pytest.raises(ControlServiceError) as captured:
        ticket.result()

    cause = captured.value.failure.chain[0]
    assert type(cause.error_type) is str
    assert cause.error_type == "HostileTypeNameError"
    assert cause.message == "source failure"
    assert not hasattr(cause, "native")
    assert _TYPE_NAME_NATIVE not in captured.value.failure.chain


def test_known_control_error_is_reconstructed_without_native_cause() -> None:
    world = object()
    native = HostileNativeError(world)
    public_source = ControlBackendError("adapter rejected the atomic command")
    public_source.__cause__ = native
    ticket: ControlOperationTicket[None] = ControlOperationTicket("control.apply")

    assert ticket._fail(public_source) is True
    with pytest.raises(ControlBackendError, match="adapter rejected") as captured:
        ticket.result()

    assert captured.value is not public_source
    assert captured.value.__cause__ is None
    assert captured.value.__context__ is None
    assert not hasattr(captured.value, "world")


def test_controller_lifecycle_failure_does_not_publish_raw_failure_tuple() -> None:
    world = object()
    source = ControllerLifecycleError("close", (("joint.passthrough@1", HostileNativeError(world)),))
    request: ControlRequest[None] = ControlRequest.failed(source, "control.close")

    with pytest.raises(ControlServiceError) as captured:
        request.result()

    assert captured.value.failure.operation == "control.close"
    assert captured.value.failure.chain[0].error_type == "ControllerLifecycleError"
    assert not hasattr(captured.value, "failures")
    assert captured.value.__cause__ is None
    assert captured.value.__context__ is None


def test_async_request_failure_is_portable_and_message_is_bounded() -> None:
    source = HostileNativeError(object(), "x" * 5000)
    request: ControlRequest[None] = ControlRequest.failed(source, "control.async")

    async def wait() -> None:
        with pytest.raises(ControlServiceError) as captured:
            await request.async_result()
        public = captured.value
        assert public.failure.operation == "control.async"
        assert public.failure.chain_truncated is True
        assert len(public.failure.chain[0].message) == 4097
        assert public.failure.chain[0].message.endswith("…")
        assert public.__cause__ is None
        assert public.__context__ is None

    asyncio.run(wait())


def test_operation_ticket_returns_a_fresh_error_after_caller_poisoning() -> None:
    ticket: ControlOperationTicket[None] = ControlOperationTicket("control.repeated")
    assert ticket._fail(HostileNativeError(object())) is True

    with pytest.raises(ControlServiceError) as first_capture:
        ticket.result()
    first = first_capture.value
    poison = HostileNativeError(object(), "caller poison")
    first.world = poison.world
    first.__context__ = poison

    async def wait_again() -> ControlServiceError:
        with pytest.raises(ControlServiceError) as second_capture:
            await ticket.async_result()
        return second_capture.value

    second = asyncio.run(wait_again())
    assert second is not first
    assert second.__context__ is None
    assert second.__cause__ is None
    assert not hasattr(second, "world")

    with pytest.raises(ControlServiceError) as third_capture:
        ticket.result()
    third = third_capture.value
    assert third is not first and third is not second
    assert third.__context__ is None
    assert third.__cause__ is None
    assert not hasattr(third, "world")


def test_cancelling_async_wait_does_not_cancel_retained_control_request() -> None:
    request, future = ControlRequest[int].pending("control.retained")

    async def cancel_then_complete() -> None:
        waiter = asyncio.create_task(request.async_result())
        await asyncio.sleep(0)
        waiter.cancel()
        with pytest.raises(asyncio.CancelledError):
            await waiter
        assert not future.cancelled()
        assert not future.done()
        future.set_result(17)
        assert await request.async_result() == 17

    asyncio.run(cancel_then_complete())
