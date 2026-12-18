"""T-181: a finished delegation is handed back to the console member that asked for it, through
the real personal app with scripted drivers (no CLI, no network)."""

from pathlib import Path

import httpx
from test_personal_console_e2e import (
    PersonalAppHarness,
    make_member_drivers,
    serve_personal,
    wait_conversation,
)

from orchestra.drivers.fake import FakeDriver, Hang, Reply
from orchestra.schemas.common import Vendor
from orchestra.schemas.console import (
    ConversationSummary,
    ConversationView,
    DelegationStatus,
    MemberView,
    TurnPhase,
)
from orchestra.schemas.personal import AskResponse

from support import poll_until


async def start(h: PersonalAppHarness, client: httpx.AsyncClient) -> tuple[str, str, str]:
    r = await client.post("/console/conversations", json={"title": "wake"})
    conversation = ConversationSummary.model_validate(r.json()).id
    r = await client.post(
        f"/console/conversations/{conversation}/members", json={"vendor": "claude"}
    )
    member = MemberView.model_validate(r.json()).id
    return conversation, member, member


async def say(
    client: httpx.AsyncClient, conversation: str, member: str, text: str, key: str
) -> None:
    r = await client.post(
        f"/console/conversations/{conversation}/messages",
        json={"client_key": key, "text": text, "recipients": [member], "mode": "single"},
    )
    assert r.status_code == 200, r.text


async def delegate(h: PersonalAppHarness, conversation: str, member: str, key: str) -> str:
    session = h.kernel.state.console.members[member].session
    assert session is not None
    r = await h.client.post(
        "/asks",
        headers=h.mcp_headers(Vendor.CLAUDE, session),
        json={
            "target": "codex",
            "prompt": "do the long thing",
            "wait_seconds": 0,
            "request_key": key,
            "host_cwd": str(h.chats_root / conversation),
        },
    )
    assert r.status_code in (200, 202), r.text
    return AskResponse.model_validate(r.json()).items[0].id


def notices(view: ConversationView) -> list[str]:
    return [m.id for m in view.messages if m.author == "orchestra"]


async def test_an_idle_member_is_woken_with_the_result_exactly_once(tmp_path: Path) -> None:
    member_driver = FakeDriver(
        [Reply("first answer"), Reply("thanks, noted")], vendor=Vendor.CLAUDE
    )
    drivers = make_member_drivers({Vendor.CLAUDE: member_driver})
    async with serve_personal(tmp_path, member_drivers=drivers) as h:
        c, m, _ = await start(h, h.client)
        await say(h.client, c, m, "start", "k-1")
        await wait_conversation(h.client, c, lambda v: len(v.messages) == 2)
        child = FakeDriver([Hang()], vendor=Vendor.CODEX)
        h.services.asks._drivers[Vendor.CODEX] = child  # pyright: ignore[reportPrivateUsage]
        ask_id = await delegate(h, c, m, "req-1")
        await poll_until(lambda: any(call.method == "send" for call in child.calls), limit=5)
        assert await child.complete(Reply("the delegate result text")) == 1

        view = await wait_conversation(
            h.client,
            c,
            lambda v: (
                bool(notices(v))
                and any(t.phase == TurnPhase.ENDED and t.round == 2 for t in v.turns)
            ),
        )
        notice = next(m for m in view.messages if m.author == "orchestra")
        assert notice.notice is not None
        assert [(i.ask, i.target.value) for i in notice.notice.items] == [(ask_id, "codex")]
        assert ask_id in notice.text and "the delegate result text" in notice.text
        assert [m.text for m in view.messages if m.turn][-1] == "thanks, noted"
        sends = [call for call in member_driver.calls if call.method == "send"]
        assert len(sends) == 2
        assert sends[1].input is not None
        assert "the delegate result text" in sends[1].input.text and ask_id in sends[1].input.text

        await poll_until(lambda: h.kernel.state.asks[ask_id].delivered_at is not None, limit=5)
        record = h.kernel.state.asks[ask_id]
        assert record.notice == notice.id
        await h.services.console.parts.commands.settle()  # type: ignore[union-attr]
        view = await wait_conversation(h.client, c, lambda v: True)
        assert len(notices(view)) == 1
        assert len([c for c in member_driver.calls if c.method == "send"]) == 2
        assert any(
            d.ask_id == ask_id and d.status == DelegationStatus.HANDED_BACK
            for d in view.delegations
        )


async def test_a_stopped_member_is_not_woken_and_gets_the_result_with_the_next_message(
    tmp_path: Path,
) -> None:
    member_driver = FakeDriver(
        [Hang(steps=("working",)), Reply("answer to both"), Reply("woken again")],
        vendor=Vendor.CLAUDE,
    )
    drivers = make_member_drivers({Vendor.CLAUDE: member_driver})
    async with serve_personal(tmp_path, member_drivers=drivers) as h:
        c, m, _ = await start(h, h.client)
        commands = h.services.console.parts.commands  # type: ignore[union-attr]
        child = FakeDriver([Hang(), Hang()], vendor=Vendor.CODEX)
        h.services.asks._drivers[Vendor.CODEX] = child  # pyright: ignore[reportPrivateUsage]
        await say(h.client, c, m, "go", "k-1")
        view = await wait_conversation(
            h.client, c, lambda v: any(t.phase == TurnPhase.STARTED for t in v.turns)
        )
        ask_1 = await delegate(h, c, m, "req-1")
        await poll_until(lambda: any(call.method == "send" for call in child.calls), limit=5)
        r = await h.client.post(f"/console/turns/{view.turns[0].turn}:stop")
        assert r.status_code == 202, r.text
        await wait_conversation(h.client, c, lambda v: v.turns[0].phase == TurnPhase.ENDED)
        assert await child.complete(Reply("result one")) == 1
        await poll_until(lambda: h.kernel.state.asks[ask_1].finished_at is not None, limit=5)
        await commands.settle()  # type: ignore[attr-defined]
        quiet = await wait_conversation(h.client, c, lambda v: True)
        assert notices(quiet) == []
        assert h.kernel.state.asks[ask_1].notice is None
        assert len([x for x in member_driver.calls if x.method == "send"]) == 1

        await say(h.client, c, m, "please continue", "k-2")
        done = await wait_conversation(
            h.client, c, lambda v: any(t.round == 2 and t.phase == TurnPhase.ENDED for t in v.turns)
        )
        sends = [x for x in member_driver.calls if x.method == "send"]
        assert len(sends) == 2 and sends[1].input is not None
        package = sends[1].input.text
        assert "please continue" in package and "result one" in package and ask_1 in package
        assert len(notices(done)) == 1
        await poll_until(lambda: h.kernel.state.asks[ask_1].delivered_at is not None, limit=5)

        ask_2 = await delegate(h, c, m, "req-2")
        await poll_until(lambda: len([x for x in child.calls if x.method == "send"]) == 2, limit=5)
        assert await child.complete(Reply("result two")) == 1
        woken = await wait_conversation(
            h.client, c, lambda v: any(t.round == 3 and t.phase == TurnPhase.ENDED for t in v.turns)
        )
        assert len(notices(woken)) == 2
        assert "result two" in [x for x in member_driver.calls if x.method == "send"][2].input.text  # type: ignore[union-attr]
        await poll_until(lambda: h.kernel.state.asks[ask_2].delivered_at is not None, limit=5)


async def test_a_busy_member_gets_the_result_through_the_steer_channel(tmp_path: Path) -> None:
    member_driver = FakeDriver([Hang(steps=("working",))], vendor=Vendor.CLAUDE)
    drivers = make_member_drivers({Vendor.CLAUDE: member_driver})
    async with serve_personal(tmp_path, member_drivers=drivers) as h:
        c, m, _ = await start(h, h.client)
        child = FakeDriver([Hang()], vendor=Vendor.CODEX)
        h.services.asks._drivers[Vendor.CODEX] = child  # pyright: ignore[reportPrivateUsage]
        await say(h.client, c, m, "go", "k-1")
        await wait_conversation(
            h.client, c, lambda v: any(t.phase == TurnPhase.STARTED for t in v.turns)
        )
        ask_id = await delegate(h, c, m, "req-1")
        await poll_until(lambda: any(call.method == "send" for call in child.calls), limit=5)
        assert await child.complete(Reply("result mid-turn")) == 1
        await poll_until(
            lambda: any(call.method == "steer" for call in member_driver.calls), limit=8
        )
        steer = next(call for call in member_driver.calls if call.method == "steer")
        assert steer.input is not None
        assert "result mid-turn" in steer.input.text and ask_id in steer.input.text
        await poll_until(lambda: h.kernel.state.asks[ask_id].delivered_at is not None, limit=5)
        assert await member_driver.complete(Reply("finished with it")) == 1
        view = await wait_conversation(
            h.client, c, lambda v: all(t.phase == TurnPhase.ENDED for t in v.turns)
        )
        assert len(view.turns) == 1 and len(notices(view)) == 1
        notice = next(x for x in view.messages if x.author == "orchestra")
        assert notice.round == view.turns[0].round


async def test_a_steer_that_is_not_accepted_leaves_the_result_for_the_next_round(
    tmp_path: Path,
) -> None:
    member_driver = FakeDriver(
        [Hang(steps=("working",)), Reply("handled the notice")],
        vendor=Vendor.CLAUDE,
        steer_results=[False],
    )
    drivers = make_member_drivers({Vendor.CLAUDE: member_driver})
    async with serve_personal(tmp_path, member_drivers=drivers) as h:
        c, m, _ = await start(h, h.client)
        child = FakeDriver([Hang()], vendor=Vendor.CODEX)
        h.services.asks._drivers[Vendor.CODEX] = child  # pyright: ignore[reportPrivateUsage]
        await say(h.client, c, m, "go", "k-1")
        await wait_conversation(
            h.client, c, lambda v: any(t.phase == TurnPhase.STARTED for t in v.turns)
        )
        ask_id = await delegate(h, c, m, "req-1")
        await poll_until(lambda: any(call.method == "send" for call in child.calls), limit=5)
        assert await child.complete(Reply("queued result")) == 1
        await poll_until(
            lambda: any(call.method == "steer" for call in member_driver.calls), limit=8
        )
        assert await member_driver.complete(Reply("first turn over")) == 1
        view = await wait_conversation(
            h.client,
            c,
            lambda v: len(v.turns) == 2 and all(t.phase == TurnPhase.ENDED for t in v.turns),
        )
        sends = [x for x in member_driver.calls if x.method == "send"]
        assert len(sends) == 2 and sends[1].input is not None
        assert "queued result" in sends[1].input.text
        assert len(notices(view)) == 1
        await poll_until(lambda: h.kernel.state.asks[ask_id].delivered_at is not None, limit=5)
