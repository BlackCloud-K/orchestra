"""T-093: the personal request routes in process (fake drivers, ASGI transport)."""

import asyncio
import contextlib
from collections.abc import AsyncGenerator
from dataclasses import dataclass
from datetime import UTC, datetime
from pathlib import Path

import httpx
import pytest

from orchestra.drivers.agy import AgyDriver
from orchestra.drivers.base import Driver
from orchestra.drivers.claude import ClaudeDriver
from orchestra.drivers.codex import CodexDriver
from orchestra.drivers.fake import FakeDriver, Hang, Reply
from orchestra.kernel.api import PERSONAL_ROUTES, create_app
from orchestra.kernel.clock import ManualClock
from orchestra.kernel.config import load_configs
from orchestra.kernel.core import Kernel
from orchestra.kernel.effects.personal import build_delegate_drivers
from orchestra.kernel.effects.personal_asks import AskService
from orchestra.kernel.personal_asks_api import ASK_ROUTES, ask_source
from orchestra.schemas.common import Vendor
from orchestra.schemas.config import ConcurrencyConfig
from orchestra.schemas.personal import AskGetResponse, AskResponse, AskSource, AskStatus

from support import poll_until, write_default_configs

TOKEN = "q" * 32
BASE = "http://127.0.0.1:8766"
AUTH = {"Authorization": f"Bearer {TOKEN}", "X-Orchestra-Entry": "cli"}
NOW = datetime(2026, 12, 1, 9, 0, tzinfo=UTC)


@dataclass
class Served:
    client: httpx.AsyncClient
    kernel: Kernel
    drivers: dict[Vendor, Driver]
    work: Path


@contextlib.asynccontextmanager
async def served(tmp_path: Path, *, with_asks: bool = True) -> AsyncGenerator[Served]:
    write_default_configs(tmp_path / "cfg")
    configs = load_configs(tmp_path / "cfg")
    clock = ManualClock(NOW)
    drivers: dict[Vendor, Driver] = {
        Vendor.CODEX: FakeDriver((Reply("codex answer"),), vendor=Vendor.CODEX),
        Vendor.CLAUDE: FakeDriver((Hang(),), vendor=Vendor.CLAUDE),
    }
    work = tmp_path / "work"
    work.mkdir()
    async with Kernel.open(tmp_path / "state", clock=clock) as kernel:
        asks = AskService(
            kernel,
            drivers,
            state_dir=tmp_path / "state",
            clock=clock,
            concurrency=ConcurrencyConfig(codex=1, claude=1, agy=1, total=3),
            env={"ORCHESTRA_DELEGATED": "1"},
            default_cwd=work,
            cancel_grace=2.0,
        )
        kernel.subscribe(asks.on_event)
        runner = asyncio.create_task(asks.run())
        app = create_app(
            kernel, TOKEN, 8766, configs=configs, personal=True, asks=asks if with_asks else None
        )
        transport = httpx.ASGITransport(app=app, raise_app_exceptions=False)
        try:
            async with httpx.AsyncClient(transport=transport, base_url=BASE, headers=AUTH) as c:
                yield Served(c, kernel, drivers, work)
        finally:
            runner.cancel()
            with contextlib.suppress(asyncio.CancelledError):
                await runner


def test_the_ask_routes_are_personal_routes() -> None:
    assert ASK_ROUTES <= PERSONAL_ROUTES


def test_the_source_is_scoped_only_for_mcp() -> None:
    assert ask_source(None, "codex", "s") == AskSource(entry="cli")
    assert ask_source("mcp", "codex", " s ") == AskSource(
        entry="mcp", vendor=Vendor.CODEX, session="s"
    )
    assert ask_source("mcp", "nope", "") == AskSource(entry="mcp")


async def test_any_all_and_pending(tmp_path: Path) -> None:
    body = {"targets": ["codex", "claude"], "prompt": "compare", "wait_seconds": 0}
    async with served(tmp_path) as s:
        submitted = AskResponse.model_validate_json(
            (await s.client.post("/api/v1/asks", json=body)).content
        )
        assert submitted.wait_seconds == 0
        assert submitted.hint is not None
        assert "orchestra ask get" in submitted.hint
        ids = [i.id for i in submitted.items]
        get = {"ids": ids, "until": "any", "wait_seconds": 5}
        any_done = AskGetResponse.model_validate_json(
            (await s.client.post("/api/v1/asks:get", json=get)).content
        )
        assert any_done.done
        assert any_done.pending == (ids[1],)
        assert any_done.items[0].answer == "codex answer"
        all_get = {**get, "until": "all", "wait_seconds": 0.2}
        not_all = AskGetResponse.model_validate_json(
            (await s.client.post("/api/v1/asks:get", json=all_get)).content
        )
        assert not not_all.done
        cancel = await s.client.post(f"/api/v1/asks/{ids[1]}:cancel")
        assert cancel.status_code == 200
        await poll_until(
            lambda: s.kernel.state.asks[ids[1]].status is AskStatus.CANCELLED, limit=10
        )
        listed = (await s.client.get("/api/v1/asks")).json()["items"]
        assert [i["id"] for i in listed] == list(reversed(ids))


async def test_refusals_carry_a_reason_and_hint(tmp_path: Path) -> None:
    async with served(tmp_path) as s:
        first = {"target": "codex", "prompt": "a", "request_key": "k", "wait_seconds": 0}
        assert (await s.client.post("/api/v1/asks", json=first)).status_code == 200
        conflict = await s.client.post("/api/v1/asks", json={**first, "prompt": "b"})
        assert conflict.status_code == 409
        assert conflict.json()["code"] == "request_key_conflict"
        bad_cwd = await s.client.post(
            "/api/v1/asks", json={**first, "request_key": "k2", "cwd": "relative/dir"}
        )
        assert bad_cwd.status_code == 422
        assert bad_cwd.json()["hint"]
        unknown = await s.client.post("/api/v1/asks:get", json={"id": "Q-999"})
        assert unknown.status_code == 404
        assert unknown.json()["hint"]


@pytest.mark.parametrize(
    ("method", "path"),
    [("POST", "/api/v1/asks"), ("GET", "/api/v1/asks"), ("POST", "/api/v1/asks:get")],
)
async def test_without_a_queue_the_routes_say_so(tmp_path: Path, method: str, path: str) -> None:
    async with served(tmp_path, with_asks=False) as s:
        info = (await s.client.get("/api/v1/service")).json()
        assert "ask" not in info["capabilities"]
        resp = await s.client.request(method, path, json={})
        assert resp.status_code == 404
        assert resp.json()["code"] == "not_in_personal_kernel"


def test_the_delegate_drivers_start_nothing_when_built(tmp_path: Path) -> None:
    drivers = build_delegate_drivers(
        tmp_path, ManualClock(NOW), {Vendor.CODEX: None, Vendor.CLAUDE: None, Vendor.AGY: None}
    )
    assert isinstance(drivers[Vendor.CODEX], CodexDriver)
    assert isinstance(drivers[Vendor.CLAUDE], ClaudeDriver)
    assert isinstance(drivers[Vendor.AGY], AgyDriver)
    assert list(tmp_path.iterdir()) == []


def test_the_claude_delegate_runs_each_session_in_its_own_job(tmp_path: Path) -> None:
    drivers = build_delegate_drivers(
        tmp_path, ManualClock(NOW), {Vendor.CODEX: None, Vendor.CLAUDE: None, Vendor.AGY: None}
    )
    claude = drivers[Vendor.CLAUDE]
    assert isinstance(claude, ClaudeDriver)
    assert claude._session_jobs  # pyright: ignore[reportPrivateUsage] - the switch has no getter


async def test_anonymous_mcp_submit_returns_receipt_and_keeps_isolation(tmp_path: Path) -> None:
    anon_headers = {
        "Authorization": f"Bearer {TOKEN}",
        "X-Orchestra-Entry": "mcp",
        "X-Orchestra-Vendor": "codex",
    }
    async with served(tmp_path) as s:
        first_body = {
            "target": "codex",
            "prompt": "first",
            "request_key": "shared-key",
            "wait_seconds": 0,
            "host_cwd": str(tmp_path),
        }
        r1 = await s.client.post("/api/v1/asks", json=first_body, headers=anon_headers)
        assert r1.status_code == 200
        resp1 = AskResponse.model_validate_json(r1.content)
        assert len(resp1.items) == 1
        q1 = resp1.items[0].id
        assert resp1.hint is not None
        assert f"orchestra ask get {q1}" in resp1.hint
        assert "Console" in resp1.hint

        # Subsequent read, list, detail, and cancel remain 404 / empty for anonymous MCP.
        assert (
            await s.client.post("/api/v1/asks:get", json={"id": q1}, headers=anon_headers)
        ).status_code == 404
        assert (await s.client.get(f"/api/v1/asks/{q1}", headers=anon_headers)).status_code == 404
        assert (
            await s.client.post(f"/api/v1/asks/{q1}:cancel", headers=anon_headers)
        ).status_code == 404
        assert (await s.client.get("/api/v1/asks", headers=anon_headers)).json()["items"] == []

        # A second anonymous caller with the same request_key (same or different prompt)
        # must not receive Q-001 or fail with 409.
        r2 = await s.client.post("/api/v1/asks", json=first_body, headers=anon_headers)
        assert r2.status_code == 200
        q2 = AskResponse.model_validate_json(r2.content).items[0].id
        assert q2 != q1

        r3 = await s.client.post(
            "/api/v1/asks", json={**first_body, "prompt": "different"}, headers=anon_headers
        )
        assert r3.status_code == 200
        q3 = AskResponse.model_validate_json(r3.content).items[0].id
        assert q3 not in {q1, q2}

        # Authenticated CLI still sees all requests.
        cli_list = (await s.client.get("/api/v1/asks")).json()["items"]
        assert {i["id"] for i in cli_list} == {q1, q2, q3}
