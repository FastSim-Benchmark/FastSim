from __future__ import annotations

import gc
import math
import weakref
from collections.abc import Iterator, Mapping
from dataclasses import dataclass, fields
from enum import IntEnum, StrEnum
from typing import Any

import pytest

from fastsim.config.codecs import validate_config_mapping
from fastsim.diagnostics import ConfigCompileError
from fastsim.plan.immutable import (
    MAX_PORTABLE_DEPTH,
    MAX_PORTABLE_INTEGER_BITS,
    MAX_PORTABLE_NODES,
    FrozenDict,
    PortableValueError,
    canonical_json,
    content_digest,
    freeze,
    thaw,
    validate_portable_value,
)


class _HostileString(str):
    def __new__(cls, value: str) -> _HostileString:
        instance = super().__new__(cls, value)
        instance.native_handle = object()
        instance.mutable_state = []
        return instance

    def __str__(self) -> str:
        return "forged-string-value"


class _HostileInteger(int):
    def __new__(cls, value: int) -> _HostileInteger:
        instance = super().__new__(cls, value)
        instance.native_handle = object()
        instance.mutable_state = []
        return instance

    def __int__(self) -> int:
        return 0

    def __index__(self) -> int:
        return 0

    def bit_length(self) -> int:
        return 1


class _HostileFloat(float):
    def __new__(cls, value: float) -> _HostileFloat:
        instance = super().__new__(cls, value)
        instance.native_handle = object()
        instance.mutable_state = []
        return instance

    def __float__(self) -> float:
        return 42.0

    def __eq__(self, other: object) -> bool:
        raise RuntimeError("hostile float equality must not execute")


class _AmbiguousString(str):
    def __new__(cls, value: str, discriminator: int) -> _AmbiguousString:
        instance = super().__new__(cls, value)
        instance.discriminator = discriminator
        return instance

    def __hash__(self) -> int:
        return hash((str.__str__(self), self.discriminator))

    def __eq__(self, other: object) -> bool:
        return self is other


def _adversarial_second_sequence(kind: str, owner: Any) -> Iterator[Any]:
    if kind == "oversized":
        return iter(0 for _ in range(MAX_PORTABLE_NODES + 1))
    if kind == "cycle":
        return iter((owner,))
    if kind == "hostile_scalar":
        return iter((_HostileString("second-pass-native-handle"),))
    raise AssertionError(kind)


class _FlipMapping(Mapping[str, Any]):
    def __init__(self, second_kind: str) -> None:
        self.second_kind = second_kind
        self.items_calls = 0

    def __getitem__(self, key: str) -> Any:
        if key != "safe":
            raise KeyError(key)
        return _HostileInteger(7)

    def __iter__(self) -> Iterator[str]:
        return iter(("safe",))

    def __len__(self) -> int:
        return 1

    def items(self) -> Iterator[tuple[str, Any]]:
        self.items_calls += 1
        if self.items_calls == 1:
            return iter((("safe", _HostileInteger(7)),))
        if self.second_kind == "oversized":
            return ((f"oversized-{index}", 0) for index in range(MAX_PORTABLE_NODES + 1))
        if self.second_kind == "cycle":
            return iter((("cycle", self),))
        if self.second_kind == "hostile_scalar":
            return iter((("native", _HostileString("second-pass-native-handle")),))
        raise AssertionError(self.second_kind)


class _FlipList(list[Any]):
    def __init__(self, second_kind: str) -> None:
        super().__init__((_HostileInteger(8),))
        self.second_kind = second_kind
        self.iter_calls = 0

    def __iter__(self) -> Iterator[Any]:
        self.iter_calls += 1
        if self.iter_calls == 1:
            return list.__iter__(self)
        return _adversarial_second_sequence(self.second_kind, self)


class _FlipTuple(tuple[Any, ...]):
    def __new__(cls, second_kind: str) -> _FlipTuple:
        instance = super().__new__(cls, (_HostileInteger(9),))
        instance.second_kind = second_kind
        instance.iter_calls = 0
        return instance

    def __iter__(self) -> Iterator[Any]:
        self.iter_calls += 1
        if self.iter_calls == 1:
            return tuple.__iter__(self)
        return _adversarial_second_sequence(self.second_kind, self)


class _CountingOversizedMapping(Mapping[str, int]):
    def __init__(self) -> None:
        self.items_calls = 0
        self.yielded = 0

    def __getitem__(self, key: str) -> int:
        raise KeyError(key)

    def __iter__(self) -> Iterator[str]:
        return iter(())

    def __len__(self) -> int:
        return 0

    def items(self) -> Iterator[tuple[str, int]]:
        self.items_calls += 1
        for index in range(100):
            self.yielded += 1
            yield f"item-{index}", index


class _CountingOversizedList(list[int]):
    def __init__(self) -> None:
        super().__init__()
        self.iter_calls = 0
        self.yielded = 0

    def __iter__(self) -> Iterator[int]:
        self.iter_calls += 1
        for index in range(100):
            self.yielded += 1
            yield index


class _CountingOversizedTuple(tuple[int, ...]):
    def __new__(cls) -> _CountingOversizedTuple:
        instance = super().__new__(cls, ())
        instance.iter_calls = 0
        instance.yielded = 0
        return instance

    def __iter__(self) -> Iterator[int]:
        self.iter_calls += 1
        for index in range(100):
            self.yielded += 1
            yield index


class _LayeredSequence(list[Any]):
    def __init__(self, child: Any | None, counter: dict[str, int], *, width: int) -> None:
        super().__init__()
        self.child = child
        self.counter = counter
        self.width = width

    def __iter__(self) -> Iterator[Any]:
        self.counter["iter_calls"] += 1
        if self.child is not None:
            self.counter["yielded"] += 1
            yield self.child
            scalar_count = self.width - 1
        else:
            scalar_count = self.width
        for _ in range(scalar_count):
            self.counter["yielded"] += 1
            yield 0


class _GeneratedSequence(list[Any]):
    __slots__ = ("__weakref__", "ancestor_ref", "depth", "state")

    def __init__(
        self,
        depth: int,
        state: dict[str, Any],
        ancestor_ref: weakref.ReferenceType[Any] | None = None,
    ) -> None:
        super().__init__()
        self.depth = depth
        self.state = state
        self.ancestor_ref = ancestor_ref
        state["identities"].append(id(self))

    def __iter__(self) -> Iterator[Any]:
        self.state["source_reads"] += 1
        if self.ancestor_ref is not None:
            gc.collect()
            self.state["ancestor_alive"].append(self.ancestor_ref() is not None)
        if self.depth:
            yield _GeneratedSequence(self.depth - 1, self.state, weakref.ref(self))


class _GeneratedMapping(Mapping[str, Any]):
    __slots__ = ("__weakref__", "ancestor_ref", "depth", "state")

    def __init__(
        self,
        depth: int,
        state: dict[str, Any],
        ancestor_ref: weakref.ReferenceType[Any] | None = None,
    ) -> None:
        self.depth = depth
        self.state = state
        self.ancestor_ref = ancestor_ref
        state["identities"].append(id(self))

    def __getitem__(self, key: str) -> Any:
        raise AssertionError("portable traversal must use the single items() snapshot")

    def __iter__(self) -> Iterator[str]:
        raise AssertionError("portable traversal must use the single items() snapshot")

    def __len__(self) -> int:
        raise AssertionError("custom mapping length must not be inspected")

    def items(self) -> Iterator[tuple[str, Any]]:
        self.state["source_reads"] += 1
        if self.ancestor_ref is not None:
            gc.collect()
            self.state["ancestor_alive"].append(self.ancestor_ref() is not None)
        if self.depth:
            yield "child", _GeneratedMapping(self.depth - 1, self.state, weakref.ref(self))


class _RuntimeErrorPairs:
    def __iter__(self) -> Iterator[tuple[str, int]]:
        raise RuntimeError("hostile iterable failure")


@dataclass
class _PortableDataclass:
    first: Any
    second: Any = None


@dataclass
class _ExplodingDataclass:
    value: int

    def __getattribute__(self, name: str) -> Any:
        if name == "value":
            raise RuntimeError("hostile dataclass getter")
        return object.__getattribute__(self, name)


class _Mode(StrEnum):
    MANUAL = "manual"


class _Count(IntEnum):
    ONE = 1


def _assert_exact_scalar(value: Any, expected_type: type, expected: Any) -> None:
    assert type(value) is expected_type
    assert value == expected
    assert not hasattr(value, "native_handle")
    assert not hasattr(value, "mutable_state")


def test_freeze_canonicalizes_scalar_subclasses_and_nested_mapping_keys() -> None:
    frozen = freeze(
        {
            _HostileString("payload"): [
                _HostileString("actual-string"),
                _HostileInteger(7),
                _HostileFloat(1.25),
                {_Mode.MANUAL: _Count.ONE},
            ]
        }
    )

    assert isinstance(frozen, FrozenDict)
    outer_key = next(iter(frozen))
    _assert_exact_scalar(outer_key, str, "payload")
    nested = frozen["payload"]
    assert isinstance(nested, tuple)
    _assert_exact_scalar(nested[0], str, "actual-string")
    _assert_exact_scalar(nested[1], int, 7)
    _assert_exact_scalar(nested[2], float, 1.25)
    assert isinstance(nested[3], FrozenDict)
    enum_key = next(iter(nested[3]))
    _assert_exact_scalar(enum_key, str, "manual")
    _assert_exact_scalar(nested[3]["manual"], int, 1)


def test_frozendict_keys_and_thawed_values_are_exact_builtins() -> None:
    frozen = FrozenDict({_HostileString("key"): _HostileInteger(9)})
    frozen_key = next(iter(frozen))
    _assert_exact_scalar(frozen_key, str, "key")

    mutable = thaw(frozen)
    mutable_key = next(iter(mutable))
    _assert_exact_scalar(mutable_key, str, "key")
    _assert_exact_scalar(mutable["key"], int, 9)


def test_mapping_keys_that_collide_after_canonicalization_fail_closed() -> None:
    first = _AmbiguousString("same", 1)
    second = _AmbiguousString("same", 2)
    hostile_mapping = {first: "first", second: "second"}
    assert len(hostile_mapping) == 2

    with pytest.raises(PortableValueError) as validation_error:
        validate_portable_value(hostile_mapping)
    assert validation_error.value.code == "DUPLICATE_PORTABLE_KEY"

    with pytest.raises(PortableValueError) as caught:
        freeze(hostile_mapping)
    assert caught.value.code == "DUPLICATE_PORTABLE_KEY"

    with pytest.raises(PortableValueError) as frozen_dict_error:
        FrozenDict(((first, "first"), (second, "second")))
    assert frozen_dict_error.value.code == "DUPLICATE_PORTABLE_KEY"


def test_scalar_subclasses_share_canonical_json_and_digest_with_builtins() -> None:
    hostile = {
        _HostileString("key"): [
            _HostileString("value"),
            _HostileInteger(7),
            _HostileFloat(1.25),
            _HostileFloat(-0.0),
        ]
    }
    builtin = {"key": ["value", 7, 1.25, 0.0]}

    assert canonical_json(hostile) == canonical_json(builtin)
    assert content_digest(hostile) == content_digest(builtin)


def test_boolean_remains_boolean_and_integer_subclass_cannot_become_boolean() -> None:
    frozen = freeze({"flag": True, "integer": _HostileInteger(1)})
    assert isinstance(frozen, FrozenDict)
    _assert_exact_scalar(frozen["flag"], bool, True)
    _assert_exact_scalar(frozen["integer"], int, 1)
    with pytest.raises(TypeError, match="not an acceptable base type"):
        type("ImpossibleBoolSubclass", (bool,), {})


@pytest.mark.parametrize("value", [math.nan, math.inf, -math.inf])
def test_non_finite_float_subclasses_cannot_forge_a_finite_conversion(value: float) -> None:
    with pytest.raises(PortableValueError) as caught:
        freeze({"value": _HostileFloat(value)})
    assert caught.value.code == "FINITE_NUMBER_REQUIRED"
    assert caught.value.path == "value"


@pytest.mark.parametrize(
    "value",
    [
        _HostileInteger(1 << MAX_PORTABLE_INTEGER_BITS),
        _HostileInteger(-(1 << MAX_PORTABLE_INTEGER_BITS)),
    ],
)
def test_oversized_integer_subclasses_cannot_forge_a_small_bit_length(value: _HostileInteger) -> None:
    with pytest.raises(PortableValueError) as caught:
        freeze({"value": value})
    assert caught.value.code == "PORTABLE_INTEGER_OUT_OF_RANGE"
    assert caught.value.path == "value"


@pytest.mark.parametrize("value", [_HostileString("bad\0text"), _HostileString("\ud800")])
def test_nonportable_string_subclasses_cannot_forge_clean_text(value: _HostileString) -> None:
    with pytest.raises(PortableValueError) as caught:
        freeze({"value": value})
    assert caught.value.code == "PORTABLE_STRING_INVALID_UNICODE"
    assert caught.value.path == "value"


@pytest.mark.parametrize("key", [_HostileString("bad\0key"), _HostileString("\udfff")])
def test_nonportable_mapping_key_subclasses_are_rejected(key: _HostileString) -> None:
    with pytest.raises(PortableValueError) as caught:
        freeze({key: "value"})
    assert caught.value.code == "PORTABLE_STRING_INVALID_UNICODE"


@pytest.mark.parametrize("payload", [{"value": "bad\0text"}, {"bad\0key": "value"}])
def test_direct_config_mapping_rejects_nul_as_nonportable_unicode(payload: dict[str, str]) -> None:
    with pytest.raises(ConfigCompileError) as caught:
        validate_config_mapping(payload)
    assert {item.code for item in caught.value.diagnostics} == {"PORTABLE_STRING_INVALID_UNICODE"}


def test_scalar_canonicalization_preserves_depth_and_node_budgets() -> None:
    at_depth_limit = {"outer": {"inner": _HostileInteger(3)}}
    validate_portable_value(at_depth_limit, max_depth=2, max_nodes=4)
    frozen = freeze(at_depth_limit)
    assert isinstance(frozen, FrozenDict)
    _assert_exact_scalar(frozen["outer"]["inner"], int, 3)

    too_deep = {"outer": {"inner": {"value": _HostileInteger(3)}}}
    with pytest.raises(PortableValueError) as depth_error:
        validate_portable_value(too_deep, max_depth=2)
    assert depth_error.value.code == "PORTABLE_VALUE_DEPTH_EXCEEDED"

    at_node_limit = {"values": [_HostileInteger(1), _HostileFloat(2.0)]}
    validate_portable_value(at_node_limit, max_nodes=4)
    over_node_limit = {"values": [_HostileInteger(1), _HostileFloat(2.0), _HostileString("three")]}
    with pytest.raises(PortableValueError) as node_error:
        validate_portable_value(over_node_limit, max_nodes=4)
    assert node_error.value.code == "PORTABLE_VALUE_NODE_LIMIT_EXCEEDED"


def test_programmatic_config_accepts_enum_scalars_and_locks_exact_builtins(component_world) -> None:
    component_world.register(
        "plugin://example/scalar-probe",
        "plugin",
        semantics={"plugin": {"role": "extension"}},
        config_schema={
            "type": "object",
            "properties": {
                "mode": {"type": "string"},
                "count": {"type": "integer"},
                "gain": {"type": "number"},
            },
            "additionalProperties": False,
        },
    )
    compiled = component_world.compiler().compile_mapping(
        {
            "schema": "fastsim/2",
            "name": "programmatic-scalars",
            "backend": "isaaclab",
            "scenario": {"scene": {}},
            "plugins": {
                "probe": {
                    "use": "plugin://example/scalar-probe",
                    "config": {"mode": _Mode.MANUAL, "count": _Count.ONE, "gain": _HostileFloat(1.25)},
                }
            },
        }
    )

    config = compiled.execution_plan.plugins["probe"]["config"]
    _assert_exact_scalar(config["mode"], str, "manual")
    _assert_exact_scalar(config["count"], int, 1)
    _assert_exact_scalar(config["gain"], float, 1.25)


@pytest.mark.parametrize("second_kind", ["oversized", "cycle", "hostile_scalar"])
def test_freeze_reads_flip_flop_mapping_exactly_once(second_kind: str) -> None:
    source = _FlipMapping(second_kind)

    frozen = freeze(source)

    assert source.items_calls == 1
    assert isinstance(frozen, FrozenDict)
    assert tuple(frozen) == ("safe",)
    _assert_exact_scalar(frozen["safe"], int, 7)

    validation_source = _FlipMapping(second_kind)
    validate_portable_value(validation_source)
    assert validation_source.items_calls == 1


@pytest.mark.parametrize("second_kind", ["oversized", "cycle", "hostile_scalar"])
def test_freeze_reads_flip_flop_sequence_exactly_once(second_kind: str) -> None:
    source = _FlipList(second_kind)

    frozen = freeze(source)

    assert source.iter_calls == 1
    assert isinstance(frozen, tuple)
    _assert_exact_scalar(frozen[0], int, 8)

    validation_source = _FlipList(second_kind)
    validate_portable_value(validation_source)
    assert validation_source.iter_calls == 1


@pytest.mark.parametrize("second_kind", ["oversized", "cycle", "hostile_scalar"])
def test_thaw_reads_flip_flop_tuple_exactly_once(second_kind: str) -> None:
    source = _FlipTuple(second_kind)

    mutable = thaw(source)

    assert source.iter_calls == 1
    assert isinstance(mutable, list)
    _assert_exact_scalar(mutable[0], int, 9)


def test_custom_container_snapshot_stops_at_the_node_budget() -> None:
    mapping = _CountingOversizedMapping()
    with pytest.raises(PortableValueError) as mapping_error:
        validate_portable_value(mapping, max_nodes=4)
    assert mapping_error.value.code == "PORTABLE_VALUE_NODE_LIMIT_EXCEEDED"
    assert mapping.items_calls == 1
    assert mapping.yielded == 4

    sequence = _CountingOversizedList()
    with pytest.raises(PortableValueError) as sequence_error:
        validate_portable_value(sequence, max_nodes=4)
    assert sequence_error.value.code == "PORTABLE_VALUE_NODE_LIMIT_EXCEEDED"
    assert sequence.iter_calls == 1
    assert sequence.yielded == 4


def test_node_budget_reserves_pending_siblings_before_descending() -> None:
    sequence = _CountingOversizedList()

    with pytest.raises(PortableValueError) as caught:
        validate_portable_value([sequence, 99], max_nodes=5)

    assert caught.value.code == "PORTABLE_VALUE_NODE_LIMIT_EXCEEDED"
    assert caught.value.path == "0"
    assert sequence.iter_calls == 1
    # Root + its two children leave two slots. One additional item is consumed
    # only as the over-limit sentinel and is never retained.
    assert sequence.yielded == 3


def test_node_budget_prevents_width_by_depth_snapshot_amplification() -> None:
    counter = {"iter_calls": 0, "yielded": 0}
    layered: Any | None = None
    for _ in range(5):
        layered = _LayeredSequence(layered, counter, width=30)

    with pytest.raises(PortableValueError) as caught:
        validate_portable_value(layered, max_nodes=50)

    assert caught.value.code == "PORTABLE_VALUE_NODE_LIMIT_EXCEEDED"
    assert counter == {"iter_calls": 2, "yielded": 50}


@pytest.mark.parametrize("container_type", [_GeneratedSequence, _GeneratedMapping])
@pytest.mark.parametrize("operation", ["validate", "freeze", "thaw"])
def test_generated_chain_retains_every_active_ancestor(
    container_type: Any,
    operation: str,
) -> None:
    state: dict[str, Any] = {
        "ancestor_alive": [],
        "identities": [],
        "source_reads": 0,
    }
    root = container_type(3, state)

    if operation == "validate":
        validate_portable_value(root, max_depth=3, max_nodes=4)
    elif operation == "freeze":
        freeze(root)
    else:
        thaw(root)

    assert state["source_reads"] == 4
    assert state["ancestor_alive"] == [True, True, True]
    assert len(state["identities"]) == 4
    assert len(set(state["identities"])) == 4


def test_validate_depth_boundary_reads_only_one_custom_sentinel() -> None:
    sequence = _CountingOversizedList()

    with pytest.raises(PortableValueError) as caught:
        validate_portable_value([sequence], max_depth=1)

    assert caught.value.code == "PORTABLE_VALUE_DEPTH_EXCEEDED"
    assert sequence.iter_calls == 1
    assert sequence.yielded == 1


@pytest.mark.parametrize(
    ("operation", "leaf_factory"),
    [(freeze, _CountingOversizedList), (thaw, _CountingOversizedTuple)],
)
def test_default_depth_boundary_reads_only_one_custom_sentinel(
    operation: Any,
    leaf_factory: Any,
) -> None:
    leaf = leaf_factory()
    value: Any = leaf
    for _ in range(MAX_PORTABLE_DEPTH):
        value = (value,)

    with pytest.raises(PortableValueError) as caught:
        operation(value)

    assert caught.value.code == "PORTABLE_VALUE_DEPTH_EXCEEDED"
    assert leaf.iter_calls == 1
    assert leaf.yielded == 1


def test_empty_container_is_allowed_at_depth_boundary() -> None:
    validate_portable_value([[]], max_depth=1)
    assert freeze([[]]) == ((),)


@pytest.mark.parametrize(
    ("argument", "value"),
    [
        ("max_depth", -1),
        ("max_depth", math.nan),
        ("max_depth", "1"),
        ("max_depth", True),
        ("max_depth", 1.0),
        ("max_depth", _HostileInteger(1)),
        ("max_nodes", 0),
        ("max_nodes", math.nan),
        ("max_nodes", "1"),
        ("max_nodes", True),
        ("max_nodes", 1.0),
        ("max_nodes", _HostileInteger(1)),
    ],
)
def test_public_limits_require_exact_integers(argument: str, value: Any) -> None:
    with pytest.raises(PortableValueError) as caught:
        validate_portable_value(None, **{argument: value})
    assert caught.value.code == "INVALID_PORTABLE_LIMIT"


def test_public_limit_boundaries_accept_exact_integers() -> None:
    validate_portable_value(None, max_depth=0, max_nodes=1)


@pytest.mark.parametrize("bad_name", ["bad\0field", "\ud800"])
def test_dataclass_field_names_reject_nonportable_unicode(bad_name: str) -> None:
    field = fields(_PortableDataclass)[0]
    original_name = field.name
    field.name = bad_name
    try:
        value = _PortableDataclass(first=7)
        value.__dict__[bad_name] = 7
        for operation in (validate_portable_value, freeze):
            with pytest.raises(PortableValueError) as caught:
                operation(value)
            assert caught.value.code == "PORTABLE_STRING_INVALID_UNICODE"
            assert caught.value.path == ""
    finally:
        field.name = original_name


def test_dataclass_field_names_are_canonicalized_and_collision_checked() -> None:
    first, second = fields(_PortableDataclass)
    original_names = (first.name, second.name)
    first.name = _AmbiguousString("same", 1)
    second.name = _AmbiguousString("same", 2)
    try:
        value = _PortableDataclass(first=7)
        value.__dict__["same"] = 7
        for operation in (validate_portable_value, freeze):
            with pytest.raises(PortableValueError) as caught:
                operation(value)
            assert caught.value.code == "DUPLICATE_PORTABLE_KEY"
            assert caught.value.path == ""
    finally:
        first.name, second.name = original_names


def test_dataclass_scalar_subclass_field_name_becomes_exact_builtin() -> None:
    field = fields(_PortableDataclass)[0]
    original_name = field.name
    field.name = _HostileString("first")
    try:
        frozen = freeze(_PortableDataclass(first=7))
        key = next(iter(frozen))
        _assert_exact_scalar(key, str, "first")
    finally:
        field.name = original_name


def test_dataclass_non_string_field_name_fails_like_mapping_key() -> None:
    field = fields(_PortableDataclass)[0]
    original_name = field.name
    field.name = 7  # type: ignore[assignment]
    try:
        with pytest.raises(PortableValueError) as caught:
            validate_portable_value(_PortableDataclass(first=7))
        assert caught.value.code == "STRING_KEY_REQUIRED"
        assert caught.value.path == ""
    finally:
        field.name = original_name


def test_dataclass_getter_failure_reports_the_child_path() -> None:
    with pytest.raises(PortableValueError) as caught:
        freeze({"nested": _ExplodingDataclass(value=7)})
    assert caught.value.code == "PORTABLE_VALUE_INSPECTION_FAILED"
    assert caught.value.path == "nested.value"
    assert caught.value.actual == "RuntimeError"


def test_frozendict_normalizes_ordinary_iterable_failures() -> None:
    with pytest.raises(PortableValueError) as caught:
        FrozenDict(_RuntimeErrorPairs())
    assert caught.value.code == "PORTABLE_VALUE_INSPECTION_FAILED"
    assert caught.value.actual == "RuntimeError"
