"""T-106: continuing a personal request's session (COOP-24), the folder an MCP request may use
(COOP-16), and agy's one follow-up after a refusal (COOP-17), on fake drivers."""

import asyncio
from datetime import timedelta
from pathlib import Path
from typing import Any

import pytest

from ask_support import (
    CLI,
    ask,
    event_text,
    fake,
    finished_count,
    mcp,
    opens,
    seed_finished,
    service,
)
from orchestra.drivers.base import Session, SessionSpec
from orchestra.drivers.delegate import DelegateObservation
from orchestra.drivers.fake import DriverCall, FakeDriver, Hang, Reply, ScriptStep
from orchestra.kernel.effects.personal_asks import AskService
from orchestra.kernel.personal_asks import AGY_NUDGE, AskError, read_request
from orchestra.schemas.common import Vendor
from orchestra.schemas.events import EventType
from orchestra.schemas.personal import AskRequest, AskStatus, DeniedAction, ModelReport

from support import poll_until


def cont(original: str, prompt: str = "go on", **kwargs: Any) -> AskRequest:
    return AskRequest.model_validate({"continue_from": original, "prompt": prompt, **kwargs})


def resumes(driver: FakeDriver) -> list[str | None]:
    return [c.session for c in driver.calls if c.method == "resume"]


def sent(driver: FakeDriver) -> list[str]:
    return [c.input.text for c in driver.calls if c.method == "send" and c.input is not None]


async def refused(svc: AskService, request: AskRequest, **kwargs: Any) -> AskError:
    with pytest.raises(AskError) as error:
        await svc.submit(request, kwargs.pop("source", CLI), **kwargs)
    return error.value


class ResumeFails(FakeDriver):
    async def resume(self, session_id: str, spec: SessionSpec) -> Session:
        await super().resume(session_id, spec)
        raise RuntimeError("no conversation found with that session id")


class ResumesAnother(FakeDriver):
    async def resume(self, session_id: str, spec: SessionSpec) -> Session:
        self.calls.append(DriverCall("resume", session_id, spec=spec))
        return self._activate(Session(id=f"{session_id}-other"), spec)


class ResumeHangs(FakeDriver):
    async def resume(self, session_id: str, spec: SessionSpec) -> Session:
        self.calls.append(DriverCall("resume", session_id, spec=spec))
        await asyncio.Event().wait()
        raise AssertionError("unreachable")  # pragma: no cover


class Lingers(FakeDriver):
    """Says a turn is still active in ``session`` on the target's side."""

    def __init__(self, steps: tuple[ScriptStep, ...], *, vendor: Vendor, session: str) -> None:
        super().__init__(steps, vendor=vendor)
        self.lingering = session

    async def observe(self, s: Session, *, final: bool) -> DelegateObservation:
        if s.id == self.lingering:
            return DelegateObservation(turn_active=True)
        return await super().observe(s, final=final)


def linger(svc: AskService, driver: FakeDriver, session: str) -> None:
    lingering = svc._lingering  # pyright: ignore[reportPrivateUsage] - no public way to make one
    lingering["Q-900"] = (driver.vendor, driver, Session(id=session))


# ------------------------------------------------------------------ continuing


async def test_a_continuation_resumes_the_same_session_with_the_same_spec(tmp_path: Path) -> None:
    work = tmp_path / "work"
    work.mkdir()
    driver = fake(Vendor.CODEX, Reply("first"), Reply("second"))
    async with service(tmp_path, {Vendor.CODEX: driver}) as (svc, kernel):
        first = await svc.submit(ask(cwd=str(work), model="m-1", effort="high"), CLI)
        assert await svc.wait(first.ids, "all", 5)
        (original,) = first.ids
        session = kernel.state.asks[original].session
        assert session is not None
        again = await svc.submit(cont(original, "SENTINEL-continue"), CLI)
        (follow,) = again.ids
        assert await svc.wait(again.ids, "all", 5)
        item = await svc.item(follow, CLI)
        record = kernel.state.asks[follow]
        private = read_request(tmp_path / "state", follow)
        text = event_text(kernel)
    assert follow != original
    assert item.status is AskStatus.SUCCEEDED
    assert item.answer == "second"
    assert record.continue_from == original
    assert record.session == session
    assert record.model == ModelReport(requested="m-1", resolved="m-1")
    assert record.effort == "high"
    assert private is not None
    assert private.cwd == str(work)
    assert opens(driver) == 1
    assert resumes(driver) == [session]
    opened, resumed = [c.spec for c in driver.calls if c.method in ("open", "resume")]
    assert opened is not None and resumed is not None
    assert resumed.task == follow
    assert (resumed.worktree, resumed.model, resumed.effort, resumed.env) == (
        opened.worktree,
        opened.model,
        opened.effort,
        opened.env,
    )
    assert sent(driver) == ["hello", "SENTINEL-continue"]
    assert '"continue_from":"Q-001"' in text
    assert "SENTINEL-continue" not in text


async def test_a_chain_goes_on_from_its_latest_request(tmp_path: Path) -> None:
    driver = fake(Vendor.CLAUDE, Reply("1"), Reply("2"), Reply("3"))
    async with service(tmp_path, {Vendor.CLAUDE: driver}) as (svc, kernel):
        first = await svc.submit(ask("claude"), CLI)
        assert await svc.wait(first.ids, "all", 5)
        second = await svc.submit(cont(first.ids[0]), CLI)
        assert await svc.wait(second.ids, "all", 5)
        old = await refused(svc, cont(first.ids[0], "again"))
        third = await svc.submit(cont(second.ids[0], target="claude"), CLI)
        assert await svc.wait(third.ids, "all", 5)
        assert kernel.state.asks[third.ids[0]].status is AskStatus.SUCCEEDED
    assert old.code == "continue_not_latest"
    assert second.ids[0] in old.reason
    assert f"continue from {second.ids[0]}" in old.hint
    assert opens(driver) == 1
    assert len(resumes(driver)) == 2


async def test_a_retried_key_returns_the_continuation_already_accepted(tmp_path: Path) -> None:
    driver = fake(Vendor.CODEX, Hang())
    original = await seed_finished(tmp_path / "state", cwd=tmp_path)
    async with service(tmp_path, {Vendor.CODEX: driver}) as (svc, kernel):
        first = await svc.submit(cont(original, request_key="k-c"), CLI)
        again = await svc.submit(cont(original, request_key="k-c", wait_seconds=0), CLI)
        other = await refused(svc, cont(original, "other words", request_key="k-c"))
        accepted = [e for e in kernel.events() if e.type is EventType.ASK_ACCEPTED]
    assert again.ids == first.ids
    assert not again.fresh
    assert other.code == "request_key_conflict"
    assert len(accepted) == 2  # the seeded request and the continuation, once


async def test_concurrent_continuations_of_one_session_accept_one(tmp_path: Path) -> None:
    original = await seed_finished(tmp_path / "state", cwd=tmp_path)
    async with service(tmp_path, {Vendor.CODEX: fake(Vendor.CODEX)}, run=False) as (svc, _kernel):
        results = await asyncio.gather(
            svc.submit(cont(original, "a"), CLI),
            svc.submit(cont(original, "b"), CLI),
            return_exceptions=True,
        )
    accepted = [r for r in results if not isinstance(r, BaseException)]
    errors = [r for r in results if isinstance(r, AskError)]
    assert len(accepted) == 1
    assert len(errors) == 1
    assert errors[0].code == "session_busy"
    assert accepted[0].ids[0] in errors[0].reason


# ------------------------------------------------------------------ preconditions


async def test_only_a_visible_request_can_be_continued(tmp_path: Path) -> None:
    original = await seed_finished(tmp_path / "state", cwd=tmp_path, source=mcp("s-1"))
    async with service(tmp_path, {Vendor.CODEX: fake(Vendor.CODEX)}, run=False) as (svc, _kernel):
        other = await refused(svc, cont(original), source=mcp("s-2"), host_cwd=str(tmp_path))
        anonymous = await refused(svc, cont(original), source=mcp(None), host_cwd=str(tmp_path))
        missing = await refused(svc, cont("Q-077"))
        mine = await svc.submit(cont(original), mcp("s-1"), host_cwd=str(tmp_path))
    assert (other.status, other.code) == (404, "not_found")
    assert anonymous.status == 404
    assert missing.status == 404
    assert mine.fresh


@pytest.mark.parametrize(
    ("status", "session", "code", "words"),
    [
        (AskStatus.INTERRUPTED, "s-1", "continue_refused", "unknown"),
        (AskStatus.FAILED, None, "continue_refused", "no session"),
    ],
    ids=["interrupted", "no-session"],
)
async def test_an_unknown_or_sessionless_end_is_not_continued(
    tmp_path: Path, status: AskStatus, session: str | None, code: str, words: str
) -> None:
    original = await seed_finished(tmp_path / "state", cwd=tmp_path, status=status, session=session)
    async with service(tmp_path, {Vendor.CODEX: fake(Vendor.CODEX)}, run=False) as (svc, kernel):
        error = await refused(svc, cont(original))
        assert len(kernel.state.asks) == 1
    assert (error.status, error.code) == (409, code)
    assert words in error.reason
    assert "without continue_from" in error.hint


async def test_a_running_request_is_not_continued(tmp_path: Path) -> None:
    driver = fake(Vendor.CODEX, Hang())
    async with service(tmp_path, {Vendor.CODEX: driver}) as (svc, kernel):
        first = await svc.submit(ask(), CLI)
        await poll_until(lambda: kernel.state.asks[first.ids[0]].session is not None)
        error = await refused(svc, cont(first.ids[0]))
    assert (error.status, error.code) == (409, "continue_not_ready")
    assert "running" in error.reason
    assert "ask_get" in error.hint


async def test_a_queued_continuation_keeps_the_session_busy(tmp_path: Path) -> None:
    original = await seed_finished(tmp_path / "state", cwd=tmp_path)
    async with service(tmp_path, {Vendor.CODEX: fake(Vendor.CODEX)}, run=False) as (svc, _kernel):
        queued = await svc.submit(cont(original), CLI)
        busy = await refused(svc, cont(original, "more"))
        early = await refused(svc, cont(queued.ids[0], "more"))
    assert busy.code == "session_busy"
    assert f"Wait for {queued.ids[0]}" in busy.hint
    assert early.code == "continue_not_ready"


async def test_a_session_with_a_turn_left_running_is_not_continued(tmp_path: Path) -> None:
    driver = Lingers((), vendor=Vendor.CODEX, session="s-1")
    original = await seed_finished(tmp_path / "state", cwd=tmp_path)
    async with service(tmp_path, {Vendor.CODEX: driver}, run=False) as (svc, kernel):
        linger(svc, driver, "s-1")
        error = await refused(svc, cont(original))
        assert len(kernel.state.asks) == 1
    assert (error.status, error.code) == (409, "session_busy")
    assert "may still be running" in error.reason


@pytest.mark.parametrize(
    ("given", "field"),
    [
        ({"target": "claude"}, "target"),
        ({"model": "m-2"}, "model"),
        ({"effort": "low"}, "effort"),
        ({"cwd": "other"}, "cwd"),
    ],
    ids=["target", "model", "effort", "cwd"],
)
async def test_another_target_model_effort_or_folder_is_refused(
    tmp_path: Path, given: dict[str, str], field: str
) -> None:
    other = tmp_path / "other"
    other.mkdir()
    if given.get("cwd") == "other":
        given = {"cwd": str(other)}
    drivers = {Vendor.CODEX: fake(Vendor.CODEX), Vendor.CLAUDE: fake(Vendor.CLAUDE)}
    original = await seed_finished(
        tmp_path / "state",
        cwd=tmp_path,
        model=ModelReport(requested="m-1", resolved="m-1"),
        effort="high",
    )
    async with service(tmp_path, drivers, run=False) as (svc, _kernel):
        error = await refused(svc, cont(original, **given))
        same = await svc.submit(
            cont(original, target="codex", model="m-1", effort="high", cwd=str(tmp_path)), CLI
        )
    assert (error.status, error.code) == (422, "continue_mismatch")
    assert field in error.reason or field in error.hint
    assert same.fresh


def test_a_continuation_names_one_target_at_most() -> None:
    assert cont("Q-1").vendors() == ()
    assert cont("Q-1", targets=["agy"]).vendors() == (Vendor.AGY,)
    with pytest.raises(ValueError, match="continue_from"):
        cont("Q-1", targets=["agy", "codex"])
    with pytest.raises(ValueError, match="exactly one"):
        cont("Q-1", target="agy", targets=["agy"])


# ------------------------------------------------------------------ when resuming fails


@pytest.mark.parametrize("how", ["raises", "another-session"])
async def test_a_session_that_cannot_be_resumed_fails_and_never_opens(
    tmp_path: Path, how: str
) -> None:
    kind = ResumeFails if how == "raises" else ResumesAnother
    driver = kind((Reply("never"),), vendor=Vendor.CLAUDE)
    original = await seed_finished(tmp_path / "state", cwd=tmp_path, vendor=Vendor.CLAUDE)
    async with service(tmp_path, {Vendor.CLAUDE: driver}) as (svc, kernel):
        accepted = await svc.submit(cont(original), CLI)
        assert await svc.wait(accepted.ids, "all", 5)
        item = await svc.item(accepted.ids[0], CLI)
        assert finished_count(kernel, accepted.ids[0]) == 1
        later = await svc.submit(cont(accepted.ids[0], "try again"), CLI)
        assert await svc.wait(later.ids, "all", 5)
    assert item.status is AskStatus.FAILED
    assert item.reason is not None
    assert item.hint is not None
    assert "without continue_from" in item.hint
    assert opens(driver) == 0
    assert sent(driver) == []
    if how == "another-session":
        assert "another session" in item.reason
        assert ("close", "s-1-other") in [(c.method, c.session) for c in driver.calls]
    else:
        assert "could not be resumed" in item.reason
        assert "no conversation found" in item.reason  # the vendor's words, to the owner
    assert resumes(driver)[-1] == "s-1"  # the failed one is still the session's latest


@pytest.mark.parametrize("how", ["cancel", "time-limit"])
async def test_a_resume_that_hangs_is_cancelled_or_timed_out_without_opening(
    tmp_path: Path, how: str
) -> None:
    driver = ResumeHangs((), vendor=Vendor.AGY)
    limit = timedelta(milliseconds=50) if how == "time-limit" else None
    original = await seed_finished(tmp_path / "state", cwd=tmp_path, vendor=Vendor.AGY)
    async with service(tmp_path, {Vendor.AGY: driver}, max_runtime=limit, cancel_grace=0.05) as (
        svc,
        kernel,
    ):
        accepted = await svc.submit(cont(original), CLI)
        (follow,) = accepted.ids
        if how == "cancel":
            await poll_until(lambda: kernel.state.asks[follow].status is AskStatus.RUNNING)
            await svc.cancel(follow, CLI)
        assert await svc.wait(accepted.ids, "all", 10)
        item = await svc.item(follow, CLI)
    assert item.status is (AskStatus.CANCELLED if how == "cancel" else AskStatus.FAILED)
    if how == "time-limit":
        assert item.reason is not None
        assert "time limit" in item.reason
    assert opens(driver) == 0
    assert sent(driver) == []


async def test_a_turn_left_running_blocks_the_continuation_when_it_would_start(
    tmp_path: Path,
) -> None:
    driver = Lingers((Reply("never"),), vendor=Vendor.CODEX, session="s-1")
    original = await seed_finished(tmp_path / "state", cwd=tmp_path)
    async with service(tmp_path, {Vendor.CODEX: driver}, run=False) as (svc, _kernel):
        accepted = await svc.submit(cont(original), CLI)
        linger(svc, driver, "s-1")
        runner = asyncio.create_task(svc.run())
        try:
            assert await svc.wait(accepted.ids, "all", 5)
            item = await svc.item(accepted.ids[0], CLI)
        finally:
            runner.cancel()
            with pytest.raises(asyncio.CancelledError):
                await runner
    assert item.status is AskStatus.FAILED
    assert item.reason is not None
    assert "may still be running" in item.reason
    assert resumes(driver) == []
    assert opens(driver) == 0


# ------------------------------------------------------------------ the folder of an MCP request


async def test_an_mcp_folder_must_lie_in_the_callers_or_an_allowed_one(tmp_path: Path) -> None:
    host = tmp_path / "project"
    inside = host / "sub"
    inside.mkdir(parents=True)
    extra = tmp_path / "shared"
    extra.mkdir()
    outside = tmp_path / "elsewhere"
    outside.mkdir()
    driver = fake(Vendor.CODEX, Reply("a"), Reply("b"), Reply("c"), Reply("d"))
    who = mcp("s-1", Vendor.CLAUDE)
    async with service(tmp_path, {Vendor.CODEX: driver}, extra_dirs=(extra,)) as (svc, kernel):
        far = await refused(svc, ask(cwd=str(outside)), source=who, host_cwd=str(host))
        up = await refused(svc, ask(cwd=str(inside / "..")), source=who, host_cwd=str(inside))
        unsaid = await refused(svc, ask(cwd=str(inside)), source=who)
        ids = [
            *(await svc.submit(ask(cwd=str(inside)), who, host_cwd=str(host))).ids,
            *(await svc.submit(ask(), who, host_cwd=str(host))).ids,
            *(await svc.submit(ask(cwd=str(extra)), who, host_cwd=str(host))).ids,
            *(await svc.submit(ask(cwd=str(outside)), CLI)).ids,  # the user's own terminal
        ]
        assert await svc.wait(tuple(ids), "all", 5)
        text = event_text(kernel)
    assert (far.status, far.code) == (403, "cwd_not_authorized")
    assert up.code == "cwd_not_authorized"
    assert (unsaid.status, unsaid.code) == (422, "host_cwd_missing")
    worktrees = [c.spec.worktree for c in driver.calls if c.method == "open" and c.spec]
    assert sorted(worktrees) == sorted([inside, host, extra, outside])  # they run in parallel
    assert str(host) not in text


async def test_an_mcp_continuation_keeps_the_earlier_folder(tmp_path: Path) -> None:
    host = tmp_path / "project"
    host.mkdir()
    driver = fake(Vendor.CODEX, Reply("a"), Reply("b"))
    who = mcp("s-1", Vendor.CLAUDE)
    async with service(tmp_path, {Vendor.CODEX: driver}) as (svc, _k):
        first = await svc.submit(ask(), who, host_cwd=str(host))
        assert await svc.wait(first.ids, "all", 5)
        moved = await refused(svc, cont(first.ids[0], cwd=str(tmp_path)), source=who)
        again = await svc.submit(cont(first.ids[0]), who, host_cwd=str(host))
        assert await svc.wait(again.ids, "all", 5)
    assert moved.code == "continue_mismatch"
    specs = [c.spec.worktree for c in driver.calls if c.method in ("open", "resume") and c.spec]
    assert specs == [host, host]


async def test_continuation_refuses_revoked_extra_dir_after_restart(tmp_path: Path) -> None:
    host = tmp_path / "project"
    extra = tmp_path / "shared"
    host.mkdir()
    extra.mkdir()
    who = mcp("s-1", Vendor.CLAUDE)

    first_driver = fake(Vendor.CODEX, Reply("done in extra"))
    async with service(tmp_path, {Vendor.CODEX: first_driver}, extra_dirs=(extra,)) as (svc, _k):
        first = await svc.submit(ask(cwd=str(extra)), who, host_cwd=str(host))
        assert await svc.wait(first.ids, "all", 5)

    # Restart without extra_dirs (authorization revoked).
    second_driver = fake(Vendor.CODEX, Reply("must not run"), Reply("ok in host"))
    async with service(tmp_path, {Vendor.CODEX: second_driver}, extra_dirs=()) as (svc, _k):
        new_refused = await refused(svc, ask(cwd=str(extra)), source=who, host_cwd=str(host))
        cont_refused = await refused(svc, cont(first.ids[0]), source=who, host_cwd=str(host))
        assert new_refused.status == 403
        assert new_refused.code == "cwd_not_authorized"
        assert cont_refused.status == 403
        assert cont_refused.code == "cwd_not_authorized"
        assert second_driver.calls == []

        # CLI (the user directly) can still continue in extra.
        cli_cont = await svc.submit(cont(first.ids[0]), CLI)
        assert await svc.wait(cli_cont.ids, "all", 5)
        assert (await svc.item(cli_cont.ids[0], CLI)).status is AskStatus.SUCCEEDED

    assert [c.method for c in second_driver.calls if c.method == "open"] == []
    assert [c.spec.worktree for c in second_driver.calls if c.method == "resume" and c.spec] == [
        extra
    ]


# ------------------------------------------------------------------ agy's one follow-up

REFUSAL = (DeniedAction(action="run_command: npm install"),)


@pytest.mark.parametrize(
    ("second", "status", "answer"),
    [
        (Reply("did 1 and 3; 2 was refused"), AskStatus.SUCCEEDED, "did 1 and 3; 2 was refused"),
        (
            Reply("", denied=(DeniedAction(action="write: b"),), steps=("tried",)),
            AskStatus.PARTIAL,
            None,
        ),
    ],
    ids=["answers", "silent-again"],
)
async def test_a_silent_agy_turn_after_a_refusal_is_followed_up_once(
    tmp_path: Path, second: Reply, status: AskStatus, answer: str | None
) -> None:
    first = Reply("", denied=REFUSAL, steps=("wrote a.py",))
    driver = fake(Vendor.AGY, first, second, Reply("never sent"))
    async with service(tmp_path, {Vendor.AGY: driver}) as (svc, _k):
        accepted = await svc.submit(ask("agy"), CLI)
        assert await svc.wait(accepted.ids, "all", 5)
        item = await svc.item(accepted.ids[0], CLI)
    assert sent(driver) == ["hello", AGY_NUDGE]
    assert opens(driver) == 1
    assert item.status is status
    assert item.answer == answer
    assert item.denied_actions[0].action == "run_command: npm install"
    assert {d.kind for d in item.denied_actions} == {"no_approval"}
    assert len(item.denied_actions) == (1 if status is AskStatus.SUCCEEDED else 2)


@pytest.mark.parametrize(
    ("vendor", "step"),
    [
        (Vendor.CODEX, Reply("", denied=REFUSAL, steps=("x",))),
        (Vendor.CLAUDE, Reply("", denied=REFUSAL, steps=("x",))),
        (Vendor.AGY, Reply("an answer", denied=REFUSAL)),
        (Vendor.AGY, Reply("", steps=("x",))),
    ],
    ids=["codex", "claude", "answered", "no-refusal"],
)
async def test_no_follow_up_otherwise(tmp_path: Path, vendor: Vendor, step: Reply) -> None:
    driver = fake(vendor, step, Reply("never sent"))
    async with service(tmp_path, {vendor: driver}) as (svc, _k):
        accepted = await svc.submit(ask(vendor.value), CLI)
        assert await svc.wait(accepted.ids, "all", 5)
    assert sent(driver) == ["hello"]


class StopsAfterTheTurn(FakeDriver):
    """Asks for the request's stop, or lets its time run out, as its turn ends."""

    def __init__(self, steps: tuple[ScriptStep, ...], how: str) -> None:
        super().__init__(steps, vendor=Vendor.AGY)
        self.how = how
        self.svc: AskService | None = None

    async def observe(self, s: Session, *, final: bool) -> DelegateObservation:
        if final and self.svc is not None:
            if self.how == "cancel":
                await self.svc.cancel("Q-001", CLI)
            else:
                await asyncio.sleep(0.1)  # past the 50 ms limit (the deadline is absolute)
        return await super().observe(s, final=final)


@pytest.mark.parametrize("how", ["cancel", "time-limit"])
async def test_no_follow_up_after_a_cancel_or_the_time_limit(tmp_path: Path, how: str) -> None:
    driver = StopsAfterTheTurn((Reply("", denied=REFUSAL), Reply("never sent")), how)
    limit = timedelta(milliseconds=50) if how == "time-limit" else None
    async with service(tmp_path, {Vendor.AGY: driver}, max_runtime=limit) as (svc, _k):
        driver.svc = svc
        accepted = await svc.submit(ask("agy"), CLI)
        assert await svc.wait(accepted.ids, "all", 5)
        item = await svc.item(accepted.ids[0], CLI)
    assert sent(driver) == ["hello"]
    assert item.status is not AskStatus.SUCCEEDED


@pytest.mark.parametrize("is_continuation", [True, False])
async def test_queued_mcp_request_refused_after_extra_dir_revoked_and_restart(
    tmp_path: Path, is_continuation: bool
) -> None:
    from orchestra.kernel.clock import ManualClock  # noqa: PLC0415
    from orchestra.schemas.events import KernelActor  # noqa: PLC0415
    from orchestra.schemas.payloads import VendorPaused, typed_draft  # noqa: PLC0415

    host = tmp_path / "project"
    extra = tmp_path / "shared"
    host.mkdir()
    extra.mkdir()
    who = mcp("s-1", Vendor.CLAUDE)
    paused_clock = ManualClock()

    first_driver = fake(Vendor.CODEX, Reply("done in extra"))
    async with service(
        tmp_path, {Vendor.CODEX: first_driver}, clock=paused_clock, extra_dirs=(extra,)
    ) as (svc, kernel):
        first = await svc.submit(ask(cwd=str(extra)), who, host_cwd=str(host))
        assert await svc.wait(first.ids, "all", 5)

        until = paused_clock.now() + timedelta(hours=1)
        pause = VendorPaused(vendor=Vendor.CODEX, until=until, resume_at=until)
        await kernel.emit(typed_draft(pause, actor=KernelActor()))

        queued_req = cont(first.ids[0]) if is_continuation else ask(cwd=str(extra))
        queued = await svc.submit(queued_req, who, host_cwd=str(host))
        allowed_queued = await svc.submit(
            ask(cwd=str(host)), mcp("s-2", Vendor.CLAUDE), host_cwd=str(host)
        )
        assert (await svc.item(queued.ids[0], who)).status is AskStatus.QUEUED

    # Restart after quota unpauses, with extra_dirs revoked.
    after = ManualClock(paused_clock.now() + timedelta(hours=2))
    second_driver = fake(Vendor.CODEX, Reply("allowed ran"))
    async with service(tmp_path, {Vendor.CODEX: second_driver}, clock=after, extra_dirs=()) as (
        svc,
        _k,
    ):
        assert await svc.wait((*queued.ids, *allowed_queued.ids), "all", 5)
        revoked_item = await svc.item(queued.ids[0], who)
        allowed_item = await svc.item(allowed_queued.ids[0], mcp("s-2", Vendor.CLAUDE))

    assert revoked_item.status is AskStatus.FAILED
    assert revoked_item.reason is not None
    assert "no longer authorized" in revoked_item.reason
    assert allowed_item.status is AskStatus.SUCCEEDED
    assert [
        c.spec.worktree for c in second_driver.calls if c.method in ("open", "resume") and c.spec
    ] == [host]


async def test_legacy_queued_mcp_request_without_host_cwd_is_refused_on_restart(
    tmp_path: Path,
) -> None:
    import json  # noqa: PLC0415

    from orchestra.kernel.clock import ManualClock  # noqa: PLC0415
    from orchestra.kernel.personal_asks import ASKS_DIR, REQUEST_FILE  # noqa: PLC0415
    from orchestra.schemas.events import KernelActor  # noqa: PLC0415
    from orchestra.schemas.payloads import VendorPaused, typed_draft  # noqa: PLC0415

    host = tmp_path / "project"
    extra = tmp_path / "shared"
    host.mkdir()
    extra.mkdir()
    who = mcp("s-1", Vendor.CLAUDE)
    clock = ManualClock()

    first_driver = fake(Vendor.CODEX, Reply("done"))
    async with service(
        tmp_path, {Vendor.CODEX: first_driver}, clock=clock, extra_dirs=(extra,)
    ) as (
        svc,
        kernel,
    ):
        done_ask = await svc.submit(ask(cwd=str(extra)), who, host_cwd=str(host))
        assert await svc.wait(done_ask.ids, "all", 5)

        until = clock.now() + timedelta(hours=1)
        await kernel.emit(
            typed_draft(
                VendorPaused(vendor=Vendor.CODEX, until=until, resume_at=until), actor=KernelActor()
            )
        )
        queued_mcp = await svc.submit(ask(cwd=str(extra)), who, host_cwd=str(host))
        queued_cli = await svc.submit(ask(cwd=str(extra)), CLI)

    # Simulate legacy request.json files written without host_cwd.
    for ask_id in (done_ask.ids[0], queued_mcp.ids[0]):
        req_path = tmp_path / "state" / ASKS_DIR / ask_id / REQUEST_FILE
        raw = json.loads(req_path.read_text(encoding="utf-8"))
        raw.pop("host_cwd", None)
        req_path.write_text(json.dumps(raw), encoding="utf-8")

    after = ManualClock(clock.now() + timedelta(hours=2))
    second_driver = fake(Vendor.CODEX, Reply("cli ran"))
    async with service(tmp_path, {Vendor.CODEX: second_driver}, clock=after, extra_dirs=()) as (
        svc,
        _k,
    ):
        assert await svc.wait((*queued_mcp.ids, *queued_cli.ids), "all", 5)
        mcp_item = await svc.item(queued_mcp.ids[0], who)
        cli_item = await svc.item(queued_cli.ids[0], CLI)
        old_item = await svc.item(done_ask.ids[0], who)

    assert mcp_item.status is AskStatus.FAILED
    assert mcp_item.reason is not None and "not recorded" in mcp_item.reason
    assert cli_item.status is AskStatus.SUCCEEDED
    assert old_item.status is AskStatus.SUCCEEDED
    assert [c.spec.task for c in second_driver.calls if c.method == "open" and c.spec] == [
        queued_cli.ids[0]
    ]
