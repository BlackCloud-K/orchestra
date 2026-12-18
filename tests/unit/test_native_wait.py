"""``orchestra wait`` for a native session (T-061): it returns only on what also wakes a hosted
commander, prints a short Chinese summary, and estimates its own timeout."""

from collections.abc import AsyncIterator
from datetime import datetime, timedelta
from pathlib import Path

import httpx
import pytest

from orchestra.kernel.api import create_app
from orchestra.kernel.clock import ManualClock
from orchestra.kernel.core import Kernel
from orchestra.kernel.pending import (
    INFORMATIONAL_TYPES,
    WAKE_TYPES,
    describe_event,
    is_wake_event,
)
from orchestra.kernel.reducers.state import KernelState, TaskStatus
from orchestra.kernel.wait_estimate import (
    DEFAULT_TASK_SECONDS,
    MAX_SECONDS,
    MIN_SECONDS,
    estimate_wait,
)
from orchestra.kernel.wait_summary import MAX_CHARS, timeout_summary, wait_summary
from orchestra.schemas.api import HEADER_ENTRY, HEADER_VENDOR, PendingSummary, WaitEstimate
from orchestra.schemas.common import Vendor
from orchestra.schemas.events import EventType, KernelActor
from orchestra.schemas.payloads import (
    QuotaSnapshot,
    QuotaWindowReading,
    typed_draft,
)

from support import TOKEN, drive_kernel, mission_spec, task_spec

PORT = 51235
BASE = f"http://127.0.0.1:{PORT}/api/v1"
AUTH = {"Authorization": f"Bearer {TOKEN}"}
M = "M-0001"
KERNEL = KernelActor()


@pytest.fixture
async def kernel(tmp_path: Path, clock: ManualClock) -> AsyncIterator[Kernel]:
    async with Kernel.open(tmp_path, clock=clock) as k:
        yield k


@pytest.fixture
async def client(kernel: Kernel) -> AsyncIterator[httpx.AsyncClient]:
    app = create_app(kernel, TOKEN, PORT)
    transport = httpx.ASGITransport(app=app, raise_app_exceptions=False)
    headers = {
        **AUTH,
        HEADER_ENTRY: "mcp",
        HEADER_VENDOR: "claude",
        "X-Orchestra-Session": "native-1",
    }
    async with httpx.AsyncClient(transport=transport, base_url=BASE, headers=headers) as c:
        yield c


async def started(kernel: Kernel, client: httpx.AsyncClient, *tasks: str) -> None:
    mission = mission_spec().model_dump(mode="json")
    assert (
        await client.post("/missions", json=mission, headers={HEADER_ENTRY: "cli"})
    ).status_code == 201
    cli = {HEADER_ENTRY: "cli"}
    await client.post(f"/missions/{M}/branches", json={"id": "B-01", "title": "m"}, headers=cli)
    await client.post(f"/missions/{M}:activate", headers=cli)
    for task in tasks:
        spec = task_spec(task).model_dump(mode="json")
        assert (await client.post("/tasks", json=spec, headers=cli)).status_code == 201


async def wait(client: httpx.AsyncClient, after: int, seconds: float = 0.05) -> PendingSummary:
    r = await client.get("/events/wait", params={"after": after, "timeout": seconds})
    assert r.status_code == 200, r.text
    return PendingSummary.model_validate(r.json())


# ---------------------------------------------------------------------------- which events wake


async def test_a_quota_snapshot_never_ends_a_wait(
    kernel: Kernel, client: httpx.AsyncClient
) -> None:
    await started(kernel, client, "T-0001")
    seen = kernel.state.seq
    reading = QuotaWindowReading(name="weekly", used_percent=12.0)
    await kernel.emit(
        typed_draft(QuotaSnapshot(vendor=Vendor.CLAUDE, windows=(reading,)), actor=KERNEL)
    )
    held = await wait(client, seen)
    assert (held.count, held.lines) == (0, ())
    assert held.latest_seq == seen  # nothing was consumed: the next wait sees the same events


async def test_a_finished_order_ends_the_wait_with_its_task_and_mission(
    kernel: Kernel, client: httpx.AsyncClient
) -> None:
    await started(kernel, client, "T-0001")
    seen = kernel.state.seq
    await drive_kernel(kernel, "T-0001", TaskStatus.FAILED)
    woken = await wait(client, seen, seconds=5)
    assert woken.urgent and woken.tasks == ("T-0001",) and woken.missions == (M,)
    assert "task.failed" in woken.kinds


def test_the_rule_is_the_hosted_brains_wake_rule() -> None:
    assert not INFORMATIONAL_TYPES & WAKE_TYPES
    assert {EventType.UNATTENDED_ENDED, EventType.UNATTENDED_DEFERRED} <= WAKE_TYPES
    assert {EventType.TASK_FAILED, EventType.MISSION_WORK_FINISHED, EventType.TASK_DEFERRED} <= (
        WAKE_TYPES
    )


async def test_informational_events_do_not_wake_but_unattended_ones_do(
    kernel: Kernel,
) -> None:
    await kernel.emit(
        typed_draft(
            QuotaSnapshot(vendor=Vendor.CODEX, windows=()),
            actor=KERNEL,
        )
    )
    snapshot = list(kernel.events())[-1]
    assert not is_wake_event(snapshot)
    assert is_wake_event(snapshot.model_copy(update={"type": EventType.UNATTENDED_ENDED}))
    for kind in INFORMATIONAL_TYPES:
        assert not is_wake_event(snapshot.model_copy(update={"type": kind}))
    line = describe_event(snapshot.model_copy(update={"type": EventType.UNATTENDED_ENDED}))
    assert "无人值守" in line


# ---------------------------------------------------------------------------- the summary


def _pending(lines: tuple[str, ...], **kw: object) -> PendingSummary:
    return PendingSummary.model_validate(
        {"after": 3, "latest_seq": 42, "count": len(lines), "urgent": False, "lines": lines, **kw}
    )


def test_the_summary_is_chinese_names_what_to_do_and_gives_the_next_after() -> None:
    text = wait_summary(
        _pending(
            ("#40 task.failed T-0001: checks failed",),
            urgent=True,
            tasks=("T-0001",),
            missions=(M,),
            kinds=("task.failed",),
        )
    )
    assert "紧急" in text and "T-0001" in text and M in text
    assert "task_retry" in text
    assert text.splitlines()[-1] == "下一次等待: orchestra wait --after 42 --timeout auto"


def test_the_summary_never_exceeds_its_limit() -> None:
    lines = tuple(f"#{n} relay for B-01 from console: " + "话" * 900 for n in range(20))
    text = wait_summary(_pending(lines, tasks=tuple(f"T-{n:04d}" for n in range(40))))
    assert len(text) <= MAX_CHARS
    assert "--after 42" in text.splitlines()[-1]
    many = tuple(f"#{n} task.verified T-{n:04d}" + "x" * 150 for n in range(20))
    assert len(wait_summary(_pending(many, kinds=("task.verified",)))) <= MAX_CHARS


def test_a_timeout_line_says_the_progress() -> None:
    estimate = WaitEstimate(
        seconds=600, running=2, queued=0, minutes_left=10, text="2 张在跑, 预计还要 10 分钟"
    )
    text = timeout_summary(estimate, 7)
    assert "2 张在跑, 预计还要 10 分钟" in text and "--after 7" in text


# ---------------------------------------------------------------------------- the estimate


async def test_the_estimate_follows_the_running_orders_and_is_clamped(
    kernel: Kernel, client: httpx.AsyncClient, clock: ManualClock
) -> None:
    await started(kernel, client, "T-0001", "T-0002")
    idle = estimate_wait(kernel.state, clock.now(), None)
    assert (idle.running, idle.seconds) == (0, DEFAULT_TASK_SECONDS)  # two queued: one round
    assert idle.queued == 2
    await drive_kernel(kernel, "T-0001", TaskStatus.RUNNING)
    clock.advance(timedelta(minutes=14, seconds=30))
    near = estimate_wait(kernel.state, clock.now(), M)
    assert near.running == 1 and MIN_SECONDS <= near.seconds <= MAX_SECONDS
    assert "1 张在跑" in near.text and "预计还要" in near.text
    r = await client.get("/events/wait-estimate", params={"mission": M})
    assert WaitEstimate.model_validate(r.json()).running == 1
    assert (
        await client.get("/events/wait-estimate", params={"mission": "M-0099"})
    ).status_code == 404


def test_nothing_running_still_gives_the_floor() -> None:
    now = datetime.fromisoformat("2026-12-10T10:00:00+00:00")
    empty = estimate_wait(KernelState(), now, None)
    assert (empty.seconds, empty.running, empty.minutes_left) == (MIN_SECONDS, 0, None)
    assert empty.text == "没有在跑的工单"


def test_the_commander_skill_tells_a_native_session_to_wait_in_the_background() -> None:
    text = (
        Path(__file__).parents[2] / "src/orchestra/defaults/skills/orchestra-commander/SKILL.md"
    ).read_text(encoding="utf-8")
    assert "orchestra wait --after <seq> --timeout auto" in text
    assert "background" in text and "project_settings" in text
