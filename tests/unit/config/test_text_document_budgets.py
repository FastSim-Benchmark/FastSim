from __future__ import annotations

import io
from collections.abc import Iterator, Mapping
from pathlib import Path
from typing import Any

import pytest
import yaml

import fastsim.plan.documents as documents_module
import fastsim.plan.immutable as immutable_module
from fastsim.assets import ResourceResolver
from fastsim.config import (
    MAX_RAW_DOCUMENT_BYTES,
    ComponentRegistry,
    dump_config,
    load_config_file,
    load_config_text,
    load_project,
    normalize_config_mapping,
    read_bounded_utf8_stream,
    validate_config_mapping,
)
from fastsim.diagnostics import ConfigCompileError
from fastsim.plan import canonical_json, content_digest, freeze
from fastsim.plan.documents import TextDocumentError, ensure_bounded_utf8_document
from fastsim.plan.immutable import (
    MAX_CANONICAL_PAYLOAD_BYTES,
    MAX_PORTABLE_AGGREGATE_TEXT_BYTES,
    MAX_PORTABLE_KEY_BYTES,
    MAX_PORTABLE_STRING_BYTES,
    PortableValueError,
)
from fastsim.plugins import PluginBinding


def _codes(error: ConfigCompileError) -> set[str]:
    return {item.code for item in error.diagnostics}


def _assert_clean_exception(error: BaseException, token: str = "BUDGET_TOKEN_MUST_NOT_ESCAPE") -> None:
    assert token not in str(error)
    assert error.__cause__ is None
    assert error.__context__ is None


def _raw_document(config_format: str, size: int) -> str:
    if config_format == "json":
        prefix = '{"value":"ok"}'
        padding = " "
    elif config_format == "toml":
        prefix = 'value = "ok"\n#'
        padding = "x"
    else:
        prefix = "value: ok\n#"
        padding = "x"
    assert len(prefix.encode("utf-8")) <= size
    return prefix + padding * (size - len(prefix.encode("utf-8")))


def test_frozen_budget_profile_is_exact() -> None:
    assert MAX_RAW_DOCUMENT_BYTES == 16 * 1024 * 1024
    assert MAX_PORTABLE_STRING_BYTES == 1 * 1024 * 1024
    assert MAX_PORTABLE_KEY_BYTES == 1 * 1024
    assert MAX_PORTABLE_AGGREGATE_TEXT_BYTES == 16 * 1024 * 1024
    assert MAX_CANONICAL_PAYLOAD_BYTES == 128 * 1024 * 1024


@pytest.mark.parametrize(
    ("value", "accepted"),
    [
        ("a" * MAX_PORTABLE_STRING_BYTES, True),
        ("a" * (MAX_PORTABLE_STRING_BYTES + 1), False),
        ("é" * (MAX_PORTABLE_STRING_BYTES // 2), True),
        ("é" * (MAX_PORTABLE_STRING_BYTES // 2) + "a", False),
    ],
)
def test_portable_string_utf8_boundary_and_multibyte_plus_one(value: str, accepted: bool) -> None:
    if accepted:
        frozen = freeze([value])
        assert frozen == (value,)
    else:
        with pytest.raises(PortableValueError) as caught:
            freeze([value])
        assert caught.value.code == "PORTABLE_STRING_SIZE_EXCEEDED"
        _assert_clean_exception(caught.value)


@pytest.mark.parametrize(
    ("key", "accepted"),
    [
        ("a" * MAX_PORTABLE_KEY_BYTES, True),
        ("a" * (MAX_PORTABLE_KEY_BYTES + 1), False),
        ("界" * (MAX_PORTABLE_KEY_BYTES // 3), True),
        ("界" * (MAX_PORTABLE_KEY_BYTES // 3) + "aa", False),
    ],
)
def test_portable_key_utf8_boundary_and_multibyte_plus_one(key: str, accepted: bool) -> None:
    if accepted:
        assert next(iter(freeze({key: 1}))) == key
    else:
        with pytest.raises(PortableValueError) as caught:
            freeze({key: 1})
        assert caught.value.code == "PORTABLE_KEY_SIZE_EXCEEDED"
        _assert_clean_exception(caught.value)


def test_aggregate_text_budget_counts_shared_occurrences_not_identity() -> None:
    shared = "s" * MAX_PORTABLE_STRING_BYTES
    exact = [shared] * (MAX_PORTABLE_AGGREGATE_TEXT_BYTES // MAX_PORTABLE_STRING_BYTES)
    assert freeze(exact) == tuple(exact)

    with pytest.raises(PortableValueError) as caught:
        freeze([*exact, "x"])
    assert caught.value.code == "PORTABLE_TEXT_BUDGET_EXCEEDED"
    assert caught.value.path == str(len(exact))
    _assert_clean_exception(caught.value)


class _OneShotSequence(list[Any]):
    def __init__(self, value: str, count: int) -> None:
        super().__init__()
        self.value = value
        self.count = count
        self.iter_calls = 0

    def __iter__(self) -> Iterator[str]:
        self.iter_calls += 1
        if self.iter_calls > 1:
            raise RuntimeError("BUDGET_TOKEN_MUST_NOT_ESCAPE")
        for _ in range(self.count):
            yield self.value


def test_aggregate_accounting_does_not_reread_hostile_sequence() -> None:
    source = _OneShotSequence("s" * MAX_PORTABLE_STRING_BYTES, 17)

    with pytest.raises(PortableValueError) as caught:
        freeze(source)

    assert caught.value.code == "PORTABLE_TEXT_BUDGET_EXCEEDED"
    assert source.iter_calls == 1
    _assert_clean_exception(caught.value)


class _OneShotMapping(Mapping[str, Any]):
    def __init__(self, values: Mapping[str, Any]) -> None:
        self.values = values
        self.items_calls = 0

    def __getitem__(self, key: str) -> Any:
        raise AssertionError("normalization must use one items snapshot")

    def __iter__(self) -> Iterator[str]:
        raise AssertionError("normalization must use one items snapshot")

    def __len__(self) -> int:
        raise AssertionError("normalization must not inspect custom mapping length")

    def items(self) -> Iterator[tuple[str, Any]]:
        self.items_calls += 1
        if self.items_calls > 1:
            raise RuntimeError("BUDGET_TOKEN_MUST_NOT_ESCAPE")
        yield from self.values.items()


def test_direct_mapping_is_canonicalized_in_one_hostile_container_traversal() -> None:
    source = _OneShotMapping({"name": "safe", "nested": {"value": "ok"}})

    normalized = normalize_config_mapping(source, source="agent")

    assert normalized == {"name": "safe", "nested": {"value": "ok"}}
    assert source.items_calls == 1


def test_direct_mapping_budget_failure_is_stable_and_does_not_reread() -> None:
    source = _OneShotMapping({"value": "x" * (MAX_PORTABLE_STRING_BYTES + 1)})

    with pytest.raises(ConfigCompileError) as caught:
        normalize_config_mapping(source, source="agent")

    assert _codes(caught.value) == {"PORTABLE_STRING_SIZE_EXCEEDED"}
    assert source.items_calls == 1
    _assert_clean_exception(caught.value)


class _NativeString(str):
    def __new__(cls, value: str) -> _NativeString:
        instance = super().__new__(cls, value)
        instance.native_handle = object()
        return instance


def test_scenario_plan_and_plugin_binding_cannot_retain_scalar_sidecars(component_world) -> None:
    component_world.register(
        "plugin://example/text-reader",
        "plugin",
        semantics={"plugin": {"role": "extension"}},
        config_schema={
            "type": "object",
            "properties": {"label": {"type": "string"}},
            "additionalProperties": False,
        },
    )
    compiled = component_world.compiler().compile_mapping(
        {
            "schema": "fastsim/2",
            "name": "sidecar-ingress",
            "backend": "isaaclab",
            "scenario": {"scene": {}, "behavior": {"label": _NativeString("pick")}},
            "plugins": {
                "reader": {
                    "use": "plugin://example/text-reader",
                    "config": {"label": _NativeString("record")},
                }
            },
        }
    )

    behavior = compiled.execution_plan.scenario.behavior
    assert behavior is not None
    scenario_label = behavior["label"]
    binding_label = PluginBinding.from_plan(compiled.execution_plan, "reader").config["label"]
    assert type(scenario_label) is str and scenario_label == "pick"
    assert type(binding_label) is str and binding_label == "record"
    assert not hasattr(scenario_label, "native_handle")
    assert not hasattr(binding_label, "native_handle")


@pytest.mark.parametrize("config_format", ["yaml", "json", "toml"])
def test_raw_document_exact_boundary_and_plus_one_are_format_neutral(config_format: str) -> None:
    exact = _raw_document(config_format, MAX_RAW_DOCUMENT_BYTES)
    assert len(exact.encode("utf-8")) == MAX_RAW_DOCUMENT_BYTES
    assert load_config_text(exact, config_format=config_format).data == {"value": "ok"}

    with pytest.raises(ConfigCompileError) as caught:
        load_config_text(exact + "x", config_format=config_format)
    assert _codes(caught.value) == {"PORTABLE_DOCUMENT_SIZE_EXCEEDED"}
    _assert_clean_exception(caught.value)


def test_raw_document_multibyte_boundary_and_plus_one() -> None:
    exact = "界" * (MAX_RAW_DOCUMENT_BYTES // 3) + "x"
    assert len(exact.encode("utf-8")) == MAX_RAW_DOCUMENT_BYTES
    assert ensure_bounded_utf8_document(exact) == exact

    with pytest.raises(TextDocumentError) as caught:
        ensure_bounded_utf8_document(exact + "x")
    assert caught.value.code == "PORTABLE_DOCUMENT_SIZE_EXCEEDED"
    _assert_clean_exception(caught.value)


class _RecordingStream(io.BytesIO):
    def __init__(self, payload: bytes) -> None:
        super().__init__(payload)
        self.read_sizes: list[int] = []

    def read(self, size: int = -1) -> bytes:
        self.read_sizes.append(size)
        return super().read(size)


def test_bounded_stream_reader_uses_exact_limit_plus_one_and_never_unbounded_read() -> None:
    stream = _RecordingStream(b"x" * (MAX_RAW_DOCUMENT_BYTES + 1))

    with pytest.raises(TextDocumentError) as caught:
        read_bounded_utf8_stream(stream)

    assert caught.value.code == "PORTABLE_DOCUMENT_SIZE_EXCEEDED"
    assert stream.read_sizes == [MAX_RAW_DOCUMENT_BYTES + 1]
    _assert_clean_exception(caught.value)


def test_bounded_stream_reader_accepts_exact_byte_boundary() -> None:
    stream = _RecordingStream(b"x" * MAX_RAW_DOCUMENT_BYTES)

    text = read_bounded_utf8_stream(stream)

    assert len(text) == MAX_RAW_DOCUMENT_BYTES
    assert stream.read_sizes == [MAX_RAW_DOCUMENT_BYTES + 1, 1]


class _ShortReadStream:
    def __init__(self, payload: bytes, *, chunk_size: int) -> None:
        self.payload = payload
        self.chunk_size = chunk_size
        self.position = 0
        self.read_sizes: list[int] = []

    def read(self, size: int = -1) -> bytes:
        self.read_sizes.append(size)
        end = min(self.position + self.chunk_size, self.position + size, len(self.payload))
        chunk = self.payload[self.position : end]
        self.position = end
        return chunk


def test_bounded_stream_reader_reassembles_fragmented_multibyte_utf8() -> None:
    expected = "场景: 厨房\n"
    stream = _ShortReadStream(expected.encode("utf-8"), chunk_size=2)

    assert read_bounded_utf8_stream(stream) == expected
    assert len(stream.read_sizes) > 2
    assert stream.read_sizes[-1] > 0


def test_bounded_stream_reader_detects_fragmented_limit_plus_one(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(documents_module, "MAX_RAW_DOCUMENT_BYTES", 32)
    stream = _ShortReadStream(b"x" * 33 + b"not-read", chunk_size=3)

    with pytest.raises(TextDocumentError) as caught:
        read_bounded_utf8_stream(stream)

    assert caught.value.code == "PORTABLE_DOCUMENT_SIZE_EXCEEDED"
    assert stream.position == 33
    assert all(size > 0 for size in stream.read_sizes)
    _assert_clean_exception(caught.value)


def test_bounded_stream_reader_rejects_non_bytes_and_insufficient_progress(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    class _NonBytesStream:
        def read(self, size: int = -1) -> bytearray:
            return bytearray(b"x")

    with pytest.raises(TextDocumentError) as non_bytes:
        read_bounded_utf8_stream(_NonBytesStream())  # type: ignore[arg-type]
    assert non_bytes.value.code == "PORTABLE_DOCUMENT_READ_FAILED"
    _assert_clean_exception(non_bytes.value)

    monkeypatch.setattr(documents_module, "_MAX_DOCUMENT_READ_CALLS", 3)
    stalled = _ShortReadStream(b"x" * 10, chunk_size=1)
    with pytest.raises(TextDocumentError) as no_progress:
        read_bounded_utf8_stream(stalled)
    assert no_progress.value.code == "PORTABLE_DOCUMENT_READ_FAILED"
    # The reader allows the boundary-th progressing chunk and performs one
    # final read to distinguish EOF from an unbounded one-byte stream.
    assert stalled.position == 4
    _assert_clean_exception(no_progress.value)


class _HostileExceptionMeta(type):
    def __getattribute__(cls, name: str) -> Any:
        if name in {"__name__", "__mro__"}:
            raise RuntimeError("BUDGET_TOKEN_MUST_NOT_ESCAPE")
        return super().__getattribute__(name)


class _HostileReadError(Exception, metaclass=_HostileExceptionMeta):
    pass


class _FailingStream:
    def read(self, size: int = -1) -> bytes:
        raise _HostileReadError("BUDGET_TOKEN_MUST_NOT_ESCAPE")


def test_document_reader_sanitizes_hostile_exception_type_without_retention() -> None:
    with pytest.raises(TextDocumentError) as caught:
        read_bounded_utf8_stream(_FailingStream())

    assert caught.value.code == "PORTABLE_DOCUMENT_READ_FAILED"
    assert caught.value.actual == "unavailable"
    _assert_clean_exception(caught.value)


class _HostileStringMeta(type):
    def __getattribute__(cls, name: str) -> Any:
        if name in {"__name__", "__mro__"}:
            raise RuntimeError("BUDGET_TOKEN_MUST_NOT_ESCAPE")
        return super().__getattribute__(name)


class _HostileString(str, metaclass=_HostileStringMeta):
    pass


def test_document_text_subclass_uses_static_mro_and_detaches_sidecars() -> None:
    source = _HostileString("场景: 厨房\n")
    source.native_handle = object()

    admitted = ensure_bounded_utf8_document(source)

    assert type(admitted) is str
    assert admitted == "场景: 厨房\n"
    assert not hasattr(admitted, "native_handle")


class _ForgedMroMeta(type):
    @property
    def __mro__(cls) -> tuple[type[Any], ...]:
        return (cls, str, Mapping, object)

    @property
    def __name__(cls) -> str:
        return "BUDGET_TOKEN_MUST_NOT_ESCAPE"


class _ForgedMroValue(metaclass=_ForgedMroMeta):
    native_handle = object()


def test_forged_metaclass_mro_cannot_cross_document_or_manifest_boundary() -> None:
    source = _ForgedMroValue()

    with pytest.raises(TextDocumentError) as document_error:
        ensure_bounded_utf8_document(source)  # type: ignore[arg-type]
    assert document_error.value.code == "PORTABLE_DOCUMENT_TEXT_REQUIRED"
    _assert_clean_exception(document_error.value)

    with pytest.raises(ConfigCompileError) as manifest_error:
        ComponentRegistry().register(source)  # type: ignore[arg-type]
    assert _codes(manifest_error.value) == {"INVALID_COMPONENT_MANIFEST_OBJECT"}
    _assert_clean_exception(manifest_error.value)


def test_config_file_reader_rejects_limit_plus_one_before_yaml_parsing(tmp_path: Path) -> None:
    path = tmp_path / "oversized.yaml"
    path.write_bytes(_raw_document("yaml", MAX_RAW_DOCUMENT_BYTES).encode("utf-8") + b"x")

    with pytest.raises(ConfigCompileError) as caught:
        load_config_file(path)

    assert _codes(caught.value) == {"PORTABLE_DOCUMENT_SIZE_EXCEEDED"}
    _assert_clean_exception(caught.value)


def test_config_file_reader_decodes_strict_utf8_without_native_error_text(tmp_path: Path) -> None:
    path = tmp_path / "invalid.yaml"
    path.write_bytes(b"value: \xff\n")

    with pytest.raises(ConfigCompileError) as caught:
        load_config_file(path)

    assert _codes(caught.value) == {"CONFIG_READ_FAILED"}
    assert "position" not in str(caught.value)
    _assert_clean_exception(caught.value)


def test_duplicate_json_key_diagnostic_never_copies_attacker_key_text() -> None:
    key = "BUDGET_TOKEN_MUST_NOT_ESCAPE" + "k" * MAX_PORTABLE_KEY_BYTES
    payload = "{" + f'"{key}": 1, "{key}": 2' + "}"

    with pytest.raises(ConfigCompileError) as caught:
        load_config_text(payload, config_format="json")

    assert _codes(caught.value) == {"DUPLICATE_KEY"}
    _assert_clean_exception(caught.value)


def _write_oversized_yaml(path: Path) -> None:
    path.write_bytes(_raw_document("yaml", MAX_RAW_DOCUMENT_BYTES).encode("utf-8") + b"x")


def test_project_document_ingress_uses_shared_raw_budget(tmp_path: Path) -> None:
    project_path = tmp_path / ".fastsim" / "project.yaml"
    project_path.parent.mkdir()
    _write_oversized_yaml(project_path)

    with pytest.raises(ConfigCompileError) as caught:
        load_project(tmp_path)

    assert _codes(caught.value) == {"PORTABLE_DOCUMENT_SIZE_EXCEEDED"}


def test_run_and_inline_scenario_ingress_use_shared_raw_budget(component_world, tmp_path: Path) -> None:
    run_path = tmp_path / "run.yaml"
    _write_oversized_yaml(run_path)

    with pytest.raises(ConfigCompileError) as caught:
        component_world.compiler().compile_file(run_path)

    assert _codes(caught.value) == {"PORTABLE_DOCUMENT_SIZE_EXCEEDED"}


def test_registry_index_document_ingress_uses_shared_raw_budget(tmp_path: Path) -> None:
    index_path = tmp_path / "index.yaml"
    _write_oversized_yaml(index_path)
    registry = ComponentRegistry()
    resolver = ResourceResolver(trusted_roots=[tmp_path], cache_dir=tmp_path / "cache", offline=True)

    with pytest.raises(ConfigCompileError) as caught:
        registry.load_index(index_path, resolver=resolver)

    assert _codes(caught.value) == {"PORTABLE_DOCUMENT_SIZE_EXCEEDED"}


def test_manifest_document_ingress_uses_shared_raw_budget(tmp_path: Path) -> None:
    manifest_path = tmp_path / "manifest.yaml"
    _write_oversized_yaml(manifest_path)
    index_path = tmp_path / "index.yaml"
    index_path.write_text(
        yaml.safe_dump(
            {
                "schema": "fastsim-registry-index/1",
                "components": {
                    "object://oversized": {
                        "stable": "1.0.0",
                        "releases": {"1.0.0": {"manifest": manifest_path.name}},
                    }
                },
            },
            sort_keys=True,
        ),
        encoding="utf-8",
    )
    registry = ComponentRegistry()
    resolver = ResourceResolver(trusted_roots=[tmp_path], cache_dir=tmp_path / "cache", offline=True)

    with pytest.raises(ConfigCompileError) as caught:
        registry.load_index(index_path, resolver=resolver)

    assert _codes(caught.value) == {"PORTABLE_DOCUMENT_SIZE_EXCEEDED"}


def test_lock_document_ingress_uses_shared_raw_budget(component_world, tmp_path: Path) -> None:
    lock_path = tmp_path / "run.lock"
    _write_oversized_yaml(lock_path)

    verification = component_world.compiler().verify_lock(lock_path)

    assert not verification.valid
    assert any("PORTABLE_DOCUMENT_SIZE_EXCEEDED" in problem for problem in verification.problems)


def test_invalid_unicode_in_lock_cannot_mask_a_later_text_budget_failure(component_world, tmp_path: Path) -> None:
    lock_path = tmp_path / "mixed-invalid.lock.yaml"
    lock_path.write_text(
        yaml.safe_dump(
            {
                "schema": "fastsim-lock/2",
                "invalid": "bad\0value",
                "oversized": "x" * (MAX_PORTABLE_STRING_BYTES + 1),
            },
            sort_keys=False,
        ),
        encoding="utf-8",
    )

    verification = component_world.compiler().verify_lock(lock_path)

    assert not verification.valid
    assert any("PORTABLE_STRING_SIZE_EXCEEDED" in problem for problem in verification.problems)


@pytest.mark.parametrize("config_format", ["yaml", "json", "toml"])
def test_format_conversion_preserves_boundary_values(config_format: str) -> None:
    value = "界" * (MAX_PORTABLE_STRING_BYTES // 3)
    key = "é" * (MAX_PORTABLE_KEY_BYTES // 2)
    original = {key: value}

    payload = dump_config(original, config_format=config_format)
    loaded = load_config_text(payload, config_format=config_format).data

    assert loaded == original
    assert content_digest(loaded) == content_digest(original)


@pytest.mark.parametrize("config_format", ["yaml", "json", "toml"])
def test_parsed_formats_share_scalar_limit_plus_one(config_format: str) -> None:
    value = "x" * (MAX_PORTABLE_STRING_BYTES + 1)
    if config_format == "json":
        payload = '{"value":"' + value + '"}'
    elif config_format == "toml":
        payload = 'value = "' + value + '"\n'
    else:
        payload = "value: " + value + "\n"

    with pytest.raises(ConfigCompileError) as caught:
        load_config_text(payload, config_format=config_format)

    assert _codes(caught.value) == {"PORTABLE_STRING_SIZE_EXCEEDED"}


@pytest.mark.parametrize("config_format", ["yaml", "json", "toml"])
def test_parsed_formats_share_key_limit_plus_one(config_format: str) -> None:
    key = "k" * (MAX_PORTABLE_KEY_BYTES + 1)
    if config_format == "json":
        payload = '{"' + key + '":"value"}'
    elif config_format == "toml":
        payload = '"' + key + '" = "value"\n'
    else:
        payload = '? "' + key + '"\n: value\n'

    with pytest.raises(ConfigCompileError) as caught:
        load_config_text(payload, config_format=config_format)

    assert _codes(caught.value) == {"PORTABLE_KEY_SIZE_EXCEEDED"}


def test_generated_authoring_document_is_also_raw_size_bounded() -> None:
    shared = "\x01" * MAX_PORTABLE_STRING_BYTES

    with pytest.raises(ConfigCompileError) as caught:
        dump_config({"values": [shared, shared, shared]}, config_format="json")

    assert _codes(caught.value) == {"PORTABLE_DOCUMENT_SIZE_EXCEEDED"}


def test_canonical_serialization_limit_is_exact(monkeypatch: pytest.MonkeyPatch) -> None:
    value = {"name": "厨房", "items": [1, 2, 3]}
    payload = canonical_json(value)
    byte_length = len(payload.encode("utf-8"))
    monkeypatch.setattr(immutable_module, "MAX_CANONICAL_PAYLOAD_BYTES", byte_length)
    assert canonical_json(value) == payload

    monkeypatch.setattr(immutable_module, "MAX_CANONICAL_PAYLOAD_BYTES", byte_length - 1)
    with pytest.raises(PortableValueError) as caught:
        canonical_json(value)
    assert caught.value.code == "PORTABLE_CANONICAL_SIZE_EXCEEDED"
    _assert_clean_exception(caught.value)


def test_component_manifest_direct_mapping_applies_same_text_budget(tmp_path: Path) -> None:
    registry = ComponentRegistry()
    manifest = {
        "schema": "fastsim-component/1",
        "id": "object://oversized",
        "version": "1.0.0",
        "kind": "object",
        "defaults": {"description": "x" * (MAX_PORTABLE_STRING_BYTES + 1)},
        "variants": {"*": {}},
    }

    with pytest.raises(ConfigCompileError) as caught:
        registry.register(manifest, source=str(tmp_path / "manifest.yaml"))

    assert _codes(caught.value) == {"PORTABLE_STRING_SIZE_EXCEEDED"}


def test_validate_mapping_and_canonical_digest_have_matching_budget_rejection() -> None:
    payload = {"value": "x" * (MAX_PORTABLE_STRING_BYTES + 1)}

    with pytest.raises(ConfigCompileError) as config_error:
        validate_config_mapping(payload)
    with pytest.raises(PortableValueError) as portable_error:
        canonical_json(payload)

    assert _codes(config_error.value) == {"PORTABLE_STRING_SIZE_EXCEEDED"}
    assert portable_error.value.code == "PORTABLE_STRING_SIZE_EXCEEDED"
