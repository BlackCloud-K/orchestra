"""T-094: reliability of personal requests on fake drivers, for each of the three vendors.

Long tasks, early ends (crash, lost stream, error, partial work), time limits and stops that
hang, cancel races, late events, idempotent submission across crashes, local handoff
(P0-8) and restart recovery. The drivers' own protocol cases are in ``test_delegate_*``."""

import asyncio
import os
import signal
import sys
from datetime import timedelta
from pathlib import Path
from typing import Any

import pytest

from ask_support import (
    CLI,
    NOW,
    VENDORS,
    ask,
    count_events,
    event_text,
    fake,
    finished_count,
    opens,
    seed_running,
    service,
)
from orchestra.drivers.base import (
    ErrorEvent,
    ExecutionError,
    Progress,
    RateLimitError,
    Session,
    SessionSpec,
    TokenUsage,
    Turn,
    TurnCompleted,
    TurnInput,
)
from orchestra.drivers.fake import Crash, FakeDriver, Hang, Lost, Reply, ScriptStep, ToolAction
from orchestra.kernel.clock import ManualClock
from orchestra.kernel.core import Kernel
from orchestra.kernel.effects import personal_asks as effects
from orchestra.kernel.personal_asks import (
    AskPrivateRequest,
    read_request,
    read_result,
    write_request,
)
from orchestra.schemas.common import Vendor
from orchestra.schemas.events import EventDraft, EventType
from orchestra.schemas.personal import AskStatus, DeniedAction

from support import poll_until

SENTINEL = "SENTINEL-94-secret-text"
VENDOR_IDS = [v.value for v in VENDORS]
per_vendor = pytest.mark.parametrize("vendor", VENDORS, ids=VENDOR_IDS)


def sent_texts(driver: FakeDriver) -> list[str]:
    return [c.input.text for c in driver.calls if c.method == "send" and c.input is not None]


class StuckDriver(FakeDriver):
    """A target that stops answering: its interrupt never returns; its close may fail too."""

    def __init__(self, steps: tuple[ScriptStep, ...], vendor: Vendor, *, close_fails: bool):
        super().__init__(steps, vendor=vendor)
        self.close_fails = close_fails

    async def interrupt(self, s: Session, t: Turn) -> None:
        await asyncio.Event().wait()

    async def close(self, s: Session) -> None:
        if self.close_fails:
            raise OSError("the process did not end")
        await super().close(s)


class UnstartableDriver(FakeDriver):
    """A target whose permission mode is not available: it cannot be opened at all."""

    async def open(self, spec: SessionSpec) -> Session:
        await super().open(spec)
        raise RuntimeError(f"error: unknown option '--permission-mode' ({SENTINEL})")


class UnsendableDriver(FakeDriver):
    """A target that opened but whose message could not be confirmed as delivered."""

    async def send(self, s: Session, inp: TurnInput) -> Turn:
        await super().send(s, inp)
        raise TimeoutError("turn/start did not answer")


class ChattyDriver(FakeDriver):
    """A target that keeps talking after its turn ended: late progress, a second end, a late
    rate limit and late usage."""

    async def send(self, s: Session, inp: TurnInput) -> Turn:
        turn = await super().send(s, inp)
        queue = self._sessions[s.id].queue
        queue.put_nowait(Progress(turn=turn, text="late words"))
        queue.put_nowait(TurnCompleted(turn=turn, text="second end", usage=TokenUsage()))
        error = RateLimitError(resets_at=NOW + timedelta(hours=1), raw="late limit")
        queue.put_nowait(ErrorEvent(turn=turn, error=error))
        return turn


# ------------------------------------------------------------------ long task


@per_vendor
async def test_a_long_task_runs_once_while_the_caller_comes_back(
    tmp_path: Path, vendor: Vendor
) -> None:
    clock = ManualClock(NOW)
    driver = fake(vendor, Hang(steps=("first notes",)))
    async with service(tmp_path, {vendor: driver}, clock=clock) as (svc, kernel):
        accepted = await svc.submit(ask(vendor.value, prompt=SENTINEL), CLI)
        (ask_id,) = accepted.ids
        assert not await svc.wait(accepted.ids, "all", 0)
        # The reader of the turn has taken its start time before the clock moves (else the
        # first five minutes would not count and no progress would be written).
        await poll_until(lambda: any(c.method == "events" for c in driver.calls))
        for minute in range(5, 31, 5):  # thirty minutes, the caller polling every five
            clock.advance(timedelta(minutes=5))
            before = count_events(kernel, EventType.ASK_PROGRESS, ask_id)
            driver.push_progress(f"still at it {minute}")
            await poll_until(
                lambda b=before: count_events(kernel, EventType.ASK_PROGRESS, ask_id) > b
            )
            assert not await svc.wait(accepted.ids, "all", 0.01)
            assert (await svc.item(ask_id, CLI)).status is AskStatus.RUNNING
        retried = await svc.submit(
            ask(vendor.value, prompt=SENTINEL, request_key=accepted.request_key), CLI
        )
        assert retried.ids == accepted.ids
        assert not retried.fresh
        assert await driver.complete(Reply("all done", model="m-1")) == 1
        assert await svc.wait(accepted.ids, "all", 5)
        item = await svc.item(ask_id, CLI)
        text = event_text(kernel)
        progress = [e.payload for e in kernel.events() if e.type is EventType.ASK_PROGRESS]
        assert finished_count(kernel, ask_id) == 1
    assert item.status is AskStatus.SUCCEEDED
    assert item.answer == "all done"
    assert item.model.observed == "m-1"
    assert opens(driver) == 1
    assert sent_texts(driver) == [SENTINEL]
    chars = [int(str(p["chars"])) for p in progress if p.get("chars")]
    assert chars == sorted(chars)
    assert chars[-1] >= len("first notes") + len("still at it 30")
    for words in (SENTINEL, "still at it", "first notes", "all done"):
        assert words not in text


# ------------------------------------------------------------------ early ends


@per_vendor
@pytest.mark.parametrize(
    ("step", "status", "words", "answer"),
    [
        (Crash(raw="exit code 3"), AskStatus.FAILED, "ended unexpectedly", None),
        (
            Crash(raw="exit code 3", steps=("half of the review", ToolAction("read", "a.py"))),
            AskStatus.PARTIAL,
            "ended unexpectedly",
            "half of the review",
        ),
        (
            Crash(raw="stream broke", denied=(DeniedAction(action="command: rm x"),)),
            AskStatus.FAILED,
            "ended unexpectedly",
            None,
        ),
        (Lost(), AskStatus.INTERRUPTED, "outcome is unknown", None),
        (Lost(steps=("some words",)), AskStatus.INTERRUPTED, "outcome is unknown", None),
        (ExecutionError(category="fatal", raw="boom"), AskStatus.FAILED, "error", None),
        (
            Reply("", steps=("step one done",), denied=(DeniedAction(action="command: git push"),)),
            AskStatus.PARTIAL,
            "refused",
            None,
        ),
        (
            Reply("did 1 and 3", denied=(DeniedAction(action="command: git push"),)),
            AskStatus.SUCCEEDED,
            "refused",
            "did 1 and 3",
        ),
    ],
    ids=[
        "crash-nothing",
        "crash-output",
        "crash-after-refusal",
        "lost",
        "lost-output",
        "error",
        "refused-step-partial",
        "refused-step-answered",
    ],
)
async def test_an_early_end_is_partial_failed_or_interrupted(  # noqa: PLR0917 - parametrized
    tmp_path: Path,
    vendor: Vendor,
    step: ScriptStep,
    status: AskStatus,
    words: str,
    answer: str | None,
) -> None:
    # A silent agy turn after a refusal gets one follow-up (T-106); it ends silent here too.
    driver = fake(vendor, step, Reply(""))
    async with service(tmp_path, {vendor: driver}) as (svc, kernel):
        accepted = await svc.submit(ask(vendor.value), CLI)
        assert await svc.wait(accepted.ids, "all", 5)
        item = await svc.item(accepted.ids[0], CLI)
        assert finished_count(kernel, accepted.ids[0]) == 1
    assert item.status is status
    assert item.reason is not None
    assert words in item.reason
    if status is not AskStatus.SUCCEEDED:
        assert item.hint
    assert item.answer == answer
    assert opens(driver) == 1  # never dispatched again, whatever the end


@per_vendor
async def test_the_vendor_words_reach_the_owner_but_not_the_log(
    tmp_path: Path, vendor: Vendor
) -> None:
    driver = fake(vendor, Crash(raw=f"panic: {SENTINEL}"))
    async with service(tmp_path, {vendor: driver}) as (svc, kernel):
        accepted = await svc.submit(ask(vendor.value), CLI)
        assert await svc.wait(accepted.ids, "all", 5)
        item = await svc.item(accepted.ids[0], CLI)
        text = event_text(kernel)
    assert item.reason is not None
    assert item.reason.startswith("the target's process ended unexpectedly")
    assert SENTINEL in item.reason
    assert SENTINEL not in text


@per_vendor
async def test_no_reported_model_or_refusal_detail_stays_unknown(
    tmp_path: Path, vendor: Vendor
) -> None:
    refused = DeniedAction(action="command: x")  # no reason given by the vendor
    driver = fake(vendor, Reply("ok", denied=(refused,)))
    async with service(tmp_path, {vendor: driver}) as (svc, _kernel):
        accepted = await svc.submit(ask(vendor.value, model="m-asked"), CLI)
        assert await svc.wait(accepted.ids, "all", 5)
        item = await svc.item(accepted.ids[0], CLI)
    assert item.model.observed is None
    assert item.model.requested == "m-asked"
    assert [(d.action, d.reason) for d in item.denied_actions] == [("command: x", None)]


@per_vendor
async def test_a_mode_that_is_not_available_fails_with_the_reason_and_no_retry(
    tmp_path: Path, vendor: Vendor
) -> None:
    driver = UnstartableDriver((Reply("never"),), vendor=vendor)
    async with service(tmp_path, {vendor: driver}) as (svc, kernel):
        accepted = await svc.submit(ask(vendor.value), CLI)
        assert await svc.wait(accepted.ids, "all", 5)
        item = await svc.item(accepted.ids[0], CLI)
        text = event_text(kernel)
    assert item.status is AskStatus.FAILED
    assert item.reason is not None
    assert item.reason.startswith("the target could not be started (the target said: ")
    assert "--permission-mode" in item.reason
    assert SENTINEL not in text
    assert opens(driver) == 1
    assert [c.method for c in driver.calls].count("send") == 0


@per_vendor
async def test_a_message_not_confirmed_as_sent_is_interrupted_not_resent(
    tmp_path: Path, vendor: Vendor
) -> None:
    driver = UnsendableDriver((Hang(),), vendor=vendor)
    async with service(tmp_path, {vendor: driver}) as (svc, _kernel):
        accepted = await svc.submit(ask(vendor.value), CLI)
        assert await svc.wait(accepted.ids, "all", 5)
        item = await svc.item(accepted.ids[0], CLI)
    assert item.status is AskStatus.INTERRUPTED
    assert item.reason is not None
    assert "not sent again" in item.reason
    assert len(sent_texts(driver)) == 1


# ------------------------------------------------------------------ time limits


@per_vendor
@pytest.mark.parametrize(
    ("step", "status", "answer"),
    [(Hang(), AskStatus.FAILED, None), (Hang(steps=("a draft",)), AskStatus.PARTIAL, "a draft")],
    ids=["nothing", "output"],
)
async def test_a_turn_past_the_time_limit_is_stopped_and_judged(
    tmp_path: Path, vendor: Vendor, step: ScriptStep, status: AskStatus, answer: str | None
) -> None:
    driver = fake(vendor, step)
    limit = timedelta(milliseconds=50)
    async with service(tmp_path, {vendor: driver}, max_runtime=limit) as (svc, kernel):
        accepted = await svc.submit(ask(vendor.value), CLI)
        assert await svc.wait(accepted.ids, "all", 10)
        item = await svc.item(accepted.ids[0], CLI)
        assert finished_count(kernel, accepted.ids[0]) == 1
    assert item.status is status
    assert item.reason is not None
    assert "time limit" in item.reason
    assert "reported an error" not in item.reason
    assert item.hint is not None
    assert "task_max_minutes" in item.hint or "ask again" in item.hint.lower()
    assert item.answer == answer
    assert "the target said" not in item.reason
    assert "interrupt" in [c.method for c in driver.calls]


@per_vendor
@pytest.mark.parametrize("close_fails", [False, True], ids=["closed", "close-fails"])
async def test_a_target_that_stops_answering_never_holds_the_request(
    tmp_path: Path, vendor: Vendor, close_fails: bool
) -> None:
    driver = StuckDriver((Hang(),), vendor, close_fails=close_fails)
    limit = timedelta(milliseconds=50)
    async with (
        asyncio.timeout(10),
        service(tmp_path, {vendor: driver}, max_runtime=limit, cancel_grace=0.05) as (svc, _k),
    ):
        accepted = await svc.submit(ask(vendor.value), CLI)
        assert await svc.wait(accepted.ids, "all", 10)
        item = await svc.item(accepted.ids[0], CLI)
    if close_fails:  # the stop is not confirmed: unknown, never sent again
        assert item.status is AskStatus.INTERRUPTED
    else:
        assert item.status is AskStatus.FAILED
        assert item.reason is not None
        assert "time limit" in item.reason
    assert opens(driver) == 1


@per_vendor
@pytest.mark.parametrize("close_fails", [False, True], ids=["closed", "close-fails"])
async def test_a_cancel_whose_interrupt_hangs_still_ends(
    tmp_path: Path, vendor: Vendor, close_fails: bool
) -> None:
    driver = StuckDriver((Hang(),), vendor, close_fails=close_fails)
    async with (
        asyncio.timeout(10),
        service(tmp_path, {vendor: driver}, cancel_grace=0.05) as (
            svc,
            kernel,
        ),
    ):
        accepted = await svc.submit(ask(vendor.value), CLI)
        (ask_id,) = accepted.ids
        await poll_until(lambda: kernel.state.asks[ask_id].session is not None)
        await svc.cancel(ask_id, CLI)
        assert await svc.wait(accepted.ids, "all", 10)
        item = await svc.item(ask_id, CLI)
    expected = AskStatus.INTERRUPTED if close_fails else AskStatus.CANCELLED
    assert item.status is expected


# ------------------------------------------------------------------ cancel races


@per_vendor
async def test_concurrent_cancels_and_waits_end_it_once(tmp_path: Path, vendor: Vendor) -> None:
    driver = fake(vendor, Hang(steps=("working",)))
    async with service(tmp_path, {vendor: driver}) as (svc, kernel):
        accepted = await svc.submit(ask(vendor.value), CLI)
        (ask_id,) = accepted.ids
        await poll_until(lambda: kernel.state.asks[ask_id].session is not None)
        results = await asyncio.gather(
            svc.wait(accepted.ids, "all", 5),
            svc.cancel(ask_id, CLI),
            svc.cancel(ask_id, CLI),
            svc.cancel(ask_id, CLI),
            svc.wait(accepted.ids, "any", 5),
        )
        assert await svc.wait(accepted.ids, "all", 5)
        again = await svc.cancel(ask_id, CLI)
        item = await svc.item(ask_id, CLI)
        assert count_events(kernel, EventType.ASK_CANCEL_REQUESTED, ask_id) == 1
        assert finished_count(kernel, ask_id) == 1
    assert results[0] is True
    assert results[4] is True
    assert item.status is AskStatus.CANCELLED
    assert again.cancelled is False
    assert again.note is not None
    assert "already ended as cancelled" in again.note


@per_vendor
async def test_a_cancel_racing_the_end_keeps_the_end(
    tmp_path: Path, vendor: Vendor, monkeypatch: pytest.MonkeyPatch
) -> None:
    driver = fake(vendor, Hang())
    async with service(tmp_path, {vendor: driver}) as (svc, kernel):
        accepted = await svc.submit(ask(vendor.value), CLI)
        (ask_id,) = accepted.ids
        await poll_until(lambda: "events" in [c.method for c in driver.calls])  # turn sent
        real_emit = kernel.emit

        async def finish_first(draft: EventDraft) -> Any:
            if draft.type is EventType.ASK_CANCEL_REQUESTED:  # the turn ends just before
                assert await driver.complete(Reply("finished first")) == 1
                assert await svc.wait(accepted.ids, "all", 5)
            return await real_emit(draft)

        monkeypatch.setattr(kernel, "emit", finish_first)
        response = await svc.cancel(ask_id, CLI)
        item = await svc.item(ask_id, CLI)
        assert count_events(kernel, EventType.ASK_CANCEL_REQUESTED, ask_id) == 0
        assert finished_count(kernel, ask_id) == 1
    assert response.cancelled is False
    assert response.note is not None
    assert "succeeded" in response.note
    assert item.status is AskStatus.SUCCEEDED
    assert item.answer == "finished first"


@per_vendor
async def test_late_events_after_the_end_change_nothing(tmp_path: Path, vendor: Vendor) -> None:
    driver = ChattyDriver((Reply("first end", steps=("w",)),), vendor=vendor)
    async with service(tmp_path, {vendor: driver}) as (svc, kernel):
        accepted = await svc.submit(ask(vendor.value), CLI)
        (ask_id,) = accepted.ids
        assert await svc.wait(accepted.ids, "all", 5)
        await asyncio.sleep(0)
        item = await svc.item(ask_id, CLI)
        kinds = {e.type for e in kernel.events()}
        finished_seq = max(e.seq for e in kernel.events() if e.type is EventType.ASK_FINISHED)
        after = [e for e in kernel.events() if e.seq > finished_seq]
        assert finished_count(kernel, ask_id) == 1
    assert item.status is AskStatus.SUCCEEDED
    assert item.answer == "first end"
    assert after == []
    assert kinds <= {
        EventType.ASK_ACCEPTED,
        EventType.ASK_STARTED,
        EventType.ASK_PROGRESS,
        EventType.ASK_FINISHED,
    }  # no quota is settled from a request's late usage or limit


# ------------------------------------------------------------------ idempotency


@per_vendor
async def test_concurrent_submissions_with_one_key_dispatch_once(
    tmp_path: Path, vendor: Vendor
) -> None:
    driver = fake(vendor, Reply("once"), Reply("twice"))
    async with service(tmp_path, {vendor: driver}) as (svc, kernel):
        request = ask(vendor.value, request_key="same-key")
        first, second, third = await asyncio.gather(
            svc.submit(request, CLI), svc.submit(request, CLI), svc.submit(request, CLI)
        )
        assert await svc.wait(first.ids, "all", 5)
        accepted_events = [e for e in kernel.events() if e.type is EventType.ASK_ACCEPTED]
    assert first.ids == second.ids == third.ids
    assert [first.fresh, second.fresh, third.fresh].count(True) == 1
    assert len(accepted_events) == 1
    assert opens(driver) == 1


@per_vendor
async def test_a_lost_response_is_retried_after_a_restart_without_a_second_run(
    tmp_path: Path, vendor: Vendor
) -> None:
    request = ask(vendor.value, prompt="the work", request_key="k-lost")
    first_driver = fake(vendor, Reply("done once"))
    async with service(tmp_path, {vendor: first_driver}) as (svc, _kernel):
        accepted = await svc.submit(request, CLI)  # the caller never saw this answer
        assert await svc.wait(accepted.ids, "all", 5)
    second_driver = fake(vendor, Reply("must not run"))
    async with service(tmp_path, {vendor: second_driver}) as (svc, kernel):
        retried = await svc.submit(request, CLI)
        item = await svc.item(retried.ids[0], CLI)
        assert finished_count(kernel, retried.ids[0]) == 1
    assert retried.ids == accepted.ids
    assert not retried.fresh
    assert item.answer == "done once"
    assert opens(second_driver) == 0


@per_vendor
async def test_a_crash_after_acceptance_runs_it_once_after_restart(
    tmp_path: Path, vendor: Vendor
) -> None:
    async with service(tmp_path, {vendor: fake(vendor)}, run=False) as (svc, _kernel):
        accepted = await svc.submit(ask(vendor.value, prompt="accepted only"), CLI)
    driver = fake(vendor, Reply("ran once"), Reply("ran twice"))
    async with service(tmp_path, {vendor: driver}) as (svc, kernel):
        assert await svc.wait(accepted.ids, "all", 5)
        again = await svc.submit(
            ask(vendor.value, prompt="accepted only", request_key=accepted.request_key), CLI
        )
        item = await svc.item(accepted.ids[0], CLI)
        assert finished_count(kernel, accepted.ids[0]) == 1
    assert again.ids == accepted.ids
    assert item.answer == "ran once"
    assert opens(driver) == 1
    assert sent_texts(driver) == ["accepted only"]


@per_vendor
async def test_a_crash_after_the_start_before_the_target_opened_is_not_redispatched(
    tmp_path: Path, vendor: Vendor
) -> None:
    state = tmp_path / "state"
    async with Kernel.open(state, clock=ManualClock(NOW)) as kernel:
        write_request(state, "Q-001", AskPrivateRequest(prompt="p", cwd=str(tmp_path)))
        await seed_running(kernel, vendor)
    kills: list[int] = []
    driver = fake(vendor, Reply("must not run"))
    async with service(tmp_path, {vendor: driver}, kill=kills.append) as (svc, kernel):
        item = await svc.item("Q-001", CLI)
        assert finished_count(kernel, "Q-001") == 1
    assert item.status is AskStatus.INTERRUPTED
    assert kills == []
    assert driver.calls == []


async def test_an_orphaned_message_of_an_unaccepted_request_is_replaced(tmp_path: Path) -> None:
    state = tmp_path / "state"
    state.mkdir()
    write_request(state, "Q-001", AskPrivateRequest(prompt="stale", cwd=str(tmp_path)))
    driver = fake(Vendor.CODEX, Reply("ok"))
    async with service(tmp_path, {Vendor.CODEX: driver}) as (svc, _kernel):
        accepted = await svc.submit(ask(prompt="fresh"), CLI)
        assert await svc.wait(accepted.ids, "all", 5)
    assert accepted.ids == ("Q-001",)
    private = read_request(state, "Q-001")
    assert private is not None
    assert private.prompt == "fresh"
    assert sent_texts(driver) == ["fresh"]


# ------------------------------------------------------------------ local handoff (P0-8)


@per_vendor
async def test_a_handoff_folder_with_chinese_and_spaces_is_passed_exactly(
    tmp_path: Path, vendor: Vendor
) -> None:
    folder = tmp_path / "交接 资料 a b"
    folder.mkdir()
    prompt = f"请阅读 {folder / '不存在 的材料.md'} 并总结。{SENTINEL}"
    driver = fake(vendor, Reply("the named material does not exist"))
    async with service(tmp_path, {vendor: driver}) as (svc, kernel):
        accepted = await svc.submit(ask(vendor.value, prompt=prompt, cwd=str(folder)), CLI)
        assert await svc.wait(accepted.ids, "all", 5)
        item = await svc.item(accepted.ids[0], CLI)
        text = event_text(kernel)
    (opened,) = [c.spec for c in driver.calls if c.method == "open"]
    assert opened is not None
    assert opened.worktree == folder
    assert sent_texts(driver) == [prompt]  # byte for byte; the kernel never opens the file
    assert not (folder / "不存在 的材料.md").exists()
    assert item.status is AskStatus.SUCCEEDED
    assert item.answer == "the named material does not exist"
    for private in (SENTINEL, "交接", "不存在", str(folder)):
        assert private not in text


@per_vendor
@pytest.mark.parametrize(
    ("reply", "status", "refused"),
    [
        (
            Reply("", denied=(DeniedAction(action="read: 资料.md", reason="access denied"),)),
            AskStatus.FAILED,
            True,
        ),
        (
            Reply(
                "could not read it, so no summary",
                denied=(DeniedAction(action="read: 资料.md", reason="access denied"),),
            ),
            AskStatus.SUCCEEDED,
            True,
        ),
        (Reply("it opened but the format is not one I can parse"), AskStatus.SUCCEEDED, False),
    ],
    ids=["unreadable", "unreadable-answered", "readable-unprocessable"],
)
async def test_a_file_that_cannot_be_read_is_reported_apart_from_one_that_cannot_be_used(
    tmp_path: Path, vendor: Vendor, reply: Reply, status: AskStatus, refused: bool
) -> None:
    driver = fake(vendor, reply, Reply(""))  # agy's one follow-up after a refusal (T-106)
    async with service(tmp_path, {vendor: driver}) as (svc, kernel):
        accepted = await svc.submit(ask(vendor.value), CLI)
        assert await svc.wait(accepted.ids, "all", 5)
        item = await svc.item(accepted.ids[0], CLI)
        text = event_text(kernel)
    assert item.status is status
    if refused:
        assert [d.action for d in item.denied_actions] == ["read: 资料.md"]
        assert item.hint is not None
        assert "资料" not in text
    else:
        assert item.denied_actions == ()
        assert item.reason is None


@per_vendor
@pytest.mark.parametrize("how", ["cancel", "refused", "crash"])
async def test_files_are_never_deleted_or_overwritten_by_the_kernel(
    tmp_path: Path, vendor: Vendor, how: str
) -> None:
    existing = tmp_path / "目标 文件.md"
    existing.write_text("the user's original", encoding="utf-8")
    steps: dict[str, ScriptStep] = {
        "cancel": Hang(files={"草稿 一.md": "written before the cancel"}),
        "refused": Reply("", denied=(DeniedAction(action="Write: 目标 文件.md"),)),
        "crash": Crash(steps=("wrote a draft",)),
    }
    driver = fake(vendor, steps[how], Reply(""))  # agy's one follow-up after a refusal
    async with service(tmp_path, {vendor: driver}) as (svc, kernel):
        accepted = await svc.submit(ask(vendor.value, prompt=f"write {existing.name}"), CLI)
        (ask_id,) = accepted.ids
        if how == "cancel":
            await poll_until((tmp_path / "草稿 一.md").exists)
            await poll_until(lambda: kernel.state.asks[ask_id].session is not None)
            await svc.cancel(ask_id, CLI)
        assert await svc.wait(accepted.ids, "all", 5)
        item = await svc.item(ask_id, CLI)
    assert existing.read_text(encoding="utf-8") == "the user's original"
    if how == "cancel":
        assert item.status is AskStatus.CANCELLED
        assert (tmp_path / "草稿 一.md").read_text(encoding="utf-8") == "written before the cancel"
    assert item.status is not AskStatus.SUCCEEDED


# ------------------------------------------------------------------ restart and stop


@pytest.mark.parametrize("failing", ["token", "kill"])
async def test_a_restart_goes_on_when_a_leftover_process_cannot_be_ended(
    tmp_path: Path, failing: str
) -> None:
    state = tmp_path / "state"
    async with Kernel.open(state, clock=ManualClock(NOW)) as kernel:
        await seed_running(kernel, Vendor.CODEX, pid=4242, token=99)

    def token(_pid: int) -> int:
        if failing == "token":
            raise OSError("access denied")
        return 99

    def kill(_pid: int) -> None:
        raise TimeoutError("taskkill did not return")

    driver = fake(Vendor.CODEX, Reply("must not run"))
    async with service(tmp_path, {Vendor.CODEX: driver}, start_token=token, kill=kill) as (
        svc,
        kernel,
    ):
        item = await svc.item("Q-001", CLI)
        assert finished_count(kernel, "Q-001") == 1
    assert item.status is AskStatus.INTERRUPTED
    assert driver.calls == []


@per_vendor
async def test_stopping_the_service_closes_the_target_and_a_restart_interrupts_it(
    tmp_path: Path, vendor: Vendor
) -> None:
    driver = fake(vendor, Hang(steps=("busy",)))
    async with service(tmp_path, {vendor: driver}) as (svc, kernel):
        accepted = await svc.submit(ask(vendor.value), CLI)
        (ask_id,) = accepted.ids
        await poll_until(lambda: kernel.state.asks[ask_id].session is not None)
    assert "close" in [c.method for c in driver.calls]
    later = fake(vendor, Reply("must not run"))
    async with service(tmp_path, {vendor: later}) as (svc, kernel):
        item = await svc.item(ask_id, CLI)
        assert finished_count(kernel, ask_id) == 1
    assert item.status is AskStatus.INTERRUPTED
    assert later.calls == []
    assert read_result(tmp_path / "state", ask_id) is None


def test_a_leftover_process_group_is_ended_whole_on_posix(monkeypatch: pytest.MonkeyPatch) -> None:
    ended: list[tuple[str, int]] = []

    def getpgid(pid: int) -> int:
        return pid if pid == 10 else 1

    def killpg(pid: int, _sig: int) -> None:
        ended.append(("group", pid))

    def kill(pid: int, _sig: int) -> None:
        ended.append(("one", pid))

    monkeypatch.setattr(sys, "platform", "linux")
    monkeypatch.setattr(signal, "SIGKILL", 9, raising=False)
    monkeypatch.setattr(os, "getpgid", getpgid, raising=False)
    monkeypatch.setattr(os, "killpg", killpg, raising=False)
    monkeypatch.setattr(os, "kill", kill)
    effects.kill_process_tree(10)
    effects.kill_process_tree(11)
    assert ended == [("group", 10), ("one", 11)]
