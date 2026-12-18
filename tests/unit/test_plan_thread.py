"""T-062: the plan card's report and the morning report go to the conversation that proposed
the plan, and to the default one when that conversation is gone."""

from collections.abc import AsyncIterator
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

import httpx
import pytest

from orchestra.kernel.api import create_app
from orchestra.kernel.chat import ChatCommands, ChatReporter, report_thread
from orchestra.kernel.clock import ManualClock
from orchestra.kernel.commands import Commands
from orchestra.kernel.core import Kernel
from orchestra.kernel.reducers import replay
from orchestra.kernel.reducers.state import STATE_VERSION
from orchestra.schemas.api import HEADER_ENTRY, HEADER_SESSION, HEADER_VENDOR
from orchestra.schemas.events import EventType, KernelActor, UserActor
from orchestra.schemas.payloads import (
    ApprovalKind,
    ApprovalRequested,
    ApprovalResolved,
    BrainSessionStarted,
    ChatMember,
    ChatMessage,
    ChatThreadCreated,
    ChatThreadHidden,
    ConsentChannel,
    UnattendedEnded,
    UnattendedPlanned,
    UnattendedStarted,
    UserConsent,
    typed_draft,
)
from unattended_support import draft as plan_draft

from support import COMMANDER, KERNEL, TOKEN, USER, Run, mission_spec, task_spec

PORT = 51281
BASE = f"http://127.0.0.1:{PORT}/api/v1"
AUTH = {"Authorization": f"Bearer {TOKEN}"}
ENDS = datetime(2026, 12, 11, 7, 0, tzinfo=UTC)
CONSOLE = UserConsent(channel=ConsentChannel.CONSOLE)


def run_with_plan(thread: str | None, *, hide: bool = False) -> Run:
    run = Run()
    run.mission()
    run.do(ChatThreadCreated(thread="thread-8", title="plans"), actor=USER, mission=None)
    run.do(
        ApprovalRequested(approval="A-0001", kind=ApprovalKind.NIGHT_PLAN, question="plan"),
        actor=COMMANDER,
        mission=None,
    )
    run.do(
        UnattendedPlanned(
            approval="A-0001",
            drafts=(
                task_spec("T-0001").model_dump(mode="json", exclude={"id", "branch"}),  # pyright: ignore[reportArgumentType]
            ),
            ends_at=ENDS,
            thread=thread,
        ),
        actor=COMMANDER,
        mission=None,
    )
    run.do(
        ApprovalResolved(approval="A-0001", approved=True, consent=CONSOLE),
        actor=USER,
        mission=None,
    )
    run.do(UnattendedStarted(approval="A-0001"), actor=COMMANDER, mission=None)
    if hide:
        run.do(ChatThreadHidden(thread="thread-8"), actor=USER, mission=None)
    run.do(UnattendedEnded(approval="A-0001", reason="expired"), actor=KERNEL, mission=None)
    return run


def test_the_morning_report_goes_to_the_thread_that_proposed_the_plan() -> None:
    run = run_with_plan("thread-8")
    assert run.state.unattended is not None and run.state.unattended.thread == "thread-8"
    assert report_thread(run.events[-1], run.state) == "thread-8"
    assert replay(run.events) == run.state


def test_the_morning_report_falls_back_to_the_default_thread() -> None:
    assert report_thread((r := run_with_plan(None)).events[-1], r.state) == "thread-1"
    gone = run_with_plan("thread-8", hide=True)
    assert report_thread(gone.events[-1], gone.state) == "thread-1"
    unknown = run_with_plan("thread-99")
    assert report_thread(unknown.events[-1], unknown.state) == "thread-1"


def test_a_plan_of_older_logs_has_no_thread() -> None:
    payload: dict[str, Any] = UnattendedPlanned(
        approval="A-0001",
        drafts=(task_spec("T-0001").model_dump(mode="json", exclude={"id", "branch"}),),  # pyright: ignore[reportArgumentType]
        ends_at=ENDS,
    ).model_dump(mode="json")
    payload.pop("thread")
    assert UnattendedPlanned.model_validate(payload).thread is None
    assert STATE_VERSION >= 29


@pytest.fixture
async def kernel(tmp_path: Path, clock: ManualClock) -> AsyncIterator[Kernel]:
    async with Kernel.open(tmp_path, clock=clock) as k:
        yield k


async def test_the_plan_card_report_goes_to_the_thread_of_the_brain_that_asked(
    kernel: Kernel,
) -> None:
    kernel.subscribe(ChatReporter(ChatCommands(Commands(kernel))).on_event)
    await kernel.emit(
        typed_draft(
            ChatThreadCreated(thread="thread-8", title="plans"), actor=UserActor(entry="console")
        )
    )
    await kernel.emit(
        typed_draft(
            BrainSessionStarted(
                member=ChatMember.GEMINI,
                session_id="hs",
                model="m",
                effort="low",
                thread="thread-8",
            ),
            actor=KernelActor(),
        )
    )
    app = create_app(kernel, TOKEN, PORT)
    transport = httpx.ASGITransport(app=app, raise_app_exceptions=False)
    headers = {HEADER_ENTRY: "mcp", HEADER_VENDOR: "agy", HEADER_SESSION: "hs"}
    async with httpx.AsyncClient(transport=transport, base_url=BASE, headers=AUTH) as client:
        body: Any = mission_spec().model_dump(mode="json")
        assert (await client.post("/missions", json=body)).status_code == 201
        await client.post("/missions/M-0001/branches", json={"id": "B-01", "title": "main"})
        await client.post("/missions/M-0001:activate")
        assert (
            await client.post("/missions/M-0001/seat:claim", headers=headers)
        ).status_code == 200
        plan = {"op": "plan", "tasks": [plan_draft("planned")], "ends_in_minutes": 60}
        r = await client.post("/project/unattended", json=plan, headers=headers)
        assert r.status_code == 200, r.text
    planned = next(e for e in kernel.events() if e.type is EventType.UNATTENDED_PLANNED)
    assert UnattendedPlanned.model_validate(planned.payload).thread == "thread-8"
    cards = [
        ChatMessage.model_validate(e.payload)
        for e in kernel.events()
        if e.type is EventType.CHAT_MESSAGE
    ]
    (card,) = [m for m in cards if m.report and m.report.source_type == "approval.requested"]
    assert card.thread == "thread-8"
