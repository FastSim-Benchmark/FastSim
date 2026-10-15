"""Explicit expected-motion objects are separate from control authorization."""

from __future__ import annotations

import re
from collections.abc import Mapping


def expected_motion_scope(access: Mapping[str, object]) -> tuple[str, ...]:
    planning = access.get("planning")
    if planning is None:
        return ()
    if not isinstance(planning, Mapping) or set(planning) != {"expected_motion_entities"}:
        raise ValueError("planning access requires only expected_motion_entities")
    entities = planning["expected_motion_entities"]
    if (
        type(entities) is not tuple
        or len(entities) > 4096
        or any(
            type(entity) is not str or re.fullmatch(r"objects\.[A-Za-z][A-Za-z0-9_-]*", entity) is None
            for entity in entities
        )
        or entities != tuple(sorted(set(entities), key=str.encode))
    ):
        raise ValueError("expected motion scope requires canonical unique exact object IDs")
    if entities and "planning.capture" not in access.get("services", ()):
        raise ValueError("expected motion scope requires planning.capture access")
    return entities
