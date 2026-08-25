from __future__ import annotations

import ast
import hashlib
import re
import shlex
import tomllib
from pathlib import Path

import pytest
import yaml

from fastsim.cli import _parser
from fastsim.config import load_project

ROOT = Path(__file__).resolve().parents[2]
DEMO = ROOT / "demo"
FUNDAMENTALS = DEMO / "fundamentals"
COMPONENTS = DEMO / "_shared" / "components"


def _case_directories() -> tuple[Path, ...]:
    return tuple(
        path
        for path in sorted(FUNDAMENTALS.iterdir())
        if path.is_dir() and re.fullmatch(r"\d{2}_[a-z0-9_]+", path.name)
    )


def test_demo_library_has_two_unumbered_sections_and_numbered_cases() -> None:
    assert (DEMO / "fundamentals").is_dir()
    assert (DEMO / "official_plugins").is_dir()
    assert not (DEMO / "01_fundamentals").exists()
    assert not (DEMO / "02_official_plugins").exists()

    cases = _case_directories()
    assert len(cases) >= 17
    assert [int(path.name[:2]) for path in cases] == list(range(1, len(cases) + 1))
    for case in cases:
        assert {"README.md", "README.zh-CN.md", "main.py", "run.yaml"} <= {
            path.name for path in case.iterdir()
        }
        assert "## Verification level" in (case / "README.md").read_text(encoding="utf-8")
        assert "## 验证等级" in (case / "README.zh-CN.md").read_text(encoding="utf-8")


def test_demo_python_is_syntax_valid_and_uses_public_boundaries() -> None:
    forbidden_imports = (
        "fastsim.application",
        "fastsim.integrations",
        "fastsim.runtime",
        "unirobosim",
        "isaaclab",
        "isaacsim",
        "mujoco",
        "pybullet",
    )
    violations: dict[str, list[str]] = {}
    for case in _case_directories():
        source_file = case / "main.py"
        source = source_file.read_text(encoding="utf-8")
        assert "/home/" not in source
        tree = ast.parse(source, filename=str(source_file))
        imported: list[str] = []
        for node in ast.walk(tree):
            if isinstance(node, ast.Import):
                imported.extend(alias.name for alias in node.names)
            elif isinstance(node, ast.ImportFrom) and node.module:
                imported.append(node.module)
        illegal = sorted(name for name in imported if name.startswith(forbidden_imports))
        if illegal:
            violations[str(source_file.relative_to(ROOT))] = illegal
    assert violations == {}


def test_every_demo_run_compiles_from_its_project_context() -> None:
    failures: dict[str, list[str]] = {}
    for case in _case_directories():
        run = case / "run.yaml"
        try:
            load_project(run).compiler().compile_file(run)
        except Exception as exc:  # the assertion reports all broken examples together
            failures[str(run.relative_to(ROOT))] = [type(exc).__name__, str(exc)]
    assert failures == {}


def test_demo_registry_manifest_hashes_are_current() -> None:
    index = yaml.safe_load((COMPONENTS / "index.yaml").read_text(encoding="utf-8"))
    failures: dict[str, tuple[str, str]] = {}
    for component in index["components"].values():
        for release in component["releases"].values():
            manifest = COMPONENTS / release["manifest"]
            actual = hashlib.sha256(manifest.read_bytes()).hexdigest()
            expected = release["sha256"]
            if actual != expected:
                failures[manifest.name] = (expected, actual)
    assert failures == {}


def test_all_demo_readme_local_links_resolve() -> None:
    readmes = tuple(sorted(DEMO.rglob("README*.md")))
    assert readmes
    failures: list[str] = []
    for readme in readmes:
        text = readme.read_text(encoding="utf-8")
        for link in re.findall(r"(?<!!)\[[^\]]+\]\(([^)]+)\)", text):
            if link.startswith(("http://", "https://", "#")):
                continue
            target = link.split("#", 1)[0]
            if target and not (readme.parent / target).resolve().exists():
                failures.append(f"{readme.relative_to(ROOT)} -> {link}")
    assert failures == []


def test_documented_demo_cli_commands_match_the_current_parser() -> None:
    parser = _parser()
    commands: list[list[str]] = []
    for readme in sorted(DEMO.rglob("README*.md")):
        text = readme.read_text(encoding="utf-8")
        for fence in re.findall(r"```bash\n(.*?)\n```", text, flags=re.DOTALL):
            for line in fence.splitlines():
                stripped = line.strip()
                if stripped.startswith("fastsim "):
                    commands.append(shlex.split(stripped)[1:])
    assert commands
    for command in commands:
        if command == ["--version"]:
            with pytest.raises(SystemExit) as caught:
                parser.parse_args(command)
            assert caught.value.code == 0
        else:
            parser.parse_args(command)


def test_demo_is_retained_by_source_and_wheel_build_configuration() -> None:
    project = tomllib.loads((ROOT / "pyproject.toml").read_text(encoding="utf-8"))
    build = project["tool"]["hatch"]["build"]
    assert "/demo/fundamentals/*/output/" in build["exclude"]
    assert "/demo/fundamentals/06_camera_rgb_screenshot/overview-1280x720.png" in build["exclude"]
    targets = build["targets"]
    assert "/demo" in targets["sdist"]["include"]
    assert targets["wheel"]["shared-data"]["demo"] == "share/fastsim/demo"
