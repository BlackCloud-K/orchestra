from pathlib import Path

import yaml

from orchestra.project.init import init_project
from orchestra.schemas.config import ProjectConfig


def test_init_empty_directory_and_idempotency(tmp_path: Path) -> None:
    report1 = init_project(tmp_path)
    assert report1.already_initialized is False
    assert report1.warnings == ()

    orchestra_dir = tmp_path / ".orchestra"
    assert orchestra_dir.is_dir()
    for sub in ("knowledge", "missions", "uploads"):
        assert (orchestra_dir / sub).is_dir()

    project_yaml = yaml.safe_load((orchestra_dir / "project.yaml").read_text(encoding="utf-8"))
    cfg = ProjectConfig.model_validate(project_yaml)
    assert cfg.name == tmp_path.name

    gitignore_text = (orchestra_dir / ".gitignore").read_text(encoding="utf-8")
    for entry in ("events.jsonl", "snapshot.json", "runs/", "brains/", "*.lock"):
        assert entry in gitignore_text

    root_ignore = (tmp_path / ".gitignore").read_text(encoding="utf-8").splitlines()
    for entry in (
        "__pycache__/",
        "*.pyc",
        ".pytest_cache/",
        ".mypy_cache/",
        ".ruff_cache/",
        ".venv/",
        "node_modules/",
    ):
        assert entry in root_ignore
    assert (tmp_path / "AGENTS.md").is_file()
    assert (tmp_path / "CLAUDE.md").read_text(encoding="utf-8") == "@AGENTS.md\n"

    before_bytes = {
        p: p.read_bytes()
        for p in (
            orchestra_dir / "project.yaml",
            orchestra_dir / ".gitignore",
            tmp_path / ".gitignore",
            tmp_path / "AGENTS.md",
            tmp_path / "CLAUDE.md",
        )
    }

    report2 = init_project(tmp_path)
    assert report2.already_initialized is True
    assert report2.created == ()
    for path, content in before_bytes.items():
        assert path.read_bytes() == content


def test_init_preserves_existing_agents_and_claude_md(tmp_path: Path) -> None:
    custom_agents = b"# Custom Agents\nKeep exact bytes.\n"
    custom_claude = b"@AGENTS.md\n# Custom note\n"
    custom_root_gitignore = b".venv/\n__pycache__\n*.pyc\n.pytest_cache/\n.mypy_cache/\n"
    custom_root_gitignore += b".ruff_cache/\nnode_modules/\n"
    (tmp_path / "AGENTS.md").write_bytes(custom_agents)
    (tmp_path / "CLAUDE.md").write_bytes(custom_claude)
    (tmp_path / ".gitignore").write_bytes(custom_root_gitignore)

    report = init_project(tmp_path)
    assert report.warnings == ()
    assert (tmp_path / "AGENTS.md").read_bytes() == custom_agents
    assert (tmp_path / "CLAUDE.md").read_bytes() == custom_claude
    assert (tmp_path / ".gitignore").read_bytes() == custom_root_gitignore

    report2 = init_project(tmp_path)
    assert report2.already_initialized is True
    assert report2.created == ()
    assert (tmp_path / "AGENTS.md").read_bytes() == custom_agents
    assert (tmp_path / "CLAUDE.md").read_bytes() == custom_claude


def test_init_warns_when_existing_claude_md_lacks_at_agents(tmp_path: Path) -> None:
    original = b"# Existing CLAUDE.md without include\n"
    (tmp_path / "CLAUDE.md").write_bytes(original)

    report = init_project(tmp_path)
    assert (tmp_path / "CLAUDE.md").read_bytes() == original
    assert len(report.warnings) == 1
    assert "@AGENTS.md" in report.warnings[0]


def test_init_adds_only_the_missing_entries_to_an_existing_gitignore(tmp_path: Path) -> None:
    original = b"build/\n__pycache__\n.venv/"  # no final newline: it must not be glued
    (tmp_path / ".gitignore").write_bytes(original)

    report = init_project(tmp_path)

    text = (tmp_path / ".gitignore").read_bytes()
    assert text.startswith(original + b"\n")  # what was there is unchanged
    assert report.updated == ((tmp_path / ".gitignore").resolve(),)
    lines = text.decode("utf-8").splitlines()
    assert lines.count("__pycache__") == 1 and "__pycache__/" not in lines
    for entry in ("*.pyc", ".pytest_cache/", ".mypy_cache/", ".ruff_cache/", "node_modules/"):
        assert lines.count(entry) == 1
    assert lines.count(".venv/") == 1

    again = init_project(tmp_path)
    assert again.updated == () and (tmp_path / ".gitignore").read_bytes() == text


def test_init_keeps_the_line_endings_of_an_existing_gitignore(tmp_path: Path) -> None:
    (tmp_path / ".gitignore").write_bytes(b"build/\r\n")
    init_project(tmp_path)
    text = (tmp_path / ".gitignore").read_bytes()
    assert text.startswith(b"build/\r\n__pycache__/\r\n*.pyc\r\n")
    assert b"\n" not in text.replace(b"\r\n", b"")
