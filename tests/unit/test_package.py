from __future__ import annotations

from importlib.resources import files

import fastsim


def test_public_version_and_typing_marker() -> None:
    assert fastsim.__version__ == "0.1.0a2"
    assert files("fastsim").joinpath("py.typed").is_file()


def test_public_exports_are_explicit() -> None:
    assert fastsim.__all__ == ("FastSimRun", "__version__", "open", "open_plan")
