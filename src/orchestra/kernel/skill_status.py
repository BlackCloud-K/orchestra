"""Whether the project holds the Orchestra skills, and installing them (T-084, B5).

A hosted brain gets a short text with every turn; the full rules of the commander live in the
``orchestra-commander`` skill, which the brain only reads when the project holds it
(``.agents/skills`` for Codex and Gemini, ``.claude/skills`` for Claude). The console shows when
the skills are missing or out of date and offers to install them: the user's click writes the
shipped skill files into the project and nothing else (no ``.mcp.json``, no hook, no settings:
the hosted brains get the kernel's tools from the kernel itself).
"""

import logging
from pathlib import Path

from orchestra.kernel.brain_version import COMMANDER_SKILL
from orchestra.schemas.api import SkillFileView, SkillStatusView

log = logging.getLogger(__name__)


def _shipped() -> dict[str, str]:
    from orchestra.cli.plugin import shipped_skill_files  # noqa: PLC0415 - cli imports the kernel

    return {path: text.replace("\r\n", "\n") for path, text in shipped_skill_files().items()}


def _read(path: Path) -> str | None:
    try:
        return path.read_text(encoding="utf-8").replace("\r\n", "\n")
    except (OSError, UnicodeDecodeError):
        return None


def skill_status(project: Path) -> SkillStatusView:
    """The state of every skill file Orchestra ships, in ``project``."""
    files: list[SkillFileView] = []
    for rel, shipped in _shipped().items():
        found = _read(project / rel)
        state = "missing" if found is None else ("current" if found == shipped else "outdated")
        files.append(SkillFileView(path=rel, state=state))
    commander = [f for f in files if f"/{COMMANDER_SKILL}/" in f.path]
    if all(f.state == "missing" for f in commander):
        overall = "missing"
    elif all(f.state == "current" for f in files):
        overall = "current"
    else:
        overall = "outdated"
    return SkillStatusView(state=overall, files=tuple(files))


def install_skills(project: Path) -> SkillStatusView:
    """Write the shipped skill files that are missing or differ; leave every other file alone.

    Raises :class:`OSError` when a file cannot be written (the caller reports the reason)."""
    written: list[str] = []
    for rel, shipped in _shipped().items():
        target = project / rel
        if _read(target) == shipped:
            continue
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_text(shipped, encoding="utf-8", newline="\n")
        written.append(rel)
    now = skill_status(project)
    return now.model_copy(update={"written": tuple(written)})
