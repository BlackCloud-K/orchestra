"""T-075: every package starts with who commands this conversation's mission, in the same words
for each brain."""

from collections.abc import AsyncIterator
from pathlib import Path

import httpx
import pytest

from brain_support import CLAUDE, GEMINI, BrainRig, ControlledDriver, make_rig
from orchestra.kernel.api import create_app
from orchestra.kernel.clock import ManualClock
from orchestra.schemas.api import HEADER_BRAIN_ENTRY, HEADER_ENTRY, HEADER_SESSION, HEADER_VENDOR
from orchestra.schemas.common import Vendor

from support import TOKEN, mission_spec

PORT = 51279
AUTH = {"Authorization": f"Bearer {TOKEN}"}


@pytest.fixture
async def rig(tmp_path: Path, clock: ManualClock) -> AsyncIterator[BrainRig]:
    drivers = {CLAUDE: ControlledDriver(Vendor.CLAUDE), GEMINI: ControlledDriver(Vendor.AGY)}
    made = await make_rig(tmp_path, clock, drivers)
    yield made
    await made.close()


async def test_the_package_line_names_the_commander_or_none_for_every_brain(
    rig: BrainRig,
) -> None:
    host = rig.host
    assert host.commander_line(CLAUDE, "thread-1") == "[本对话的总指挥: 无]"
    assert host.commander_line(GEMINI, "thread-1") == "[本对话的总指挥: 无]"
    app = create_app(rig.kernel, TOKEN, PORT)
    transport = httpx.ASGITransport(app=app, raise_app_exceptions=False)
    async with httpx.AsyncClient(
        transport=transport, base_url=f"http://127.0.0.1:{PORT}/api/v1", headers=AUTH
    ) as client:
        body = mission_spec("M-0001").model_dump(mode="json")
        await client.post("/missions", json=body, params={"activate": "true"})
        await client.post("/missions/M-0001/branches", json={"id": "B-01", "title": "m"})
        # open a session the kernel knows, then claim the seat from it
        from orchestra.schemas.events import KernelActor  # noqa: PLC0415
        from orchestra.schemas.payloads import BrainSessionStarted, typed_draft  # noqa: PLC0415

        started = BrainSessionStarted(
            member=CLAUDE, session_id="claude-1", model="opus", effort="high", thread="thread-1"
        )
        await rig.kernel.emit(typed_draft(started, actor=KernelActor()))
        headers = {
            HEADER_ENTRY: "mcp",
            HEADER_VENDOR: "claude",
            HEADER_SESSION: "claude-1",
            HEADER_BRAIN_ENTRY: "chat",
        }
        claimed = await client.post("/missions/M-0001/seat:claim", headers=headers)
        assert claimed.status_code == 200, claimed.text
    assert host.commander_line(CLAUDE, "thread-1") == "[本对话的总指挥: 你 (任务 M-0001)]"
    assert host.commander_line(GEMINI, "thread-1") == "[本对话的总指挥: Claude (任务 M-0001)]"
