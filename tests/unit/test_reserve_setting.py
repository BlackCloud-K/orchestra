"""T-051: the quota reserve is a project setting (default 10%), and the completion preview tells
the caller whether to confirm in the chat or send the card."""

from collections.abc import AsyncIterator
from pathlib import Path
from typing import Any

import httpx
import pytest
from typer.testing import CliRunner

from effects_support import load_policy, runnable
from orchestra.cli.main import app as cli_app
from orchestra.client import KernelClient
from orchestra.kernel.api import create_app
from orchestra.kernel.clock import ManualClock
from orchestra.kernel.core import Kernel
from orchestra.kernel.ids import encode_ulid
from orchestra.kernel.reducers import RejectCode
from orchestra.kernel.reducers.state import STATE_VERSION, TaskStatus, VendorState
from orchestra.kernel.scheduler import schedule
from orchestra.mcp.tools import format_completion_preview
from orchestra.schemas.api import CompletionPreview, MissionProposalResponse, Receipt
from orchestra.schemas.common import Vendor
from orchestra.schemas.config import ReservePctConfig
from orchestra.schemas.events import EventType, UserActor
from orchestra.schemas.payloads import (
    AutonomyLevel,
    ProjectAutonomySet,
    ProjectReserveSet,
    QuotaWindowReading,
    TaskDeferred,
    typed_draft,
)

from support import KERNEL, TOKEN, Run, plain, task_spec

PORT = 51298
BASE = f"http://127.0.0.1:{PORT}/api/v1"
AUTH = {"Authorization": f"Bearer {TOKEN}"}
CONSOLE = {**AUTH, "X-Orchestra-Entry": "console"}
BRAIN_1 = {
    **AUTH,
    "X-Orchestra-Entry": "mcp",
    "X-Orchestra-Vendor": "claude",
    "X-Orchestra-Session": "sess-commander-1",
}
BRAIN_2 = {
    **AUTH,
    "X-Orchestra-Entry": "mcp",
    "X-Orchestra-Vendor": "agy",
    "X-Orchestra-Session": "sess-other-2",
}


def _proposal() -> dict[str, Any]:
    return {
        "title": "Build feature X",
        "mode": "collab",
        "commander": {"brain": "claude", "model": "opus"},
        "goal": "Implement feature X",
        "success_criteria": ["All tests pass"],
        "budget": {"claude_weekly_pct": 20.0, "codex_weekly_pct": 10.0, "agy_weekly_pct": 5.0},
    }


@pytest.fixture
async def kernel(tmp_path: Path, clock: ManualClock) -> AsyncIterator[Kernel]:
    async with Kernel.open(tmp_path, clock=clock) as k:
        yield k


@pytest.fixture
async def client(kernel: Kernel) -> AsyncIterator[httpx.AsyncClient]:
    app = create_app(kernel, TOKEN, PORT)
    transport = httpx.ASGITransport(app=app, raise_app_exceptions=False)
    async with httpx.AsyncClient(transport=transport, base_url=BASE, headers=AUTH) as c:
        yield c


# ---------------------------------------------------------------------------- the default


def test_the_shipped_reserve_is_ten_percent_for_both_windows(tmp_path: Path) -> None:
    reserve = load_policy(tmp_path).global_config.reserve_pct
    assert (reserve.five_hour, reserve.weekly) == (10, 10)
    assert STATE_VERSION >= 31


# ---------------------------------------------------------------------------- the event


def test_only_the_user_or_a_brain_sets_the_reserve_and_the_range_is_zero_to_fifty() -> None:
    run = Run()
    state = run.do(ProjectReserveSet(five_hour=5, weekly=25), mission=None)
    assert state.reserve == ReservePctConfig(five_hour=5, weekly=25)
    rejected = run.reject(ProjectReserveSet(five_hour=5, weekly=25), actor=KERNEL, mission=None)
    assert rejected.code is RejectCode.NOT_AUTHORIZED
    scoped = run.reject(ProjectReserveSet(five_hour=5, weekly=25), mission="M-0001")
    assert scoped.code is RejectCode.INVALID_PAYLOAD
    for bad in (-1, 51):
        with pytest.raises(ValueError, match=r"greater than|less than"):
            ProjectReserveSet(five_hour=bad, weekly=10)


async def test_the_reserve_endpoint_reads_writes_and_replays(
    kernel: Kernel, client: httpx.AsyncClient, tmp_path: Path, clock: ManualClock
) -> None:
    first = await client.get("/project/reserve")
    assert first.json() == {"five_hour": 10.0, "weekly": 10.0, "is_default": True}

    body = {"five_hour": 15, "weekly": 5}
    by_brain = await client.put("/project/reserve", json={**body, "weekly": 8}, headers=BRAIN_1)
    assert by_brain.status_code == 200  # a brain session may (T-061); the kernel may not
    assert (await client.put("/project/reserve", json={**body, "weekly": 60})).status_code == 422
    done = await client.put("/project/reserve", json=body, headers=CONSOLE)
    assert done.status_code == 200
    assert done.json()["type"] == EventType.PROJECT_RESERVE_SET.value
    assert (await client.get("/project/reserve")).json() == {
        "five_hour": 15.0,
        "weekly": 5.0,
        "is_default": False,
    }

    await kernel.close()
    async with Kernel.open(tmp_path, clock=clock) as again:
        assert again.state.reserve == ReservePctConfig(five_hour=15, weekly=5)


# ---------------------------------------------------------------------------- per work order


def _state_after_two_submissions(tmp_path: Path):
    """A work order submitted before and one after the user raised the reserve to 30%."""
    run = Run()
    run.mission()
    before = runnable("T-0001", pin_vendor=Vendor.CODEX)
    run.submit(before)
    run.drive("T-0001", TaskStatus.READY)
    run.do(ProjectReserveSet(five_hour=30, weekly=30), mission=None)
    after = runnable("T-0002", pin_vendor=Vendor.CODEX)
    run.submit(after)
    run.drive("T-0002", TaskStatus.READY)
    reading = QuotaWindowReading(name="weekly", used_percent=75)
    vendors = {Vendor.CODEX: VendorState(windows=(reading,))}
    return run.state.model_copy(update={"vendors": vendors}), load_policy(tmp_path)


def test_a_work_order_is_judged_by_the_reserve_it_was_submitted_under(tmp_path: Path) -> None:
    state, config = _state_after_two_submissions(tmp_path)
    assert state.tasks["T-0001"].reserve is None  # none set yet: the file's 10% applies
    assert state.tasks["T-0002"].reserve == ReservePctConfig(five_hour=30, weekly=30)

    drafts = {draft.payload["task"]: draft for draft in schedule(state, config)}
    assert drafts["T-0001"].type is EventType.TASK_DISPATCHED  # 25 left, 10 held back
    assert drafts["T-0002"].type is EventType.TASK_DEFERRED  # 25 left, 30 held back
    reason = TaskDeferred.model_validate(drafts["T-0002"].payload).reason
    assert "30% reserve" in reason and "orchestra reserve" in reason

    # Lowering the setting later does not free the work order that already exists ...
    lowered = state.model_copy(update={"reserve": ReservePctConfig(five_hour=0, weekly=0)})
    again = {d.payload["task"]: d.type for d in schedule(lowered, config)}
    assert again["T-0002"] is EventType.TASK_DEFERRED
    # ... and a work order submitted from now on takes the lowered value.
    run = Run()
    run.mission()
    run.do(ProjectReserveSet(five_hour=0, weekly=0), mission=None)
    run.submit(runnable("T-0003", pin_vendor=Vendor.CODEX))
    run.drive("T-0003", TaskStatus.READY)
    reading = QuotaWindowReading(name="weekly", used_percent=94)
    vendors = {Vendor.CODEX: VendorState(windows=(reading,))}
    (draft,) = schedule(run.state.model_copy(update={"vendors": vendors}), config)
    assert draft.type is EventType.TASK_DISPATCHED  # 6 left, nothing held back


async def test_a_submitted_task_records_the_reserve_in_force(
    kernel: Kernel, client: httpx.AsyncClient
) -> None:
    res = MissionProposalResponse.model_validate(
        (await client.post("/mission-proposals", json=_proposal(), headers=BRAIN_1)).json()
    )
    headers = {**BRAIN_1, "X-Orchestra-Seat-Token": res.seat_token or ""}
    order = task_spec("T-0001").model_dump(mode="json", exclude={"id", "branch"})
    assert (await client.post("/tasks", json=order, headers=headers)).status_code == 201
    await client.put("/project/reserve", json={"five_hour": 40, "weekly": 40}, headers=CONSOLE)
    assert (await client.post("/tasks", json=order, headers=headers)).status_code == 201
    first, second = kernel.state.tasks["T-0001"], kernel.state.tasks["T-0002"]
    assert first.reserve is None
    assert second.reserve == ReservePctConfig(five_hour=40, weekly=40)


# ---------------------------------------------------------------------------- client and CLI


def test_client_and_cli_reserve() -> None:
    calls: list[tuple[str, str, bytes]] = []

    def handler(request: httpx.Request) -> httpx.Response:
        calls.append((request.method, request.url.path, request.content))
        if request.method == "GET":
            return httpx.Response(200, json={"five_hour": 10.0, "weekly": 12.0, "is_default": True})
        receipt = Receipt(seq=1, id=encode_ulid(1700000000001), type=EventType.PROJECT_RESERVE_SET)
        return httpx.Response(200, content=receipt.model_dump_json())

    http = httpx.Client(base_url=f"http://127.0.0.1:{PORT}", transport=httpx.MockTransport(handler))
    with KernelClient(http, token=TOKEN, owns_client=True) as sync_client:
        view = sync_client.get_reserve()
        assert (view.five_hour, view.weekly, view.is_default) == (10.0, 12.0, True)
        assert sync_client.set_reserve(5, 6).type is EventType.PROJECT_RESERVE_SET
    assert calls[1][:2] == ("PUT", "/api/v1/project/reserve")
    assert b'"five_hour":5.0' in calls[1][2] and b'"weekly":6.0' in calls[1][2]

    res = CliRunner().invoke(cli_app, ["reserve", "--help"])
    text = plain(res.output)
    assert res.exit_code == 0 and "--five-hour" in text and "--weekly" in text
    assert CliRunner().invoke(cli_app, ["reserve", "--weekly", "80"]).exit_code != 0


# ---------------------------------------------------------------------------- ask-mode completion


async def test_the_preview_says_confirm_in_chat_only_for_the_commander_in_auto_mode(
    kernel: Kernel, client: httpx.AsyncClient
) -> None:
    await client.post("/mission-proposals", json=_proposal(), headers=BRAIN_1)
    url = "/missions/M-0001/completion-preview"

    commander = CompletionPreview.model_validate((await client.get(url, headers=BRAIN_1)).json())
    assert commander.confirm_in_chat is True
    text = format_completion_preview(commander)
    assert text.splitlines()[-1].startswith("Next step: tell the user this impact")
    assert "confirm once in the chat" in text
    assert "expected_impact: " in text

    other = CompletionPreview.model_validate((await client.get(url, headers=BRAIN_2)).json())
    assert other.confirm_in_chat is False
    user = CompletionPreview.model_validate((await client.get(url, headers=CONSOLE)).json())
    assert user.confirm_in_chat is False
    card = format_completion_preview(other)
    assert card.splitlines()[-1].startswith("Next step: call mission_complete now")
    assert "ask a yes/no question" in card
    assert "it opens an approval" in card and "approval card" not in card

    await kernel.emit(
        typed_draft(
            ProjectAutonomySet(autonomy=AutonomyLevel.ASK), actor=UserActor(entry="console")
        )
    )
    asked = CompletionPreview.model_validate((await client.get(url, headers=BRAIN_1)).json())
    assert asked.confirm_in_chat is False  # the commander too, in 'ask' mode
