"""scripts/select_tests.py picks the tests related to a change (check.ps1 task/round levels)."""

import importlib.util
import subprocess
import sys
from pathlib import Path
from types import ModuleType

import pytest

SCRIPT = Path(__file__).resolve().parents[2] / "scripts" / "select_tests.py"


def _load() -> ModuleType:
    spec = importlib.util.spec_from_file_location("select_tests", SCRIPT)
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    sys.modules["select_tests"] = module
    spec.loader.exec_module(module)
    return module


sel = _load()

FILES = {
    "src/orchestra/__init__.py": "",
    "src/orchestra/a.py": "X = 1\n",
    "src/orchestra/b.py": "from orchestra.a import X\n",
    "src/orchestra/c.py": "from orchestra import b\n",
    "src/orchestra/pkg/__init__.py": "from .d import Y\n",
    "src/orchestra/pkg/d.py": "from ..a import X\nY = X\n",
    "src/orchestra/defaults/__init__.py": "",
    "src/orchestra/defaults/skills/s/SKILL.md": "# skill\n",
    "src/orchestra/loader.py": "from importlib.resources import files\n"
    'ROOT = files("orchestra.defaults").joinpath("skills")\n',
    "tests/conftest.py": "",
    "tests/support.py": "import orchestra.c\n",
    "tests/fake_cli.py": "print('fake')\n",
    "tests/cli_support.py": "SCRIPT = 'fake_cli.py'\n",
    "tests/unit/test_a.py": "from orchestra.a import X\n",
    "tests/unit/test_b.py": "import orchestra.b\n",
    "tests/unit/test_c.py": "from support import *\n",
    "tests/unit/test_pkg.py": "from orchestra.pkg import Y\n",
    "tests/unit/test_loader.py": "from orchestra import loader\n",
    "tests/unit/test_cli.py": "import cli_support\n",
    "tests/unit/test_script.py": "SCRIPT = 'scripts/tool.py'\n",
    "tests/live/test_live.py": "from orchestra.a import X\n",
}


@pytest.fixture
def repo(tmp_path: Path) -> Path:
    for rel, text in FILES.items():
        path = tmp_path / rel
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(text, encoding="utf-8")
    return tmp_path


def names(picked: list[str] | None) -> set[str]:
    assert picked is not None
    return {Path(p).stem for p in picked}


def test_task_follows_one_import_step_and_round_follows_all(repo: Path) -> None:
    task = sel.select(["src/orchestra/a.py"], "task", repo)
    assert names(task) == {"test_a", "test_b", "test_pkg"}  # pkg/d.py imports a; __init__ is free
    round_ = sel.select(["src/orchestra/a.py"], "round", repo)
    assert names(round_) == {"test_a", "test_b", "test_c", "test_pkg"}  # c imports b imports a


def test_live_tests_are_never_selected(repo: Path) -> None:
    assert "test_live" not in names(sel.select(["src/orchestra/a.py"], "round", repo))


def test_package_reexports_and_relative_imports_are_followed(repo: Path) -> None:
    assert names(sel.select(["src/orchestra/pkg/d.py"], "task", repo)) == {"test_pkg"}


def test_helpers_are_free_and_follow_files_they_run(repo: Path) -> None:
    assert names(sel.select(["src/orchestra/c.py"], "task", repo)) == {"test_c"}
    assert names(sel.select(["tests/fake_cli.py"], "task", repo)) == {"test_cli"}


def test_data_files_belong_to_the_modules_that_load_them(repo: Path) -> None:
    picked = sel.select(["src/orchestra/defaults/skills/s/SKILL.md"], "task", repo)
    assert names(picked) == {"test_loader"}


def test_changed_tests_and_scripts_select_themselves(repo: Path) -> None:
    assert names(sel.select(["tests/unit/test_b.py"], "task", repo)) == {"test_b"}
    assert names(sel.select(["scripts/tool.py"], "task", repo)) == {"test_script"}


def test_shared_configuration_means_everything_and_docs_mean_nothing(repo: Path) -> None:
    for shared in ("pyproject.toml", "uv.lock", "tests/conftest.py"):
        assert sel.select([shared, "docs/x.md"], "task", repo) is None
    assert sel.select(["docs/x.md", "tests\\unit\\gone_test.py"], "round", repo) == []


def test_coverage_folders_are_the_changed_source_folders(repo: Path) -> None:
    files = ["src/orchestra/a.py", "src/orchestra/pkg/d.py", "tests/unit/test_a.py", "x.md"]
    assert sel.changed_packages(files, repo) == ["src/orchestra", "src/orchestra/pkg"]


def test_the_real_tree_selects_existing_tests() -> None:
    picked = sel.select(["src/orchestra/cli/hook.py"], "task")
    assert picked and "tests/unit/test_m3_finish.py" in picked
    root = SCRIPT.parents[1]
    assert all((root / p).is_file() for p in picked)


def test_command_line_prints_one_file_per_line() -> None:
    done = subprocess.run(  # noqa: S603 - this interpreter running the script under test
        [sys.executable, str(SCRIPT), "--level", "task", "docs/plan.md", "pyproject.toml"],
        capture_output=True,
        text=True,
        encoding="utf-8",
        check=True,
    )
    assert done.stdout == "ALL\n"
