from __future__ import annotations

import gc
import tracemalloc
import weakref
from collections.abc import Iterator, Mapping
from typing import Any

import pytest

from fastsim.config import ComponentReference, ComponentVersion
from fastsim.config.yaml_loader import load_yaml_strict
from fastsim.diagnostics import ConfigCompileError, SourceLocation
from fastsim.plan import DottedPathEscapeError, encode_path_segment, join_path, split_path


@pytest.mark.parametrize(
    ("value", "identity", "constraint"),
    [
        ("robot://franka", "robot://franka", None),
        ("robot://vendor/franka@1", "robot://vendor/franka", "1"),
        ("robot://vendor/franka@1.2", "robot://vendor/franka", "1.2"),
        ("robot://vendor/franka@1.2.3", "robot://vendor/franka", "1.2.3"),
    ],
)
def test_component_reference(value: str, identity: str, constraint: str | None) -> None:
    parsed = ComponentReference.parse(value)
    assert parsed.identity == identity
    assert parsed.constraint == constraint


@pytest.mark.parametrize("value", ["franka", "Robot://franka", "robot://", "robot://franka@latest", "robot://a//b"])
def test_invalid_component_reference(value: str) -> None:
    with pytest.raises(ValueError):
        ComponentReference.parse(value)


def test_version_prefix_constraint() -> None:
    assert ComponentReference.parse("robot://franka@1").accepts(ComponentVersion.parse("1.9.4"))
    assert not ComponentReference.parse("robot://franka@1.2").accepts(ComponentVersion.parse("1.3.0"))


@pytest.mark.parametrize(
    ("text", "code", "line"),
    [
        ("schema: fastsim/2\nschema: fastsim/2\n", "DUPLICATE_KEY", 2),
        ("base: &base\n  x: 1\ncopy: *base\n", "YAML_ALIAS_FORBIDDEN", 1),
        ("[one, two]\n", "ROOT_MAPPING_REQUIRED", 1),
        ("schema: [\n", "YAML_SYNTAX_ERROR", 2),
    ],
)
def test_strict_yaml_rejects_ambiguous_input(text: str, code: str, line: int) -> None:
    with pytest.raises(ConfigCompileError) as caught:
        load_yaml_strict(text, source="run.yaml")
    diagnostic = caught.value.diagnostics[0]
    assert diagnostic.code == code
    assert diagnostic.location is not None
    assert diagnostic.location.line == line


def test_strict_yaml_tracks_nested_locations() -> None:
    parsed = load_yaml_strict("scene:\n  objects:\n    cube:\n      scale: 2\n", source="run.yaml")
    assert parsed.locations["scene.objects.cube.scale"].line == 4


def test_canonical_paths_and_yaml_locations_preserve_opaque_keys() -> None:
    assert encode_path_segment(r"a.b\c") == r"a\.b\\c"
    assert join_path("scenario.behavior", "a.b") == r"scenario.behavior.a\.b"
    assert split_path(r"scenario.behavior.a\.b") == ("scenario", "behavior", "a.b")
    assert split_path(r"scenario.behavior.x\\y") == ("scenario", "behavior", r"x\y")
    assert split_path("scenario.behavior.") == ("scenario", "behavior", "")

    parsed = load_yaml_strict(
        "scenario:\n  behavior:\n    'a.b': 1\n    a:\n      b: 2\n    'x\\y': 3\n    '': 4\n",
        source="run.yaml",
    )
    assert parsed.locations[r"scenario.behavior.a\.b"].line == 3
    assert parsed.locations["scenario.behavior.a.b"].line == 5
    assert parsed.locations[r"scenario.behavior.x\\y"].line == 6
    assert parsed.locations["scenario.behavior."].line == 7


def test_lazy_yaml_locations_preserve_mapping_lookup_iteration_and_equality() -> None:
    parsed = load_yaml_strict(
        "root:\n  'a.b': [1, 2]\nsibling: true\n",
        source="run.yaml",
    )
    locations = parsed.locations
    keys = (
        "",
        "root",
        "sibling",
        r"root.a\.b",
        r"root.a\.b.0",
        r"root.a\.b.1",
    )
    expected = {key: locations[key] for key in keys}

    assert isinstance(locations, Mapping)
    assert tuple(locations) == keys
    assert len(locations) == len(keys)
    assert locations.get(r"root.a\.b.1") == SourceLocation("run.yaml", 2, 14)
    assert locations.get("missing") is None
    assert locations == expected
    assert expected == locations
    with pytest.raises(KeyError):
        locations[r"bad\q"]


def test_lazy_yaml_locations_preserve_root_empty_key_collision() -> None:
    parsed = load_yaml_strict("'': 1\n", source="run.yaml")

    assert tuple(parsed.locations) == ("",)
    assert len(parsed.locations) == 1
    assert parsed.locations[""] == SourceLocation("run.yaml", 1, 5)


def test_lazy_yaml_locations_preserve_root_empty_subtree_aliases() -> None:
    parsed = load_yaml_strict("'':\n  x: nested\n", source="run.yaml")

    assert tuple(parsed.locations) == ("", "x")
    assert len(parsed.locations) == 2
    assert parsed.locations[""].line == 2
    assert parsed.locations["x"].line == 2


def test_lazy_yaml_locations_preserve_root_empty_subtree_collisions() -> None:
    parsed = load_yaml_strict("'':\n  x: nested\nx: root\n", source="run.yaml")

    assert tuple(parsed.locations) == ("", "x")
    assert len(parsed.locations) == 2
    # The depth-first assignment from the aliased empty-key subtree historically
    # overwrote the ordinary root path stored during the initial root scan.
    assert parsed.locations["x"].line == 2


def test_lazy_yaml_location_lookup_rejects_huge_paths_without_proportional_temporary() -> None:
    locations = load_yaml_strict("x: 1\n", source="run.yaml").locations
    oversized = "x" * (8 * 1024 * 1024)

    tracemalloc.start()
    with pytest.raises(KeyError) as caught:
        locations[oversized]
    _, peak_bytes = tracemalloc.get_traced_memory()
    tracemalloc.stop()

    assert oversized not in str(caught.value)
    assert peak_bytes < 512 * 1024


class _LocationLookupSidecar:
    callback_calls = 0

    def __hash__(self) -> int:
        type(self).callback_calls += 1
        raise RuntimeError("LOCATION_LOOKUP_TOKEN", self)

    def __str__(self) -> str:
        type(self).callback_calls += 1
        raise RuntimeError("LOCATION_LOOKUP_TOKEN", self)


def test_lazy_yaml_location_lookup_key_error_does_not_retain_non_string_input() -> None:
    locations = load_yaml_strict("x: 1\n", source="run.yaml").locations
    source: _LocationLookupSidecar | None = _LocationLookupSidecar()
    reference = weakref.ref(source)
    _LocationLookupSidecar.callback_calls = 0
    captured: BaseException | None = None

    try:
        locations[source]  # type: ignore[index]
    except BaseException as error:
        captured = error
    source = None
    gc.collect()

    assert type(captured) is KeyError
    assert captured is not None
    assert "LOCATION_LOOKUP_TOKEN" not in str(captured)
    assert captured.__cause__ is None
    assert captured.__context__ is None
    assert _LocationLookupSidecar.callback_calls == 0
    assert reference() is None


class _HostileLocationMapping(Mapping[str, SourceLocation]):
    callback_calls = 0

    def __getitem__(self, key: str) -> SourceLocation:
        type(self).callback_calls += 1
        raise RuntimeError("LOCATION_MAPPING_TOKEN", self, key)

    def __iter__(self) -> Iterator[str]:
        type(self).callback_calls += 1
        raise RuntimeError("LOCATION_MAPPING_TOKEN", self)

    def __len__(self) -> int:
        type(self).callback_calls += 1
        raise RuntimeError("LOCATION_MAPPING_TOKEN", self)

    def __eq__(self, other: Any) -> bool:
        type(self).callback_calls += 1
        raise RuntimeError("LOCATION_MAPPING_TOKEN", self, other)


def test_lazy_yaml_location_equality_does_not_execute_foreign_mapping_hooks() -> None:
    locations = load_yaml_strict("x: 1\n", source="run.yaml").locations
    other = _HostileLocationMapping()
    _HostileLocationMapping.callback_calls = 0

    assert (locations == other) is False
    assert _HostileLocationMapping.callback_calls == 0


@pytest.mark.parametrize("path", [r"scenario.behavior.bad\q", "scenario.behavior.trailing\\"])
def test_split_path_rejects_noncanonical_escapes(path: str) -> None:
    with pytest.raises(DottedPathEscapeError) as caught:
        split_path(path)
    assert caught.value.code == "INVALID_DOTTED_PATH_ESCAPE"
