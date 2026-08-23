from __future__ import annotations

import gc
import tracemalloc
import weakref
from collections.abc import Callable, Iterator, Mapping
from pathlib import Path
from typing import Any

import pytest

from fastsim.config import (
    ComponentManifest,
    ComponentRegistry,
    ConfigCompileError,
    dump_config,
    load_config_text,
    write_config_file,
)
from fastsim.plan import encode_path_segment, freeze, join_path
from fastsim.plan.immutable import (
    MAX_PORTABLE_DEPTH,
    MAX_PORTABLE_KEY_BYTES,
    MAX_PORTABLE_STRING_BYTES,
    PortableValueError,
    validate_portable_value,
)


class _NativeError(RuntimeError):
    pass


class _ManifestMapping(ComponentManifest, Mapping[str, Any]):
    callback_calls = 0

    def __getitem__(self, key: str) -> Any:
        type(self).callback_calls += 1
        raise _NativeError("V4_MANIFEST_MAPPING_TOKEN", self, key)

    def __iter__(self) -> Iterator[str]:
        type(self).callback_calls += 1
        raise _NativeError("V4_MANIFEST_MAPPING_TOKEN", self)

    def __len__(self) -> int:
        type(self).callback_calls += 1
        raise _NativeError("V4_MANIFEST_MAPPING_TOKEN", self)

    def items(self) -> Any:
        type(self).callback_calls += 1
        raise _NativeError("V4_MANIFEST_MAPPING_TOKEN", self)


_MANIFEST_FIELDS = (
    "identity",
    "version",
    "kind",
    "capabilities",
    "requires",
    "defaults",
    "semantics",
    "config_schema",
    "variants",
    "source",
    "provider",
    "digest",
)


def _manifest_mapping() -> _ManifestMapping:
    base = ComponentManifest.from_mapping(
        {
            "schema": "fastsim-component/1",
            "id": "object://tests/v4-manifest-mapping",
            "version": "1.2.3",
            "kind": "object",
            "variants": {"*": {}},
        },
        source="<v4-regression>",
        provider="v4-regression",
    )
    values = tuple(ComponentManifest.__dict__[field].__get__(base, ComponentManifest) for field in _MANIFEST_FIELDS)
    return _ManifestMapping(*values)


def test_manifest_nominal_subtype_precedes_cross_mapping_protocol() -> None:
    source = _manifest_mapping()
    _ManifestMapping.callback_calls = 0

    registered = ComponentRegistry().register(source)

    assert type(registered) is ComponentManifest
    assert registered.source == "<v4-regression>"
    assert registered.provider == "v4-regression"
    assert _ManifestMapping.callback_calls == 0


class _HostileFormat(str):
    callback_calls = 0

    def __eq__(self, other: object) -> bool:
        type(self).callback_calls += 1
        raise _NativeError("V4_CONFIG_FORMAT_TOKEN", self, other)

    def __bool__(self) -> bool:
        type(self).callback_calls += 1
        raise _NativeError("V4_CONFIG_FORMAT_TOKEN", self)

    def __str__(self) -> str:
        type(self).callback_calls += 1
        raise _NativeError("V4_CONFIG_FORMAT_TOKEN", self)

    __hash__ = str.__hash__


@pytest.mark.parametrize("operation", ["load", "dump", "write"])
def test_public_explicit_config_format_rejects_subtypes_without_hooks_or_retention(
    operation: str,
    tmp_path: Path,
) -> None:
    target = tmp_path / "must-not-exist.yaml"
    source: _HostileFormat | None = _HostileFormat("yaml")
    reference = weakref.ref(source)
    _HostileFormat.callback_calls = 0
    captured: BaseException | None = None
    try:
        if operation == "load":
            load_config_text("value: 1\n", config_format=source)
        elif operation == "dump":
            dump_config({"value": 1}, config_format=source)
        else:
            assert operation == "write"
            write_config_file(target, {"value": 1}, config_format=source)
    except BaseException as error:
        captured = error
    source = None
    gc.collect()

    assert type(captured) is ConfigCompileError
    assert captured is not None
    diagnostic = captured.diagnostics[0]
    assert diagnostic.code == "UNSUPPORTED_CONFIG_FORMAT"
    assert diagnostic.actual == "non-exact-str"
    assert "V4_CONFIG_FORMAT_TOKEN" not in str(captured)
    assert captured.__cause__ is None
    assert captured.__context__ is None
    assert _HostileFormat.callback_calls == 0
    assert reference() is None
    assert not target.exists()


def test_large_config_format_subtype_is_rejected_without_payload_sized_temporary() -> None:
    source: _HostileFormat | None = _HostileFormat("y" * (8 * 1024 * 1024))
    reference = weakref.ref(source)
    _HostileFormat.callback_calls = 0
    captured: BaseException | None = None

    tracemalloc.start()
    try:
        load_config_text("value: 1\n", config_format=source)
    except BaseException as error:
        captured = error
    _, peak_bytes = tracemalloc.get_traced_memory()
    tracemalloc.stop()
    source = None
    gc.collect()

    assert type(captured) is ConfigCompileError
    assert captured is not None
    assert captured.diagnostics[0].actual == "non-exact-str"
    assert _HostileFormat.callback_calls == 0
    assert peak_bytes < 512 * 1024
    assert reference() is None


@pytest.mark.parametrize("config_format", ["yaml", "json", "toml"])
def test_public_explicit_config_format_accepts_only_exact_allowlisted_strings(
    config_format: str,
    tmp_path: Path,
) -> None:
    payloads = {
        "json": '{"value": 1}\n',
        "toml": "value = 1\n",
        "yaml": "value: 1\n",
    }
    loaded = load_config_text(payloads[config_format], config_format=config_format)
    dumped = dump_config({"value": 1}, config_format=config_format)
    target = write_config_file(tmp_path / f"config.{config_format}", {"value": 1}, config_format=config_format)

    assert loaded.data == {"value": 1}
    assert type(dumped) is str and dumped
    assert target.is_file()


class _UnreadableMapping(Mapping[str, Any]):
    callback_calls = 0

    def __getitem__(self, key: str) -> Any:
        type(self).callback_calls += 1
        raise _NativeError("V4_BACKEND_MAPPING_TOKEN", self, key)

    def __iter__(self) -> Iterator[str]:
        type(self).callback_calls += 1
        raise _NativeError("V4_BACKEND_MAPPING_TOKEN", self)

    def __len__(self) -> int:
        type(self).callback_calls += 1
        raise _NativeError("V4_BACKEND_MAPPING_TOKEN", self)

    def items(self) -> Any:
        type(self).callback_calls += 1
        raise _NativeError("V4_BACKEND_MAPPING_TOKEN", self)


@pytest.mark.parametrize(
    ("backend_override", "expected_code", "expected_actual"),
    [
        ("bad.backend", "INVALID_BACKEND", "invalid-backend-id"),
        ("a" * 65, "INVALID_BACKEND", "invalid-backend-id"),
        ("a" * (MAX_PORTABLE_STRING_BYTES - 1), "INVALID_BACKEND", "invalid-backend-id"),
        ("a" * (MAX_PORTABLE_STRING_BYTES + 1), "PORTABLE_STRING_SIZE_EXCEEDED", "str"),
    ],
    ids=("invalid-character", "semantic-plus-one", "near-scalar-limit", "scalar-plus-one"),
)
def test_backend_override_fails_before_config_or_registry_semantics(
    component_world: Any,
    backend_override: str,
    expected_code: str,
    expected_actual: str,
) -> None:
    source = _UnreadableMapping()
    _UnreadableMapping.callback_calls = 0

    with pytest.raises(ConfigCompileError) as caught:
        component_world.compiler().compile_mapping(source, backend_override=backend_override)

    assert [item.code for item in caught.value.diagnostics] == [expected_code]
    assert caught.value.diagnostics[0].actual == expected_actual
    assert len(str(caught.value).encode("utf-8")) < 4096
    assert backend_override not in str(caught.value)
    assert "V4_BACKEND_MAPPING_TOKEN" not in str(caught.value)
    assert caught.value.__cause__ is None
    assert caught.value.__context__ is None
    assert _UnreadableMapping.callback_calls == 0


def test_near_megabyte_exact_backend_override_has_no_payload_sized_temporary(component_world: Any) -> None:
    backend_override = "a" * (MAX_PORTABLE_STRING_BYTES - 1)
    source = _UnreadableMapping()
    _UnreadableMapping.callback_calls = 0
    captured: BaseException | None = None

    tracemalloc.start()
    try:
        component_world.compiler().compile_mapping(source, backend_override=backend_override)
    except BaseException as error:
        captured = error
    _, peak_bytes = tracemalloc.get_traced_memory()
    tracemalloc.stop()

    assert type(captured) is ConfigCompileError
    assert captured is not None
    assert [item.code for item in captured.diagnostics] == ["INVALID_BACKEND"]
    assert captured.diagnostics[0].actual == "invalid-backend-id"
    assert backend_override not in str(captured)
    assert _UnreadableMapping.callback_calls == 0
    assert peak_bytes < 512 * 1024


class _HostileBackend(str):
    callback_calls = 0

    def __eq__(self, other: object) -> bool:
        type(self).callback_calls += 1
        raise _NativeError("V4_BACKEND_OVERRIDE_TOKEN", self, other)

    def __bool__(self) -> bool:
        type(self).callback_calls += 1
        raise _NativeError("V4_BACKEND_OVERRIDE_TOKEN", self)

    def __str__(self) -> str:
        type(self).callback_calls += 1
        raise _NativeError("V4_BACKEND_OVERRIDE_TOKEN", self)

    __hash__ = str.__hash__


def test_exact_backend_identifier_accepts_the_64_character_semantic_boundary(
    component_world: Any,
    minimal_run: dict[str, Any],
) -> None:
    component_world.register("object://cube", "object")
    backend_override = "a" * 64

    compiled = component_world.compiler().compile_mapping(minimal_run, backend_override=backend_override)

    assert compiled.execution_plan.backend == backend_override


def test_valid_backend_override_subtype_is_exactly_detached_without_retention(
    component_world: Any,
    minimal_run: dict[str, Any],
) -> None:
    component_world.register("object://cube", "object")
    source: _HostileBackend | None = _HostileBackend("mujoco")
    reference = weakref.ref(source)
    _HostileBackend.callback_calls = 0

    compiled = component_world.compiler().compile_mapping(minimal_run, backend_override=source)
    source = None
    gc.collect()

    backend = compiled.execution_plan.backend
    assert type(backend) is str and backend == "mujoco"
    assert type(compiled.explain("backend").origin["value"]) is str
    assert _HostileBackend.callback_calls == 0
    assert reference() is None


def test_near_megabyte_backend_subtype_is_length_rejected_without_copy_or_retention(
    component_world: Any,
) -> None:
    source: _HostileBackend | None = _HostileBackend("a" * (MAX_PORTABLE_STRING_BYTES - 1))
    reference = weakref.ref(source)
    mapping = _UnreadableMapping()
    _HostileBackend.callback_calls = 0
    _UnreadableMapping.callback_calls = 0
    captured: BaseException | None = None

    tracemalloc.start()
    try:
        component_world.compiler().compile_mapping(mapping, backend_override=source)
    except BaseException as error:
        captured = error
    _, peak_bytes = tracemalloc.get_traced_memory()
    tracemalloc.stop()
    source = None
    gc.collect()

    assert type(captured) is ConfigCompileError
    assert captured is not None
    assert [item.code for item in captured.diagnostics] == ["INVALID_BACKEND"]
    assert captured.diagnostics[0].actual == "invalid-backend-id"
    assert _HostileBackend.callback_calls == 0
    assert _UnreadableMapping.callback_calls == 0
    assert peak_bytes < 512 * 1024
    assert reference() is None


@pytest.mark.parametrize("operation", [validate_portable_value, freeze])
def test_lazy_paths_preserve_exact_dotted_path_escaping(operation: Callable[[Any], Any]) -> None:
    outer = "outer.part\\root"
    inner = "inner\\branch.part"
    source = {outer: {inner: [object()]}}
    expected = join_path(join_path(join_path("", outer), inner), 0)

    with pytest.raises(PortableValueError) as caught:
        operation(source)

    assert caught.value.code == "UNSUPPORTED_CONFIG_VALUE"
    assert caught.value.path == expected


def test_lazy_path_failure_render_is_exact_and_bounded_at_portable_depth() -> None:
    key = ".\\" * (MAX_PORTABLE_KEY_BYTES // 2)
    source: Any = object()
    for _ in range(MAX_PORTABLE_DEPTH):
        source = {key: source}

    with pytest.raises(PortableValueError) as caught:
        validate_portable_value(source)

    expected = ".".join([encode_path_segment(key)] * MAX_PORTABLE_DEPTH)
    diagnostic_limit = (MAX_PORTABLE_DEPTH + 1) * (2 * MAX_PORTABLE_KEY_BYTES + 1)
    assert caught.value.path == expected
    assert len(caught.value.path.encode("utf-8")) <= diagnostic_limit


def test_explicit_oversized_diagnostic_path_is_replaced_by_a_bounded_marker() -> None:
    diagnostic_limit = (MAX_PORTABLE_DEPTH + 1) * (2 * MAX_PORTABLE_KEY_BYTES + 1)
    oversized = "x" * (8 * 1024 * 1024)

    tracemalloc.start()
    error = PortableValueError("PROBE", "probe", path=oversized)
    _, peak_bytes = tracemalloc.get_traced_memory()
    tracemalloc.stop()

    assert error.path == "<portable-path-exceeds-diagnostic-budget>"
    assert len(error.path.encode("utf-8")) < 128
    assert len(oversized) > diagnostic_limit
    assert peak_bytes < diagnostic_limit
