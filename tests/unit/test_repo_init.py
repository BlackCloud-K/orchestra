"""Tests for repo readiness detection and repo_init approval flow (Part 1 of T-043)."""

import asyncio
import shutil
import subprocess
from collections.abc import AsyncIterator
from datetime import UTC, datetime, timedelta
from pathlib import Path

import httpx
import pytest

from effects_support import load_policy
from orchestra.drivers.fake import Delivery, FakeDriver, Reply
from orchestra.kernel.api import create_app
from orchestra.kernel.chat import ChatCommands, ChatReporter
from orchestra.kernel.clock import ManualClock
from orchestra.kernel.commands import CommandRejectedError, Commands
from orchestra.kernel.core import Kernel
from orchestra.kernel.effects import EffectRunner
from orchestra.kernel.gitops import (
    MAX_REPO_INIT_PREVIEW,
    GitOps,
    GitOpsError,
    RepoStatus,
    check_repo_ready,
    plan_repo_init,
)
from orchestra.kernel.pending import Viewer, decide_wake, describe_event, relevant_events
from orchestra.kernel.reducers import RejectCode
from orchestra.kernel.reducers.state import TaskStatus
from orchestra.project.init import init_project
from orchestra.schemas.api import ApprovalCreated, BranchBody, StatusView
from orchestra.schemas.common import Vendor
from orchestra.schemas.events import BrainActor, EventType, UserActor
from orchestra.schemas.payloads import (
    InterruptReason,
    TaskSubmitted,
    typed_draft,
)
from orchestra.schemas.spec import (
    CheckSpec,
    ReviewPolicy,
    TaskInputs,
    TaskKind,
    TaskSize,
    TaskSpec,
)

from support import TOKEN, mission_spec, poll_until, report

PORT = 51235
BASE = f"http://127.0.0.1:{PORT}/api/v1"
AUTH = {"Authorization": f"Bearer {TOKEN}"}
MCP_HEADERS = {
    **AUTH,
    "X-Orchestra-Entry": "mcp",
    "X-Orchestra-Vendor": "claude",
    "X-Orchestra-Session": "sess-brain-1",
}
CONSOLE_HEADERS = {**AUTH, "X-Orchestra-Entry": "console"}


def _git(cwd: Path, *args: str) -> str:
    git_exe = shutil.which("git")
    assert git_exe is not None
    res = subprocess.run(  # noqa: S603
        [git_exe, *args], cwd=cwd, check=True, capture_output=True, text=True
    )
    return res.stdout


@pytest.fixture
async def kernel(tmp_path: Path, clock: ManualClock) -> AsyncIterator[Kernel]:
    init_project(tmp_path)
    async with Kernel.open(tmp_path, clock=clock) as k:
        yield k


@pytest.fixture
async def client(kernel: Kernel) -> AsyncIterator[httpx.AsyncClient]:
    commands = Commands(kernel)
    chat = ChatCommands(commands)
    reporter = ChatReporter(chat)
    kernel.subscribe(reporter.on_event)
    app = create_app(kernel, TOKEN, PORT)
    transport = httpx.ASGITransport(app=app, raise_app_exceptions=False)
    async with httpx.AsyncClient(transport=transport, base_url=BASE, headers=AUTH) as c:
        yield c


def _fake_driver(vendor: Vendor) -> FakeDriver:
    return FakeDriver(
        (),
        vendor=vendor,
        default=lambda s: Reply(
            "done",
            delivery=Delivery({"out.txt": "ok\n"}, report(s.task).model_dump(mode="json")),
        ),
    )


def _quick_task(task_id: str = "T-0001") -> TaskSpec:
    return TaskSpec(
        id=task_id,
        mission="M-0001",
        branch="B-01",
        kind=TaskKind.IMPLEMENT,
        title=f"work {task_id}",
        objective="do the thing",
        inputs=TaskInputs(),
        checks=(CheckSpec(name="ok", cmd='python -c "print(1)"', timeout_s=30),),
        size=TaskSize.S,
        review=ReviewPolicy.NONE,
    )


async def _setup_active_mission(commands: Commands) -> None:
    await commands.create_mission(mission_spec(), actor=UserActor(entry="cli"))
    await commands.create_branch(
        "M-0001", BranchBody(id="B-01", title="main"), actor=UserActor(entry="cli")
    )
    await commands.activate_mission("M-0001", actor=UserActor(entry="cli"))
    await commands.claim_seat(
        "M-0001",
        actor=BrainActor(vendor=Vendor.CLAUDE, session="sess-brain-1"),
    )


def test_check_repo_ready_states(tmp_path: Path) -> None:
    assert check_repo_ready(tmp_path) is RepoStatus.NOT_GIT_REPO
    _git(tmp_path, "init")
    assert check_repo_ready(tmp_path) is RepoStatus.NO_COMMITS
    (tmp_path / "README.md").write_text("hello\n", encoding="utf-8")
    _git(tmp_path, "add", "README.md")
    _git(
        tmp_path,
        "-c",
        "user.name=Test",
        "-c",
        "user.email=test@example.com",
        "commit",
        "-m",
        "init",
    )
    assert check_repo_ready(tmp_path) is RepoStatus.READY


def test_plan_repo_init_filters_runtime_and_credentials(tmp_path: Path) -> None:
    init_project(tmp_path)
    (tmp_path / ".orchestra" / "events.jsonl").write_text("{}\n", encoding="utf-8")
    (tmp_path / ".orchestra" / "snapshot.json").write_text("{}\n", encoding="utf-8")
    (tmp_path / ".orchestra" / "runs").mkdir(exist_ok=True)
    (tmp_path / ".orchestra" / "runs" / "log.txt").write_text("run\n", encoding="utf-8")
    brain_dir = tmp_path / ".orchestra" / "brains" / "claude"
    brain_dir.mkdir(parents=True)
    (brain_dir / "0001-r1.jsonl").write_text("{}\n", encoding="utf-8")
    (tmp_path / ".env").write_text("SECRET=1\n", encoding="utf-8")
    (tmp_path / "auth.json").write_text("{}\n", encoding="utf-8")
    (tmp_path / ".env.example").write_text("SECRET=\n", encoding="utf-8")
    for idx in range(MAX_REPO_INIT_PREVIEW + 5):
        (tmp_path / f"file_{idx:02d}.txt").write_text("ok\n", encoding="utf-8")

    plan = plan_repo_init(tmp_path)
    assert plan.will_init is True
    assert len(plan.files) == MAX_REPO_INIT_PREVIEW
    assert plan.total_files >= MAX_REPO_INIT_PREVIEW + 5
    assert ".env" not in plan.files
    assert "auth.json" not in plan.files
    assert not any(f.startswith(".orchestra/runs/") for f in plan.files)
    assert ".orchestra/events.jsonl" not in plan.files
    assert not any(f.startswith(".orchestra/brains/") for f in plan.files)
    assert any("敏感凭据文件" in w for w in plan.warnings)

    _git(tmp_path, "init")
    plan_git = plan_repo_init(tmp_path)
    assert plan_git.will_init is False
    assert ".orchestra/events.jsonl" not in plan_git.files
    assert not any(f.startswith(".orchestra/brains/") for f in plan_git.files)

    _git(tmp_path, "add", "README.md") if (tmp_path / "README.md").exists() else None
    (tmp_path / "README.md").write_text("hi\n", encoding="utf-8")
    _git(tmp_path, "add", "README.md")
    _git(
        tmp_path,
        "-c",
        "user.name=Test",
        "-c",
        "user.email=test@example.com",
        "commit",
        "-m",
        "init",
    )
    with pytest.raises(GitOpsError, match="无需初始化仓库"):
        plan_repo_init(tmp_path)


async def test_uncommitted_repo_interrupts_without_crash_and_blocks_retry(
    tmp_path: Path, clock: ManualClock
) -> None:
    _git(tmp_path, "init")
    init_project(tmp_path)
    configs = load_policy(tmp_path / "config")
    async with Kernel.open(tmp_path, clock=clock) as k:
        commands = Commands(k)
        await _setup_active_mission(commands)
        runner = EffectRunner(
            k,
            k,
            configs,
            git=GitOps(tmp_path, tmp_path / "w"),
            drivers={
                Vendor.CLAUDE: _fake_driver(Vendor.CLAUDE),
                Vendor.CODEX: _fake_driver(Vendor.CODEX),
            },
            clock=clock,
        )
        k.subscribe(runner.on_event)

        spec = _quick_task("T-0001")
        await k.emit(
            typed_draft(
                TaskSubmitted(spec=spec),
                actor=UserActor(entry="cli"),
                mission="M-0001",
                branch="B-01",
            )
        )
        await poll_until(
            lambda: k.state.tasks["T-0001"].status is TaskStatus.INTERRUPTED,
            limit=20.0,
        )
        await runner.wait_idle()

        rec = k.state.tasks["T-0001"]
        assert rec.interrupt_reason is InterruptReason.REPO_NOT_READY
        assert rec.auto_retries == 0
        assert "没有任何 Git 提交" in rec.attempt_log[-1].detail

        # Seat-holding commander is woken with the explanation
        viewer = Viewer(brain=(Vendor.CLAUDE, "sess-brain-1"))
        relevant = relevant_events(list(k.events()), k.state, viewer, "M-0001")
        decision = decide_wake(relevant, datetime.now(UTC), timedelta(seconds=30))
        assert decision.ready is True
        lines = "\n".join(describe_event(e) for e in relevant)
        assert "repo_not_ready" in lines
        assert "repo_init_request" in lines

        # Retrying while repo is still not ready is rejected with the same explanation
        with pytest.raises(CommandRejectedError) as exc_info:
            await commands.retry_task("T-0001", "try again", actor=UserActor(entry="cli"))
        assert exc_info.value.code == RejectCode.CONFLICT
        assert "没有任何 Git 提交" in exc_info.value.reason

        # Manual commit by user allows retry to succeed
        (tmp_path / "manual.txt").write_text("user commit\n", encoding="utf-8")
        _git(tmp_path, "add", "manual.txt")
        _git(
            tmp_path,
            "-c",
            "user.name=User",
            "-c",
            "user.email=user@example.com",
            "commit",
            "-m",
            "user commit",
        )
        await commands.retry_task("T-0001", "user committed", actor=UserActor(entry="cli"))
        await poll_until(
            lambda: k.state.tasks["T-0001"].status is TaskStatus.VERIFIED,
            limit=20.0,
        )
        await runner.close()


async def test_repo_init_approval_reject_and_approve_flow(  # noqa: PLR0915
    tmp_path: Path, clock: ManualClock
) -> None:
    init_project(tmp_path)
    (tmp_path / "app.py").write_text("print('hi')\n", encoding="utf-8")
    (tmp_path / ".env").write_text("TOKEN=secret\n", encoding="utf-8")
    (tmp_path / ".orchestra" / "runs").mkdir(exist_ok=True)
    (tmp_path / ".orchestra" / "runs" / "trace.log").write_text("runtime\n", encoding="utf-8")

    configs = load_policy(tmp_path / "config")
    async with Kernel.open(tmp_path, clock=clock) as k:
        commands = Commands(k)
        chat = ChatCommands(commands)
        reporter = ChatReporter(chat)
        k.subscribe(reporter.on_event)
        runner = EffectRunner(
            k,
            k,
            configs,
            git=GitOps(tmp_path, tmp_path / "w"),
            drivers={
                Vendor.CLAUDE: _fake_driver(Vendor.CLAUDE),
                Vendor.CODEX: _fake_driver(Vendor.CODEX),
            },
            clock=clock,
        )
        k.subscribe(runner.on_event)

        await _setup_active_mission(commands)
        app = create_app(k, TOKEN, PORT)
        transport = httpx.ASGITransport(app=app, raise_app_exceptions=False)
        async with httpx.AsyncClient(transport=transport, base_url=BASE, headers=AUTH) as c:
            seat_resp = await c.post("/missions/M-0001/seat:claim", headers=MCP_HEADERS)
            assert seat_resp.status_code == 200, seat_resp.text
            seat_headers = {**MCP_HEADERS, "X-Orchestra-Seat-Token": seat_resp.json()["token"]}
            spec = _quick_task("T-0001")
            await k.emit(
                typed_draft(
                    TaskSubmitted(spec=spec),
                    actor=UserActor(entry="cli"),
                    mission="M-0001",
                    branch="B-01",
                )
            )
            await poll_until(
                lambda: k.state.tasks["T-0001"].status is TaskStatus.INTERRUPTED,
                limit=20.0,
            )
            assert k.state.tasks["T-0001"].interrupt_reason is InterruptReason.REPO_NOT_READY

            # Commander requests repo_init approval
            r_req = await c.post(
                "/missions/M-0001/repo-init",
                json={"commit_message": "chore: initial commit"},
                headers=seat_headers,
            )
            assert r_req.status_code == 201, r_req.text
            created_1 = ApprovalCreated.model_validate(r_req.json())

            status = StatusView.model_validate((await c.get("/status")).json())
            assert len(status.pending_approvals) == 1
            summary = status.pending_approvals[0]
            assert summary.kind == "repo_init"
            assert summary.repo_init is not None
            assert summary.repo_init.will_init is True
            assert "app.py" in summary.repo_init.files
            assert ".env" not in summary.repo_init.files

            # A brain that is not the mission's commander cannot record the answer (T-064)
            r_brain = await c.post(
                f"/approvals/{created_1.approval}:resolve",
                json={
                    "approved": True,
                    "consent": {
                        "channel": "native",
                        "question": summary.question,
                        "answer": "yes",
                    },
                },
                headers={**MCP_HEADERS, "X-Orchestra-Session": "sess-someone-else"},
            )
            assert r_brain.status_code == 409

            # User rejects with a reason -> reason goes to chat report, task stays interrupted
            r_rej = await c.post(
                f"/approvals/{created_1.approval}:resolve",
                json={
                    "approved": False,
                    "consent": {
                        "channel": "console",
                        "question": summary.question,
                        "answer": "先让我整理一下文件",
                    },
                },
                headers=CONSOLE_HEADERS,
            )
            assert r_rej.status_code == 200, r_rej.text
            await poll_until(
                lambda: any(
                    e.type is EventType.CHAT_MESSAGE
                    and "先让我整理一下文件" in str(e.payload.get("text", ""))
                    for e in k.events()
                ),
                limit=20.0,
            )
            assert k.state.tasks["T-0001"].status is TaskStatus.INTERRUPTED
            assert check_repo_ready(tmp_path) is RepoStatus.NOT_GIT_REPO

            # Commander requests again, user approves from console
            r_req2 = await c.post(
                "/missions/M-0001/repo-init",
                json={"commit_message": "chore: initial commit"},
                headers=seat_headers,
            )
            assert r_req2.status_code == 201
            created_2 = ApprovalCreated.model_validate(r_req2.json())

            r_app = await c.post(
                f"/approvals/{created_2.approval}:resolve",
                json={
                    "approved": True,
                    "consent": {
                        "channel": "console",
                        "question": summary.question,
                        "answer": "",
                    },
                },
                headers=CONSOLE_HEADERS,
            )
            assert r_app.status_code == 200, r_app.text

            # Repo is now ready, .env and .orchestra/runs are skipped, and T-0001 verifies
            assert check_repo_ready(tmp_path) is RepoStatus.READY
            committed = (
                await asyncio.to_thread(_git, tmp_path, "ls-tree", "-r", "--name-only", "HEAD")
            ).splitlines()
            assert "app.py" in committed
            assert ".env" not in committed
            assert not any(p.startswith(".orchestra/runs") for p in committed)

            await poll_until(
                lambda: k.state.tasks["T-0001"].status is TaskStatus.VERIFIED,
                limit=20.0,
            )
        await runner.close()
