from __future__ import annotations

import gc
import tracemalloc
import weakref
from collections.abc import Callable, Iterator, Mapping
from types import MappingProxyType
from typing import Any, ClassVar

import pytest

import fastsim.config.ingress as config_ingress_module
import fastsim.plan.documents as documents_module
import fastsim.plan.immutable as immutable_module
from fastsim.assets import ResourceResolver
from fastsim.config import (
    ComponentRegistry,
    ConfigCompileError,
    ConfigCompiler,
    infer_config_format,
    load_config_text,
)
from fastsim.plan import freeze
from fastsim.plan.documents import (
    MAX_RAW_DOCUMENT_BYTES,
    TextDocumentError,
    decode_bounded_utf8_document,
    ensure_bounded_utf8_document,
)
from fastsim.plan.immutable import (
    MAX_PORTABLE_KEY_BYTES,
    MAX_PORTABLE_STRING_BYTES,
    PortableValueError,
)
from fastsim.plan.ingress import MAX_PORTABLE_PATH_BYTES

_MAX_CONFIG_SOURCE_BYTES = 2_048
_REJECTION_PEAK_LIMIT = 512 * 1024


class _OwnedString(str):
    """A weak-referenceable caller-owned scalar with an optional native sidecar."""


class _TrapString(str):
    hook_calls: ClassVar[list[str]] = []

    def __len__(self) -> int:
        self.hook_calls.append("__len__")
        raise AssertionError("caller __len__ must not run")

    def __str__(self) -> str:
        self.hook_calls.append("__str__")
        raise AssertionError("caller __str__ must not run")

    def __getitem__(self, key: object) -> str:
        self.hook_calls.append("__getitem__")
        raise AssertionError("caller __getitem__ must not run")

    def encode(self, *args: object, **kwargs: object) -> bytes:
        self.hook_calls.append("encode")
        raise AssertionError("caller encode must not run")


def _portable_reject(value: str) -> None:
    with pytest.raises(PortableValueError) as caught:
        freeze({"value": value})
    assert caught.value.code == "PORTABLE_STRING_SIZE_EXCEEDED"


def _portable_key_reject(value: str) -> None:
    with pytest.raises(PortableValueError) as caught:
        freeze({value: 1})
    assert caught.value.code == "PORTABLE_KEY_SIZE_EXCEEDED"


def _document_reject(value: str) -> None:
    with pytest.raises(TextDocumentError) as caught:
        ensure_bounded_utf8_document(value)
    assert caught.value.code == "PORTABLE_DOCUMENT_SIZE_EXCEEDED"


def _path_reject(value: str) -> None:
    with pytest.raises(ConfigCompileError) as caught:
        infer_config_format(value)
    assert [item.code for item in caught.value.diagnostics] == ["UNSUPPORTED_CONFIG_FORMAT"]
    assert caught.value.diagnostics[0].actual == "too_large"


def _source_reject(value: str) -> None:
    with pytest.raises(ConfigCompileError) as caught:
        load_config_text("value: 1\n", config_format="yaml", source=value)
    assert [item.code for item in caught.value.diagnostics] == ["INVALID_CONFIG_SOURCE"]
    assert caught.value.diagnostics[0].actual == "too_large"


def _peak_bytes(operation: Callable[[str], None], value: str) -> int:
    tracemalloc.start()
    try:
        operation(value)
        _, peak = tracemalloc.get_traced_memory()
    finally:
        tracemalloc.stop()
    return peak


@pytest.mark.parametrize("length", [MAX_PORTABLE_STRING_BYTES - 1, MAX_PORTABLE_STRING_BYTES])
def test_portable_scalar_accepts_exact_and_subtype_values_at_or_below_boundary(length: int) -> None:
    exact = "x" * length
    exact_result = freeze({"value": exact})["value"]
    subtype_result = freeze({"value": _OwnedString(exact)})["value"]

    assert exact_result is exact
    assert type(subtype_result) is str
    assert subtype_result == exact


def test_portable_scalar_limit_plus_one_has_same_typed_result_for_exact_and_subtype() -> None:
    exact = "x" * (MAX_PORTABLE_STRING_BYTES + 1)
    _portable_reject(exact)
    _portable_reject(_OwnedString(exact))


def test_multibyte_subtypes_preserve_exact_utf8_byte_boundaries(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(immutable_module, "MAX_PORTABLE_STRING_BYTES", 8)
    monkeypatch.setattr(immutable_module, "MAX_PORTABLE_KEY_BYTES", 5)
    monkeypatch.setattr(documents_module, "MAX_RAW_DOCUMENT_BYTES", 8)

    scalar = freeze({"value": _OwnedString("界界xx")})["value"]
    key = next(iter(freeze({_OwnedString("界xx"): 1})))
    document = ensure_bounded_utf8_document(_OwnedString("界界xx"))

    assert type(scalar) is str and scalar == "界界xx"
    assert type(key) is str and key == "界xx"
    assert type(document) is str and document == "界界xx"
    with pytest.raises(PortableValueError) as scalar_failure:
        freeze({"value": _OwnedString("界界xxx")})
    with pytest.raises(PortableValueError) as key_failure:
        freeze({_OwnedString("界xxy"): 1})
    with pytest.raises(TextDocumentError) as document_failure:
        ensure_bounded_utf8_document(_OwnedString("界界xxx"))
    assert scalar_failure.value.code == "PORTABLE_STRING_SIZE_EXCEEDED"
    assert key_failure.value.code == "PORTABLE_KEY_SIZE_EXCEEDED"
    assert document_failure.value.code == "PORTABLE_DOCUMENT_SIZE_EXCEEDED"


def test_four_byte_utf8_subtypes_preserve_every_text_boundary(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    four_byte = "😀"
    scalar_exact = _OwnedString(four_byte * (MAX_PORTABLE_STRING_BYTES // 4))
    key_exact = _OwnedString(four_byte * (MAX_PORTABLE_KEY_BYTES // 4))
    path_exact = _OwnedString(four_byte * 1_022 + "xxx.yaml")
    source_exact = _OwnedString(four_byte * (_MAX_CONFIG_SOURCE_BYTES // 4))

    scalar = freeze({"value": scalar_exact})["value"]
    key = next(iter(freeze({key_exact: 1})))

    assert type(scalar) is str and scalar == scalar_exact
    assert type(key) is str and key == key_exact
    assert infer_config_format(path_exact) == "yaml"
    assert load_config_text("value: 1\n", config_format="yaml", source=source_exact).data == {"value": 1}
    _portable_reject(_OwnedString(f"{scalar_exact}x"))
    _portable_key_reject(_OwnedString(f"{key_exact}x"))
    _path_reject(_OwnedString(four_byte * 1_022 + "xxxx.yaml"))
    _source_reject(_OwnedString(f"{source_exact}x"))

    monkeypatch.setattr(documents_module, "MAX_RAW_DOCUMENT_BYTES", 8)
    assert ensure_bounded_utf8_document(_OwnedString(four_byte * 2)) == four_byte * 2
    _document_reject(_OwnedString(four_byte * 2 + "x"))


def test_obviously_oversized_subtypes_never_invoke_value_hooks(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(immutable_module, "MAX_PORTABLE_STRING_BYTES", 8)
    monkeypatch.setattr(immutable_module, "MAX_PORTABLE_KEY_BYTES", 8)
    monkeypatch.setattr(documents_module, "MAX_RAW_DOCUMENT_BYTES", 8)
    monkeypatch.setattr(config_ingress_module, "MAX_CONFIG_PATH_BYTES", 8)
    monkeypatch.setattr(config_ingress_module, "MAX_CONFIG_SOURCE_BYTES", 8)
    _TrapString.hook_calls = []

    _portable_reject(_TrapString("x" * 9))
    _portable_key_reject(_TrapString("k" * 9))
    _document_reject(_TrapString("d" * 9))
    _path_reject(_TrapString("xxxx.yaml"))
    _source_reject(_TrapString("s" * 9))
    _portable_reject(_TrapString("界" * 8))
    _portable_key_reject(_TrapString("界" * 8))
    _document_reject(_TrapString("界" * 8))
    _path_reject(_TrapString("界" * 8))
    _source_reject(_TrapString("界" * 8))

    assert _TrapString.hook_calls == []


@pytest.mark.parametrize(
    ("operation", "character", "codepoints", "bytes_per_codepoint"),
    (
        ("portable-scalar", "😀", MAX_PORTABLE_STRING_BYTES, 4),
        ("portable-key", "😀", MAX_PORTABLE_KEY_BYTES, 4),
        ("raw-document", "界", MAX_RAW_DOCUMENT_BYTES, 3),
        ("filesystem-path", "😀", MAX_PORTABLE_PATH_BYTES, 4),
        ("source-label", "😀", _MAX_CONFIG_SOURCE_BYTES, 4),
    ),
)
def test_multibyte_oversized_text_is_rejected_without_payload_sized_temporary(
    operation: str,
    character: str,
    codepoints: int,
    bytes_per_codepoint: int,
) -> None:
    operations = {
        "portable-scalar": _portable_reject,
        "portable-key": _portable_key_reject,
        "raw-document": _document_reject,
        "filesystem-path": _path_reject,
        "source-label": _source_reject,
    }
    exact = character * codepoints
    assert str.__len__(exact) == codepoints
    assert codepoints * bytes_per_codepoint > codepoints
    assert _peak_bytes(operations[operation], exact) < _REJECTION_PEAK_LIMIT
    subtype = _OwnedString(exact)
    exact = ""
    gc.collect()

    assert _peak_bytes(operations[operation], subtype) < _REJECTION_PEAK_LIMIT


@pytest.mark.parametrize(
    "payload_bytes",
    [MAX_PORTABLE_STRING_BYTES + 1, 8 * MAX_PORTABLE_STRING_BYTES],
    ids=("limit-plus-one", "eight-megabytes"),
)
def test_oversized_portable_subtype_is_rejected_before_payload_copy(payload_bytes: int) -> None:
    exact = "x" * payload_bytes
    assert _peak_bytes(_portable_reject, exact) < _REJECTION_PEAK_LIMIT
    subtype = _OwnedString(exact)
    exact = ""
    gc.collect()

    assert _peak_bytes(_portable_reject, subtype) < _REJECTION_PEAK_LIMIT


@pytest.mark.parametrize(
    "payload_bytes",
    [MAX_PORTABLE_KEY_BYTES + 1, 8 * MAX_PORTABLE_STRING_BYTES],
    ids=("key-limit-plus-one", "eight-megabytes"),
)
def test_oversized_portable_key_subtype_is_rejected_before_payload_copy(payload_bytes: int) -> None:
    exact = "k" * payload_bytes
    assert _peak_bytes(_portable_key_reject, exact) < _REJECTION_PEAK_LIMIT
    subtype = _OwnedString(exact)
    exact = ""
    gc.collect()

    assert _peak_bytes(_portable_key_reject, subtype) < _REJECTION_PEAK_LIMIT


def test_document_str_and_bytes_branches_preserve_exact_sixteen_mib_boundary() -> None:
    text = "x" * MAX_RAW_DOCUMENT_BYTES
    payload = b"x" * MAX_RAW_DOCUMENT_BYTES

    assert ensure_bounded_utf8_document(text) is text
    decoded = decode_bounded_utf8_document(payload)
    assert type(decoded) is str
    assert len(decoded) == MAX_RAW_DOCUMENT_BYTES

    over_text = text + "x"
    over_payload = payload + b"x"
    assert _peak_bytes(_document_reject, over_text) < _REJECTION_PEAK_LIMIT
    tracemalloc.start()
    try:
        with pytest.raises(TextDocumentError) as caught:
            decode_bounded_utf8_document(over_payload)
        _, bytes_peak = tracemalloc.get_traced_memory()
    finally:
        tracemalloc.stop()
    assert caught.value.code == "PORTABLE_DOCUMENT_SIZE_EXCEEDED"
    assert bytes_peak < _REJECTION_PEAK_LIMIT


def test_oversized_document_subtype_is_rejected_before_payload_copy() -> None:
    subtype = _OwnedString("x" * (MAX_RAW_DOCUMENT_BYTES + 1))

    assert _peak_bytes(_document_reject, subtype) < _REJECTION_PEAK_LIMIT


def test_path_and_source_boundaries_reject_before_subtype_copy() -> None:
    exact_path = "x" * (MAX_PORTABLE_PATH_BYTES - len(".yaml")) + ".yaml"
    over_path = "x" * (MAX_PORTABLE_PATH_BYTES + 1 - len(".yaml")) + ".yaml"
    exact_source = "s" * _MAX_CONFIG_SOURCE_BYTES
    over_source = "s" * (_MAX_CONFIG_SOURCE_BYTES + 1)

    assert infer_config_format(exact_path) == "yaml"
    _path_reject(over_path)
    assert load_config_text("value: 1\n", config_format="yaml", source=exact_source).data == {"value": 1}
    _source_reject(over_source)

    large_path = _OwnedString("x" * (8 * 1024 * 1024))
    large_source = _OwnedString("s" * (8 * 1024 * 1024))
    assert _peak_bytes(_path_reject, large_path) < _REJECTION_PEAK_LIMIT
    assert _peak_bytes(_source_reject, large_source) < _REJECTION_PEAK_LIMIT


def _capture_owned_failure(
    operation: str,
    *,
    multibyte: bool,
) -> tuple[BaseException | None, weakref.ReferenceType[_OwnedString]]:
    limits = {
        "portable-scalar": 8 * MAX_PORTABLE_STRING_BYTES,
        "portable-key": 8 * MAX_PORTABLE_STRING_BYTES,
        "raw-document": MAX_RAW_DOCUMENT_BYTES + 1,
        "filesystem-path": 8 * 1024 * 1024,
        "source-label": 8 * 1024 * 1024,
    }
    if multibyte:
        characters = {
            "portable-scalar": "😀",
            "portable-key": "😀",
            "raw-document": "界",
            "filesystem-path": "😀",
            "source-label": "😀",
        }
        lengths = {
            "portable-scalar": MAX_PORTABLE_STRING_BYTES,
            "portable-key": MAX_PORTABLE_KEY_BYTES,
            "raw-document": MAX_RAW_DOCUMENT_BYTES,
            "filesystem-path": MAX_PORTABLE_PATH_BYTES,
            "source-label": _MAX_CONFIG_SOURCE_BYTES,
        }
        payload = characters[operation] * lengths[operation]
    else:
        payload = "x" * limits[operation]
    source: _OwnedString | None = _OwnedString(payload)
    payload = ""
    source.native_handle = object()
    reference = weakref.ref(source)
    graph: dict[str, object] | None = None
    captured: BaseException | None = None
    try:
        if operation == "portable-scalar":
            graph = {"value": source}
            freeze(graph)
        elif operation == "portable-key":
            graph = {source: 1}
            freeze(graph)
        elif operation == "raw-document":
            ensure_bounded_utf8_document(source)
        elif operation == "filesystem-path":
            infer_config_format(source)
        elif operation == "source-label":
            load_config_text("value: 1\n", config_format="yaml", source=source)
        else:  # pragma: no cover - fixed parameter set
            raise AssertionError(operation)
    except (PortableValueError, TextDocumentError, ConfigCompileError) as error:
        captured = error
    source = None
    graph = None
    return captured, reference


@pytest.mark.parametrize(
    ("operation", "multibyte"),
    tuple(
        (operation, multibyte)
        for multibyte in (False, True)
        for operation in (
            "portable-scalar",
            "portable-key",
            "raw-document",
            "filesystem-path",
            "source-label",
        )
    ),
)
def test_oversized_subtype_failure_is_typed_and_releases_native_sidecar(
    operation: str,
    multibyte: bool,
) -> None:
    captured, reference = _capture_owned_failure(operation, multibyte=multibyte)
    gc.collect()

    assert captured is not None
    assert captured.__cause__ is None
    assert captured.__context__ is None
    assert reference() is None


class _VirtualManifest:
    def __init__(self, data: Mapping[str, Any]) -> None:
        self._data = data

    def __getitem__(self, key: str) -> Any:
        return self._data[key]

    def __iter__(self) -> Iterator[str]:
        return iter(self._data)

    def __len__(self) -> int:
        return len(self._data)


Mapping.register(_VirtualManifest)


def _manifest_data(identity: str) -> dict[str, Any]:
    return {
        "schema": "fastsim-component/1",
        "id": identity,
        "version": "1.0.0",
        "kind": "object",
        "variants": {"*": {}},
    }


def test_registry_accepts_exact_mappingproxy_but_rejects_virtual_mapping() -> None:
    proxy = MappingProxyType(_manifest_data("object://audit/mapping-proxy"))

    registered = ComponentRegistry().register(proxy)

    assert registered.identity == "object://audit/mapping-proxy"
    with pytest.raises(ConfigCompileError) as caught:
        ComponentRegistry().register(_VirtualManifest(_manifest_data("object://audit/virtual")))
    assert [item.code for item in caught.value.diagnostics] == ["INVALID_COMPONENT_MANIFEST_OBJECT"]


def test_mappingproxy_keys_and_values_use_full_portable_text_budgets() -> None:
    exact_key = _OwnedString("k" * MAX_PORTABLE_KEY_BYTES)
    exact_value = _OwnedString("v" * MAX_PORTABLE_STRING_BYTES)

    frozen = freeze(MappingProxyType({exact_key: exact_value}))

    frozen_key = next(iter(frozen))
    assert type(frozen_key) is str and frozen_key == exact_key
    assert type(frozen[frozen_key]) is str and frozen[frozen_key] == exact_value
    with pytest.raises(PortableValueError) as key_failure:
        freeze(MappingProxyType({_OwnedString(f"{exact_key}x"): 1}))
    with pytest.raises(PortableValueError) as value_failure:
        freeze(MappingProxyType({"value": _OwnedString(f"{exact_value}x")}))
    assert key_failure.value.code == "PORTABLE_KEY_SIZE_EXCEEDED"
    assert value_failure.value.code == "PORTABLE_STRING_SIZE_EXCEEDED"

    def reject_multibyte_key(value: str) -> None:
        with pytest.raises(PortableValueError) as caught:
            freeze(MappingProxyType({value: 1}))
        assert caught.value.code == "PORTABLE_KEY_SIZE_EXCEEDED"

    def reject_multibyte_value(value: str) -> None:
        with pytest.raises(PortableValueError) as caught:
            freeze(MappingProxyType({"value": value}))
        assert caught.value.code == "PORTABLE_STRING_SIZE_EXCEEDED"

    assert _peak_bytes(reject_multibyte_key, _OwnedString("😀" * MAX_PORTABLE_KEY_BYTES)) < _REJECTION_PEAK_LIMIT
    assert (
        _peak_bytes(
            reject_multibyte_value,
            _OwnedString("😀" * MAX_PORTABLE_STRING_BYTES),
        )
        < _REJECTION_PEAK_LIMIT
    )


def test_backend_capability_subtype_is_admitted_before_copy(tmp_path: Any) -> None:
    capability = _OwnedString("c" * (8 * MAX_PORTABLE_STRING_BYTES))
    resolver = ResourceResolver(trusted_roots=[tmp_path], cache_dir=tmp_path / "cache", offline=True)

    tracemalloc.start()
    try:
        with pytest.raises(ConfigCompileError) as caught:
            ConfigCompiler(
                ComponentRegistry(),
                resolver,
                backend_capabilities={"pybullet": (capability,)},
            )
        _, peak = tracemalloc.get_traced_memory()
    finally:
        tracemalloc.stop()

    assert [item.code for item in caught.value.diagnostics] == ["PORTABLE_STRING_SIZE_EXCEEDED"]
    assert peak < _REJECTION_PEAK_LIMIT


def test_multibyte_backend_capability_rejects_without_copy_or_retention(tmp_path: Any) -> None:
    resolver = ResourceResolver(trusted_roots=[tmp_path], cache_dir=tmp_path / "cache", offline=True)
    capability: _OwnedString | None = _OwnedString("😀" * MAX_PORTABLE_STRING_BYTES)
    capability.native_handle = object()
    reference = weakref.ref(capability)

    tracemalloc.start()
    try:
        with pytest.raises(ConfigCompileError) as caught:
            ConfigCompiler(
                ComponentRegistry(),
                resolver,
                backend_capabilities={"pybullet": (capability,)},
            )
        _, peak = tracemalloc.get_traced_memory()
    finally:
        tracemalloc.stop()
    capability = None
    gc.collect()

    assert [item.code for item in caught.value.diagnostics] == ["PORTABLE_STRING_SIZE_EXCEEDED"]
    assert caught.value.__cause__ is None
    assert caught.value.__context__ is None
    assert peak < _REJECTION_PEAK_LIMIT
    assert reference() is None


def test_multibyte_backend_key_rejects_without_copy_or_retention(tmp_path: Any) -> None:
    resolver = ResourceResolver(trusted_roots=[tmp_path], cache_dir=tmp_path / "cache", offline=True)
    backend: _OwnedString | None = _OwnedString("😀" * MAX_PORTABLE_KEY_BYTES)
    backend.native_handle = object()
    reference = weakref.ref(backend)

    tracemalloc.start()
    try:
        with pytest.raises(ConfigCompileError) as caught:
            ConfigCompiler(
                ComponentRegistry(),
                resolver,
                backend_capabilities={backend: ("capability",)},
            )
        _, peak = tracemalloc.get_traced_memory()
    finally:
        tracemalloc.stop()
    backend = None
    gc.collect()

    assert [item.code for item in caught.value.diagnostics] == ["PORTABLE_KEY_SIZE_EXCEEDED"]
    assert caught.value.__cause__ is None
    assert caught.value.__context__ is None
    assert peak < _REJECTION_PEAK_LIMIT
    assert reference() is None
