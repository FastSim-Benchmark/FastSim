"""Lightweight physical-revision facts shared by planning layers.

This module deliberately has no Runtime, provider, raw-bridge, or backend
imports.  Planning capture is imported by the ordinary application service
surface, so putting these values in the provider module would eagerly import
UniRoboSim even when a run never requests planning.
"""

from __future__ import annotations

import threading
from dataclasses import dataclass
from typing import TYPE_CHECKING

if TYPE_CHECKING:
    from fastsim.api.frames import FrameTransform
    from fastsim.api.geometry import GeometryTransform
    from fastsim.api.scene import (
        ArticulationState,
        AttachmentState,
        EntityState,
        LinkState,
    )


@dataclass(frozen=True, slots=True)
class _PhysicalPatch:
    """Exact mapped K-record authority retained outside legacy public deltas."""

    entity_states: tuple[EntityState, ...] = ()
    link_states: tuple[LinkState, ...] = ()
    articulation_states: tuple[ArticulationState, ...] = ()
    frame_transforms: tuple[FrameTransform, ...] = ()
    geometry_transforms: tuple[GeometryTransform, ...] = ()
    attachments: tuple[AttachmentState, ...] = ()
    removed_attachment_ids: tuple[str, ...] = ()
    affected_geometry_entity_ids: tuple[str, ...] = ()

    @property
    def affects_scene(self) -> bool:
        return bool(
            self.entity_states
            or self.link_states
            or self.articulation_states
            or self.frame_transforms
            or self.attachments
            or self.removed_attachment_ids
        )

    @property
    def affects_collision(self) -> bool:
        return bool(
            self.geometry_transforms
            or self.attachments
            or self.removed_attachment_ids
        )


class _PhysicalRevisionToken:
    """Provider-shared single-flight cell for lazily derived dependency facts."""

    __slots__ = ("artifacts", "building", "condition", "parent", "patch")

    def __init__(
        self,
        parent: _PhysicalRevisionToken | None = None,
        patch: _PhysicalPatch | None = None,
    ) -> None:
        self.condition = threading.Condition()
        self.artifacts: dict[str, object] = {}
        self.building: set[str] = set()
        self.parent = parent
        self.patch = patch


__all__ = ("_PhysicalPatch", "_PhysicalRevisionToken")
