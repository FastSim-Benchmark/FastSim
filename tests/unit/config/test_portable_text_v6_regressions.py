from __future__ import annotations

import gc
import io
import tracemalloc
import weakref
from collections.abc import Callable, Mapping
from pathlib import Path
from types import FrameType
from typing import Any

import pytest

import fastsim.config.compiler as compiler_module
import fastsim.plan.documents as documents_module
import fastsim.plan.immutable as immutable_module
from fastsim.assets import ResourceResolver
from fastsim.config import ConfigCompileError, load_config_file, load_config_text
from fastsim.config.compiler import ConfigCompiler
from fastsim.config.ingress import _detach_config_source
from fastsim.config.registry import ComponentRegistry
from fastsim.config.yaml_loader import load_yaml_strict
from fastsim.plan import freeze
from fastsim.plan.documents import (
    TextDocumentError,
    decode_bounded_utf8_document,
    ensure_bounded_utf8_document,
    read_bounded_utf8_stream,
)
from fastsim.plan.immutable import FrozenDict, PortableValueError
from fastsim.plan.ingress import _detach_bounded_path

_PEAK_LIMIT = 524_288
_MARKER = "FASTSIM_V6_NATIVE_SIDECAR_MARKER"
_RAW_LOCAL_NAMES = {
    "text",
    "source",
    "config_format",
    "canonical_text",
    "canonical_source",
    "canonical_format",
    "path",
    "source_path",
}


class _OwnedString(str):
    pass


def _is_fastsim_package_frame(frame: FrameType) -> bool:
    module_name = frame.f_globals.get("__name__")
    return type(module_name) is str and (module_name == "fastsim" or module_name.startswith("fastsim."))


def _assert_parse_error_is_detached(
    error: ConfigCompileError,
    *,
    forbidden: tuple[object, ...] = (),
    marker: str = _MARKER,
) -> None:
    assert error.__cause__ is None
    assert error.__context__ is None
    traceback = error.__traceback__
    while traceback is not None:
        frame = traceback.tb_frame
        if _is_fastsim_package_frame(frame):
            for name, value in frame.f_locals.items():
                assert all(value is not item for item in forbidden), (frame.f_code.co_name, name)
                if type(value) is str:
                    assert marker not in value, (frame.f_code.co_name, name)
                elif type(value) is bytes:
                    assert marker.encode() not in value, (frame.f_code.co_name, name)
                if name in _RAW_LOCAL_NAMES:
                    assert value in {"", None, b""}, (frame.f_code.co_name, name, value)
        traceback = traceback.tb_next
    for diagnostic in error.diagnostics:
        assert type(diagnostic.code) is str
        assert type(diagnostic.message) is str
        assert type(diagnostic.path) is str
        assert len(diagnostic.code.encode("utf-8")) <= 128
        assert len(diagnostic.message.encode("utf-8")) <= 4_096
        if diagnostic.location is not None:
            assert type(diagnostic.location.source) is str
            assert len(diagnostic.location.source.encode("utf-8")) <= 4_096


_TEXT_REJECTIONS: Mapping[str, Mapping[str, str]] = {
    "yaml": {
        "syntax": f"marker: {_MARKER!r}\nbroken: [\n",
        "duplicate": f"marker: {_MARKER!r}\nx: 1\nx: 2\n",
        "root": f"- {_MARKER!r}\n",
        "portable": f'marker: {_MARKER!r}\nx: "\\0"\n',
    },
    "json": {
        "syntax": f'{{"marker":"{_MARKER}","broken":}}',
        "duplicate": f'{{"marker":"{_MARKER}","x":1,"x":2}}',
        "root": f'["{_MARKER}"]',
        "portable": f'{{"marker":"{_MARKER}","x":"\\u0000"}}',
    },
    "toml": {
        "syntax": f'marker = "{_MARKER}"\nbroken = "',
        "duplicate": f'marker = "{_MARKER}"\nx=1\nx=2\n',
        "portable": f'marker = "{_MARKER}"\nx = "\\u0000"',
    },
}


@pytest.mark.parametrize(
    ("config_format", "kind"),
    [(config_format, kind) for config_format, cases in _TEXT_REJECTIONS.items() for kind in cases],
)
def test_text_parser_rejections_escape_only_detached_diagnostics(config_format: str, kind: str) -> None:
    document = _TEXT_REJECTIONS[config_format][kind]
    captured: ConfigCompileError | None = None
    try:
        load_config_text(document, config_format=config_format, source=f"{kind}.{config_format}")  # type: ignore[arg-type]
    except ConfigCompileError as caught:
        captured = caught
    assert captured is not None
    _assert_parse_error_is_detached(captured, forbidden=(document,))


@pytest.mark.parametrize("config_format", ["yaml", "json", "toml"])
def test_file_parser_rejection_does_not_leave_document_in_candidate_frames(
    tmp_path: Path,
    config_format: str,
) -> None:
    document = _TEXT_REJECTIONS[config_format]["syntax"]
    path = tmp_path / f"broken.{config_format}"
    path.write_text(document, encoding="utf-8")
    captured: ConfigCompileError | None = None
    try:
        load_config_file(path)
    except ConfigCompileError as caught:
        captured = caught
    assert captured is not None
    _assert_parse_error_is_detached(captured)


@pytest.mark.parametrize("kind", ["syntax", "duplicate", "root", "portable"])
def test_direct_yaml_parser_rejections_use_the_same_detached_boundary(kind: str) -> None:
    document = _TEXT_REJECTIONS["yaml"][kind]
    captured: ConfigCompileError | None = None
    try:
        load_yaml_strict(document, source=f"{kind}.yaml")
    except ConfigCompileError as caught:
        captured = caught
    assert captured is not None
    _assert_parse_error_is_detached(captured, forbidden=(document,))


def test_parser_rejection_releases_document_and_source_subtype_sidecars() -> None:
    document: _OwnedString | None = _OwnedString(_TEXT_REJECTIONS["json"]["syntax"])
    source: _OwnedString | None = _OwnedString("owned.json")
    document.owner = object()
    source.owner = object()
    document_reference = weakref.ref(document)
    source_reference = weakref.ref(source)
    captured: ConfigCompileError | None = None
    try:
        load_config_text(document, config_format="json", source=source)
    except ConfigCompileError as caught:
        captured = caught
    document = None
    source = None
    gc.collect()
    assert captured is not None
    _assert_parse_error_is_detached(captured)
    assert document_reference() is None
    assert source_reference() is None


def _location_lookup_peak(path: str) -> tuple[int, tuple[Any, ...]]:
    locations = load_config_text("root: 1\n", config_format="yaml", source="lookup.yaml").locations
    arguments: tuple[Any, ...] | None = None
    tracemalloc.start()
    try:
        try:
            locations[path]
        except KeyError as caught:
            arguments = caught.args
        _, peak = tracemalloc.get_traced_memory()
    finally:
        tracemalloc.stop()
    assert arguments is not None
    return peak, arguments


def test_exact_multibyte_location_lookup_uses_fixed_chunk_admission() -> None:
    path = chr(0x1F600) * immutable_module._MAX_PORTABLE_DIAGNOSTIC_PATH_BYTES
    peak, arguments = _location_lookup_peak(path)
    assert arguments == ("<location-path-too-large>",)
    assert peak < _PEAK_LIMIT


def test_location_lookup_rejects_string_subtypes_without_copying_them() -> None:
    path = _OwnedString(chr(0x1F600) * immutable_module._MAX_PORTABLE_DIAGNOSTIC_PATH_BYTES)
    peak, arguments = _location_lookup_peak(path)
    assert arguments == ("<invalid-location-path>",)
    assert peak < _PEAK_LIMIT


@pytest.mark.parametrize(
    ("operation", "argument"),
    [
        (ensure_bounded_utf8_document, "before\0after"),
        (decode_bounded_utf8_document, b"before\0after"),
        (read_bounded_utf8_stream, io.BytesIO(b"before\0after")),
    ],
    ids=("text", "bytes", "stream"),
)
def test_raw_document_entries_reject_nul_without_exception_chaining(
    operation: Callable[[Any], str],
    argument: Any,
) -> None:
    captured: TextDocumentError | None = None
    try:
        operation(argument)
    except TextDocumentError as caught:
        captured = caught
    assert captured is not None
    assert captured.code in {"PORTABLE_DOCUMENT_INVALID_UTF8", "PORTABLE_DOCUMENT_INVALID_UNICODE"}
    assert captured.__cause__ is None and captured.__context__ is None
    traceback = captured.__traceback__
    while traceback is not None:
        if _is_fastsim_package_frame(traceback.tb_frame):
            assert all(value is not argument for value in traceback.tb_frame.f_locals.values())
        traceback = traceback.tb_next


@pytest.mark.parametrize("config_format", ["yaml", "json", "toml"])
def test_raw_nul_is_rejected_before_format_specific_parsing(config_format: str) -> None:
    with pytest.raises(ConfigCompileError) as caught:
        load_config_text("before\0after", config_format=config_format)  # type: ignore[arg-type]
    assert {item.code for item in caught.value.diagnostics} <= {
        "PORTABLE_DOCUMENT_INVALID_UTF8",
        "PORTABLE_DOCUMENT_INVALID_UNICODE",
    }
    assert caught.value.__cause__ is None and caught.value.__context__ is None


def test_raw_document_nul_and_size_boundaries_remain_exact(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(documents_module, "MAX_RAW_DOCUMENT_BYTES", 8)
    assert ensure_bounded_utf8_document("x" * 8) == "x" * 8
    assert decode_bounded_utf8_document(b"x" * 8) == "x" * 8
    assert read_bounded_utf8_stream(io.BytesIO(b"x" * 8)) == "x" * 8
    for operation, argument in (
        (ensure_bounded_utf8_document, "x" * 7 + "\0"),
        (decode_bounded_utf8_document, b"x" * 7 + b"\0"),
        (read_bounded_utf8_stream, io.BytesIO(b"x" * 7 + b"\0")),
    ):
        with pytest.raises(TextDocumentError) as caught:
            operation(argument)
        assert caught.value.code in {"PORTABLE_DOCUMENT_INVALID_UTF8", "PORTABLE_DOCUMENT_INVALID_UNICODE"}
    for operation, argument in (
        (ensure_bounded_utf8_document, "x" * 9),
        (decode_bounded_utf8_document, b"x" * 9),
        (read_bounded_utf8_stream, io.BytesIO(b"x" * 9)),
    ):
        with pytest.raises(TextDocumentError) as caught:
            operation(argument)
        assert caught.value.code == "PORTABLE_DOCUMENT_SIZE_EXCEEDED"
    for operation, argument in (
        (ensure_bounded_utf8_document, "x" * 8 + "\0"),
        (decode_bounded_utf8_document, b"x" * 8 + b"\0"),
        (read_bounded_utf8_stream, io.BytesIO(b"x" * 8 + b"\0")),
    ):
        with pytest.raises(TextDocumentError) as caught:
            operation(argument)
        assert caught.value.code == "PORTABLE_DOCUMENT_SIZE_EXCEEDED"


@pytest.mark.parametrize("entry", ["bytes", "stream"])
def test_each_payload_chunk_receives_only_one_nul_admission_scan(
    monkeypatch: pytest.MonkeyPatch,
    entry: str,
) -> None:
    original = documents_module._payload_contains_nul
    scans = 0

    def recording_scan(payload: bytes) -> bool:
        nonlocal scans
        scans += 1
        return original(payload)

    monkeypatch.setattr(documents_module, "_payload_contains_nul", recording_scan)
    payload = b"valid-document"
    if entry == "bytes":
        assert decode_bounded_utf8_document(payload) == "valid-document"
    else:
        assert read_bounded_utf8_stream(io.BytesIO(payload)) == "valid-document"
    assert scans == 1


def test_utf8_admission_rejects_nul_only_for_the_validating_contract() -> None:
    assert immutable_module._bounded_utf8_byte_length("a\0b", max_bytes=3) == (
        None,
        "invalid_unicode",
    )
    assert immutable_module._bounded_utf8_byte_length(
        "a\0\ud800b",
        max_bytes=6,
        errors="surrogatepass",
    ) == (6, None)
    immutable_module.validate_portable_value(
        {"value": "a\0\ud800b"},
        _validate_unicode=False,
    )


@pytest.mark.parametrize("entry", ["path", "source", "document"])
def test_strict_nul_ingress_is_rejected_by_its_single_utf8_admission(
    monkeypatch: pytest.MonkeyPatch,
    entry: str,
) -> None:
    value = _OwnedString("before\0after")
    original = immutable_module._bounded_utf8_byte_length
    identities: list[int] = []

    def recording_counter(text: str, **kwargs: Any) -> tuple[int | None, str | None]:
        if text is value:
            identities.append(id(text))
        return original(text, **kwargs)

    monkeypatch.setattr(immutable_module, "_bounded_utf8_byte_length", recording_counter)
    if entry == "path":
        result, failure = _detach_bounded_path(value, max_bytes=64)
        assert result is None and failure == "UnicodeEncodeError"
    elif entry == "source":
        result, failure = _detach_config_source(value)
        assert result is None and failure == "UnicodeEncodeError"
    else:
        with pytest.raises(TextDocumentError) as caught:
            ensure_bounded_utf8_document(value)
        assert caught.value.code == "PORTABLE_DOCUMENT_INVALID_UTF8"
    assert identities == [id(value)]


def test_shared_nominal_string_is_scanned_once_and_charged_per_occurrence(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    shared = _OwnedString("界" * 16)
    original = immutable_module._bounded_utf8_byte_length
    observed: list[type[Any]] = []

    def recording_counter(text: str, **kwargs: Any) -> tuple[int | None, str | None]:
        if str.__eq__(text, shared):
            observed.append(type(text))
        return original(text, **kwargs)

    monkeypatch.setattr(immutable_module, "_bounded_utf8_byte_length", recording_counter)
    monkeypatch.setattr(immutable_module, "MAX_PORTABLE_AGGREGATE_TEXT_BYTES", 11 + 48)
    with pytest.raises(PortableValueError) as caught:
        freeze({"first": shared, "second": shared})
    assert caught.value.code == "PORTABLE_TEXT_BUDGET_EXCEEDED"
    assert observed == [_OwnedString]


def test_cached_scalar_length_is_rechecked_against_mapping_key_limit(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    shared = _OwnedString("x" * (immutable_module.MAX_PORTABLE_KEY_BYTES + 1))
    original = immutable_module._bounded_utf8_byte_length
    scans = 0

    def recording_counter(text: str, **kwargs: Any) -> tuple[int | None, str | None]:
        nonlocal scans
        if text is shared:
            scans += 1
        return original(text, **kwargs)

    monkeypatch.setattr(immutable_module, "_bounded_utf8_byte_length", recording_counter)
    with pytest.raises(PortableValueError) as caught:
        freeze({"first": shared, "later": {shared: 1}})
    assert caught.value.code == "PORTABLE_KEY_SIZE_EXCEEDED"
    assert scans == 1


def test_mapping_key_admission_is_reused_by_a_later_scalar_occurrence(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    shared = _OwnedString("界" * 16)
    original = immutable_module._bounded_utf8_byte_length
    scans = 0

    def recording_counter(text: str, **kwargs: Any) -> tuple[int | None, str | None]:
        nonlocal scans
        if text is shared:
            scans += 1
        return original(text, **kwargs)

    monkeypatch.setattr(immutable_module, "_bounded_utf8_byte_length", recording_counter)
    result = freeze({"first": {shared: 1}, "later": shared})
    assert result["first"]["界" * 16] == 1
    assert result["later"] == "界" * 16
    assert scans == 1


def test_equal_distinct_string_identities_are_each_scanned(monkeypatch: pytest.MonkeyPatch) -> None:
    first = _OwnedString("same")
    second = _OwnedString("same")
    original = immutable_module._bounded_utf8_byte_length
    observed: list[int] = []

    def recording_counter(text: str, **kwargs: Any) -> tuple[int | None, str | None]:
        if text is first or text is second:
            observed.append(id(text))
        return original(text, **kwargs)

    monkeypatch.setattr(immutable_module, "_bounded_utf8_byte_length", recording_counter)
    result = freeze({"first": first, "second": second})
    assert result["first"] == result["second"] == "same"
    assert observed == [id(first), id(second)]


def test_frozen_dict_nominal_key_is_scanned_once(monkeypatch: pytest.MonkeyPatch) -> None:
    key = _OwnedString("key")
    original = immutable_module._bounded_utf8_byte_length
    scans = 0

    def recording_counter(text: str, **kwargs: Any) -> tuple[int | None, str | None]:
        nonlocal scans
        if text is key:
            scans += 1
        return original(text, **kwargs)

    monkeypatch.setattr(immutable_module, "_bounded_utf8_byte_length", recording_counter)
    result = FrozenDict({key: 1})
    assert result["key"] == 1 and type(next(iter(result))) is str
    assert scans == 1


@pytest.mark.parametrize("fail", [False, True])
def test_text_identity_cache_releases_subtype_sidecar_after_traversal(
    monkeypatch: pytest.MonkeyPatch,
    fail: bool,
) -> None:
    shared: _OwnedString | None = _OwnedString("owned")
    shared.owner = object()
    reference = weakref.ref(shared)
    if fail:
        monkeypatch.setattr(immutable_module, "MAX_PORTABLE_AGGREGATE_TEXT_BYTES", 6)
        with pytest.raises(PortableValueError):
            freeze({"value": shared})
    else:
        assert freeze({"value": shared})["value"] == "owned"
    shared = None
    gc.collect()
    assert reference() is None


@pytest.mark.parametrize("entry", ["path", "source", "document"])
def test_shared_text_ingress_carries_precomputed_length_without_rescan(
    monkeypatch: pytest.MonkeyPatch,
    entry: str,
) -> None:
    value = _OwnedString("bounded")
    original = immutable_module._bounded_utf8_byte_length
    scans: list[type[Any]] = []

    def recording_counter(text: str, **kwargs: Any) -> tuple[int | None, str | None]:
        if str.__eq__(text, value):
            scans.append(type(text))
        return original(text, **kwargs)

    monkeypatch.setattr(immutable_module, "_bounded_utf8_byte_length", recording_counter)
    if entry == "path":
        result, failure = _detach_bounded_path(value, max_bytes=64)
    elif entry == "source":
        result, failure = _detach_config_source(value)
    else:
        result = ensure_bounded_utf8_document(value)
        failure = None
    assert result == "bounded" and type(result) is str and failure is None
    assert scans == [_OwnedString]


def test_backend_capability_reuses_one_scan_but_charges_all_occurrences(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
) -> None:
    shared = _OwnedString("capability")
    original = immutable_module._bounded_utf8_byte_length
    scans = 0

    def recording_counter(text: str, **kwargs: Any) -> tuple[int | None, str | None]:
        nonlocal scans
        if str.__eq__(text, shared):
            scans += 1
        return original(text, **kwargs)

    monkeypatch.setattr(immutable_module, "_bounded_utf8_byte_length", recording_counter)
    resolver = ResourceResolver(trusted_roots=[tmp_path], cache_dir=tmp_path / "cache", offline=True)
    compiler = ConfigCompiler(
        ComponentRegistry(),
        resolver,
        backend_capabilities={"one": [shared], "two": [shared]},
    )
    assert compiler._backend_capabilities == {"one": frozenset({"capability"}), "two": frozenset({"capability"})}
    assert scans == 1


def test_backend_capability_budget_counts_reused_occurrences(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
) -> None:
    shared = _OwnedString("capability")
    original = immutable_module._bounded_utf8_byte_length
    scans = 0

    def recording_counter(text: str, **kwargs: Any) -> tuple[int | None, str | None]:
        nonlocal scans
        if str.__eq__(text, shared):
            scans += 1
        return original(text, **kwargs)

    monkeypatch.setattr(immutable_module, "_bounded_utf8_byte_length", recording_counter)
    monkeypatch.setattr(immutable_module, "MAX_PORTABLE_AGGREGATE_TEXT_BYTES", 20)
    resolver = ResourceResolver(trusted_roots=[tmp_path], cache_dir=tmp_path / "cache", offline=True)
    with pytest.raises(ConfigCompileError) as caught:
        ConfigCompiler(
            ComponentRegistry(),
            resolver,
            backend_capabilities={"one": [shared], "two": [shared]},
        )
    assert {item.code for item in caught.value.diagnostics} == {"PORTABLE_TEXT_BUDGET_EXCEEDED"}
    assert scans == 1


def test_backend_id_is_scanned_before_detachment_and_not_rescanned(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    backend = _OwnedString("mujoco")
    original = immutable_module._bounded_utf8_byte_length
    observed: list[type[Any]] = []

    def recording_counter(text: str, **kwargs: Any) -> tuple[int | None, str | None]:
        if str.__eq__(text, backend):
            observed.append(type(text))
        return original(text, **kwargs)

    monkeypatch.setattr(immutable_module, "_bounded_utf8_byte_length", recording_counter)
    canonical, failure = compiler_module._detach_portable_backend_override(backend)
    assert canonical == "mujoco" and type(canonical) is str and failure is None
    assert observed == [_OwnedString]
