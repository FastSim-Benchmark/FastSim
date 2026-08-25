from __future__ import annotations

import ast
import hashlib
import os
import re
import shlex
import subprocess
import sys
import tomllib
from pathlib import Path

import pytest
import yaml

from fastsim.cli import _parser
from fastsim.config import load_project
from fastsim.integrations.unirobosim.projection import project_execution_plan

ROOT = Path(__file__).resolve().parents[2]
DEMO = ROOT / "demo"
FUNDAMENTALS = DEMO / "fundamentals"
COMPONENT_CASES = DEMO / "components"
SHARED_COMPONENTS = DEMO / "_shared" / "components"
COMPONENT_CATALOG = COMPONENT_CASES / "catalog"


def _case_directories(section: Path = FUNDAMENTALS) -> tuple[Path, ...]:
    return tuple(
        path for path in sorted(section.iterdir()) if path.is_dir() and re.fullmatch(r"\d{2}_[a-z0-9_]+", path.name)
    )


def test_demo_library_has_three_unumbered_sections_and_numbered_cases() -> None:
    assert (DEMO / "fundamentals").is_dir()
    assert (DEMO / "components").is_dir()
    assert (DEMO / "official_plugins").is_dir()
    assert not (DEMO / "01_fundamentals").exists()
    assert not (DEMO / "02_components").exists()
    assert not (DEMO / "03_official_plugins").exists()

    sections = ((FUNDAMENTALS, 17), (COMPONENT_CASES, 12))
    for section, minimum_count in sections:
        cases = _case_directories(section)
        assert len(cases) >= minimum_count
        assert [int(path.name[:2]) for path in cases] == list(range(1, len(cases) + 1))
        for case in cases:
            assert {"README.md", "README.zh-CN.md", "main.py", "run.yaml"} <= {path.name for path in case.iterdir()}
            english = (case / "README.md").read_text(encoding="utf-8")
            chinese = (case / "README.zh-CN.md").read_text(encoding="utf-8")
            assert "## Verification level" in english
            assert "## 验证等级" in chinese
            if section == COMPONENT_CASES:
                assert "## Audience" in english
                assert "## 面向读者" in chinese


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
    for case in (*_case_directories(FUNDAMENTALS), *_case_directories(COMPONENT_CASES)):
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
    for case in (*_case_directories(FUNDAMENTALS), *_case_directories(COMPONENT_CASES)):
        run = case / "run.yaml"
        try:
            load_project(run).compiler().compile_file(run)
        except Exception as exc:  # the assertion reports all broken examples together
            failures[str(run.relative_to(ROOT))] = [type(exc).__name__, str(exc)]
    assert failures == {}


@pytest.mark.parametrize("catalog", [SHARED_COMPONENTS, COMPONENT_CATALOG])
def test_demo_registry_manifest_hashes_are_current(catalog: Path) -> None:
    index = yaml.safe_load((catalog / "index.yaml").read_text(encoding="utf-8"))
    failures: dict[str, tuple[str, str]] = {}
    for component in index["components"].values():
        for release in component["releases"].values():
            manifest = catalog / release["manifest"]
            actual = hashlib.sha256(manifest.read_bytes()).hexdigest()
            expected = release["sha256"]
            if actual != expected:
                failures[manifest.name] = (expected, actual)
    assert failures == {}


def test_component_catalog_covers_every_non_plugin_component_kind() -> None:
    expected = {
        "articulation",
        "deformable",
        "environment",
        "fluid",
        "light",
        "object",
        "robot",
        "scenario",
        "sensor",
    }
    actual = {
        yaml.safe_load(path.read_text(encoding="utf-8"))["kind"]
        for path in COMPONENT_CATALOG.glob("*.yaml")
        if path.name != "index.yaml"
    }
    assert expected <= actual


def test_component_catalog_declared_resource_hashes_are_current() -> None:
    failures: dict[str, tuple[str, str]] = {}
    for manifest_path in sorted(COMPONENT_CATALOG.glob("*.yaml")):
        if manifest_path.name == "index.yaml":
            continue
        manifest = yaml.safe_load(manifest_path.read_text(encoding="utf-8"))
        for variant in manifest.get("variants", {}).values():
            for resource in variant.get("resources", {}).values():
                expected = resource.get("sha256")
                if expected is None:
                    continue
                asset = (manifest_path.parent / resource["uri"]).resolve()
                actual = hashlib.sha256(asset.read_bytes()).hexdigest()
                if actual != expected:
                    failures[str(asset.relative_to(ROOT))] = (expected, actual)
    assert failures == {}


def test_component_demo_programs_execute_without_a_native_backend() -> None:
    environment = os.environ.copy()
    environment["PYTHONPATH"] = str(ROOT / "src")
    failures: dict[str, str] = {}
    for case in _case_directories(COMPONENT_CASES):
        result = subprocess.run(
            [sys.executable, "main.py"],
            cwd=case,
            env=environment,
            capture_output=True,
            text=True,
            timeout=30,
            check=False,
        )
        if result.returncode != 0:
            failures[str(case.relative_to(ROOT))] = result.stdout + result.stderr
    assert failures == {}


def test_component_fluid_demo_lowers_the_real_catalog_before_native_startup() -> None:
    run = COMPONENT_CASES / "07_deformable_and_fluid_components" / "run.yaml"
    plan = load_project(run).compiler().compile_file(run).execution_plan

    assert plan.entities["deformables.cloth"]["enabled"] is False
    assert plan.entities["fluids.water"]["enabled"] is True
    assert plan.entities["fluids.water"]["capabilities"] == ()

    projection = project_execution_plan(plan)
    assert tuple(item.entity_id for item in projection.entities) == ()
    assert tuple(item.entity_id for item in projection.fluids) == ("fluids.water",)
    assert tuple(item.path.value for item in projection.world_spec.entities) == ("/fluids/water",)
    requirements = {item.capability.value for item in projection.world_spec.requirements}
    assert "state.fluid.particles@1" in requirements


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


def test_documented_component_explain_commands_execute() -> None:
    environment = os.environ.copy()
    environment["PYTHONPATH"] = str(ROOT / "src")
    commands: set[tuple[Path, tuple[str, ...]]] = set()
    for readme in sorted(COMPONENT_CASES.glob("[0-9][0-9]_*/README*.md")):
        for line in readme.read_text(encoding="utf-8").splitlines():
            stripped = line.strip()
            if stripped.startswith("fastsim config explain "):
                commands.add((readme.parent, tuple(shlex.split(stripped)[1:])))

    assert commands
    failures: dict[str, str] = {}
    for case, command in sorted(commands, key=lambda item: (str(item[0]), item[1])):
        result = subprocess.run(
            [sys.executable, "-m", "fastsim.cli", *command],
            cwd=case,
            env=environment,
            capture_output=True,
            text=True,
            timeout=30,
            check=False,
        )
        if result.returncode != 0:
            key = f"{case.relative_to(ROOT)}: fastsim {' '.join(command)}"
            failures[key] = result.stdout + result.stderr
    assert failures == {}


def test_demo_is_retained_by_source_and_wheel_build_configuration() -> None:
    project = tomllib.loads((ROOT / "pyproject.toml").read_text(encoding="utf-8"))
    build = project["tool"]["hatch"]["build"]
    assert "/demo/fundamentals/*/output/" in build["exclude"]
    assert "/demo/fundamentals/06_camera_rgb_screenshot/overview-1280x720.png" in build["exclude"]
    assert "/demo/components/*/output/" in build["exclude"]
    assert "/demo/**/*.lock.yaml" in build["exclude"]
    targets = build["targets"]
    assert "/demo" in targets["sdist"]["include"]
    assert targets["wheel"]["shared-data"]["demo"] == "share/fastsim/demo"
