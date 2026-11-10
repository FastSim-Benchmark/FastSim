"""Portable selectors for default-off simulator contact evidence."""

import re
from dataclasses import dataclass

_ENTITY = re.compile(r"^(?:objects|robots|articulations)\.[A-Za-z][A-Za-z0-9_-]{0,127}$")


@dataclass(frozen=True, slots=True)
class SimulationContactDiagnosticsRequest:
    subject_entity_id: str
    partners: tuple[tuple[str, str | None], ...]
    capacity_substeps: int = 4096
    max_contact_points: int = 1024
    subject_link_name: str | None = None
    static_geometry_ids: tuple[str, ...] = ()

    def __post_init__(self) -> None:
        if type(self.subject_entity_id) is not str or not _ENTITY.fullmatch(self.subject_entity_id):
            raise ValueError("subject_entity_id must be a canonical entity ID")
        if type(self.partners) is not tuple or not 0 <= len(self.partners) <= 8:
            raise ValueError("partners must be an exact tuple with one to eight entries")
        for pair in self.partners:
            if type(pair) is not tuple or len(pair) != 2:
                raise ValueError("partner must be an (entity_id, authored_link_name) tuple")
            entity, link = pair
            if type(entity) is not str or not _ENTITY.fullmatch(entity):
                raise ValueError("partner entity ID is invalid")
            if link is not None and (type(link) is not str or not link or len(link) > 1024 or "\x00" in link):
                raise ValueError("partner link name is invalid")
        if type(self.static_geometry_ids) is not tuple or any(
            type(g) is not str or not re.fullmatch(r"geometry\.[a-zA-Z0-9_-]{1,128}", g)
            for g in self.static_geometry_ids
        ):
            raise ValueError("static_geometry_ids must be canonical geometry IDs")
        if not 1 <= len(self.partners) + len(self.static_geometry_ids) <= 8:
            raise ValueError("select one to eight total partners")
        if len(set(self.static_geometry_ids)) != len(self.static_geometry_ids):
            raise ValueError("duplicate static geometry")
        if self.subject_link_name is not None and (
            type(self.subject_link_name) is not str or not self.subject_link_name
            or len(self.subject_link_name) > 1024 or "\x00" in self.subject_link_name
        ):
            raise ValueError("invalid subject link name")
        if (len(set(self.partners)) != len(self.partners)
                or (self.subject_entity_id, self.subject_link_name) in self.partners):
            raise ValueError("contact selections must be distinct")
        for name, low, high in (("capacity_substeps", 1, 16384), ("max_contact_points", 16, 4096)):
            value = getattr(self, name)
            if type(value) is not int or not low <= value <= high:
                raise ValueError(f"{name} must be an integer in [{low}, {high}]")
