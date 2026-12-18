"""The HTTP API (architecture.md 6.1): endpoints, errors, auth and Host checks."""

from collections.abc import AsyncIterator
from pathlib import Path
from typing import Any

import httpx
import pytest

from orchestra.kernel.api import create_app
from orchestra.kernel.clock import ManualClock
from orchestra.kernel.core import Kernel
from orchestra.kernel.reducers.state import MissionStatus
from orchestra.schemas.api import ApiError, StatusView, TaskDetail
from orchestra.schemas.events import Event, EventType

from support import TOKEN, mission_spec, task_spec

PORT = 51234
BASE = f"http://127.0.0.1:{PORT}/api/v1"
AUTH = {"Authorization": f"Bearer {TOKEN}"}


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


def dump(model: Any) -> Any:
    return model.model_dump(mode="json")


async def make_mission(client: httpx.AsyncClient, mission: str = "M-0001") -> None:
    r = await client.post("/missions", json=dump(mission_spec(mission)))
    assert r.status_code == 201, r.text
    r = await client.post(f"/missions/{mission}/branches", json={"id": "B-01", "title": "main"})
    assert r.status_code == 201, r.text


async def rejections(kernel: Kernel) -> list[Event]:
    return [e for e in kernel.events() if e.type is EventType.COMMAND_REJECTED]


# ---------------------------------------------------------------------------- health, auth


async def test_health_needs_no_token(client: httpx.AsyncClient) -> None:
    r = await client.get("/health", headers={"Authorization": ""})
    assert r.status_code == 200
    assert r.json() == {"ok": True, "seq": 0}


@pytest.mark.parametrize("headers", [{"Authorization": ""}, {"Authorization": "Bearer nope"}])
async def test_missing_or_wrong_token_is_401(
    client: httpx.AsyncClient, headers: dict[str, str]
) -> None:
    r = await client.get("/status", headers=headers)
    assert r.status_code == 401
    error = ApiError.model_validate(r.json())
    assert error.code == "unauthorized"
    assert error.hint


async def test_console_page_is_served_without_a_token_but_the_api_is_not(
    client: httpx.AsyncClient,
) -> None:
    root = BASE.removesuffix("/api/v1")
    page = await client.get(f"{root}/", headers={"Authorization": ""})
    assert page.status_code == 200
    assert "<html" in page.text
    api = await client.get(f"{root}/api/v1/missions/M-0001", headers={"Authorization": ""})
    assert api.status_code == 401
    host = await client.get(f"{root}/", headers={"Host": "evil.example"})
    assert host.status_code == 403


async def test_console_files_are_revalidated_so_an_upgrade_is_never_served_stale(
    client: httpx.AsyncClient,
) -> None:
    root = BASE.removesuffix("/api/v1")
    for path in ("/", "/js/api.js", "/console.css"):
        r = await client.get(f"{root}{path}", headers={"Authorization": ""})
        assert r.status_code == 200, path
        assert r.headers.get("cache-control") == "no-cache", path


async def test_the_group_chat_routes_are_mounted(client: httpx.AsyncClient) -> None:
    sent = await client.post("/chat/messages", json={"text": "hello", "mentions": ["claude"]})
    assert sent.status_code == 201, sent.text
    history = await client.get("/chat")
    assert history.status_code == 200
    assert "hello" in history.text


async def test_non_bearer_scheme_is_401(client: httpx.AsyncClient) -> None:
    r = await client.get("/status", headers={"Authorization": f"Basic {TOKEN}"})
    assert r.status_code == 401


@pytest.mark.parametrize("host", ["evil.example.com", "127.0.0.1", "127.0.0.1:1", "localhost"])
async def test_bad_host_is_403_even_for_health(client: httpx.AsyncClient, host: str) -> None:
    for path in ("/health", "/status"):
        r = await client.get(path, headers={"Host": host})
        assert r.status_code == 403
        assert ApiError.model_validate(r.json()).code == "bad_host"


async def test_localhost_host_is_accepted(client: httpx.AsyncClient) -> None:
    r = await client.get("/status", headers={"Host": f"localhost:{PORT}"})
    assert r.status_code == 200


async def test_unknown_path_is_404_api_error(client: httpx.AsyncClient) -> None:
    r = await client.get("/nothing-here")
    assert r.status_code == 404
    assert ApiError.model_validate(r.json()).code == "not_found"


async def test_wrong_method_is_405_api_error(client: httpx.AsyncClient) -> None:
    r = await client.delete("/status")
    assert r.status_code == 405
    ApiError.model_validate(r.json())


# ---------------------------------------------------------------------------- missions


async def test_create_mission_returns_receipt_and_actor_defaults_to_cli(
    client: httpx.AsyncClient, kernel: Kernel
) -> None:
    r = await client.post("/missions", json=dump(mission_spec()))
    assert r.status_code == 201
    assert r.json()["seq"] == 1
    assert r.json()["type"] == "mission.created"
    event = next(iter(kernel.events()))
    assert event.actor.model_dump() == {"kind": "user", "entry": "cli"}


async def test_console_entry_header_sets_the_actor(
    client: httpx.AsyncClient, kernel: Kernel
) -> None:
    r = await client.post(
        "/missions", json=dump(mission_spec()), headers={"X-Orchestra-Entry": "console"}
    )
    assert r.status_code == 201
    assert next(iter(kernel.events())).actor.model_dump() == {"kind": "user", "entry": "console"}


async def test_unknown_entry_header_is_422(client: httpx.AsyncClient, kernel: Kernel) -> None:
    r = await client.post(
        "/missions", json=dump(mission_spec()), headers={"X-Orchestra-Entry": "robot"}
    )
    assert r.status_code == 422
    assert ApiError.model_validate(r.json()).code == "invalid_request"
    assert kernel.state.seq == 0


async def test_malformed_body_is_422(client: httpx.AsyncClient, kernel: Kernel) -> None:
    r = await client.post("/missions", json={"id": "M-0001"})
    assert r.status_code == 422
    assert ApiError.model_validate(r.json()).code == "invalid_request"
    r = await client.post("/missions", content=b"not json", headers={"Content-Type": "text/plain"})
    assert r.status_code == 422
    assert kernel.state.seq == 0


async def test_duplicate_mission_is_409_and_recorded(
    client: httpx.AsyncClient, kernel: Kernel
) -> None:
    await make_mission(client)
    before = kernel.state
    r = await client.post("/missions", json=dump(mission_spec()))
    assert r.status_code == 409
    error = ApiError.model_validate(r.json())
    assert error.code == "duplicate"
    assert error.reason
    assert error.hint
    logged = await rejections(kernel)
    assert len(logged) == 1
    assert logged[0].payload["command"] == "missions.create"
    assert logged[0].payload["code"] == "duplicate"
    # the rejection is an event, but no mission state changed
    assert kernel.state.missions == before.missions
    assert kernel.state.seq == before.seq + 1


async def test_lifecycle_activate_complete_reopen(client: httpx.AsyncClient) -> None:
    await make_mission(client)
    assert (await client.post("/missions/M-0001:activate")).status_code == 200
    status = StatusView.model_validate((await client.get("/status")).json())
    assert status.active_missions == ("M-0001",)
    assert (await client.post("/missions/M-0001/branches/B-01:complete")).status_code == 200
    assert (await client.post("/missions/M-0001:complete")).status_code == 200
    r_reopen = await client.post("/missions/M-0001:reopen")
    assert r_reopen.status_code == 200
    assert r_reopen.json()["type"] == "mission.reopened"


async def test_illegal_lifecycle_transition_is_409(
    client: httpx.AsyncClient, kernel: Kernel
) -> None:
    await make_mission(client)
    r = await client.post("/missions/M-0001:complete")  # not active yet
    assert r.status_code == 409
    assert len(await rejections(kernel)) == 1


@pytest.mark.parametrize(
    ("path", "body"),
    [
        ("/missions/M-0009:activate", None),
        ("/missions/M-0009:complete", None),
        ("/missions/M-0009:reopen", None),
        ("/missions/M-0009/branches", {"id": "B-01", "title": "t"}),
        ("/tasks/T-0009:cancel", {"reason": "x"}),
    ],
)
async def test_unknown_object_is_404_and_writes_nothing(
    client: httpx.AsyncClient, kernel: Kernel, path: str, body: dict[str, str] | None
) -> None:
    r = await client.post(path, json=body)
    assert r.status_code == 404
    assert ApiError.model_validate(r.json()).code == "not_found"
    assert kernel.state.seq == 0


async def test_there_is_no_pause_endpoint(client: httpx.AsyncClient, kernel: Kernel) -> None:
    await make_mission(client)
    await client.post("/missions/M-0001:activate")
    before = kernel.state.seq
    r = await client.post("/missions/M-0001:pause", json={"reason": "lunch"})
    assert r.status_code in (404, 405)
    assert kernel.state.seq == before
    assert kernel.state.missions["M-0001"].status is MissionStatus.ACTIVE


async def test_a_mission_created_active_has_no_draft_step(
    client: httpx.AsyncClient, kernel: Kernel
) -> None:
    body = dump(mission_spec("M-0001"))
    r = await client.post("/missions", json=body, params={"activate": "true"})
    assert r.status_code == 201, r.text
    assert kernel.state.missions["M-0001"].status is MissionStatus.ACTIVE
    assert kernel.state.active_missions == ("M-0001",)
    assert [e.type.value for e in kernel.events()] == ["mission.created"]  # one event


async def test_branch_conflict_is_409(client: httpx.AsyncClient) -> None:
    await make_mission(client)
    r = await client.post("/missions/M-0001/branches", json={"id": "B-01", "title": "again"})
    assert r.status_code == 409


# ---------------------------------------------------------------------------- tasks


async def test_task_submit_get_and_cancel(client: httpx.AsyncClient) -> None:
    await make_mission(client)
    await client.post("/missions/M-0001:activate")
    r = await client.post("/tasks", json=dump(task_spec("T-0001")))
    assert r.status_code == 201, r.text
    assert r.json()["type"] == "task.submitted"

    detail = TaskDetail.model_validate((await client.get("/tasks/T-0001")).json())
    assert detail.summary.status == "submitted"
    assert detail.spec.id == "T-0001"

    r = await client.post("/tasks/T-0001:cancel", json={"reason": "changed my mind"})
    assert r.status_code == 200
    detail = TaskDetail.model_validate((await client.get("/tasks/T-0001")).json())
    assert detail.summary.status == "cancelled"

    r = await client.post("/tasks/T-0001:cancel", json={"reason": "again"})
    assert r.status_code == 409


async def test_submit_to_missing_mission_is_409(client: httpx.AsyncClient, kernel: Kernel) -> None:
    r = await client.post("/tasks", json=dump(task_spec("T-0001")))
    assert r.status_code == 409
    assert len(await rejections(kernel)) == 1


async def test_get_unknown_task_is_404(client: httpx.AsyncClient) -> None:
    r = await client.get("/tasks/T-0009")
    assert r.status_code == 404


# ---------------------------------------------------------------------------- status, events


async def test_status_names_the_project_folder(client: httpx.AsyncClient, tmp_path: Path) -> None:
    # The console shows it so that windows of different projects can be told apart (T-073).
    view = StatusView.model_validate((await client.get("/status")).json())
    assert view.project == tmp_path.name


async def test_status_with_mission_parameter(client: httpx.AsyncClient) -> None:
    await make_mission(client)
    await make_mission(client, "M-0002")
    await client.post("/missions/M-0002:activate")
    await client.post("/tasks", json=dump(task_spec("T-0001", mission="M-0002")))
    default = StatusView.model_validate((await client.get("/status")).json())
    assert default.active_missions == ("M-0002",)
    assert [t.id for t in default.tasks] == ["T-0001"]
    other = StatusView.model_validate(
        (await client.get("/status", params={"mission": "M-0001"})).json()
    )
    assert other.tasks == ()
    assert len(other.missions) == 2
    missing = await client.get("/status", params={"mission": "M-0009"})
    assert missing.status_code == 404


async def test_events_paging(client: httpx.AsyncClient) -> None:
    await make_mission(client)
    await client.post("/missions/M-0001:activate")
    events = [Event.model_validate(e) for e in (await client.get("/events")).json()]
    assert [e.seq for e in events] == [1, 2, 3]
    page = (await client.get("/events", params={"after": 1, "limit": 1})).json()
    assert [e["seq"] for e in page] == [2]
    assert (await client.get("/events", params={"after": 3})).json() == []
    health = (await client.get("/health")).json()
    assert health == {"ok": True, "seq": 3}


@pytest.mark.parametrize("params", [{"limit": 0}, {"limit": 1001}, {"after": -1}, {"after": "x"}])
async def test_events_bad_parameters_are_422(
    client: httpx.AsyncClient, params: dict[str, Any]
) -> None:
    r = await client.get("/events", params=params)
    assert r.status_code == 422
    assert ApiError.model_validate(r.json()).code == "invalid_request"


# ---------------------------------------------------------------------------- internal errors


async def test_unexpected_error_is_500_api_error(
    client: httpx.AsyncClient, kernel: Kernel, monkeypatch: pytest.MonkeyPatch
) -> None:
    def explode(after: int = 0, limit: int | None = None) -> None:
        raise RuntimeError("disk on fire")

    monkeypatch.setattr(kernel, "events", explode)
    r = await client.get("/events")
    assert r.status_code == 500
    error = ApiError.model_validate(r.json())
    assert error.code == "internal"
    assert "disk on fire" not in r.text
