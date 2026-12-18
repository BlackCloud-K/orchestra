"""T-093: the personal request queue and executor on fake drivers (COOP-08/17/22/23)."""

import asyncio
import contextlib
from collections.abc import AsyncGenerator, Mapping
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any

import pytest

from orchestra.drivers.base import Driver, ExecutionError
from orchestra.drivers.delegate_env import DELEGATED_ENV, delegate_env
from orchestra.drivers.fake import BadModel, FakeDriver, Hang, Reply, ScriptStep, ToolAction
from orchestra.kernel.clock import ManualClock
from orchestra.kernel.config import load_configs, save_ask_defaults
from orchestra.kernel.core import Kernel
from orchestra.kernel.effects.personal_asks import AskService
from orchestra.kernel.model_directory import ModelDirectory
from orchestra.kernel.personal_asks import AskError, read_request
from orchestra.schemas.common import Vendor
from orchestra.schemas.config import ConcurrencyConfig
from orchestra.schemas.events import EventType, KernelActor, UserActor
from orchestra.schemas.payloads import (
    AcceptedAsk,
    AskAccepted,
    AskProgress,
    AskStarted,
    VendorPaused,
    typed_draft,
)
from orchestra.schemas.personal import (
    AskDefaults,
    AskRequest,
    AskSource,
    AskStatus,
    DefaultModelChoice,
    DeniedAction,
)

from support import poll_until, write_default_configs

CONC = ConcurrencyConfig(codex=2, claude=2, agy=2, total=4)
CLI = AskSource(entry="cli")
SENTINEL = "SENTINEL-7f3a-secret-text"
NOW = datetime(2026, 1, 1, tzinfo=UTC)


def mcp(session: str | None, vendor: Vendor = Vendor.CLAUDE) -> AskSource:
    return AskSource(entry="mcp", vendor=vendor, session=session)


def fake(vendor: Vendor, *steps: ScriptStep) -> FakeDriver:
    return FakeDriver(steps, vendor=vendor)


@contextlib.asynccontextmanager
async def service(
    tmp_path: Path,
    drivers: Mapping[Vendor, Driver],
    *,
    concurrency: ConcurrencyConfig = CONC,
    **kwargs: Any,
) -> AsyncGenerator[tuple[AskService, Kernel]]:
    clock = kwargs.pop("clock", ManualClock(NOW))
    cancel_grace = kwargs.pop("cancel_grace", 2.0)
    state = tmp_path / "state"
    async with Kernel.open(state, clock=clock) as kernel:
        svc = AskService(
            kernel,
            drivers,
            state_dir=state,
            clock=clock,
            concurrency=concurrency,
            env=delegate_env({"PATH": "x", "ORCHESTRA_TASK_TOKEN": "t"}),
            default_cwd=tmp_path,
            cancel_grace=cancel_grace,
            **kwargs,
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


def ask(target: str = "codex", prompt: str = "hello", **kwargs: Any) -> AskRequest:
    return AskRequest.model_validate({"target": target, "prompt": prompt, **kwargs})


def event_text(kernel: Kernel) -> str:
    return "\n".join(e.model_dump_json() for e in kernel.events())


def finished_count(kernel: Kernel, ask_id: str) -> int:
    return sum(
        1
        for e in kernel.events()
        if e.type is EventType.ASK_FINISHED and e.payload.get("id") == ask_id
    )


async def test_one_target_answers_with_the_observed_model(tmp_path: Path) -> None:
    driver = fake(Vendor.CODEX, Reply("the answer", model="gpt-x"))
    async with service(tmp_path, {Vendor.CODEX: driver}) as (svc, kernel):
        accepted = await svc.submit(ask(prompt=SENTINEL), CLI)
        assert accepted.fresh
        assert await svc.wait(accepted.ids, "all", 5)
        item = await svc.item(accepted.ids[0], CLI)
        text = event_text(kernel)
    assert item.status is AskStatus.SUCCEEDED
    assert item.answer == "the answer"
    assert item.model.observed == "gpt-x"
    assert item.model.requested is None
    assert item.model.resolved is None
    (opened,) = [c.spec for c in driver.calls if c.method == "open"]
    assert opened is not None
    assert opened.task == accepted.ids[0]
    assert opened.model == ""
    assert opened.env[DELEGATED_ENV] == "1"
    assert "ORCHESTRA_TASK_TOKEN" not in opened.env
    assert opened.worktree == tmp_path
    assert SENTINEL not in text
    assert "the answer" not in text
    assert str(tmp_path) not in text.replace("\\\\", "\\")


async def test_two_targets_wait_for_any_or_all(tmp_path: Path) -> None:
    drivers: dict[Vendor, Driver] = {
        Vendor.CODEX: fake(Vendor.CODEX, Reply("codex says")),
        Vendor.CLAUDE: fake(Vendor.CLAUDE, Hang()),
    }
    request = AskRequest(targets=(Vendor.CODEX, Vendor.CLAUDE), prompt="compare")
    async with service(tmp_path, drivers) as (svc, kernel):
        accepted = await svc.submit(request, CLI)
        assert len(accepted.ids) == 2
        assert await svc.wait(accepted.ids, "any", 5)
        assert not await svc.wait(accepted.ids, "all", 0.2)
        first, second = [await svc.item(i, CLI) for i in accepted.ids]
        assert first.status is AskStatus.SUCCEEDED
        assert second.status is AskStatus.RUNNING
        assert second.hint is not None
        assert "orchestra ask get" in second.hint
        assert kernel.state.asks[accepted.ids[1]].status is AskStatus.RUNNING


async def test_wait_zero_returns_the_id_at_once(tmp_path: Path) -> None:
    async with service(tmp_path, {Vendor.CODEX: fake(Vendor.CODEX, Hang())}) as (svc, _k):
        accepted = await svc.submit(ask(wait_seconds=0), CLI)
        assert not await svc.wait(accepted.ids, "all", 0)
        item = await svc.item(accepted.ids[0], CLI)
    assert item.status in (AskStatus.QUEUED, AskStatus.RUNNING)


async def test_a_retried_key_dispatches_once_and_another_input_is_refused(
    tmp_path: Path,
) -> None:
    driver = fake(Vendor.CODEX, Reply("once"))
    async with service(tmp_path, {Vendor.CODEX: driver}) as (svc, kernel):
        first = await svc.submit(ask(request_key="k-1"), CLI)
        again = await svc.submit(ask(request_key="k-1", wait_seconds=3), CLI)
        assert again.ids == first.ids
        assert not again.fresh
        with pytest.raises(AskError) as refused:
            await svc.submit(ask(prompt="other", request_key="k-1"), CLI)
        assert refused.value.status == 409
        assert refused.value.code == "request_key_conflict"
        other_session = await svc.submit(ask(request_key="k-1"), mcp("s-2"), host_cwd=str(tmp_path))
        assert other_session.ids != first.ids
        assert await svc.wait((*first.ids, *other_session.ids), "all", 5)
        accepted = [e for e in kernel.events() if e.type is EventType.ASK_ACCEPTED]
    assert len(accepted) == 2
    assert [c.method for c in driver.calls].count("open") == 2


async def test_a_submission_without_key_gets_one(tmp_path: Path) -> None:
    async with service(tmp_path, {Vendor.CODEX: fake(Vendor.CODEX, Reply("x"))}) as (svc, _k):
        accepted = await svc.submit(ask(), CLI)
    assert accepted.request_key.startswith("auto-")


async def test_a_refusal_with_an_answer_is_a_success_with_the_record(tmp_path: Path) -> None:
    denied = (DeniedAction(action=f"command: curl {SENTINEL}", reason="needs a permission"),)
    driver = fake(Vendor.CLAUDE, Reply("done anyway", denied=denied))
    async with service(tmp_path, {Vendor.CLAUDE: driver}) as (svc, kernel):
        accepted = await svc.submit(ask("claude"), CLI)
        assert await svc.wait(accepted.ids, "all", 5)
        item = await svc.item(accepted.ids[0], CLI)
        record = kernel.state.asks[accepted.ids[0]]
        text = event_text(kernel)
    assert item.status is AskStatus.SUCCEEDED
    # A Claude refusal does not say whether a rule denied it: read as a rule's (T-106).
    assert item.denied_actions == tuple(d.model_copy(update={"kind": "policy"}) for d in denied)
    assert [(d.action, d.kind) for d in record.denied] == [("command", "policy")]
    assert SENTINEL not in text


@pytest.mark.parametrize(
    ("reply", "status", "words"),
    [
        (
            Reply("", denied=(DeniedAction(action="run_command: x"),), steps=("notes",)),
            AskStatus.PARTIAL,
            "refused",
        ),
        (
            Reply(
                "",
                denied=(DeniedAction(action="file change: a"),),
                steps=(ToolAction("edit", "a"),),
            ),
            AskStatus.PARTIAL,
            "refused",
        ),
        (Reply("", denied=(DeniedAction(action="run_command: x"),)), AskStatus.FAILED, "refused"),
        (Reply("   "), AskStatus.FAILED, "empty answer"),
        (BadModel(), AskStatus.FAILED, "refused 'gpt-nope'"),
        (ExecutionError(category="fatal", raw="boom"), AskStatus.FAILED, "error"),
    ],
)
async def test_outcomes_are_judged_apart_from_refusals(
    tmp_path: Path, reply: ScriptStep, status: AskStatus, words: str
) -> None:
    # After a refusal agy gets one follow-up in its session (T-106); here it ends silent too.
    driver = fake(Vendor.AGY, reply, Reply(""))
    async with service(tmp_path, {Vendor.AGY: driver}) as (svc, _k):
        accepted = await svc.submit(ask("agy", model="gpt-nope"), CLI)
        assert await svc.wait(accepted.ids, "all", 5)
        item = await svc.item(accepted.ids[0], CLI)
    assert item.status is status
    assert item.reason is not None
    assert words in item.reason
    assert item.answer is None
    assert item.model.requested == "gpt-nope"


async def test_cancelling_a_wait_leaves_the_request_running(tmp_path: Path) -> None:
    async with service(tmp_path, {Vendor.CODEX: fake(Vendor.CODEX, Hang())}) as (svc, kernel):
        accepted = await svc.submit(ask(), CLI)
        waiter = asyncio.create_task(svc.wait(accepted.ids, "all", 30))
        await asyncio.sleep(0.05)
        waiter.cancel()
        with contextlib.suppress(asyncio.CancelledError):
            await waiter
        await poll_until(lambda: kernel.state.asks[accepted.ids[0]].status is AskStatus.RUNNING)
        assert kernel.state.asks[accepted.ids[0]].status is AskStatus.RUNNING


async def test_cancel_stops_a_running_request_and_deletes_nothing(tmp_path: Path) -> None:
    kept = tmp_path / "work.txt"
    kept.write_text("draft", encoding="utf-8")
    driver = fake(Vendor.CODEX, Hang())
    async with service(tmp_path, {Vendor.CODEX: driver}) as (svc, kernel):
        accepted = await svc.submit(ask(), CLI)
        ask_id = accepted.ids[0]
        await poll_until(
            lambda: (
                kernel.state.asks[ask_id].status is AskStatus.RUNNING
                and any(c.method == "send" for c in driver.calls)
            )
        )
        answer = await svc.cancel(ask_id, CLI)
        assert not answer.cancelled
        assert answer.note is not None
        assert await svc.wait(accepted.ids, "all", 5)
        item = await svc.item(ask_id, CLI)
        again = await svc.cancel(ask_id, CLI)
        assert finished_count(kernel, ask_id) == 1
    assert item.status is AskStatus.CANCELLED
    assert kept.read_text(encoding="utf-8") == "draft"
    assert "interrupt" in [c.method for c in driver.calls]
    assert not again.cancelled
    assert again.item.status is AskStatus.CANCELLED


async def test_cancel_ends_a_queued_request_before_it_starts(tmp_path: Path) -> None:
    driver = fake(Vendor.CODEX, Hang(), Reply("never"))
    one = ConcurrencyConfig(codex=1, claude=1, agy=1, total=1)
    async with service(tmp_path, {Vendor.CODEX: driver}, concurrency=one) as (svc, kernel):
        await svc.submit(ask(prompt="a"), CLI)
        second = await svc.submit(ask(prompt="b"), CLI)
        await poll_until(lambda: [c.method for c in driver.calls].count("send") == 1)
        assert kernel.state.asks[second.ids[0]].status is AskStatus.QUEUED
        answer = await svc.cancel(second.ids[0], CLI)
    assert answer.cancelled
    assert answer.item.status is AskStatus.CANCELLED
    assert [c.method for c in driver.calls].count("open") == 1


async def test_a_paused_vendor_keeps_its_request_queued_with_the_reason(tmp_path: Path) -> None:
    driver = fake(Vendor.CODEX, Reply("later"))
    clock = ManualClock(NOW)
    async with service(tmp_path, {Vendor.CODEX: driver}, clock=clock) as (svc, kernel):
        until = NOW + timedelta(hours=1)
        pause = VendorPaused(vendor=Vendor.CODEX, until=until, resume_at=until)
        await kernel.emit(typed_draft(pause, actor=KernelActor()))
        accepted = await svc.submit(ask(), CLI)
        await asyncio.sleep(0.05)
        item = await svc.item(accepted.ids[0], CLI)
    assert item.status is AskStatus.QUEUED
    assert item.reason is not None
    assert "paused" in item.reason
    assert [c.method for c in driver.calls].count("open") == 0


async def test_mcp_sessions_see_only_their_own_requests(tmp_path: Path) -> None:
    drivers: dict[Vendor, Driver] = {
        Vendor.CODEX: fake(Vendor.CODEX, Reply("a")),
        Vendor.AGY: fake(Vendor.AGY, Reply("b")),
    }
    async with service(tmp_path, drivers) as (svc, _k):
        here = str(tmp_path)  # the MCP proxy's directory (T-106)
        mine = await svc.submit(ask(prompt="a"), mcp("s-1"), host_cwd=here)
        theirs = await svc.submit(ask("agy", prompt="b"), mcp("s-2"), host_cwd=here)
        assert await svc.wait((*mine.ids, *theirs.ids), "all", 5)
        assert (await svc.item(mine.ids[0], mcp("s-1"))).answer == "a"
        for viewer in (mcp("s-2"), mcp(None), mcp("s-1", Vendor.CODEX)):
            with pytest.raises(AskError) as hidden:
                await svc.item(mine.ids[0], viewer)
            assert hidden.value.status == 404
        with pytest.raises(AskError) as unknown:
            await svc.cancel(mine.ids[0], mcp(None))
        assert "orchestra ask get" in unknown.value.hint
        assert [i.id for i in svc.list(mcp("s-1")).items] == list(mine.ids)
        assert svc.list(mcp(None)).items == ()
        everything = svc.list(CLI).items
        assert [i.id for i in everything] == [*theirs.ids, *mine.ids]
        assert (await svc.item(theirs.ids[0], CLI)).answer == "b"


async def test_a_bad_cwd_is_refused(tmp_path: Path) -> None:
    async with service(tmp_path, {Vendor.CODEX: fake(Vendor.CODEX)}) as (svc, kernel):
        with pytest.raises(AskError) as refused:
            await svc.submit(ask(cwd=str(tmp_path / "missing")), CLI)
        assert refused.value.status == 422
        assert kernel.state.asks == {}


async def _seed_running(kernel: Kernel, *, pid: int, token: int) -> str:
    accepted = AskAccepted(
        request_key="k",
        source=CLI,
        input_hash="0" * 64,
        items=(AcceptedAsk(id="Q-001", target=Vendor.CODEX),),
        at=NOW,
    )
    await kernel.emit(typed_draft(accepted, actor=UserActor(entry="cli")))
    await kernel.emit(typed_draft(AskStarted(id="Q-001", at=NOW), actor=KernelActor()))
    progress = AskProgress(id="Q-001", session="s", pid=pid, pid_token=token)
    await kernel.emit(typed_draft(progress, actor=KernelActor()))
    return "Q-001"


@pytest.mark.parametrize(("now_token", "killed"), [(99, [4242]), (100, []), (None, [])])
async def test_a_restart_interrupts_running_requests_without_redispatch(
    tmp_path: Path, now_token: int | None, killed: list[int]
) -> None:
    state = tmp_path / "state"
    async with Kernel.open(state, clock=ManualClock(NOW)) as kernel:
        await _seed_running(kernel, pid=4242, token=99)
    kills: list[int] = []
    driver = fake(Vendor.CODEX, Reply("must not run"))
    async with service(
        tmp_path,
        {Vendor.CODEX: driver},
        start_token=lambda _pid=0: now_token,
        kill=kills.append,
    ) as (svc, kernel):
        await asyncio.sleep(0.05)
        item = await svc.item("Q-001", CLI)
        assert finished_count(kernel, "Q-001") == 1
    assert item.status is AskStatus.INTERRUPTED
    assert item.reason is not None
    assert "not dispatched again" in item.reason
    assert kills == killed
    assert driver.calls == []


async def test_a_queued_request_found_at_restart_runs_once(tmp_path: Path) -> None:
    driver = fake(Vendor.CODEX, Hang())
    paused_clock = ManualClock(NOW)
    async with service(tmp_path, {Vendor.CODEX: driver}, clock=paused_clock) as (svc, kernel):
        until = NOW + timedelta(hours=1)
        pause = VendorPaused(vendor=Vendor.CODEX, until=until, resume_at=until)
        await kernel.emit(typed_draft(pause, actor=KernelActor()))
        accepted = await svc.submit(ask(prompt="queued"), CLI)
    assert read_request(tmp_path / "state", accepted.ids[0]) is not None
    later = fake(Vendor.CODEX, Reply("ran after restart"))
    after = ManualClock(NOW + timedelta(hours=2))
    async with service(tmp_path, {Vendor.CODEX: later}, clock=after) as (svc, _kernel):
        assert await svc.wait(accepted.ids, "all", 5)
        item = await svc.item(accepted.ids[0], CLI)
    assert item.status is AskStatus.SUCCEEDED
    assert item.answer == "ran after restart"
    assert [c.method for c in driver.calls].count("open") == 0


async def test_cancelled_submit_during_write_cannot_overwrite_next_request(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    import threading  # noqa: PLC0415

    import orchestra.kernel.effects.personal_asks as mod  # noqa: PLC0415

    cwd_old = tmp_path / "old-dir"
    cwd_new = tmp_path / "new-dir"
    cwd_old.mkdir()
    cwd_new.mkdir()

    driver = fake(Vendor.CODEX, Reply("ok"))
    entered = threading.Event()
    hold = threading.Event()
    finished = threading.Event()
    sent: list[tuple[str, Path | None]] = []

    orig_write = mod.write_request
    orig_read = mod.read_request
    orig_send = driver.send

    def blocked_write(state_dir: Path, ask_id: str, data: Any) -> None:
        if data.prompt == "old":
            entered.set()
            assert hold.wait(5)
        orig_write(state_dir, ask_id, data)
        if data.prompt == "old":
            finished.set()

    def late_read(state_dir: Path, ask_id: str) -> Any:
        if entered.is_set():
            assert finished.wait(5)
        return orig_read(state_dir, ask_id)

    async def record_send(session: Any, inp: Any) -> Any:
        sent.append((inp.text, None))
        return await orig_send(session, inp)

    monkeypatch.setattr(mod, "write_request", blocked_write)
    monkeypatch.setattr(mod, "read_request", late_read)
    monkeypatch.setattr(driver, "send", record_send)

    async with service(tmp_path, {Vendor.CODEX: driver}) as (svc, _kernel):
        task = asyncio.create_task(
            svc.submit(ask(prompt="old", request_key="old", cwd=str(cwd_old)), CLI)
        )
        assert await asyncio.to_thread(entered.wait, 5)
        task.cancel()
        await asyncio.sleep(0)
        if not task.done():
            hold.set()
        with contextlib.suppress(asyncio.CancelledError):
            await task
        accepted = await svc.submit(ask(prompt="new", request_key="new", cwd=str(cwd_new)), CLI)
        hold.set()
        assert await svc.wait(accepted.ids, "all", 5)
        item = await svc.item(accepted.ids[0], CLI)

    opened = [c.spec for c in driver.calls if c.method == "open"]
    assert item.status is AskStatus.SUCCEEDED
    assert [text for text, _ in sent] == ["new"]
    assert [spec.worktree for spec in opened if spec is not None] == [cwd_new]


async def test_cancelled_dual_target_submit_during_write_cannot_overwrite_next_request(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    import threading  # noqa: PLC0415

    import orchestra.kernel.effects.personal_asks as mod  # noqa: PLC0415

    cwd_old = tmp_path / "old-dir"
    cwd_new = tmp_path / "new-dir"
    cwd_old.mkdir()
    cwd_new.mkdir()

    codex = fake(Vendor.CODEX, Reply("ok-codex"))
    claude = fake(Vendor.CLAUDE, Reply("ok-claude"))
    entered = threading.Event()
    hold = threading.Event()
    finished = threading.Event()
    sent: dict[str, tuple[str, Path | None]] = {}

    orig_write = mod.write_request
    orig_read = mod.read_request

    def blocked_write(state_dir: Path, ask_id: str, data: Any) -> None:
        if data.prompt == "old" and ask_id == "Q-002":
            entered.set()
            assert hold.wait(5)
        orig_write(state_dir, ask_id, data)
        if data.prompt == "old" and ask_id == "Q-002":
            finished.set()

    def late_read(state_dir: Path, ask_id: str) -> Any:
        if entered.is_set() and ask_id == "Q-002":
            assert finished.wait(5)
        return orig_read(state_dir, ask_id)

    async def record(name: str, orig: Any) -> Any:
        async def _send(session: Any, inp: Any) -> Any:
            sent[name] = (inp.text, None)
            return await orig(session, inp)

        return _send

    monkeypatch.setattr(mod, "write_request", blocked_write)
    monkeypatch.setattr(mod, "read_request", late_read)
    monkeypatch.setattr(codex, "send", await record("codex", codex.send))
    monkeypatch.setattr(claude, "send", await record("claude", claude.send))

    async with service(tmp_path, {Vendor.CODEX: codex, Vendor.CLAUDE: claude}) as (svc, _kernel):
        req_old = AskRequest.model_validate(
            {
                "targets": ["codex", "claude"],
                "prompt": "old",
                "request_key": "old",
                "cwd": str(cwd_old),
            }
        )
        task = asyncio.create_task(svc.submit(req_old, CLI))
        assert await asyncio.to_thread(entered.wait, 5)
        task.cancel()
        await asyncio.sleep(0)
        if not task.done():
            hold.set()
        with contextlib.suppress(asyncio.CancelledError):
            await task
        req_new = AskRequest.model_validate(
            {
                "targets": ["codex", "claude"],
                "prompt": "new",
                "request_key": "new",
                "cwd": str(cwd_new),
            }
        )
        accepted = await svc.submit(req_new, CLI)
        hold.set()
        assert await svc.wait(accepted.ids, "all", 5)

    assert accepted.ids == ("Q-001", "Q-002")
    assert sent == {"codex": ("new", None), "claude": ("new", None)}
    for drv in (codex, claude):
        assert [c.spec.worktree for c in drv.calls if c.method == "open" and c.spec] == [cwd_new]


async def test_write_failure_and_commit_failure_leave_subsequent_submits_reliable(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    import orchestra.kernel.effects.personal_asks as mod  # noqa: PLC0415

    driver = fake(Vendor.CODEX, Reply("ok"))
    sent: list[str] = []
    orig_write = mod.write_request
    orig_send = driver.send
    fail_write = True

    def flaky_write(state_dir: Path, ask_id: str, data: Any) -> None:
        nonlocal fail_write
        if fail_write:
            fail_write = False
            raise OSError("disk full")
        orig_write(state_dir, ask_id, data)

    async def record_send(session: Any, inp: Any) -> Any:
        sent.append(inp.text)
        return await orig_send(session, inp)

    monkeypatch.setattr(mod, "write_request", flaky_write)
    monkeypatch.setattr(driver, "send", record_send)

    async with service(tmp_path, {Vendor.CODEX: driver}) as (svc, kernel):
        with pytest.raises(OSError, match="disk full"):
            await svc.submit(ask(prompt="fail-write", request_key="k1"), CLI)

        orig_emit = kernel.emit
        fail_emit = True

        async def flaky_emit(draft: Any) -> Any:
            nonlocal fail_emit
            if fail_emit:
                fail_emit = False
                raise RuntimeError("emit failed")
            return await orig_emit(draft)

        monkeypatch.setattr(kernel, "emit", flaky_emit)
        with pytest.raises(RuntimeError, match="emit failed"):
            await svc.submit(ask(prompt="fail-commit", request_key="k2"), CLI)

        accepted = await svc.submit(ask(prompt="good", request_key="k3"), CLI)
        assert await svc.wait(accepted.ids, "all", 5)

    assert accepted.ids == ("Q-001",)
    assert sent == ["good"]


async def test_idempotent_retry_succeeds_after_cwd_removed_and_conflicts_on_different_input(
    tmp_path: Path,
) -> None:
    work = tmp_path / "ephemeral"
    work.mkdir()
    driver = fake(Vendor.CODEX, Reply("done"))
    async with service(tmp_path, {Vendor.CODEX: driver}) as (svc, _kernel):
        first = await svc.submit(ask(prompt="hi", request_key="k-dir", cwd=str(work)), CLI)
        assert await svc.wait(first.ids, "all", 5)
        work.rmdir()

        retried = await svc.submit(ask(prompt="hi", request_key="k-dir", cwd=str(work)), CLI)
        assert not retried.fresh
        assert retried.ids == first.ids

        with pytest.raises(AskError) as conflict:
            await svc.submit(ask(prompt="other", request_key="k-dir", cwd=str(work)), CLI)
        assert conflict.value.status == 409
        assert conflict.value.code == "request_key_conflict"


async def test_cancel_during_open_never_calls_send_and_cancels_cleanly(tmp_path: Path) -> None:
    driver = fake(Vendor.CODEX, Reply("must not run"))
    entered = asyncio.Event()
    release = asyncio.Event()
    orig_open = driver.open

    async def blocked_open(spec: Any) -> Any:
        entered.set()
        await release.wait()
        return await orig_open(spec)

    driver.open = blocked_open  # type: ignore[method-assign]
    async with service(tmp_path, {Vendor.CODEX: driver}) as (svc, kernel):
        accepted = await svc.submit(ask(), CLI)
        await entered.wait()
        await svc.cancel(accepted.ids[0], CLI)
        release.set()
        assert await svc.wait(accepted.ids, "all", 5)
        item = await svc.item(accepted.ids[0], CLI)
        assert finished_count(kernel, accepted.ids[0]) == 1

    methods = [c.method for c in driver.calls]
    assert "send" not in methods
    assert item.status is AskStatus.CANCELLED


async def test_cancelled_cancel_request_still_signals_running_task(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    driver = fake(Vendor.CODEX, Hang())
    sent = asyncio.Event()
    orig_send = driver.send

    async def mark_sent(session: Any, inp: Any) -> Any:
        sent.set()
        return await orig_send(session, inp)

    monkeypatch.setattr(driver, "send", mark_sent)
    async with service(tmp_path, {Vendor.CODEX: driver}) as (svc, kernel):
        accepted = await svc.submit(ask(), CLI)
        await sent.wait()
        orig_emit = kernel.emit
        cancel_task: asyncio.Task[Any] | None = None

        async def cancel_caller_after_commit(draft: Any) -> Any:
            event = await orig_emit(draft)
            if event.type is EventType.ASK_CANCEL_REQUESTED and cancel_task is not None:
                cancel_task.cancel()
            return event

        monkeypatch.setattr(kernel, "emit", cancel_caller_after_commit)
        cancel_task = asyncio.create_task(svc.cancel(accepted.ids[0], CLI))
        with contextlib.suppress(asyncio.CancelledError):
            await cancel_task
        assert await svc.wait(accepted.ids, "all", 5)
        item = await svc.item(accepted.ids[0], CLI)

    assert "interrupt" in [c.method for c in driver.calls]
    assert item.status is AskStatus.CANCELLED


async def test_max_runtime_applies_to_open_and_send_phases(tmp_path: Path) -> None:
    open_hang = fake(Vendor.CODEX, Reply("ok"))

    async def forever_open(_spec: Any) -> Any:
        await asyncio.Event().wait()

    open_hang.open = forever_open  # type: ignore[method-assign]
    async with service(
        tmp_path, {Vendor.CODEX: open_hang}, max_runtime=timedelta(seconds=0.05)
    ) as (svc, _kernel):
        a = await svc.submit(ask(), CLI)
        assert await svc.wait(a.ids, "all", 2)
        item_a = await svc.item(a.ids[0], CLI)
    assert item_a.status is AskStatus.FAILED

    send_hang = fake(Vendor.CODEX, Reply("ok"))

    async def forever_send(_session: Any, _inp: Any) -> Any:
        await asyncio.Event().wait()

    send_hang.send = forever_send  # type: ignore[method-assign]
    async with service(
        tmp_path, {Vendor.CODEX: send_hang}, max_runtime=timedelta(seconds=0.05)
    ) as (svc, _kernel):
        b = await svc.submit(ask(), CLI)
        assert await svc.wait(b.ids, "all", 2)
        item_b = await svc.item(b.ids[0], CLI)
    assert item_b.status is AskStatus.INTERRUPTED


async def test_unconfirmed_stop_is_interrupted_and_keeps_capacity_until_remote_ends(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from orchestra.drivers.delegate import DelegateObservation  # noqa: PLC0415

    driver = fake(Vendor.CODEX, Hang(), Hang(), Reply("third"))
    sessions_sent: dict[str, str] = {}
    first_sent = asyncio.Event()
    second_sent = asyncio.Event()
    third_sent = asyncio.Event()
    still_active: set[str] = set()
    orig_send = driver.send
    orig_observe = driver.observe

    async def track_send(session: Any, inp: Any) -> Any:
        sessions_sent[inp.text] = session.id
        still_active.add(session.id)
        if inp.text == "first":
            first_sent.set()
        elif inp.text == "second":
            second_sent.set()
        elif inp.text == "third":
            third_sent.set()
        return await orig_send(session, inp)

    async def track_observe(session: Any, *, final: bool) -> DelegateObservation:
        obs = await orig_observe(session, final=final)
        return DelegateObservation(
            denied=obs.denied,
            model=obs.model,
            model_not_found=obs.model_not_found,
            pid=obs.pid,
            process_ended=obs.process_ended,
            turn_active=session.id in still_active,
        )

    async def ignored_interrupt(_session: Any, _turn: Any) -> None:
        return None

    monkeypatch.setattr(driver, "send", track_send)
    monkeypatch.setattr(driver, "observe", track_observe)
    monkeypatch.setattr(driver, "interrupt", ignored_interrupt)

    conc = ConcurrencyConfig(codex=2, claude=1, agy=1, total=4)
    async with service(tmp_path, {Vendor.CODEX: driver}, concurrency=conc, cancel_grace=0.05) as (
        svc,
        kernel,
    ):
        a = await svc.submit(ask(prompt="first"), CLI)
        b = await svc.submit(ask(prompt="second"), CLI)
        await first_sent.wait()
        await second_sent.wait()

        await svc.cancel(a.ids[0], CLI)
        assert await svc.wait(a.ids, "all", 5)
        item_a = await svc.item(a.ids[0], CLI)
        assert item_a.status is AskStatus.INTERRUPTED
        assert finished_count(kernel, a.ids[0]) == 1

        c = await svc.submit(ask(prompt="third"), CLI)
        await asyncio.sleep(0.05)
        assert not third_sent.is_set()
        assert (await svc.item(c.ids[0], CLI)).status is AskStatus.QUEUED

        # Remote turn of A finally finishes; B is still running cleanly.
        still_active.discard(sessions_sent["first"])
        svc._wake.set()  # pyright: ignore[reportPrivateUsage]
        assert await svc.wait(c.ids, "all", 5)
        assert (await svc.item(c.ids[0], CLI)).status is AskStatus.SUCCEEDED

        still_active.discard(sessions_sent["second"])
        await svc.cancel(b.ids[0], CLI)
        assert await svc.wait(b.ids, "all", 5)
        assert (await svc.item(b.ids[0], CLI)).status is AskStatus.CANCELLED


async def test_ensure_quota_called_only_for_agy_asks(tmp_path: Path) -> None:
    calls: list[Vendor] = []

    async def ensure_quota(vendor: Vendor) -> None:
        calls.append(vendor)

    drivers = {
        Vendor.CODEX: fake(Vendor.CODEX, Reply("codex ok")),
        Vendor.AGY: fake(Vendor.AGY, Reply("agy ok")),
    }
    async with service(tmp_path, drivers, ensure_quota=ensure_quota) as (svc, _kernel):
        r1 = await svc.submit(ask(target="codex", prompt="hi codex"), CLI)
        assert await svc.wait(r1.ids, "all", 5)
        assert calls == []

        r2 = await svc.submit(ask(target="agy", prompt="hi agy"), CLI)
        assert await svc.wait(r2.ids, "all", 5)
        assert calls == [Vendor.AGY]


async def test_an_ask_without_an_effort_uses_the_default_effort_where_valid(
    tmp_path: Path,
) -> None:
    cfg = tmp_path / "cfg"
    write_default_configs(cfg)
    directory = ModelDirectory(load_configs(cfg).global_config)
    state = tmp_path / "state"
    choice = DefaultModelChoice(model="luna", effort="low", set_at=NOW)
    save_ask_defaults(state, AskDefaults(default_models={Vendor.CODEX: choice}))
    driver = fake(Vendor.CODEX, Reply("one"), Reply("two"), Reply("three"))
    async with service(tmp_path, {Vendor.CODEX: driver}, directory=directory) as (svc, _kernel):
        plain = await svc.submit(ask(), CLI)
        own = await svc.submit(ask(effort="high", request_key="k2"), CLI)
        assert await svc.wait((*plain.ids, *own.ids), "all", 5)
        save_ask_defaults(
            state,
            AskDefaults(
                default_models={
                    Vendor.CODEX: DefaultModelChoice(model="luna", effort="ultra", set_at=NOW)
                }
            ),
        )
        invalid = await svc.submit(ask(request_key="k3"), CLI)
        assert await svc.wait(invalid.ids, "all", 5)
    opened = [c.spec for c in driver.calls if c.method == "open" and c.spec is not None]
    assert sorted((s.effort, s.model) for s in opened if s.effort) == [
        ("high", "gpt-6-luna"),
        ("low", "gpt-6-luna"),
    ]
    assert [s.effort for s in opened].count(None) == 1  # the invalid default is not used
