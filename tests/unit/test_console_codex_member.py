"""Offline unit tests for T-133 (W4b): Codex direct-member adapter."""

from __future__ import annotations

import asyncio
import contextlib
from collections.abc import AsyncGenerator
from pathlib import Path
from typing import Any

import pytest

from codex_support import THREAD, TURN, FakeCodex, collect, fixture, note
from orchestra.drivers.base import (
    SessionSpec,
    TurnCompleted,
    TurnInput,
    TurnStarted,
)
from orchestra.drivers.codex import CodexDriver, KernelMcpServer, create_member
from orchestra.drivers.codex.approvals import (
    COMMAND_APPROVAL,
    ELICITATION_REQUEST,
    FILE_CHANGE_APPROVAL,
)
from orchestra.drivers.member import Delivery, delivery_of
from orchestra.kernel.clock import ManualClock
from orchestra.kernel.console.ports import MemberDriverFactory, MemberLaunch, MemberSession
from orchestra.schemas.common import Vendor
from orchestra.schemas.console import ApprovalKind, ApprovalPrompt
from process_support import force_kill

WAIT = 20.0


def _launch(
    cwd: Path,
    *,
    member: str = "C-0001.m1",
    vendor: Vendor = Vendor.CODEX,
    model: str | None = "gpt-6.2-sol",
    effort: str | None = "medium",
    approval: Any = None,
) -> MemberLaunch:
    async def _default_refuse(prompt: ApprovalPrompt) -> str:
        return prompt.refusal

    return MemberLaunch(
        vendor=vendor,
        member=member,
        cwd=cwd,
        model=model,
        effort=effort,
        approval=approval or _default_refuse,
    )


@contextlib.asynccontextmanager
async def _running_member(
    fake: FakeCodex,
    cwd: Path,
    *,
    member: str = "C-0001.m1",
    model: str | None = "gpt-6.2-sol",
    effort: str | None = "medium",
    approval: Any = None,
    kernel_mcp: KernelMcpServer | None = None,
) -> AsyncGenerator[tuple[CodexDriver, SessionSpec]]:
    session = create_member(
        _launch(cwd, member=member, model=model, effort=effort, approval=approval),
        command=fake.command(),
        clock=ManualClock(),
        request_timeout=10.0,
        startup_timeout=WAIT,
        kernel_mcp=kernel_mcp,
    )
    assert isinstance(session.driver, CodexDriver)
    driver = session.driver
    try:
        yield driver, session.spec
    finally:
        try:
            await asyncio.wait_for(driver.aclose(), WAIT)
        finally:
            for pid in fake.pids():
                force_kill(pid)


def _request(request_id: int, method: str, **params: Any) -> dict[str, Any]:
    body = {"threadId": THREAD, "turnId": TURN, "itemId": f"item-{request_id}", **params}
    return {"id": request_id, "method": method, "params": body}


def _replies(fake: FakeCodex, request_id: int) -> list[dict[str, Any]]:
    return [m for m in fake.received() if m.get("id") == request_id and "method" not in m]


async def _wait_for_reply(fake: FakeCodex, request_id: int) -> dict[str, Any]:
    for _ in range(400):
        found = _replies(fake, request_id)
        if found:
            return found[0]
        await asyncio.sleep(0.05)
    raise AssertionError(f"request {request_id} was never answered")


def test_create_member_satisfies_factory_and_validates_modes(tmp_path: Path) -> None:
    factory: MemberDriverFactory = create_member
    launch = _launch(tmp_path, model=None, effort=None)
    session = factory(launch)
    assert isinstance(session, MemberSession)
    assert session.spec.task == "C-0001.m1"
    assert session.spec.worktree == tmp_path
    assert session.spec.model == ""
    assert session.spec.effort is None
    assert session.spec.env == {}

    with pytest.raises(ValueError, match="claude"):
        create_member(_launch(tmp_path, vendor=Vendor.CLAUDE))

    async def noop(prompt: ApprovalPrompt) -> str:
        return prompt.refusal

    with pytest.raises(ValueError, match="member"):
        CodexDriver(member_approval=noop, brain=True)
    with pytest.raises(ValueError, match="member"):
        CodexDriver(member_approval=noop, delegate=True)
    with pytest.raises(ValueError, match="member"):
        CodexDriver(member_approval=noop, block_orchestra_mcp=True)
    with pytest.raises(ValueError, match="member"):
        CodexDriver(member_approval=noop, disable_user_mcp=True)


async def test_member_preserves_native_settings_and_omits_env_and_delegate_flags(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("ORCHESTRA_TASK_TOKEN", "secret-token")
    monkeypatch.setenv("ORCHESTRA_DELEGATED", "1")
    monkeypatch.setenv("CLAUDECODE", "1")
    monkeypatch.setenv("SENTINEL_MCP_API_KEY", "user-mcp-val")

    member_dir = tmp_path / "workspace"
    member_dir.mkdir()
    fake = FakeCodex(tmp_path)
    fake.standard()

    async with _running_member(fake, member_dir) as (driver, spec):
        session = await driver.open(spec)
        await driver.send(session, TurnInput(text="hello"))
        events = await collect(driver, session, lambda e: isinstance(e, TurnCompleted))
        assert isinstance(events[1], TurnStarted)
        assert delivery_of(Vendor.CODEX, events[1]) is Delivery.ACCEPTED
        await driver.close(session)

    (start,) = fake.requests("thread/start")
    assert start["params"] == {"cwd": str(member_dir), "model": "gpt-6.2-sol"}
    for forbidden in ("approvalPolicy", "sandbox", "approvalsReviewer", "config"):
        assert forbidden not in start["params"]

    (turn_start,) = fake.requests("turn/start")
    assert "sandboxPolicy" not in turn_start["params"]

    assert fake.server_envs()
    for env in fake.server_envs():
        assert env.get("SENTINEL_MCP_API_KEY") == "user-mcp-val"
        assert "ORCHESTRA_TASK_TOKEN" not in env
        assert "ORCHESTRA_DELEGATED" not in env
        assert "CLAUDECODE" not in env

    # Native resume in a fresh member driver preserves the same non-overriding parameters.
    resume_tmp = tmp_path / "resume"
    resume_tmp.mkdir()
    fake_resume = FakeCodex(resume_tmp)
    fake_resume.standard()
    async with _running_member(fake_resume, member_dir, model=None, effort=None) as (driver, spec):
        await driver.resume(THREAD, spec)
    (resumed,) = fake_resume.requests("thread/resume")
    assert resumed["params"] == {"cwd": str(member_dir), "threadId": THREAD, "excludeTurns": True}


async def test_members_have_separate_app_servers(tmp_path: Path) -> None:
    d1 = tmp_path / "m1"
    d2 = tmp_path / "m2"
    d1.mkdir()
    d2.mkdir()
    fake1 = FakeCodex(d1)
    fake2 = FakeCodex(d2)
    fake1.standard()
    fake2.standard()

    async with (
        _running_member(fake1, d1, member="C-0001.m1") as (drv1, spec1),
        _running_member(fake2, d2, member="C-0001.m2") as (drv2, spec2),
    ):
        s1 = await drv1.open(spec1)
        s2 = await drv2.open(spec2)
        assert drv1.server_pid is not None
        assert drv2.server_pid is not None
        assert drv1.server_pid != drv2.server_pid
        await drv1.close(s1)
        assert drv1.server_pid is None
        assert drv2.server_pid is not None
        await drv2.close(s2)


async def test_member_orchestra_is_always_the_injected_one(tmp_path: Path) -> None:
    """T-157: the thread's ``orchestra`` is the hosting service's entry, over the user's own
    same-name entry; other Orchestra servers of the user's config are switched off."""
    kernel = KernelMcpServer(
        name="orchestra", command="orchestra", args=("mcp", "--personal", "--harness", "codex")
    )
    injected = {
        "command": "orchestra",
        "args": ["mcp", "--personal", "--harness", "codex"],
        "enabled": True,
    }

    # The user registered "orchestra" (engineering) and "Orchestra_Local": one is overridden,
    # the other switched off; no approval override on the injected entry.
    dir_existing = tmp_path / "existing"
    dir_existing.mkdir()
    fake_existing = FakeCodex(dir_existing)
    fake_existing.add(
        "config/read",
        result={
            "config": {
                "mcp_servers": {
                    "orchestra": {"command": "orchestra", "args": ["mcp", "--harness", "codex"]},
                    "Orchestra_Local": {"command": "orc", "args": ["mcp"]},
                    "github": {"command": "gh", "args": ["mcp"]},
                }
            }
        },
    )
    fake_existing.standard()
    async with _running_member(fake_existing, dir_existing, kernel_mcp=kernel) as (driver, spec):
        await driver.open(spec)
    (start_existing,) = fake_existing.requests("thread/start")
    assert start_existing["params"]["config"] == {
        "mcp_servers": {"Orchestra_Local": {"enabled": False}, "orchestra": injected}
    }

    # No Orchestra server of the user's: just the injection.
    dir_missing = tmp_path / "missing"
    dir_missing.mkdir()
    fake_missing = FakeCodex(dir_missing)
    fake_missing.add(
        "config/read",
        result={"config": {"mcp_servers": {"github": {"command": "gh", "args": ["mcp"]}}}},
    )
    fake_missing.standard()
    async with _running_member(fake_missing, dir_missing, kernel_mcp=kernel) as (driver, spec):
        await driver.open(spec)
    (start_missing,) = fake_missing.requests("thread/start")
    assert start_missing["params"]["config"] == {"mcp_servers": {"orchestra": injected}}

    # A resumed thread gets the same entry again (T-157 acceptance 4).
    dir_resume = tmp_path / "resume"
    dir_resume.mkdir()
    fake_resume = FakeCodex(dir_resume)
    fake_resume.add("config/read", result={"config": {"mcp_servers": {}}})
    fake_resume.standard()
    async with _running_member(fake_resume, dir_resume, kernel_mcp=kernel) as (driver, spec):
        await driver.resume(THREAD, spec)
    (resumed,) = fake_resume.requests("thread/resume")
    assert resumed["params"]["config"] == {"mcp_servers": {"orchestra": injected}}


@pytest.mark.parametrize("allow", [True, False])
async def test_member_forwards_command_file_and_elicitation_to_callback(
    tmp_path: Path, allow: bool
) -> None:
    seen: list[ApprovalPrompt] = []

    async def callback(prompt: ApprovalPrompt) -> str:
        seen.append(prompt)
        return "accept" if allow else prompt.refusal

    started_file = note(
        "item/started",
        threadId=THREAD,
        turnId=TURN,
        item={"type": "fileChange", "id": "item-2", "changes": [{"path": "notes/a.md"}]},
    )
    asks = [
        _request(1, COMMAND_APPROVAL, command="git status", reason="check repo"),
        started_file,
        _request(2, FILE_CHANGE_APPROVAL),
        _request(
            3,
            ELICITATION_REQUEST,
            serverName="orchestra",
            message="Call ask?",
            _meta={"codex_approval_kind": "mcp_tool_call", "tool_name": "ask"},
        ),
    ]
    data = fixture("normal_turn")
    fake = FakeCodex(tmp_path)
    fake.add("thread/start", result=data["thread_start_result"])
    fake.add(
        "turn/start",
        result=data["turn_start_result"],
        before=asks,
        after=[note("turn/completed", threadId=THREAD, turn={"id": TURN, "status": "completed"})],
    )

    async with _running_member(fake, tmp_path, approval=callback) as (driver, spec):
        session = await driver.open(spec)
        await driver.send(session, TurnInput(text="go"))
        replies = [await _wait_for_reply(fake, n) for n in (1, 2, 3)]
        await collect(driver, session, lambda e: isinstance(e, TurnCompleted))

    expected = "accept" if allow else "decline"
    assert replies[0]["result"] == {"decision": expected}
    assert replies[1]["result"] == {"decision": expected}
    assert replies[2]["result"] == {"action": expected}

    assert [p.kind for p in seen] == [ApprovalKind.COMMAND, ApprovalKind.FILE, ApprovalKind.MCP]
    assert "git status" in seen[0].detail
    assert "notes/a.md" in seen[1].detail
    assert "orchestra/ask" in seen[2].detail


async def test_member_refuses_unsurfaceable_requests_and_callback_errors(tmp_path: Path) -> None:
    calls: list[ApprovalPrompt] = []

    async def flaky_callback(prompt: ApprovalPrompt) -> str:
        calls.append(prompt)
        if len(calls) == 1:
            raise RuntimeError("ui crashed")
        return "unexpected-option"

    asks = [
        # 1: form elicitation -> cannot surface, must decline without calling callback
        _request(
            1,
            ELICITATION_REQUEST,
            serverName="custom",
            requestedSchema={"type": "object", "properties": {"api_key": {"type": "string"}}},
        ),
        # 2: url elicitation -> cannot surface, must decline without calling callback
        _request(2, ELICITATION_REQUEST, serverName="oauth", mode="url", url="https://example.com"),
        # 3: unknown method -> -32601 without calling callback
        _request(3, "item/permissions/requestApproval"),
        # 4: unknown thread -> decline without calling callback
        {"id": 4, "method": COMMAND_APPROVAL, "params": {"threadId": "other", "command": "ls"}},
        # 5: callback raises -> decline
        _request(5, COMMAND_APPROVAL, command="echo 1"),
        # 6: callback returns unknown option -> decline
        _request(6, ELICITATION_REQUEST, serverName="orchestra", message="run?"),
    ]
    data = fixture("normal_turn")
    fake = FakeCodex(tmp_path)
    fake.add("thread/start", result=data["thread_start_result"])
    fake.add(
        "turn/start",
        result=data["turn_start_result"],
        before=asks,
        after=[note("turn/completed", threadId=THREAD, turn={"id": TURN, "status": "completed"})],
    )

    async with _running_member(fake, tmp_path, approval=flaky_callback) as (driver, spec):
        session = await driver.open(spec)
        await driver.send(session, TurnInput(text="go"))
        replies = [await _wait_for_reply(fake, n) for n in (1, 2, 3, 4, 5, 6)]
        await collect(driver, session, lambda e: isinstance(e, TurnCompleted))

    assert replies[0]["result"] == {"action": "decline"}
    assert replies[1]["result"] == {"action": "decline"}
    assert replies[2]["error"]["code"] == -32601
    assert replies[3]["result"] == {"decision": "decline"}
    assert replies[4]["result"] == {"decision": "decline"}
    assert replies[5]["result"] == {"action": "decline"}
    assert len(calls) == 2


async def test_member_interrupt_declines_pending_approval_and_emits_turn_completed(
    tmp_path: Path,
) -> None:
    asked = asyncio.Event()
    cancelled = asyncio.Event()

    async def slow_callback(prompt: ApprovalPrompt) -> str:
        del prompt
        asked.set()
        try:
            await asyncio.Future()
        except asyncio.CancelledError:
            cancelled.set()
            raise
        return "accept"

    data = fixture("normal_turn")
    fake = FakeCodex(tmp_path)
    fake.add("thread/start", result=data["thread_start_result"])
    fake.add(
        "turn/start",
        result=data["turn_start_result"],
        before=[
            note("turn/started", threadId=THREAD, turn={"id": TURN, "status": "inProgress"}),
            note(
                "item/agentMessage/delta",
                threadId=THREAD,
                turnId=TURN,
                itemId="m-1",
                delta="partial answer",
            ),
            _request(1, COMMAND_APPROVAL, command="sleep 10"),
        ],
        after=[],
    )
    fake.add(
        "turn/interrupt",
        result={},
        after=[
            note(
                "turn/completed",
                threadId=THREAD,
                turn={"id": TURN, "status": "interrupted", "items": []},
            )
        ],
    )

    async with _running_member(fake, tmp_path, approval=slow_callback) as (driver, spec):
        session = await driver.open(spec)
        turn = await driver.send(session, TurnInput(text="go"))
        await asyncio.wait_for(asked.wait(), timeout=WAIT)
        await driver.interrupt(session, turn)
        reply = await _wait_for_reply(fake, 1)
        events = await collect(driver, session, lambda e: isinstance(e, TurnCompleted))

    assert cancelled.is_set()
    assert reply["result"] == {"decision": "decline"}
    completed = events[-1]
    assert isinstance(completed, TurnCompleted)
    assert completed.turn == turn
    assert completed.text == "partial answer"


async def test_member_rejects_stale_turn_approval_and_allows_omitted_turn_id(
    tmp_path: Path,
) -> None:
    seen: list[ApprovalPrompt] = []

    async def callback(prompt: ApprovalPrompt) -> str:
        seen.append(prompt)
        return "accept"

    turn2 = "turn-2"
    data = fixture("normal_turn")
    fake = FakeCodex(tmp_path)
    fake.add("thread/start", result=data["thread_start_result"])
    fake.add(
        "turn/start",
        times=1,
        result={"turn": {"id": TURN, "status": "inProgress", "items": []}},
        after=[note("turn/completed", threadId=THREAD, turn={"id": TURN, "status": "completed"})],
    )
    fake.add(
        "turn/start",
        result={"turn": {"id": turn2, "status": "inProgress", "items": []}},
        before=[
            note("turn/started", threadId=THREAD, turn={"id": turn2, "status": "inProgress"}),
            # Stale turn-1 request arriving during turn-2 -> must decline without calling callback.
            _request(1, COMMAND_APPROVAL, turnId=TURN, command="rm -rf /tmp/old"),
            # Mismatched unknown turn -> must decline without calling callback.
            _request(2, FILE_CHANGE_APPROVAL, turnId="turn-other"),
            # Omitted turnId -> legitimate default request, must still reach callback.
            {
                "id": 3,
                "method": ELICITATION_REQUEST,
                "params": {
                    "threadId": THREAD,
                    "serverName": "orchestra",
                    "message": "Call ask?",
                    "_meta": {"codex_approval_kind": "mcp_tool_call", "tool_name": "ask"},
                },
            },
            # Current turn-2 request -> must reach callback.
            _request(4, COMMAND_APPROVAL, turnId=turn2, command="git status"),
        ],
        after=[],
    )

    async with _running_member(fake, tmp_path, approval=callback) as (driver, spec):
        session = await driver.open(spec)
        await driver.send(session, TurnInput(text="first"))
        await collect(driver, session, lambda e: isinstance(e, TurnCompleted))

        await driver.send(session, TurnInput(text="second"))
        replies = [await _wait_for_reply(fake, n) for n in (1, 2, 3, 4)]
        await driver.close(session)

    assert replies[0]["result"] == {"decision": "decline"}
    assert replies[1]["result"] == {"decision": "decline"}
    assert replies[2]["result"] == {"action": "accept"}
    assert replies[3]["result"] == {"decision": "accept"}
    assert len(seen) == 2
    assert "orchestra/ask" in seen[0].detail
    assert "git status" in seen[1].detail
