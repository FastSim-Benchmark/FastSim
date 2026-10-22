from __future__ import annotations

import tomllib
from importlib.resources import files
from pathlib import Path

import fastsim

ROOT = Path(__file__).resolve().parents[2]


def test_public_version_and_typing_marker() -> None:
    project = tomllib.loads((ROOT / "pyproject.toml").read_text(encoding="utf-8"))
    assert fastsim.__version__ == project["project"]["version"] == "0.1.0a55.post1"
    assert files("fastsim").joinpath("py.typed").is_file()


def test_public_exports_are_explicit() -> None:
    assert fastsim.__all__ == (
        "ApplicationAuthority",
        "FastSimApplication",
        "FastSimRun",
        "FluidAttachment",
        "FluidEmitterRequest",
        "FluidReservoirSpec",
        "FluidTrigger",
        "KinematicsSolveError",
        "KinematicsSolveErrorCode",
        "RunOutputPolicy",
        "__version__",
        "app",
        "application_plan",
        "open",
        "open_plan",
    )


def test_core_dependency_includes_structural_soft_matter_contract() -> None:
    project = tomllib.loads((ROOT / "pyproject.toml").read_text(encoding="utf-8"))
    assert "unirobosim==0.10.12" in project["project"]["dependencies"]
