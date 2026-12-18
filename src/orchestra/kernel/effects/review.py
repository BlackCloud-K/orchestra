"""The Git side of the review pipeline (architecture.md 3.14, REV-02).

A delivered task's changes are committed on its own branch, and a review or fix task starts from
that branch, so the reviewer or fixer finds the code in place. The kernel also writes the author's
whole change as a patch to the new worktree's ``.orchestra-task/`` directory (the reviewer reads
it). A checkout that does not contain the author's branch (a worktree made from the integration
branch) gets the patch applied instead. Nothing here touches the author's worktree.
"""

import asyncio
import logging
import shutil
import subprocess
from pathlib import Path

from orchestra.drivers.process import NO_WINDOW
from orchestra.kernel.effects.artifacts import artifact
from orchestra.kernel.gitops import GitOps, GitOpsError
from orchestra.kernel.review import DIFF_FILE
from orchestra.schemas.spec import TaskKind, TaskSpec

log = logging.getLogger(__name__)

_DIFF_OPTIONS = ("--binary", "--no-color", "--no-ext-diff", "--no-renames")


def _git(
    cwd: Path, *args: str, accepted: tuple[int, ...] = (0,), stdin: bytes | None = None
) -> subprocess.CompletedProcess[bytes]:
    executable = shutil.which("git")
    if executable is None:
        raise GitOpsError("Git is missing from PATH. Install Git or correct PATH, then retry.")
    result = subprocess.run(  # noqa: S603
        (executable, *args),
        cwd=cwd,
        input=stdin,
        stdin=None if stdin is not None else subprocess.DEVNULL,
        capture_output=True,
        check=False,
        creationflags=NO_WINDOW,
    )
    if result.returncode not in accepted:
        detail = (result.stderr or result.stdout).decode("utf-8", errors="replace").strip()
        raise GitOpsError(
            f"Git {args[0]} in {cwd} failed ({result.returncode}): {detail}. "
            "Inspect the Git state and permissions, then retry."
        )
    return result


def author_patch(worktree: Path, base: str) -> bytes:
    """Everything ``worktree`` changed against ``base``: committed, staged, unstaged and new files.

    Kernel metadata and the installed worker skill are ignored by Git in a task worktree, so they
    never appear.
    """
    fork = _git(worktree, "merge-base", "--", base, "HEAD").stdout.decode("ascii").strip()
    patch = _git(worktree, "diff", *_DIFF_OPTIONS, fork, "--").stdout
    listed = _git(worktree, "ls-files", "--others", "--exclude-standard", "-z").stdout
    for raw in listed.split(b"\0"):
        if raw:
            path = raw.decode("utf-8", errors="surrogateescape")
            added = _git(
                worktree,
                "diff",
                "--no-index",
                *_DIFF_OPTIONS,
                "--",
                "/dev/null",
                path,
                accepted=(0, 1),
            )
            patch += added.stdout
    return patch


def apply_patch(worktree: Path, patch: bytes) -> bool:
    """Apply ``patch`` to ``worktree``; ``True`` if its changes are there afterwards.

    A patch that is already in place (a retried attempt) counts as applied.
    """
    if not patch.strip():
        return True
    options = ("--whitespace=nowarn", "-")
    if _git(worktree, "apply", "--check", *options, accepted=(0, 1), stdin=patch).returncode == 0:
        _git(worktree, "apply", *options, stdin=patch)
        return True
    reverse = _git(worktree, "apply", "--check", "-R", *options, accepted=(0, 1), stdin=patch)
    return reverse.returncode == 0


def contains_tip(worktree: Path, origin: Path) -> bool:
    """True if ``worktree`` already holds all of ``origin``'s change.

    That is so when ``origin`` has nothing uncommitted and the commit it is on is part of
    ``worktree``'s history. A worktree made from the integration branch fails this unless the
    author changed nothing, in which case there is nothing to apply either.
    """
    if _git(origin, "status", "--porcelain=v1", "--untracked-files=all").stdout.strip():
        return False
    tip = _git(origin, "rev-parse", "HEAD").stdout.decode("ascii").strip()
    ancestor = _git(worktree, "merge-base", "--is-ancestor", tip, "HEAD", accepted=(0, 1))
    return ancestor.returncode == 0


def author_task(spec: TaskSpec) -> str | None:
    """The task whose change a review examines or a fix builds on: a fix order that continues
    another task starts from that task's code, whether the kernel made it (before T-063) or the
    commander did."""
    if spec.review_of is not None:
        return spec.review_of
    return spec.continue_from if spec.fix_of or spec.kind is TaskKind.FIX else None


async def seed_worktree(git: GitOps, spec: TaskSpec, worktree: Path, base: str) -> None:
    """Give a review or fix task the author's change: ``diff.patch`` plus the applied code.

    A change that cannot be applied is left to the worker, who still has the patch file; this
    is logged, not an error.
    """
    source = author_task(spec)
    if source is None:
        return
    try:
        origin = await git.task_worktree(spec.mission, source)
        patch = await asyncio.to_thread(author_patch, origin, base)
    except GitOpsError as exc:
        log.warning("No change of %s to hand to %s: %s", source, spec.id, exc)
        return
    path = artifact(worktree, DIFF_FILE)
    await asyncio.to_thread(path.parent.mkdir, parents=True, exist_ok=True)
    await asyncio.to_thread(path.write_bytes, patch)
    if await asyncio.to_thread(contains_tip, worktree, origin):
        return  # the worktree started from the author's branch: the change is already there
    if not await asyncio.to_thread(apply_patch, worktree, patch):
        log.warning(
            "The change of %s does not apply to the worktree of %s. Apply %s by hand.",
            source,
            spec.id,
            path,
        )


async def stray_edits(git: GitOps, spec: TaskSpec, worktree: Path, base: str) -> tuple[str, ...]:
    """Files a reviewer changed beyond the change it was given (a review is read-only)."""
    if spec.review_of is None:
        return tuple(await git.changed_files(worktree, base))
    origin = await git.task_worktree(spec.mission, spec.review_of)
    expected = set(await git.changed_files(origin, base))
    changed = set(await git.changed_files(worktree, base))
    return tuple(sorted(changed - expected))
