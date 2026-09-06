from __future__ import annotations

import ast
import hashlib
import os
import re
import shlex
import shutil
import subprocess
import sys
import tomllib
import zipfile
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
SERVER_CASES = DEMO / "server"
WEB_CLIENT = SERVER_CASES / "web_client"
SHARED_COMPONENTS = DEMO / "_shared" / "components"
COMPONENT_CATALOG = COMPONENT_CASES / "catalog"


def _case_directories(section: Path = FUNDAMENTALS) -> tuple[Path, ...]:
    return tuple(
        path for path in sorted(section.iterdir()) if path.is_dir() and re.fullmatch(r"\d{2}_[a-z0-9_]+", path.name)
    )


def test_demo_library_has_four_unumbered_sections_and_numbered_cases() -> None:
    assert (DEMO / "fundamentals").is_dir()
    assert (DEMO / "components").is_dir()
    assert (DEMO / "server").is_dir()
    assert (DEMO / "official_plugins").is_dir()
    assert not (DEMO / "01_fundamentals").exists()
    assert not (DEMO / "02_components").exists()
    assert not (DEMO / "03_server").exists()
    assert not (DEMO / "04_official_plugins").exists()

    sections = ((FUNDAMENTALS, 17), (COMPONENT_CASES, 12), (SERVER_CASES, 10))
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
    for case in (
        *_case_directories(FUNDAMENTALS),
        *_case_directories(COMPONENT_CASES),
        *_case_directories(SERVER_CASES),
    ):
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
    for case in (
        *_case_directories(FUNDAMENTALS),
        *_case_directories(COMPONENT_CASES),
        *_case_directories(SERVER_CASES),
    ):
        run = case / "run.yaml"
        try:
            load_project(run).compiler().compile_file(run)
        except Exception as exc:  # the assertion reports all broken examples together
            failures[str(run.relative_to(ROOT))] = [type(exc).__name__, str(exc)]
    assert failures == {}


def test_liquid_declarative_variant_compiles_to_core_without_a_plugin() -> None:
    run = FUNDAMENTALS / "17_liquid" / "declarative.yaml"
    plan = load_project(run).compiler().compile_file(run).execution_plan

    assert plan.plugins == {}
    water = plan.scenario.scene["fluids"]["water"]
    assert set(water["reservoirs"]) == {"kettle_water"}
    assert set(water["emitters"]) == {"kettle_spout"}
    assert water["emitters"]["kettle_spout"]["bind"]["entity"] == "objects.kettle"
    assert "reservoirs" not in plan.entities["fluids.water"]
    assert "emitters" not in plan.entities["fluids.water"]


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


def test_server_demo_clients_are_stdlib_only_and_help_never_connects() -> None:
    environment = os.environ.copy()
    allowed_roots = set(sys.stdlib_module_names) | {"_shared"}
    failures: dict[str, object] = {}
    for case in _case_directories(SERVER_CASES):
        source_file = case / "main.py"
        source = source_file.read_text(encoding="utf-8")
        tree = ast.parse(source, filename=str(source_file))
        imported_roots: set[str] = set()
        for node in ast.walk(tree):
            if isinstance(node, ast.Import):
                imported_roots.update(alias.name.partition(".")[0] for alias in node.names)
            elif isinstance(node, ast.ImportFrom) and node.module:
                imported_roots.add(node.module.partition(".")[0])
        external = sorted(imported_roots - allowed_roots)
        if external:
            failures[f"{case.relative_to(ROOT)} imports"] = external
        if "fastsim-server" in source or "subprocess" in imported_roots:
            failures[f"{case.relative_to(ROOT)} process ownership"] = "server demos must connect to an existing process"

        result = subprocess.run(
            [sys.executable, "main.py", "--help"],
            cwd=case,
            env=environment,
            capture_output=True,
            text=True,
            timeout=10,
            check=False,
        )
        if result.returncode != 0:
            failures[f"{case.relative_to(ROOT)} --help"] = result.stdout + result.stderr
    assert failures == {}


def test_server_demo_index_registers_every_case_and_remote_safety_boundary() -> None:
    english = (SERVER_CASES / "README.md").read_text(encoding="utf-8")
    chinese = (SERVER_CASES / "README.zh-CN.md").read_text(encoding="utf-8")
    for case in _case_directories(SERVER_CASES):
        assert f"{case.name}/README.md" in english
        assert f"{case.name}/README.zh-CN.md" in chinese
    for document in (english, chinese):
        assert "fastsim-plugin-server==0.4.0" in document
        assert "1280" in document and "720" in document
        assert "TLS" in document
        assert "token-file" in document
        assert "immutable Run" in document or "不可变 Run" in document
        assert "/api/v1/run/close" in document
        assert "launch-root" in document
        assert "/api/v1/run/launch" in document
    assert "web_client/README.md" in english
    assert "web_client/README.zh-CN.md" in chinese


def test_server_frozen_contract_is_reflected_by_clients_and_docs() -> None:
    case_01 = (SERVER_CASES / "01_discovery_and_capabilities" / "main.py").read_text(encoding="utf-8")
    case_03 = (SERVER_CASES / "03_run_scenario_and_plugins" / "main.py").read_text(encoding="utf-8")
    case_07 = (SERVER_CASES / "07_scene_frames_and_geometry" / "main.py").read_text(encoding="utf-8")
    case_08 = (SERVER_CASES / "08_camera_rgb_and_png" / "main.py").read_text(encoding="utf-8")
    case_09 = (SERVER_CASES / "09_particle_fluid" / "main.py").read_text(encoding="utf-8")

    assert '"application_opened"' in case_01
    assert '"accepting_work"' in case_01
    assert "/api/v1/plugins/{encoded}/status" in case_03
    assert "after_sequence=0&limit=" in case_03
    assert '"Range"' in case_07
    assert '("offset", 0)' in case_07
    assert '("limit", 25)' in case_07
    for binary_case in (case_08, case_09):
        assert "x-fastsim-run-id" in binary_case
        assert "x-fastsim-entity-id" in binary_case


def test_optional_web_client_is_independent_static_and_direct() -> None:
    expected = {"README.md", "README.zh-CN.md", "static", "tests"}
    assert expected <= {path.name for path in WEB_CLIENT.iterdir()}
    assert {"index.html", "styles.css", "app.mjs"} <= {path.name for path in (WEB_CLIENT / "static").iterdir()}

    browser = (WEB_CLIENT / "static" / "app.mjs").read_text(encoding="utf-8")
    html = (WEB_CLIENT / "static" / "index.html").read_text(encoding="utf-8")
    english = (WEB_CLIENT / "README.md").read_text(encoding="utf-8")
    chinese = (WEB_CLIENT / "README.zh-CN.md").read_text(encoding="utf-8")
    runtime_sources = f"{browser}\n{html}\n{(WEB_CLIENT / 'static' / 'styles.css').read_text(encoding='utf-8')}"

    assert not tuple(WEB_CLIENT.rglob("*.py"))
    assert {"application.py", "launcher.py", "main.py", "proxy.py"}.isdisjoint(
        path.name for path in WEB_CLIENT.rglob("*")
    )
    for forbidden in ("/local/", "/sim/", "subprocess", "spawn", "launcher", "proxy", "import fastsim"):
        assert forbidden not in runtime_sources.lower()
    assert "/home/" not in browser
    assert "./styles.css" in html and "./app.mjs" in html
    assert "serviceWorker" not in browser
    assert "innerHTML" not in browser
    assert "normalizeBackendBaseUrl" in browser
    assert 'credentials: "omit"' in browser
    assert 'redirect: "error"' in browser
    assert 'referrerPolicy: "no-referrer"' in browser
    assert "/api/v1/control/targets" in browser
    assert "/api/v1/control/state" in browser
    assert "1280" in browser and "720" in browser
    assert "getDisplayMedia" not in browser
    for document in (english, chinese):
        assert "--browser-origin http://127.0.0.1:8080" in document
        assert "python -m http.server 8080" in document
        assert "--token-file" in document


def test_component_soft_matter_demos_lower_separate_native_worlds() -> None:
    case = COMPONENT_CASES / "07_deformable_and_fluid_components"
    deformable_plan = load_project(case / "run.yaml").compiler().compile_file(case / "run.yaml").execution_plan
    fluid_plan = load_project(case / "fluid.yaml").compiler().compile_file(case / "fluid.yaml").execution_plan

    assert deformable_plan.entities["deformables.cloth"]["enabled"] is True
    assert deformable_plan.entities["fluids.water"]["enabled"] is False
    deformable_projection = project_execution_plan(deformable_plan)
    assert tuple(item.entity_id for item in deformable_projection.deformables) == ("deformables.cloth",)
    assert tuple(item.path.value for item in deformable_projection.world_spec.entities) == ("/deformables/cloth",)
    deformable_requirements = {item.capability.value for item in deformable_projection.world_spec.requirements}
    assert "state.deformable.surface@1" in deformable_requirements

    assert fluid_plan.entities["deformables.cloth"]["enabled"] is False
    assert fluid_plan.entities["fluids.water"]["enabled"] is True
    assert fluid_plan.entities["fluids.water"]["capabilities"] == ()
    fluid_projection = project_execution_plan(fluid_plan)
    assert tuple(item.entity_id for item in fluid_projection.fluids) == ("fluids.water",)
    assert tuple(item.path.value for item in fluid_projection.world_spec.entities) == ("/fluids/water",)
    fluid_requirements = {item.capability.value for item in fluid_projection.world_spec.requirements}
    assert "state.fluid.particles@1" in fluid_requirements


def test_web_client_camera_demo_lowers_the_real_catalog_before_native_startup() -> None:
    run = WEB_CLIENT / "run.yaml"
    plan = load_project(run).compiler().compile_file(run).execution_plan

    projection = project_execution_plan(plan)
    camera = projection.camera("sensors.overview")
    side = projection.camera("sensors.side")

    assert camera.width_px == 1280
    assert camera.height_px == 720
    assert camera.modalities == ("rgb",)
    assert side.width_px == 1280
    assert side.height_px == 720
    assert side.modalities == ("rgb",)
    assert side.pose != camera.pose
    assert tuple(item.entity_id for item in projection.cameras) == ("sensors.overview", "sensors.side")
    requirements = {item.capability.value for item in projection.world_spec.requirements}
    assert {"sensor.camera@1", "sensor.camera.rgb@1"} <= requirements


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
    assert "/demo/**/output/**" in build["exclude"]
    assert "/share/fastsim/demo/**/output/**" in build["exclude"]
    assert "/demo/fundamentals/06_camera_rgb_screenshot/overview-1280x720.png" in build["exclude"]
    assert "/demo/**/*.lock.yaml" in build["exclude"]
    assert "/share/fastsim/demo/**/*.lock.yaml" in build["exclude"]
    assert "/demo/**/__pycache__/**" in build["exclude"]
    assert "/share/fastsim/demo/**/__pycache__/**" in build["exclude"]
    targets = build["targets"]
    assert "/demo" in targets["sdist"]["include"]
    assert targets["wheel"]["shared-data"]["demo"] == "share/fastsim/demo"
    assert targets["wheel"]["shared-data"]["examples/quickstart/assets/cube.urdf"] == (
        "share/fastsim/examples/quickstart/assets/cube.urdf"
    )


@pytest.fixture(scope="module")
def built_demo_wheel(tmp_path_factory: pytest.TempPathFactory) -> Path:
    tmp_path = tmp_path_factory.mktemp("demo-wheel")
    project_root = tmp_path / "project"
    project_root.mkdir()
    for name in ("pyproject.toml", "README.md", "README.zh-CN.md"):
        shutil.copy2(ROOT / name, project_root / name)
    for name in ("src", "demo"):
        shutil.copytree(ROOT / name, project_root / name)
    cube = Path("examples/quickstart/assets/cube.urdf")
    (project_root / cube).parent.mkdir(parents=True)
    shutil.copy2(ROOT / cube, project_root / cube)

    sentinels = (
        project_root / "demo/fundamentals/01_config_validation_and_compilation/output/wheel-gate.txt",
        project_root / "demo/components/01_loading_pipeline/output/wheel-gate.txt",
        project_root / "demo/server/web_client/output/wheel-gate.txt",
        project_root / "demo/server/web_client/__pycache__/wheel_gate.pyc",
        project_root / "demo/components/01_loading_pipeline/wheel-gate.lock.yaml",
    )
    for sentinel in sentinels:
        sentinel.parent.mkdir(parents=True, exist_ok=True)
        sentinel.write_text("must not be packaged\n", encoding="utf-8")

    wheel_dir = tmp_path / "wheel"
    result = subprocess.run(
        [sys.executable, "-m", "build", "--wheel", "--no-isolation", "--outdir", str(wheel_dir)],
        cwd=project_root,
        capture_output=True,
        text=True,
        timeout=120,
        check=False,
    )
    assert result.returncode == 0, result.stdout + result.stderr
    wheels = tuple(wheel_dir.glob("*.whl"))
    assert len(wheels) == 1
    return wheels[0]


def test_built_wheel_excludes_generated_demo_artifacts(built_demo_wheel: Path) -> None:
    with zipfile.ZipFile(built_demo_wheel) as archive:
        members = archive.namelist()
        cube_members = [name for name in members if "/share/fastsim/examples/" in name]
        assert len(cube_members) == 1
        assert cube_members[0].endswith("/share/fastsim/examples/quickstart/assets/cube.urdf")
        assert archive.read(cube_members[0]) == (ROOT / "examples/quickstart/assets/cube.urdf").read_bytes()

    assert any(name.endswith("/share/fastsim/demo/server/web_client/static/app.mjs") for name in members)
    forbidden = [
        name
        for name in members
        if "output" in name.split("/")
        or "__pycache__" in name.split("/")
        or name.endswith((".pyc", ".pyo", ".lock.yaml"))
    ]
    assert forbidden == []


def _run_relocated_wheel_check(wheel: Path, tmp_path: Path, script: str) -> None:
    unpacked = tmp_path / "relocated-wheel"
    assert not unpacked.resolve().is_relative_to(ROOT.resolve())
    with zipfile.ZipFile(wheel) as archive:
        archive.extractall(unpacked)
    environment = os.environ.copy()
    environment.pop("PYTHONPATH", None)
    environment.pop("PYTHONHOME", None)
    bootstrap = """
import sys
from pathlib import Path
unpacked = Path(sys.argv[1]).resolve()
sys.path.insert(0, str(unpacked))
import fastsim
assert Path(fastsim.__file__).resolve().is_relative_to(unpacked), fastsim.__file__
from fastsim.config import load_project
demo = next(unpacked.glob('*.data/data/share/fastsim/demo'))
cube = demo.parent / 'examples/quickstart/assets/cube.urdf'
run = demo / 'fundamentals/01_config_validation_and_compilation/run.yaml'
"""
    result = subprocess.run(
        [sys.executable, "-I", "-c", bootstrap + script, str(unpacked)],
        cwd=tmp_path,
        env=environment,
        capture_output=True,
        text=True,
        timeout=60,
        check=False,
    )
    assert result.returncode == 0, result.stdout + result.stderr


def test_built_wheel_demo_runs_compile_outside_checkout(built_demo_wheel: Path, tmp_path: Path) -> None:
    _run_relocated_wheel_check(built_demo_wheel, tmp_path, """
failures = {}
counts = {}
for group, expected in [('fundamentals', 17), ('components', 12), ('server', 10)]:
    cases = sorted((demo / group).glob('[0-9][0-9]_*/run.yaml'))
    counts[group] = len(cases)
    assert len(cases) == expected, counts
    for run_file in cases:
        try:
            load_project(run_file).compiler().compile_file(run_file)
        except Exception as error:
            failures[str(run_file.relative_to(demo))] = str(error)
assert not failures, failures
""")


@pytest.mark.parametrize("backend", ["pybullet", "mujoco", "isaaclab"])
def test_built_wheel_cube_variant_uses_only_packaged_resources(
    built_demo_wheel: Path, tmp_path: Path, backend: str,
) -> None:
    _run_relocated_wheel_check(built_demo_wheel, tmp_path, f"""
plan = load_project(run).compiler().compile_file(run, backend_override={backend!r}).execution_plan
component = next(item for item in plan.components if item.identity == 'object://fastsim/demo-cube')
assert component.variant == {backend!r}
assert component.resources
for resource in component.resources:
    path = Path(resource.local_path).resolve()
    assert path.is_file() and path.is_relative_to(unpacked), path
    assert path == (cube if {backend!r} != 'isaaclab' else demo / '_shared/assets/red_cube.usda')
""")


@pytest.mark.parametrize("damage", ["missing_asset", "manifest_digest"])
def test_relocated_wheel_still_rejects_missing_resources_and_wrong_hashes(
    built_demo_wheel: Path, tmp_path: Path, damage: str,
) -> None:
    _run_relocated_wheel_check(built_demo_wheel, tmp_path, f"""
assert cube.is_file()
if {damage!r} == 'missing_asset':
    cube.rename(cube.with_suffix('.missing'))
    expected = 'RESOURCE_NOT_FOUND'
else:
    manifest = demo / '_shared/components/cube.yaml'
    manifest.write_bytes(manifest.read_bytes() + b'\\n# changed after pinning\\n')
    expected = 'RESOURCE_DIGEST_MISMATCH'
try:
    load_project(run).compiler().compile_file(run)
except Exception as error:
    assert expected in str(error), repr(error)
else:
    raise AssertionError('damaged wheel data was incorrectly accepted')
""")
