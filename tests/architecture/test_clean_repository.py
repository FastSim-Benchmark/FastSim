from __future__ import annotations

import ast
import importlib
from pathlib import Path

REPOSITORY_ROOT = Path(__file__).resolve().parents[2]
PACKAGE_ROOT = REPOSITORY_ROOT / "src" / "fastsim"
EXPECTED_LAYERS = {
    "api",
    "application",
    "assets",
    "config",
    "control",
    "diagnostics",
    "integrations",
    "plan",
    "plugins",
    "runtime",
}
FORBIDDEN_BACKEND_MODULES = {"isaaclab", "isaacsim", "mujoco", "pybullet"}
FORBIDDEN_INTERNAL_EDGES = {
    "assets": {"integrations"},
    "config": {"control", "integrations", "runtime"},
    "control": {"config", "integrations", "plugins"},
    "diagnostics": {"config", "control", "integrations", "plugins", "runtime"},
    "integrations": {"api", "application", "assets", "config", "diagnostics", "plugins"},
    "plan": {"api", "assets", "config", "control", "diagnostics", "integrations", "plugins", "runtime"},
    "plugins": {"integrations"},
    "runtime": {"config", "control", "integrations", "plugins"},
}


def _python_files() -> list[Path]:
    return sorted(PACKAGE_ROOT.rglob("*.py"))


def _top_level_imports(path: Path) -> set[str]:
    imports: set[str] = set()
    tree = ast.parse(path.read_text(encoding="utf-8"), filename=str(path))
    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            imports.update(alias.name.split(".", 1)[0] for alias in node.names)
        elif isinstance(node, ast.ImportFrom) and node.module:
            imports.add(node.module.split(".", 1)[0])
    return imports


def _internal_edges(path: Path) -> set[str]:
    edges: set[str] = set()
    tree = ast.parse(path.read_text(encoding="utf-8"), filename=str(path))
    for node in ast.walk(tree):
        if not isinstance(node, ast.ImportFrom):
            continue
        if node.level and path.parent != PACKAGE_ROOT:
            if node.module:
                edges.add(node.module.split(".", 1)[0])
        elif node.module and node.module.startswith("fastsim."):
            edges.add(node.module.split(".", 2)[1])
    return edges


def test_declared_clean_layers_are_present_without_version_namespaces() -> None:
    actual = {path.name for path in PACKAGE_ROOT.iterdir() if path.is_dir() and not path.name.startswith("_")}
    assert actual == EXPECTED_LAYERS
    assert not (PACKAGE_ROOT / "v1").exists()
    assert not (PACKAGE_ROOT / "v2").exists()


def test_core_has_no_backend_sdk_imports() -> None:
    violations = {
        str(path.relative_to(REPOSITORY_ROOT)): sorted(_top_level_imports(path) & FORBIDDEN_BACKEND_MODULES)
        for path in _python_files()
        if _top_level_imports(path) & FORBIDDEN_BACKEND_MODULES
    }
    assert violations == {}


def test_internal_dependency_direction() -> None:
    violations: dict[str, list[str]] = {}
    for layer, forbidden in FORBIDDEN_INTERNAL_EDGES.items():
        for path in sorted((PACKAGE_ROOT / layer).rglob("*.py")):
            illegal = _internal_edges(path) & forbidden
            if illegal:
                violations[str(path.relative_to(REPOSITORY_ROOT))] = sorted(illegal)
    assert violations == {}


def test_source_has_no_legacy_runtime_paths_or_compatibility_modules() -> None:
    violations: list[str] = []
    forbidden_fragments = (
        "/".join(("", "home", "ubuntu", "projects", "fastsim", "")),
        "fastsim.configs.v2",
        "fastsim.runtime.v2",
        "fastsim.legacy_compat",
        "/legacy_compat.py",
    )
    for path in _python_files():
        source = path.read_text(encoding="utf-8")
        if any(fragment in source for fragment in forbidden_fragments):
            violations.append(str(path.relative_to(REPOSITORY_ROOT)))
    assert violations == []


def test_public_package_uses_src_layout_and_no_wildcard_imports() -> None:
    assert not (REPOSITORY_ROOT / "fastsim").exists()
    wildcard_imports: list[str] = []
    for path in _python_files():
        tree = ast.parse(path.read_text(encoding="utf-8"), filename=str(path))
        has_wildcard = any(
            isinstance(node, ast.ImportFrom) and any(alias.name == "*" for alias in node.names)
            for node in ast.walk(tree)
        )
        if has_wildcard:
            wildcard_imports.append(str(path.relative_to(REPOSITORY_ROOT)))
    assert wildcard_imports == []


def test_private_application_authorities_have_no_package_level_exports() -> None:
    application = importlib.import_module("fastsim.application")
    assert application.__all__ == ()
    for name in ("CompositionRoot", "OwnershipLedger", "ServiceBroker"):
        assert not hasattr(application, name)
