"""Deeply immutable configuration values and canonical serialization."""

from __future__ import annotations

import gc
import hashlib
import json
import math
from collections.abc import Iterable, Iterator, Mapping
from dataclasses import _FIELD, Field, dataclass
from types import MappingProxyType
from typing import Any, Generic, Literal, TypeVar, overload

from .paths import encode_path_segment

K = TypeVar("K", bound=str)
V = TypeVar("V")

# These limits are part of the portable FastSim data model.  The integer
# bound stays below Python's minimum configurable decimal conversion limit,
# so accepted values serialize independently of sys.int_max_str_digits.
MAX_PORTABLE_DEPTH = 128
MAX_PORTABLE_NODES = 100_000
MAX_PORTABLE_INTEGER_BITS = 2_048
MAX_PORTABLE_STRING_BYTES = 1 * 1024 * 1024
MAX_PORTABLE_KEY_BYTES = 1 * 1024
MAX_PORTABLE_AGGREGATE_TEXT_BYTES = 16 * 1024 * 1024
MAX_CANONICAL_PAYLOAD_BYTES = 128 * 1024 * 1024
_MAX_STATIC_MRO_ENTRIES = 1_024
_UTF8_SCAN_CHUNK_CODEPOINTS = 4_096
# A default portable traversal can reach at most one segment beyond each
# admitted nesting level. Mapping keys may double in UTF-8 size when dots and
# backslashes are escaped; the extra byte per segment covers separators and is
# also more than enough for sequence indices under the node budget.
_MAX_PORTABLE_DIAGNOSTIC_PATH_SEGMENTS = MAX_PORTABLE_DEPTH + 1
_MAX_PORTABLE_DIAGNOSTIC_PATH_BYTES = _MAX_PORTABLE_DIAGNOSTIC_PATH_SEGMENTS * (2 * MAX_PORTABLE_KEY_BYTES + 1)
_PORTABLE_DIAGNOSTIC_PATH_OMITTED = "<portable-path-exceeds-diagnostic-budget>"

_NOT_A_PORTABLE_SCALAR = object()
_TYPE_DICTIONARY_DESCRIPTOR = type.__dict__["__dict__"]
_MAPPING_PROXY_TYPE: type[MappingProxyType[str, object]] = type(MappingProxyType({}))

_SAFE_TYPE_NAMES: tuple[tuple[type[Any], str], ...] = (
    (type(None), "NoneType"),
    (bool, "bool"),
    (int, "int"),
    (float, "float"),
    (str, "str"),
    (list, "list"),
    (tuple, "tuple"),
    (dict, "dict"),
    (set, "set"),
    (frozenset, "frozenset"),
    (bytes, "bytes"),
    (bytearray, "bytearray"),
    (memoryview, "memoryview"),
    (type, "type"),
    (AttributeError, "AttributeError"),
    (OSError, "OSError"),
    (OverflowError, "OverflowError"),
    (RecursionError, "RecursionError"),
    (RuntimeError, "RuntimeError"),
    (TypeError, "TypeError"),
    (UnicodeDecodeError, "UnicodeDecodeError"),
    (UnicodeEncodeError, "UnicodeEncodeError"),
    (ValueError, "ValueError"),
)


@dataclass(frozen=True, slots=True)
class _PathRef:
    """One parent-linked portable path segment rendered only on failure."""

    parent: _PathRef | None
    segment: str | int


_TraversalPath = _PathRef | None
_PortablePath = str | _PathRef | None


def _render_portable_path(path: _PortablePath) -> str:
    if type(path) is str:
        # Every code point occupies at least one UTF-8 byte. Reject an
        # obviously oversized exact path before allocating an encoded copy.
        if str.__len__(path) > _MAX_PORTABLE_DIAGNOSTIC_PATH_BYTES:
            return _PORTABLE_DIAGNOSTIC_PATH_OMITTED
        path_bytes, failure = _bounded_utf8_byte_length(
            path,
            max_bytes=_MAX_PORTABLE_DIAGNOSTIC_PATH_BYTES,
        )
        if failure is not None or path_bytes is None:
            return _PORTABLE_DIAGNOSTIC_PATH_OMITTED
        return path
    if path is None:
        return ""
    segments: list[str] = []
    rendered_bytes = 0
    current: _PathRef | None = path
    while current is not None:
        segment = encode_path_segment(current.segment)
        segment_bytes = len(str.encode(segment, "utf-8", "strict"))
        rendered_bytes += segment_bytes + bool(segments)
        if rendered_bytes > _MAX_PORTABLE_DIAGNOSTIC_PATH_BYTES:
            return _PORTABLE_DIAGNOSTIC_PATH_OMITTED
        segments.append(segment)
        current = current.parent
    return ".".join(reversed(segments))


class PortableValueError(Exception):
    """A deterministic rejection from the portable value boundary."""

    def __init__(
        self,
        code: str,
        message: str,
        *,
        path: _PortablePath = "",
        actual: str | None = None,
    ) -> None:
        self.code = code
        self.message = message
        self.path = _render_portable_path(path)
        self.actual = actual
        super().__init__(message)


class FrozenDict(Mapping[K, V], Generic[K, V]):
    """A hashable immutable mapping with deterministic key order."""

    __slots__ = ("_hash", "_items", "_mapping")

    def __init__(self, values: Mapping[K, V] | Iterable[tuple[K, V]] = ()) -> None:
        items, failure = _frozen_dict_items_result(values)
        values = ()
        if failure is not None:
            _raise_portable_failure(failure)
        assert items is not None
        self._items = items
        self._mapping = MappingProxyType(dict(items))
        self._hash: int | None = None

    @classmethod
    def _from_canonical_items(cls, values: Iterable[tuple[str, V]]) -> FrozenDict[str, V]:
        """Build from keys already validated by the owning portable traversal."""

        instance = cls.__new__(cls)
        items = tuple(sorted(values, key=lambda item: item[0]))
        instance._items = items
        instance._mapping = MappingProxyType(dict(items))
        instance._hash = None
        return instance

    def __getitem__(self, key: K) -> V:
        return self._mapping[key]

    def __iter__(self) -> Iterator[K]:
        return iter(self._mapping)

    def __len__(self) -> int:
        return len(self._mapping)

    def __repr__(self) -> str:
        return f"FrozenDict({dict(self._items)!r})"

    def __hash__(self) -> int:
        if self._hash is None:
            self._hash = hash(self._items)
        return self._hash


ImmutableValue = None | bool | int | float | str | tuple["ImmutableValue", ...] | FrozenDict[str, "ImmutableValue"]


def _frozendict_items_if_consistent(
    value: object,
    *,
    enforce_portable_key_budget: bool = False,
) -> tuple[tuple[str, object], ...] | None:
    """Capture exact immutable mapping storage without invoking caller protocols."""

    if type(value) is not FrozenDict:
        return None
    try:
        items = object.__getattribute__(value, "_items")
        mapping = object.__getattribute__(value, "_mapping")
        if (
            type(items) is not tuple
            or type(mapping) is not _MAPPING_PROXY_TYPE
            or tuple.__len__(items) >= MAX_PORTABLE_NODES
        ):
            return None
        # An exact mappingproxy may still wrap a dict subtype or an arbitrary
        # Mapping. GC traversal exposes its backing object without invoking
        # that object's mapping protocols. Uninspectable storage fails closed.
        referents = gc.get_referents(mapping)
        if len(referents) != 1 or type(referents[0]) is not dict:
            return None
        backing = referents[0]
        if dict.__len__(backing) != tuple.__len__(items):
            return None
        backing_items = tuple(dict.items(backing))
        if tuple.__len__(items) != len(backing_items):
            return None
        # Inspect every key before comparing or looking up any key. Even an
        # exact dict can contain a hostile key that hashes like an exact str.
        if any(type(key) is not str for key, _ in backing_items):
            return None
        for pair in tuple.__iter__(items):
            if type(pair) is not tuple or tuple.__len__(pair) != 2:
                return None
            if type(pair[0]) is not str:
                return None
        previous_key: str | None = None
        for (key, item), (backing_key, backing_item) in zip(items, backing_items, strict=True):
            if "\x00" in key or any(0xD800 <= ord(character) <= 0xDFFF for character in key):
                return None
            # FrozenDict.__init__ stores exact string keys in strictly sorted
            # order.  Requiring that invariant before any conversion prevents
            # a forged mappingproxy from making duplicate or reordered private
            # items appear like a constructor-produced snapshot.
            if previous_key is not None and key <= previous_key:
                return None
            if key != backing_key or backing_item is not item:
                return None
            previous_key = key
        if object.__getattribute__(value, "_items") is not items:
            return None
        if object.__getattribute__(value, "_mapping") is not mapping:
            return None
        if enforce_portable_key_budget:
            # Validate every catalog key from the captured tuple with the same
            # V7 mapping-key and aggregate-text budget implementation used by
            # portable values. Values remain deliberately uninspected so an
            # unselected plugin record cannot execute caller protocols. Other
            # mappings are validated once when their captured graph is frozen.
            portable_keys = freeze({key: None for key, _ in tuple.__iter__(items)})
            if type(portable_keys) is not FrozenDict or tuple(portable_keys) != tuple(key for key, _ in items):
                return None
        if object.__getattribute__(value, "_items") is not items:
            return None
        if object.__getattribute__(value, "_mapping") is not mapping:
            return None
    except Exception:
        return None
    return items


_TransformMode = Literal["validate", "freeze", "snapshot", "thaw"]
_ContainerKind = Literal["mapping", "sequence"]


@dataclass(frozen=True, slots=True)
class _VisitFrame:
    value: Any
    path: _TraversalPath
    depth: int


@dataclass(frozen=True, slots=True)
class _FinishFrame:
    kind: _ContainerKind
    # The active ancestor itself must remain alive until this frame is popped.
    # Retaining only ``id(source)`` permits allocator identity reuse by a
    # dynamically generated descendant and can create a false cycle.
    source: Any
    keys: tuple[str, ...]
    child_count: int


@dataclass(frozen=True, slots=True)
class _AdmittedText:
    """One bounded scan plus its exact detached value and source anchor."""

    source: str
    canonical: str
    utf8_bytes: int


@dataclass(slots=True)
class _TextBudget:
    """Occurrence-based UTF-8 accounting shared by one graph traversal."""

    total_bytes: int = 0
    validate_unicode: bool = True
    # Keep a strong reference beside each identity so a generated scalar cannot
    # be released and have its identity reused during the same traversal.
    admitted_text: dict[int, _AdmittedText] | None = None

    def __post_init__(self) -> None:
        self.admitted_text = {}

    def canonicalize_and_admit(
        self,
        value: str,
        *,
        path: _PortablePath,
        mapping_key: bool,
    ) -> str:
        """Detach and scan one identity once, but charge every occurrence."""

        assert self.admitted_text is not None
        identity = id(value)
        cached = self.admitted_text.get(identity)
        if cached is not None and cached.source is value:
            canonical = cached.canonical
            byte_length = cached.utf8_bytes
            _validate_portable_string_byte_length(
                byte_length,
                path=path,
                mapping_key=mapping_key,
            )
        else:
            byte_limit = MAX_PORTABLE_KEY_BYTES if mapping_key else MAX_PORTABLE_STRING_BYTES
            admitted, failure = _admit_bounded_text(
                value,
                max_bytes=byte_limit,
                errors="strict" if self.validate_unicode else "surrogatepass",
            )
            if failure is not None or admitted is None:
                _raise_portable_text_admission_failure(
                    failure or "unavailable",
                    path=path,
                    mapping_key=mapping_key,
                )
            assert admitted is not None
            canonical = admitted.canonical
            byte_length = admitted.utf8_bytes
            self.admitted_text[identity] = admitted
        self.total_bytes += byte_length
        if self.total_bytes > MAX_PORTABLE_AGGREGATE_TEXT_BYTES:
            raise PortableValueError(
                "PORTABLE_TEXT_BUDGET_EXCEEDED",
                f"portable text occurrences may contain at most {MAX_PORTABLE_AGGREGATE_TEXT_BYTES} UTF-8 bytes",
                path=path,
                actual="str",
            )
        return canonical

    def clear(self) -> None:
        if self.admitted_text is not None:
            self.admitted_text.clear()


@dataclass(frozen=True, slots=True)
class _PortableFailure:
    """Detached fields used to cross a public portable-value boundary safely."""

    code: str
    message: str
    path: str = ""
    actual: str | None = None


def validate_portable_value(
    value: Any,
    *,
    allow_tuples: bool = True,
    allow_dataclasses: bool = True,
    max_depth: int = MAX_PORTABLE_DEPTH,
    max_nodes: int = MAX_PORTABLE_NODES,
    _validate_unicode: bool = True,
) -> None:
    """Validate one finite, acyclic and topology-bounded portable value graph.

    Each container is inspected exactly once by an iterative traversal. Shared
    acyclic subgraphs are accepted; only an object reached again while it is
    still an ancestor is a cycle.
    """

    _, failure = _portable_transform_result(
        value,
        mode="validate",
        allow_tuples=allow_tuples,
        allow_dataclasses=allow_dataclasses,
        max_depth=max_depth,
        max_nodes=max_nodes,
        validate_unicode=_validate_unicode,
        unexpected_code="PORTABLE_VALUE_VALIDATION_FAILED",
        unexpected_message="portable value changed or could not be validated safely",
    )
    value = None
    if failure is not None:
        _raise_portable_failure(failure)


def _portable_transform_result(
    value: Any,
    *,
    mode: _TransformMode,
    allow_tuples: bool,
    allow_dataclasses: bool,
    max_depth: int,
    max_nodes: int,
    validate_unicode: bool,
    unexpected_code: str,
    unexpected_message: str,
) -> tuple[Any, _PortableFailure | None]:
    """Run a transform and return only detached failure fields.

    Returning normally is intentional: traceback frames from the traversal are
    discarded before a public wrapper raises a new typed error, so a rejected
    caller graph cannot remain owned by the escaped exception.
    """

    result: Any = None
    failure: _PortableFailure | None = None
    try:
        result = _transform_portable_graph(
            value,
            mode=mode,
            allow_tuples=allow_tuples,
            allow_dataclasses=allow_dataclasses,
            max_depth=max_depth,
            max_nodes=max_nodes,
            validate_unicode=validate_unicode,
        )
    except PortableValueError as exc:
        failure = _detached_portable_failure(exc)
    except Exception as exc:
        failure = _PortableFailure(
            unexpected_code,
            unexpected_message,
            actual=_safe_type_name(type(exc)),
        )
    return result, failure


def _detached_portable_failure(error: PortableValueError) -> _PortableFailure:
    fallback = _PortableFailure(
        "PORTABLE_VALUE_INSPECTION_FAILED",
        "portable value could not be inspected safely",
        actual="unavailable",
    )
    if type(error) is PortableValueError:
        code = error.code
        message = error.message
        path = error.path
        actual = error.actual
        if type(code) is str and type(message) is str and type(path) is str and (actual is None or type(actual) is str):
            failure = _PortableFailure(code, message, path, actual)
        else:
            failure = fallback
    else:
        failure = fallback
    # Break the traceback/frame cycle immediately. The exception is never
    # re-raised; only the exact immutable fields above leave this helper.
    try:
        error.__traceback__ = None
        error.__cause__ = None
        error.__context__ = None
    except BaseException:
        pass
    return failure


def _raise_portable_failure(failure: _PortableFailure) -> None:
    raise PortableValueError(
        failure.code,
        failure.message,
        path=failure.path,
        actual=failure.actual,
    ) from None


def _frozen_dict_items_result(
    values: Mapping[K, V] | Iterable[tuple[K, V]],
) -> tuple[tuple[tuple[str, V], ...] | None, _PortableFailure | None]:
    """Build detached keys without allowing a failed constructor to own input."""

    text_budget = _TextBudget()
    try:
        materialized = dict(values)
        canonical: dict[str, V] = {}
        for key, item in materialized.items():
            canonical_key = _canonical_builtin_scalar(
                key,
                mapping_key=True,
                path="",
                validate_unicode=True,
                text_budget=text_budget,
            )
            if type(canonical_key) is not str:
                raise PortableValueError(
                    "STRING_KEY_REQUIRED",
                    "FrozenDict keys must be strings",
                    actual=_safe_type_name(type(key)),
                )
            if canonical_key in canonical:
                raise PortableValueError(
                    "DUPLICATE_PORTABLE_KEY",
                    "FrozenDict keys must remain unique after portable string canonicalization",
                    actual="str",
                )
            canonical[canonical_key] = item
        return tuple(sorted(canonical.items(), key=lambda item: item[0])), None
    except PortableValueError as exc:
        return None, _detached_portable_failure(exc)
    except Exception as exc:
        return (
            None,
            _PortableFailure(
                "PORTABLE_VALUE_INSPECTION_FAILED",
                "FrozenDict input could not be materialized safely",
                actual=_safe_type_name(type(exc)),
            ),
        )
    finally:
        text_budget.clear()


def _transform_portable_graph(
    value: Any,
    *,
    mode: _TransformMode,
    allow_tuples: bool,
    allow_dataclasses: bool,
    max_depth: int,
    max_nodes: int,
    validate_unicode: bool,
) -> Any:
    text_budget = _TextBudget(validate_unicode=validate_unicode)
    try:
        return _transform_portable_graph_with_budget(
            value,
            mode=mode,
            allow_tuples=allow_tuples,
            allow_dataclasses=allow_dataclasses,
            max_depth=max_depth,
            max_nodes=max_nodes,
            text_budget=text_budget,
        )
    finally:
        text_budget.clear()


def _transform_portable_graph_with_budget(
    value: Any,
    *,
    mode: _TransformMode,
    allow_tuples: bool,
    allow_dataclasses: bool,
    max_depth: int,
    max_nodes: int,
    text_budget: _TextBudget,
) -> Any:
    _validate_portable_limits(max_depth=max_depth, max_nodes=max_nodes)

    stack: list[_VisitFrame | _FinishFrame] = [_VisitFrame(value=value, path=None, depth=0)]
    active_containers: set[int] = set()
    results: list[Any] = []
    visited_nodes = 0
    # Every node occurrence is admitted before its visit frame is scheduled.
    # Unlike ``visited_nodes``, this counter therefore includes pending siblings
    # and descendants and is the authoritative global allocation budget.
    admitted_nodes = 1
    while stack:
        frame = stack.pop()
        if type(frame) is _FinishFrame:
            if frame.child_count:
                transformed_children = results[-frame.child_count :]
                del results[-frame.child_count :]
            else:
                transformed_children = []
            active_containers.remove(id(frame.source))
            if mode == "validate":
                results.append(None)
            elif frame.kind == "mapping":
                mapping = dict(zip(frame.keys, transformed_children, strict=True))
                results.append(FrozenDict._from_canonical_items(mapping.items()) if mode == "freeze" else mapping)
            else:
                results.append(tuple(transformed_children) if mode == "freeze" else transformed_children)
            continue

        current = frame.value
        path = frame.path
        if frame.depth > max_depth:
            _raise_depth_limit(max_depth, path)
        visited_nodes += 1
        if visited_nodes > max_nodes:
            _raise_node_limit(max_nodes, path)

        scalar = _validated_builtin_scalar(current, path, text_budget=text_budget)
        if scalar is not _NOT_A_PORTABLE_SCALAR:
            results.append(None if mode == "validate" else scalar)
            continue

        is_mapping, is_sequence, dataclass_fields = _portable_container_shape(
            current,
            mode=mode,
            allow_tuples=allow_tuples,
            allow_dataclasses=allow_dataclasses,
            path=path,
        )
        if not (is_mapping or is_sequence or dataclass_fields is not None):
            model = "portable immutable" if mode == "thaw" else "portable YAML/JSON/TOML configuration"
            raise PortableValueError(
                "UNSUPPORTED_CONFIG_VALUE",
                f"value is outside the {model} model",
                path=path,
                actual=_safe_type_name(type(current)),
            )

        identity = id(current)
        if identity in active_containers:
            raise PortableValueError(
                "PORTABLE_VALUE_CYCLE",
                "portable configuration values cannot contain reference cycles",
                path=path,
                actual=_safe_type_name(type(current)),
            )
        active_containers.add(identity)
        at_depth_boundary = frame.depth == max_depth
        remaining_nodes = 0 if at_depth_boundary else max_nodes - admitted_nodes
        try:
            if is_mapping:
                keys, children = _snapshot_mapping(
                    current,
                    path,
                    remaining_nodes,
                    max_nodes,
                    max_depth=max_depth,
                    at_depth_boundary=at_depth_boundary,
                    text_budget=text_budget,
                )
                kind: _ContainerKind = "mapping"
            elif is_sequence:
                keys = ()
                children = _snapshot_sequence(
                    current,
                    path,
                    remaining_nodes,
                    max_nodes,
                    max_depth=max_depth,
                    at_depth_boundary=at_depth_boundary,
                )
                kind = "sequence"
            else:
                keys, children = _snapshot_dataclass(
                    current,
                    dataclass_fields,
                    path,
                    remaining_nodes,
                    max_nodes,
                    max_depth=max_depth,
                    at_depth_boundary=at_depth_boundary,
                    text_budget=text_budget,
                )
                kind = "mapping"
        except Exception:
            active_containers.remove(identity)
            raise

        admitted_nodes += len(children)
        stack.append(_FinishFrame(kind=kind, source=current, keys=keys, child_count=len(children)))
        for child, child_path in reversed(children):
            stack.append(_VisitFrame(value=child, path=child_path, depth=frame.depth + 1))

    if len(results) != 1:  # pragma: no cover - internal traversal invariant
        raise PortableValueError(
            "PORTABLE_VALUE_INSPECTION_FAILED",
            "portable graph traversal produced an inconsistent result",
        )
    return results[0]


def _validate_portable_limits(*, max_depth: int, max_nodes: int) -> None:
    if type(max_depth) is not int or max_depth < 0 or type(max_nodes) is not int or max_nodes < 1:
        raise PortableValueError(
            "INVALID_PORTABLE_LIMIT",
            "max_depth must be an exact non-negative integer and max_nodes must be an exact positive integer",
        )


def _portable_container_shape(
    value: Any,
    *,
    mode: _TransformMode,
    allow_tuples: bool,
    allow_dataclasses: bool,
    path: _TraversalPath,
) -> tuple[bool, bool, dict[Any, Any] | None]:
    """Classify a value without consulting an instance ``__class__`` hook."""

    actual_type = type(value)
    type_mro, failure = _static_type_mro(actual_type)
    if failure is not None:
        raise PortableValueError(
            "PORTABLE_VALUE_INSPECTION_FAILED",
            "portable value type could not be inspected safely",
            path=path,
            actual=failure,
        )
    is_mapping = any(
        candidate is dict or candidate is Mapping or candidate is MappingProxyType for candidate in type_mro
    )
    is_list = any(candidate is list for candidate in type_mro)
    is_tuple = any(candidate is tuple for candidate in type_mro)
    is_sequence = is_list or (allow_tuples and is_tuple)
    dataclass_fields: dict[Any, Any] | None = None
    if mode != "thaw" and allow_dataclasses and not any(candidate is type for candidate in type_mro):
        dataclass_fields = _static_dataclass_fields(type_mro, path=path)
    return is_mapping, is_sequence, dataclass_fields


def _safe_type_name(value_type: type[Any]) -> str:
    for candidate, name in _SAFE_TYPE_NAMES:
        if value_type is candidate:
            return name
    return "unavailable"


def _static_type_mro(value_type: type[Any]) -> tuple[tuple[type[Any], ...], str | None]:
    """Return the real bounded MRO without consulting metaclass descriptors."""

    try:
        type_mro = type.mro(value_type)
    except Exception as exc:
        return (), _safe_type_name(type(exc))
    if type(type_mro) is not list or list.__len__(type_mro) > _MAX_STATIC_MRO_ENTRIES:
        return (), "unavailable"
    return tuple(list.__iter__(type_mro)), None


def _static_dataclass_fields(
    type_mro: tuple[type[Any], ...],
    *,
    path: _TraversalPath,
) -> dict[Any, Any] | None:
    """Read the real dataclass field table without metaclass descriptor lookup."""

    for candidate in type_mro:
        try:
            namespace = _TYPE_DICTIONARY_DESCRIPTOR.__get__(candidate, type)
        except Exception as exc:
            failure = _safe_type_name(type(exc))
            namespace = None
        else:
            failure = None
        if failure is not None or type(namespace) is not MappingProxyType:
            raise PortableValueError(
                "PORTABLE_VALUE_INSPECTION_FAILED",
                "portable value type could not be inspected safely",
                path=path,
                actual=failure or "unavailable",
            )
        if "__dataclass_fields__" not in namespace:
            continue
        raw_fields = namespace["__dataclass_fields__"]
        if type(raw_fields) is not dict:
            raise PortableValueError(
                "PORTABLE_VALUE_INSPECTION_FAILED",
                "dataclass fields could not be inspected safely",
                path=path,
                actual=_safe_type_name(type(raw_fields)),
            )
        return raw_fields
    return None


def _snapshot_mapping(
    value: Mapping[Any, Any],
    path: _TraversalPath,
    remaining_nodes: int,
    max_nodes: int,
    *,
    max_depth: int,
    at_depth_boundary: bool,
    text_budget: _TextBudget,
) -> tuple[tuple[str, ...], tuple[tuple[Any, _PathRef], ...]]:
    exact_size: int | None = None
    try:
        if type(value) is dict:
            exact_size = dict.__len__(value)
            source = iter(dict.items(value))
        elif type(value) is FrozenDict:
            frozen_items = object.__getattribute__(value, "_items")
            exact_size = tuple.__len__(frozen_items)
            source = tuple.__iter__(frozen_items)
        else:
            source = iter(value.items())
    except Exception as exc:
        failure = _safe_type_name(type(exc))
        source = iter(())
    else:
        failure = None
    if failure is not None:
        raise PortableValueError(
            "PORTABLE_VALUE_INSPECTION_FAILED",
            "mapping values could not be inspected safely",
            path=path,
            actual=failure,
        )
    if exact_size is not None and exact_size > remaining_nodes:
        _raise_child_limit(
            max_nodes=max_nodes,
            max_depth=max_depth,
            path=path,
            at_depth_boundary=at_depth_boundary,
        )

    keys: list[str] = []
    children: list[tuple[Any, _PathRef]] = []
    canonical_keys: set[str] = set()
    while True:
        try:
            pair = next(source)
        except StopIteration:
            break
        except Exception as exc:
            failure = _safe_type_name(type(exc))
            source = iter(())
            keys.clear()
            children.clear()
            canonical_keys.clear()
            pair = None
            raise PortableValueError(
                "PORTABLE_VALUE_INSPECTION_FAILED",
                "mapping values could not be inspected safely",
                path=path,
                actual=failure,
            ) from None
        try:
            key, item = pair
        except Exception as exc:
            failure = _safe_type_name(type(exc))
            source = iter(())
            keys.clear()
            children.clear()
            canonical_keys.clear()
            pair = None
            raise PortableValueError(
                "PORTABLE_VALUE_INSPECTION_FAILED",
                "mapping entries could not be inspected safely",
                path=path,
                actual=failure,
            ) from None
        if len(children) >= remaining_nodes:
            _raise_child_limit(
                max_nodes=max_nodes,
                max_depth=max_depth,
                path=path,
                at_depth_boundary=at_depth_boundary,
            )
        canonical_key = _canonical_builtin_scalar(
            key,
            mapping_key=True,
            path=path,
            validate_unicode=text_budget.validate_unicode,
            text_budget=text_budget,
        )
        if type(canonical_key) is not str:
            raise PortableValueError(
                "STRING_KEY_REQUIRED",
                "all configuration mapping keys must be strings",
                path=path,
                actual=_safe_type_name(type(key)),
            )
        if canonical_key in canonical_keys:
            raise PortableValueError(
                "DUPLICATE_PORTABLE_KEY",
                "mapping keys must remain unique after portable string canonicalization",
                path=path,
                actual="str",
            )
        canonical_keys.add(canonical_key)
        keys.append(canonical_key)
        children.append((item, _PathRef(path, canonical_key)))
    return tuple(keys), tuple(children)


def _snapshot_sequence(
    value: list[Any] | tuple[Any, ...],
    path: _TraversalPath,
    remaining_nodes: int,
    max_nodes: int,
    *,
    max_depth: int,
    at_depth_boundary: bool,
) -> tuple[tuple[Any, _PathRef], ...]:
    exact_size: int | None = None
    try:
        if type(value) is list:
            exact_size = list.__len__(value)
            source = list.__iter__(value)
        elif type(value) is tuple:
            exact_size = tuple.__len__(value)
            source = tuple.__iter__(value)
        else:
            source = iter(value)
    except Exception as exc:
        failure = _safe_type_name(type(exc))
        source = iter(())
    else:
        failure = None
    if failure is not None:
        raise PortableValueError(
            "PORTABLE_VALUE_INSPECTION_FAILED",
            "sequence values could not be inspected safely",
            path=path,
            actual=failure,
        )
    if exact_size is not None and exact_size > remaining_nodes:
        _raise_child_limit(
            max_nodes=max_nodes,
            max_depth=max_depth,
            path=path,
            at_depth_boundary=at_depth_boundary,
        )

    children: list[tuple[Any, _PathRef]] = []
    index = 0
    while True:
        try:
            item = next(source)
        except StopIteration:
            break
        except Exception as exc:
            failure = _safe_type_name(type(exc))
            source = iter(())
            children.clear()
            item = None
            raise PortableValueError(
                "PORTABLE_VALUE_INSPECTION_FAILED",
                "sequence values could not be inspected safely",
                path=path,
                actual=failure,
            ) from None
        if len(children) >= remaining_nodes:
            _raise_child_limit(
                max_nodes=max_nodes,
                max_depth=max_depth,
                path=path,
                at_depth_boundary=at_depth_boundary,
            )
        children.append((item, _PathRef(path, index)))
        index += 1
    return tuple(children)


def _snapshot_dataclass(
    value: Any,
    dataclass_fields: dict[Any, Any],
    path: _TraversalPath,
    remaining_nodes: int,
    max_nodes: int,
    *,
    max_depth: int,
    at_depth_boundary: bool,
    text_budget: _TextBudget,
) -> tuple[tuple[str, ...], tuple[tuple[Any, _PathRef], ...]]:
    if dict.__len__(dataclass_fields) > remaining_nodes:
        _raise_child_limit(
            max_nodes=max_nodes,
            max_depth=max_depth,
            path=path,
            at_depth_boundary=at_depth_boundary,
        )

    keys: list[str] = []
    children: list[tuple[Any, _PathRef]] = []
    canonical_keys: set[str] = set()
    try:
        field_items = tuple(dict.items(dataclass_fields))
    except Exception as exc:
        failure = _safe_type_name(type(exc))
        field_items = ()
    else:
        failure = None
    if failure is not None:
        raise PortableValueError(
            "PORTABLE_VALUE_INSPECTION_FAILED",
            "dataclass fields could not be inspected safely",
            path=path,
            actual=failure,
        )
    for _, field in field_items:
        try:
            if type(field) is not Field:
                raise TypeError
            field_type = object.__getattribute__(field, "_field_type")
            if field_type is not _FIELD:
                continue
            raw_name = object.__getattribute__(field, "name")
        except Exception as exc:
            failure = _safe_type_name(type(exc))
            raw_name = None
        else:
            failure = None
        if failure is not None:
            raise PortableValueError(
                "PORTABLE_VALUE_INSPECTION_FAILED",
                "dataclass fields could not be inspected safely",
                path=path,
                actual=failure,
            )
        canonical_failure: tuple[str, str, str | None] | None = None
        try:
            canonical_key = _canonical_builtin_scalar(
                raw_name,
                mapping_key=True,
                path=path,
                validate_unicode=text_budget.validate_unicode,
                text_budget=text_budget,
            )
        except PortableValueError as exc:
            canonical_failure = (exc.code, exc.message, exc.actual)
            canonical_key = _NOT_A_PORTABLE_SCALAR
        except Exception as exc:
            canonical_failure = (
                "PORTABLE_VALUE_INSPECTION_FAILED",
                "dataclass field names could not be inspected safely",
                _safe_type_name(type(exc)),
            )
            canonical_key = _NOT_A_PORTABLE_SCALAR
        if canonical_failure is not None:
            raise PortableValueError(
                canonical_failure[0],
                canonical_failure[1],
                path=path,
                actual=canonical_failure[2],
            )
        if type(canonical_key) is not str:
            raise PortableValueError(
                "STRING_KEY_REQUIRED",
                "all dataclass field names must be strings",
                path=path,
                actual=_safe_type_name(type(raw_name)),
            )
        if canonical_key in canonical_keys:
            raise PortableValueError(
                "DUPLICATE_PORTABLE_KEY",
                "dataclass field names must remain unique after portable string canonicalization",
                path=path,
                actual="str",
            )
        canonical_keys.add(canonical_key)
        child_path = _PathRef(path, canonical_key)
        try:
            child = getattr(value, canonical_key)
        except Exception as exc:
            failure = _safe_type_name(type(exc))
            child = None
        else:
            failure = None
        if failure is not None:
            raise PortableValueError(
                "PORTABLE_VALUE_INSPECTION_FAILED",
                "dataclass field value could not be inspected safely",
                path=child_path,
                actual=failure,
            )
        keys.append(canonical_key)
        children.append((child, child_path))
    return tuple(keys), tuple(children)


def _raise_node_limit(max_nodes: int, path: _TraversalPath) -> None:
    raise PortableValueError(
        "PORTABLE_VALUE_NODE_LIMIT_EXCEEDED",
        f"portable values may contain at most {max_nodes} nodes",
        path=path,
    )


def _raise_depth_limit(max_depth: int, path: _TraversalPath) -> None:
    raise PortableValueError(
        "PORTABLE_VALUE_DEPTH_EXCEEDED",
        f"portable values may contain at most {max_depth} nested levels",
        path=path,
    )


def _raise_child_limit(
    *,
    max_nodes: int,
    max_depth: int,
    path: _TraversalPath,
    at_depth_boundary: bool,
) -> None:
    if at_depth_boundary:
        _raise_depth_limit(max_depth, path)
    _raise_node_limit(max_nodes, path)


def _canonical_builtin_scalar(
    value: Any,
    *,
    mapping_key: bool,
    path: _PortablePath,
    validate_unicode: bool,
    text_budget: _TextBudget | None = None,
) -> Any:
    """Copy one scalar subclass into its exact portable built-in value.

    Calling the built-in descriptors directly deliberately bypasses hostile or
    surprising ``__str__``, ``__int__``, ``__index__`` and ``__float__``
    overrides while retaining support for useful programmatic values such as
    ``StrEnum`` and ``IntEnum``.
    """

    actual_type = type(value)
    if value is None or actual_type is bool:
        return value
    if actual_type is str:
        if text_budget is not None:
            return text_budget.canonicalize_and_admit(
                value,
                path=path,
                mapping_key=mapping_key,
            )
        return value
    if actual_type is int or actual_type is float:
        return value
    if actual_type is dict or actual_type is list or actual_type is tuple or actual_type is FrozenDict:
        return _NOT_A_PORTABLE_SCALAR
    type_mro, inspection_failure = _static_type_mro(actual_type)
    if inspection_failure is not None:
        raise PortableValueError(
            "PORTABLE_VALUE_INSPECTION_FAILED",
            "portable scalar type could not be inspected safely",
            actual=inspection_failure,
        )
    scalar_kind: type[Any] | None = None
    for candidate in type_mro:
        if candidate is str:
            scalar_kind = str
            break
        if candidate is int:
            scalar_kind = int
            break
        if candidate is float:
            scalar_kind = float
            break
    if scalar_kind is None:
        return _NOT_A_PORTABLE_SCALAR
    if scalar_kind is str:
        if text_budget is not None:
            return text_budget.canonicalize_and_admit(
                value,
                path=path,
                mapping_key=mapping_key,
            )
        _preflight_portable_string_bytes(
            value,
            mapping_key=mapping_key,
            path=path,
            validate_unicode=validate_unicode,
        )
    detached: Any = _NOT_A_PORTABLE_SCALAR
    try:
        if scalar_kind is str:
            detached = str.__str__(value)
        elif scalar_kind is int:
            detached = int.__index__(value)
        else:
            detached = float.__float__(value)
    except Exception as exc:
        inspection_failure = _safe_type_name(type(exc))
    if inspection_failure is not None:
        raise PortableValueError(
            "PORTABLE_VALUE_INSPECTION_FAILED",
            "portable scalar type could not be inspected safely",
            actual=inspection_failure,
        )
    if type(detached) is not scalar_kind:
        raise PortableValueError(
            "PORTABLE_VALUE_INSPECTION_FAILED",
            "portable scalar subclass could not be detached safely",
            actual=_safe_type_name(type(detached)),
        )
    return detached


def _preflight_portable_string_bytes(
    value: str,
    *,
    mapping_key: bool,
    path: _PortablePath,
    validate_unicode: bool,
) -> None:
    """Admit UTF-8 bytes before copying a nominal ``str`` subtype."""

    byte_limit = MAX_PORTABLE_KEY_BYTES if mapping_key else MAX_PORTABLE_STRING_BYTES
    code = "PORTABLE_KEY_SIZE_EXCEEDED" if mapping_key else "PORTABLE_STRING_SIZE_EXCEEDED"
    subject = "mapping keys" if mapping_key else "strings"
    _, failure = _bounded_utf8_byte_length(
        value,
        max_bytes=byte_limit,
        errors="strict" if validate_unicode else "surrogatepass",
    )
    if failure == "too_large":
        raise PortableValueError(
            code,
            f"portable {subject} may contain at most {byte_limit} UTF-8 bytes",
            path=path,
            actual="str",
        )
    if failure == "invalid_unicode":
        raise PortableValueError(
            "PORTABLE_STRING_INVALID_UNICODE",
            f"portable {subject} cannot contain NUL or lone UTF-16 surrogate code points",
            path=path,
            actual="str",
        )
    if failure is not None:
        raise PortableValueError(
            "PORTABLE_VALUE_INSPECTION_FAILED",
            "portable string bytes could not be inspected safely",
            path=path,
            actual=failure,
        )


def _validated_builtin_scalar(value: Any, path: _TraversalPath, *, text_budget: _TextBudget) -> Any:
    failure: tuple[str, str, str | None] | None = None
    try:
        scalar = _canonical_builtin_scalar(
            value,
            mapping_key=False,
            path=path,
            validate_unicode=text_budget.validate_unicode,
            text_budget=text_budget,
        )
    except PortableValueError as exc:
        failure = (exc.code, exc.message, exc.actual)
        scalar = _NOT_A_PORTABLE_SCALAR
    if failure is not None:
        raise PortableValueError(failure[0], failure[1], path=path, actual=failure[2])
    if type(scalar) is int and scalar.bit_length() > MAX_PORTABLE_INTEGER_BITS:
        raise PortableValueError(
            "PORTABLE_INTEGER_OUT_OF_RANGE",
            f"portable integers may contain at most {MAX_PORTABLE_INTEGER_BITS} bits",
            path=path,
            actual="int",
        )
    elif type(scalar) is float:
        if not math.isfinite(scalar):
            raise PortableValueError(
                "FINITE_NUMBER_REQUIRED",
                "configuration numbers must be finite",
                path=path,
                actual="float",
            )
        return 0.0 if scalar == 0.0 else scalar
    return scalar


def _validate_portable_string(value: str, *, path: _PortablePath, mapping_key: bool) -> None:
    _portable_string_byte_length(value, path=path, mapping_key=mapping_key, cache=None)


def _bounded_utf8_byte_length(
    value: str,
    *,
    max_bytes: int,
    errors: Literal["strict", "surrogatepass"] = "strict",
) -> tuple[int | None, str | None]:
    """Count UTF-8 bytes in fixed chunks, rejecting NUL in strict mode."""

    try:
        codepoint_length = str.__len__(value)
        if codepoint_length > max_bytes:
            return None, "too_large"
        # ``surrogatepass`` is the internal non-validating contract.  It keeps
        # accepting NUL and can therefore retain the allocation-free ASCII
        # fast path.  Strict admission must inspect each chunk for NUL while
        # it is encoded so the input is traversed only once.
        if errors == "surrogatepass" and str.isascii(value):
            return codepoint_length, None
    except Exception as exc:
        return None, _safe_type_name(type(exc))

    byte_length = 0
    offset = 0
    while offset < codepoint_length:
        end = min(offset + _UTF8_SCAN_CHUNK_CODEPOINTS, codepoint_length)
        try:
            chunk = str.__getitem__(value, slice(offset, end))
            if type(chunk) is not str:
                return None, _safe_type_name(type(chunk))
            encoded = str.encode(chunk, "utf-8", errors)
            chunk_bytes = bytes.__len__(encoded)
            if errors == "strict" and bytes.__contains__(encoded, 0):
                return None, "invalid_unicode"
        except UnicodeEncodeError:
            return None, "invalid_unicode"
        except Exception as exc:
            return None, _safe_type_name(type(exc))
        byte_length += chunk_bytes
        chunk = ""
        encoded = b""
        if byte_length > max_bytes:
            return None, "too_large"
        offset = end
    return byte_length, None


def _admit_bounded_text(
    value: Any,
    *,
    max_bytes: int,
    errors: Literal["strict", "surrogatepass"] = "strict",
) -> tuple[_AdmittedText | None, str | None]:
    """Scan before detaching a nominal string, returning reusable metadata."""

    actual_type = type(value)
    if actual_type is str:
        nominal_string = True
    else:
        type_mro, failure = _static_type_mro(actual_type)
        if failure is not None:
            return None, failure
        nominal_string = any(candidate is str for candidate in type_mro)
    if not nominal_string:
        return None, "not_string"
    byte_length, failure = _bounded_utf8_byte_length(
        value,
        max_bytes=max_bytes,
        errors=errors,
    )
    if failure is not None or byte_length is None:
        return None, failure or "unavailable"
    if actual_type is str:
        canonical = value
    else:
        try:
            detached = str.__str__(value)
        except Exception as exc:
            return None, _safe_type_name(type(exc))
        if type(detached) is not str:
            return None, _safe_type_name(type(detached))
        canonical = detached
    return _AdmittedText(value, canonical, byte_length), None


def _raise_portable_text_admission_failure(
    failure: str,
    *,
    path: _PortablePath,
    mapping_key: bool,
) -> None:
    byte_limit = MAX_PORTABLE_KEY_BYTES if mapping_key else MAX_PORTABLE_STRING_BYTES
    code = "PORTABLE_KEY_SIZE_EXCEEDED" if mapping_key else "PORTABLE_STRING_SIZE_EXCEEDED"
    subject = "mapping keys" if mapping_key else "strings"
    if failure == "too_large":
        raise PortableValueError(
            code,
            f"portable {subject} may contain at most {byte_limit} UTF-8 bytes",
            path=path,
            actual="str",
        )
    if failure == "invalid_unicode":
        raise PortableValueError(
            "PORTABLE_STRING_INVALID_UNICODE",
            f"portable {subject} cannot contain NUL or lone UTF-16 surrogate code points",
            path=path,
            actual="str",
        )
    raise PortableValueError(
        "PORTABLE_VALUE_INSPECTION_FAILED",
        "portable string bytes could not be inspected safely",
        path=path,
        actual=failure,
    )


def _portable_string_byte_length(
    value: str,
    *,
    path: _PortablePath,
    mapping_key: bool,
    cache: dict[int, tuple[str, int]] | None,
    validate_unicode: bool = True,
) -> int:
    byte_limit = MAX_PORTABLE_KEY_BYTES if mapping_key else MAX_PORTABLE_STRING_BYTES
    code = "PORTABLE_KEY_SIZE_EXCEEDED" if mapping_key else "PORTABLE_STRING_SIZE_EXCEEDED"
    subject = "mapping keys" if mapping_key else "strings"
    identity = id(value)
    if cache is not None:
        cached = cache.get(identity)
        if cached is not None and cached[0] is value:
            byte_length = cached[1]
            if byte_length > byte_limit:
                raise PortableValueError(
                    code,
                    f"portable {subject} may contain at most {byte_limit} UTF-8 bytes",
                    path=path,
                    actual="str",
                )
            return byte_length
    byte_length, failure = _bounded_utf8_byte_length(
        value,
        max_bytes=byte_limit,
        errors="strict" if validate_unicode else "surrogatepass",
    )
    if failure == "invalid_unicode":
        raise PortableValueError(
            "PORTABLE_STRING_INVALID_UNICODE",
            f"portable {subject} cannot contain NUL or lone UTF-16 surrogate code points",
            path=path,
            actual="str",
        )
    if failure == "too_large":
        raise PortableValueError(
            code,
            f"portable {subject} may contain at most {byte_limit} UTF-8 bytes",
            path=path,
            actual="str",
        )
    if failure is not None or byte_length is None:
        raise PortableValueError(
            "PORTABLE_VALUE_INSPECTION_FAILED",
            "portable string bytes could not be inspected safely",
            path=path,
            actual=failure or "unavailable",
        )
    if cache is not None:
        cache[identity] = (value, byte_length)
    return byte_length


def _validate_portable_string_byte_length(
    byte_length: int,
    *,
    path: _PortablePath,
    mapping_key: bool,
) -> None:
    byte_limit = MAX_PORTABLE_KEY_BYTES if mapping_key else MAX_PORTABLE_STRING_BYTES
    if byte_length <= byte_limit:
        return
    code = "PORTABLE_KEY_SIZE_EXCEEDED" if mapping_key else "PORTABLE_STRING_SIZE_EXCEEDED"
    subject = "mapping keys" if mapping_key else "strings"
    raise PortableValueError(
        code,
        f"portable {subject} may contain at most {byte_limit} UTF-8 bytes",
        path=path,
        actual="str",
    )


def freeze(value: Any) -> ImmutableValue:
    """Copy one portable snapshot into exact scalars and immutable containers."""

    result, failure = _portable_transform_result(
        value,
        mode="freeze",
        allow_tuples=True,
        allow_dataclasses=True,
        max_depth=MAX_PORTABLE_DEPTH,
        max_nodes=MAX_PORTABLE_NODES,
        validate_unicode=True,
        unexpected_code="PORTABLE_VALUE_FREEZE_FAILED",
        unexpected_message="portable value changed or could not be frozen safely",
    )
    value = None
    if failure is not None:
        result = None
        _raise_portable_failure(failure)
    return result


def snapshot(
    value: Any,
    *,
    allow_tuples: bool = True,
    allow_dataclasses: bool = True,
) -> Any:
    """Copy one authoring graph into exact scalars and mutable containers.

    Unlike ``thaw(freeze(value))``, this performs hostile-container inspection,
    node admission and aggregate-text accounting in one traversal.
    """

    result, failure = _portable_transform_result(
        value,
        mode="snapshot",
        allow_tuples=allow_tuples,
        allow_dataclasses=allow_dataclasses,
        max_depth=MAX_PORTABLE_DEPTH,
        max_nodes=MAX_PORTABLE_NODES,
        validate_unicode=True,
        unexpected_code="PORTABLE_VALUE_SNAPSHOT_FAILED",
        unexpected_message="portable value changed or could not be copied safely",
    )
    value = None
    if failure is not None:
        result = None
        _raise_portable_failure(failure)
    return result


@overload
def thaw(value: FrozenDict[str, ImmutableValue]) -> dict[str, Any]: ...


@overload
def thaw(value: tuple[ImmutableValue, ...]) -> list[Any]: ...


@overload
def thaw(value: ImmutableValue) -> Any: ...


def thaw(value: ImmutableValue) -> Any:
    """Copy one immutable snapshot into JSON/YAML-compatible mutable values."""

    result, failure = _portable_transform_result(
        value,
        mode="thaw",
        allow_tuples=True,
        allow_dataclasses=False,
        max_depth=MAX_PORTABLE_DEPTH,
        max_nodes=MAX_PORTABLE_NODES,
        validate_unicode=True,
        unexpected_code="PORTABLE_VALUE_THAW_FAILED",
        unexpected_message="portable value changed or could not be thawed safely",
    )
    value = None
    if failure is not None:
        result = None
        _raise_portable_failure(failure)
    return result


def canonical_json(value: Any) -> str:
    """Serialize a value into the stable FastSim canonical JSON form."""

    payload, failure = _canonical_json_bytes_result(value)
    value = None
    if failure is not None:
        payload = None
        _raise_portable_failure(failure)
    assert payload is not None
    return bytes.decode(payload, "utf-8", "strict")


def _canonical_json_bytes(value: Any) -> bytes:
    payload, failure = _canonical_json_bytes_result(value)
    value = None
    if failure is not None:
        payload = None
        _raise_portable_failure(failure)
    assert payload is not None
    return payload


def _canonical_json_bytes_result(value: Any) -> tuple[bytes | None, _PortableFailure | None]:
    immutable, failure = _portable_transform_result(
        value,
        mode="freeze",
        allow_tuples=True,
        allow_dataclasses=True,
        max_depth=MAX_PORTABLE_DEPTH,
        max_nodes=MAX_PORTABLE_NODES,
        validate_unicode=True,
        unexpected_code="PORTABLE_VALUE_FREEZE_FAILED",
        unexpected_message="portable value changed or could not be frozen safely",
    )
    value = None
    if failure is not None:
        return None, failure
    payload: bytes | None = None
    try:
        encoder = json.JSONEncoder(
            ensure_ascii=False,
            sort_keys=True,
            separators=(",", ":"),
            allow_nan=False,
        )
        encoded_chunks: list[bytes] = []
        total_bytes = 0
        for chunk in encoder.iterencode(_canonical_data(immutable)):
            encoded = chunk.encode("utf-8", "strict")
            total_bytes += len(encoded)
            if total_bytes > MAX_CANONICAL_PAYLOAD_BYTES:
                raise PortableValueError(
                    "PORTABLE_CANONICAL_SIZE_EXCEEDED",
                    f"canonical portable payloads may contain at most {MAX_CANONICAL_PAYLOAD_BYTES} UTF-8 bytes",
                )
            encoded_chunks.append(encoded)
        payload = b"".join(encoded_chunks)
    except PortableValueError as exc:
        failure = _detached_portable_failure(exc)
    except Exception as exc:
        failure = _PortableFailure(
            "PORTABLE_VALUE_CANONICALIZATION_FAILED",
            "portable value could not be serialized canonically",
            actual=_safe_type_name(type(exc)),
        )
    return payload, failure


def content_digest(value: Any) -> str:
    """Return the SHA-256 digest of canonical JSON bytes."""

    payload, failure = _canonical_json_bytes_result(value)
    value = None
    if failure is not None:
        payload = None
        _raise_portable_failure(failure)
    assert payload is not None
    return hashlib.sha256(payload).hexdigest()


def _canonical_data(value: Any) -> Any:
    if type(value) is FrozenDict:
        return {key: _canonical_data(item) for key, item in value.items()}
    if type(value) is tuple:
        return [_canonical_data(item) for item in value]
    if type(value) is float and value.is_integer():
        return int(value)
    return value


__all__ = (
    "MAX_CANONICAL_PAYLOAD_BYTES",
    "MAX_PORTABLE_AGGREGATE_TEXT_BYTES",
    "MAX_PORTABLE_DEPTH",
    "MAX_PORTABLE_INTEGER_BITS",
    "MAX_PORTABLE_KEY_BYTES",
    "MAX_PORTABLE_NODES",
    "MAX_PORTABLE_STRING_BYTES",
    "FrozenDict",
    "ImmutableValue",
    "PortableValueError",
    "canonical_json",
    "content_digest",
    "freeze",
    "snapshot",
    "thaw",
    "validate_portable_value",
)
