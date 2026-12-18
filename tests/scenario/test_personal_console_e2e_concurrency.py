"""W11 (T-141): Personal Console V2 concurrency, identity & delegation isolation (ACC-25)."""

from __future__ import annotations

from pathlib import Path

from test_personal_console_e2e import (
    MemberFakeDriver,
    make_member_drivers,
    serve_personal,
    wait_conversation,
)

from orchestra.drivers.fake import FakeDriver, Hang, NeedsApproval, Reply
from orchestra.mcp.personal import PersonalMcpServer
from orchestra.schemas.common import Vendor
from orchestra.schemas.console import (
    ApprovalKind,
    ApprovalOption,
    ApprovalPrompt,
    ApprovalView,
    AskParent,
    ConversationSummary,
    DelegationStatus,
    MemberView,
    TurnOutcome,
    TurnPhase,
)
from orchestra.schemas.personal import AskGetResponse, AskResponse, AskStatus

from support import poll_until


async def test_two_conversations_same_vendor_concurrent_isolation(tmp_path: Path) -> None:
    """ACC-25 & PCH-02: two conversations using Claude concurrently do not block or cross-talk."""
    prompt = ApprovalPrompt(
        kind=ApprovalKind.COMMAND,
        title="Approve",
        detail="echo hi",
        options=(
            ApprovalOption(id="allow", label="Allow", allow=True),
            ApprovalOption(id="deny", label="Deny", allow=False),
        ),
    )
    d1 = MemberFakeDriver(
        [
            NeedsApproval(
                prompt, allowed=Reply("c1-allowed"), refused=Reply("c1-denied"), steps=("asking",)
            )
        ],
        vendor=Vendor.CLAUDE,
    )
    d2 = FakeDriver([Hang(steps=("working",))], vendor=Vendor.CLAUDE)

    async with serve_personal(
        tmp_path, member_drivers=make_member_drivers(per_member={"C-0001.m1": d1, "C-0002.m1": d2})
    ) as h:
        c1 = ConversationSummary.model_validate(
            (await h.client.post("/console/conversations", json={"title": "C1"})).json()
        ).id
        c2 = ConversationSummary.model_validate(
            (await h.client.post("/console/conversations", json={"title": "C2"})).json()
        ).id
        m1 = MemberView.model_validate(
            (
                await h.client.post(
                    f"/console/conversations/{c1}/members", json={"vendor": "claude"}
                )
            ).json()
        ).id
        m2 = MemberView.model_validate(
            (
                await h.client.post(
                    f"/console/conversations/{c2}/members", json={"vendor": "claude"}
                )
            ).json()
        ).id

        # Start both concurrently.
        await h.client.post(
            f"/console/conversations/{c1}/messages",
            json={
                "client_key": "c1-k1",
                "text": "msg for c1",
                "recipients": [m1],
                "mode": "single",
            },
        )
        await h.client.post(
            f"/console/conversations/{c2}/messages",
            json={
                "client_key": "c2-k1",
                "text": "msg for c2",
                "recipients": [m2],
                "mode": "single",
            },
        )

        await poll_until(lambda: len(h.kernel.state.console.approvals) == 1)
        await wait_conversation(
            h.client, c2, lambda v: any(t.phase == TurnPhase.STARTED for t in v.turns)
        )

        # Native session ids are distinct.
        s1 = h.kernel.state.console.members[m1].session
        s2 = h.kernel.state.console.members[m2].session
        assert s1 is not None and s2 is not None and s1 != s2

        msg1, msg2 = (
            next(call for call in driver.calls if call.method == "send") for driver in (d1, d2)
        )
        assert msg1.input is not None and msg2.input is not None
        assert "msg for c1" in msg1.input.text and "msg for c2" not in msg1.input.text
        assert "msg for c2" in msg2.input.text and "msg for c1" not in msg2.input.text
        cursor1 = h.kernel.state.console.members[m1].cursor
        cursor2 = h.kernel.state.console.members[m2].cursor
        assert 0 < cursor1 < cursor2

        # Stop c2 while c1 is awaiting approval: c1's approval stays open, c2 stops.
        v2 = await wait_conversation(h.client, c2, lambda v: len(v.turns) == 1)
        await h.client.post(f"/console/turns/{v2.turns[0].turn}:stop")
        await wait_conversation(h.client, c2, lambda v: v.turns[0].outcome == TurnOutcome.STOPPED)
        approvals = [
            ApprovalView.model_validate(a)
            for a in (await h.client.get("/console/approvals")).json()
        ]
        assert len(approvals) == 1
        assert approvals[0].binding.conversation == c1
        assert h.kernel.state.console.members[m1].cursor == cursor1
        assert h.kernel.state.console.members[m2].cursor == cursor2

        # Resolve c1's approval -> c1 completes without seeing c2's messages.
        await h.client.post(
            f"/console/approvals/{approvals[0].approval}:resolve", json={"option_id": "allow"}
        )
        v1 = await wait_conversation(
            h.client, c1, lambda v: any(m.text == "c1-allowed" for m in v.messages)
        )
        assert all("msg for c2" not in m.text for m in v1.messages)


async def test_three_initiators_cross_delegate_with_saturated_ask_pool_no_deadlock(
    tmp_path: Path,
) -> None:
    """ACC-25 (I-1, I-2, I-3): 3 foreground members running + ask pool saturated (total=1)
    all complete without deadlock, keep independent parent attribution, and cannot cross-read."""
    d1 = FakeDriver([Hang(steps=("working-1",))], vendor=Vendor.CLAUDE)
    d2 = FakeDriver([Hang(steps=("working-2",))], vendor=Vendor.CLAUDE)
    d3 = FakeDriver([Hang()], vendor=Vendor.CODEX)

    child = FakeDriver([Hang()], vendor=Vendor.CLAUDE)

    async with serve_personal(
        tmp_path,
        member_drivers=make_member_drivers(
            per_member={"C-0001.m1": d1, "C-0002.m1": d2, "C-0003.m1": d3}
        ),
        ask_total=1,
    ) as h:
        # Occupy the single ask slot until the other submissions are observed queued.
        delegate_drivers = h.services.asks._drivers  # pyright: ignore[reportPrivateUsage]
        delegate_drivers[Vendor.CLAUDE] = child
        # Verify a delegated session cannot dispatch again through its MCP tool.
        delegate_env = h.services.asks._env  # pyright: ignore[reportPrivateUsage]
        assert delegate_env.get("ORCHESTRA_DELEGATED") == "1"
        delegated = PersonalMcpServer(Vendor.CLAUDE, env=delegate_env)
        refusal = delegated.call_tool({"name": "ask", "arguments": {"target": "codex"}})
        assert refusal["isError"] is True
        assert "delegate recursively" in str(refusal["content"])

        convs: list[tuple[str, str, str]] = []
        for idx, vendor in enumerate(("claude", "claude", "codex"), start=1):
            c = ConversationSummary.model_validate(
                (await h.client.post("/console/conversations", json={"title": f"D{idx}"})).json()
            ).id
            m = MemberView.model_validate(
                (
                    await h.client.post(
                        f"/console/conversations/{c}/members", json={"vendor": vendor}
                    )
                ).json()
            ).id
            await h.client.post(
                f"/console/conversations/{c}/messages",
                json={
                    "client_key": f"k-{idx}",
                    "text": f"go {idx}",
                    "recipients": [m],
                    "mode": "single",
                },
            )
            await wait_conversation(
                h.client, c, lambda view: any(t.phase == TurnPhase.STARTED for t in view.turns)
            )
            sess = h.kernel.state.console.members[m].session
            assert sess is not None
            convs.append((c, m, sess))

        # All 3 foreground members are Hang()ing; now each delegates while ask_total=1.
        # C-0001.m1 (Claude) delegates to Claude (same-vendor parent-child, I-2).
        # C-0002.m1 (Claude) delegates to Codex (I-1).
        # C-0003.m1 (Codex) delegates to agy (I-3).
        targets = (Vendor.CLAUDE, Vendor.CODEX, Vendor.AGY)
        ask_ids: list[str] = []
        for (c, m, sess), caller_vendor, target in zip(
            convs, (Vendor.CLAUDE, Vendor.CLAUDE, Vendor.CODEX), targets, strict=True
        ):
            r = await h.client.post(
                "/asks",
                headers=h.mcp_headers(caller_vendor, sess),
                json={
                    "target": target.value,
                    "prompt": f"subtask from {m}",
                    "wait_seconds": 0,
                    "request_key": f"req-{m}",
                    "host_cwd": str(h.chats_root / c),
                },
            )
            assert r.status_code in (200, 202), r.text
            ask_ids.append(AskResponse.model_validate(r.json()).items[0].id)

        for (c, _, _), ask_id, status in zip(
            convs,
            ask_ids,
            (DelegationStatus.RUNNING, DelegationStatus.DISPATCHED, DelegationStatus.DISPATCHED),
            strict=True,
        ):
            await wait_conversation(
                h.client,
                c,
                lambda view, aid=ask_id, expected=status: any(
                    d.ask_id == aid and d.status == expected for d in view.delegations
                ),
            )
        await poll_until(lambda: any(call.method == "send" for call in child.calls), limit=5)
        same_vendor_child = next(call for call in child.calls if call.method == "send")
        assert same_vendor_child.session != convs[0][2]
        assert await child.complete(Reply("same-vendor child done")) == 1

        # All 3 queued asks must finish even though all 3 foreground members are still Hang()ing.
        for (c, m, _), ask_id in zip(convs, ask_ids, strict=True):
            v = await wait_conversation(
                h.client,
                c,
                lambda view, aid=ask_id: any(
                    d.ask_id == aid and d.status == DelegationStatus.DONE_UNCLAIMED
                    for d in view.delegations
                ),
            )
            deleg = next(d for d in v.delegations if d.ask_id == ask_id)
            assert deleg.parent == AskParent(member=m, turn=v.turns[0].turn)

        # Cross-reading another member's ask returns 404 (I-1).
        r_cross = await h.client.post(
            "/asks:get",
            headers=h.mcp_headers(Vendor.CLAUDE, convs[0][2]),
            json={"ids": [ask_ids[1]], "wait_seconds": 0},
        )
        assert r_cross.status_code == 404

        # Each member retrieves its own ask -> HANDED_BACK.
        for (c, _m, sess), caller_vendor, ask_id in zip(
            convs, (Vendor.CLAUDE, Vendor.CLAUDE, Vendor.CODEX), ask_ids, strict=True
        ):
            r_get = await h.client.post(
                "/asks:get",
                headers=h.mcp_headers(caller_vendor, sess),
                json={"ids": [ask_id], "wait_seconds": 0},
            )
            assert r_get.status_code == 200
            assert (
                AskGetResponse.model_validate(r_get.json()).items[0].status == AskStatus.SUCCEEDED
            )
            await wait_conversation(
                h.client,
                c,
                lambda view, aid=ask_id: any(
                    d.ask_id == aid and d.status == DelegationStatus.HANDED_BACK
                    for d in view.delegations
                ),
            )

        for idx, ((c, _, _), driver) in enumerate(zip(convs, (d1, d2, d3), strict=True), 1):
            text = f"done {idx}"
            assert await driver.complete(Reply(text)) == 1
            await wait_conversation(
                h.client, c, lambda v, expected=text: any(m.text == expected for m in v.messages)
            )
