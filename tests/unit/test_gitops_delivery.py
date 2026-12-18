"""WP2.13: committing a delivery, merging into the integration branch and starting a merge."""

from pathlib import Path

import pytest
from test_gitops import MISSION, OTHER, TASK, git, put

from orchestra.kernel.gitops import GitOps, GitOpsError

SKILL = ".agents/skills/orchestra-worker/SKILL.md"


@pytest.fixture
def project(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    """A repository whose Git configuration names nobody: the kernel must bring its own."""
    monkeypatch.setenv("GIT_CONFIG_NOSYSTEM", "1")
    monkeypatch.setenv("GIT_CONFIG_GLOBAL", str(tmp_path / "global.gitconfig"))
    monkeypatch.setenv("HOME", str(tmp_path))
    monkeypatch.setenv("USERPROFILE", str(tmp_path))
    repo = tmp_path / "Project"
    repo.mkdir()
    git(repo, "init", "-b", "main")
    put(repo, "base.txt", "original\n")
    git(repo, "add", ".")
    git(
        repo, "-c", "user.name=Setup", "-c", "user.email=setup@example.invalid", "commit", "-m", "b"
    )
    return repo


async def checkout(project: Path, tmp_path: Path, task: str = TASK) -> tuple[GitOps, Path]:
    ops = GitOps(project, tmp_path / "w")
    await ops.create_integration(MISSION, "main")
    return ops, await ops.create_task(MISSION, task)


async def test_generated_caches_are_neither_changes_nor_committed_without_a_gitignore(
    project: Path, tmp_path: Path
) -> None:
    """T-066: a project with no .gitignore must not see ``__pycache__`` as the worker's work."""
    assert not (project / ".gitignore").exists()
    ops, worktree = await checkout(project, tmp_path)
    put(worktree, "sim/hedge.py", "x = 1\n")
    put(worktree, "sim/__pycache__/hedge.cpython-312.pyc", "bytecode\n")
    put(worktree, "stray.pyc", "bytecode\n")
    put(worktree, ".pytest_cache/README.md", "cache\n")
    put(worktree, "pkg/.mypy_cache/meta.json", "{}\n")
    put(worktree, ".ruff_cache/CACHEDIR.TAG", "tag\n")
    base = "refs/heads/orchestra/M-0001/integration"

    assert await ops.changed_files(worktree, base) == ("sim/hedge.py",)
    assert await ops.commit_delivery(worktree, "T-0001: add sim") is not None
    shown = git(worktree, "show", "--name-only", "--format=", "HEAD").stdout
    assert shown.split() == ["sim/hedge.py"]
    assert await ops.changed_files(worktree, base) == ("sim/hedge.py",)


async def test_a_delivery_is_committed_by_the_kernel_without_its_own_files(
    project: Path, tmp_path: Path
) -> None:
    ops, worktree = await checkout(project, tmp_path)
    put(worktree, "src/a.py", "x = 1\n")
    put(worktree, ".orchestra-task/report.json", "{}\n")
    await ops.exclude_path(worktree, ".agents/skills/orchestra-worker")
    put(worktree, SKILL, "skill\n")

    commit = await ops.commit_delivery(worktree, "T-0001: add a\n\nbody\n")

    assert commit == git(worktree, "rev-parse", "HEAD").stdout.strip()
    shown = git(worktree, "show", "--name-only", "--format=%an <%ae>|%cn <%ce>|%s", "HEAD").stdout
    assert shown.splitlines() == [
        "Orchestra <orchestra@localhost>|Orchestra <orchestra@localhost>|T-0001: add a",
        "",
        "src/a.py",
    ]
    assert git(worktree, "status", "--porcelain").stdout == ""
    assert git(project, "config", "--get", "user.name", check=False).returncode == 1  # untouched


async def test_a_delivery_without_changes_makes_no_commit(project: Path, tmp_path: Path) -> None:
    ops, worktree = await checkout(project, tmp_path)
    put(worktree, ".orchestra-task/report.json", "{}\n")
    before = git(worktree, "rev-parse", "HEAD").stdout
    assert await ops.commit_delivery(worktree, "T-0001: nothing") is None
    assert git(worktree, "rev-parse", "HEAD").stdout == before


async def test_a_signing_configuration_does_not_stop_the_kernel(
    project: Path, tmp_path: Path
) -> None:
    git(project, "config", "commit.gpgsign", "true")
    git(project, "config", "gpg.program", "definitely-not-installed")
    ops, worktree = await checkout(project, tmp_path)
    put(worktree, "a.txt", "one\n")
    assert await ops.commit_delivery(worktree, "T-0001: add a") is not None


async def test_merge_task_uses_the_kernel_identity_and_is_idempotent(
    project: Path, tmp_path: Path
) -> None:
    ops, worktree = await checkout(project, tmp_path)
    put(worktree, "a.txt", "one\n")
    await ops.commit_delivery(worktree, "T-0001: add a")
    first = await ops.merge_task(MISSION, TASK)
    assert first.commit is not None and first.conflicts == ()
    integration = f"orchestra/{MISSION}/integration"
    assert git(project, "log", "-1", "--format=%an|%cn", integration).stdout.strip() == (
        "Orchestra|Orchestra"
    )
    again = await ops.merge_task(MISSION, TASK)  # already part of the branch: nothing to do
    assert again.commit == first.commit
    assert git(project, "rev-list", "--count", integration).stdout.strip() == "3"


async def test_task_ref_names_a_branch_only_once_it_exists(project: Path, tmp_path: Path) -> None:
    ops, _ = await checkout(project, tmp_path)
    assert await ops.task_ref(MISSION, TASK) == f"refs/heads/orchestra/{MISSION}/{TASK}"
    assert await ops.task_ref(MISSION, OTHER) is None


async def conflicting(project: Path, tmp_path: Path) -> tuple[GitOps, Path]:
    """T-0001 is merged; T-0002 (made from the old integration tip) conflicts with it."""
    ops, first = await checkout(project, tmp_path)
    second = await ops.create_task(MISSION, OTHER)
    put(first, "shared.txt", "one\n")
    await ops.commit_delivery(first, "T-0001: one")
    put(second, "shared.txt", "two\n")
    await ops.commit_delivery(second, "T-0002: two")
    assert (await ops.merge_task(MISSION, TASK)).commit is not None
    result = await ops.merge_task(MISSION, OTHER)
    assert result.commit is None and result.conflicts == ("shared.txt",)
    return ops, await ops.create_task(MISSION, "T-0003")


async def test_a_conflict_is_resolved_in_a_worktree_and_committed_as_a_merge(
    project: Path, tmp_path: Path
) -> None:
    ops, resolver = await conflicting(project, tmp_path)
    assert await ops.begin_merge(resolver, MISSION, OTHER) is True
    assert "<<<<<<<" in (resolver / "shared.txt").read_text(encoding="utf-8")
    assert await ops.begin_merge(resolver, MISSION, OTHER) is False  # already under way

    with pytest.raises(GitOpsError, match=r"Conflict markers are still in shared\.txt"):
        await ops.commit_delivery(resolver, "T-0003: resolve")

    put(resolver, "shared.txt", "one\ntwo\n")
    commit = await ops.commit_delivery(resolver, "T-0003: resolve")
    assert commit is not None
    assert len(git(resolver, "rev-list", "--parents", "-1", "HEAD").stdout.split()) == 3
    merged = await ops.merge_task(MISSION, "T-0003")
    assert merged.commit is not None and merged.conflicts == ()
    integration = f"orchestra/{MISSION}/integration"
    assert git(project, "show", f"{integration}:shared.txt").stdout == "one\ntwo\n"
    # The conflicting task is part of the history now.
    assert (await ops.merge_task(MISSION, OTHER)).commit == merged.commit


async def test_begin_merge_skips_work_the_checkout_already_has(
    project: Path, tmp_path: Path
) -> None:
    ops, first = await checkout(project, tmp_path)
    put(first, "a.txt", "one\n")
    await ops.commit_delivery(first, "T-0001: add a")
    await ops.merge_task(MISSION, TASK)
    later = await ops.create_task(MISSION, OTHER)  # starts from the merged integration branch
    assert await ops.begin_merge(later, MISSION, TASK) is False
