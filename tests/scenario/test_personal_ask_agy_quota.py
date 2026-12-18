"""T-154: end-to-end verification that agy quota tail notices reach AskService as non-succeeded."""

from pathlib import Path

from pydantic import JsonValue

from agy_support import FakeAgy, running
from ask_support import CLI, NOW, ask, service
from orchestra.kernel.clock import ManualClock
from orchestra.kernel.personal_asks import read_result
from orchestra.schemas.common import Vendor
from orchestra.schemas.personal import AskStatus

_QUOTA_TAIL = (
    "⚠ Individual quota reached. Please upgrade your subscription to increase your limits. "
    "Resets in 12m10s."
)


def _chunk(text: str) -> dict[str, JsonValue]:
    return {
        "sessionId": "$SID",
        "update": {
            "sessionUpdate": "agent_message_chunk",
            "content": {"type": "text", "text": text},
        },
    }


async def test_agy_quota_tail_after_progress_ends_ask_as_partial_not_succeeded(
    tmp_path: Path,
) -> None:
    fake = FakeAgy(tmp_path)
    fake.add_prompt(
        updates=[
            _chunk("正常工作进展段落\n"),
            _chunk(_QUOTA_TAIL),
        ],
        result={"stopReason": "end_turn", "usage": {}},
    )
    clock = ManualClock(NOW)
    async with (
        running(fake, tmp_path, clock=clock, delegate=True, skip_permissions=False) as driver,
        service(tmp_path, {Vendor.AGY: driver}, clock=clock) as (svc, _kernel),
    ):
        accepted = await svc.submit(ask("agy", prompt="do work"), CLI)
        (ask_id,) = accepted.ids
        assert await svc.wait(accepted.ids, "all", 5)
        item = await svc.item(ask_id, CLI)
        result = read_result(tmp_path / "state", ask_id)

    assert item.status is AskStatus.PARTIAL
    assert item.reason is not None and "quota" in item.reason.lower()
    assert item.answer == "正常工作进展段落"
    assert "Individual quota reached" not in item.answer
    assert result is not None and result.detail is not None
    assert "Individual quota reached" in result.detail


async def test_agy_quota_tail_without_progress_ends_ask_as_failed(tmp_path: Path) -> None:
    fake = FakeAgy(tmp_path)
    fake.add_prompt(
        updates=[_chunk(_QUOTA_TAIL)],
        result={"stopReason": "end_turn", "usage": {}},
    )
    clock = ManualClock(NOW)
    async with (
        running(fake, tmp_path, clock=clock, delegate=True, skip_permissions=False) as driver,
        service(tmp_path, {Vendor.AGY: driver}, clock=clock) as (svc, _kernel),
    ):
        accepted = await svc.submit(ask("agy", prompt="do work"), CLI)
        (ask_id,) = accepted.ids
        assert await svc.wait(accepted.ids, "all", 5)
        item = await svc.item(ask_id, CLI)

    assert item.status is AskStatus.FAILED
    assert item.reason is not None and "quota" in item.reason.lower()
    assert item.answer is None


async def test_agy_discussing_quota_still_succeeds_in_ask(tmp_path: Path) -> None:
    answer = "When agy hits quota, it prints Individual quota reached. Resets in 12m10s."
    fake = FakeAgy(tmp_path)
    fake.add_prompt(
        updates=[_chunk(answer)],
        result={"stopReason": "end_turn", "usage": {}},
    )
    clock = ManualClock(NOW)
    async with (
        running(fake, tmp_path, clock=clock, delegate=True, skip_permissions=False) as driver,
        service(tmp_path, {Vendor.AGY: driver}, clock=clock) as (svc, _kernel),
    ):
        accepted = await svc.submit(ask("agy", prompt="explain quota message"), CLI)
        (ask_id,) = accepted.ids
        assert await svc.wait(accepted.ids, "all", 5)
        item = await svc.item(ask_id, CLI)

    assert item.status is AskStatus.SUCCEEDED
    assert item.answer == answer
