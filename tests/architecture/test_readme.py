from __future__ import annotations

import re
import shlex
from pathlib import Path

import pytest
import yaml

from fastsim.cli import _parser
from fastsim.config import load_project

ROOT = Path(__file__).resolve().parents[2]
READMES = (ROOT / "README.md", ROOT / "README.zh-CN.md")
CHANGELOGS = (ROOT / "CHANGELOG.md", ROOT / "CHANGELOG.zh-CN.md")
QUICKSTART = ROOT / "examples" / "quickstart" / "run.yaml"
DOCUMENTED_CLI = (
    ("doctor", "--json"),
    ("config", "validate", "run.yaml"),
    ("config", "expand", "run.yaml"),
    ("config", "materialize", "run.yaml", "--output", "materialized.yaml"),
    ("config", "explain", "run.yaml", "runtime.physics_hz"),
    ("config", "diff", "before.yaml", "after.yaml"),
    ("config", "lock", "run.yaml", "--output", "run.lock"),
    ("config", "verify-lock", "run.lock"),
    ("config", "convert", "run.yaml", "--to", "json"),
    ("plugins", "list", "run.yaml"),
    ("plugins", "inspect", "run.yaml", "controller"),
    ("plugins", "diagnose", "run.yaml"),
    ("settings", "list", "--effective"),
    ("outputs", "list", "--status", "complete"),
    ("server", "status", "--url", "http://127.0.0.1:8010"),
    ("run", "run.yaml", "--duration", "1"),
)


def _fences(text: str, language: str) -> tuple[str, ...]:
    pattern = rf"```{re.escape(language)}\n(.*?)\n```"
    return tuple(re.findall(pattern, text, flags=re.DOTALL))


@pytest.mark.parametrize("readme", READMES)
def test_readme_local_links_resolve(readme: Path) -> None:
    text = readme.read_text(encoding="utf-8")
    links = re.findall(r"(?<!!)\[[^\]]+\]\(([^)]+)\)", text)
    local = tuple(link for link in links if not link.startswith(("http://", "https://", "#")))
    assert local
    for link in local:
        target = link.split("#", 1)[0]
        assert (readme.parent / target).resolve().exists(), f"broken link in {readme.name}: {link}"


@pytest.mark.parametrize("readme", READMES)
def test_readme_yaml_fences_are_valid_mappings(readme: Path) -> None:
    documents = _fences(readme.read_text(encoding="utf-8"), "yaml")
    assert len(documents) >= 7
    for document in documents:
        parsed = yaml.safe_load(document)
        assert isinstance(parsed, dict)


@pytest.mark.parametrize("readme", READMES)
def test_readme_python_fences_compile(readme: Path) -> None:
    documents = _fences(readme.read_text(encoding="utf-8"), "python")
    assert len(documents) >= 3
    for index, document in enumerate(documents):
        compile(document, f"{readme.name}:python-fence-{index}", "exec")


@pytest.mark.parametrize("readme", READMES)
def test_readme_fastsim_cli_examples_match_current_parser(readme: Path) -> None:
    parser = _parser()
    commands: list[list[str]] = []
    for fence in _fences(readme.read_text(encoding="utf-8"), "bash"):
        for line in fence.splitlines():
            stripped = line.strip()
            if stripped.startswith("fastsim "):
                commands.append(shlex.split(stripped)[1:])
    assert len(commands) >= 15
    assert all(command[:2] != ["config", "compile"] for command in commands)
    for command in commands:
        if command == ["--version"]:
            with pytest.raises(SystemExit) as caught:
                parser.parse_args(command)
            assert caught.value.code == 0
        else:
            parser.parse_args(command)


def test_quickstart_compiles_to_documented_plan() -> None:
    context = load_project(QUICKSTART)
    compiled = context.compiler().compile_file(QUICKSTART)
    plan = compiled.execution_plan
    assert plan.name == "quickstart"
    assert plan.backend == "pybullet"
    assert plan.runtime["physics_hz"] == 60.0
    assert plan.runtime["control_hz"] == 30.0
    assert plan.runtime["seed"] == 7
    assert plan.plugins == {}
    assert set(plan.entities) == {"objects.cube"}
    cube = plan.entities["objects.cube"]
    assert cube["kind"] == "object"
    assert cube["pose"]["xyz_m"] == (0.0, 0.0, 0.5)
    assert cube["resources"][0]["format"] == "model/vnd.urdf+xml"


def test_readmes_name_current_version_and_language_switch() -> None:
    english, chinese = (path.read_text(encoding="utf-8") for path in READMES)
    from fastsim import __version__

    assert __version__ in english and __version__ in chinese
    assert "[简体中文](README.zh-CN.md)" in english
    assert "[English](README.md)" in chinese
    assert "fastsim config compile" in english and "fastsim config compile" in chinese


def test_changelogs_open_with_current_and_previous_releases() -> None:
    for changelog in CHANGELOGS:
        releases = re.findall(r"^## (\S+)$", changelog.read_text(encoding="utf-8"), flags=re.MULTILINE)
        from fastsim import __version__

        assert releases[0] == __version__
        assert releases[1] == "0.1.0a55.post4"


def test_readmes_cover_the_complete_current_cli_tree() -> None:
    parser = _parser()
    texts = tuple(path.read_text(encoding="utf-8") for path in READMES)
    for command in DOCUMENTED_CLI:
        prefix_length = 1 if command[0] in {"doctor", "run"} else 2
        documented_prefix = f"fastsim {' '.join(command[:prefix_length])}"
        assert all(documented_prefix in text for text in texts)
        parser.parse_args(command)
