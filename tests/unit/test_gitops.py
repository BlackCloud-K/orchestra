import asyncio
import hashlib
import os
import subprocess
from pathlib import Path

import pytest

from orchestra.kernel import gitops
from orchestra.kernel.gitops import GitOps, GitOpsError, out_of_scope

MISSION = "M-0001"
TASK = "T-0001"
OTHER = "T-0002"
BRANCH = f"orchestra/{MISSION}/{TASK}"


def git(repo: Path, *args: str, check: bool = True) -> subprocess.CompletedProcess[str]:
    return subprocess.run(  # noqa: S603
        ["git", *args],  # noqa: S607 - use the test host's Git from PATH
        cwd=repo,
        capture_output=True,
        encoding="utf-8",
        check=check,
    )


def put(repo: Path, name: str, text: str = "content\n") -> None:
    path = repo / name
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(text, encoding="utf-8", newline="\n")


def commit(repo: Path) -> str:
    git(repo, "add", ".")
    git(repo, "commit", "-m", "work")
    return git(repo, "rev-parse", "HEAD").stdout.strip()


@pytest.fixture
def project(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    monkeypatch.setenv("GIT_CONFIG_NOSYSTEM", "1")
    monkeypatch.setenv("GIT_CONFIG_GLOBAL", str(tmp_path / "global.gitconfig"))
    monkeypatch.setenv("HOME", str(tmp_path))
    repo = tmp_path / "Project"
    repo.mkdir()
    git(repo, "init", "-b", "main")
    git(repo, "config", "user.name", "Orchestra Test")
    git(repo, "config", "user.email", "test@example.invalid")
    put(repo, "base.txt", "original\n")
    put(repo, ".gitignore", "*.cache\n")
    commit(repo)
    return repo


async def test_worktree_path_idempotency_and_isolation(project: Path, tmp_path: Path) -> None:
    root = tmp_path / "w"
    ops = GitOps(project, root)
    integration = await ops.create_integration(MISSION, "main")
    assert integration == f"orchestra/{MISSION}/integration"
    assert await ops.create_integration(MISSION, "missing") == integration
    first, retry = await asyncio.gather(
        ops.create_task(MISSION, TASK), ops.create_task(MISSION, TASK)
    )
    key = hashlib.sha256(os.path.normcase(str(project.resolve())).encode()).hexdigest()[:8]
    assert first == retry == root / key / TASK
    assert (
        await GitOps(
            project.with_name("PROJECT") if os.name == "nt" else project, root
        ).create_task(MISSION, TASK)
        == first
    )
    put(first, "private.txt")
    second = await ops.create_task(MISSION, OTHER)
    assert not (second / "private.txt").exists()


async def test_push_protection_is_worktree_local(project: Path, tmp_path: Path) -> None:
    remote = tmp_path / "remote.git"
    remote.mkdir()
    git(remote, "init", "--bare")
    git(project, "remote", "add", "origin", str(remote))
    git(project, "remote", "set-url", "--push", "origin", str(remote))
    ops = GitOps(project, tmp_path / "w")
    await ops.create_integration(MISSION, "main")
    task = await ops.create_task(MISSION, TASK)
    assert git(task, "config", "--worktree", "--get", "remote.origin.pushurl").stdout.strip()
    hook_path = Path(git(task, "config", "--worktree", "core.hooksPath").stdout.strip())
    assert {hook.name for hook in hook_path.iterdir()} == {"pre-push"}
    for target in ("origin", str(remote)):
        assert git(task, "push", target, "HEAD:refs/heads/forbidden", check=False).returncode
    assert git(remote, "branch", "--list").stdout == ""
    git(project, "push", "origin", "main")


async def test_changes_include_commits_index_and_working_tree(
    project: Path, tmp_path: Path
) -> None:
    ops = GitOps(project, tmp_path / "w")
    base = await ops.create_integration(MISSION, "main")
    task = await ops.create_task(MISSION, TASK)
    put(task, ".orchestra-task/report.json")
    assert git(task, "status", "--short").stdout == ""
    put(task, "committed.txt")
    git(task, "mv", "base.txt", "renamed.txt")
    commit(task)
    put(task, "staged.txt")
    git(task, "add", "staged.txt")
    put(task, "renamed.txt")
    put(task, "src/新 file.txt")
    put(task, "build.cache")
    assert await ops.changed_files(task, base) == (
        "base.txt",
        "committed.txt",
        "renamed.txt",
        "src/新 file.txt",
        "staged.txt",
    )


def test_out_of_scope_globs() -> None:
    files = [
        "src/direct.py",
        r"src\one\two\deep.py",
        "src/one/nested.txt",
        "tests/unit/test_one.py",
        "tests/unit/deep/test_two.py",
        "README.md",
        r".\README.md",
    ]
    assert out_of_scope(
        files, ["src/**/*.py", "tests/unit/test_?.py", "tests/unit/test_one.py"]
    ) == (
        "README.md",
        "src/one/nested.txt",
        "tests/unit/deep/test_two.py",
    )
    assert out_of_scope(["src/one/two/name.py", "src/name.py"], [r"src\*.py"]) == (
        "src/one/two/name.py",
    )
    assert out_of_scope(["file.txt"], ["**"]) == ()
    assert out_of_scope(["file.txt"], []) == ("file.txt",)


def test_an_allowed_scope_written_as_a_directory_covers_every_file_under_it() -> None:
    files = ["sim/hedge.py", "sim/deep/er/run.py", "sim", "simulation/x.py", "other/sim/a.py"]
    assert out_of_scope(files, ["sim/"]) == ("other/sim/a.py", "simulation/x.py")
    assert out_of_scope(files, ["./sim/", "simulation/"]) == ("other/sim/a.py",)
    assert out_of_scope(["sim\\a.py"], ["sim\\"]) == ()  # a Windows separator counts too
    # Without the slash the entry is matched as written, as before.
    assert out_of_scope(["sim/hedge.py", "sim"], ["sim"]) == ("sim/hedge.py",)


async def test_merge_commit_and_conflict_cleanup(project: Path, tmp_path: Path) -> None:
    ops = GitOps(project, tmp_path / "w")
    base = await ops.create_integration(MISSION, "main")
    first = await ops.create_task(MISSION, TASK)
    second = await ops.create_task(MISSION, OTHER)
    put(first, "base.txt", "first\n")
    first_tip = commit(first)
    put(second, "base.txt", "second\n")
    commit(second)
    merged = await ops.merge_task(MISSION, TASK)
    assert merged.commit is not None and not merged.conflicts
    parents = git(project, "rev-list", "--parents", "-n", "1", base).stdout.split()
    assert len(parents) == 3 and parents[0] == merged.commit and parents[2] == first_tip
    assert await ops.merge_task(MISSION, TASK) == merged

    conflict = await ops.merge_task(MISSION, OTHER)
    assert conflict.commit is None and conflict.conflicts == ("base.txt",)
    integration = first.parent / f"integration-{MISSION}"
    assert git(integration, "status", "--porcelain").stdout == ""
    assert (integration / "base.txt").read_text(encoding="utf-8") == "first\n"
    assert git(integration, "rev-parse", "-q", "--verify", "MERGE_HEAD", check=False).returncode


async def test_blocks_force_added_metadata_at_merge(project: Path, tmp_path: Path) -> None:
    ops = GitOps(project, tmp_path / "w")
    await ops.create_integration(MISSION, "main")
    task = await ops.create_task(MISSION, TASK)
    put(task, ".orchestra-task/report.json")
    forced = git(task, "add", "-f", ".orchestra-task", check=False)
    assert forced.returncode and "Task metadata cannot be staged" in forced.stderr
    assert git(task, "status", "--short").stdout == ""

    # An existing commit can be imported without passing through the worktree's index filter.
    git(project, "checkout", "-b", "import-source")
    put(project, ".orchestra-task/report.json")
    git(project, "add", "-f", ".orchestra-task")
    imported = commit(project)
    git(project, "revert", "--no-edit", imported)
    await ops.create_task(MISSION, OTHER, start="import-source")
    with pytest.raises(GitOpsError, match="without task metadata history"):
        await ops.merge_task(MISSION, OTHER)


async def test_cleanup_keeps_commits_branches_and_unrelated_data(
    project: Path, tmp_path: Path
) -> None:
    ops = GitOps(project, tmp_path / "w")
    await ops.create_integration(MISSION, "main")
    task = await ops.create_task(MISSION, TASK)
    put(task, "change.txt")
    with pytest.raises(GitOpsError, match="uncommitted changes"):
        await ops.remove_task(MISSION, TASK)
    tip = commit(task)
    put(task, "build.cache")
    with pytest.raises(GitOpsError, match="ignored files"):
        await ops.remove_task(MISSION, TASK)
    (task / "build.cache").unlink()

    git(task, "checkout", "--detach")
    put(task, "detached.txt")
    commit(task)
    with pytest.raises(GitOpsError, match="Save the commit"):
        await ops.remove_task(MISSION, TASK)
    git(task, "branch", "-f", BRANCH, "HEAD")
    assert git(task, "rev-parse", BRANCH).stdout.strip() != tip
    put(task, ".orchestra-task/report.json")
    put(task.parent, "outside.txt")
    await ops.remove_task(MISSION, TASK)
    await ops.remove_task(MISSION, TASK)
    assert not task.exists()
    assert (task.parent / "outside.txt").is_file()
    assert git(project, "merge-base", "--is-ancestor", tip, BRANCH).returncode == 0


async def test_refuses_foreign_worktree_and_invalid_task(project: Path, tmp_path: Path) -> None:
    ops = GitOps(project, tmp_path / "w")
    await ops.create_integration(MISSION, "main")
    with pytest.raises(GitOpsError, match="single identifier"):
        await ops.create_task(MISSION, "../elsewhere")
    task = await ops.create_task(MISSION, TASK)
    git(task, "checkout", "--detach")
    with pytest.raises(GitOpsError, match="expected checkout"):
        await ops.create_task(MISSION, TASK)
    with pytest.raises(GitOpsError, match="Git branch"):
        await ops.create_task(MISSION, OTHER, start="missing")


async def test_task_diff_shows_commits_edits_and_new_files_but_no_metadata(
    project: Path, tmp_path: Path
) -> None:
    ops = GitOps(project, tmp_path / "w")
    await ops.create_integration(MISSION, "main")
    task = await ops.create_task(MISSION, TASK)
    assert await ops.task_diff(MISSION, TASK) == ""
    put(task, "committed.txt", "one\n")
    commit(task)
    put(task, "base.txt", "changed\n")  # an unstaged edit of a tracked file
    put(task, "fresh.txt", "new line\nsecond\n")  # untracked
    put(task, "build.cache", "ignored\n")
    put(task, ".orchestra-task/report.json", "{}")
    patch = await ops.task_diff(MISSION, TASK)
    assert "diff --git a/committed.txt b/committed.txt" in patch
    assert "+one" in patch
    assert "-original\n+changed" in patch
    assert "+++ b/fresh.txt\n@@ -0,0 +1,2 @@\n+new line\n+second\n" in patch
    assert "build.cache" not in patch
    assert "report.json" not in patch


async def test_a_huge_task_diff_is_cut_with_a_note(
    project: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(gitops, "MAX_DIFF_BYTES", 200)
    ops = GitOps(project, tmp_path / "w")
    await ops.create_integration(MISSION, "main")
    task = await ops.create_task(MISSION, TASK)
    put(task, "big.txt", "x" * 50 + "\n" * 1 + "y\n" * 300)
    patch = await ops.task_diff(MISSION, TASK)
    assert "diff cut at 200 bytes" in patch
    assert len(patch.encode("utf-8")) < 400


async def test_a_binary_new_file_does_not_break_the_diff(project: Path, tmp_path: Path) -> None:
    ops = GitOps(project, tmp_path / "w")
    await ops.create_integration(MISSION, "main")
    task = await ops.create_task(MISSION, TASK)
    (task / "blob.bin").write_bytes(b"\xff\xfe\x00\x01")
    assert "Binary or unreadable file blob.bin" in await ops.task_diff(MISSION, TASK)


async def test_a_missing_worktree_has_no_diff(project: Path, tmp_path: Path) -> None:
    ops = GitOps(project, tmp_path / "w")
    await ops.create_integration(MISSION, "main")
    with pytest.raises(GitOpsError):
        await ops.task_diff(MISSION, "T-0404")
