from __future__ import annotations

import gc
import json
import tracemalloc
import weakref
from typing import Any, ClassVar

import pytest

import fastsim.config.yaml_loader as yaml_loader_module
import fastsim.plan.immutable as immutable_module
from fastsim.config import load_config_text
from fastsim.plan import join_path

_PEAK_LIMIT = 524_288
_SEGMENT_TOO_LARGE = "<location-path-segment-too-large>"


class _OwnedString(str):
    pass


class _TrapString(str):
    calls: ClassVar[list[str]] = []

    def __len__(self) -> int:
        type(self).calls.append("len")
        raise AssertionError("str subtype hook must not run")

    def __getitem__(self, key: object) -> str:
        type(self).calls.append("getitem")
        raise AssertionError("str subtype hook must not run")

    def encode(self, *args: object, **kwargs: object) -> bytes:
        type(self).calls.append("encode")
        raise AssertionError("str subtype hook must not run")


def _locations(document: str = "root: 1\n") -> Any:
    return load_config_text(document, config_format="yaml", source="location-v7.yaml").locations


def _lookup_error_arguments(locations: Any, path: str) -> tuple[Any, ...]:
    with pytest.raises(KeyError) as caught:
        locations[path]
    return caught.value.args


def _lookup_peak(locations: Any, path: str) -> tuple[int, tuple[Any, ...]]:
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


def test_location_lookup_accepts_exact_1024_byte_escaped_segment() -> None:
    key = "%" * 1022 + ".\\"
    assert len(key.encode("utf-8")) == immutable_module.MAX_PORTABLE_KEY_BYTES
    path = join_path("", key)
    assert path.endswith(r"\.\\")
    assert len(path.encode("utf-8")) == immutable_module.MAX_PORTABLE_KEY_BYTES + 2
    document = f"? '{key}'\n: 1\n"
    location = _locations(document)[path]
    assert location.line == 2


@pytest.mark.parametrize(
    "path",
    [
        "%" * 1023 + r"\.\\",
        "😀" * 257,
    ],
    ids=("escaped-ascii", "multibyte"),
)
def test_location_lookup_rejects_decoded_1025_plus_byte_segment(path: str) -> None:
    assert len(path.encode("utf-8")) <= immutable_module._MAX_PORTABLE_DIAGNOSTIC_PATH_BYTES
    assert _lookup_error_arguments(_locations(), path) == (_SEGMENT_TOO_LARGE,)


@pytest.mark.parametrize(
    "path",
    [r"missing.invalid\q", "missing.trailing\\"],
    ids=("unknown-escape", "unterminated-escape"),
)
def test_location_lookup_validates_escape_suffix_after_missing_prefix(path: str) -> None:
    assert _lookup_error_arguments(_locations(), path) == ("<invalid-location-path>",)


@pytest.mark.parametrize("path", ["root\0suffix", "root\ud800suffix"], ids=("nul", "surrogate"))
def test_location_lookup_preserves_strict_unicode_admission(path: str) -> None:
    assert _lookup_error_arguments(_locations(), path) == ("<invalid-location-path>",)


def test_location_lookup_resolves_128_exact_multibyte_segments() -> None:
    key = "😀" * 256
    assert len(key.encode("utf-8")) == immutable_module.MAX_PORTABLE_KEY_BYTES
    value: Any = 1
    path = ""
    for _ in range(128):
        value = {key: value}
        path = join_path(path, key)
    assert len(path.encode("utf-8")) < immutable_module._MAX_PORTABLE_DIAGNOSTIC_PATH_BYTES
    document = json.dumps(value, ensure_ascii=False, separators=(",", ":"))
    parsed = load_config_text(document, config_format="yaml", source="segmented-control.yaml")
    assert parsed.locations[path] is not None


def test_overlong_single_multibyte_segment_rejects_under_allocation_gate() -> None:
    path = "😀" * 66_080
    assert len(path.encode("utf-8")) == 264_320
    assert len(path.encode("utf-8")) < immutable_module._MAX_PORTABLE_DIAGNOSTIC_PATH_BYTES
    peak, arguments = _lookup_peak(_locations(), path)
    assert arguments == (_SEGMENT_TOO_LARGE,)
    assert peak < _PEAK_LIMIT


def test_string_subtype_is_rejected_without_hooks_or_retained_sidecar() -> None:
    _TrapString.calls = []
    path: _TrapString | None = _TrapString("root")
    path.sidecar = object()
    reference = weakref.ref(path)
    captured: KeyError | None = None
    try:
        _locations()[path]
    except KeyError as caught:
        captured = caught
    path = None
    gc.collect()
    assert captured is not None
    assert captured.args == ("<invalid-location-path>",)
    assert _TrapString.calls == []
    assert reference() is None


def test_location_map_no_longer_materializes_split_path_tuple() -> None:
    assert not hasattr(yaml_loader_module, "split_path")
    assert _locations()["root"].line == 1
