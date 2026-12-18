"""T-095: what the personal console reads and changes, through the personal service's HTTP API.

Fake drivers and a fake autostart store only; the private text of a request is checked with
sentinels: the detail route shows it to an authenticated caller, the log, the event routes and
the stream never carry it.
"""

import asyncio
import contextlib
from collections.abc import AsyncGenerator
from dataclasses import dataclass, field
from datetime import UTC, datetime, timedelta
from pathlib import Path

import httpx
import pytest
from fastapi import FastAPI
from typer.testing import CliRunner

from ask_support import seed_running
from orchestra.cli.main import app as cli_app
from orchestra.cli.models import ModelsDeps
from orchestra.client import PersonalConnection, PersonalServiceNotRunningError
from orchestra.drivers.base import Driver
from orchestra.drivers.fake import FakeDriver, Hang, Reply
from orchestra.kernel.api import PERSONAL_ROUTES, create_app
from orchestra.kernel.clock import ManualClock
from orchestra.kernel.config import load_ask_defaults, load_configs, save_ask_defaults
from orchestra.kernel.core import Kernel
from orchestra.kernel.effects.personal_asks import AskService
from orchestra.kernel.model_directory import ModelDirectory
from orchestra.kernel.personal_asks_api import ASK_ROUTES
from orchestra.kernel.stream import EventBroadcaster
from orchestra.schemas.common import Vendor
from orchestra.schemas.config import ConcurrencyConfig
from orchestra.schemas.events import UserActor
from orchestra.schemas.payloads import AskCancelRequested, typed_draft
from orchestra.schemas.personal import (
    AskDefaults,
    AskDetail,
    AskListResponse,
    AskSource,
    AskStatus,
    DefaultModelChoice,
    ModelDirectoryView,
)

from support import poll_until, write_default_configs

TOKEN = "c" * 32
PORT = 8767
BASE = f"http://127.0.0.1:{PORT}"
AUTH = {"Authorization": f"Bearer {TOKEN}", "X-Orchestra-Entry": "console"}
NOW = datetime(2026, 12, 13, 9, 0, tzinfo=UTC)
PROMPT_SENTINEL = "PROMPT-SENTINEL-95-private"
ANSWER_SENTINEL = "ANSWER-SENTINEL-95-private"


class FakeAutostart:
    """An autostart store in memory: the real registry is never read in tests."""

    def __init__(self, value: str | None = None) -> None:
        self.value = value

    @property
    def location(self) -> str:
        return "FAKE\\Run"

    def read(self, name: str) -> str | None:
        del name
        return self.value

    def write(self, name: str, value: str) -> None:
        raise AssertionError("the console only reads autostart")

    def delete(self, name: str) -> None:
        raise AssertionError("the console only reads autostart")


class NoRunner:
    """A model-list runner that fails if called: the console never starts a CLI."""

    async def __call__(self, vendor: Vendor) -> str:
        raise AssertionError(f"reading the directory must not run {vendor.value}")


@dataclass
class Served:
    client: httpx.AsyncClient
    app: FastAPI
    kernel: Kernel
    clock: ManualClock
    work: Path
    state: Path
    cfg: Path
    autostart: FakeAutostart = field(default_factory=FakeAutostart)


@contextlib.asynccontextmanager
async def served(
    tmp_path: Path, drivers: dict[Vendor, Driver] | None = None
) -> AsyncGenerator[Served]:
    cfg = tmp_path / "cfg"
    write_default_configs(cfg)
    configs = load_configs(cfg)
    clock = ManualClock(NOW)
    used: dict[Vendor, Driver] = drivers or {
        Vendor.CODEX: FakeDriver((Reply(ANSWER_SENTINEL),), vendor=Vendor.CODEX),
        Vendor.CLAUDE: FakeDriver((Hang(),), vendor=Vendor.CLAUDE),
    }
    work = tmp_path / "work dir"
    work.mkdir()
    state = tmp_path / "state"
    autostart = FakeAutostart()
    async with Kernel.open(state, clock=clock) as kernel:
        asks = AskService(
            kernel,
            used,
            state_dir=state,
            clock=clock,
            concurrency=ConcurrencyConfig(codex=1, claude=1, agy=1, total=3),
            env={"ORCHESTRA_DELEGATED": "1"},
            default_cwd=work,
            cancel_grace=2.0,
        )
        kernel.subscribe(asks.on_event)
        await asks.recover()
        runner = asyncio.create_task(asks.run())
        app = create_app(
            kernel,
            TOKEN,
            PORT,
            configs=configs,
            models=ModelDirectory(configs.global_config, runner=NoRunner()),
            personal=True,
            asks=asks,
            autostart=autostart,
            request_stop=lambda: None,
        )
        transport = httpx.ASGITransport(app=app, raise_app_exceptions=False)
        try:
            async with httpx.AsyncClient(transport=transport, base_url=BASE, headers=AUTH) as c:
                yield Served(c, app, kernel, clock, work, state, cfg, autostart)
        finally:
            runner.cancel()
            with contextlib.suppress(asyncio.CancelledError):
                await runner


async def submit(s: Served, target: str = "codex", prompt: str = PROMPT_SENTINEL) -> str:
    resp = await s.client.post(
        "/api/v1/asks",
        json={"target": target, "prompt": prompt, "cwd": str(s.work), "wait_seconds": 0},
    )
    assert resp.status_code == 200, resp.text
    return resp.json()["items"][0]["id"]


async def detail(s: Served, ask_id: str) -> AskDetail:
    resp = await s.client.get(f"/api/v1/asks/{ask_id}")
    assert resp.status_code == 200, resp.text
    return AskDetail.model_validate_json(resp.content)


async def finished(s: Served, ask_id: str) -> None:
    await poll_until(
        lambda: s.kernel.state.asks[ask_id].status not in (AskStatus.QUEUED, AskStatus.RUNNING),
        limit=10,
    )


# ---------------------------------------------------------------------------- routes


def test_the_console_routes_are_personal_routes() -> None:
    assert ("GET", "/asks/{ask_id}") in ASK_ROUTES <= PERSONAL_ROUTES
    for route in (
        ("GET", "/service/status"),
        ("PUT", "/models/defaults/{vendor}"),
        ("DELETE", "/models/defaults/{vendor}"),
    ):
        assert route in PERSONAL_ROUTES


async def test_the_list_is_newest_first_with_its_columns(tmp_path: Path) -> None:
    async with served(tmp_path) as s:
        first = await submit(s, "codex")
        await finished(s, first)
        second = await submit(s, "claude", prompt="another")
        listed = AskListResponse.model_validate_json((await s.client.get("/api/v1/asks")).content)
        assert [i.id for i in listed.items] == [second, first]
        done = listed.items[1]
        assert done.status is AskStatus.SUCCEEDED
        assert done.entry == "console"
        assert done.answer_chars == len(ANSWER_SENTINEL)
        assert done.denied_count == 0
        assert done.accepted_at == NOW
        assert PROMPT_SENTINEL not in (await s.client.get("/api/v1/asks")).text


async def test_the_detail_shows_the_request_in_full(tmp_path: Path) -> None:
    async with served(tmp_path) as s:
        ask_id = await submit(s)
        await finished(s, ask_id)
        shown = await detail(s, ask_id)
        assert shown.prompt == PROMPT_SENTINEL
        assert shown.cwd is not None
        assert Path(shown.cwd) == s.work
        assert shown.item.answer == ANSWER_SENTINEL
        assert shown.item.status is AskStatus.SUCCEEDED
        assert shown.summary.id == ask_id
        assert shown.summary.answer_chars == len(ANSWER_SENTINEL)
        assert not shown.cancel_requested
        # The three models are reported apart (COOP-23); unknown stays None, never a guess.
        assert shown.item.model.requested is None


async def test_the_detail_of_an_unknown_or_malformed_id_is_404(tmp_path: Path) -> None:
    async with served(tmp_path) as s:
        for ask_id in ("Q-999", "nope"):
            resp = await s.client.get(f"/api/v1/asks/{ask_id}")
            assert resp.status_code == 404
            assert resp.json()["hint"]


async def test_an_mcp_session_sees_only_its_own_detail(tmp_path: Path) -> None:
    async with served(tmp_path) as s:
        ask_id = await submit(s)
        other = {"X-Orchestra-Entry": "mcp", "X-Orchestra-Vendor": "codex"}
        for headers in (other, {**other, "X-Orchestra-Session": "someone-else"}):
            resp = await s.client.get(f"/api/v1/asks/{ask_id}", headers=headers)
            assert resp.status_code == 404
            assert PROMPT_SENTINEL not in resp.text


@pytest.mark.parametrize(
    ("method", "path"),
    [
        ("GET", "/api/v1/asks"),
        ("GET", "/api/v1/asks/Q-001"),
        ("POST", "/api/v1/asks/Q-001:cancel"),
        ("GET", "/api/v1/service/status"),
        ("GET", "/api/v1/models"),
        ("PUT", "/api/v1/models/defaults/claude"),
        ("DELETE", "/api/v1/models/defaults/claude"),
        ("POST", "/api/v1/service:stop"),
    ],
)
async def test_without_the_token_even_a_known_id_is_refused(
    tmp_path: Path, method: str, path: str
) -> None:
    async with served(tmp_path) as s:
        await submit(s)
        for auth in ({"Authorization": ""}, {"Authorization": "Bearer wrong"}):
            resp = await s.client.request(method, path, headers=auth, json={"model": "sonnet"})
            assert resp.status_code == 401
            assert PROMPT_SENTINEL not in resp.text
        assert load_ask_defaults(s.state).default_models == {}


async def test_no_private_text_in_the_log_events_or_stream(tmp_path: Path) -> None:
    async with served(tmp_path) as s:
        ask_id = await submit(s)
        await finished(s, ask_id)
        assert (await detail(s, ask_id)).item.answer == ANSWER_SENTINEL
        events = await s.client.get("/api/v1/events", params={"after": 0, "limit": 1000})
        assert events.status_code == 200
        broadcaster = s.app.state.broadcaster
        assert isinstance(broadcaster, EventBroadcaster)
        frames = broadcaster.frames(s.kernel, 0)
        streamed: list[str] = []
        for _ in range(s.kernel.state.seq):
            streamed.append((await anext(frames)).decode("utf-8"))
        await frames.aclose()
        log = s.kernel.paths.events.read_text(encoding="utf-8")
        work = str(s.work)
        for text in (events.text, "".join(streamed), log):
            assert ask_id in text
            assert PROMPT_SENTINEL not in text
            assert ANSWER_SENTINEL not in text
            assert work not in text.replace("\\\\", "\\")


async def test_cancel_is_requested_then_confirmed(tmp_path: Path) -> None:
    async with served(tmp_path) as s:
        ask_id = await submit(s, "claude")
        await poll_until(lambda: s.kernel.state.asks[ask_id].status is AskStatus.RUNNING)
        resp = await s.client.post(f"/api/v1/asks/{ask_id}:cancel")
        assert resp.status_code == 200
        body = resp.json()
        assert body["note"] is None or "kept" in body["note"] or body["cancelled"]
        await poll_until(
            lambda: s.kernel.state.asks[ask_id].status is AskStatus.CANCELLED, limit=10
        )
        shown = await detail(s, ask_id)
        assert shown.item.status is AskStatus.CANCELLED
        assert not shown.cancel_requested
        assert shown.item.reason is not None
        assert "no file was deleted" in shown.item.reason


async def test_a_stop_not_yet_confirmed_shows_as_requested(tmp_path: Path) -> None:
    # The stop of a running request is recorded first and confirmed once the target stopped;
    # until then the detail says it was requested (the console shows "已请求停止").
    async with served(tmp_path) as s:
        ask_id = await submit(s, "claude")
        await poll_until(lambda: s.kernel.state.asks[ask_id].status is AskStatus.RUNNING)
        stop = AskCancelRequested(id=ask_id, source=AskSource(entry="console"))
        await s.kernel.emit(typed_draft(stop, actor=UserActor(entry="console")))
        shown = await detail(s, ask_id)
        assert shown.cancel_requested
        assert shown.item.status is AskStatus.RUNNING


async def test_requests_running_at_a_restart_show_interrupted(tmp_path: Path) -> None:
    async with Kernel.open(tmp_path / "state", clock=ManualClock(NOW)) as kernel:
        ask_id = await seed_running(kernel, Vendor.CODEX)  # the service stopped while it ran
    async with served(tmp_path) as again:
        listed = AskListResponse.model_validate_json(
            (await again.client.get("/api/v1/asks")).content
        )
        assert [(i.id, i.status) for i in listed.items] == [(ask_id, AskStatus.INTERRUPTED)]
        shown = await detail(again, ask_id)
        assert shown.item.hint


# ---------------------------------------------------------------------------- service


async def test_service_status_shows_version_uptime_and_autostart(tmp_path: Path) -> None:
    async with served(tmp_path) as s:
        s.clock.advance(timedelta(minutes=5))
        body = (await s.client.get("/api/v1/service/status")).json()
        assert body["version"]
        assert body["uptime_seconds"] == 300
        assert body["autostart"] is False
        assert body["autostart_location"].startswith("FAKE\\Run\\")
        assert body["running"] == []
        s.autostart.value = "pythonw.exe -c ..."
        assert (await s.client.get("/api/v1/service/status")).json()["autostart"] is True
        ask_id = await submit(s, "claude")
        await poll_until(lambda: s.kernel.state.asks[ask_id].status is AskStatus.RUNNING)
        running = (await s.client.get("/api/v1/service/status")).json()["running"]
        assert [r["id"] for r in running] == [ask_id]
        refused = (await s.client.post("/api/v1/service:stop", json={})).json()
        assert refused["stopping"] is False
        assert [r["id"] for r in refused["running"]] == [ask_id]


# ---------------------------------------------------------------------------- defaults


async def directory_of(s: Served, vendor: str) -> ModelDirectoryView:
    resp = await s.client.get("/api/v1/models", params={"vendor": vendor})
    assert resp.status_code == 200, resp.text
    return ModelDirectoryView.model_validate_json(resp.content)


def not_running(_state: Path) -> PersonalConnection:
    raise PersonalServiceNotRunningError("not running")


def cli(s: Served, *args: str) -> tuple[int, str]:
    deps = ModelsDeps(connect=not_running, now=lambda: NOW)
    result = CliRunner().invoke(
        cli_app,
        ["models", *args, "--config-dir", str(s.cfg), "--state-dir", str(s.state)],
        obj=deps,
    )
    return result.exit_code, result.output


async def test_a_default_set_in_the_console_is_what_the_cli_reads(tmp_path: Path) -> None:
    async with served(tmp_path) as s:
        resp = await s.client.put("/api/v1/models/defaults/claude", json={"model": "sonnet"})
        assert resp.status_code == 200, resp.text
        view = ModelDirectoryView.model_validate_json(resp.content)
        assert view.vendors[0].default_model == "sonnet"
        saved = load_ask_defaults(s.state).default_models
        assert set(saved) == {Vendor.CLAUDE}
        assert saved[Vendor.CLAUDE].set_at == NOW
        code, out = cli(s, "--vendor", "claude", "--json")
        assert code == 0, out
        assert ModelDirectoryView.model_validate_json(out).vendors[0].default_model == "sonnet"


async def test_a_default_set_by_the_cli_is_what_the_console_reads(tmp_path: Path) -> None:
    async with served(tmp_path) as s:
        code, out = cli(s, "set-default", "codex", (await first_model(s, "codex")))
        assert code == 0, out
        codex = (await directory_of(s, "codex")).vendors[0]
        assert codex.default_model is not None
        assert [m.key for m in codex.models if m.is_default] == [codex.default_model]
        resp = await s.client.delete("/api/v1/models/defaults/codex")
        assert resp.status_code == 200
        assert ModelDirectoryView.model_validate_json(resp.content).vendors[0].default_model is None
        code, out = cli(s, "--vendor", "codex", "--json")
        assert ModelDirectoryView.model_validate_json(out).vendors[0].default_model is None


async def first_model(s: Served, vendor: str) -> str:
    models = (await directory_of(s, vendor)).vendors[0].models
    return next(m.key for m in models if not m.cautious)


async def test_setting_one_vendor_keeps_the_others(tmp_path: Path) -> None:
    async with served(tmp_path) as s:
        save_ask_defaults(
            s.state,
            AskDefaults(
                default_models={Vendor.CODEX: DefaultModelChoice(model="kept", set_at=NOW)},
                notes={Vendor.CLAUDE: {"sonnet": "note"}},
            ),
        )
        assert (
            await s.client.put(
                "/api/v1/models/defaults/gemini", json={"model": await first_model(s, "agy")}
            )
        ).status_code == 200
        assert (await s.client.delete("/api/v1/models/defaults/claude")).status_code == 200
        saved = load_ask_defaults(s.state)
        assert saved.default_models[Vendor.CODEX].model == "kept"
        assert Vendor.AGY in saved.default_models
        assert saved.notes == {Vendor.CLAUDE: {"sonnet": "note"}}


async def test_a_cautious_default_needs_confirmation(tmp_path: Path) -> None:
    async with served(tmp_path) as s:
        refused = await s.client.put("/api/v1/models/defaults/claude", json={"model": "fable"})
        assert refused.status_code == 422
        assert "cautious" in refused.json()["reason"]
        assert refused.json()["hint"]
        assert load_ask_defaults(s.state).default_models == {}
        ok = await s.client.put(
            "/api/v1/models/defaults/claude", json={"model": "fable", "confirm_cautious": True}
        )
        assert ok.status_code == 200
        choice = load_ask_defaults(s.state).default_models[Vendor.CLAUDE]
        assert choice.cautious_confirmed
        claude = ModelDirectoryView.model_validate_json(ok.content).vendors[0]
        assert claude.default_problem is None


async def test_an_unknown_model_or_vendor_is_refused(tmp_path: Path) -> None:
    async with served(tmp_path) as s:
        unknown = await s.client.put("/api/v1/models/defaults/claude", json={"model": "nope"})
        assert unknown.status_code == 422
        assert "sonnet" in unknown.json()["hint"]
        vendor = await s.client.put("/api/v1/models/defaults/llama", json={"model": "x"})
        assert vendor.status_code == 422
        assert (await s.client.delete("/api/v1/models/defaults/llama")).status_code == 422
        assert load_ask_defaults(s.state).default_models == {}


async def test_a_broken_defaults_file_is_explained_not_overwritten(tmp_path: Path) -> None:
    async with served(tmp_path) as s:
        broken = s.state / "ask-defaults.json"
        broken.write_text("{not json", encoding="utf-8")
        resp = await s.client.delete("/api/v1/models/defaults/claude")
        assert resp.status_code == 422
        assert resp.json()["hint"]
        assert broken.read_text(encoding="utf-8") == "{not json"


# ---------------------------------------------------------------------------- the page


async def test_the_personal_service_serves_the_personal_page(tmp_path: Path) -> None:
    async with served(tmp_path) as s:
        for path in ("/", "/index.html"):
            page = await s.client.get(path, headers={"Authorization": ""})
            assert page.status_code == 200
            assert "js/personal.js" in page.text
            assert "js/app.js" not in page.text
            assert page.headers["cache-control"] == "no-cache"
        for asset in ("js/personal.js", "js/personal_model.js", "personal.css", "console.css"):
            resp = await s.client.get(f"/{asset}", headers={"Authorization": ""})
            assert resp.status_code == 200, asset
            assert TOKEN not in resp.text


async def test_the_project_console_is_unchanged(tmp_path: Path) -> None:
    async with Kernel.open(tmp_path / "repo", clock=ManualClock(NOW)) as kernel:
        app = create_app(kernel, TOKEN, PORT)
        transport = httpx.ASGITransport(app=app, raise_app_exceptions=False)
        async with httpx.AsyncClient(transport=transport, base_url=BASE) as c:
            page = await c.get("/")
            assert page.status_code == 200
            assert "js/app.js" in page.text
            assert "js/personal.js" not in page.text
            asks = await c.get("/api/v1/asks", headers={"Authorization": f"Bearer {TOKEN}"})
            assert asks.status_code == 404


async def test_a_default_effort_is_set_shown_and_cleared(tmp_path: Path) -> None:
    async with served(tmp_path) as s:
        put = "/api/v1/models/defaults/claude"
        resp = await s.client.put(put, json={"model": "sonnet", "effort": "low"})
        assert resp.status_code == 200, resp.text
        view = ModelDirectoryView.model_validate_json(resp.content)
        assert view.vendors[0].default_effort == "low"
        assert load_ask_defaults(s.state).default_models[Vendor.CLAUDE].effort == "low"
        resp = await s.client.put(put, json={"model": "sonnet", "effort": "ultra"})
        assert resp.status_code == 422, resp.text
        assert "low" in resp.text  # the reason names what the model lists
        assert load_ask_defaults(s.state).default_models[Vendor.CLAUDE].effort == "low"
        resp = await s.client.put(put, json={"model": "sonnet"})  # no effort: the CLI's own
        view = ModelDirectoryView.model_validate_json(resp.content)
        assert view.vendors[0].default_effort is None
        assert load_ask_defaults(s.state).default_models[Vendor.CLAUDE].effort is None
