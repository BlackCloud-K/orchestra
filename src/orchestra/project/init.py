"""Initialize ``.orchestra/`` and project rule templates (PRJ-01, architecture.md 4.1)."""

import json
from importlib.resources import files
from pathlib import Path

from orchestra.schemas.common import FrozenModel
from orchestra.schemas.config import ProjectConfig

_ORCHESTRA_GITIGNORE = "\n".join(
    [
        "events.jsonl",
        "snapshot.json",
        "runs/",
        "brains/",
        "*.lock",
        "",
    ]
)

_PROJECT_GITIGNORE = (
    "__pycache__/",
    "*.pyc",
    ".pytest_cache/",
    ".mypy_cache/",
    ".ruff_cache/",
    ".venv/",
    "node_modules/",
)
"""Entries every project's ``.gitignore`` should have: what tools generate on their own. The
kernel also ignores the caches among them in task checkouts, whatever the project does."""

_SUBDIRS = ("knowledge", "missions", "uploads")


class InitReport(FrozenModel):
    """Outcome of :func:`init_project`."""

    root: Path
    already_initialized: bool
    created: tuple[Path, ...]
    updated: tuple[Path, ...] = ()
    """Existing files that got entries added; what was in them is unchanged."""
    skipped: tuple[Path, ...]
    warnings: tuple[str, ...]


def init_project(root: Path) -> InitReport:
    """Create ``.orchestra/`` structure and rule templates under ``root``.

    Existing files (including ``AGENTS.md``, ``CLAUDE.md``, ``project.yaml``, and
    ``.orchestra/.gitignore``) are never modified. The root ``.gitignore`` is written when
    missing, and when present only gets the entries of :data:`_PROJECT_GITIGNORE` it lacks,
    added at the end (T-066).
    """
    resolved = root.resolve()
    orchestra_dir = resolved / ".orchestra"
    already_initialized = orchestra_dir.is_dir()

    created: list[Path] = []
    updated: list[Path] = []
    skipped: list[Path] = []
    warnings: list[str] = []

    if not already_initialized:
        orchestra_dir.mkdir(parents=True, exist_ok=True)
        created.append(orchestra_dir)

    for sub in _SUBDIRS:
        sub_path = orchestra_dir / sub
        if not sub_path.exists():
            sub_path.mkdir(parents=True, exist_ok=True)
            created.append(sub_path)

    project_name = resolved.name or "orchestra-project"
    project_cfg = ProjectConfig(name=project_name)
    project_yaml_text = (
        f"name: {json.dumps(project_cfg.name, ensure_ascii=False)}\n"
        f"default_brain: {project_cfg.default_brain.value}\n"
        "routing_overrides: {}\n"
    )
    _write_if_missing(orchestra_dir / "project.yaml", project_yaml_text, created, skipped)
    _write_if_missing(orchestra_dir / ".gitignore", _ORCHESTRA_GITIGNORE, created, skipped)

    _ensure_project_gitignore(resolved / ".gitignore", created, updated)

    agents_template = files("orchestra.defaults").joinpath("AGENTS.md").read_text(encoding="utf-8")
    _write_if_missing(resolved / "AGENTS.md", agents_template, created, skipped)

    claude_md = resolved / "CLAUDE.md"
    if not claude_md.exists():
        claude_md.write_text("@AGENTS.md\n", encoding="utf-8", newline="\n")
        created.append(claude_md)
    else:
        skipped.append(claude_md)
        content = claude_md.read_text(encoding="utf-8")
        if "@AGENTS.md" not in content:
            warnings.append("检测到已有 CLAUDE.md 但未包含 @AGENTS.md, 请手动添加 `@AGENTS.md`.")

    return InitReport(
        root=resolved,
        already_initialized=already_initialized,
        created=tuple(created),
        updated=tuple(updated),
        skipped=tuple(skipped),
        warnings=tuple(warnings),
    )


def _entry_key(line: str) -> str:
    """``__pycache__``, ``/__pycache__`` and ``__pycache__/`` are the same entry here."""
    return line.strip().strip("/")


def _ensure_project_gitignore(path: Path, created: list[Path], updated: list[Path]) -> None:
    """Write the root ``.gitignore``, or append the default entries it lacks; never edit a line."""
    if not path.exists():
        text = "\n".join(_PROJECT_GITIGNORE) + "\n"
        path.write_text(text, encoding="utf-8", newline="\n")
        created.append(path)
        return
    existing = path.read_bytes()
    present = {_entry_key(line) for line in existing.decode("utf-8", errors="replace").splitlines()}
    missing = [entry for entry in _PROJECT_GITIGNORE if _entry_key(entry) not in present]
    if not missing:
        return
    newline = b"\r\n" if b"\r\n" in existing else b"\n"
    lead = b"" if not existing or existing.endswith(b"\n") else newline
    addition = newline.join(entry.encode("utf-8") for entry in missing) + newline
    path.write_bytes(existing + lead + addition)
    updated.append(path)


def _write_if_missing(path: Path, content: str, created: list[Path], skipped: list[Path]) -> None:
    if path.exists():
        skipped.append(path)
        return
    path.write_text(content, encoding="utf-8", newline="\n")
    created.append(path)
