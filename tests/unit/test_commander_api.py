"""The commander API of the kernel (architecture.md 6.1, "M3 新增的端点"), in process.

Brain sessions are simulated with the identity headers ``orchestra mcp`` sends. Each endpoint
has a success case and a rejected case; rejected commands must also leave a ``command.rejected``.
"""

import asyncio
import hashlib
import json
from collections.abc import AsyncIterator
from datetime import timedelta
from pathlib import Path
from typing import Any, cast

import httpx
import pytest

from effects_support import load_policy
from orchestra.kernel.api import create_app
from orchestra.kernel.clock import ManualClock
from orchestra.kernel.core import Kernel
from orchestra.kernel.gitops import GitOps, GitOpsError
from orchestra.kernel.reducers import InvalidEventError, replay
from orchestra.kernel.reducers.state import ApprovalStatus, TaskStatus
from orchestra.kernel.scheduler import schedule
from orchestra.schemas.api import (
    HEADER_ENTRY,
    HEADER_SEAT_TOKEN,
    HEADER_SESSION,
    HEADER_VENDOR,
    ApprovalCreated,
    DecisionCreated,
    PendingSummary,
    SeatGrant,
)
from orchestra.schemas.common import Vendor
from orchestra.schemas.events import Event, EventDraft, EventType, KernelActor
from orchestra.schemas.payloads import SessionIdentity

from support import TOKEN, drive_kernel, mission_spec, task_spec

PORT = 51234
BASE = f"http://127.0.0.1:{PORT}/api/v1"
AUTH = {"Authorization": f"Bearer {TOKEN}"}
M = "M-0001"
CLAUDE_SESSION = "sess-a"
AGY_SESSION = "conv-b"
CONSOLE = {HEADER_ENTRY: "console"}


def brain(vendor: str, session: str | None, token: str | None = None) -> dict[str, str]:
    """The headers ``orchestra mcp`` sends for one brain session."""
    headers = {HEADER_ENTRY: "mcp", HEADER_VENDOR: vendor}
    if session is not None:
        headers[HEADER_SESSION] = session
    if token is not None:
        headers[HEADER_SEAT_TOKEN] = token
    return headers


def dump(model: Any) -> Any:
    return model.model_dump(mode="json")


@pytest.fixture
async def kernel(tmp_path: Path, clock: ManualClock) -> AsyncIterator[Kernel]:
    async with Kernel.open(tmp_path, clock=clock) as k:
        yield k


@pytest.fixture
def steerable() -> set[str]:
    """The tasks whose running turn takes steering notes (what the effect runner reports)."""
    return set()


@pytest.fixture
async def client(kernel: Kernel, steerable: set[str]) -> AsyncIterator[httpx.AsyncClient]:
    app = create_app(kernel, TOKEN, PORT, can_steer=lambda task: task in steerable)
    transport = httpx.ASGITransport(app=app, raise_app_exceptions=False)
    async with httpx.AsyncClient(transport=transport, base_url=BASE, headers=AUTH) as c:
        yield c


def rejections(kernel: Kernel) -> list[Event]:
    return [e for e in kernel.events() if e.type is EventType.COMMAND_REJECTED]


def consent(channel: str, **texts: str) -> dict[str, Any]:
    return {"channel": channel, **texts}


async def start_mission(client: httpx.AsyncClient) -> str:
    """An active mission with branch B-01 whose seat the Claude session ``sess-a`` holds.

    Returns the holder's seat token.
    """
    assert (await client.post("/missions", json=dump(mission_spec()))).status_code == 201
    r = await client.post(f"/missions/{M}/branches", json={"id": "B-01", "title": "main"})
    assert r.status_code == 201
    assert (await client.post(f"/missions/{M}:activate")).status_code == 200
    r = await client.post(f"/missions/{M}/seat:claim", headers=brain("claude", CLAUDE_SESSION))
    assert r.status_code == 200, r.text
    return SeatGrant.model_validate(r.json()).token


async def submit(
    client: httpx.AsyncClient, token: str, task: str = "T-0001", **kw: Any
) -> httpx.Response:
    spec = task_spec(task, **kw)
    return await client.post(
        "/tasks", json=dump(spec), headers=brain("claude", CLAUDE_SESSION, token)
    )


# ---------------------------------------------------------------------------- seats (AUT-01..03)


async def test_claim_returns_a_token_and_the_log_keeps_only_its_hash(
    client: httpx.AsyncClient, kernel: Kernel
) -> None:
    token = await start_mission(client)
    claimed = next(e for e in kernel.events() if e.type is EventType.SEAT_CLAIMED)
    assert claimed.payload["token_sha256"] == hashlib.sha256(token.encode()).hexdigest()
    assert claimed.actor.model_dump() == {
        "kind": "brain",
        "vendor": "claude",
        "session": CLAUDE_SESSION,
        "seat": None,
    }
    for event in kernel.events():  # the plain token is nowhere in the log
        assert token not in json.dumps(event.model_dump(mode="json"))
    seat = kernel.state.missions[M].seat
    assert seat is not None
    assert seat.holder == SessionIdentity(
        entry="claude-code", harness=Vendor.CLAUDE, session_key=CLAUDE_SESSION
    )
    status = (await client.get("/status")).json()
    assert status["missions"][0]["seat_holder"] == f"claude-code session {CLAUDE_SESSION}"


async def test_the_holder_claiming_again_gets_a_new_token(
    client: httpx.AsyncClient, kernel: Kernel
) -> None:
    old = await start_mission(client)
    r = await client.post(f"/missions/{M}/seat:claim", headers=brain("claude", CLAUDE_SESSION))
    assert r.status_code == 200
    new = SeatGrant.model_validate(r.json()).token
    assert new != old
    assert (await submit(client, new)).status_code == 201
    stale = await submit(client, old, "T-0002")
    assert stale.status_code == 409  # the old token no longer proves anything
    assert stale.json()["code"] == "not_authorized"
    assert rejections(kernel)[-1].payload["command"] == "tasks.submit"


async def test_another_session_cannot_claim_a_held_seat(
    client: httpx.AsyncClient, kernel: Kernel
) -> None:
    await start_mission(client)
    r = await client.post(f"/missions/{M}/seat:claim", headers=brain("agy", AGY_SESSION))
    assert r.status_code == 409
    assert r.json()["code"] == "conflict"
    assert "claude-code session sess-a" in r.json()["reason"]
    (rejected,) = rejections(kernel)
    assert rejected.payload["command"] == "seat.claim"
    assert rejected.actor.model_dump()["session"] == AGY_SESSION


async def test_claim_needs_a_session(client: httpx.AsyncClient, kernel: Kernel) -> None:
    await start_mission(client)
    r = await client.post(f"/missions/{M}/seat:claim", headers=brain("agy", None))
    assert r.status_code == 409
    assert "session id" in r.json()["reason"]
    assert "cannot obtain this session id" in r.json()["reason"]
    assert "harness" in r.json()["hint"] and "MCP" in r.json()["hint"]
    r = await client.post(f"/missions/{M}/seat:claim")  # the user has no session to hold it
    assert r.status_code == 409
    assert len(rejections(kernel)) == 2


async def test_the_holder_with_its_token_may_command(client: httpx.AsyncClient) -> None:
    token = await start_mission(client)
    assert (await submit(client, token)).status_code == 201


async def test_other_unknown_and_advisor_sessions_cannot_command(
    client: httpx.AsyncClient, kernel: Kernel
) -> None:
    token = await start_mission(client)
    spec = dump(task_spec("T-0001"))
    for headers in (
        brain("agy", AGY_SESSION),  # an advisor: no seat
        brain("agy", None),  # an unknown session
        brain("claude", CLAUDE_SESSION),  # the holder, but without its token
        brain("claude", CLAUDE_SESSION, "wrong"),
    ):
        r = await client.post("/tasks", json=spec, headers=headers)
        assert r.status_code == 409, headers
        assert r.json()["code"] == "not_authorized"
        assert r.json()["hint"]
    logged = rejections(kernel)
    assert [e.payload["command"] for e in logged] == ["tasks.submit"] * 4
    assert kernel.state.tasks == {}
    for headers in (brain("agy", AGY_SESSION), brain("agy", None)):  # everyone can read
        assert (await client.get("/status", headers=headers)).status_code == 200
        assert (await client.get("/pending", headers=headers)).status_code == 200
    assert (await submit(client, token)).status_code == 201


async def test_a_brain_request_needs_a_known_vendor(client: httpx.AsyncClient) -> None:
    r = await client.post(
        "/missions", json=dump(mission_spec()), headers={HEADER_ENTRY: "mcp", HEADER_VENDOR: "gpt"}
    )
    assert r.status_code == 422


async def test_release_by_the_holder_and_not_by_others(
    client: httpx.AsyncClient, kernel: Kernel
) -> None:
    token = await start_mission(client)
    r = await client.post(f"/missions/{M}/seat:release", json={}, headers=brain("agy", AGY_SESSION))
    assert r.status_code == 409
    assert len(rejections(kernel)) == 1
    r = await client.post(
        f"/missions/{M}/seat:release",
        json={"reason": "done"},
        headers=brain("claude", CLAUDE_SESSION, token),
    )
    assert r.status_code == 200
    assert kernel.state.missions[M].seat is None
    r = await client.post(f"/missions/{M}/seat:claim", headers=brain("agy", AGY_SESSION))
    assert r.status_code == 200  # free again


TRANSFER_TO = {"entry": "agy", "harness": "agy", "session_key": AGY_SESSION}
ASKED = "May I hand the command seat to the Antigravity session conv-b?"


async def test_a_transfer_needs_the_users_consent(
    client: httpx.AsyncClient, kernel: Kernel
) -> None:
    token = await start_mission(client)
    holder = brain("claude", CLAUDE_SESSION, token)
    url = f"/missions/{M}/seat:transfer"
    # a native consent without the recorded question and answer is not a consent at all
    r = await client.post(
        url, json={"to": TRANSFER_TO, "consent": consent("native")}, headers=holder
    )
    assert r.status_code == 422
    # a brain cannot claim that the user clicked in the console
    r = await client.post(
        url, json={"to": TRANSFER_TO, "consent": consent("console")}, headers=holder
    )
    assert r.status_code == 409
    assert r.json()["code"] == "not_authorized"
    assert rejections(kernel)[-1].payload["command"] == "seat.transfer"
    seat = kernel.state.missions[M].seat
    assert seat is not None
    assert seat.holder.session_key == CLAUDE_SESSION


async def test_a_transfer_with_recorded_consent_moves_the_seat(
    client: httpx.AsyncClient, kernel: Kernel
) -> None:
    token = await start_mission(client)
    recorded = consent("native", question=ASKED, answer="Yes, hand it over.")
    r = await client.post(
        f"/missions/{M}/seat:transfer",
        json={"to": TRANSFER_TO, "consent": recorded},
        headers=brain("claude", CLAUDE_SESSION, token),
    )
    assert r.status_code == 200
    moved = next(e for e in kernel.events() if e.type is EventType.SEAT_TRANSFERRED)
    assert moved.payload["consent"] == {
        "channel": "native",
        "question": ASKED,
        "answer": "Yes, hand it over.",
    }
    assert (await submit(client, token)).status_code == 409  # the old holder lost the seat
    # the receiving session gets its token by claiming
    r = await client.post(f"/missions/{M}/seat:claim", headers=brain("agy", AGY_SESSION))
    assert r.status_code == 200
    new = SeatGrant.model_validate(r.json()).token
    r = await client.post(
        "/tasks", json=dump(task_spec("T-0001")), headers=brain("agy", AGY_SESSION, new)
    )
    assert r.status_code == 201


async def test_the_console_may_transfer_with_a_click(
    client: httpx.AsyncClient, kernel: Kernel
) -> None:
    await start_mission(client)
    body = {"to": TRANSFER_TO, "consent": consent("console")}
    # the CLI is not the console: a click-consent from there is refused
    assert (await client.post(f"/missions/{M}/seat:transfer", json=body)).status_code == 409
    r = await client.post(f"/missions/{M}/seat:transfer", json=body, headers=CONSOLE)
    assert r.status_code == 200
    seat = kernel.state.missions[M].seat
    assert seat is not None
    assert seat.holder.session_key == AGY_SESSION


# ---------------------------------------------------------------------------- branches, relay

USER_WORDS = "  Tell B-01: use the 2nd dataset\N{NO-BREAK SPACE}too -- like this!  \n(second)"
OWNER_ID = {"entry": "agy", "harness": "agy", "session_key": AGY_SESSION}


async def test_handover_records_the_users_words_and_moves_the_queue(
    client: httpx.AsyncClient, kernel: Kernel
) -> None:
    token = await start_mission(client)
    holder = brain("claude", CLAUDE_SESSION, token)
    assert (await submit(client, token)).status_code == 201
    quote = "give branch B-01 to the agy session"
    r = await client.post(
        f"/missions/{M}/branches/B-01:handover",
        json={"to": OWNER_ID, "user_quote": quote},
        headers=holder,
    )
    assert r.status_code == 200
    handed = next(e for e in kernel.events() if e.type is EventType.BRANCH_HANDED_OVER)
    assert handed.payload["user_quote"] == quote
    assert handed.branch == "B-01"
    branch = kernel.state.missions[M].branches["B-01"]
    assert branch.owner is not None
    assert branch.handover_quote == quote
    assert kernel.state.tasks["T-0001"].spec.branch == "B-01"  # the queue stays with the branch
    # the former owner can no longer dispatch there; the new owner can (AUT-05)
    r = await submit(client, token, "T-0002")
    assert r.status_code == 409
    assert "handed over" in r.json()["reason"]
    r = await client.post(
        "/tasks", json=dump(task_spec("T-0002")), headers=brain("agy", AGY_SESSION)
    )
    assert r.status_code == 201
    # handing back needs the commander, not the new owner
    r = await client.post(
        f"/missions/{M}/branches/B-01:handover",
        json={"to": None, "user_quote": "take it back"},
        headers=brain("agy", AGY_SESSION),
    )
    assert r.status_code == 409


async def test_handover_is_refused_to_a_non_commander(
    client: httpx.AsyncClient, kernel: Kernel
) -> None:
    await start_mission(client)
    r = await client.post(
        f"/missions/{M}/branches/B-01:handover",
        json={"to": OWNER_ID, "user_quote": "x"},
        headers=brain("agy", AGY_SESSION),
    )
    assert r.status_code == 409
    assert rejections(kernel)[0].payload["command"] == "branches.handover"
    assert kernel.state.missions[M].branches["B-01"].owner is None


async def test_a_relay_reaches_the_owner_verbatim_and_urgently(
    client: httpx.AsyncClient, kernel: Kernel
) -> None:
    token = await start_mission(client)
    seen = kernel.state.seq
    r = await client.post(
        f"/missions/{M}/relay",
        json={"branch": "B-01", "text": USER_WORDS, "source_entry": "console"},
        headers=CONSOLE,
    )
    assert r.status_code == 200
    relayed = next(e for e in kernel.events() if e.type is EventType.RELAY_FORWARDED)
    assert relayed.payload["text"] == USER_WORDS  # not a character changed
    assert relayed.payload["source_entry"] == "console"
    # B-01 was not handed over, so the commander owns it and sees the relay, urgently
    r = await client.get(
        "/pending", params={"after": seen}, headers=brain("claude", CLAUDE_SESSION, token)
    )
    summary = PendingSummary.model_validate(r.json())
    assert summary.urgent
    assert summary.count == 1
    assert USER_WORDS in summary.lines[0]
    assert "console" in summary.lines[0]
    # another session does not get someone else's relay
    r = await client.get("/pending", params={"after": seen}, headers=brain("agy", AGY_SESSION))
    assert PendingSummary.model_validate(r.json()).count == 0


async def test_a_relay_follows_a_handed_over_branch(
    client: httpx.AsyncClient, kernel: Kernel
) -> None:
    token = await start_mission(client)
    holder = brain("claude", CLAUDE_SESSION, token)
    await client.post(
        f"/missions/{M}/branches/B-01:handover",
        json={"to": OWNER_ID, "user_quote": "yours"},
        headers=holder,
    )
    seen = kernel.state.seq
    await client.post(
        f"/missions/{M}/relay",
        json={"branch": "B-01", "text": USER_WORDS, "source_entry": "claude-code"},
        headers=holder,
    )
    owner = await client.get("/pending", params={"after": seen}, headers=brain("agy", AGY_SESSION))
    assert PendingSummary.model_validate(owner.json()).urgent
    old = await client.get("/pending", params={"after": seen}, headers=holder)
    assert PendingSummary.model_validate(old.json()).count == 0


async def test_a_relay_to_an_unknown_branch_is_rejected(
    client: httpx.AsyncClient, kernel: Kernel
) -> None:
    await start_mission(client)
    r = await client.post(
        f"/missions/{M}/relay", json={"branch": "B-09", "text": "hi", "source_entry": "cli"}
    )
    assert r.status_code == 409
    assert r.json()["code"] == "unknown_object"
    assert len(rejections(kernel)) == 1


# ---------------------------------------------------------------------------- answer, steer


async def test_answer_lets_a_blocked_task_continue(
    client: httpx.AsyncClient, kernel: Kernel
) -> None:
    token = await start_mission(client)
    await submit(client, token)
    await drive_kernel(kernel, "T-0001", TaskStatus.BLOCKED)
    r = await client.post(
        "/tasks/T-0001:answer", json={"answer": "use JSON"}, headers=brain("agy", AGY_SESSION)
    )
    assert r.status_code == 409  # an advisor does not answer for the commander
    r = await client.post(
        "/tasks/T-0001:answer",
        json={"answer": "use JSON"},
        headers=brain("claude", CLAUDE_SESSION, token),
    )
    assert r.status_code == 200
    assert kernel.state.tasks["T-0001"].status is TaskStatus.READY
    assert kernel.state.tasks["T-0001"].attempt_log[-1].answer == "use JSON"
    r = await client.post("/tasks/T-0001:answer", json={"answer": "again"})
    assert r.status_code == 409  # it is not waiting any more


async def test_steer_goes_into_the_running_turn_when_the_driver_can(
    client: httpx.AsyncClient, kernel: Kernel, steerable: set[str]
) -> None:
    token = await start_mission(client)
    await submit(client, token)
    await drive_kernel(kernel, "T-0001", TaskStatus.RUNNING)
    steerable.add("T-0001")
    r = await client.post("/tasks/T-0001:steer", json={"text": "also cover empty input"})
    assert r.status_code == 200
    steered = next(e for e in kernel.events() if e.type is EventType.TASK_STEERED)
    assert steered.payload["queued"] is False
    assert kernel.state.tasks["T-0001"].pending_steers == ()


async def test_steer_is_queued_when_the_driver_cannot_or_no_turn_runs(
    client: httpx.AsyncClient, kernel: Kernel
) -> None:
    token = await start_mission(client)
    await submit(client, token)
    await submit(client, token, "T-0002")
    await drive_kernel(kernel, "T-0001", TaskStatus.RUNNING)  # a driver without steering
    r = await client.post("/tasks/T-0001:steer", json={"text": "use the second dataset"})
    assert r.status_code == 200
    await drive_kernel(kernel, "T-0002", TaskStatus.READY)  # between turns
    r = await client.post("/tasks/T-0002:steer", json={"text": "mind the budget"})
    assert r.status_code == 200
    queued = [e.payload["queued"] for e in kernel.events() if e.type is EventType.TASK_STEERED]
    assert queued == [True, True]
    assert kernel.state.tasks["T-0001"].pending_steers == ("use the second dataset",)
    assert kernel.state.tasks["T-0002"].pending_steers == ("mind the budget",)


async def test_steer_is_refused_for_a_finished_task_and_for_non_commanders(
    client: httpx.AsyncClient, kernel: Kernel
) -> None:
    token = await start_mission(client)
    await submit(client, token)
    r = await client.post(
        "/tasks/T-0001:steer", json={"text": "x"}, headers=brain("agy", AGY_SESSION)
    )
    assert r.status_code == 409
    await drive_kernel(kernel, "T-0001", TaskStatus.VERIFIED)
    r = await client.post("/tasks/T-0001:steer", json={"text": "x"})
    assert r.status_code == 409
    assert r.json()["code"] == "illegal_transition"
    assert len(rejections(kernel)) == 2
    assert (await client.post("/tasks/T-0099:steer", json={"text": "x"})).status_code == 404


# ---------------------------------------------------------------------------- decisions

DRAFT = {
    "level": "L2",
    "title": "Use a transformer",
    "rationale": "The baseline plateaus.",
    "alternatives": [{"title": "Bigger CNN", "why_not": "costly"}],
    "resolution": "commander",
}


async def test_decisions_get_numbers_versions_and_a_markdown_file(
    client: httpx.AsyncClient, kernel: Kernel, tmp_path: Path
) -> None:
    token = await start_mission(client)
    holder = brain("claude", CLAUDE_SESSION, token)
    r = await client.post(f"/missions/{M}/decisions", json=DRAFT, headers=holder)
    assert r.status_code == 201
    created = DecisionCreated.model_validate(r.json())
    assert (created.decision.id, created.decision.version) == ("D-0001", 1)
    assert created.receipt.type is EventType.DECISION_RECORDED
    path = tmp_path / ".orchestra/missions/M-0001/decisions/D-0001.md"
    text = path.read_text(encoding="utf-8")
    assert text.startswith("# D-0001 v1: Use a transformer")
    assert "Bigger CNN: costly" in text
    second = await client.post(f"/missions/{M}/decisions", json=DRAFT, headers=holder)
    assert DecisionCreated.model_validate(second.json()).decision.id == "D-0002"


async def test_only_the_commander_records_decisions_above_l0(
    client: httpx.AsyncClient, kernel: Kernel
) -> None:
    await start_mission(client)
    r = await client.post(f"/missions/{M}/decisions", json=DRAFT, headers=brain("agy", AGY_SESSION))
    assert r.status_code == 409
    assert rejections(kernel)[0].payload["command"] == "decisions.record"
    r = await client.post(
        f"/missions/{M}/decisions",
        json={**DRAFT, "level": "L0"},
        headers=brain("agy", AGY_SESSION),
    )
    assert r.status_code == 201  # carrying out the plan needs no command rights


async def test_supersede_cascades_and_rewrites_the_file(
    client: httpx.AsyncClient, kernel: Kernel, tmp_path: Path
) -> None:
    token = await start_mission(client)
    holder = brain("claude", CLAUDE_SESSION, token)
    await client.post(f"/missions/{M}/decisions", json=DRAFT, headers=holder)
    source = {"id": "D-0001", "version": 1}
    queued, stopped, finishing, done = "T-0001", "T-0002", "T-0003", "T-0004"
    for task in (queued, stopped, finishing, done):
        spec = dump(task_spec(task)) | {"from_decision": source}
        assert (await client.post("/tasks", json=spec, headers=holder)).status_code == 201
    await drive_kernel(kernel, queued, TaskStatus.READY)
    for task in (stopped, finishing):
        await drive_kernel(kernel, task, TaskStatus.RUNNING)
    await drive_kernel(kernel, done, TaskStatus.VERIFIED)

    body = {
        "draft": {**DRAFT, "title": "Use a graph network"},
        "dispositions": [
            {"task": stopped, "action": "stop"},
            {"task": finishing, "action": "finish"},
        ],
    }
    r = await client.post("/decisions/D-0001:supersede", json=body, headers=holder)
    assert r.status_code == 200, r.text
    created = DecisionCreated.model_validate(r.json())
    assert (created.decision.id, created.decision.version) == ("D-0001", 2)
    tasks = kernel.state.tasks
    assert tasks[queued].status is TaskStatus.CANCELLED  # not started: cancelled
    assert tasks[stopped].status is TaskStatus.CANCELLED  # running, "stop": cancelled
    assert tasks[finishing].status is TaskStatus.RUNNING  # running, "finish": runs to the end
    assert tasks[finishing].superseded
    assert tasks[done].status is TaskStatus.VERIFIED  # finished: kept, marked
    assert tasks[done].superseded
    base = tmp_path / ".orchestra/missions/M-0001/decisions"
    assert (base / "D-0001.md").read_text(encoding="utf-8").startswith("# D-0001 v2: Use a graph")
    old = (base / "D-0001.v1.md").read_text(encoding="utf-8")
    assert old.startswith("# D-0001 v1") and "Superseded by D-0001 v2" in old


async def test_a_task_from_a_superseded_decision_is_refused(
    client: httpx.AsyncClient, kernel: Kernel
) -> None:
    token = await start_mission(client)
    holder = brain("claude", CLAUDE_SESSION, token)
    await client.post(f"/missions/{M}/decisions", json=DRAFT, headers=holder)
    await client.post(
        "/decisions/D-0001:supersede", json={"draft": {**DRAFT, "title": "v2"}}, headers=holder
    )
    spec = dump(task_spec("T-0001")) | {"from_decision": {"id": "D-0001", "version": 1}}
    r = await client.post("/tasks", json=spec, headers=holder)
    assert r.status_code == 409
    assert r.json()["code"] == "decision_superseded"
    assert rejections(kernel)[-1].payload["command"] == "tasks.submit"
    spec["from_decision"] = {"id": "D-0001", "version": 2}
    assert (await client.post("/tasks", json=spec, headers=holder)).status_code == 201


async def test_supersede_of_an_unknown_decision_is_404(client: httpx.AsyncClient) -> None:
    await start_mission(client)
    r = await client.post("/decisions/D-0009:supersede", json={"draft": DRAFT})
    assert r.status_code == 404


# ---------------------------------------------------------------------------- approvals

QUESTION = "Run T-0001? It may use 25% of the weekly quota."


async def request_approval(client: httpx.AsyncClient, token: str, task: str | None = None) -> str:
    body: dict[str, Any] = {"kind": "task_over_quota", "question": QUESTION}
    if task is not None:
        body["task"] = task
    r = await client.post(
        f"/missions/{M}/approvals", json=body, headers=brain("claude", CLAUDE_SESSION, token)
    )
    assert r.status_code == 201, r.text
    return ApprovalCreated.model_validate(r.json()).approval


async def test_an_approval_holds_its_task_and_the_console_resolves_it(
    client: httpx.AsyncClient, kernel: Kernel
) -> None:
    token = await start_mission(client)
    await submit(client, token)
    await submit(client, token, "T-0002")
    await drive_kernel(kernel, "T-0001", TaskStatus.READY)
    await drive_kernel(kernel, "T-0002", TaskStatus.READY)
    approval = await request_approval(client, token, "T-0001")
    assert approval == "A-0001"
    assert kernel.state.tasks["T-0001"].status is TaskStatus.BLOCKED  # DEC-07
    assert kernel.state.tasks["T-0002"].status is TaskStatus.READY  # unrelated work goes on
    status = (await client.get("/status")).json()
    assert status["pending_approvals"][0]["question"] == QUESTION
    r = await client.post(
        f"/approvals/{approval}:resolve",
        json={"approved": True, "consent": consent("console")},
        headers=CONSOLE,
    )
    assert r.status_code == 200
    assert kernel.state.approvals[approval].status is ApprovalStatus.APPROVED
    assert kernel.state.tasks["T-0001"].status is TaskStatus.READY


async def test_a_native_approval_must_repeat_the_question(
    client: httpx.AsyncClient, kernel: Kernel
) -> None:
    token = await start_mission(client)
    await submit(client, token)
    await drive_kernel(kernel, "T-0001", TaskStatus.READY)
    approval = await request_approval(client, token, "T-0001")
    holder = brain("claude", CLAUDE_SESSION, token)
    url = f"/approvals/{approval}:resolve"
    wrong = consent("native", question="Is it OK to proceed?", answer="yes")
    r = await client.post(url, json={"approved": True, "consent": wrong}, headers=holder)
    assert r.status_code == 409
    assert r.json()["code"] == "invalid_payload"
    assert rejections(kernel)[-1].payload["command"] == "approvals.resolve"
    assert kernel.state.tasks["T-0001"].status is TaskStatus.BLOCKED
    blank = consent("native", question=QUESTION, answer="  ")  # no answer, no consent
    r = await client.post(url, json={"approved": True, "consent": blank}, headers=holder)
    assert r.status_code == 422
    r = await client.post(  # a brain cannot pose as the console
        url, json={"approved": True, "consent": consent("console")}, headers=holder
    )
    assert r.status_code == 409
    assert r.json()["code"] == "not_authorized"
    right = consent("native", question=QUESTION, answer="Yes, go ahead.")
    r = await client.post(url, json={"approved": True, "consent": right}, headers=holder)
    assert r.status_code == 200
    recorded = next(e for e in kernel.events() if e.type is EventType.APPROVAL_RESOLVED)
    assert recorded.payload["consent"] == {
        "channel": "native",
        "question": QUESTION,
        "answer": "Yes, go ahead.",
    }
    assert kernel.state.tasks["T-0001"].status is TaskStatus.READY


async def test_a_rejected_approval_cancels_its_task(
    client: httpx.AsyncClient, kernel: Kernel
) -> None:
    token = await start_mission(client)
    await submit(client, token)
    await drive_kernel(kernel, "T-0001", TaskStatus.READY)
    approval = await request_approval(client, token, "T-0001")
    body = {"approved": False, "consent": consent("console")}
    r = await client.post(f"/approvals/{approval}:resolve", json=body, headers=CONSOLE)
    assert r.status_code == 200
    assert kernel.state.tasks["T-0001"].status is TaskStatus.CANCELLED
    again = await client.post(f"/approvals/{approval}:resolve", json=body, headers=CONSOLE)
    assert again.status_code == 409
    missing = await client.post("/approvals/A-0099:resolve", json=body, headers=CONSOLE)
    assert missing.status_code == 404


async def test_only_the_commander_asks_for_approvals(
    client: httpx.AsyncClient, kernel: Kernel
) -> None:
    await start_mission(client)
    r = await client.post(
        f"/missions/{M}/approvals",
        json={"kind": "other", "question": "Shall we?"},
        headers=brain("agy", AGY_SESSION),
    )
    assert r.status_code == 409
    assert rejections(kernel)[0].payload["command"] == "approvals.request"


# ---------------------------------------------------------------------------- PATCH mission


def revised(**changes: Any) -> dict[str, Any]:
    return dump(mission_spec(**changes))


async def test_adding_a_metric_changes_the_mission_at_once(
    client: httpx.AsyncClient, kernel: Kernel
) -> None:
    await client.post("/missions", json=revised(metrics=("acc",)))
    r = await client.patch(f"/missions/{M}", json=revised(metrics=("acc", "f1")))
    assert r.status_code == 200
    assert r.json()["type"] == "mission.updated"
    assert kernel.state.missions[M].spec.metrics == ("acc", "f1")


async def test_removing_a_metric_waits_for_approval(
    client: httpx.AsyncClient, kernel: Kernel
) -> None:
    await client.post("/missions", json=revised(metrics=("acc", "f1")))
    r = await client.patch(f"/missions/{M}", json=revised(metrics=("acc",)))
    assert r.status_code == 202
    created = ApprovalCreated.model_validate(r.json())
    assert created.receipt.type is EventType.APPROVAL_REQUESTED
    approval = kernel.state.approvals[created.approval]
    assert approval.kind.value == "metric_change"
    assert "f1" in approval.question
    assert kernel.state.missions[M].spec.metrics == ("acc", "f1")  # not yet
    r = await client.post(
        f"/approvals/{created.approval}:resolve",
        json={"approved": True, "consent": consent("console")},
        headers=CONSOLE,
    )
    assert r.status_code == 200
    assert kernel.state.missions[M].spec.metrics == ("acc",)


async def test_a_refused_metric_change_changes_nothing(
    client: httpx.AsyncClient, kernel: Kernel
) -> None:
    await client.post("/missions", json=revised(metrics=("acc", "f1")))
    r = await client.patch(f"/missions/{M}", json=revised(metrics=("acc",)))
    approval = ApprovalCreated.model_validate(r.json()).approval
    await client.post(
        f"/approvals/{approval}:resolve",
        json={"approved": False, "consent": consent("console")},
        headers=CONSOLE,
    )
    assert kernel.state.missions[M].spec.metrics == ("acc", "f1")


async def test_replacing_the_primary_metric_is_a_red_line(
    client: httpx.AsyncClient, kernel: Kernel
) -> None:
    first = {"name": "acc", "direction": "max"}
    await client.post("/missions", json=revised(metrics=("acc", "loss"), primary_metric=first))
    r = await client.patch(
        f"/missions/{M}",
        json=revised(metrics=("acc", "loss"), primary_metric={"name": "loss", "direction": "min"}),
    )
    assert r.status_code == 202
    created = ApprovalCreated.model_validate(r.json())
    assert kernel.state.approvals[created.approval].kind.value == "primary_metric_change"
    primary = kernel.state.missions[M].spec.primary_metric
    assert primary is not None
    assert primary.name == "acc"  # unchanged until approved


async def test_naming_a_first_primary_metric_is_only_an_addition(
    client: httpx.AsyncClient, kernel: Kernel
) -> None:
    await client.post("/missions", json=revised(metrics=("acc",)))
    r = await client.patch(
        f"/missions/{M}",
        json=revised(metrics=("acc",), primary_metric={"name": "acc", "direction": "max"}),
    )
    assert r.status_code == 200


async def test_a_mission_change_by_an_advisor_is_refused(
    client: httpx.AsyncClient, kernel: Kernel
) -> None:
    await start_mission(client)
    r = await client.patch(
        f"/missions/{M}", json=revised(goal="something else"), headers=brain("agy", AGY_SESSION)
    )
    assert r.status_code == 409
    assert rejections(kernel)[0].payload["command"] == "missions.update"
    assert (await client.patch("/missions/M-0099", json=revised(id="M-0099"))).status_code == 404


# ---------------------------------------------------------------------------- knowledge, plans


async def test_knowledge_carries_author_time_and_source(
    client: httpx.AsyncClient, kernel: Kernel, tmp_path: Path
) -> None:
    token = await start_mission(client)
    await submit(client, token)
    r = await client.post(
        f"/missions/{M}/knowledge",
        json={
            "title": "Dataset X has duplicates",
            "body": "About 3% of the rows repeat.\nDrop them first.",
            "source_task": "T-0001",
        },
        headers=brain("agy", AGY_SESSION),  # every participant may write knowledge
    )
    assert r.status_code == 201
    event = next(e for e in kernel.events() if e.type is EventType.KNOWLEDGE_WRITTEN)
    assert event.payload["author"] == f"agy session {AGY_SESSION}"
    (path,) = (tmp_path / ".orchestra/knowledge").glob("K-*.md")
    assert path.name == f"K-{event.seq:06d}-dataset-x-has-duplicates.md"
    text = path.read_text(encoding="utf-8")
    assert text.startswith("# Dataset X has duplicates\n")
    assert f"- Author: agy session {AGY_SESSION}" in text
    assert f"- Time: {event.ts.isoformat()}" in text
    assert "- Source task: T-0001" in text
    assert "Drop them first." in text


async def test_knowledge_needs_real_sources_and_a_session(
    client: httpx.AsyncClient, kernel: Kernel, tmp_path: Path
) -> None:
    await start_mission(client)
    base = {"title": "t", "body": "b"}
    r = await client.post(f"/missions/{M}/knowledge", json={**base, "source_task": "T-0042"})
    assert r.status_code == 409
    r = await client.post(f"/missions/{M}/knowledge", json=base, headers=brain("agy", None))
    assert r.status_code == 409
    assert len(rejections(kernel)) == 2
    assert not (tmp_path / ".orchestra/knowledge").exists()


async def test_a_plan_is_written_to_the_branch_with_its_hash(
    client: httpx.AsyncClient, kernel: Kernel, tmp_path: Path
) -> None:
    token = await start_mission(client)
    text = "1. Reproduce the baseline\n2. Try a transformer\n"
    r = await client.post(
        f"/missions/{M}/plans",
        json={"branch": "B-01", "text": text},
        headers=brain("claude", CLAUDE_SESSION, token),
    )
    assert r.status_code == 200
    plan = tmp_path / ".orchestra/missions/M-0001/branches/B-01/plan.md"
    assert plan.read_text(encoding="utf-8") == text
    event = next(e for e in kernel.events() if e.type is EventType.PLAN_UPDATED)
    assert event.payload["sha256"] == hashlib.sha256(text.encode()).hexdigest()
    r = await client.post(
        f"/missions/{M}/plans",
        json={"branch": "B-01", "text": "mine now"},
        headers=brain("agy", AGY_SESSION),
    )
    assert r.status_code == 409
    assert plan.read_text(encoding="utf-8") == text
    r = await client.post(f"/missions/{M}/plans", json={"branch": "B-07", "text": "x"})
    assert r.status_code == 409


# ---------------------------------------------------------------------------- pending, wait


async def test_pending_lists_what_happened_after_a_sequence(
    client: httpx.AsyncClient, kernel: Kernel
) -> None:
    token = await start_mission(client)
    holder = brain("claude", CLAUDE_SESSION, token)
    await submit(client, token)
    seen = kernel.state.seq
    await drive_kernel(kernel, "T-0001", TaskStatus.VERIFIED)
    r = await client.get("/pending", params={"after": seen}, headers=holder)
    summary = PendingSummary.model_validate(r.json())
    assert summary.after == seen
    assert summary.latest_seq == kernel.state.seq
    assert (summary.count, summary.urgent) == (1, False)
    assert "task.verified T-0001" in summary.lines[0]
    after = {"after": summary.latest_seq}
    nothing = PendingSummary.model_validate((await client.get("/pending", params=after)).json())
    assert (nothing.count, nothing.urgent, nothing.latest_seq) == (0, False, summary.latest_seq)
    assert (await client.get("/pending", params={"mission": "M-0099"})).status_code == 404
    assert (await client.get("/pending", params={"after": -1})).status_code == 422


async def test_wait_returns_an_urgent_event_at_once(
    client: httpx.AsyncClient, kernel: Kernel
) -> None:
    token = await start_mission(client)
    await submit(client, token)
    seen = kernel.state.seq
    await drive_kernel(kernel, "T-0001", TaskStatus.BLOCKED)
    r = await client.get("/events/wait", params={"after": seen, "timeout": 5})
    summary = PendingSummary.model_validate(r.json())
    assert summary.urgent
    assert "T-0001 is blocked and asks: which file?" in summary.lines[-1]


async def test_wait_holds_ordinary_events_for_the_window_and_wakes_once(
    client: httpx.AsyncClient, kernel: Kernel, clock: ManualClock
) -> None:
    """CHT-10: five tasks finishing within a minute wake the commander once (a sixth is still
    queued, so the mission is not quiet)."""
    token = await start_mission(client)
    tasks = [f"T-000{n}" for n in range(1, 6)]
    for task in [*tasks, "T-0006"]:
        await submit(client, token, task)
    seen = kernel.state.seq
    for task in tasks:
        await drive_kernel(kernel, task, TaskStatus.VERIFIED)
        clock.advance(timedelta(seconds=10))  # 50 seconds in all
    # inside the 3 minute window nothing comes back
    r = await client.get("/events/wait", params={"after": seen, "timeout": 0.05})
    held = PendingSummary.model_validate(r.json())
    assert (held.count, held.urgent, held.latest_seq) == (0, False, seen)
    # once the oldest of them is older than the window, they all come back in one answer
    clock.advance(timedelta(minutes=3))
    r = await client.get("/events/wait", params={"after": seen, "timeout": 0.05})
    woken = PendingSummary.model_validate(r.json())
    assert (woken.count, woken.urgent) == (5, False)
    assert woken.latest_seq == kernel.state.seq
    # the next wait starts after them: nothing is left to wake for
    r = await client.get("/events/wait", params={"after": woken.latest_seq, "timeout": 0.05})
    assert PendingSummary.model_validate(r.json()).count == 0


async def test_wait_wakes_at_once_when_the_last_task_of_the_mission_finishes(
    client: httpx.AsyncClient, kernel: Kernel
) -> None:
    """Nothing else is on its way, so holding the news for the window only delays the
    commander."""
    token = await start_mission(client)
    await submit(client, token, "T-0001")
    await submit(client, token, "T-0002")
    seen = kernel.state.seq
    await drive_kernel(kernel, "T-0001", TaskStatus.VERIFIED)
    r = await client.get("/events/wait", params={"after": seen, "timeout": 0.05})
    assert PendingSummary.model_validate(r.json()).count == 0  # T-0002 is still queued
    await drive_kernel(kernel, "T-0002", TaskStatus.VERIFIED)
    r = await client.get("/events/wait", params={"after": seen, "timeout": 5})
    woken = PendingSummary.model_validate(r.json())
    assert woken.count >= 2
    assert not woken.urgent


async def test_wait_wakes_when_an_urgent_event_arrives_while_waiting(
    client: httpx.AsyncClient, kernel: Kernel
) -> None:
    token = await start_mission(client)
    await submit(client, token)
    seen = kernel.state.seq
    waiting = asyncio.create_task(client.get("/events/wait", params={"after": seen, "timeout": 20}))
    await asyncio.sleep(0.05)
    assert not waiting.done()
    await drive_kernel(kernel, "T-0001", TaskStatus.BLOCKED)
    r = await asyncio.wait_for(waiting, 10)
    assert PendingSummary.model_validate(r.json()).urgent


async def test_a_sessions_own_events_do_not_wake_it(
    client: httpx.AsyncClient, kernel: Kernel
) -> None:
    token = await start_mission(client)
    holder = brain("claude", CLAUDE_SESSION, token)
    seen = kernel.state.seq
    asked = {"kind": "other", "question": "ok?"}
    await client.post(f"/missions/{M}/approvals", json=asked, headers=holder)
    own = await client.get("/pending", params={"after": seen}, headers=holder)
    assert PendingSummary.model_validate(own.json()).count == 0
    other = await client.get("/pending", params={"after": seen}, headers=brain("agy", AGY_SESSION))
    assert PendingSummary.model_validate(other.json()).urgent


# ---------------------------------------------------------------------------- diff (MCP-07)


class FakeGit:
    """Stands in for ``GitOps.task_diff``; the real one is tested in ``test_gitops.py``."""

    def __init__(self, patch: str | None) -> None:
        self.patch = patch
        self.asked: list[tuple[str, str]] = []

    async def task_diff(self, mission: str, task: str) -> str:
        self.asked.append((mission, task))
        if self.patch is None:
            raise GitOpsError("worktree is gone")
        return self.patch


async def diff_client(kernel: Kernel, git: FakeGit) -> AsyncIterator[httpx.AsyncClient]:
    app = create_app(kernel, TOKEN, PORT, git=cast(GitOps, git))
    transport = httpx.ASGITransport(app=app, raise_app_exceptions=False)
    async with httpx.AsyncClient(transport=transport, base_url=BASE, headers=AUTH) as c:
        yield c


async def test_the_diff_of_a_task_that_ran(client: httpx.AsyncClient, kernel: Kernel) -> None:
    token = await start_mission(client)
    await submit(client, token)
    git = FakeGit("diff --git a/x b/x\n")
    async for c in diff_client(kernel, git):
        r = await c.get("/tasks/T-0001/diff")
        assert r.status_code == 404  # not dispatched yet: nothing to show
        assert "not been dispatched" in r.json()["reason"]
        await drive_kernel(kernel, "T-0001", TaskStatus.RUNNING)
        r = await c.get("/tasks/T-0001/diff")
        assert r.status_code == 200
        assert r.json() == {"task": "T-0001", "patch": "diff --git a/x b/x\n"}
        assert git.asked == [(M, "T-0001")]
        assert (await c.get("/tasks/T-0099/diff")).status_code == 404
        git.patch = None
        r = await c.get("/tasks/T-0001/diff")
        assert r.status_code == 409
        assert r.json()["code"] == "git_unavailable"


async def test_the_diff_needs_a_kernel_with_git(client: httpx.AsyncClient, kernel: Kernel) -> None:
    token = await start_mission(client)
    await submit(client, token)
    await drive_kernel(kernel, "T-0001", TaskStatus.RUNNING)
    r = await client.get("/tasks/T-0001/diff")
    assert r.status_code == 503


async def test_round8_quota_is_readable_without_a_seat(
    client: httpx.AsyncClient, kernel: Kernel, clock: ManualClock
) -> None:
    at = clock.now().isoformat()
    await kernel.emit(
        EventDraft(
            type=EventType.QUOTA_SNAPSHOT,
            actor=KernelActor(),
            payload={
                "vendor": "codex",
                "read_at": at,
                "windows": [{"name": "weekly", "used_percent": 99}],
            },
        )
    )
    await kernel.emit(
        EventDraft(
            type=EventType.VENDOR_PAUSED,
            actor=KernelActor(),
            payload={"vendor": "claude", "until": at, "resume_at": at},
        )
    )
    response = await client.get("/quota", headers=brain("agy", None))
    assert response.status_code == 200, response.text
    claude, codex, agy = response.json()["vendors"]
    assert [v["vendor"] for v in (claude, codex, agy)] == ["claude", "codex", "agy"]
    assert claude["paused_until"] and claude["read_at"] is None
    assert codex["read_at"] and codex["deferring"] and not codex["paused_until"]
    assert codex["windows"][0]["used_percent"] == 99
    assert agy["windows"] == [] and agy["read_at"] is None
    assert (await client.get("/quota", headers={"Authorization": ""})).status_code == 401


async def test_advisor_proposal_reaches_commander_without_changing_tasks(
    client: httpx.AsyncClient, kernel: Kernel
) -> None:
    token = await start_mission(client)
    assert (await submit(client, token)).status_code == 201
    state = kernel.state
    response = await client.post(
        f"/missions/{M}/proposals",
        json={"text": "Check the empty input.", "task": "T-0001"},
        headers=brain("agy", AGY_SESSION),
    )
    assert response.status_code == 201, response.text
    assert kernel.state.seq == state.seq + 1 and kernel.state.tasks == state.tasks
    assert response.json()["type"] == "proposal.made"
    pending = await client.get(
        "/pending",
        params={"after": state.seq, "mission": M},
        headers=brain("claude", CLAUDE_SESSION, token),
    )
    summary = PendingSummary.model_validate(pending.json())
    assert summary.count == 1 and not summary.urgent
    assert "agy session conv-b" in summary.lines[0] and "Check the empty input." in summary.lines[0]
    response = await client.post("/missions/M-9999/proposals", json={"text": "Unknown mission."})
    assert response.status_code == 404


async def test_utterance_is_verbatim_in_approval_detail_but_never_approves(
    client: httpx.AsyncClient, kernel: Kernel
) -> None:
    token = await start_mission(client)
    commander = brain("claude", CLAUDE_SESSION, token)
    requested = await client.post(
        f"/missions/{M}/approvals",
        headers=commander,
        json={"kind": "other", "question": "Proceed?"},
    )
    approval = ApprovalCreated.model_validate(requested.json()).approval
    before = kernel.state.seq
    text = "  Yes.\r\n\t" + "\u96ea" * 1500 + "  "
    body = {"harness": "claude", "session_key": CLAUDE_SESSION, "text": text}
    mismatch = await client.post(
        "/utterances", json=body, headers=brain("claude", "some-other-session")
    )
    assert mismatch.status_code == 409
    saved = await client.post("/utterances", json=body)
    assert saved.status_code == 201, saved.text
    (event,) = tuple(e for e in kernel.events(before) if e.type.value == "user.utterance")
    assert event.payload["text"] == text
    assert event.actor.model_dump() == {"kind": "user", "entry": "claude-code"}
    assert event.mission == M
    assert kernel.state.approvals[approval].status is ApprovalStatus.PENDING
    pending = await client.get("/pending", params={"after": before}, headers=commander)
    assert PendingSummary.model_validate(pending.json()).count == 0
    unrelated = {**body, "session_key": "some-other-session", "text": "Unrelated"}
    assert (await client.post("/utterances", json=unrelated)).status_code == 201
    resolution = await client.post(
        f"/approvals/{approval}:resolve",
        headers=commander,
        json={"approved": False, "consent": consent("native", question="Proceed?", answer="No")},
    )
    assert resolution.status_code == 200, resolution.text
    detail = await client.get(f"/approvals/{approval}")
    assert detail.json()["status"] == "rejected"
    assert detail.json()["consent"]["answer"] == "No"
    assert detail.json()["evidence"]["text"] == text
    assert replay(kernel.events()) == kernel.state


@pytest.mark.parametrize("channel", ["console", "native"])
async def test_engineering_gate_tracks_the_reviewed_file(
    client: httpx.AsyncClient, kernel: Kernel, channel: str, tmp_path: Path
) -> None:
    token = await start_mission(client)
    spec = mission_spec(profile=["engineering", "research"])
    commander = brain("claude", CLAUDE_SESSION, token)
    assert (await client.patch(f"/missions/{M}", json=dump(spec))).status_code == 200
    path = kernel.paths.events.parent / "missions" / M / "requirements.md"
    path.parent.mkdir(parents=True)
    path.write_text("# First draft\n", encoding="utf-8")
    for kind, task in (("implement", "T-0001"), ("fix", "T-0002")):
        blocked = await submit(client, token, task, kind=kind)
        assert blocked.status_code == 409, blocked.text
        assert "requirements_review" in blocked.json()["hint"]
        assert task not in kernel.state.tasks
    for kind, task in (("explore", "T-0003"), ("research", "T-0004")):
        assert (await submit(client, token, task, kind=kind)).status_code == 201

    async def request() -> str:
        response = await client.post(
            f"/missions/{M}/approvals",
            headers=commander,
            json={"kind": "requirements_review", "question": "Approve requirements?"},
        )
        assert response.status_code == 201, response.text
        return ApprovalCreated.model_validate(response.json()).approval

    async def approve(approval: str) -> httpx.Response:
        headers = CONSOLE if channel == "console" else commander
        texts = (
            {} if channel == "console" else {"question": "Approve requirements?", "answer": "Yes."}
        )
        return await client.post(
            f"/approvals/{approval}:resolve",
            headers=headers,
            json={"approved": True, "consent": consent(channel, **texts)},
        )

    stale = await request()
    path.write_text("# Second draft\n", encoding="utf-8")
    assert (await approve(stale)).status_code == 409
    assert (await approve(await request())).status_code == 200
    assert (await submit(client, token, "T-0001", kind="implement")).status_code == 201
    assert (await submit(client, token, "T-0002", kind="fix")).status_code == 201
    await drive_kernel(kernel, "T-0001", TaskStatus.READY)
    configs = load_policy(tmp_path / "config")
    digest = hashlib.sha256(path.read_bytes()).hexdigest()
    (dispatch,) = schedule(kernel.state, configs, requirements_sha256=digest)
    assert dispatch.type is EventType.TASK_DISPATCHED

    approved_bytes = path.read_bytes()
    path.unlink()
    (defer,) = schedule(kernel.state, configs)
    assert defer.type is EventType.TASK_DEFERRED and defer.payload["task"] == "T-0001"
    with pytest.raises(InvalidEventError, match=r"requirements\.md"):
        await kernel.emit(dispatch)
    assert (await submit(client, token, "T-0005", kind="implement")).status_code == 409
    path.write_bytes(approved_bytes)
    committed = await kernel.emit(dispatch)
    assert committed.type is EventType.TASK_DISPATCHED
    assert replay(kernel.events()) == kernel.state


# ------------------------------------------------- requirements text through the kernel (T-070)

TEXT = "# Requirements\n\n需求一: 登录。\r\n"


async def ask_review(
    client: httpx.AsyncClient, headers: dict[str, str], text: str | None = TEXT, **extra: Any
) -> httpx.Response:
    body: dict[str, Any] = {"kind": "requirements_review", "question": "Approve requirements?"}
    if text is not None:
        body["requirements"] = text
    return await client.post(f"/missions/{M}/approvals", headers=headers, json={**body, **extra})


async def test_the_kernel_writes_the_requirements_and_binds_the_review_to_them(
    client: httpx.AsyncClient, kernel: Kernel
) -> None:
    token = await start_mission(client)
    await client.patch(f"/missions/{M}", json=dump(mission_spec(profile=["engineering"])))
    commander = brain("claude", CLAUDE_SESSION, token)
    assert (await submit(client, token, kind="implement")).status_code == 409

    created = await ask_review(client, commander)
    assert created.status_code == 201, created.text
    approval = ApprovalCreated.model_validate(created.json()).approval
    path = kernel.paths.events.parent / "missions" / M / "requirements.md"
    data = path.read_bytes()
    assert data == "# Requirements\n\n需求一: 登录。\n".encode()
    digest = hashlib.sha256(data).hexdigest()
    assert kernel.state.approvals[approval].requirements_sha256 == digest

    detail = (await client.get(f"/approvals/{approval}")).json()
    assert detail["requirements_text"] == data.decode()
    assert (await submit(client, token, kind="implement")).status_code == 409  # not reviewed yet

    # the user's click on the card and their words in the conversation both approve it
    done = await client.post(
        f"/approvals/{approval}:resolve",
        headers=CONSOLE,
        json={"approved": True, "consent": consent("console")},
    )
    assert done.status_code == 200, done.text
    assert (await submit(client, token, kind="implement")).status_code == 201
    assert replay(kernel.events()) == kernel.state


async def test_approving_the_requirements_in_the_conversation_works(
    client: httpx.AsyncClient,
) -> None:
    token = await start_mission(client)
    await client.patch(f"/missions/{M}", json=dump(mission_spec(profile=["engineering"])))
    commander = brain("claude", CLAUDE_SESSION, token)
    approval = ApprovalCreated.model_validate((await ask_review(client, commander)).json()).approval
    done = await client.post(
        f"/approvals/{approval}:resolve",
        headers=commander,
        json={
            "approved": True,
            "consent": consent("native", question="Approve requirements?", answer="Yes."),
        },
    )
    assert done.status_code == 200, done.text
    assert (await submit(client, token, kind="implement")).status_code == 201


async def test_a_session_without_the_seat_cannot_write_requirements(
    client: httpx.AsyncClient, kernel: Kernel
) -> None:
    await start_mission(client)
    path = kernel.paths.events.parent / "missions" / M / "requirements.md"
    for headers in (
        brain("claude", "someone-else"),
        brain("codex", CLAUDE_SESSION),
        CONSOLE,
    ):
        refused = await ask_review(client, headers)
        assert refused.status_code in (403, 409), refused.text
        assert not path.exists()
    assert not [a for a in kernel.state.approvals.values() if a.requirements_sha256]
    assert rejections(kernel)


async def test_blank_or_misplaced_requirements_are_refused_with_a_next_step(
    client: httpx.AsyncClient, kernel: Kernel
) -> None:
    token = await start_mission(client)
    commander = brain("claude", CLAUDE_SESSION, token)
    blank = await ask_review(client, commander, "  \n")
    assert blank.status_code == 409 and "requirements" in blank.json()["hint"]
    other = await client.post(
        f"/missions/{M}/approvals",
        headers=commander,
        json={"kind": "external_op", "question": "Go?", "requirements": TEXT},
    )
    assert other.status_code in (400, 409, 422), other.text
    missing = await ask_review(client, commander, None)  # no text and no file written yet
    assert missing.status_code == 409 and "requirements" in missing.json()["hint"]
    assert not (kernel.paths.events.parent / "missions" / M / "requirements.md").exists()


async def test_rewriting_the_requirements_voids_the_earlier_approval(
    client: httpx.AsyncClient, kernel: Kernel
) -> None:
    token = await start_mission(client)
    await client.patch(f"/missions/{M}", json=dump(mission_spec(profile=["engineering"])))
    commander = brain("claude", CLAUDE_SESSION, token)
    first = ApprovalCreated.model_validate((await ask_review(client, commander)).json()).approval
    approve = {"approved": True, "consent": consent("console")}
    assert (
        await client.post(f"/approvals/{first}:resolve", headers=CONSOLE, json=approve)
    ).status_code == 200
    assert (await submit(client, token, kind="implement")).status_code == 201

    second = ApprovalCreated.model_validate(
        (await ask_review(client, commander, TEXT + "需求二\n")).json()
    ).approval
    assert second != first
    assert kernel.state.approvals[first].status is ApprovalStatus.APPROVED
    blocked = await submit(client, token, "T-0002", kind="implement")
    assert blocked.status_code == 409 and "requirements_review" in blocked.json()["hint"]
    stale = await client.get(f"/approvals/{first}")
    assert stale.json()["requirements_text"] is None  # the file no longer matches that review
    assert (
        await client.post(f"/approvals/{second}:resolve", headers=CONSOLE, json=approve)
    ).status_code == 200
    assert (await submit(client, token, "T-0002", kind="implement")).status_code == 201
