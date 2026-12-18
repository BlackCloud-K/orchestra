"""W11 (T-141): Personal Console V2 recovery, directories and read-only operation."""

from __future__ import annotations

from collections.abc import AsyncGenerator
from datetime import UTC, datetime, timedelta
from pathlib import Path

from test_personal_console_e2e import (
    MemberFakeDriver,
    make_member_drivers,
    serve_personal,
    wait_conversation,
)

from orchestra.drivers.base import (
    DriverEvent,
    ErrorEvent,
    ExecutionError,
    RateLimitError,
    Session,
    TurnStarted,
)
from orchestra.drivers.fake import Crash, FakeDriver, Hang, NeedsApproval, Reply
from orchestra.schemas.common import Vendor
from orchestra.schemas.console import (
    ApprovalKind,
    ApprovalOption,
    ApprovalOutcome,
    ApprovalPrompt,
    ConversationSummary,
    MemberStatus,
    MemberView,
    ProjectView,
    TurnEndReason,
    TurnOutcome,
    TurnPhase,
)

from support import poll_until


async def test_restart_recovery_and_zero_overhead_readonly(tmp_path: Path) -> None:
    """ACC-27 & ACC-29: restart cancels open approvals, interrupts running turns with
    partial text, never auto-re-dispatches, and read-only browsing makes 0 driver calls."""
    prompt = ApprovalPrompt(
        kind=ApprovalKind.COMMAND,
        title="Approve",
        detail="rm -rf",
        options=(
            ApprovalOption(id="allow", label="Allow", allow=True),
            ApprovalOption(id="deny", label="Deny", allow=False),
        ),
    )
    partial_sentinel = "PARTIAL-BEFORE-RESTART-99"
    d1_before = MemberFakeDriver(
        [
            Reply("FIRST-DONE-BEFORE-RESTART"),
            NeedsApproval(
                prompt,
                allowed=Reply("should-not-run"),
                refused=Reply("should-not-run"),
                steps=(partial_sentinel,),
            ),
        ],
        vendor=Vendor.CLAUDE,
    )
    async with serve_personal(
        tmp_path, member_drivers=make_member_drivers(per_member={"C-0001.m1": d1_before})
    ) as h:
        c = ConversationSummary.model_validate(
            (await h.client.post("/console/conversations", json={"title": "Restart Test"})).json()
        ).id
        m1 = MemberView.model_validate(
            (
                await h.client.post(
                    f"/console/conversations/{c}/members", json={"vendor": "claude"}
                )
            ).json()
        ).id
        await h.client.post(
            f"/console/conversations/{c}/messages",
            json={"client_key": "k1", "text": "hello", "recipients": [m1], "mode": "single"},
        )
        await wait_conversation(h.client, c, lambda v: len(v.messages) == 2)

        # Start turn 2 which enters awaiting_approval with partial_sentinel.
        await h.client.post(
            f"/console/conversations/{c}/messages",
            json={
                "client_key": "k2",
                "text": "needs approval",
                "recipients": [m1],
                "mode": "single",
            },
        )
        await poll_until(lambda: len(h.kernel.state.console.approvals) == 1, limit=5)
        await wait_conversation(h.client, c, lambda v: v.turns[-1].partial_text == partial_sentinel)
        c2 = ConversationSummary.model_validate(
            (await h.client.post("/console/conversations", json={"title": "Read-only"})).json()
        ).id

    # Restart service with a fresh FakeDriver: zero calls must be made on startup or read-only ops.
    d1_after = FakeDriver([], vendor=Vendor.CLAUDE)
    async with serve_personal(
        tmp_path, member_drivers=make_member_drivers(per_member={"C-0001.m1": d1_after})
    ) as h:
        assert len(d1_after.calls) == 0
        assert (await h.client.get("/console/projects")).status_code == 200
        assert (await h.client.get("/console/conversations")).status_code == 200
        assert (await h.client.get("/console/approvals")).json() == []
        v = await wait_conversation(h.client, c, lambda view: True)
        assert (await h.client.get(f"/console/conversations/{c2}")).status_code == 200
        assert (await h.client.get(f"/console/conversations/{c}")).status_code == 200
        assert len(d1_after.calls) == 0

        t2 = next(t for t in v.turns if t.round == 2)
        assert t2.outcome == TurnOutcome.INTERRUPTED
        assert t2.reason_code == TurnEndReason.RESTART
        assert t2.partial_text == partial_sentinel
        assert h.kernel.state.console.approvals["C-0001.a1"].outcome == ApprovalOutcome.CANCELLED

        # Generic /events and events.jsonl must never leak private text.
        events_jsonl = h.kernel.paths.events.read_text(encoding="utf-8")
        assert partial_sentinel not in events_jsonl
        assert "FIRST-DONE-BEFORE-RESTART" not in events_jsonl


class FaultDriver(FakeDriver):
    """Inject a rate result after progress and resume rejection before acknowledgement."""

    def rate_limit(self, resets_at: datetime) -> None:
        active = [state for state in self._sessions.values() if state.active is not None]
        (state,) = active
        turn = state.active
        state.active = None
        state.queue.put_nowait(
            ErrorEvent(turn=turn, error=RateLimitError(resets_at=resets_at, raw="429 limit"))
        )

    async def events(self, s: Session) -> AsyncGenerator[DriverEvent]:
        resumed = self.calls[-1].method == "send" and any(
            call.method == "resume" and call.session == s.id for call in self.calls
        )
        skipped: TurnStarted | None = None
        async for event in super().events(s):
            if resumed and isinstance(event, TurnStarted):
                skipped = event
                continue
            if skipped is not None:
                if not (
                    isinstance(event, ErrorEvent)
                    and isinstance(event.error, ExecutionError)
                    and event.error.resume_failed
                ):
                    yield skipped
                skipped = None
            yield event


async def test_rate_limit_crash_and_resume_failed(tmp_path: Path) -> None:
    """ACC-27: preserve partials and rebind after a native resume rejection."""
    now = datetime(2026, 12, 15, 13, 0, tzinfo=UTC)
    reset_time = now + timedelta(hours=2)
    d1 = FaultDriver(
        [
            Reply("initial"),
            Hang(steps=("partial-rate-limit",)),
            Crash(steps=("partial-crash",)),
            ExecutionError(category="fatal", raw="session expired", resume_failed=True),
            Reply("rebound-from-zero"),
        ],
        vendor=Vendor.CODEX,
    )
    d2 = FakeDriver([Reply("c2-ok")], vendor=Vendor.CODEX)

    async with serve_personal(
        tmp_path,
        member_drivers=make_member_drivers(per_member={"C-0001.m1": d1, "C-0002.m1": d2}),
        max_live_sessions=1,
        now=now,
    ) as h:
        c1 = ConversationSummary.model_validate(
            (await h.client.post("/console/conversations", json={"title": "Errors"})).json()
        ).id
        m1 = MemberView.model_validate(
            (
                await h.client.post(
                    f"/console/conversations/{c1}/members", json={"vendor": "codex"}
                )
            ).json()
        ).id

        # 1. Initial turn succeeds.
        await h.client.post(
            f"/console/conversations/{c1}/messages",
            json={"client_key": "e1", "text": "USER-MSG-1", "recipients": [m1], "mode": "single"},
        )
        await wait_conversation(h.client, c1, lambda v: len(v.messages) == 2)

        # 2. RateLimitError -> member PAUSED with resets_at, no auto-retry.
        await h.client.post(
            f"/console/conversations/{c1}/messages",
            json={"client_key": "e2", "text": "USER-MSG-2", "recipients": [m1], "mode": "single"},
        )
        await wait_conversation(
            h.client, c1, lambda v: v.turns[-1].partial_text == "partial-rate-limit"
        )
        d1.rate_limit(reset_time)
        v_rl = await wait_conversation(
            h.client,
            c1,
            lambda v: any(t.round == 2 and t.phase == TurnPhase.ENDED for t in v.turns),
        )
        assert v_rl.members[0].status == MemberStatus.PAUSED
        assert v_rl.members[0].resets_at == reset_time
        t2 = next(t for t in v_rl.turns if t.round == 2)
        assert t2.reason_code == TurnEndReason.RATE_LIMITED
        assert t2.resets_at == reset_time
        assert any(m.id == t2.message and m.text == "partial-rate-limit" for m in v_rl.messages)
        assert [call.method for call in d1.calls].count("send") == 2
        h.clock.advance(timedelta(hours=2))

        # 3. Crash -> CRASHED with partial text preserved.
        await h.client.post(
            f"/console/conversations/{c1}/messages",
            json={"client_key": "e3", "text": "USER-MSG-3", "recipients": [m1], "mode": "single"},
        )
        v_crash = await wait_conversation(
            h.client,
            c1,
            lambda v: any(t.round == 3 and t.phase == TurnPhase.ENDED for t in v.turns),
        )
        t3 = next(t for t in v_crash.turns if t.round == 3)
        assert t3.reason_code == TurnEndReason.CRASHED
        assert any(m.id == t3.message and m.text == "partial-crash" for m in v_crash.messages)

        # A native resume rejection forces the next user turn to bind a new generation.
        c2 = ConversationSummary.model_validate(
            (await h.client.post("/console/conversations", json={"title": "Evict"})).json()
        ).id
        m2 = MemberView.model_validate(
            (
                await h.client.post(
                    f"/console/conversations/{c2}/members", json={"vendor": "codex"}
                )
            ).json()
        ).id
        await h.client.post(
            f"/console/conversations/{c2}/messages",
            json={"client_key": "c2", "text": "evict", "recipients": [m2], "mode": "single"},
        )
        await wait_conversation(h.client, c2, lambda v: len(v.messages) == 2)

        await h.client.post(
            f"/console/conversations/{c1}/messages",
            json={"client_key": "e4", "text": "USER-MSG-4", "recipients": [m1], "mode": "single"},
        )
        v_rf = await wait_conversation(
            h.client,
            c1,
            lambda v: any(t.round == 4 and t.phase == TurnPhase.ENDED for t in v.turns),
        )
        t4 = next(t for t in v_rf.turns if t.round == 4)
        assert t4.reason_code == TurnEndReason.RESUME_FAILED

        await h.client.post(
            f"/console/conversations/{c1}/messages",
            json={"client_key": "e5", "text": "USER-MSG-5", "recipients": [m1], "mode": "single"},
        )
        v_rebound = await wait_conversation(
            h.client, c1, lambda v: any(m.text == "rebound-from-zero" for m in v.messages)
        )
        assert v_rebound.members[0].generation == 2
        last_send = [c for c in d1.calls if c.method == "send"][-1]
        assert last_send.input is not None
        assert "USER-MSG-1" in last_send.input.text
        assert "USER-MSG-5" in last_send.input.text


async def test_project_directory_and_busy_move_rejected(tmp_path: Path) -> None:
    """ACC-28: project conversation uses project dir; moving a busy conversation returns 409."""
    proj_dir = tmp_path / "my-project"
    proj_dir.mkdir()
    d1 = FakeDriver([Hang(), Reply("old-dir-still-usable")], vendor=Vendor.CODEX)
    d2 = FakeDriver([Reply("independent")], vendor=Vendor.CODEX)

    async with serve_personal(
        tmp_path, member_drivers=make_member_drivers(per_member={"C-0001.m1": d1, "C-0002.m1": d2})
    ) as h:
        r_proj = await h.client.post(
            "/console/projects", json={"path": str(proj_dir), "title": "MyProj"}
        )
        assert r_proj.status_code == 200, r_proj.text
        p1 = ProjectView.model_validate(r_proj.json()).id

        c1 = ConversationSummary.model_validate(
            (
                await h.client.post(
                    "/console/conversations", json={"title": "InProj", "project": p1}
                )
            ).json()
        ).id
        m1 = MemberView.model_validate(
            (
                await h.client.post(
                    f"/console/conversations/{c1}/members", json={"vendor": "codex"}
                )
            ).json()
        ).id

        await h.client.post(
            f"/console/conversations/{c1}/messages",
            json={"client_key": "p1", "text": "work in proj", "recipients": [m1], "mode": "single"},
        )
        await wait_conversation(
            h.client, c1, lambda v: any(t.phase == TurnPhase.STARTED for t in v.turns)
        )

        # The project supplies the working directory without publishing it in the log.
        open_call = next(call for call in d1.calls if call.method == "open")
        assert open_call.spec is not None and open_call.spec.worktree == proj_dir.resolve()
        events_jsonl = h.kernel.paths.events.read_text(encoding="utf-8")
        assert str(proj_dir) not in events_jsonl

        # Moving a busy conversation returns 409.
        r_move = await h.client.patch(f"/console/conversations/{c1}", json={"project": "none"})
        assert r_move.status_code == 409
        assert "cannot move while" in r_move.text

        # A directory-bound session keeps working in its original folder.
        await d1.complete(Reply("proj-done"))
        await wait_conversation(h.client, c1, lambda v: len(v.messages) == 2)
        r_bound = await h.client.patch(f"/console/conversations/{c1}", json={"project": "none"})
        assert r_bound.status_code == 409
        assert "Start a new conversation" in r_bound.text
        done = await wait_conversation(h.client, c1, lambda v: v.conversation.project == p1)
        assert any(m.text == "proj-done" for m in done.messages)
        r = await h.client.post(
            f"/console/conversations/{c1}/messages",
            json={
                "client_key": "p2",
                "text": "continue old directory",
                "recipients": [m1],
                "mode": "single",
            },
        )
        assert r.status_code == 200, r.text
        await wait_conversation(
            h.client, c1, lambda v: any(m.text == "old-dir-still-usable" for m in v.messages)
        )
        sends = [call for call in d1.calls if call.method == "send"]
        assert sends[0].session == sends[1].session

        # An unbound conversation can move out of a project and work independently.
        r = await h.client.post("/console/conversations", json={"title": "Move me", "project": p1})
        assert r.status_code == 200, r.text
        c2 = ConversationSummary.model_validate(r.json()).id
        r = await h.client.patch(f"/console/conversations/{c2}", json={"project": "none"})
        assert r.status_code == 200, r.text
        assert ConversationSummary.model_validate(r.json()).project is None
        r = await h.client.post(f"/console/conversations/{c2}/members", json={"vendor": "codex"})
        assert r.status_code == 200, r.text
        m2 = MemberView.model_validate(r.json()).id
        r = await h.client.post(
            f"/console/conversations/{c2}/messages",
            json={
                "client_key": "ind",
                "text": "work independently",
                "recipients": [m2],
                "mode": "single",
            },
        )
        assert r.status_code == 200, r.text
        await wait_conversation(
            h.client, c2, lambda v: any(m.text == "independent" for m in v.messages)
        )
        independent_open = next(call for call in d2.calls if call.method == "open")
        assert independent_open.spec is not None
        assert independent_open.spec.worktree == (h.chats_root / c2).resolve()


async def test_expired_approval_refuses_late_answer(tmp_path: Path) -> None:
    prompt = ApprovalPrompt(
        kind=ApprovalKind.COMMAND,
        title="Run a check",
        detail="check build",
        options=(
            ApprovalOption(id="allow", label="Allow", allow=True),
            ApprovalOption(id="deny", label="Deny", allow=False),
        ),
    )
    driver = MemberFakeDriver(
        [NeedsApproval(prompt, Reply("unexpected"), Reply("expired-and-refused"))],
        vendor=Vendor.CODEX,
    )
    async with serve_personal(
        tmp_path,
        approval_minutes=1,
        member_drivers=make_member_drivers(per_member={"C-0001.m1": driver}),
    ) as h:
        response = await h.client.post("/console/conversations", json={"title": "Expiry"})
        assert response.status_code == 200, response.text
        c = ConversationSummary.model_validate(response.json()).id
        response = await h.client.post(
            f"/console/conversations/{c}/members", json={"vendor": "codex"}
        )
        assert response.status_code == 200, response.text
        m = MemberView.model_validate(response.json()).id
        response = await h.client.post(
            f"/console/conversations/{c}/messages",
            json={"client_key": "approval", "text": "go", "recipients": [m], "mode": "single"},
        )
        assert response.status_code == 200, response.text
        waiting = await wait_conversation(h.client, c, lambda v: len(v.approvals) == 1)
        approval = waiting.approvals[0].approval
        h.clock.advance(timedelta(minutes=1))
        response = await h.client.post(
            f"/console/approvals/{approval}:resolve", json={"option_id": "allow"}
        )
        assert response.status_code == 409, response.text
        assert h.kernel.state.console.approvals[approval].outcome == ApprovalOutcome.EXPIRED
        await wait_conversation(
            h.client, c, lambda v: any(m.text == "expired-and-refused" for m in v.messages)
        )
        assert driver.answers == ["deny"]
