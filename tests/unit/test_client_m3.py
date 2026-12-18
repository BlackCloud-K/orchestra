"""Unit tests for M3 commander endpoints and brain headers on KernelClient."""

import json
from typing import Any

import httpx

from orchestra.client import KernelClient
from orchestra.schemas.api import (
    MAX_WAIT_SECONDS,
    ApprovalBody,
    ApprovalCreated,
    ApprovalResolveBody,
    DecisionCreated,
    DecisionDraft,
    HandoverBody,
    KnowledgeBody,
    PendingSummary,
    PlanBody,
    Receipt,
    RelayBody,
    SeatGrant,
    SeatTransferBody,
    SupersedeBody,
    TaskDiffResponse,
)
from orchestra.schemas.common import Vendor
from orchestra.schemas.decision import DecisionLevel, Resolution
from orchestra.schemas.events import EventType
from orchestra.schemas.mission import Budget, MissionSpec, Mode
from orchestra.schemas.payloads import ApprovalKind, ConsentChannel, SessionIdentity, UserConsent
from orchestra.schemas.spec import DecisionRef

_ULID = "01ARZ3NDEKTSV4RRFFQ69G5FAV"
_CRED = "test-api-cred"


def _receipt(seq: int = 1, event_type: EventType = EventType.SEAT_CLAIMED) -> dict[str, Any]:
    return {"seq": seq, "id": _ULID, "type": event_type.value}


def _mock_m3_response(
    method: str, path: str, calls: list[tuple[str, str, Any]], body: Any
) -> httpx.Response:
    calls.append((method, path, body))
    static_map: dict[str, tuple[int, dict[str, Any]]] = {
        "/api/v1/missions/M-0001/seat:claim": (200, {"receipt": _receipt(), "token": "seat-t1"}),
        "/api/v1/tasks/T-0001/diff": (200, {"task": "T-0001", "patch": "diff --git a/x b/x"}),
    }
    if path in static_map:
        status, payload = static_map[path]
        return httpx.Response(status, json=payload)
    if path.endswith(("/decisions", ":supersede")):
        return httpx.Response(
            201,
            json={
                "receipt": _receipt(2, EventType.DECISION_RECORDED),
                "decision": {"id": "D-0001", "version": 1},
            },
        )
    if path.endswith("/approvals"):
        return httpx.Response(
            201,
            json={"receipt": _receipt(3, EventType.APPROVAL_REQUESTED), "approval": "A-0001"},
        )
    if method == "PATCH" and path == "/api/v1/missions/M-0001":
        return httpx.Response(
            202,
            json={"receipt": _receipt(4, EventType.APPROVAL_REQUESTED), "approval": "A-0002"},
        )
    if path in ("/api/v1/pending", "/api/v1/events/wait"):
        return httpx.Response(
            200,
            json={
                "after": 1,
                "latest_seq": 5,
                "count": 1,
                "urgent": True,
                "lines": ["T-0001 failed"],
            },
        )
    return httpx.Response(200, json=_receipt(1, EventType.MISSION_UPDATED))


def test_for_brain_headers_and_omitted_session() -> None:
    seen_headers: list[dict[str, str]] = []

    def handler(request: httpx.Request) -> httpx.Response:
        seen_headers.append(dict(request.headers))
        return httpx.Response(
            200,
            json=PendingSummary(after=0, latest_seq=3, count=0, urgent=False).model_dump(
                mode="json"
            ),
        )

    http = httpx.Client(base_url="http://127.0.0.1:1234", transport=httpx.MockTransport(handler))
    base = KernelClient(http, token=_CRED)

    seat_val = "seat-secret-val"
    brain_with_seat = base.for_brain(
        vendor=Vendor.CLAUDE,
        session_id="sess-1",
        seat_token=seat_val,
    )
    brain_with_seat.get_pending(after=0)

    brain_unknown = base.for_brain(vendor=Vendor.CODEX, session_id=None, seat_token=None)
    brain_unknown.get_pending(after=0)

    assert seen_headers[0]["x-orchestra-entry"] == "mcp"
    assert seen_headers[0]["x-orchestra-vendor"] == "claude"
    assert seen_headers[0]["x-orchestra-session"] == "sess-1"
    assert seen_headers[0]["x-orchestra-seat-token"] == seat_val
    assert seen_headers[0]["authorization"] == f"Bearer {_CRED}"

    assert seen_headers[1]["x-orchestra-entry"] == "mcp"
    assert seen_headers[1]["x-orchestra-vendor"] == "codex"
    assert "x-orchestra-session" not in seen_headers[1]
    assert "x-orchestra-seat-token" not in seen_headers[1]


def test_m3_client_endpoints() -> None:
    calls: list[tuple[str, str, Any]] = []

    def handler(request: httpx.Request) -> httpx.Response:
        body = json.loads(request.content.decode("utf-8")) if request.content else None
        return _mock_m3_response(request.method, request.url.path, calls, body)

    http = httpx.Client(base_url="http://127.0.0.1:1234", transport=httpx.MockTransport(handler))
    client = KernelClient(http, token=_CRED)

    grant = client.claim_seat("M-0001")
    assert isinstance(grant, SeatGrant)
    expected_seat = "seat-t1"
    assert grant.token == expected_seat

    assert isinstance(client.release_seat("M-0001", reason="done"), Receipt)
    assert isinstance(
        client.transfer_seat(
            "M-0001",
            SeatTransferBody(
                to=SessionIdentity(entry="codex", harness=Vendor.CODEX, session_key="s2"),
                consent=UserConsent(
                    channel=ConsentChannel.NATIVE, question="Transfer?", answer="Yes"
                ),
            ),
        ),
        Receipt,
    )
    assert isinstance(
        client.handover_branch("M-0001", "B-01", HandoverBody(to=None, user_quote="hand back")),
        Receipt,
    )
    assert isinstance(
        client.relay_to_holder(
            "M-0001", RelayBody(branch="B-01", text="please check", source_entry="cli")
        ),
        Receipt,
    )
    assert isinstance(client.answer_task("T-0001", "use UTF-8"), Receipt)
    assert isinstance(client.steer_task("T-0001", "add tests"), Receipt)

    diff = client.get_task_diff("T-0001")
    assert isinstance(diff, TaskDiffResponse)
    assert "diff --git" in diff.patch

    draft = DecisionDraft(
        level=DecisionLevel.L1,
        title="Use httpx",
        rationale="Already a dependency",
        resolution=Resolution.COMMANDER,
    )
    dec = client.record_decision("M-0001", draft)
    assert isinstance(dec, DecisionCreated)
    assert dec.decision == DecisionRef(id="D-0001", version=1)

    sup = client.supersede_decision("D-0001", SupersedeBody(draft=draft))
    assert isinstance(sup, DecisionCreated)

    app_created = client.request_approval(
        "M-0001", ApprovalBody(kind=ApprovalKind.EXTERNAL_OP, question="Proceed?")
    )
    assert isinstance(app_created, ApprovalCreated)
    assert app_created.approval == "A-0001"

    assert isinstance(
        client.resolve_approval(
            "A-0001",
            ApprovalResolveBody(
                approved=True,
                consent=UserConsent(
                    channel=ConsentChannel.NATIVE, question="Proceed?", answer="Yes"
                ),
            ),
        ),
        Receipt,
    )

    mission_spec = MissionSpec(
        id="M-0001",
        title="Test",
        mode=Mode.COLLAB,
        goal="Goal",
        success_criteria=("All tests pass",),
        budget=Budget(claude_weekly_pct=10.0, codex_weekly_pct=10.0, agy_weekly_pct=10.0),
    )
    patched = client.patch_mission("M-0001", mission_spec)
    assert isinstance(patched, ApprovalCreated)

    assert isinstance(
        client.write_knowledge("M-0001", KnowledgeBody(title="Note", body="Details")),
        Receipt,
    )
    assert isinstance(
        client.update_plan("M-0001", PlanBody(branch="B-01", text="# Plan")),
        Receipt,
    )
    pending = client.get_pending(after=1, mission="M-0001")
    assert isinstance(pending, PendingSummary)
    assert pending.urgent is True

    waited = client.wait_events(after=1, mission="M-0001", timeout=5)
    assert isinstance(waited, PendingSummary)
    assert waited.latest_seq == 5


def _segmented_client(answers: list[int]) -> tuple[KernelClient, list[str]]:
    """A client whose polls return ``answers[i]`` events; records each poll's timeout."""
    asked: list[str] = []

    def handler(request: httpx.Request) -> httpx.Response:
        asked.append(request.url.params["timeout"])
        count = answers[len(asked) - 1]
        body = PendingSummary(
            after=1, latest_seq=1 + count, count=count, urgent=False, lines=("x",) * count
        )
        return httpx.Response(200, content=body.model_dump_json())

    http = httpx.Client(base_url="http://127.0.0.1:9000", transport=httpx.MockTransport(handler))
    return KernelClient(http, token="t" * 64, owns_client=True), asked


def test_a_wait_longer_than_the_kernel_limit_is_split_into_polls() -> None:
    client, asked = _segmented_client([0, 0, 0])
    found = client.wait_events(after=1, timeout=2 * MAX_WAIT_SECONDS + 300)
    assert asked == [str(MAX_WAIT_SECONDS), str(MAX_WAIT_SECONDS), "300"]
    assert found.count == 0


def test_a_split_wait_returns_as_soon_as_events_arrive() -> None:
    client, asked = _segmented_client([0, 2, 0])
    found = client.wait_events(after=1, timeout=3 * MAX_WAIT_SECONDS)
    assert len(asked) == 2
    assert found.count == 2
