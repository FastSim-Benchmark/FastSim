from __future__ import annotations

import gc
import json
import weakref
from collections.abc import Iterator, Mapping
from pathlib import Path
from typing import Any

import pytest

import fastsim.config.compiler as compiler_module
import fastsim.config.registry as registry_module
import fastsim.plan.documents as documents_module
import fastsim.plan.immutable as immutable_module
from fastsim.assets import ResourceResolver
from fastsim.config import (
    ComponentManifest,
    ComponentRegistry,
    ConfigCompiler,
    discover_project,
    dump_config,
    infer_config_format,
    load_config_file,
    load_config_text,
    load_project,
    normalize_config_mapping,
    validate_config_mapping,
    write_config_file,
)
from fastsim.config.scenario import source_base_from
from fastsim.config.yaml_loader import load_yaml_strict
from fastsim.diagnostics import ConfigCompileError
from fastsim.plan import FrozenDict, canonical_json, content_digest, freeze, snapshot, thaw
from fastsim.plan.documents import ensure_bounded_utf8_document, read_bounded_utf8_document, read_bounded_utf8_stream
from fastsim.plan.errors import PlanWriteError
from fastsim.plan.immutable import PortableValueError, validate_portable_value

_ATTACKER_TOKEN = "FRESH_AUDIT_TOKEN_MUST_NOT_ESCAPE"


def _codes(error: ConfigCompileError) -> set[str]:
    return {diagnostic.code for diagnostic in error.diagnostics}


class _RaisingBackendClassTrap:
    @property
    def __class__(self) -> type[Any]:
        raise RuntimeError(_ATTACKER_TOKEN)


class _ForgedBackendClassTrap:
    @property
    def __class__(self) -> type[Any]:
        return dict

    def items(self) -> Iterator[tuple[str, Any]]:
        raise RuntimeError(_ATTACKER_TOKEN)


class _ForgedBackendMeta(type):
    @property
    def __mro__(cls) -> tuple[type[Any], ...]:
        return (cls, dict, Mapping, object)

    @property
    def __name__(cls) -> str:
        return _ATTACKER_TOKEN


class _ForgedBackendMroTrap(metaclass=_ForgedBackendMeta):
    native_handle = object()


class _ForgedBackendErrorMeta(type):
    @property
    def __name__(cls) -> str:
        return _ATTACKER_TOKEN


class _ForgedBackendError(RuntimeError, metaclass=_ForgedBackendErrorMeta):
    pass


class _HostileBackendMapping(Mapping[str, Any]):
    native_handle = object()

    def __getitem__(self, key: str) -> Any:
        raise AssertionError

    def __iter__(self) -> Iterator[str]:
        raise AssertionError

    def __len__(self) -> int:
        raise AssertionError

    def items(self) -> Iterator[tuple[str, Any]]:
        raise _ForgedBackendError(_ATTACKER_TOKEN)


@pytest.mark.parametrize("trap_kind", ["raising", "forged"])
def test_public_compiler_backend_capabilities_contains_forged_classification(
    trap_kind: str,
    tmp_path: Path,
) -> None:
    source = _RaisingBackendClassTrap() if trap_kind == "raising" else _ForgedBackendClassTrap()
    resolver = ResourceResolver(trusted_roots=[tmp_path], cache_dir=tmp_path / "cache", offline=True)

    with pytest.raises(ConfigCompileError) as caught:
        ConfigCompiler(ComponentRegistry(), resolver, backend_capabilities=source)

    assert _codes(caught.value) == {"INVALID_BACKEND_CAPABILITIES"}
    assert _ATTACKER_TOKEN not in str(caught.value)
    assert caught.value.__cause__ is None
    assert caught.value.__context__ is None


@pytest.mark.parametrize("source_type", [_ForgedBackendMroTrap, _HostileBackendMapping])
def test_public_compiler_backend_capabilities_sanitizes_type_and_iteration_metadata(
    source_type: type[Any],
    tmp_path: Path,
) -> None:
    source = source_type()
    resolver = ResourceResolver(trusted_roots=[tmp_path], cache_dir=tmp_path / "cache", offline=True)

    with pytest.raises(ConfigCompileError) as caught:
        ConfigCompiler(ComponentRegistry(), resolver, backend_capabilities=source)

    assert _codes(caught.value) == {"INVALID_BACKEND_CAPABILITIES"}
    assert _ATTACKER_TOKEN not in str(caught.value)
    assert caught.value.__cause__ is None
    assert caught.value.__context__ is None


def _capture_backend_failure_without_caller_source(
    tmp_path: Path,
) -> tuple[ConfigCompileError, weakref.ReferenceType[_HostileBackendMapping]]:
    source: _HostileBackendMapping | None = _HostileBackendMapping()
    reference = weakref.ref(source)
    resolver = ResourceResolver(trusted_roots=[tmp_path], cache_dir=tmp_path / "cache", offline=True)
    try:
        ConfigCompiler(ComponentRegistry(), resolver, backend_capabilities=source)
    except ConfigCompileError as error:
        source = None
        return error, reference
    raise AssertionError("the hostile mapping must fail")


def test_public_compiler_backend_failure_traceback_does_not_retain_source(tmp_path: Path) -> None:
    error, reference = _capture_backend_failure_without_caller_source(tmp_path)
    gc.collect()

    assert reference() is None
    assert error.__cause__ is None
    assert error.__context__ is None


def _capture_plugin_access_failure_without_caller_source(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
) -> tuple[ConfigCompileError, weakref.ReferenceType[_NativeMapping]]:
    monkeypatch.setattr(immutable_module, "MAX_PORTABLE_STRING_BYTES", 8)
    source: _NativeMapping | None = _NativeMapping(value="x" * 9)
    source.native_handle = object()
    reference = weakref.ref(source)
    resolver = ResourceResolver(trusted_roots=[tmp_path], cache_dir=tmp_path / "cache", offline=True)
    try:
        ConfigCompiler(ComponentRegistry(), resolver, plugin_access_limits=source)
    except ConfigCompileError as error:
        source = None
        return error, reference
    raise AssertionError("the over-limit plugin policy must fail")


def test_public_compiler_plugin_access_failure_traceback_does_not_retain_source(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
) -> None:
    error, reference = _capture_plugin_access_failure_without_caller_source(monkeypatch, tmp_path)
    gc.collect()

    assert reference() is None
    assert _codes(error) == {"PORTABLE_STRING_SIZE_EXCEEDED"}
    assert error.__cause__ is None
    assert error.__context__ is None


class _NativeList(list[Any]):
    pass


def _capture_portable_failure_without_caller_source(
    monkeypatch: pytest.MonkeyPatch,
) -> tuple[PortableValueError, weakref.ReferenceType[_NativeList]]:
    monkeypatch.setattr(immutable_module, "MAX_PORTABLE_STRING_BYTES", 8)
    source: _NativeList | None = _NativeList(["x" * 9])
    source.native_handle = object()
    reference = weakref.ref(source)
    try:
        freeze(source)
    except PortableValueError as error:
        source = None
        return error, reference
    raise AssertionError("the over-limit scalar must fail")


def test_public_portable_failure_does_not_retain_native_input_in_traceback(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    error, reference = _capture_portable_failure_without_caller_source(monkeypatch)
    gc.collect()

    assert error.__cause__ is None
    assert error.__context__ is None
    retained_before_clear = reference() is not None
    error.__traceback__ = None
    gc.collect()
    released_after_clear = reference() is None

    assert released_after_clear
    assert not retained_before_clear


def _capture_frozen_dict_failure_without_caller_source() -> tuple[
    PortableValueError, weakref.ReferenceType[_HostileBackendMapping]
]:
    source: _HostileBackendMapping | None = _HostileBackendMapping()
    reference = weakref.ref(source)
    try:
        FrozenDict(source)
    except PortableValueError as error:
        source = None
        return error, reference
    raise AssertionError("the hostile mapping must fail")


def test_frozen_dict_failure_detaches_traceback_owned_input() -> None:
    error, reference = _capture_frozen_dict_failure_without_caller_source()
    gc.collect()

    assert reference() is None
    assert error.code == "PORTABLE_VALUE_INSPECTION_FAILED"
    assert _ATTACKER_TOKEN not in str(error)
    assert error.__cause__ is None
    assert error.__context__ is None


def _capture_portable_operation_failure_without_caller_source(
    operation: str,
    monkeypatch: pytest.MonkeyPatch,
) -> tuple[PortableValueError, weakref.ReferenceType[_NativeList]]:
    monkeypatch.setattr(immutable_module, "MAX_PORTABLE_STRING_BYTES", 8)
    source: _NativeList | None = _NativeList(["x" * 9])
    source.native_handle = object()
    reference = weakref.ref(source)
    try:
        if operation == "validate":
            validate_portable_value(source)
        elif operation == "freeze":
            freeze(source)
        elif operation == "snapshot":
            snapshot(source)
        elif operation == "thaw":
            thaw(source)
        elif operation == "canonical_json":
            canonical_json(source)
        elif operation == "content_digest":
            content_digest(source)
        else:  # pragma: no cover - fixed parameter set
            raise AssertionError(operation)
    except PortableValueError as error:
        source = None
        return error, reference
    raise AssertionError("the over-limit scalar must fail")


@pytest.mark.parametrize(
    "operation",
    ["validate", "freeze", "snapshot", "thaw", "canonical_json", "content_digest"],
)
def test_all_public_portable_failures_detach_traceback_owned_input(
    operation: str,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    error, reference = _capture_portable_operation_failure_without_caller_source(operation, monkeypatch)
    gc.collect()

    assert reference() is None
    assert error.code == "PORTABLE_STRING_SIZE_EXCEEDED"
    assert type(error.code) is str
    assert type(error.message) is str
    assert type(error.path) is str
    assert error.actual == "str"
    assert error.__cause__ is None
    assert error.__context__ is None


class _NativeMapping(dict[str, Any]):
    pass


def _capture_config_operation_failure_without_caller_source(
    operation: str,
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
) -> tuple[ConfigCompileError, weakref.ReferenceType[_NativeMapping]]:
    monkeypatch.setattr(immutable_module, "MAX_PORTABLE_STRING_BYTES", 8)
    source: _NativeMapping | None = _NativeMapping(value="x" * 9)
    source.native_handle = object()
    reference = weakref.ref(source)
    resolver = ResourceResolver(trusted_roots=[tmp_path], cache_dir=tmp_path / "cache", offline=True)
    compiler = ConfigCompiler(ComponentRegistry(), resolver)
    try:
        if operation == "validate":
            validate_config_mapping(source)
        elif operation == "normalize":
            normalize_config_mapping(source)
        elif operation == "dump":
            dump_config(source, config_format="json")
        elif operation == "write":
            write_config_file(tmp_path / "rejected.json", source, config_format="json")
        elif operation == "compile":
            compiler.compile_mapping(source)
        elif operation == "manifest":
            ComponentManifest.from_mapping(source, source="audit", provider="memory")
        elif operation == "registry":
            ComponentRegistry().register(source)
        else:  # pragma: no cover - fixed parameter set
            raise AssertionError(operation)
    except ConfigCompileError as error:
        source = None
        return error, reference
    raise AssertionError("the over-limit scalar must fail")


@pytest.mark.parametrize(
    "operation",
    ["validate", "normalize", "dump", "write", "compile", "manifest", "registry"],
)
def test_public_config_portable_failures_detach_traceback_owned_input(
    operation: str,
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
) -> None:
    error, reference = _capture_config_operation_failure_without_caller_source(operation, monkeypatch, tmp_path)
    gc.collect()

    assert reference() is None
    assert _codes(error) == {"PORTABLE_STRING_SIZE_EXCEEDED"}
    diagnostic = error.diagnostics[0]
    assert type(diagnostic.code) is str
    assert type(diagnostic.message) is str
    assert type(diagnostic.path) is str
    assert diagnostic.actual == "str"
    assert error.__cause__ is None
    assert error.__context__ is None


class _NativeText(str):
    pass


def _capture_text_failure_without_caller_source(
    operation: str,
    monkeypatch: pytest.MonkeyPatch,
) -> tuple[BaseException, weakref.ReferenceType[_NativeText]]:
    monkeypatch.setattr(documents_module, "MAX_RAW_DOCUMENT_BYTES", 8)
    source: _NativeText | None = _NativeText("x" * 9)
    source.native_handle = object()
    reference = weakref.ref(source)
    try:
        if operation == "document":
            ensure_bounded_utf8_document(source)
        elif operation == "config":
            load_config_text(source, config_format="yaml")
        else:  # pragma: no cover - fixed parameter set
            raise AssertionError(operation)
    except (documents_module.TextDocumentError, ConfigCompileError) as error:
        source = None
        return error, reference
    raise AssertionError("the oversized text must fail")


@pytest.mark.parametrize("operation", ["document", "config"])
def test_document_ingress_failure_detaches_traceback_owned_text(
    operation: str,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    error, reference = _capture_text_failure_without_caller_source(operation, monkeypatch)
    gc.collect()

    assert reference() is None
    assert _ATTACKER_TOKEN not in str(error)
    assert error.__cause__ is None
    assert error.__context__ is None


class _NativeFailingStream:
    def read(self, size: int = -1) -> bytes:
        raise _ForgedBackendError(_ATTACKER_TOKEN)


def _capture_stream_failure_without_caller_source() -> tuple[
    documents_module.TextDocumentError, weakref.ReferenceType[_NativeFailingStream]
]:
    source: _NativeFailingStream | None = _NativeFailingStream()
    reference = weakref.ref(source)
    try:
        read_bounded_utf8_stream(source)
    except documents_module.TextDocumentError as error:
        source = None
        return error, reference
    raise AssertionError("the hostile stream must fail")


def test_document_stream_failure_detaches_traceback_owned_stream() -> None:
    error, reference = _capture_stream_failure_without_caller_source()
    gc.collect()

    assert reference() is None
    assert error.code == "PORTABLE_DOCUMENT_READ_FAILED"
    assert _ATTACKER_TOKEN not in str(error)
    assert error.__cause__ is None
    assert error.__context__ is None


def test_yaml_multibyte_duplicate_key_is_bounded_before_duplicate_diagnostic() -> None:
    key = _ATTACKER_TOKEN + "界" * 400
    payload = f"{json.dumps(key, ensure_ascii=False)}: 1\n{json.dumps(key, ensure_ascii=False)}: 2\n"

    with pytest.raises(ConfigCompileError) as caught:
        load_config_text(payload, config_format="yaml", source="fresh-yaml-duplicate")

    assert _codes(caught.value) == {"PORTABLE_KEY_SIZE_EXCEEDED"}
    assert _ATTACKER_TOKEN not in str(caught.value)
    assert all(_ATTACKER_TOKEN not in diagnostic.path for diagnostic in caught.value.diagnostics)


def _yaml_key_at_utf8_limit() -> str:
    key = "界" * 341 + "a"
    assert len(key.encode("utf-8")) == immutable_module.MAX_PORTABLE_KEY_BYTES
    return key


def test_yaml_multibyte_key_exact_limit_is_accepted_without_duplicate_echo() -> None:
    key = _yaml_key_at_utf8_limit()
    unique = f"{json.dumps(key, ensure_ascii=False)}: 1\n"
    assert load_config_text(unique, config_format="yaml").data == {key: 1}

    duplicate = unique + f"{json.dumps(key, ensure_ascii=False)}: 2\n"
    with pytest.raises(ConfigCompileError) as caught:
        load_config_text(duplicate, config_format="yaml")
    assert _codes(caught.value) == {"DUPLICATE_KEY"}
    assert key not in str(caught.value)
    assert caught.value.diagnostics[0].path == ""


@pytest.mark.parametrize(
    "payload_factory",
    [
        lambda key: f"{json.dumps(key, ensure_ascii=False)}: 1\n",
        lambda key: f"{json.dumps(key, ensure_ascii=False)}: 1\n{json.dumps(key, ensure_ascii=False)}: 2\n",
        lambda key: f"outer:\n  {json.dumps(key, ensure_ascii=False)}: 1\n",
        lambda key: f"{json.dumps(key, ensure_ascii=False)}: 1\n<<: {{}}\n",
    ],
    ids=["unique", "duplicate", "nested", "before-merge"],
)
def test_yaml_multibyte_key_limit_plus_one_precedes_paths_and_semantic_diagnostics(payload_factory) -> None:
    key = _yaml_key_at_utf8_limit() + "b"
    payload = payload_factory(key)

    with pytest.raises(ConfigCompileError) as caught:
        load_config_text(payload, config_format="yaml", source="yaml-plus-one")

    assert _codes(caught.value) == {"PORTABLE_KEY_SIZE_EXCEEDED"}
    assert key not in str(caught.value)
    assert all(key not in diagnostic.path for diagnostic in caught.value.diagnostics)


def test_yaml_merge_key_stays_bounded_and_typed() -> None:
    with pytest.raises(ConfigCompileError) as caught:
        load_config_text("<<: {}\n", config_format="yaml", source="yaml-merge")

    assert _codes(caught.value) <= {"STRING_KEY_REQUIRED", "YAML_MERGE_FORBIDDEN"}
    assert len(str(caught.value).encode("utf-8")) < 1024


class _OneByteShortReadStream:
    def __init__(self, payload: bytes) -> None:
        self._payload = payload
        self._position = 0

    def read(self, size: int = -1) -> bytes:
        if self._position >= len(self._payload):
            return b""
        end = min(self._position + 1, len(self._payload))
        chunk = self._payload[self._position : end]
        self._position = end
        return chunk


def test_legal_one_byte_short_reads_do_not_false_reject_under_limit_document() -> None:
    assert documents_module._MAX_DOCUMENT_READ_CALLS == documents_module.MAX_RAW_DOCUMENT_BYTES
    payload = b"x" * documents_module.MAX_RAW_DOCUMENT_BYTES
    stream = _OneByteShortReadStream(payload)

    assert read_bounded_utf8_stream(stream) == payload.decode("utf-8")


class _InfiniteOneByteStream:
    def __init__(self) -> None:
        self.calls = 0

    def read(self, size: int = -1) -> bytes:
        self.calls += 1
        return b"x"


def test_infinite_one_byte_stream_remains_bounded(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(documents_module, "_MAX_DOCUMENT_READ_CALLS", 8)
    stream = _InfiniteOneByteStream()

    with pytest.raises(documents_module.TextDocumentError) as caught:
        read_bounded_utf8_stream(stream)

    assert caught.value.code == "PORTABLE_DOCUMENT_READ_FAILED"
    assert stream.calls == 9


class _HostilePath:
    def __fspath__(self) -> str:
        raise ValueError("PATH_TOKEN_MUST_NOT_ESCAPE")


class _HostileStringPath:
    def __str__(self) -> str:
        raise RuntimeError("PATH_TOKEN_MUST_NOT_ESCAPE")


class _NativePathLike:
    def __init__(self, value: str) -> None:
        self.value = value
        self.native_handle = object()

    def __fspath__(self) -> str:
        return self.value


def _capture_path_failure_without_caller_source(
    operation: str,
    tmp_path: Path,
) -> tuple[ConfigCompileError, weakref.ReferenceType[Any]]:
    source: Any | None = _HostileStringPath() if operation == "infer" else _HostilePath()
    reference = weakref.ref(source)
    resolver = ResourceResolver(trusted_roots=[tmp_path], cache_dir=tmp_path / "cache", offline=True)
    compiler = ConfigCompiler(ComponentRegistry(), resolver)
    try:
        if operation == "infer":
            infer_config_format(source)
        elif operation == "load":
            load_config_file(source)
        elif operation == "write":
            write_config_file(source, {"value": 1}, config_format="json")
        elif operation == "compile":
            compiler.compile_file(source)
        elif operation == "registry":
            ComponentRegistry().load_index(source, resolver=resolver)
        else:  # pragma: no cover - fixed parameter set
            raise AssertionError(operation)
    except ConfigCompileError as error:
        source = None
        return error, reference
    raise AssertionError("the hostile path must fail")


@pytest.mark.parametrize("operation", ["infer", "load", "write", "compile", "registry"])
def test_public_path_ingress_detaches_hostile_objects(operation: str, tmp_path: Path) -> None:
    error, reference = _capture_path_failure_without_caller_source(operation, tmp_path)
    gc.collect()

    assert reference() is None
    assert "PATH_TOKEN_MUST_NOT_ESCAPE" not in str(error)
    assert error.__cause__ is None
    assert error.__context__ is None


def test_document_file_path_ingress_detaches_hostile_path() -> None:
    source: _HostilePath | None = _HostilePath()
    reference = weakref.ref(source)
    try:
        read_bounded_utf8_document(source)
    except documents_module.TextDocumentError as error:
        captured = error
        source = None
    else:  # pragma: no cover - hostile path must fail
        raise AssertionError("the hostile path must fail")
    gc.collect()

    assert reference() is None
    assert "PATH_TOKEN_MUST_NOT_ESCAPE" not in str(captured)
    assert captured.__cause__ is None
    assert captured.__context__ is None


def test_document_file_path_uses_shared_utf8_byte_budget() -> None:
    with pytest.raises(documents_module.TextDocumentError) as caught:
        read_bounded_utf8_document("界" * 1_366)

    assert caught.value.code == "PORTABLE_DOCUMENT_READ_FAILED"
    assert caught.value.actual == "too_large"


def test_registry_uri_base_directory_detaches_hostile_path(tmp_path: Path) -> None:
    source: _HostilePath | None = _HostilePath()
    reference = weakref.ref(source)
    resolver = ResourceResolver(trusted_roots=[tmp_path], cache_dir=tmp_path / "cache", offline=True)
    captured: ConfigCompileError | None = None
    try:
        ComponentRegistry().load_index_uri(
            "https://example.invalid/index.yaml",
            sha256="0" * 64,
            resolver=resolver,
            base_dir=source,
            provider="audit",
        )
    except ConfigCompileError as error:
        captured = error
        source = None
    else:  # pragma: no cover - hostile path must fail
        raise AssertionError("the hostile path must fail")
    gc.collect()

    assert reference() is None
    assert captured is not None
    assert "PATH_TOKEN_MUST_NOT_ESCAPE" not in str(captured)
    assert captured.__cause__ is None
    assert captured.__context__ is None


def _capture_admitted_path_then_data_failure(
    tmp_path: Path,
) -> tuple[ConfigCompileError, weakref.ReferenceType[_NativePathLike]]:
    source: _NativePathLike | None = _NativePathLike(str(tmp_path / "rejected.json"))
    reference = weakref.ref(source)
    try:
        write_config_file(source, {"value": object()}, config_format="json")
    except ConfigCompileError as error:
        source = None
        return error, reference
    raise AssertionError("the non-portable mapping must fail")


def test_write_failure_does_not_retain_successfully_admitted_pathlike(tmp_path: Path) -> None:
    error, reference = _capture_admitted_path_then_data_failure(tmp_path)
    gc.collect()

    assert reference() is None
    assert error.__cause__ is None
    assert error.__context__ is None


class _NativeSource(str):
    pass


def _capture_source_failure_without_caller_source(
    operation: str,
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
) -> tuple[ConfigCompileError, weakref.ReferenceType[_NativeSource]]:
    monkeypatch.setattr(immutable_module, "MAX_PORTABLE_STRING_BYTES", 8)
    monkeypatch.setattr(documents_module, "MAX_RAW_DOCUMENT_BYTES", 8)
    source: _NativeSource | None = _NativeSource("source-label")
    source.native_handle = object()
    reference = weakref.ref(source)
    resolver = ResourceResolver(trusted_roots=[tmp_path], cache_dir=tmp_path / "cache", offline=True)
    compiler = ConfigCompiler(ComponentRegistry(), resolver)
    try:
        if operation == "load":
            load_config_text("x" * 9, config_format="yaml", source=source)
        elif operation == "yaml":
            load_yaml_strict("x" * 9, source=source)
        elif operation == "validate":
            validate_config_mapping({"value": "x" * 9}, source=source)
        elif operation == "normalize":
            normalize_config_mapping({"value": "x" * 9}, source=source)
        elif operation == "compile":
            compiler.compile_mapping({"value": "x" * 9}, source=source)
        else:  # pragma: no cover - fixed parameter set
            raise AssertionError(operation)
    except ConfigCompileError as error:
        source = None
        return error, reference
    raise AssertionError("the bounded ingress must fail")


@pytest.mark.parametrize("operation", ["load", "yaml", "validate", "normalize", "compile"])
def test_config_source_labels_are_exact_and_do_not_retain_sidecars(
    operation: str,
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
) -> None:
    error, reference = _capture_source_failure_without_caller_source(operation, monkeypatch, tmp_path)
    gc.collect()

    assert reference() is None
    for diagnostic in error.diagnostics:
        assert type(diagnostic.code) is str
        assert type(diagnostic.message) is str
        assert type(diagnostic.path) is str
        if diagnostic.location is not None:
            assert type(diagnostic.location.source) is str


def test_compiler_source_classification_ignores_forged_instance_class(tmp_path: Path) -> None:
    source = _RaisingBackendClassTrap()
    resolver = ResourceResolver(trusted_roots=[tmp_path], cache_dir=tmp_path / "cache", offline=True)
    compiler = ConfigCompiler(ComponentRegistry(), resolver)

    with pytest.raises(ConfigCompileError) as caught:
        compiler.compile_mapping({}, source=source)

    assert _codes(caught.value) == {"INVALID_CONFIG_SOURCE"}
    assert _ATTACKER_TOKEN not in str(caught.value)
    assert caught.value.__cause__ is None
    assert caught.value.__context__ is None


class _RepeatedCapabilityMapping(Mapping[str, Any]):
    def __init__(self, width: int, capabilities: list[str]) -> None:
        self.width = width
        self.capabilities = capabilities

    def __getitem__(self, key: str) -> Any:
        raise KeyError(key)

    def __iter__(self) -> Iterator[str]:
        return (f"backend-{index}" for index in range(self.width))

    def __len__(self) -> int:
        return self.width

    def items(self) -> Iterator[tuple[str, Any]]:
        return ((f"backend-{index}", self.capabilities) for index in range(self.width))


def test_backend_capability_node_budget_is_shared_across_all_collections(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
) -> None:
    monkeypatch.setattr(compiler_module, "MAX_PORTABLE_NODES", 100)
    capability_detach_calls = 0
    original = compiler_module._detach_backend_capability_string

    def counted(
        value: Any,
        *,
        mapping_key: bool,
    ) -> tuple[str | None, tuple[str, str, str | None] | None]:
        nonlocal capability_detach_calls
        if value == "capability":
            capability_detach_calls += 1
        return original(value, mapping_key=mapping_key)

    monkeypatch.setattr(compiler_module, "_detach_backend_capability_string", counted)
    source = _RepeatedCapabilityMapping(10, ["capability"] * 9)
    resolver = ResourceResolver(trusted_roots=[tmp_path], cache_dir=tmp_path / "cache", offline=True)

    with pytest.raises(ConfigCompileError) as caught:
        ConfigCompiler(ComponentRegistry(), resolver, backend_capabilities=source)

    assert _codes(caught.value) == {"INVALID_BACKEND_CAPABILITIES"}
    assert capability_detach_calls == 81


def test_backend_capability_text_budget_counts_occurrences_across_backends(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
) -> None:
    monkeypatch.setattr(immutable_module, "MAX_PORTABLE_AGGREGATE_TEXT_BYTES", 16)
    source = {"a": ["1234567890"], "b": ["abcdefghij"]}
    resolver = ResourceResolver(trusted_roots=[tmp_path], cache_dir=tmp_path / "cache", offline=True)

    with pytest.raises(ConfigCompileError) as caught:
        ConfigCompiler(ComponentRegistry(), resolver, backend_capabilities=source)

    assert _codes(caught.value) == {"PORTABLE_TEXT_BUDGET_EXCEEDED"}


class _IdentityString(str):
    __hash__ = object.__hash__

    def __eq__(self, other: object) -> bool:
        return self is other


class _CanonicalDuplicateBackendMapping(Mapping[str, Any]):
    def __getitem__(self, key: str) -> Any:
        raise KeyError(key)

    def __iter__(self) -> Iterator[str]:
        return iter(())

    def __len__(self) -> int:
        return 2

    def items(self) -> Iterator[tuple[str, Any]]:
        return iter(((_IdentityString("sim"), ["a"]), (_IdentityString("sim"), ["b"])))


def test_backend_capability_canonical_duplicate_ids_are_rejected(tmp_path: Path) -> None:
    resolver = ResourceResolver(trusted_roots=[tmp_path], cache_dir=tmp_path / "cache", offline=True)

    with pytest.raises(ConfigCompileError) as caught:
        ConfigCompiler(
            ComponentRegistry(),
            resolver,
            backend_capabilities=_CanonicalDuplicateBackendMapping(),
        )

    assert _codes(caught.value) == {"DUPLICATE_PORTABLE_KEY"}


class _VirtualBackendMapping:
    items_calls = 0

    def items(self) -> Iterator[tuple[str, Any]]:
        type(self).items_calls += 1
        return iter((("sim", ["a"]),))


Mapping.register(_VirtualBackendMapping)


def test_backend_capabilities_intentionally_rejects_virtual_mapping_subclasses(tmp_path: Path) -> None:
    _VirtualBackendMapping.items_calls = 0
    resolver = ResourceResolver(trusted_roots=[tmp_path], cache_dir=tmp_path / "cache", offline=True)

    with pytest.raises(ConfigCompileError) as caught:
        ConfigCompiler(ComponentRegistry(), resolver, backend_capabilities=_VirtualBackendMapping())

    assert _codes(caught.value) == {"INVALID_BACKEND_CAPABILITIES"}
    assert _VirtualBackendMapping.items_calls == 0


def _capture_lock_write_failure_without_caller_source(
    compiled: Any,
) -> tuple[PlanWriteError, weakref.ReferenceType[_HostilePath]]:
    source: _HostilePath | None = _HostilePath()
    reference = weakref.ref(source)
    try:
        compiled.write_lock(source)
    except PlanWriteError as error:
        source = None
        return error, reference
    raise AssertionError("the hostile lock path must fail")


def test_compiled_run_write_lock_detaches_hostile_path(
    component_world: Any,
    minimal_run: dict[str, Any],
) -> None:
    component_world.register("object://cube", "object")
    compiled = component_world.compiler().compile_mapping(minimal_run)

    error, reference = _capture_lock_write_failure_without_caller_source(compiled)
    gc.collect()

    assert reference() is None
    assert "PATH_TOKEN_MUST_NOT_ESCAPE" not in str(error)
    assert error.__cause__ is None
    assert error.__context__ is None


def test_lock_read_public_boundaries_detach_hostile_path(tmp_path: Path) -> None:
    resolver = ResourceResolver(trusted_roots=[tmp_path], cache_dir=tmp_path / "cache", offline=True)
    compiler = ConfigCompiler(ComponentRegistry(), resolver)

    verify_source: _HostilePath | None = _HostilePath()
    verify_reference = weakref.ref(verify_source)
    verification = compiler.verify_lock(verify_source)
    verify_source = None
    gc.collect()
    assert verify_reference() is None
    assert not verification.valid
    assert "PATH_TOKEN_MUST_NOT_ESCAPE" not in str(verification.problems)

    compile_source: _HostilePath | None = _HostilePath()
    compile_reference = weakref.ref(compile_source)
    compile_error: ConfigCompileError | None = None
    try:
        compiler.compile_locked(tmp_path / "run.yaml", compile_source)
    except ConfigCompileError as error:
        compile_error = error
        compile_source = None
    else:  # pragma: no cover - hostile lock path must fail
        raise AssertionError("the hostile lock path must fail")
    gc.collect()
    assert compile_reference() is None
    assert compile_error is not None
    assert "PATH_TOKEN_MUST_NOT_ESCAPE" not in str(compile_error)
    assert compile_error.__cause__ is None
    assert compile_error.__context__ is None


@pytest.mark.parametrize("operation", ["discover", "load-start", "load-project", "load-index"])
def test_project_public_path_ingress_detaches_hostile_start(operation: str, tmp_path: Path) -> None:
    source: _HostilePath | None = _HostilePath()
    reference = weakref.ref(source)
    captured: ConfigCompileError | None = None
    try:
        if operation == "discover":
            discover_project(source)
        elif operation == "load-start":
            load_project(source, require_project=False)
        elif operation == "load-project":
            load_project(tmp_path, project_file=source, require_project=False)
        elif operation == "load-index":
            load_project(tmp_path, extra_indexes=(source,), require_project=False)
        else:  # pragma: no cover - fixed parameter set
            raise AssertionError(operation)
    except ConfigCompileError as error:
        captured = error
        source = None
    else:  # pragma: no cover - hostile project path must fail
        raise AssertionError("the hostile project path must fail")
    gc.collect()

    assert reference() is None
    assert captured is not None
    assert "PATH_TOKEN_MUST_NOT_ESCAPE" not in str(captured)
    assert captured.__cause__ is None
    assert captured.__context__ is None


def test_load_project_preserves_explicit_index_without_project_file(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    index = tmp_path / "index.yaml"
    index.write_text("schema: fastsim-registry-index/1\ncomponents: {}\n", encoding="utf-8")

    monkeypatch.setattr(registry_module.metadata, "entry_points", lambda **_kwargs: ())
    context = load_project(tmp_path, extra_indexes=(index,), require_project=True)

    assert context.config_path is None
    assert context.root == tmp_path


def test_explicit_project_file_ignores_and_releases_unused_start(tmp_path: Path) -> None:
    project = tmp_path / ".fastsim" / "project.yaml"
    project.parent.mkdir()
    project.write_text(
        "schema: fastsim-project/1\ninstalled_packages: false\noffline: true\n",
        encoding="utf-8",
    )
    source: _HostilePath | None = _HostilePath()
    reference = weakref.ref(source)

    context = load_project(source, project_file=project)
    source = None
    gc.collect()

    assert reference() is None
    assert context.config_path == project


def test_source_base_ingress_detaches_source_and_path_sidecars(tmp_path: Path) -> None:
    source_label: _NativeSource | None = _NativeSource(str(tmp_path / "run.yaml"))
    source_label.native_handle = object()
    source_reference = weakref.ref(source_label)
    assert source_base_from(source=source_label, source_base=None) == tmp_path
    source_label = None
    gc.collect()
    assert source_reference() is None

    path_source: _HostilePath | None = _HostilePath()
    path_reference = weakref.ref(path_source)
    diagnostics: list[Any] = []
    assert source_base_from(source="<memory>", source_base=path_source, diagnostics=diagnostics) is None
    path_source = None
    gc.collect()
    assert path_reference() is None
    assert [diagnostic.code for diagnostic in diagnostics] == ["INVALID_SOURCE_BASE"]
    assert "PATH_TOKEN_MUST_NOT_ESCAPE" not in str(diagnostics)
