from __future__ import annotations

import importlib
from dataclasses import fields

import pytest

import fastsim.api as api
from fastsim.api.frames import FrameKind
from fastsim.api.scene import EntityDescriptor


def test_semantic_annotation_contract_is_absent_from_public_core_api() -> None:
    forbidden_exports = {
        "ANNOTATION_READ_SERVICE_ID",
        "ANNOTATION_READ_SERVICE_KEY",
        "AnnotationDescriptor",
        "AnnotationKind",
        "AnnotationQuery",
        "AnnotationReadError",
        "AnnotationReadErrorCode",
        "AnnotationReadService",
        "AnnotationSnapshot",
    }
    assert forbidden_exports.isdisjoint(api.__all__)
    assert all(not hasattr(api, name) for name in forbidden_exports)
    with pytest.raises(ModuleNotFoundError, match=r"fastsim\.api\.annotations"):
        importlib.import_module("fastsim.api.annotations")


def test_scene_and_frame_contracts_contain_only_physical_reference_relationships() -> None:
    entity_fields = {field.name for field in fields(EntityDescriptor)}
    frame_fields = {field.name for field in fields(api.FrameDescriptor)}
    assert "annotation_ids" not in entity_fields
    assert "semantic_key" not in frame_fields
    assert "name" in frame_fields
    assert "ANNOTATION" not in FrameKind.__members__
    assert FrameKind.REFERENCE.value == "reference"
