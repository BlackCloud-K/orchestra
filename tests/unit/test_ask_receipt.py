"""T-173: what a finished request hands its caller besides the answer: the files that changed
in the working directory during the run (git, read-only) and, when it did not succeed, the
recorded facts about how to go on."""

import asyncio
import contextlib
import shutil
import subprocess
from collections.abc import AsyncGenerator
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any

import pytest

from orchestra.drivers.base import ExecutionError, RateLimitError, Session, SessionSpec
from orchestra.drivers.delegate_env import delegate_env
from orchestra.drivers.fake import FakeDriver, Reply, ScriptStep
from orchestra.kernel.clock import ManualClock
from orchestra.kernel.core import Kernel
from orchestra.kernel.effects import worktree_changes
from orchestra.kernel.effects.personal_asks import AskService
from orchestra.kernel.personal_asks import (
    NoticeEntry,
    _receipt_lines,  # pyright: ignore[reportPrivateUsage] - the receipt's wording
    read_result,
)
from orchestra.schemas.common import Vendor
from orchestra.schemas.config import ConcurrencyConfig
from orchestra.schemas.events import KernelActor, UserActor
from orchestra.schemas.payloads import (
    AcceptedAsk,
    AskAccepted,
    AskFinished,
    AskProgress,
    AskStarted,
    VendorPaused,
    typed_draft,
)
from orchestra.schemas.personal import AskItem, AskReceipt, AskRequest, AskSource, AskStatus

NOW = datetime(2026, 1, 1, tzinfo=UTC)
CLI = AskSource(entry="cli")
CONC = ConcurrencyConfig(codex=2, claude=2, agy=2, total=4)
needs_git = pytest.mark.skipif(shutil.which("git") is None, reason="git is not installed")


def git(cwd: Path, *args: str) -> None:
    subprocess.run(  # noqa: S603 - test helper, fixed arguments
        ["git", "-c", "user.name=t", "-c", "user.email=t@example.com", *args],  # noqa: S607
        cwd=cwd,
        check=True,
        capture_output=True,
    )


def make_repo(root: Path) -> Path:
    repo = root / "repo"
    repo.mkdir()
    git(repo, "init", "-q")
    (repo / "tracked.txt").write_text("one\n", encoding="utf-8")
    (repo / "keep.txt").write_text("keep\n", encoding="utf-8")
    git(repo, "add", ".")
    git(repo, "commit", "-q", "-m", "init")
    return repo


class Writing(FakeDriver):
    """A fake target that changes files in its working directory when it opens."""

    def __init__(self, *steps: ScriptStep, edit: Any) -> None:
        super().__init__(steps, vendor=Vendor.CLAUDE)
        self._edit = edit

    async def open(self, spec: SessionSpec) -> Session:
        self._edit(spec.worktree)
        return await super().open(spec)


@contextlib.asynccontextmanager
async def service(tmp_path: Path, driver: FakeDriver) -> AsyncGenerator[tuple[AskService, Kernel]]:
    clock = ManualClock(NOW)
    state = tmp_path / "state"
    async with Kernel.open(state, clock=clock) as kernel:
        svc = AskService(
            kernel,
            {Vendor.CLAUDE: driver},
            state_dir=state,
            clock=clock,
            concurrency=CONC,
            env=delegate_env({"PATH": "x"}),
            default_cwd=tmp_path,
        )
        kernel.subscribe(svc.on_event)
        await svc.recover()
        runner = asyncio.create_task(svc.run())
        try:
            yield svc, kernel
        finally:
            runner.cancel()
            with contextlib.suppress(asyncio.CancelledError):
                await runner


async def run(svc: AskService, cwd: Path, source: AskSource = CLI, **extra: Any) -> AskItem:
    request = AskRequest.model_validate({"target": "claude", "prompt": "go", "cwd": str(cwd)})
    accepted = await svc.submit(request, source, **extra)
    assert await svc.wait(accepted.ids, "all", 10)
    return await svc.item(accepted.ids[0], source)


# ---------------------------------------------------------------------------- pure parts


def test_changes_are_the_paths_whose_status_differs() -> None:
    before = {"a.txt": " M", "b.txt": "??", "gone.txt": " M"}
    after = {"a.txt": " M", "b.txt": "A ", "new.txt": "??"}
    changes, total = worktree_changes.changes_between(before, after)
    assert [(c.path, c.status) for c in changes] == [
        ("b.txt", "A "),
        ("gone.txt", "--"),
        ("new.txt", "??"),
    ]
    assert total == 3


def test_a_long_list_is_cut_with_its_total() -> None:
    after = {f"f{i:04}.txt": "??" for i in range(worktree_changes.MAX_STORED + 25)}
    changes, total = worktree_changes.changes_between({}, after)
    assert len(changes) == worktree_changes.MAX_STORED
    assert total == worktree_changes.MAX_STORED + 25


def test_porcelain_z_output_is_parsed_with_renames() -> None:
    raw = b" M a b.txt\0R  new.txt\0old.txt\0?? c.txt\0"
    assert worktree_changes._parse(raw) == {  # pyright: ignore[reportPrivateUsage]
        "a b.txt": " M",
        "new.txt": "R ",
        "c.txt": "??",
    }


# ---------------------------------------------------------------------------- git looks


@needs_git
async def test_a_look_sees_changes_and_writes_nothing(tmp_path: Path) -> None:
    repo = make_repo(tmp_path)
    index = repo / ".git" / "index"
    stamp = index.stat().st_mtime_ns
    before = await worktree_changes.look(repo)
    (repo / "tracked.txt").write_text("two\n", encoding="utf-8")
    (repo / "sub").mkdir()
    (repo / "sub" / "new.txt").write_text("n\n", encoding="utf-8")
    after = await worktree_changes.look(repo)
    assert before == {}
    assert after == {"tracked.txt": " M", "sub/new.txt": "??"}
    assert index.stat().st_mtime_ns == stamp


async def test_a_folder_without_git_has_no_look(tmp_path: Path) -> None:
    assert await worktree_changes.look(tmp_path) is None
    assert await worktree_changes.look(tmp_path / "missing") is None


# ---------------------------------------------------------------------------- the service


@needs_git
async def test_a_success_in_a_git_folder_lists_the_changed_files(tmp_path: Path) -> None:
    repo = make_repo(tmp_path)
    (repo / "keep.txt").write_text("dirty before\n", encoding="utf-8")

    def edit(_cwd: Path) -> None:
        (repo / "tracked.txt").write_text("changed\n", encoding="utf-8")
        (repo / "made.txt").write_text("made\n", encoding="utf-8")

    async with service(tmp_path, Writing(Reply("done"), edit=edit)) as (svc, kernel):
        item = await run(svc, repo)
        events = "\n".join(e.model_dump_json() for e in kernel.events())
        stored = read_result(tmp_path / "state", item.id)
    assert item.status is AskStatus.SUCCEEDED
    assert item.receipt is not None
    assert item.receipt.changes is not None
    assert [(c.path, c.status) for c in item.receipt.changes] == [
        ("made.txt", "??"),
        ("tracked.txt", " M"),
    ]
    assert item.receipt.changes_total == 2
    assert item.receipt.changes_note is not None
    assert "during the run" in item.receipt.changes_note
    assert "other" in item.receipt.changes_note or "anything else" in item.receipt.changes_note
    assert item.receipt.continuation is None
    assert stored is not None
    assert stored.changes_total == 2
    assert "made.txt" not in events
    assert "tracked.txt" not in events


async def test_a_success_outside_git_has_no_receipt(tmp_path: Path) -> None:
    work = tmp_path / "plain"
    work.mkdir()
    async with service(tmp_path, FakeDriver((Reply("done"),), vendor=Vendor.CLAUDE)) as (svc, _k):
        item = await run(svc, work)
    assert item.status is AskStatus.SUCCEEDED
    assert item.receipt is None
    assert item.model_dump(exclude_none=True).get("receipt") is None


@needs_git
async def test_a_failed_request_says_how_to_continue_and_keeps_what_changed(
    tmp_path: Path,
) -> None:
    repo = make_repo(tmp_path)

    def edit(_cwd: Path) -> None:
        (repo / "half.txt").write_text("half\n", encoding="utf-8")

    driver = Writing(ExecutionError(category="fatal", raw="boom"), edit=edit)
    async with service(tmp_path, driver) as (svc, _k):
        item = await run(svc, repo)
    assert item.status is AskStatus.FAILED
    receipt = item.receipt
    assert receipt is not None
    assert receipt.can_continue is True
    assert receipt.continuation is not None
    assert f"continue_from: {item.id}" in receipt.continuation
    assert receipt.steps == 0
    assert receipt.changes_total == 1
    assert receipt.resumes_at is None


async def test_an_interrupted_request_says_why_it_cannot_continue(tmp_path: Path) -> None:
    state = tmp_path / "state"
    async with Kernel.open(state, clock=ManualClock(NOW)) as kernel:
        accepted = AskAccepted(
            request_key="k",
            source=CLI,
            input_hash="0" * 64,
            items=(AcceptedAsk(id="Q-001", target=Vendor.CLAUDE),),
            at=NOW,
        )
        await kernel.emit(typed_draft(accepted, actor=UserActor(entry="cli")))
        await kernel.emit(typed_draft(AskStarted(id="Q-001", at=NOW), actor=KernelActor()))
        progress = AskProgress(id="Q-001", session="s", pid=None, pid_token=None)
        await kernel.emit(typed_draft(progress, actor=KernelActor()))
    ask_id = "Q-001"
    async with service(tmp_path, FakeDriver((), vendor=Vendor.CLAUDE)) as (svc, _k):
        await asyncio.sleep(0.05)
        item = await svc.item(ask_id, CLI)
    assert item.status is AskStatus.INTERRUPTED
    assert item.receipt is not None
    assert item.receipt.can_continue is False
    assert item.receipt.continuation is not None
    assert "unknown" in item.receipt.continuation
    assert item.receipt.changes is None


async def test_the_quota_resume_time_comes_from_known_state_only(tmp_path: Path) -> None:
    driver = FakeDriver((ExecutionError(category="fatal", raw="boom"),), vendor=Vendor.CLAUDE)
    async with service(tmp_path, driver) as (svc, kernel):
        work = tmp_path / "w"
        work.mkdir()
        item = await run(svc, work)
        assert item.receipt is not None
        assert item.receipt.resumes_at is None
        until = NOW + timedelta(hours=2)
        pause = VendorPaused(vendor=Vendor.CLAUDE, until=until, resume_at=until)
        await kernel.emit(typed_draft(pause, actor=KernelActor()))
        later = await svc.item(item.id, CLI)
    assert later.receipt is not None
    assert later.receipt.resumes_at == until


async def test_the_driver_reported_reset_time_reaches_the_receipt(tmp_path: Path) -> None:
    """T-186: "Resets in 12m10s." read by the driver is kept with the request, even when the
    quota pool has no record."""
    reset = NOW + timedelta(minutes=12, seconds=10)
    driver = FakeDriver(
        (RateLimitError(resets_at=reset, raw="Resets in 12m10s."),), vendor=Vendor.CLAUDE
    )
    async with service(tmp_path, driver) as (svc, kernel):
        work = tmp_path / "w"
        work.mkdir()
        item = await run(svc, work)
        assert kernel.state.asks[item.id].resumes_at == reset
    assert item.receipt is not None
    assert item.receipt.can_continue is True
    assert item.receipt.resumes_at == reset


async def test_the_later_of_the_reported_and_the_pool_time_wins(tmp_path: Path) -> None:
    reset = NOW + timedelta(minutes=12)
    pool_until = NOW + timedelta(hours=1)
    driver = FakeDriver((RateLimitError(resets_at=reset, raw="limit"),), vendor=Vendor.CLAUDE)
    async with service(tmp_path, driver) as (svc, kernel):
        work = tmp_path / "w"
        work.mkdir()
        item = await run(svc, work)
        pause = VendorPaused(vendor=Vendor.CLAUDE, until=pool_until, resume_at=pool_until)
        await kernel.emit(typed_draft(pause, actor=KernelActor()))
        later = await svc.item(item.id, CLI)
    assert later.receipt is not None
    assert later.receipt.resumes_at == pool_until


async def test_a_reset_time_already_past_is_not_reported(tmp_path: Path) -> None:
    driver = FakeDriver(
        (RateLimitError(resets_at=NOW - timedelta(minutes=1), raw="limit"),),
        vendor=Vendor.CLAUDE,
    )
    async with service(tmp_path, driver) as (svc, _k):
        work = tmp_path / "w"
        work.mkdir()
        item = await run(svc, work)
    assert item.receipt is not None
    assert item.receipt.resumes_at is None


async def test_an_ask_finished_without_a_reset_time_replays_unchanged(tmp_path: Path) -> None:
    """Old logs have no ``resumes_at``: the field reads as unset."""
    async with Kernel.open(tmp_path / "state", clock=ManualClock(NOW)) as kernel:
        accepted = AskAccepted(
            request_key="k",
            source=CLI,
            input_hash="0" * 64,
            items=(AcceptedAsk(id="Q-001", target=Vendor.CLAUDE),),
            at=NOW,
        )
        await kernel.emit(typed_draft(accepted, actor=UserActor(entry="cli")))
        await kernel.emit(typed_draft(AskStarted(id="Q-001", at=NOW), actor=KernelActor()))
        done = AskFinished(id="Q-001", status=AskStatus.FAILED, at=NOW)
        assert done.resumes_at is None
        await kernel.emit(typed_draft(done, actor=KernelActor()))
        assert kernel.state.asks["Q-001"].resumes_at is None


@needs_git
async def test_the_notice_names_the_changed_files_and_whether_to_continue(
    tmp_path: Path,
) -> None:
    repo = make_repo(tmp_path)

    def edit(_cwd: Path) -> None:
        (repo / "made.txt").write_text("made\n", encoding="utf-8")

    source = AskSource(entry="mcp", vendor=Vendor.CLAUDE, session="s-1")
    driver = Writing(Reply("a longer answer " * 5), edit=edit)
    async with service(tmp_path, driver) as (svc, _k):
        item = await run(svc, repo, source, host_cwd=str(repo))
        working = await svc.claim(source, "working")
        ended = await svc.claim(source, "turn_end")
    assert item.receipt is not None
    assert "1 file(s) changed in the working directory" in working.text
    assert "made.txt [??]" in ended.text
    assert "Changed in the working directory during the run (1)" in ended.text


def test_the_steps_line_says_they_are_tool_calls_not_task_steps() -> None:
    entry = NoticeEntry(
        record=None,  # type: ignore[arg-type]  # pyright: ignore[reportArgumentType] - unused here
        request=None,
        result=None,
        receipt=AskReceipt(steps=7),
    )
    (line,) = _receipt_lines(entry)
    assert "7" in line and "Tool calls" in line and "not steps of the task" in line
