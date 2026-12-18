"""T-069, UC-08: after the user approves a ``merge_main`` approval, the commander has the kernel
merge the integration branch of a mission into the project's mainline, with real Git repos.

The mainline is the branch checked out in the project directory. The merge never harms the
user's working tree: uncommitted work and conflicts leave it exactly as it was, and one approval
allows one merge.
"""

import shutil
import subprocess
from collections.abc import AsyncIterator
from pathlib import Path
from typing import cast

import httpx
import pytest

from orchestra.cli.plugin import shipped_skill_files
from orchestra.kernel.api import create_app
from orchestra.kernel.clock import ManualClock
from orchestra.kernel.core import Kernel
from orchestra.kernel.gitops import GitOps, MainlineRefusedError, merge_mainline
from orchestra.kernel.pending import WAKE_TYPES, describe_event
from orchestra.kernel.reducers.state import ApprovalStatus, MainlineMergeStatus
from orchestra.schemas.api import (
    HEADER_ENTRY,
    HEADER_SEAT_TOKEN,
    HEADER_SESSION,
    HEADER_VENDOR,
    MainlineMergeReceipt,
    SeatGrant,
)
from orchestra.schemas.events import Event, EventType

from support import TOKEN, mission_spec

PORT = 51299
BASE = f"http://127.0.0.1:{PORT}/api/v1"
AUTH = {"Authorization": f"Bearer {TOKEN}"}
CONSOLE = {HEADER_ENTRY: "console"}
COMMANDER = {HEADER_ENTRY: "mcp", HEADER_VENDOR: "claude", HEADER_SESSION: "sess-a"}
INTEGRATION = "orchestra/M-0001/integration"


def git(cwd: Path, *args: str) -> str:
    exe = shutil.which("git")
    assert exe is not None
    done = subprocess.run(  # noqa: S603
        [exe, "-c", "user.name=Test", "-c", "user.email=t@example.com", *args],
        cwd=cwd,
        check=True,
        capture_output=True,
        text=True,
    )
    return done.stdout.strip()


def commit(project: Path, name: str, text: str, message: str) -> None:
    file = project / name
    file.parent.mkdir(parents=True, exist_ok=True)
    file.write_text(text, encoding="utf-8", newline="\n")
    git(project, "add", "--", name)
    git(project, "commit", "-q", "-m", message)


@pytest.fixture
def project(tmp_path: Path) -> Path:
    """A repository on ``main`` whose integration branch of M-0001 holds ``sim/``."""
    root = tmp_path / "proj"
    root.mkdir()
    git(root, "init", "-q", "-b", "main")
    commit(root, ".gitignore", ".orchestra/\n", "chore: ignore runtime files")
    commit(root, "README.md", "hello\n", "init")
    git(root, "checkout", "-q", "-b", INTEGRATION)
    commit(root, "sim/__init__.py", "VALUE = 1\n", "feat: sim package")
    git(root, "checkout", "-q", "main")
    return root


@pytest.fixture
async def kernel(project: Path, clock: ManualClock) -> AsyncIterator[Kernel]:
    async with Kernel.open(project, clock=clock) as k:
        yield k


@pytest.fixture
async def client(kernel: Kernel) -> AsyncIterator[httpx.AsyncClient]:
    app = create_app(kernel, TOKEN, PORT)
    transport = httpx.ASGITransport(app=app, raise_app_exceptions=False)
    async with httpx.AsyncClient(transport=transport, base_url=BASE, headers=AUTH) as c:
        yield c


@pytest.fixture
async def holder(client: httpx.AsyncClient) -> dict[str, str]:
    """M-0001 (the finished work) and M-0002 (the new one, commanded by ``sess-a``)."""
    for mission in ("M-0001", "M-0002"):
        body = mission_spec(mission).model_dump(mode="json")
        assert (await client.post("/missions", json=body)).status_code == 201
        await client.post(f"/missions/{mission}/branches", json={"id": "B-01", "title": "main"})
        await client.post(f"/missions/{mission}:activate")
    r = await client.post("/missions/M-0002/seat:claim", headers=COMMANDER)
    token = SeatGrant.model_validate(r.json()).token
    return {**COMMANDER, HEADER_SEAT_TOKEN: token}


async def ask(client: httpx.AsyncClient, headers: dict[str, str], **extra: str) -> str:
    body = {
        "kind": "merge_main",
        "question": "Merge M-0001's sim/ into main?",
        "merge_mission": "M-0001",
        **extra,
    }
    r = await client.post("/missions/M-0002/approvals", json=body, headers=headers)
    assert r.status_code == 201, r.text
    return r.json()["approval"]


async def answer(client: httpx.AsyncClient, approval: str, *, approved: bool = True) -> None:
    body = {"approved": approved, "consent": {"channel": "console"}}
    r = await client.post(f"/approvals/{approval}:resolve", json=body, headers=CONSOLE)
    assert r.status_code == 200, r.text


async def merge(
    client: httpx.AsyncClient, headers: dict[str, str], approval: str
) -> httpx.Response:
    return await client.post("/integrations", json={"approval": approval}, headers=headers)


def events_of(kernel: Kernel, kind: EventType) -> list[Event]:
    return [e for e in kernel.events() if e.type is kind]


def head(project: Path) -> str:
    return git(project, "rev-parse", "HEAD")


# ---------------------------------------------------------------------------- the red line


async def test_without_an_approved_approval_the_merge_is_refused(
    client: httpx.AsyncClient, holder: dict[str, str], project: Path
) -> None:
    before = head(project)
    approval = await ask(client, holder)

    pending = await merge(client, holder, approval)
    assert pending.status_code == 409
    assert "has not been answered" in pending.json()["reason"]

    await answer(client, approval, approved=False)
    refused = await merge(client, holder, approval)
    assert refused.status_code == 409
    assert "was not granted" in refused.json()["reason"]

    unknown = await merge(client, holder, "A-0099")
    assert unknown.status_code == 404
    assert head(project) == before
    assert not (project / "sim").exists()


async def test_only_the_commander_of_the_mission_may_merge(
    client: httpx.AsyncClient, holder: dict[str, str], project: Path
) -> None:
    approval = await ask(client, holder)
    await answer(client, approval)
    other = {HEADER_ENTRY: "mcp", HEADER_VENDOR: "agy", HEADER_SESSION: "sess-b"}
    r = await merge(client, other, approval)
    assert r.status_code == 409
    assert not (project / "sim").exists()


async def test_a_merge_main_approval_must_name_the_mission_to_merge(
    client: httpx.AsyncClient, holder: dict[str, str]
) -> None:
    r = await client.post(
        "/missions/M-0002/approvals",
        json={"kind": "merge_main", "question": "merge?"},
        headers=holder,
    )
    assert r.status_code == 409
    assert "merge_mission" in r.json()["hint"]
    r = await client.post(
        "/missions/M-0002/approvals",
        json={"kind": "other", "question": "x", "merge_mission": "M-0001"},
        headers=holder,
    )
    assert r.status_code == 409
    r = await client.post(
        "/missions/M-0002/approvals",
        json={"kind": "merge_main", "question": "x", "merge_mission": "M-0077"},
        headers=holder,
    )
    assert r.status_code == 404


# ---------------------------------------------------------------------------- the merge


async def test_an_approved_merge_fast_forwards_and_new_work_sees_the_files(
    client: httpx.AsyncClient,
    holder: dict[str, str],
    project: Path,
    kernel: Kernel,
    tmp_path: Path,
) -> None:
    approval = await ask(client, holder)
    await answer(client, approval)

    r = await merge(client, holder, approval)
    assert r.status_code == 201, r.text
    receipt = MainlineMergeReceipt.model_validate(r.json())
    assert receipt.fast_forward and not receipt.already_merged
    assert receipt.mainline == "main" and receipt.branch == INTEGRATION
    assert receipt.commit == head(project) == git(project, "rev-parse", INTEGRATION)
    assert (project / "sim" / "__init__.py").read_text(encoding="utf-8") == "VALUE = 1\n"
    assert git(project, "status", "--porcelain", "--untracked-files=no") == ""
    assert git(project, "symbolic-ref", "--short", "HEAD") == "main"

    merged = events_of(kernel, EventType.MAINLINE_MERGED)
    assert len(merged) == 1 and merged[0].payload["commit"] == receipt.commit
    found = kernel.state.approvals[approval]
    assert found.merge_status is MainlineMergeStatus.MERGED
    assert found.merge_commit == receipt.commit and found.status is ApprovalStatus.APPROVED

    # A mission whose first work order starts now is built on the new mainline.
    ops = GitOps(project, tmp_path / "wt")
    await ops.create_integration("M-0002", "HEAD")
    worktree = await ops.create_task("M-0002", "T-0100")
    assert (worktree / "sim" / "__init__.py").is_file()


async def test_a_mainline_that_moved_on_gets_a_merge_commit(
    client: httpx.AsyncClient, holder: dict[str, str], project: Path
) -> None:
    commit(project, "notes.txt", "mine\n", "docs: my own work")
    own = head(project)
    approval = await ask(client, holder)
    await answer(client, approval)

    r = await merge(client, holder, approval)
    assert r.status_code == 201, r.text
    receipt = MainlineMergeReceipt.model_validate(r.json())
    assert not receipt.fast_forward
    parents = git(project, "rev-list", "--parents", "-n", "1", receipt.commit).split()
    assert parents[1:] == [own, git(project, "rev-parse", INTEGRATION)]
    assert (project / "sim" / "__init__.py").is_file() and (project / "notes.txt").is_file()


async def test_the_same_approval_cannot_merge_twice(
    client: httpx.AsyncClient, holder: dict[str, str], project: Path
) -> None:
    approval = await ask(client, holder)
    await answer(client, approval)
    assert (await merge(client, holder, approval)).status_code == 201
    git(project, "checkout", "-q", INTEGRATION)
    commit(project, "sim/more.py", "MORE = 2\n", "feat: more")
    git(project, "checkout", "-q", "main")
    before = head(project)

    again = await merge(client, holder, approval)
    assert again.status_code == 409
    assert "already used" in again.json()["reason"]
    assert head(project) == before and not (project / "sim" / "more.py").exists()

    fresh = await ask(client, holder)  # the user can be asked again for the new work
    await answer(client, fresh)
    assert (await merge(client, holder, fresh)).status_code == 201
    assert (project / "sim" / "more.py").is_file()


async def test_a_branch_the_mainline_already_holds_merges_as_no_change(
    client: httpx.AsyncClient, holder: dict[str, str], project: Path
) -> None:
    git(project, "merge", "-q", "--ff-only", INTEGRATION)
    before = head(project)
    approval = await ask(client, holder)
    await answer(client, approval)
    r = await merge(client, holder, approval)
    assert r.status_code == 201
    assert MainlineMergeReceipt.model_validate(r.json()).already_merged
    assert head(project) == before


# ---------------------------------------------------------------------------- the user's tree


async def test_uncommitted_work_stops_the_merge_and_is_left_alone(
    client: httpx.AsyncClient, holder: dict[str, str], project: Path, kernel: Kernel
) -> None:
    (project / "README.md").write_text("hello, edited\n", encoding="utf-8", newline="\n")
    before = head(project)
    approval = await ask(client, holder)
    await answer(client, approval)

    r = await merge(client, holder, approval)
    assert r.status_code == 409
    body = r.json()
    assert "README.md" in body["reason"] and "uncommitted" in body["reason"]
    assert "stash" in body["hint"] and "Commit" in body["hint"]
    assert head(project) == before and not (project / "sim").exists()
    assert (project / "README.md").read_text(encoding="utf-8") == "hello, edited\n"
    failed = events_of(kernel, EventType.MAINLINE_MERGE_FAILED)
    assert len(failed) == 1 and "README.md" in str(failed[0].payload["reason"])
    assert kernel.state.approvals[approval].merge_status is MainlineMergeStatus.NONE

    git(project, "stash", "push", "-q")  # what the hint suggested; the approval still works
    assert (await merge(client, holder, approval)).status_code == 201
    assert (project / "sim" / "__init__.py").is_file()


async def test_staged_changes_also_stop_the_merge(
    client: httpx.AsyncClient, holder: dict[str, str], project: Path
) -> None:
    (project / "README.md").write_text("staged\n", encoding="utf-8", newline="\n")
    git(project, "add", "README.md")
    approval = await ask(client, holder)
    await answer(client, approval)
    assert (await merge(client, holder, approval)).status_code == 409
    assert not (project / "sim").exists()


async def test_untracked_files_do_not_stop_the_merge(
    client: httpx.AsyncClient, holder: dict[str, str], project: Path
) -> None:
    (project / "scratch.txt").write_text("mine\n", encoding="utf-8", newline="\n")
    approval = await ask(client, holder)
    await answer(client, approval)
    assert (await merge(client, holder, approval)).status_code == 201
    assert (project / "scratch.txt").read_text(encoding="utf-8") == "mine\n"


async def test_a_conflict_is_aborted_and_the_tree_is_as_it_was(
    client: httpx.AsyncClient, holder: dict[str, str], project: Path, kernel: Kernel
) -> None:
    commit(project, "sim/__init__.py", "VALUE = 'main'\n", "feat: my own sim")
    before = head(project)
    approval = await ask(client, holder)
    await answer(client, approval)

    r = await merge(client, holder, approval)
    assert r.status_code == 409
    body = r.json()
    assert "sim/__init__.py" in body["reason"]
    assert head(project) == before
    assert git(project, "status", "--porcelain") == ""
    assert (project / "sim" / "__init__.py").read_text(encoding="utf-8") == "VALUE = 'main'\n"
    assert not (project / ".git" / "MERGE_HEAD").exists()
    failed = events_of(kernel, EventType.MAINLINE_MERGE_FAILED)
    assert len(failed) == 1 and failed[0].payload["files"] == ["sim/__init__.py"]
    assert kernel.state.approvals[approval].merge_status is MainlineMergeStatus.NONE
    assert not events_of(kernel, EventType.MAINLINE_MERGED)


async def test_a_detached_head_or_a_half_done_operation_is_refused(
    client: httpx.AsyncClient, holder: dict[str, str], project: Path
) -> None:
    approval = await ask(client, holder)
    await answer(client, approval)
    git(project, "checkout", "-q", "--detach")
    r = await merge(client, holder, approval)
    assert r.status_code == 409 and "detached" in r.json()["reason"]
    git(project, "checkout", "-q", "main")
    (project / ".git" / "MERGE_HEAD").write_text(head(project) + "\n", encoding="utf-8")
    r = await merge(client, holder, approval)
    assert r.status_code == 409 and "middle of a Git operation" in r.json()["reason"]
    (project / ".git" / "MERGE_HEAD").unlink()
    assert not (project / "sim").exists()
    assert (await merge(client, holder, approval)).status_code == 201


async def test_a_mission_without_an_integration_branch_is_refused(
    client: httpx.AsyncClient, holder: dict[str, str], project: Path
) -> None:
    body = {"kind": "merge_main", "question": "merge M-0002?", "merge_mission": "M-0002"}
    r = await client.post("/missions/M-0002/approvals", json=body, headers=holder)
    approval = r.json()["approval"]
    await answer(client, approval)
    refused = await merge(client, holder, approval)
    assert refused.status_code == 409
    assert "no integration branch" in refused.json()["reason"]


def test_a_merge_names_the_mission_without_a_branch(project: Path) -> None:
    with pytest.raises(MainlineRefusedError) as raised:
        merge_mainline(project, "M-0042")
    assert "no integration branch" in raised.value.reason and raised.value.hint


# ---------------------------------------------------------------------------- what is told


async def test_the_result_reaches_the_chat_and_the_commander_is_woken(
    client: httpx.AsyncClient, holder: dict[str, str], kernel: Kernel
) -> None:
    approval = await ask(client, holder)
    await answer(client, approval)
    assert (await merge(client, holder, approval)).status_code == 201
    merged = events_of(kernel, EventType.MAINLINE_MERGED)[0]
    assert EventType.MAINLINE_MERGED in WAKE_TYPES and EventType.MAINLINE_MERGE_FAILED in WAKE_TYPES
    assert "M-0001" in describe_event(merged) and "main" in describe_event(merged)


async def test_a_task_of_another_mission_points_at_the_merge_main_approval(
    client: httpx.AsyncClient, holder: dict[str, str]
) -> None:
    base = {"kind": "explore", "title": "t", "objective": "o", "size": "S"}
    first = await client.post("/tasks", json={**base, "mission": "M-0001"}, headers=CONSOLE)
    assert first.status_code == 201, first.text
    mine = {**base, "mission": "M-0002", "continue_from": first.json()["task"]}
    r = await client.post("/tasks", json=mine, headers=holder)
    assert r.status_code == 409
    hint = r.json()["hint"]
    assert "merge_main" in hint and "合进主线" in hint


SKILL = ".agents/skills/orchestra-commander/SKILL.md"
CLAUDE_SKILL = ".claude/skills/orchestra-commander/SKILL.md"


def track_old_skills(project: Path) -> str:
    """Commit stale copies of two skill files, then write the shipped text over them."""
    shipped = shipped_skill_files()
    for name in (SKILL, CLAUDE_SKILL):
        commit(project, name, "old skill text\n", "chore: install skills")
    for name in (SKILL, CLAUDE_SKILL):
        (project / name).write_text(shipped[name], encoding="utf-8", newline="\n")
    return shipped[SKILL]


async def test_only_refreshed_skill_files_are_committed_first_and_the_merge_goes_on(
    client: httpx.AsyncClient, holder: dict[str, str], project: Path, kernel: Kernel
) -> None:
    shipped = track_old_skills(project)
    approval = await ask(client, holder)
    await answer(client, approval)

    r = await merge(client, holder, approval)
    assert r.status_code == 201, r.text
    receipt = MainlineMergeReceipt.model_validate(r.json())
    assert sorted(receipt.skills_committed) == [SKILL, CLAUDE_SKILL]
    assert git(project, "status", "--porcelain", "--untracked-files=no") == ""
    assert (project / "sim" / "__init__.py").is_file()
    assert (project / SKILL).read_text(encoding="utf-8") == shipped
    subjects = git(project, "log", "--format=%s", "--no-merges").splitlines()
    assert subjects[0] == "chore: refresh Orchestra skills"  # the mainline moved, so a merge commit
    assert "feat: sim package" in subjects
    merged = events_of(kernel, EventType.MAINLINE_MERGED)
    committed = cast("list[str]", merged[0].payload["skills_committed"])
    assert sorted(committed) == [SKILL, CLAUDE_SKILL]


async def test_another_changed_file_beside_the_skills_refuses_and_commits_nothing(
    client: httpx.AsyncClient, holder: dict[str, str], project: Path
) -> None:
    track_old_skills(project)
    (project / "README.md").write_text("edited\n", encoding="utf-8", newline="\n")
    before = head(project)
    approval = await ask(client, holder)
    await answer(client, approval)
    assert (await merge(client, holder, approval)).status_code == 409
    assert head(project) == before
    assert SKILL in git(project, "status", "--porcelain", "--untracked-files=no")


async def test_a_skill_file_the_user_edited_refuses_and_commits_nothing(
    client: httpx.AsyncClient, holder: dict[str, str], project: Path
) -> None:
    track_old_skills(project)
    (project / CLAUDE_SKILL).write_text("my own notes\n", encoding="utf-8", newline="\n")
    before = head(project)
    approval = await ask(client, holder)
    await answer(client, approval)
    r = await merge(client, holder, approval)
    assert r.status_code == 409 and "SKILL.md" in r.json()["reason"]
    assert head(project) == before
    assert (project / CLAUDE_SKILL).read_text(encoding="utf-8") == "my own notes\n"
