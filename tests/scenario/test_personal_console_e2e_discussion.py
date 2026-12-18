"""W11 (T-141): Personal Console V2 discussion, catch-up, quotes and blind reveal (ACC-26)."""

from __future__ import annotations

import json
from pathlib import Path

from test_personal_console_e2e import (
    PersonalAppHarness,
    capture_sse,
    make_member_drivers,
    serve_personal,
    wait_conversation,
)

from orchestra.drivers.fake import FakeDriver, Hang, Reply, ToolAction
from orchestra.schemas.common import Vendor
from orchestra.schemas.console import (
    ConversationSummary,
    ConversationView,
    MemberView,
    PostResult,
    TurnPhase,
)

from support import poll_until


async def test_three_member_ordered_catchup_quotes_and_mentions(tmp_path: Path) -> None:
    """ACC-26: single, ordered, 3-round catch-up, quote without full-text copy, @ ignored."""
    long_text = "LONG-ORIGINAL-BODY-" + ("x" * 300)
    d1 = FakeDriver(
        [
            Reply(long_text),  # round 1 (single m1)
            Reply("m1-r2 @C-0001.m2 should-not-trigger"),  # round 2 (single m1)
            Reply("m1-r3"),  # round 3 (single m1)
            Reply("m1-r4-ordered"),  # round 4 (ordered m1 -> m2 -> m3)
            Reply("m1-r5-quoted"),  # round 5 (single m1 with quote of r1)
        ],
        vendor=Vendor.CLAUDE,
    )
    d2 = FakeDriver([Reply("m2-r4-ordered")], vendor=Vendor.CODEX)
    d3 = FakeDriver([Reply("m3-r4-ordered")], vendor=Vendor.AGY)

    async with serve_personal(
        tmp_path,
        member_drivers=make_member_drivers(
            per_member={"C-0001.m1": d1, "C-0001.m2": d2, "C-0001.m3": d3}
        ),
    ) as h:
        c = ConversationSummary.model_validate(
            (await h.client.post("/console/conversations", json={"title": "Group"})).json()
        ).id
        m1 = MemberView.model_validate(
            (
                await h.client.post(
                    f"/console/conversations/{c}/members", json={"vendor": "claude"}
                )
            ).json()
        ).id
        m2 = MemberView.model_validate(
            (
                await h.client.post(f"/console/conversations/{c}/members", json={"vendor": "codex"})
            ).json()
        ).id
        m3 = MemberView.model_validate(
            (
                await h.client.post(f"/console/conversations/{c}/members", json={"vendor": "agy"})
            ).json()
        ).id

        # Three single-member rounds must ignore the @mention in m1's second answer.
        for idx in (1, 2, 3):
            r = await h.client.post(
                f"/console/conversations/{c}/messages",
                json={
                    "client_key": f"r-{idx}",
                    "text": f"USER-SKIPPED-ROUND-{idx}",
                    "recipients": [m1],
                    "mode": "single",
                },
            )
            assert r.status_code == 200
            await wait_conversation(h.client, c, lambda v, n=idx * 2: len(v.messages) == n)

        assert len(d2.calls) == 0
        assert len(d3.calls) == 0

        # Round 4: ordered [m1, m2, m3].
        r4 = await h.client.post(
            f"/console/conversations/{c}/messages",
            json={
                "client_key": "r-4",
                "text": "USER-ORDERED-4",
                "recipients": [m1, m2, m3],
                "mode": "ordered",
            },
        )
        assert r4.status_code == 200
        assert PostResult.model_validate(r4.json()).order == (m1, m2, m3)
        v4 = await wait_conversation(h.client, c, lambda v: len(v.messages) == 10)

        # m2 and m3 caught up on all 3 skipped rounds + earlier answers in round 4.
        m2_send = next(call for call in d2.calls if call.method == "send")
        assert m2_send.input is not None
        for idx in (1, 2, 3):
            assert m2_send.input.text.count(f"USER-SKIPPED-ROUND-{idx}") == 1
        assert m2_send.input.text.count(long_text) == 1
        assert m2_send.input.text.count("m1-r2 @C-0001.m2 should-not-trigger") == 1
        assert m2_send.input.text.count("m1-r3") == 1
        assert "m1-r4-ordered" in m2_send.input.text
        assert "m2-r4-ordered" not in m2_send.input.text

        m3_send = next(call for call in d3.calls if call.method == "send")
        assert m3_send.input is not None
        assert "m1-r4-ordered" in m3_send.input.text
        assert "m2-r4-ordered" in m3_send.input.text

        # Quote m1's earlier answer using its location and excerpt.
        r1_msg = next(m for m in v4.messages if m.text == long_text)
        r5 = await h.client.post(
            f"/console/conversations/{c}/messages",
            json={
                "client_key": "r-5",
                "text": "USER-FOLLOWUP-QUOTE",
                "recipients": [m1],
                "mode": "single",
                "quotes": [
                    {
                        "message": r1_msg.id,
                        "author": m1,
                        "round": 1,
                        "start": 0,
                        "end": 0,
                        "excerpt": "LONG-ORIGINAL-BODY-",
                    }
                ],
            },
        )
        assert r5.status_code == 200, r5.text
        await wait_conversation(h.client, c, lambda v: len(v.messages) == 12)
        m1_last_send = [call for call in d1.calls if call.method == "send"][-1]
        assert m1_last_send.input is not None
        assert "LONG-ORIGINAL-BODY-" in m1_last_send.input.text
        assert m1 in m1_last_send.input.text
        assert long_text not in m1_last_send.input.text


async def assert_blind_event_stream(h: PersonalAppHarness, sentinels: tuple[str, ...]) -> None:
    # The sealed turn payloads carry no length or step count.
    async with capture_sse(h.app, h.client, "/stream") as generic:
        await poll_until(lambda: f"id: {h.kernel.state.seq}\n" in generic.text, limit=5)
        for sentinel in sentinels:
            assert sentinel not in generic.text
        persisted = [
            json.loads(line.removeprefix("data: "))
            for line in generic.text.splitlines()
            if line.startswith("data: ")
        ]
        sealed_events = [
            event["payload"]
            for event in persisted
            if event["type"] in {"console.turn_progress", "console.turn_ended"}
        ]
        assert sealed_events
        assert all(
            event.get("chars") is None and event.get("steps") is None for event in sealed_events
        )


def assert_sealed_view(v_sealed: ConversationView, member: str) -> None:
    # Sealed message of m1 must NOT leak text, chars, partial_text, or steps!
    sealed_msgs = [m for m in v_sealed.messages if m.author == member]
    assert len(sealed_msgs) == 1
    assert sealed_msgs[0].sealed is True
    assert sealed_msgs[0].text == ""
    assert sealed_msgs[0].chars is None
    t1_sealed = next(t for t in v_sealed.turns if t.member == member)
    assert t1_sealed.partial_text is None
    assert t1_sealed.steps is None


async def test_random_order_persistence_and_blind_no_leak_then_reveal(tmp_path: Path) -> None:
    """ACC-26: random order is recorded & preserved; blind answers are sealed until all end."""
    answer_a = "BLIND-SECRET-ALPHA-TEXT"
    answer_b = "BLIND-SECRET-BETA-TEXT"
    d1 = FakeDriver(
        [Reply(answer_a, steps=("alpha-progress", ToolAction("read", "x"))), Reply("rand-1")],
        vendor=Vendor.CLAUDE,
    )
    d2 = FakeDriver([Hang(steps=("beta-working",)), Reply("rand-2")], vendor=Vendor.CODEX)

    async with serve_personal(
        tmp_path, member_drivers=make_member_drivers(per_member={"C-0001.m1": d1, "C-0001.m2": d2})
    ) as h:
        c = ConversationSummary.model_validate(
            (await h.client.post("/console/conversations", json={"title": "Blind & Random"})).json()
        ).id
        m1 = MemberView.model_validate(
            (
                await h.client.post(
                    f"/console/conversations/{c}/members", json={"vendor": "claude"}
                )
            ).json()
        ).id
        m2 = MemberView.model_validate(
            (
                await h.client.post(f"/console/conversations/{c}/members", json={"vendor": "codex"})
            ).json()
        ).id

        async with capture_sse(h.app, h.client, f"/console/conversations/{c}/stream") as stream:
            await poll_until(lambda: stream.text.startswith("event: ready\n"), limit=5)
            # 1. Blind round: m1 finishes immediately while m2 is Hang()ing.
            r = await h.client.post(
                f"/console/conversations/{c}/messages",
                json={
                    "client_key": "blind-1",
                    "text": "BLIND-PROMPT",
                    "recipients": [m1, m2],
                    "mode": "blind",
                },
            )
            assert r.status_code == 200

            # Wait until m1's turn ended and m2's turn started.
            v_sealed = await wait_conversation(
                h.client,
                c,
                lambda v: (
                    any(t.member == m1 and t.phase == TurnPhase.ENDED for t in v.turns)
                    and any(t.member == m2 and t.phase == TurnPhase.STARTED for t in v.turns)
                ),
            )
            seq_before_reveal = v_sealed.latest_seq

            assert_sealed_view(v_sealed, m1)
            await assert_blind_event_stream(
                h, (answer_a, answer_b, "alpha-progress", "beta-working")
            )
            assert stream.frames == []
            # The event log keeps the answer and progress content private.
            events_jsonl = h.kernel.paths.events.read_text(encoding="utf-8")
            assert answer_a not in events_jsonl
            assert "alpha-progress" not in events_jsonl

        # Complete m2 -> blind round auto-reveals!
        await d2.complete(Reply(answer_b))
        v_revealed = await wait_conversation(
            h.client,
            c,
            lambda v: any(m.author == m1 and not m.sealed for m in v.messages),
        )
        m1_rev = next(m for m in v_revealed.messages if m.author == m1)
        assert m1_rev.text == answer_a
        assert m1_rev.chars == len(answer_a)
        assert m1_rev.revealed_seq is not None and m1_rev.revealed_seq > seq_before_reveal

        # An incremental read returns both revealed answers exactly once.
        r_inc = await h.client.get(
            f"/console/conversations/{c}", params={"after_seq": seq_before_reveal}
        )
        assert r_inc.status_code == 200
        inc_view = ConversationView.model_validate(r_inc.json())
        inc_texts = [m.text for m in inc_view.messages]
        assert inc_texts.count(answer_a) == 1
        assert inc_texts.count(answer_b) == 1
        revealed_seq = m1_rev.revealed_seq
        r_next = await h.client.get(
            f"/console/conversations/{c}", params={"after_seq": revealed_seq}
        )
        assert r_next.status_code == 200
        assert ConversationView.model_validate(r_next.json()).messages == ()

        # 2. Random round: order is recorded once and stays identical across reads.
        r_rand = await h.client.post(
            f"/console/conversations/{c}/messages",
            json={
                "client_key": "rand-1",
                "text": "RANDOM-PROMPT",
                "recipients": [m1, m2],
                "mode": "random",
            },
        )
        assert r_rand.status_code == 200
        recorded_order = PostResult.model_validate(r_rand.json()).order
        assert set(recorded_order) == {m1, m2}
        v_rand = await wait_conversation(h.client, c, lambda v: len(v.messages) == 6)
        user_rand_msg = next(m for m in v_rand.messages if m.text == "RANDOM-PROMPT")
        assert user_rand_msg.recipients == recorded_order

    async with serve_personal(tmp_path) as h:
        replayed = await wait_conversation(h.client, c, lambda view: len(view.messages) == 6)
        record = next(m for m in replayed.messages if m.text == "RANDOM-PROMPT")
        assert record.recipients == recorded_order
