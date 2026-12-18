"""T-070 / PRJ-06: a hosted chat brain hands the requirements text to the kernel.

The brain has no write access to ``.orchestra/``: the kernel writes the file, opens the review
bound to its digest, and the engineering work orders go out once the user approved that text.
"""

import hashlib
from collections.abc import AsyncIterator
from pathlib import Path
from typing import Any

import httpx
import pytest

from orchestra.kernel.api import create_app
from orchestra.kernel.clock import ManualClock
from orchestra.kernel.core import Kernel
from orchestra.schemas.api import (
    HEADER_BRAIN_ENTRY,
    HEADER_ENTRY,
    HEADER_SESSION,
    HEADER_VENDOR,
    ApprovalCreated,
)
from orchestra.schemas.events import EventType, KernelActor
from orchestra.schemas.payloads import BrainSessionStarted, ChatMember, typed_draft
from orchestra.schemas.spec import TaskKind

from support import TOKEN, mission_spec, task_spec

PORT = 51237
BASE = f"http://127.0.0.1:{PORT}/api/v1"
AUTH = {"Authorization": f"Bearer {TOKEN}"}
M = "M-0001"
HOSTED = "hosted-sess"
OTHER = "other-sess"
CONSOLE = {HEADER_ENTRY: "console"}


def hosted(session: str = HOSTED) -> dict[str, str]:
    return {
        HEADER_ENTRY: "mcp",
        HEADER_VENDOR: "claude",
        HEADER_SESSION: session,
        HEADER_BRAIN_ENTRY: "chat",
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


async def engineering_mission(client: httpx.AsyncClient, kernel: Kernel) -> None:
    for session in (HOSTED,):
        started = BrainSessionStarted(
            member=ChatMember.CLAUDE, session_id=session, model="opus", effort="high"
        )
        await kernel.emit(typed_draft(started, actor=KernelActor()))
    spec = mission_spec(profile=["engineering"]).model_dump(mode="json")
    assert (await client.post("/missions", json=spec)).status_code == 201
    r = await client.post(f"/missions/{M}/branches", json={"id": "B-01", "title": "main"})
    assert r.status_code == 201
    assert (await client.post(f"/missions/{M}:activate")).status_code == 200
    claimed = await client.post(f"/missions/{M}/seat:claim", headers=hosted())
    assert claimed.status_code == 200, claimed.text


async def dispatch(client: httpx.AsyncClient, task: str) -> httpx.Response:
    return await client.post(
        "/tasks",
        json=task_spec(task, kind=TaskKind.IMPLEMENT).model_dump(mode="json"),
        headers=hosted(),
    )


async def review(
    client: httpx.AsyncClient, text: str, headers: dict[str, str] | None = None
) -> httpx.Response:
    body: dict[str, Any] = {
        "kind": "requirements_review",
        "question": "Approve requirements?",
        "requirements": text,
    }
    return await client.post(f"/missions/{M}/approvals", headers=headers or hosted(), json=body)


async def approve(client: httpx.AsyncClient, approval: str) -> httpx.Response:
    return await client.post(
        f"/approvals/{approval}:resolve",
        headers=CONSOLE,
        json={"approved": True, "consent": {"channel": "console"}},
    )


async def test_hosted_brain_writes_requirements_and_the_user_approval_releases_the_work(
    client: httpx.AsyncClient, kernel: Kernel
) -> None:
    await engineering_mission(client, kernel)
    refused = await dispatch(client, "T-0001")
    assert refused.status_code == 409 and "requirements=" in refused.json()["hint"]

    made = await review(client, "# Requirements\n\n- login\n")
    assert made.status_code == 201, made.text
    approval = ApprovalCreated.model_validate(made.json()).approval
    path = kernel.paths.events.parent / "missions" / M / "requirements.md"
    assert path.read_bytes() == b"# Requirements\n\n- login\n"
    assert (
        kernel.state.approvals[approval].requirements_sha256
        == hashlib.sha256(path.read_bytes()).hexdigest()
    )
    assert (await dispatch(client, "T-0001")).status_code == 409  # not yet reviewed

    assert (await approve(client, approval)).status_code == 200
    assert (await dispatch(client, "T-0001")).status_code == 201


async def test_a_hosted_session_without_the_seat_is_refused(
    client: httpx.AsyncClient, kernel: Kernel
) -> None:
    await engineering_mission(client, kernel)
    refused = await review(client, "# Not mine\n", hosted(OTHER))
    assert refused.status_code in (403, 409), refused.text
    assert not (kernel.paths.events.parent / "missions" / M / "requirements.md").exists()
    assert any(e.type is EventType.COMMAND_REJECTED for e in kernel.events())


async def test_rewriting_the_text_makes_the_old_approval_useless(
    client: httpx.AsyncClient, kernel: Kernel
) -> None:
    await engineering_mission(client, kernel)
    first = ApprovalCreated.model_validate((await review(client, "# v1\n")).json()).approval
    assert (await approve(client, first)).status_code == 200
    assert (await dispatch(client, "T-0001")).status_code == 201

    second = ApprovalCreated.model_validate((await review(client, "# v2\n")).json()).approval
    blocked = await dispatch(client, "T-0002")
    assert blocked.status_code == 409
    assert (await approve(client, second)).status_code == 200
    assert (await dispatch(client, "T-0002")).status_code == 201
