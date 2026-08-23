"""Strict YAML loading with path-aware source locations."""

from __future__ import annotations

from collections.abc import Iterator, Mapping
from dataclasses import dataclass
from typing import Any

import yaml
from yaml.nodes import MappingNode, Node, ScalarNode, SequenceNode
from yaml.tokens import AliasToken, AnchorToken

from fastsim.diagnostics import ConfigCompileError, Diagnostic, SourceLocation
from fastsim.plan.documents import TextDocumentError, ensure_bounded_utf8_document
from fastsim.plan.immutable import (
    _MAX_PORTABLE_DIAGNOSTIC_PATH_BYTES,
    MAX_PORTABLE_DEPTH,
    MAX_PORTABLE_INTEGER_BITS,
    MAX_PORTABLE_KEY_BYTES,
    MAX_PORTABLE_NODES,
    PortableValueError,
    _bounded_utf8_byte_length,
    _PathRef,
    _portable_string_byte_length,
    _render_portable_path,
    _safe_type_name,
)
from fastsim.plan.immutable import validate_portable_value as validate_portable_graph

from ._parse_failure import _capture_parse_failure, _ParseFailure, _raise_parse_failure, _unexpected_parse_failure
from .ingress import _detach_config_source

_MAX_YAML_INTEGER_TOKEN_CHARACTERS = MAX_PORTABLE_INTEGER_BITS + 16
_INVALID_LOCATION_PATH = "<invalid-location-path>"
_LOCATION_PATH_NOT_FOUND = "<location-path-not-found>"
_LOCATION_PATH_SEGMENT_TOO_LARGE = "<location-path-segment-too-large>"
_LOCATION_PATH_TOO_LARGE = "<location-path-too-large>"


@dataclass(frozen=True, slots=True)
class ParsedYaml:
    """Strict parsed data and one-based locations by dotted path."""

    data: dict[str, Any]
    locations: Mapping[str, SourceLocation]


@dataclass(slots=True)
class _LocationNode:
    """One compact location-trie node with a lazy canonical path."""

    path: _PathRef | None
    location: SourceLocation
    children: dict[str, _LocationNode]


class _LocationMap(Mapping[str, SourceLocation]):
    """Read-only dotted-path locations without materialized full-path keys."""

    __slots__ = ("_nodes", "_root")

    def __init__(self, root_location: SourceLocation) -> None:
        self._root = _LocationNode(path=None, location=root_location, children={})
        self._nodes = [self._root]

    def _append(self, parent: _LocationNode, segment: str, location: SourceLocation) -> _LocationNode:
        if type(segment) is not str:  # pragma: no cover - PyYAML/index invariant
            raise TypeError("location path segments must be exact strings")
        if parent is self._root and segment == "":
            # Historical join_path("", "") aliases a root empty-string key
            # with the root path. Updating and returning the root also makes
            # every descendant collide with the corresponding ordinary root
            # path exactly as the former dict assignments did.
            self._root.location = location
            return self._root
        existing = dict.get(parent.children, segment)
        if existing is not None:
            existing.location = location
            return existing
        node = _LocationNode(
            path=_PathRef(parent.path, segment),
            location=location,
            children={},
        )
        dict.__setitem__(parent.children, segment, node)
        list.append(self._nodes, node)
        return node

    def __getitem__(self, path: str) -> SourceLocation:
        location, failure = self._lookup_result(path)
        path = ""
        if failure is not None or location is None:
            raise KeyError(failure or _LOCATION_PATH_NOT_FOUND) from None
        return location

    def _lookup_result(self, path: Any) -> tuple[SourceLocation | None, str | None]:
        """Return detached lookup state so a KeyError cannot own its input."""

        if type(path) is not str:
            return None, _INVALID_LOCATION_PATH
        # Every character requires at least one UTF-8 byte. Keep a hostile
        # direct lookup from allocating proportional to a path that no
        # accepted YAML graph can produce.
        path_length = str.__len__(path)
        if path_length > _MAX_PORTABLE_DIAGNOSTIC_PATH_BYTES:
            return None, _LOCATION_PATH_TOO_LARGE
        path_bytes, failure = _bounded_utf8_byte_length(
            path,
            max_bytes=_MAX_PORTABLE_DIAGNOSTIC_PATH_BYTES,
        )
        if failure == "invalid_unicode":
            return None, _INVALID_LOCATION_PATH
        if failure == "too_large":
            return None, _LOCATION_PATH_TOO_LARGE
        if failure is not None or path_bytes is None:
            return None, _INVALID_LOCATION_PATH
        if path_length == 0:
            return self._root.location, None

        # Decode and traverse one segment at a time. A segment is never
        # materialized until its decoded UTF-8 size has been admitted, and at
        # most one portable mapping key is retained. Continue decoding after a
        # missing trie edge so malformed suffixes retain their historical
        # invalid-path precedence over a plain not-found result.
        node: _LocationNode | None = self._root
        segment_characters: list[str] = []
        segment_bytes = 0
        index = 0
        while index < path_length:
            character = str.__getitem__(path, index)
            if character == ".":
                segment = "".join(segment_characters)
                segment_characters.clear()
                if node is not None:
                    node = dict.get(node.children, segment)
                segment = ""
                segment_bytes = 0
                index += 1
                continue
            if character == "\\":
                if index + 1 >= path_length:
                    return None, _INVALID_LOCATION_PATH
                character = str.__getitem__(path, index + 1)
                if character not in {".", "\\"}:
                    return None, _INVALID_LOCATION_PATH
                index += 2
            else:
                index += 1

            codepoint = ord(character)
            if codepoint <= 0x7F:
                character_bytes = 1
            elif codepoint <= 0x7FF:
                character_bytes = 2
            elif codepoint <= 0xFFFF:
                character_bytes = 3
            else:
                character_bytes = 4
            if segment_bytes + character_bytes > MAX_PORTABLE_KEY_BYTES:
                return None, _LOCATION_PATH_SEGMENT_TOO_LARGE
            segment_bytes += character_bytes
            segment_characters.append(character)

        segment = "".join(segment_characters)
        segment_characters.clear()
        if node is not None:
            node = dict.get(node.children, segment)
        segment = ""
        if node is None:
            return None, _LOCATION_PATH_NOT_FOUND
        return node.location, None

    def __iter__(self) -> Iterator[str]:
        for node in list.__iter__(self._nodes):
            yield _render_portable_path(node.path)

    def __len__(self) -> int:
        return list.__len__(self._nodes)

    def __eq__(self, other: object) -> bool:
        if type(other) not in {dict, _LocationMap}:
            # Do not execute arbitrary Mapping length, lookup, or equality
            # hooks merely because an untrusted object requests comparison.
            return False
        if len(self) != len(other):
            return False
        for path in self:
            try:
                other_location = other[path]
            except KeyError:
                return False
            if type(other_location) is not SourceLocation or self[path] != other_location:
                return False
        return True


def load_yaml_strict(text: str, *, source: str) -> ParsedYaml:
    """Parse one YAML document, rejecting aliases, merge keys, and duplicates."""

    canonical_source, source_failure = _detach_config_source(source)
    source = ""
    if source_failure is not None or canonical_source is None:
        text = ""
        raise ConfigCompileError(
            [
                Diagnostic(
                    code="INVALID_CONFIG_SOURCE",
                    message="configuration source must be a non-empty UTF-8 string of at most 2048 bytes",
                    path="<source>",
                    actual=source_failure or "unavailable",
                )
            ]
        ) from None
    document_failure: TextDocumentError | None = None
    try:
        canonical_text = ensure_bounded_utf8_document(text)
    except TextDocumentError as exc:
        document_failure = exc
        canonical_text = ""
    text = ""
    if document_failure is not None:
        raise ConfigCompileError(
            [
                Diagnostic(
                    code=document_failure.code,
                    message=document_failure.message,
                    location=SourceLocation(canonical_source),
                    actual=document_failure.actual,
                )
            ]
        )
    parsed, parse_failure = _parse_bounded_yaml_result(canonical_text, source=canonical_source)
    text = ""
    source = ""
    canonical_text = ""
    canonical_source = ""
    if parse_failure is not None:
        parsed = None
        _raise_parse_failure(parse_failure)
    assert parsed is not None
    return parsed


def _parse_bounded_yaml_result(
    text: str,
    *,
    source: str,
) -> tuple[ParsedYaml | None, _ParseFailure | None]:
    parsed: ParsedYaml | None = None
    failure: _ParseFailure | None = None
    try:
        parsed = _parse_bounded_yaml(text, source=source)
        try:
            validate_portable_graph(parsed.data, allow_tuples=False, allow_dataclasses=False)
        except PortableValueError as exc:
            diagnostic = Diagnostic(
                code=exc.code,
                message=exc.message,
                path=exc.path,
                location=SourceLocation(source),
                actual=exc.actual,
            )
            try:
                exc.__traceback__ = None
                exc.__cause__ = None
                exc.__context__ = None
            except BaseException:  # pragma: no cover - exact exception attributes
                pass
            parsed = None
            raise ConfigCompileError([diagnostic]) from None
    except ConfigCompileError as exc:
        parsed = None
        failure = _capture_parse_failure(exc)
    except Exception:
        parsed = None
        failure = _unexpected_parse_failure(config_format="yaml")
    text = ""
    source = ""
    return parsed, failure


def _parse_bounded_yaml(text: str, *, source: str) -> ParsedYaml:
    """Parse text already admitted by a bounded document reader/validator."""

    try:
        for token in yaml.scan(text):
            if isinstance(token, (AliasToken, AnchorToken)):
                raise ConfigCompileError(
                    [
                        Diagnostic(
                            code="YAML_ALIAS_FORBIDDEN",
                            message="YAML anchors and aliases are not supported; keep the Run file explicit",
                            location=SourceLocation(source, token.start_mark.line + 1, token.start_mark.column + 1),
                        )
                    ]
                )
        loader = yaml.SafeLoader(text)
        try:
            node = loader.get_single_node()
            if node is None:
                raise ConfigCompileError(
                    [
                        Diagnostic(
                            code="EMPTY_CONFIG",
                            message="configuration document is empty",
                            location=SourceLocation(source),
                        )
                    ]
                )
            if not isinstance(node, MappingNode):
                raise ConfigCompileError(
                    [
                        Diagnostic(
                            code="ROOT_MAPPING_REQUIRED",
                            message="configuration document root must be a mapping",
                            location=_location(source, node),
                        )
                    ]
                )
            locations = _LocationMap(_location(source, node))
            _inspect_node(node, path=locations._root, source=source, locations=locations)
            data = loader.construct_object(node, deep=True)
        finally:
            loader.dispose()
    except ConfigCompileError:
        raise
    except yaml.YAMLError as exc:
        mark = getattr(exc, "problem_mark", None)
        location = (
            SourceLocation(source, mark.line + 1, mark.column + 1) if mark is not None else SourceLocation(source)
        )
        raise ConfigCompileError(
            [Diagnostic(code="YAML_SYNTAX_ERROR", message=str(getattr(exc, "problem", exc)), location=location)]
        ) from exc
    except (RecursionError, TypeError, ValueError, OverflowError) as exc:
        raise ConfigCompileError(
            [
                Diagnostic(
                    code="YAML_VALUE_LIMIT_EXCEEDED",
                    message="YAML document exceeds portable depth, size, or scalar limits",
                    location=SourceLocation(source),
                    actual=_safe_type_name(type(exc)),
                )
            ]
        ) from None
    if not isinstance(data, dict):
        raise AssertionError("SafeLoader returned a non-mapping after root validation")
    return ParsedYaml(data=data, locations=locations)


def _inspect_node(node: Node, *, path: _LocationNode, source: str, locations: _LocationMap) -> None:
    stack: list[tuple[Node, _LocationNode, int]] = [(node, path, 0)]
    inspected_nodes = 0
    while stack:
        current, current_path, depth = stack.pop()
        inspected_nodes += 1
        if depth > MAX_PORTABLE_DEPTH:
            raise ConfigCompileError(
                [
                    Diagnostic(
                        code="PORTABLE_VALUE_DEPTH_EXCEEDED",
                        message=f"portable values may contain at most {MAX_PORTABLE_DEPTH} nested levels",
                        path=_render_portable_path(current_path.path),
                        location=_location(source, current),
                    )
                ]
            )
        if inspected_nodes > MAX_PORTABLE_NODES:
            raise ConfigCompileError(
                [
                    Diagnostic(
                        code="PORTABLE_VALUE_NODE_LIMIT_EXCEEDED",
                        message=f"portable values may contain at most {MAX_PORTABLE_NODES} nodes",
                        path=_render_portable_path(current_path.path),
                        location=_location(source, current),
                    )
                ]
            )
        children: list[tuple[Node, _LocationNode, int]] = []
        if isinstance(current, MappingNode):
            if inspected_nodes + len(stack) + len(current.value) > MAX_PORTABLE_NODES:
                raise ConfigCompileError(
                    [
                        Diagnostic(
                            code="PORTABLE_VALUE_NODE_LIMIT_EXCEEDED",
                            message=f"portable values may contain at most {MAX_PORTABLE_NODES} nodes",
                            path=_render_portable_path(current_path.path),
                            location=_location(source, current),
                        )
                    ]
                )
            seen: dict[str, ScalarNode] = {}
            for key_node, value_node in current.value:
                if not isinstance(key_node, ScalarNode) or key_node.tag != "tag:yaml.org,2002:str":
                    raise ConfigCompileError(
                        [
                            Diagnostic(
                                code="STRING_KEY_REQUIRED",
                                message="all configuration mapping keys must be strings",
                                path=_render_portable_path(current_path.path),
                                location=_location(source, key_node),
                            )
                        ]
                    )
                key = key_node.value
                key_failure: tuple[str, str, str | None] | None = None
                try:
                    _portable_string_byte_length(
                        key,
                        path=current_path.path,
                        mapping_key=True,
                        cache=None,
                    )
                except PortableValueError as exc:
                    key_failure = (exc.code, exc.message, exc.actual)
                if key_failure is not None:
                    raise ConfigCompileError(
                        [
                            Diagnostic(
                                code=key_failure[0],
                                message=key_failure[1],
                                path=_render_portable_path(current_path.path),
                                location=_location(source, key_node),
                                actual=key_failure[2],
                            )
                        ]
                    )
                if key == "<<":
                    raise ConfigCompileError(
                        [
                            Diagnostic(
                                code="YAML_MERGE_FORBIDDEN",
                                message="YAML merge keys are not supported",
                                path=_render_portable_path(_PathRef(current_path.path, key)),
                                location=_location(source, key_node),
                            )
                        ]
                    )
                if key in seen:
                    first = seen[key]
                    raise ConfigCompileError(
                        [
                            Diagnostic(
                                code="DUPLICATE_KEY",
                                message=(
                                    "YAML mapping contains a duplicate key; "
                                    f"first defined at line {first.start_mark.line + 1}"
                                ),
                                path=_render_portable_path(current_path.path),
                                location=_location(source, key_node),
                            )
                        ]
                    )
                seen[key] = key_node
                child_path = locations._append(current_path, key, _location(source, value_node))
                children.append((value_node, child_path, depth + 1))
        elif isinstance(current, SequenceNode):
            if inspected_nodes + len(stack) + len(current.value) > MAX_PORTABLE_NODES:
                raise ConfigCompileError(
                    [
                        Diagnostic(
                            code="PORTABLE_VALUE_NODE_LIMIT_EXCEEDED",
                            message=f"portable values may contain at most {MAX_PORTABLE_NODES} nodes",
                            path=_render_portable_path(current_path.path),
                            location=_location(source, current),
                        )
                    ]
                )
            for index, child in enumerate(current.value):
                child_path = locations._append(current_path, str(index), _location(source, child))
                children.append((child, child_path, depth + 1))
        elif (
            isinstance(current, ScalarNode)
            and current.tag == "tag:yaml.org,2002:int"
            and len(current.value.replace("_", "").lstrip("+-")) > _MAX_YAML_INTEGER_TOKEN_CHARACTERS
        ):
            raise ConfigCompileError(
                [
                    Diagnostic(
                        code="PORTABLE_INTEGER_OUT_OF_RANGE",
                        message=f"portable integers may contain at most {MAX_PORTABLE_INTEGER_BITS} bits",
                        path=_render_portable_path(current_path.path),
                        location=_location(source, current),
                        actual="int",
                    )
                ]
            )
        stack.extend(reversed(children))


def _location(source: str, node: Node) -> SourceLocation:
    return SourceLocation(source, node.start_mark.line + 1, node.start_mark.column + 1)


__all__ = ("ParsedYaml", "load_yaml_strict")
