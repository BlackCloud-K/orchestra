"""Install the ``orchestra-worker`` skill into a task worktree (architecture 3.10)."""

import asyncio
import logging
from importlib.resources import files
from pathlib import Path

from orchestra.drivers.caps import capabilities_for
from orchestra.kernel.gitops import WORKER_SKILL, GitOps
from orchestra.schemas.common import Vendor

log = logging.getLogger(__name__)

SKILL_FILE = "SKILL.md"


def skill_text() -> str:
    """The packaged skill that tells a worker how to work and what to deliver."""
    resource = files("orchestra.defaults").joinpath("skills", WORKER_SKILL, SKILL_FILE)
    return resource.read_text(encoding="utf-8")


async def install_worker_skill(git: GitOps, worktree: Path, vendor: Vendor) -> Path | None:
    """Copy the skill where ``vendor`` discovers skills and hide it from Git.

    Return the installed directory, or ``None`` when the vendor has no skill directory or the
    project already has its own skill of that name (it is never overwritten). A copy this
    function installed earlier is ignored by Git and is refreshed.
    """
    directories = capabilities_for(vendor).skill_directories
    if not directories:
        return None
    relative = f"{directories[0].strip('/')}/{WORKER_SKILL}"
    target = worktree / relative
    if target.exists() and not await git.is_ignored(worktree, f"{relative}/{SKILL_FILE}"):
        log.warning(
            "%s already has its own %s skill and was left unchanged. "
            "Rename it if the Orchestra worker skill should be used.",
            target,
            WORKER_SKILL,
        )
        return None
    # Exclude first: a crash after this line can never leave an untracked, committable copy.
    await git.exclude_path(worktree, relative)
    text = skill_text()

    def write() -> None:
        target.mkdir(parents=True, exist_ok=True)
        (target / SKILL_FILE).write_text(text, encoding="utf-8", newline="\n")

    await asyncio.to_thread(write)
    return target
