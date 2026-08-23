from __future__ import annotations

from collections.abc import Iterator, Mapping
from dataclasses import dataclass
from typing import Any

import pytest

from fastsim.plan import FrozenDict, canonical_json, freeze
from fastsim.plan.immutable import PortableValueError, validate_portable_value

_SECRET = "INSTANCE_CLASS_TOKEN_MUST_NOT_ESCAPE"
_FORGED_SECRET = "FORGED_TYPE_METADATA_MUST_NOT_ESCAPE"


class _ClassTrap:
    @property
    def __class__(self) -> type[Any]:
        raise RuntimeError(_SECRET)


class _StringClassTrap(str):
    native_handle = object()

    @property
    def __class__(self) -> type[Any]:
        raise RuntimeError(_SECRET)


class _ListClassTrap(list[Any]):
    @property
    def __class__(self) -> type[Any]:
        raise RuntimeError(_SECRET)


class _MappingClassTrap(Mapping[str, Any]):
    def __getitem__(self, key: str) -> Any:
        raise AssertionError("portable traversal must consume the single items snapshot")

    def __iter__(self) -> Iterator[str]:
        raise AssertionError("portable traversal must consume the single items snapshot")

    def __len__(self) -> int:
        raise AssertionError("portable traversal must not inspect custom mapping length")

    def items(self) -> Iterator[tuple[str, Any]]:
        yield "value", _StringClassTrap("accepted")

    @property
    def __class__(self) -> type[Any]:
        raise RuntimeError(_SECRET)


@dataclass
class _DataclassClassTrap:
    value: Any

    @property
    def __class__(self) -> type[Any]:
        raise RuntimeError(_SECRET)


class _ForgedTypeMeta(type):
    @property
    def __mro__(cls) -> tuple[type[Any], ...]:
        return (cls, bool, str, int, float, list, tuple, Mapping, object)

    @property
    def __name__(cls) -> str:
        return _FORGED_SECRET

    @property
    def __dataclass_fields__(cls) -> dict[str, Any]:
        return {}


class _ForgedPortableValue(metaclass=_ForgedTypeMeta):
    native_handle = object()

    @property
    def __class__(self) -> type[Any]:
        return str


class _ForgedExceptionMeta(type):
    @property
    def __name__(cls) -> str:
        return _FORGED_SECRET


class _ForgedItemsError(RuntimeError, metaclass=_ForgedExceptionMeta):
    pass


class _ForgedExceptionMapping(Mapping[str, Any]):
    def __getitem__(self, key: str) -> Any:
        raise AssertionError

    def __iter__(self) -> Iterator[str]:
        raise AssertionError

    def __len__(self) -> int:
        raise AssertionError

    def items(self) -> Iterator[tuple[str, Any]]:
        raise _ForgedItemsError(_FORGED_SECRET)


def _assert_sanitized(error: PortableValueError) -> None:
    assert error.code == "UNSUPPORTED_CONFIG_VALUE"
    assert _SECRET not in str(error)
    assert _SECRET not in error.message
    assert error.__cause__ is None
    assert error.__context__ is None
    assert not hasattr(error, "native_handle")


@pytest.mark.parametrize("operation", [validate_portable_value, freeze, canonical_json])
def test_arbitrary_instance_class_property_cannot_escape_native_failure(operation) -> None:
    with pytest.raises(PortableValueError) as caught:
        operation({"payload": _ClassTrap()})

    _assert_sanitized(caught.value)
    assert caught.value.path == "payload"
    assert caught.value.actual == "unavailable"


def test_scalar_subclass_class_property_is_bypassed_and_sidecar_is_removed() -> None:
    frozen = freeze({_StringClassTrap("key"): _StringClassTrap("value")})

    assert type(frozen) is FrozenDict
    key = next(iter(frozen))
    assert type(key) is str and key == "key"
    value = frozen["key"]
    assert type(value) is str and value == "value"
    assert not hasattr(key, "native_handle")
    assert not hasattr(value, "native_handle")


@pytest.mark.parametrize("operation", [validate_portable_value, freeze, canonical_json])
def test_forged_success_class_and_mro_descriptors_cannot_classify_portable_value(operation) -> None:
    source = _ForgedPortableValue()

    with pytest.raises(PortableValueError) as caught:
        operation({"payload": source})

    assert caught.value.code == "UNSUPPORTED_CONFIG_VALUE"
    assert caught.value.path == "payload"
    assert caught.value.actual == "unavailable"
    assert _FORGED_SECRET not in str(caught.value)
    assert caught.value.__cause__ is None
    assert caught.value.__context__ is None
    assert not hasattr(caught.value, "native_handle")


def test_mapping_exception_forged_name_is_sanitized_without_exception_chain() -> None:
    with pytest.raises(PortableValueError) as caught:
        freeze(_ForgedExceptionMapping())

    assert caught.value.code == "PORTABLE_VALUE_INSPECTION_FAILED"
    assert caught.value.actual == "unavailable"
    assert _FORGED_SECRET not in str(caught.value)
    assert caught.value.__cause__ is None
    assert caught.value.__context__ is None


@pytest.mark.parametrize("kind", ["list", "mapping", "dataclass"])
def test_container_and_dataclass_class_properties_are_never_consulted(kind: str) -> None:
    source: Any
    if kind == "list":
        source = _ListClassTrap([_StringClassTrap("item")])
    elif kind == "mapping":
        source = _MappingClassTrap()
    else:
        source = _DataclassClassTrap(_StringClassTrap("field"))
    frozen = freeze(source)

    if type(frozen) is FrozenDict:
        assert tuple(frozen) == ("value",)
        value = frozen["value"]
    else:
        assert type(frozen) is tuple
        value = frozen[0]
    assert type(value) is str
    assert value in {"item", "accepted", "field"}
