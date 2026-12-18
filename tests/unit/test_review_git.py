"""WP2.8: carrying an author's uncommitted change into review and fix worktrees."""

import subprocess
from pathlib import Path

import pytest

from orchestra.kernel.effects.review import (
    apply_patch,
    author_patch,
    seed_worktree,
    stray_edits,
)
from orchestra.kernel.gitops import GitOps
from orchestra.schemas.spec import ReviewPolicy, TaskKind

from support import task_spec

MISSION = "M-0001"
AUTHOR = "T-0001"
REVIEW = "T-0002"
BASE = f"refs/heads/orchestra/{MISSION}/integration"


def git(repo: Path, *args: str) -> str:
    done = subprocess.run(  # noqa: S603
        ["git", *args],  # noqa: S607 - use the test host's Git from PATH
        cwd=repo,
        capture_output=True,
        encoding="utf-8",
        check=True,
    )
    return done.stdout


def put(repo: Path, name: str, text: str) -> None:
    path = repo / name
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(text, encoding="utf-8", newline="\n")


@pytest.fixture
def ops(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> GitOps:
    monkeypatch.setenv("GIT_CONFIG_NOSYSTEM", "1")
    monkeypatch.setenv("GIT_CONFIG_GLOBAL", str(tmp_path / "global.gitconfig"))
    monkeypatch.setenv("HOME", str(tmp_path))
    repo = tmp_path / "project"
    repo.mkdir()
    git(repo, "init", "-b", "main")
    git(repo, "config", "user.name", "Orchestra Test")
    git(repo, "config", "user.email", "test@example.invalid")
    put(repo, "kept.txt", "kept\n")
    put(repo, "edited.txt", "one\ntwo\n")
    git(repo, "add", ".")
    git(repo, "commit", "-m", "baseline")
    return GitOps(repo, tmp_path / "wt")


async def author_worktree(ops: GitOps) -> Path:
    """The author's worktree: a committed change, an unstaged edit and a new file."""
    await ops.create_integration(MISSION, "main")
    worktree = await ops.create_task(MISSION, AUTHOR)
    put(worktree, "committed.py", "x = 1\n")
    git(worktree, "add", "committed.py")
    git(worktree, "commit", "-m", "part of the work")
    put(worktree, "edited.txt", "one\nTWO\n")
    put(worktree, "pkg/new.py", "def f() -> int:\n    return 2\n")
    return worktree


async def test_the_patch_holds_committed_edited_and_new_files(ops: GitOps) -> None:
    origin = await author_worktree(ops)
    (origin / ".orchestra-task").mkdir()
    put(origin, ".orchestra-task/report.json", "{}")
    patch = author_patch(origin, BASE).decode("utf-8")
    for name in ("committed.py", "edited.txt", "pkg/new.py"):
        assert f"+++ b/{name}" in patch
    assert "+TWO" in patch and "+def f() -> int:" in patch
    assert ".orchestra-task" not in patch and "kept.txt" not in patch


async def test_the_patch_applies_once_and_a_retry_finds_it_in_place(ops: GitOps) -> None:
    origin = await author_worktree(ops)
    patch = author_patch(origin, BASE)
    fresh = await ops.create_task(MISSION, REVIEW)
    assert apply_patch(fresh, patch)
    assert (fresh / "pkg" / "new.py").read_text(
        encoding="utf-8"
    ) == "def f() -> int:\n    return 2\n"
    assert (fresh / "edited.txt").read_text(encoding="utf-8") == "one\nTWO\n"
    assert apply_patch(fresh, patch)  # applied already: still true, and nothing changes
    assert apply_patch(fresh, b"")  # an author who changed nothing
    put(fresh, "edited.txt", "something else\n")
    assert not apply_patch(fresh, patch)  # neither fresh nor in place


async def test_a_review_worktree_gets_the_diff_file_and_the_code(ops: GitOps) -> None:
    origin = await author_worktree(ops)
    spec = task_spec(REVIEW, checks=0, kind=TaskKind.REVIEW, review=ReviewPolicy.NONE)
    spec = spec.model_copy(update={"review_of": AUTHOR})
    worktree = await ops.create_task(MISSION, REVIEW)
    await seed_worktree(ops, spec, worktree, BASE)
    diff = (worktree / ".orchestra-task" / "diff.patch").read_text(encoding="utf-8")
    assert "+++ b/pkg/new.py" in diff
    assert (worktree / "committed.py").exists() and (worktree / "pkg" / "new.py").exists()
    assert await stray_edits(ops, spec, worktree, BASE) == ()
    put(worktree, "pkg/new.py", "tampered\n")
    put(worktree, "extra.txt", "a reviewer's note\n")
    assert await stray_edits(ops, spec, worktree, BASE) == ("extra.txt",)
    assert origin.exists()


async def test_a_fix_worktree_starts_from_the_work_it_fixes(ops: GitOps) -> None:
    await author_worktree(ops)
    spec = task_spec("T-0003").model_copy(update={"continue_from": AUTHOR, "fix_of": AUTHOR})
    worktree = await ops.create_task(MISSION, "T-0003")
    await seed_worktree(ops, spec, worktree, BASE)
    assert (worktree / "pkg" / "new.py").exists()
    assert (worktree / ".orchestra-task" / "diff.patch").exists()


async def test_seeding_is_skipped_for_ordinary_tasks_and_vanished_sources(
    ops: GitOps, caplog: pytest.LogCaptureFixture
) -> None:
    await ops.create_integration(MISSION, "main")
    ordinary = await ops.create_task(MISSION, AUTHOR)
    await seed_worktree(ops, task_spec(AUTHOR), ordinary, BASE)
    assert not (ordinary / ".orchestra-task").exists()
    spec = task_spec(REVIEW, checks=0, kind=TaskKind.REVIEW, review=ReviewPolicy.NONE)
    spec = spec.model_copy(update={"review_of": "T-0077"})
    worktree = await ops.create_task(MISSION, REVIEW)
    with caplog.at_level("WARNING"):
        await seed_worktree(ops, spec, worktree, BASE)
    assert "No change of T-0077" in caplog.text
    assert await stray_edits(ops, spec.model_copy(update={"review_of": None}), worktree, BASE) == ()
