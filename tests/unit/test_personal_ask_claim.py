"""T-121: results reach the asking MCP session through ``ask``, ``ask_get`` and the claim of a
notify hook (``POST /asks:claim``), each recorded once (fake drivers, ASGI transport)."""

import contextlib
import json
import re
from collections.abc import AsyncGenerator
from pathlib import Path

from ask_support import ASK_NOW, CLI_HEADERS, ServedAsks, mcp_headers, served_asks
from orchestra.drivers.fake import FakeDriver, Hang, Reply, ScriptStep
from orchestra.kernel.personal_asks import NOTICE_SOURCE
from orchestra.schemas.common import Vendor
from orchestra.schemas.personal import AskClaimResponse

NOW = ASK_NOW
CLI = CLI_HEADERS
mcp = mcp_headers


@contextlib.asynccontextmanager
async def served(tmp_path: Path, default: ScriptStep | None = None) -> AsyncGenerator[ServedAsks]:
    step = default if default is not None else Reply("the answer")
    driver = FakeDriver((), vendor=Vendor.CLAUDE, default=lambda _spec: step)
    async with served_asks(tmp_path, {Vendor.CLAUDE: driver}) as s:
        yield s


async def test_a_result_returned_by_ask_within_its_wait_is_delivered(tmp_path: Path) -> None:
    async with served(tmp_path) as s:
        ids = await s.ask(mcp(), wait=5)
        assert s.kernel.state.asks[ids[0]].delivered_at == NOW
        assert s.deliveries() == [("delivered", (ids[0],))]
        assert await s.claim("turn_end", mcp()) == AskClaimResponse()


async def test_a_result_returned_by_ask_get_is_delivered_once(tmp_path: Path) -> None:
    async with served(tmp_path) as s:
        ids = await s.ask(mcp())
        await s.finished(ids)
        assert s.kernel.state.asks[ids[0]].delivered_at is None
        for _ in range(2):
            got = await s.get(ids, mcp())
            assert got.json()["items"][0]["answer"] == "the answer"
        assert s.deliveries() == [("delivered", (ids[0],))]
        assert await s.claim("working", mcp()) == AskClaimResponse()
        assert await s.claim("turn_end", mcp()) == AskClaimResponse()


async def test_a_deferred_read_records_nothing_until_the_proxy_says_so(tmp_path: Path) -> None:
    """The MCP proxy reads with ``delivery: deferred`` and records the delivery with
    ``POST /asks:delivered`` once its reply reached the host (M2 integration review, item 1)."""
    async with served(tmp_path) as s:
        body = {"target": "claude", "prompt": "go", "wait_seconds": 5, "delivery": "deferred"}
        body["host_cwd"] = str(s.work)
        asked = await s.client.post("/api/v1/asks", json=body, headers=mcp())
        ids = [item["id"] for item in asked.json()["items"]]
        await s.finished(ids)
        get = {"ids": ids, "until": "all", "wait_seconds": 0, "delivery": "deferred"}
        assert (await s.client.post("/api/v1/asks:get", json=get, headers=mcp())).status_code == 200
        assert s.deliveries() == []
        other = await s.client.post("/api/v1/asks:delivered", json={"ids": ids}, headers=mcp("s-2"))
        assert other.status_code == 204
        assert s.deliveries() == []  # not that session's: nothing
        for _ in range(2):
            resp = await s.client.post("/api/v1/asks:delivered", json={"ids": ids}, headers=mcp())
            assert resp.status_code == 204
        assert s.deliveries() == [("delivered", (ids[0],))]
        assert await s.claim("turn_end", mcp()) == AskClaimResponse()


async def test_an_unfinished_result_is_not_delivered(tmp_path: Path) -> None:
    async with served(tmp_path, Hang()) as s:
        ids = await s.ask(mcp())
        resp = await s.client.post(
            "/api/v1/asks:get", json={"ids": ids, "wait_seconds": 0}, headers=mcp()
        )
        assert resp.json()["items"][0]["status"] in ("queued", "running")
        assert s.deliveries() == []
        assert await s.claim("turn_end", mcp()) == AskClaimResponse()


async def test_a_look_from_the_cli_records_nothing(tmp_path: Path) -> None:
    async with served(tmp_path) as s:
        ids = await s.ask(mcp())
        await s.finished(ids)
        assert (await s.get(ids, CLI)).status_code == 200
        assert (await s.client.get(f"/api/v1/asks/{ids[0]}", headers=CLI)).status_code == 200
        assert s.deliveries() == []
        assert (await s.claim("turn_end", CLI)) == AskClaimResponse()
        assert (await s.claim("working", mcp())).ids == tuple(ids)


async def test_an_anonymous_session_records_and_claims_nothing(tmp_path: Path) -> None:
    async with served(tmp_path) as s:
        ids = await s.ask(mcp(None), wait=5)
        await s.finished(ids)
        assert s.kernel.state.asks[ids[0]].delivered_at is None
        assert await s.claim("working", mcp(None)) == AskClaimResponse()
        assert await s.claim("turn_end", mcp(None)) == AskClaimResponse()
        assert s.deliveries() == []


async def test_another_session_claims_nothing_of_this_one(tmp_path: Path) -> None:
    async with served(tmp_path) as s:
        ids = await s.ask(mcp("s-1"))
        await s.finished(ids)
        assert await s.claim("turn_end", mcp("s-2")) == AskClaimResponse()
        assert await s.claim("turn_end", mcp("s-1", vendor="agy")) == AskClaimResponse()
        assert (await s.get(ids, mcp("s-2"))).status_code == 404
        assert s.deliveries() == []
        assert (await s.claim("turn_end", mcp("s-1"))).ids == tuple(ids)


async def test_a_working_notice_holding_a_short_answer_whole_is_a_delivery(
    tmp_path: Path,
) -> None:
    # L3 live (2026-12-14): agy got the answer in PreInvocation, then Stop handed it over again
    # and cost a continuation that added nothing.
    async with served(tmp_path, Reply("CHESTNUT")) as s:
        ids = await s.ask(mcp(), prompt="say a word")
        await s.finished(ids)
        working = await s.claim("working", mcp())
        assert "answer: CHESTNUT" in working.text
        assert "ask_get" not in working.text
        assert await s.claim("turn_end", mcp()) == AskClaimResponse()
        assert s.deliveries() == [("delivered", tuple(ids))]


async def test_working_notices_once_and_turn_end_hands_over_what_was_not_fetched(
    tmp_path: Path,
) -> None:
    async with served(tmp_path, Reply("the answer\nwith a second line")) as s:
        first = await s.ask(mcp(), prompt="first task")
        await s.finished(first)
        working = await s.claim("working", mcp())
        assert working.ids == tuple(first)
        assert working.text.startswith(NOTICE_SOURCE)
        assert "first task" in working.text
        assert "the answer" in working.text
        assert 'ask_get(ids=["Q-001"])' in working.text
        assert await s.claim("working", mcp()) == AskClaimResponse()

        second = await s.ask(mcp(), prompt="second task")
        await s.finished(second)
        assert (await s.get(second, mcp())).status_code == 200  # fetched: delivered
        assert await s.claim("working", mcp()) == AskClaimResponse()

        end = await s.claim("turn_end", mcp())
        assert end.ids == tuple(first)
        assert "the answer" in end.text
        assert "second task" not in end.text
        assert await s.claim("turn_end", mcp()) == AskClaimResponse()
        assert s.deliveries() == [
            ("notified", tuple(first)),
            ("delivered", tuple(second)),
            ("delivered", tuple(first)),
        ]


async def test_seven_results_merge_into_one_notice(tmp_path: Path) -> None:
    async with served(tmp_path) as s:
        ids = [(await s.ask(mcp(), prompt=f"task {n}"))[0] for n in range(1, 8)]
        await s.finished(ids)
        end = await s.claim("turn_end", mcp())
        assert end.ids == tuple(ids)
        assert end.text.count(NOTICE_SOURCE) == 1
        assert "And 2 more finished: Q-006, Q-007." in end.text
        assert s.deliveries() == [("delivered", tuple(ids))]


async def test_every_ask_get_a_notice_suggests_is_accepted(tmp_path: Path) -> None:
    """M2 integration review, item 5: 21 results, more than one ``ask_get`` takes."""
    async with served(tmp_path, Reply("A  B\tC")) as s:
        ids = [(await s.ask(mcp(), prompt=f"task {n}"))[0] for n in range(1, 22)]
        await s.finished(ids)
        notice = await s.claim("working", mcp())
        named: list[str] = []
        for group in re.findall(r"ask_get\(ids=(\[.*?\])\)", notice.text):
            batch = json.loads(group)
            named.extend(batch)
            assert (await s.get(batch, mcp())).status_code == 200
        assert named == ids


async def test_a_long_answer_is_handed_over_as_its_start(tmp_path: Path) -> None:
    async with served(tmp_path, Reply("long " * 1000)) as s:
        ids = await s.ask(mcp())
        await s.finished(ids)
        end = await s.claim("turn_end", mcp())
        assert "long " * 100 in end.text
        assert "long " * 300 not in end.text
        assert 'ask_get(id="Q-001")' in end.text


async def test_a_claim_needs_a_known_phase(tmp_path: Path) -> None:
    async with served(tmp_path) as s:
        resp = await s.client.post("/api/v1/asks:claim", json={"phase": "later"}, headers=mcp())
        assert resp.status_code == 422
