"""W11 (T-141): Personal Console V2 end-to-end scenario tests (plan 0.5 M-A, ACC-24).

Uses the real personal FastAPI application (``create_app(..., personal=True)``) and
``personal_effects`` with ``FakeDriver`` and ``ManualClock`` under ``tmp_path``.
"""

from __future__ import annotations

import asyncio
import contextlib
import json
from collections.abc import AsyncGenerator, Callable
from dataclasses import dataclass
from datetime import UTC, datetime
from pathlib import Path
from urllib.parse import urlsplit

import httpx
import pytest
from fastapi import FastAPI
from starlette.types import Message, Scope

from orchestra.drivers.base import DriverEvent, Session, SessionSpec, Turn, TurnInput
from orchestra.drivers.fake import (
    FakeDriver,
    Hang,
    NeedsApproval,
    Reply,
)
from orchestra.drivers.member import MemberApproval, confirms_turn
from orchestra.kernel.api import create_app
from orchestra.kernel.clock import ManualClock
from orchestra.kernel.config import load_configs
from orchestra.kernel.console.api import DISABLED_REASON
from orchestra.kernel.console.ports import MemberDriverFactory, MemberLaunch, MemberSession
from orchestra.kernel.core import Kernel
from orchestra.kernel.effects import runtime as project_runtime
from orchestra.kernel.effects.personal import MemberDrivers, PersonalServices, personal_effects
from orchestra.kernel.model_directory import ModelDirectory
from orchestra.schemas.common import Vendor
from orchestra.schemas.console import (
    ApprovalKind,
    ApprovalOption,
    ApprovalPrompt,
    ApprovalView,
    AskParent,
    ConversationSummary,
    ConversationView,
    DelegationStatus,
    MemberStatus,
    MemberView,
    PostResult,
    ResolveResult,
    SteerResult,
    StreamFrame,
    TurnEndReason,
    TurnOutcome,
    TurnPhase,
)
from orchestra.schemas.personal import AskGetResponse, AskResponse, AskStatus

from support import dump_yaml, poll_until, write_default_configs

TOKEN = "e2e-personal-console-token-123456"  # noqa: S105 - test fixture token
BASE = "http://127.0.0.1:8791/api/v1"
CONSOLE_HEADERS = {"Authorization": f"Bearer {TOKEN}", "X-Orchestra-Entry": "console"}
NOW = datetime(2026, 12, 15, 10, 0, tzinfo=UTC)


class NoCliRunner:
    """Fails if the console ever tries to invoke a vendor CLI to list models."""

    async def __call__(self, vendor: Vendor) -> str:
        raise AssertionError(f"console must not invoke vendor CLI {vendor.value}")


@dataclass
class PersonalAppHarness:
    client: httpx.AsyncClient
    app: FastAPI
    kernel: Kernel
    services: PersonalServices
    clock: ManualClock
    chats_root: Path

    def mcp_headers(self, vendor: Vendor, session: str) -> dict[str, str]:
        return {
            "Authorization": f"Bearer {TOKEN}",
            "X-Orchestra-Entry": "mcp",
            "X-Orchestra-Vendor": vendor.value,
            "X-Orchestra-Session": session,
        }


def make_member_drivers(
    drivers: dict[Vendor, FakeDriver] | None = None,
    *,
    per_member: dict[str, FakeDriver] | None = None,
) -> MemberDrivers:
    by_member = per_member or {}
    by_vendor = drivers or {}
    for idx, driver in enumerate(by_member.values(), start=1):
        # Independent scripted drivers share the same fake session number space.
        driver._next_session = max(driver._next_session, idx * 100)  # pyright: ignore[reportPrivateUsage]

    def factory_for(vendor: Vendor) -> MemberDriverFactory:
        def create(launch: MemberLaunch) -> MemberSession:
            driver = by_member[launch.member] if launch.member in by_member else by_vendor[vendor]
            driver.attach_approval(launch.member, launch.approval)
            spec = SessionSpec(
                task=launch.member,
                worktree=launch.cwd,
                model=launch.model or "",
                effort=launch.effort,
            )
            return MemberSession(driver=driver, spec=spec)

        return create

    return MemberDrivers({v: factory_for(v) for v in Vendor}, {})


@contextlib.asynccontextmanager
async def serve_personal(
    tmp_path: Path,
    *,
    console_enabled: bool = True,
    max_live_sessions: int = 6,
    stop_confirm_seconds: int = 30,
    approval_minutes: int = 30,
    member_drivers: MemberDrivers | None = None,
    fake_drivers: bool = True,
    now: datetime = NOW,
    ask_total: int = 3,
) -> AsyncGenerator[PersonalAppHarness]:
    cfg_dir = tmp_path / "cfg"
    global_raw, _ = write_default_configs(cfg_dir)
    global_raw["console"] = {
        "enabled": console_enabled,
        "max_live_sessions": max_live_sessions,
        "stop_confirm_seconds": stop_confirm_seconds,
        "approval_minutes": approval_minutes,
        "progress_seconds": 1,
    }
    global_raw["concurrency"] = {"codex": 1, "claude": 1, "agy": 1, "total": ask_total}
    dump_yaml(cfg_dir / "config.yaml", global_raw)
    configs = load_configs(cfg_dir)
    clock = ManualClock(now)
    state_dir = tmp_path / "state"
    chats_root = tmp_path / "chats"
    directory = ModelDirectory(configs.global_config, runner=NoCliRunner())

    async with (
        Kernel.open(state_dir, clock=clock) as kernel,
        personal_effects(
            kernel,
            cfg_dir,
            configs,
            clock=clock,
            fake_drivers=fake_drivers,
            directory=directory,
            member_drivers=member_drivers,
            chats_root=chats_root,
        ) as services,
    ):
        app = create_app(
            kernel,
            TOKEN,
            8791,
            quota_config=configs.global_config.quota,
            default_reserve=configs.global_config.reserve_pct,
            refresh_quota=services.quota.refresh_now,
            asks=services.asks,
            chat_config=configs.global_config.chat,
            configs=configs,
            models=directory,
            personal=True,
            console=services.console,
        )
        transport = httpx.ASGITransport(app=app, raise_app_exceptions=False)
        async with httpx.AsyncClient(
            transport=transport, base_url=BASE, headers=CONSOLE_HEADERS
        ) as client:
            yield PersonalAppHarness(
                client=client,
                app=app,
                kernel=kernel,
                services=services,
                clock=clock,
                chats_root=chats_root,
            )


async def wait_conversation(
    client: httpx.AsyncClient,
    conv_id: str,
    predicate: Callable[[ConversationView], bool],
    *,
    limit: float = 10.0,
) -> ConversationView:
    async with asyncio.timeout(limit):
        while True:
            resp = await client.get(f"/console/conversations/{conv_id}")
            assert resp.status_code == 200, resp.text
            view = ConversationView.model_validate(resp.json())
            if predicate(view):
                return view
            await asyncio.sleep(0.01)


class MemberFakeDriver(FakeDriver):
    """Emit approvals after the Console acknowledged the current turn."""

    started: asyncio.Event

    async def send(self, s: Session, inp: TurnInput) -> Turn:
        self.started = asyncio.Event()
        return await super().send(s, inp)

    async def events(self, s: Session) -> AsyncGenerator[DriverEvent]:
        async for event in super().events(s):
            yield event
            if confirms_turn(self.vendor, event):
                self.started.set()

    def attach_approval(self, task: str, callback: MemberApproval) -> None:
        async def after_start(prompt: ApprovalPrompt) -> str:
            await asyncio.wait_for(self.started.wait(), timeout=5)
            return await callback(prompt)

        super().attach_approval(task, after_start)


@dataclass
class EventStream:
    response: asyncio.Event
    messages: list[Message]

    @property
    def text(self) -> str:
        body = b"".join(m["body"] for m in self.messages if m["type"] == "http.response.body")
        return body.decode()

    @property
    def frames(self) -> list[StreamFrame]:
        return [
            StreamFrame.model_validate_json(line.removeprefix("data: "))
            for block in self.text.split("\n\n")
            if block.startswith("event: frame\n")
            for line in block.splitlines()
            if line.startswith("data: ")
        ]


@contextlib.asynccontextmanager
async def capture_sse(
    app: FastAPI, client: httpx.AsyncClient, path: str
) -> AsyncGenerator[EventStream]:
    """Drive the HTTP ASGI app directly so an open-ended response is not buffered."""
    url = urlsplit(path)
    disconnect = asyncio.Event()
    first_request = True
    stream = EventStream(asyncio.Event(), [])

    async def receive() -> Message:
        nonlocal first_request
        if first_request:
            first_request = False
            return {"type": "http.request", "body": b"", "more_body": False}
        await disconnect.wait()
        return {"type": "http.disconnect"}

    async def send(message: Message) -> None:
        stream.messages.append(message)
        if message["type"] == "http.response.start":
            stream.response.set()

    scope: Scope = {
        "type": "http",
        "asgi": {"version": "3.0", "spec_version": "2.3"},
        "http_version": "1.1",
        "method": "GET",
        "scheme": "http",
        "path": f"/api/v1{url.path}",
        "query_string": url.query.encode(),
        "headers": [(key.lower(), val) for key, val in client.headers.raw]
        + [(b"host", client.base_url.netloc)],
        "server": (client.base_url.host, client.base_url.port),
        "client": ("127.0.0.1", 1),
    }
    task = asyncio.create_task(app(scope, receive, send))
    try:
        await asyncio.wait_for(stream.response.wait(), timeout=5)
        assert stream.messages[0]["status"] == 200, stream.text
        assert dict(stream.messages[0]["headers"])[b"content-type"].startswith(b"text/event-stream")
        yield stream
    finally:
        disconnect.set()
        await asyncio.wait_for(task, timeout=5)


# The loop exercises the same conversation and native session across phases.
async def test_plan_05_minimal_closed_loop_and_acc24(  # noqa: PLR0915
    tmp_path: Path,
) -> None:
    """Plan 0.5 M-A minimal closed-loop & ACC-24 through the real personal HTTP app."""
    prompt_allow = ApprovalPrompt(
        kind=ApprovalKind.COMMAND,
        title="Run check",
        detail="echo ok",
        options=(
            ApprovalOption(id="allow", label="Allow", allow=True),
            ApprovalOption(id="deny", label="Deny", allow=False),
        ),
    )
    prompt_deny = ApprovalPrompt(
        kind=ApprovalKind.FILE,
        title="Write file",
        detail="write secret.txt",
        options=(
            ApprovalOption(id="allow", label="Allow", allow=True),
            ApprovalOption(id="deny", label="Deny", allow=False),
        ),
    )

    user_s1 = "USER-PRIVATE-MSG-1-hello-claude"
    ans_1 = "CLAUDE-PRIVATE-ANS-1-streamed"
    chunk_1 = "CLAUDE-PRIVATE-CHUNK-1 "
    chunk_2 = "CLAUDE-PRIVATE-CHUNK-2"
    user_s2 = "USER-PRIVATE-MSG-2-hang-and-stop"
    user_steer = "USER-PRIVATE-MSG-3-interject"
    user_s4 = "USER-PRIVATE-MSG-4-approval-allow"
    ans_allow = "CLAUDE-PRIVATE-ANS-4-allowed"
    user_s5 = "USER-PRIVATE-MSG-5-approval-deny"
    ans_deny = "CLAUDE-PRIVATE-ANS-5-refused"
    user_s6 = "USER-PRIVATE-MSG-6-after-recycle"
    ans_recycle = "CLAUDE-PRIVATE-ANS-6-resumed"

    claude_m1 = MemberFakeDriver(
        [
            Reply(ans_1, steps=(chunk_1, chunk_2)),
            Hang(steps=("working-before-stop",), files={"kept.txt": "preserved-before-stop"}),
            NeedsApproval(prompt_allow, Reply(ans_allow), Reply("unexpected"), steps=("checking",)),
            NeedsApproval(prompt_deny, Reply("unexpected"), Reply(ans_deny), steps=("checking",)),
            Reply(ans_recycle),
        ],
        vendor=Vendor.CLAUDE,
    )
    claude_m2 = FakeDriver([Reply("other-conv-reply")], vendor=Vendor.CLAUDE)
    # C-0001.m1 is the first member of C-0001; C-0002.m1 is the first member of C-0002.
    drivers = make_member_drivers(
        {Vendor.CLAUDE: claude_m1},
        per_member={"C-0001.m1": claude_m1, "C-0002.m1": claude_m2},
    )

    async with serve_personal(
        tmp_path, max_live_sessions=1, member_drivers=drivers, fake_drivers=True
    ) as h:
        # 1. Create an independent conversation (no Git, empty chats dir) and add Claude member.
        r = await h.client.post("/console/conversations", json={"title": "M-A Closed Loop"})
        assert r.status_code == 200, r.text
        c1 = ConversationSummary.model_validate(r.json()).id
        assert not (h.chats_root / c1 / ".git").exists()

        r = await h.client.post(
            f"/console/conversations/{c1}/members",
            json={"vendor": "claude", "name": "Claude"},
        )
        assert r.status_code == 200, r.text
        m1 = MemberView.model_validate(r.json()).id

        # Read-only browse before any message must have 0 driver calls (ACC-29).
        r = await h.client.get(f"/console/conversations/{c1}")
        assert r.status_code == 200
        assert len(claude_m1.calls) == 0

        # Receive progress from the live HTTP SSE stream.
        async with capture_sse(h.app, h.client, f"/console/conversations/{c1}/stream") as stream:
            await poll_until(lambda: stream.text.startswith("event: ready\n"), limit=5)
            r = await h.client.post(
                f"/console/conversations/{c1}/messages",
                json={
                    "client_key": "k-1",
                    "text": user_s1,
                    "recipients": [m1],
                    "mode": "single",
                },
            )
            assert r.status_code == 200, r.text
            post1 = PostResult.model_validate(r.json())
            assert post1.round == 1
            assert not post1.duplicate

            await poll_until(lambda: len(stream.frames) >= 2, limit=5)
            assert [f.text for f in stream.frames] == [chunk_1, chunk_2]
            assert [f.offset for f in stream.frames] == [0, len(chunk_1)]

        view1 = await wait_conversation(
            h.client,
            c1,
            lambda v: len(v.messages) == 2 and v.turns[0].phase == TurnPhase.ENDED,
        )
        assert view1.messages[1].text == ans_1
        assert view1.members[0].generation == 1
        session_id_1 = h.kernel.state.console.members[m1].session
        assert session_id_1 is not None

        # 3. Turn in progress -> interject (Claude receipt -> injected) + stop turn + keep file.
        r = await h.client.post(
            f"/console/conversations/{c1}/messages",
            json={"client_key": "k-2", "text": user_s2, "recipients": [m1], "mode": "single"},
        )
        assert r.status_code == 200
        view_running = await wait_conversation(
            h.client,
            c1,
            lambda v: any(t.round == 2 and t.phase == TurnPhase.STARTED for t in v.turns),
        )
        t2 = next(t for t in view_running.turns if t.round == 2)

        # Interject while turn 2 is running.
        r = await h.client.post(
            f"/console/conversations/{c1}/messages",
            json={
                "client_key": "k-steer",
                "text": user_steer,
                "recipients": [m1],
                "mode": "single",
            },
        )
        assert r.status_code == 200, r.text
        steer_res = PostResult.model_validate(r.json())
        assert steer_res.steer == SteerResult.INJECTED
        assert not steer_res.duplicate

        # Repeat with same client_key returns duplicate=True and same steer result.
        r = await h.client.post(
            f"/console/conversations/{c1}/messages",
            json={
                "client_key": "k-steer",
                "text": user_steer,
                "recipients": [m1],
                "mode": "single",
            },
        )
        assert r.status_code == 200
        dup_res = PostResult.model_validate(r.json())
        assert dup_res.duplicate
        assert dup_res.steer == SteerResult.INJECTED

        # Keep the independent child running until after the parent stops.
        child = FakeDriver([Hang()], vendor=Vendor.CODEX)
        h.services.asks._drivers[Vendor.CODEX] = child  # pyright: ignore[reportPrivateUsage]
        # Submit an independent Codex ask from m1 before stopping turn 2; stop must NOT cancel it.
        r = await h.client.post(
            "/asks",
            headers=h.mcp_headers(Vendor.CLAUDE, session_id_1),
            json={
                "target": "codex",
                "prompt": "DELEGATE-PROMPT-1",
                "wait_seconds": 0,
                "request_key": "req-ma-1",
                "host_cwd": str(h.chats_root / c1),
            },
        )
        assert r.status_code in (200, 202), r.text
        ask_id = AskResponse.model_validate(r.json()).items[0].id

        await wait_conversation(
            h.client,
            c1,
            lambda v: any(
                d.ask_id == ask_id and d.status == DelegationStatus.RUNNING for d in v.delegations
            ),
        )
        await poll_until(lambda: any(call.method == "send" for call in child.calls), limit=5)

        # Stop turn 2.
        r = await h.client.post(f"/console/turns/{t2.turn}:stop")
        assert r.status_code == 202, r.text
        view_stopped = await wait_conversation(
            h.client,
            c1,
            lambda v: any(t.turn == t2.turn and t.outcome == TurnOutcome.STOPPED for t in v.turns),
        )
        assert any(m.text == "working-before-stop" for m in view_stopped.messages)
        assert (h.chats_root / c1 / "kept.txt").read_text(
            encoding="utf-8"
        ) == "preserved-before-stop"

        assert any(
            d.ask_id == ask_id and d.status == DelegationStatus.RUNNING
            for d in view_stopped.delegations
        )
        assert await child.complete(Reply("delegate completed")) == 1

        # Wait for the independent ask to finish -> DONE_UNCLAIMED ("完成待取").
        await wait_conversation(
            h.client,
            c1,
            lambda v: any(
                d.ask_id == ask_id and d.status == DelegationStatus.DONE_UNCLAIMED
                for d in v.delegations
            ),
        )
        # Viewing conversation or ask detail from console does NOT mark it handed_back.
        r = await h.client.get(f"/asks/{ask_id}")
        assert r.status_code == 200
        view_unclaimed = await wait_conversation(
            h.client,
            c1,
            lambda v: any(
                d.ask_id == ask_id and d.status == DelegationStatus.DONE_UNCLAIMED
                for d in v.delegations
            ),
        )
        deleg = next(d for d in view_unclaimed.delegations if d.ask_id == ask_id)
        assert deleg.parent == AskParent(member=m1, turn=t2.turn)

        # Member retrieves the ask via POST /asks:get -> status becomes HANDED_BACK ("已交回").
        r = await h.client.post(
            "/asks:get",
            headers=h.mcp_headers(Vendor.CLAUDE, session_id_1),
            json={"ids": [ask_id], "wait_seconds": 0},
        )
        assert r.status_code == 200, r.text
        got = AskGetResponse.model_validate(r.json())
        assert got.items[0].status == AskStatus.SUCCEEDED
        await wait_conversation(
            h.client,
            c1,
            lambda v: any(
                d.ask_id == ask_id and d.status == DelegationStatus.HANDED_BACK
                for d in v.delegations
            ),
        )

        # 4. Approval allow, then approval deny.
        r = await h.client.post(
            f"/console/conversations/{c1}/messages",
            json={"client_key": "k-4", "text": user_s4, "recipients": [m1], "mode": "single"},
        )
        assert r.status_code == 200
        await poll_until(lambda: len(h.kernel.state.console.approvals) == 1)
        r = await h.client.get("/console/approvals")
        assert r.status_code == 200
        approvals = [ApprovalView.model_validate(a) for a in r.json()]
        assert len(approvals) == 1
        a1 = approvals[0].approval

        # Invalid option -> 422.
        r = await h.client.post(
            f"/console/approvals/{a1}:resolve", json={"option_id": "nonexistent"}
        )
        assert r.status_code == 422

        # Allow -> completes with ans_allow.
        r = await h.client.post(f"/console/approvals/{a1}:resolve", json={"option_id": "allow"})
        assert r.status_code == 200, r.text
        assert ResolveResult.model_validate(r.json()).outcome == "allowed"
        # Duplicate resolve -> 409.
        r = await h.client.post(f"/console/approvals/{a1}:resolve", json={"option_id": "allow"})
        assert r.status_code == 409

        await wait_conversation(
            h.client,
            c1,
            lambda v: any(m.text == ans_allow for m in v.messages),
        )

        # Deny -> completes with ans_deny.
        r = await h.client.post(
            f"/console/conversations/{c1}/messages",
            json={"client_key": "k-5", "text": user_s5, "recipients": [m1], "mode": "single"},
        )
        assert r.status_code == 200
        await poll_until(
            lambda: any(a.outcome is None for a in h.kernel.state.console.approvals.values())
        )
        r = await h.client.get("/console/approvals")
        approvals2 = [ApprovalView.model_validate(a) for a in r.json()]
        assert len(approvals2) == 1
        a2 = approvals2[0].approval
        r = await h.client.post(f"/console/approvals/{a2}:resolve", json={"option_id": "deny"})
        assert r.status_code == 200
        assert ResolveResult.model_validate(r.json()).outcome == "denied"
        await wait_conversation(
            h.client,
            c1,
            lambda v: any(m.text == ans_deny for m in v.messages),
        )

        r = await h.client.post(f"/console/approvals/{a2}:resolve", json={"option_id": "allow"})
        assert r.status_code == 409

        # 5. Recycle m1 via max_live_sessions=1 pressure by messaging a 2nd conversation.
        r = await h.client.post("/console/conversations", json={"title": "Other"})
        assert r.status_code == 200
        c2 = ConversationSummary.model_validate(r.json()).id
        r = await h.client.post(
            f"/console/conversations/{c2}/members", json={"vendor": "claude", "name": "Other"}
        )
        assert r.status_code == 200
        m2 = MemberView.model_validate(r.json()).id
        r = await h.client.post(
            f"/console/conversations/{c2}/messages",
            json={"client_key": "k-c2", "text": "ping c2", "recipients": [m2], "mode": "single"},
        )
        assert r.status_code == 200
        await wait_conversation(h.client, c2, lambda v: len(v.messages) == 2)
        assert any(
            call.method == "close" and call.session == session_id_1 for call in claude_m1.calls
        )

        # 6. Speak again in c1 -> resumes the SAME native session and sends ONLY incremental msg!
        r = await h.client.post(
            f"/console/conversations/{c1}/messages",
            json={"client_key": "k-6", "text": user_s6, "recipients": [m1], "mode": "single"},
        )
        assert r.status_code == 200
        view_resumed = await wait_conversation(
            h.client, c1, lambda v: any(m.text == ans_recycle for m in v.messages)
        )
        assert view_resumed.members[0].generation == 1
        assert any(
            call.method == "resume" and call.session == session_id_1 for call in claude_m1.calls
        )
        last_send = [c for c in claude_m1.calls if c.method == "send"][-1]
        assert last_send.input is not None
        assert user_s6 in last_send.input.text
        assert user_s1 not in last_send.input.text
        assert ans_1 not in last_send.input.text
        assert ans_allow not in last_send.input.text

        # The shared event surfaces omit message bodies and local paths.
        events_jsonl = h.kernel.paths.events.read_text(encoding="utf-8")
        async with capture_sse(h.app, h.client, "/stream") as stream:
            await poll_until(lambda: f"id: {h.kernel.state.seq}\n" in stream.text, limit=5)
            events_api = stream.text
        for sentinel in (
            user_s1,
            ans_1,
            chunk_1,
            user_s2,
            user_steer,
            user_s4,
            ans_allow,
            user_s5,
            ans_deny,
            user_s6,
            ans_recycle,
            str(h.chats_root),
            json.dumps(str(h.chats_root))[1:-1],
        ):
            assert sentinel not in events_jsonl
            assert sentinel not in events_api


async def test_console_disabled_returns_404_and_mcp_blocked_and_project_stub_isolated(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """PCH-01 & 13.7: disabled console returns 404 with reason; MCP/CLI write blocked;
    failing project live_effects stub does not affect personal service."""

    def fail_project(*args: object, **kwargs: object) -> None:
        raise AssertionError("project runtime must never be called by personal service")

    monkeypatch.setattr(project_runtime, "live_effects", fail_project)

    # Disabled console -> 404 with reason.
    dir_off = tmp_path / "off"
    dir_off.mkdir()
    async with serve_personal(dir_off, console_enabled=False, fake_drivers=True) as h:
        r = await h.client.get("/console/conversations")
        assert r.status_code == 404
        assert DISABLED_REASON in r.text
        # Normal personal /asks still works.
        r = await h.client.get("/asks")
        assert r.status_code == 200

    # Enabled console -> MCP entry blocked (403), CLI write blocked (403).
    dir_on = tmp_path / "on"
    dir_on.mkdir()
    async with serve_personal(dir_on, console_enabled=True, fake_drivers=True) as h:
        r = await h.client.get("/console/conversations", headers=h.mcp_headers(Vendor.CLAUDE, "s1"))
        assert r.status_code == 403
        r = await h.client.post(
            "/console/conversations",
            headers={"Authorization": f"Bearer {TOKEN}", "X-Orchestra-Entry": "cli"},
            json={"title": "cli-cannot-write"},
        )
        assert r.status_code == 403


class GatedCloseDriver(FakeDriver):
    """Keep the stale state observable until the test permits the first release."""

    def __init__(self) -> None:
        super().__init__(
            [Hang(), Reply("after stale session reclaimed")],
            vendor=Vendor.CODEX,
            ignore_interrupt=True,
        )
        self.permit_close = asyncio.Event()

    async def close(self, s: Session) -> None:
        await self.permit_close.wait()
        await super().close(s)


async def test_steer_three_states_and_stop_unconfirmed(tmp_path: Path) -> None:
    """PCH-06: steer 3 states (injected / unknown / queued) and stop unconfirmed -> stale."""
    codex_drv = FakeDriver([Hang(), Reply("codex-done")], vendor=Vendor.CODEX)
    claude_drv = FakeDriver(
        [Hang(steps=("claude-working",)), Reply("claude-done")], vendor=Vendor.CLAUDE
    )
    agy_drv = FakeDriver(
        [Hang(steps=("agy-working",)), Reply("agy-queued-done")], vendor=Vendor.AGY
    )
    codex_unconfirmed = GatedCloseDriver()

    drivers = make_member_drivers(
        {Vendor.CODEX: codex_drv, Vendor.CLAUDE: claude_drv, Vendor.AGY: agy_drv},
        per_member={"C-0001.m4": codex_unconfirmed},
    )

    async with serve_personal(
        tmp_path, stop_confirm_seconds=1, member_drivers=drivers, fake_drivers=False
    ) as h:
        r = await h.client.post("/console/conversations", json={"title": "Steer & Stop"})
        c = ConversationSummary.model_validate(r.json()).id
        members: dict[str, str] = {}
        for idx, vendor in enumerate(("codex", "claude", "agy", "codex"), start=1):
            r = await h.client.post(
                f"/console/conversations/{c}/members",
                json={"vendor": vendor, "name": f"m{idx}"},
            )
            assert r.status_code == 200
            members[f"m{idx}"] = MemberView.model_validate(r.json()).id

        # Start turns for codex (m1), claude (m2), agy (m3).
        for key, mid in (("s1", members["m1"]), ("s2", members["m2"]), ("s3", members["m3"])):
            r = await h.client.post(
                f"/console/conversations/{c}/messages",
                json={
                    "client_key": key,
                    "text": f"start {key}",
                    "recipients": [mid],
                    "mode": "single",
                },
            )
            assert r.status_code == 200

        await wait_conversation(
            h.client,
            c,
            lambda v: sum(1 for t in v.turns if t.phase == TurnPhase.STARTED) == 3,
        )

        # Interject each: codex -> injected, claude -> injected (receipt), agy -> queued.
        r = await h.client.post(
            f"/console/conversations/{c}/messages",
            json={
                "client_key": "i1",
                "text": "steer codex",
                "recipients": [members["m1"]],
                "mode": "single",
            },
        )
        assert PostResult.model_validate(r.json()).steer == SteerResult.INJECTED

        r = await h.client.post(
            f"/console/conversations/{c}/messages",
            json={
                "client_key": "i2",
                "text": "steer claude",
                "recipients": [members["m2"]],
                "mode": "single",
            },
        )
        assert PostResult.model_validate(r.json()).steer == SteerResult.INJECTED

        r = await h.client.post(
            f"/console/conversations/{c}/messages",
            json={
                "client_key": "i3",
                "text": "steer agy",
                "recipients": [members["m3"]],
                "mode": "single",
            },
        )
        agy_steer = PostResult.model_validate(r.json())
        assert agy_steer.steer == SteerResult.QUEUED

        # Complete Hang on agy -> queued round automatically runs and completes!
        await agy_drv.complete(Reply("agy-first-done"))
        await wait_conversation(
            h.client,
            c,
            lambda v: any(m.text == "agy-queued-done" for m in v.messages),
        )
        await codex_drv.complete(Reply("codex-first-done"))
        await claude_drv.complete(Reply("claude-first-done"))

        # Start m4 (ignore_interrupt=True) and stop -> unconfirmed after 1s -> UNAVAILABLE (stale).
        r = await h.client.post(
            f"/console/conversations/{c}/messages",
            json={
                "client_key": "s4",
                "text": "hang forever",
                "recipients": [members["m4"]],
                "mode": "single",
            },
        )
        assert r.status_code == 200
        view = await wait_conversation(
            h.client,
            c,
            lambda v: any(
                t.member == members["m4"] and t.phase == TurnPhase.STARTED for t in v.turns
            ),
        )
        t4 = next(t for t in view.turns if t.member == members["m4"])
        r = await h.client.post(f"/console/turns/{t4.turn}:stop")
        assert r.status_code == 202

        view_unconf = await wait_conversation(
            h.client,
            c,
            lambda v: any(
                t.turn == t4.turn and t.outcome == TurnOutcome.UNCONFIRMED for t in v.turns
            ),
            limit=5.0,
        )
        t4_after = next(t for t in view_unconf.turns if t.turn == t4.turn)
        assert t4_after.reason_code == TurnEndReason.STOP_UNCONFIRMED
        m4_view = next(m for m in view_unconf.members if m.id == members["m4"])
        assert m4_view.status == MemberStatus.UNAVAILABLE
        codex_unconfirmed.permit_close.set()
        await wait_conversation(
            h.client,
            c,
            lambda v: any(
                m.id == members["m4"] and m.status == MemberStatus.IDLE for m in v.members
            ),
        )
        await assert_stale_recycled(h, c, members["m4"], codex_unconfirmed)


async def assert_stale_recycled(
    h: PersonalAppHarness, conversation: str, member: str, driver: FakeDriver
) -> None:
    session = h.kernel.state.console.members[member].session
    assert session is not None
    response = await h.client.post(
        f"/console/conversations/{conversation}/messages",
        json={
            "client_key": "after-stop",
            "text": "retry",
            "recipients": [member],
            "mode": "single",
        },
    )
    assert response.status_code == 200, response.text
    result = PostResult.model_validate(response.json())
    del result
    # The host recycled the unconfirmed process itself (T-151): the queued retry runs
    # on a resumed process with no manual release, and the old turn is not sent again.
    await wait_conversation(
        h.client,
        conversation,
        lambda v: any(m.text == "after stale session reclaimed" for m in v.messages),
    )
    assert any(call.method == "resume" and call.session == session for call in driver.calls)
    assert [call.method for call in driver.calls].count("send") == 2
    assert [call.method for call in driver.calls].index("close") < [
        call.method for call in driver.calls
    ].index("resume")


async def test_default_fake_drivers_personal_effects_smoke(tmp_path: Path) -> None:
    """Verify the built-in --fake-drivers wiring in personal_effects works end-to-end."""
    async with serve_personal(tmp_path, fake_drivers=True, member_drivers=None) as h:
        r = await h.client.post("/console/conversations", json={"title": "Smoke"})
        assert r.status_code == 200
        c = ConversationSummary.model_validate(r.json()).id
        r = await h.client.post(
            f"/console/conversations/{c}/members", json={"vendor": "claude", "name": "C"}
        )
        assert r.status_code == 200
        m = MemberView.model_validate(r.json()).id
        r = await h.client.post(
            f"/console/conversations/{c}/messages",
            json={"client_key": "k-smoke", "text": "hello", "recipients": [m], "mode": "single"},
        )
        assert r.status_code == 200
        view = await wait_conversation(h.client, c, lambda v: len(v.messages) == 2)
        assert "fake answer" in view.messages[1].text
