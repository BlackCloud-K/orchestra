import json
import os
from pathlib import Path

import httpx
import pytest

from orchestra.client import KernelApiError, KernelClient, KernelNotRunningError
from orchestra.kernel.ids import encode_ulid
from orchestra.schemas.api import (
    ApiError,
    ApprovalSummary,
    BranchBody,
    KernelInfo,
    MissionSummary,
    Receipt,
    StatusView,
    TaskDetail,
    TaskSummary,
)
from orchestra.schemas.common import Vendor
from orchestra.schemas.events import Event, EventType, UserActor
from orchestra.schemas.spec import TaskKind

from support import TOKEN, TS, mission_spec, task_spec


def _receipt(seq: int = 1, event_type: EventType = EventType.MISSION_CREATED) -> Receipt:
    return Receipt(seq=seq, id=encode_ulid(1700000000000 + seq), type=event_type)


def _write_kernel_files(config_dir: Path, *, port: int = 43210, token: str = TOKEN) -> None:
    info = KernelInfo(port=port, pid=os.getpid(), project=str(config_dir), started_at=TS)
    (config_dir / "kernel.json").write_text(info.model_dump_json(), encoding="utf-8")
    (config_dir / "token").write_text(token, encoding="utf-8")


def test_from_config_dir_missing_kernel_json(tmp_path: Path) -> None:
    with pytest.raises(KernelNotRunningError) as exc_info:
        KernelClient.from_config_dir(tmp_path)
    assert "orchestra serve" in exc_info.value.hint


def test_from_config_dir_corrupt_kernel_json(tmp_path: Path) -> None:
    (tmp_path / "kernel.json").write_text("{not json", encoding="utf-8")
    with pytest.raises(KernelNotRunningError) as exc_info:
        KernelClient.from_config_dir(tmp_path)
    assert "kernel.json" in exc_info.value.reason


def test_from_config_dir_missing_or_empty_token(tmp_path: Path) -> None:
    info = KernelInfo(port=43210, pid=os.getpid(), project=str(tmp_path), started_at=TS)
    (tmp_path / "kernel.json").write_text(info.model_dump_json(), encoding="utf-8")

    with pytest.raises(KernelNotRunningError) as exc_info:
        KernelClient.from_config_dir(tmp_path)
    assert "token" in exc_info.value.reason

    (tmp_path / "token").write_text("   \n", encoding="utf-8")
    with pytest.raises(KernelNotRunningError) as exc_info2:
        KernelClient.from_config_dir(tmp_path)
    assert "为空" in exc_info2.value.reason


def test_connect_error_raises_kernel_not_running(tmp_path: Path) -> None:
    _write_kernel_files(tmp_path)

    def _fail(request: httpx.Request) -> httpx.Response:
        raise httpx.ConnectError("connection refused", request=request)

    transport = httpx.MockTransport(_fail)
    with (
        KernelClient.from_config_dir(tmp_path, transport=transport) as client,
        pytest.raises(KernelNotRunningError) as exc_info,
    ):
        client.health()
    assert "orchestra serve" in exc_info.value.hint


def test_all_m1_endpoints_with_mock_transport(tmp_path: Path) -> None:
    _write_kernel_files(tmp_path, port=55123, token=TOKEN)
    recorded: list[tuple[str, str, str | None, str | None, bytes]] = []

    m_spec = mission_spec("M-0001")
    t_spec = task_spec("T-0001")
    status_view = StatusView(
        seq=3,
        active_missions=("M-0001",),
        missions=(MissionSummary(id="M-0001", title="Demo", status="active", mode="explore"),),
        tasks=(
            TaskSummary(
                id="T-0001",
                mission="M-0001",
                branch="B-01",
                title="Work",
                kind=TaskKind.IMPLEMENT,
                status="running",
                vendor=Vendor.CODEX,
                model="sol",
            ),
        ),
        pending_approvals=(
            ApprovalSummary(id="A-0001", mission="M-0001", kind="scope", question="Allow?"),
        ),
    )
    task_detail = TaskDetail(summary=status_view.tasks[0], spec=t_spec)
    event_item = Event(
        seq=1,
        id=encode_ulid(1700000000001),
        ts=TS,
        type=EventType.MISSION_CREATED,
        mission="M-0001",
        actor=UserActor(entry="cli"),
        payload={"id": "M-0001"},
    )

    routes: dict[str, httpx.Response] = {
        "/api/v1/health": httpx.Response(200, json={"ok": True, "seq": 3}),
        "/api/v1/status": httpx.Response(200, content=status_view.model_dump_json()),
        "/api/v1/missions": httpx.Response(
            201, content=_receipt(1, EventType.MISSION_CREATED).model_dump_json()
        ),
        "/api/v1/missions/M-0001/branches": httpx.Response(
            201, content=_receipt(2, EventType.BRANCH_CREATED).model_dump_json()
        ),
        "/api/v1/missions/M-0001:activate": httpx.Response(
            200, content=_receipt(3, EventType.MISSION_ACTIVATED).model_dump_json()
        ),
        "/api/v1/missions/M-0001:reopen": httpx.Response(
            200, content=_receipt(5, EventType.MISSION_REOPENED).model_dump_json()
        ),
        "/api/v1/missions/M-0001:complete": httpx.Response(
            200, content=_receipt(6, EventType.MISSION_COMPLETED).model_dump_json()
        ),
        "/api/v1/tasks": httpx.Response(
            201,
            content=json.dumps(
                {
                    **_receipt(7, EventType.TASK_SUBMITTED).model_dump(mode="json"),
                    "task": "T-0001",
                    "status": "ready",
                }
            ),
        ),
        "/api/v1/tasks/T-0001": httpx.Response(200, content=task_detail.model_dump_json()),
        "/api/v1/tasks/T-0001:cancel": httpx.Response(
            200, content=_receipt(8, EventType.TASK_CANCELLED).model_dump_json()
        ),
        "/api/v1/events": httpx.Response(200, content=f"[{event_item.model_dump_json()}]"),
    }

    def _handler(request: httpx.Request) -> httpx.Response:
        recorded.append(
            (
                request.method,
                str(request.url.raw_path, "ascii"),
                request.headers.get("authorization"),
                request.headers.get("x-orchestra-entry"),
                request.content,
            )
        )
        return routes[request.url.path]

    with KernelClient.from_config_dir(tmp_path, transport=httpx.MockTransport(_handler)) as client:
        assert client.health().seq == 3
        assert client.status(mission="M-0001").active_missions == ("M-0001",)
        assert client.create_mission(m_spec).seq == 1
        assert client.create_branch("M-0001", BranchBody(id="B-01", title="main")).seq == 2
        assert client.activate_mission("M-0001").seq == 3
        assert client.reopen_mission("M-0001").seq == 5
        assert client.complete_mission("M-0001", "paused").seq == 6
        assert client.complete_mission("M-0001").seq == 6
        assert client.dispatch_task(t_spec).seq == 7
        assert client.get_task("T-0001").summary.id == "T-0001"
        assert client.cancel_task("T-0001", "replaced").seq == 8
        events = client.list_events(after=0, limit=50)
        assert len(events) == 1
        assert events[0].seq == 1

    # /health must NOT send Authorization; all others must send Bearer token and X-Orchestra-Entry.
    assert recorded[0][0] == "GET"
    assert recorded[0][1] == "/api/v1/health"
    assert recorded[0][2] is None
    assert recorded[0][3] == "cli"

    for method, raw_path, auth, entry, _body in recorded[1:]:
        assert auth == f"Bearer {TOKEN}", f"{method} {raw_path} missing Bearer token"
        assert entry == "cli"

    assert recorded[1][1] == "/api/v1/status?mission=M-0001"
    assert json.loads(recorded[2][4])["id"] == "M-0001"
    assert json.loads(recorded[3][4]) == {"id": "B-01", "title": "main"}
    assert recorded[5][4] == b""
    assert json.loads(recorded[6][4]) == {"expected_status": "paused"}
    assert json.loads(recorded[8][4])["id"] == "T-0001"
    assert json.loads(recorded[10][4]) == {"reason": "replaced"}
    assert recorded[11][1] == "/api/v1/events?after=0&limit=50"


@pytest.mark.parametrize(
    ("status_code", "code"),
    [
        (401, "unauthorized"),
        (404, "not_found"),
        (409, "invalid_transition"),
        (422, "invalid_request"),
    ],
)
def test_api_error_statuses_raise_kernel_api_error(status_code: int, code: str) -> None:
    err = ApiError(code=code, reason="bad thing", hint="do this next")
    transport = httpx.MockTransport(
        lambda _req: httpx.Response(status_code, content=err.model_dump_json())
    )
    http = httpx.Client(base_url="http://127.0.0.1:9999", transport=transport)
    client = KernelClient(http, token=TOKEN)

    with pytest.raises(KernelApiError) as exc_info:
        client.status()

    assert exc_info.value.status_code == status_code
    assert exc_info.value.error == err
    assert exc_info.value.reason == "bad thing"
    assert exc_info.value.hint == "do this next"
    assert TOKEN not in str(exc_info.value)


def test_non_json_error_response_falls_back_cleanly() -> None:
    transport = httpx.MockTransport(lambda _req: httpx.Response(502, text="bad gateway"))
    http = httpx.Client(base_url="http://127.0.0.1:9999", transport=transport)
    client = KernelClient(http, token=TOKEN)

    with pytest.raises(KernelApiError) as exc_info:
        client.health()

    assert exc_info.value.status_code == 502
    assert exc_info.value.error.code == "internal"
    assert "502" in exc_info.value.reason


def test_stop_turns_posts_the_members_to_the_thread(tmp_path: Path) -> None:
    _write_kernel_files(tmp_path, port=55124, token=TOKEN)
    seen: list[tuple[str, dict[str, object]]] = []

    def handler(request: httpx.Request) -> httpx.Response:
        seen.append((request.url.path, json.loads(request.content)))
        return httpx.Response(200, json={"thread": "thread-2", "stopped": ["claude"]})

    with KernelClient.from_config_dir(tmp_path, transport=httpx.MockTransport(handler)) as client:
        result = client.stop_turns("thread-2", ["claude"])
    assert result.stopped == ("claude",)
    assert seen == [("/api/v1/chat/threads/thread-2:stop", {"members": ["claude"]})]
