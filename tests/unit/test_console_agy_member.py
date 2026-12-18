"""T-134 (W4c): Console V2 direct agy member adapter tests."""

import asyncio
from pathlib import Path

import pytest

from agy_support import SESSION_ID, FakeAgy, collect, fixture
from orchestra.drivers.agy import AgyDriver, AgyDriverError, KernelMcpServer
from orchestra.drivers.agy.member import create_member
from orchestra.drivers.agy.protocol import approval_prompt_from_params
from orchestra.drivers.base import (
    ErrorEvent,
    ExecutionError,
    Progress,
    TurnCompleted,
    TurnInput,
)
from orchestra.drivers.member import Delivery, MemberApproval, delivery_of
from orchestra.kernel.clock import ManualClock
from orchestra.kernel.console.ports import MemberDriverFactory, MemberLaunch, MemberSession
from orchestra.schemas.common import Vendor
from orchestra.schemas.console import ApprovalKind, ApprovalPrompt
from process_support import pid_alive

from support import poll_until


def is_terminal(event: object) -> bool:
    return isinstance(event, TurnCompleted | ErrorEvent)


def _launch(
    cwd: Path,
    *,
    member: str = "C-0001.m1",
    vendor: Vendor = Vendor.AGY,
    model: str | None = "gemini-4-hydrogen",
    effort: str | None = "medium",
    approval: MemberApproval | None = None,
) -> MemberLaunch:
    async def default_refuse(prompt: ApprovalPrompt) -> str:
        return prompt.refusal

    return MemberLaunch(
        vendor=vendor,
        member=member,
        cwd=cwd,
        model=model,
        effort=effort,
        approval=approval or default_refuse,
    )


def test_create_member_matches_protocol_and_rejects_other_vendors(tmp_path: Path) -> None:
    factory: MemberDriverFactory = create_member
    ms: MemberSession = factory(_launch(tmp_path))
    assert isinstance(ms.driver, AgyDriver)
    assert ms.spec.task == "C-0001.m1"
    assert ms.spec.worktree == tmp_path
    with pytest.raises(AgyDriverError, match="expected 'agy'"):
        create_member(_launch(tmp_path, vendor=Vendor.CLAUDE))


def test_member_env_strips_parent_and_orchestra_without_delegated_mark(tmp_path: Path) -> None:
    ms = create_member(
        _launch(tmp_path),
        gemini_root=tmp_path / "gemini",
        base_env={
            "PATH": "/usr/bin",
            "USER_API_KEY": "user-val",
            "ORCHESTRA_DELEGATED": "1",
            "ORCHESTRA_TASK_TOKEN": "tok",
            "CLAUDE_CODE_SESSION_ID": "parent-sid",
            "GEMINI_CLI": "1",
        },
    )
    assert ms.spec.env["PATH"] == "/usr/bin"
    assert ms.spec.env["USER_API_KEY"] == "user-val"
    assert "ORCHESTRA_DELEGATED" not in ms.spec.env
    assert "ORCHESTRA_TASK_TOKEN" not in ms.spec.env
    assert "CLAUDE_CODE_SESSION_ID" not in ms.spec.env
    assert "GEMINI_CLI" not in ms.spec.env


async def test_two_members_get_distinct_gemini_dirs_and_resume_reuses_same_dir(
    tmp_path: Path,
) -> None:
    root = tmp_path / "gemini-members"
    (tmp_path / "f1").mkdir()
    (tmp_path / "f2").mkdir()
    fake1 = FakeAgy(tmp_path / "f1")
    fake1.standard()
    fake2 = FakeAgy(tmp_path / "f2")
    fake2.standard()

    ms1 = create_member(
        _launch(tmp_path, member="C-0001.m1"),
        gemini_root=root,
        command=fake1.command(),
    )
    ms2 = create_member(
        _launch(tmp_path, member="C-0001.m2"),
        gemini_root=root,
        command=fake2.command(),
    )
    assert isinstance(ms1.driver, AgyDriver)
    assert isinstance(ms2.driver, AgyDriver)
    try:
        s1 = await ms1.driver.open(ms1.spec)
        s2 = await ms2.driver.open(ms2.spec)
        dir1 = ms1.driver.gemini_dir(s1)
        dir2 = ms2.driver.gemini_dir(s2)
        assert dir1 == root / "C-0001.m1"
        assert dir2 == root / "C-0001.m2"
        assert dir1 != dir2

        argv1 = fake1.acp_argvs()[0]
        assert "--dangerously-skip-permissions" not in argv1
        assert "--app-data-dir" not in argv1
        assert argv1 == ["acp", "--gemini_dir", str(dir1)]

        await ms1.driver.close(s1)
        resumed = await ms1.driver.resume(s1.id, ms1.spec)
        assert ms1.driver.gemini_dir(resumed) == dir1
        assert fake1.methods("session/load", expect=1)[0]["params"]["sessionId"] == SESSION_ID
    finally:
        await ms1.driver.aclose()
        await ms2.driver.aclose()


async def test_orchestra_mcp_is_visible_once_even_when_extra_mcp_repeats_name(
    tmp_path: Path,
) -> None:
    fake = FakeAgy(tmp_path)
    kernel_mcp = KernelMcpServer(name="orchestra", command="orc-personal", args=("mcp",))
    duplicate = KernelMcpServer(name="Orchestra", command="other-orc", args=("mcp",))
    extra = KernelMcpServer(name="docs", command="docs-mcp")

    ms = create_member(
        _launch(tmp_path),
        gemini_root=tmp_path / "gemini",
        command=fake.command(),
        kernel_mcp=kernel_mcp,
        extra_mcp=(duplicate, extra),
    )
    assert isinstance(ms.driver, AgyDriver)
    try:
        session = await ms.driver.open(ms.spec)
        new_req = fake.methods("session/new", expect=1)[0]
        servers = new_req["params"]["mcpServers"]
        names = [s["name"] for s in servers]
        assert names == ["orchestra", "docs"]
        assert servers[0]["command"] == "orc-personal"

        await ms.driver.close(session)
        await ms.driver.resume(session.id, ms.spec)
        load_req = fake.methods("session/load", expect=1)[0]
        assert [s["name"] for s in load_req["params"]["mcpServers"]] == ["orchestra", "docs"]
    finally:
        await ms.driver.aclose()


@pytest.mark.parametrize(
    ("choice", "expected_outcome"),
    [
        ("allow_always", {"outcome": "selected", "optionId": "allow_always"}),
        ("deny", {"outcome": "selected", "optionId": "deny"}),
        ("unknown-id", {"outcome": "selected", "optionId": "deny"}),
    ],
)
async def test_permission_request_forwards_to_member_approval_callback(
    tmp_path: Path,
    choice: str,
    expected_outcome: dict[str, str],
) -> None:
    seen_prompts: list[ApprovalPrompt] = []

    async def approval(prompt: ApprovalPrompt) -> str:
        seen_prompts.append(prompt)
        return choice

    fake = FakeAgy(tmp_path)
    fake.add_prompt(
        updates=[
            {
                "$permission_request": {
                    "sessionId": "$SID",
                    "toolCall": {
                        "name": "run_command",
                        "kind": "execute",
                        "title": "Run git status",
                        "rawInput": {"CommandLine": "git status"},
                    },
                    "options": [
                        {"optionId": "allow_once", "name": "Allow once", "kind": "allow_once"},
                        {"optionId": "allow_always", "name": "Always", "kind": "allow_always"},
                        {"optionId": "deny", "name": "Deny", "kind": "reject_once"},
                    ],
                }
            }
        ],
        result={"stopReason": "end_turn", "usage": {}},
    )
    ms = create_member(
        _launch(tmp_path, approval=approval),
        gemini_root=tmp_path / "gemini",
        command=fake.command(),
    )
    assert isinstance(ms.driver, AgyDriver)
    try:
        session = await ms.driver.open(ms.spec)
        await ms.driver.send(session, TurnInput(text="check status"))
        await collect(ms.driver, session, is_terminal)
        answers = [m for m in fake.received() if "result" in m]
        assert answers[0]["result"] == {"outcome": expected_outcome}
        assert len(seen_prompts) == 1
        assert seen_prompts[0].kind is ApprovalKind.COMMAND
        assert seen_prompts[0].detail == "git status"
    finally:
        await ms.driver.aclose()


async def test_permission_callback_exception_or_missing_refusal_falls_back_safely(
    tmp_path: Path,
) -> None:
    async def broken(_prompt: ApprovalPrompt) -> str:
        raise RuntimeError("boom")

    prompt, real_ids = approval_prompt_from_params(
        {
            "toolCall": {"name": "call_mcp_tool", "rawInput": {"ServerName": "s", "ToolName": "t"}},
            "options": [{"optionId": "allow_once", "name": "Allow", "kind": "allow_once"}],
        }
    )
    assert prompt.kind is ApprovalKind.MCP
    assert real_ids == frozenset({"allow_once"})
    assert prompt.refusal not in real_ids

    fake = FakeAgy(tmp_path)
    fake.add_prompt(
        updates=[
            {
                "$permission_request": {
                    "sessionId": "$SID",
                    "toolCall": {"name": "write_to_file", "kind": "edit"},
                    "options": [{"optionId": "allow_once", "name": "Allow", "kind": "allow_once"}],
                }
            }
        ],
        result={"stopReason": "end_turn", "usage": {}},
    )
    ms = create_member(
        _launch(tmp_path, approval=broken),
        gemini_root=tmp_path / "gemini",
        command=fake.command(),
    )
    assert isinstance(ms.driver, AgyDriver)
    try:
        session = await ms.driver.open(ms.spec)
        await ms.driver.send(session, TurnInput(text="edit"))
        await collect(ms.driver, session, is_terminal)
        answers = [m for m in fake.received() if "result" in m]
        assert answers[0]["result"] == {"outcome": {"outcome": "cancelled"}}
    finally:
        await ms.driver.aclose()


async def test_permission_callback_cancellation_refuses_and_propagates(tmp_path: Path) -> None:
    async def cancelling(_prompt: ApprovalPrompt) -> str:
        raise asyncio.CancelledError

    fake = FakeAgy(tmp_path)
    fake.add_prompt(
        updates=[
            {
                "$permission_request": {
                    "sessionId": "$SID",
                    "toolCall": {"name": "run_command", "kind": "execute"},
                    "options": [
                        {"optionId": "allow", "name": "Allow", "kind": "allow_once"},
                        {"optionId": "deny", "name": "Deny", "kind": "reject_once"},
                    ],
                }
            }
        ],
        result={"stopReason": "end_turn", "usage": {}},
    )
    ms = create_member(
        _launch(tmp_path, approval=cancelling),
        gemini_root=tmp_path / "gemini",
        command=fake.command(),
    )
    assert isinstance(ms.driver, AgyDriver)
    try:
        session = await ms.driver.open(ms.spec)
        await ms.driver.send(session, TurnInput(text="run"))
        await collect(ms.driver, session, is_terminal)
        answers = [m for m in fake.received() if "result" in m]
        assert answers[0]["result"] == {"outcome": {"outcome": "selected", "optionId": "deny"}}
    finally:
        await ms.driver.aclose()


async def test_steer_returns_false_and_writes_nothing(tmp_path: Path) -> None:
    fake = FakeAgy(tmp_path)
    ms = create_member(_launch(tmp_path), gemini_root=tmp_path / "gemini", command=fake.command())
    assert isinstance(ms.driver, AgyDriver)
    try:
        session = await ms.driver.open(ms.spec)
        turn = await ms.driver.send(session, TurnInput(text="one"))
        await collect(ms.driver, session, is_terminal)
        before = len(fake.received())
        assert await ms.driver.steer(session, turn, TurnInput(text="extra")) is False
        assert len(fake.received()) == before
    finally:
        await ms.driver.aclose()


async def test_interrupt_emits_terminal_event_only_after_cancel_settles(tmp_path: Path) -> None:
    cc = fixture("cancel_continue")
    fake = FakeAgy(tmp_path)
    fake.add_prompt(
        contains="slow",
        updates=cc["cancelled_turn"]["updates"],
        wait_cancel=True,
        cancel_result=cc["cancelled_turn"]["cancel_result"],
    )
    fake.add_prompt(contains="next", **cc["next_turn"])
    ms = create_member(_launch(tmp_path), gemini_root=tmp_path / "gemini", command=fake.command())
    assert isinstance(ms.driver, AgyDriver)
    try:
        session = await ms.driver.open(ms.spec)
        pid = ms.driver.process_pid(session)
        assert pid is not None
        turn = await ms.driver.send(session, TurnInput(text="slow"))
        await collect(ms.driver, session, lambda e: isinstance(e, Progress))
        await ms.driver.interrupt(session, turn)
        events = await collect(ms.driver, session, is_terminal)
        assert isinstance(events[-1], ErrorEvent)
        assert events[-1].turn == turn
        assert ms.driver.process_pid(session) == pid

        next_turn = await ms.driver.send(session, TurnInput(text="next"))
        next_events = await collect(ms.driver, session, is_terminal)
        assert isinstance(next_events[-1], TurnCompleted)
        assert next_events[-1].turn == next_turn
    finally:
        await ms.driver.aclose()


async def test_interrupt_timeout_kills_process_and_emits_terminal_event(tmp_path: Path) -> None:
    fake = FakeAgy(tmp_path)
    fake.add_prompt(contains="stuck", updates=[], hang=True)
    ms = create_member(
        _launch(tmp_path),
        gemini_root=tmp_path / "gemini",
        command=fake.command(),
        shutdown_grace=0.4,
    )
    assert isinstance(ms.driver, AgyDriver)
    try:
        session = await ms.driver.open(ms.spec)
        pid = ms.driver.process_pid(session)
        assert pid is not None
        turn = await ms.driver.send(session, TurnInput(text="stuck"))
        await ms.driver.interrupt(session, turn)
        assert ms.driver.process_pid(session) is None
        await poll_until(lambda: not pid_alive(pid))
        events = await collect(ms.driver, session, is_terminal)
        assert isinstance(events[-1], ErrorEvent)
        assert events[-1].turn == turn
    finally:
        await ms.driver.aclose()


@pytest.mark.parametrize(
    ("rpc_code", "expected_delivery"),
    [(-32602, Delivery.REFUSED), (-32603, Delivery.UNKNOWN)],
)
async def test_prompt_rpc_error_sets_input_rejected_only_for_invalid_params(
    tmp_path: Path,
    rpc_code: int,
    expected_delivery: Delivery,
) -> None:
    fake = FakeAgy(tmp_path)
    fake.add_prompt(error={"code": rpc_code, "message": "bad input"})
    ms = create_member(
        _launch(tmp_path),
        gemini_root=tmp_path / "gemini",
        command=fake.command(),
        clock=ManualClock(),
    )
    assert isinstance(ms.driver, AgyDriver)
    try:
        session = await ms.driver.open(ms.spec)
        turn = await ms.driver.send(session, TurnInput(text="hi"))
        events = await collect(ms.driver, session, is_terminal)
        err = events[-1]
        assert isinstance(err, ErrorEvent)
        assert err.turn == turn
        assert isinstance(err.error, ExecutionError)
        assert err.error.input_rejected is (rpc_code == -32602)
        assert delivery_of(Vendor.AGY, err) is expected_delivery
    finally:
        await ms.driver.aclose()


async def test_permission_rejects_mismatched_session_id_and_allows_omitted_session_id(
    tmp_path: Path,
) -> None:
    seen_prompts: list[ApprovalPrompt] = []

    async def approval(prompt: ApprovalPrompt) -> str:
        seen_prompts.append(prompt)
        return "allow_once"

    options = [
        {"optionId": "allow_once", "name": "Allow once", "kind": "allow_once"},
        {"optionId": "deny", "name": "Deny", "kind": "reject_once"},
    ]
    fake = FakeAgy(tmp_path)
    fake.add_prompt(
        updates=[
            {
                "$permission_request": {
                    "sessionId": "other-session-id",
                    "toolCall": {
                        "name": "run_command",
                        "kind": "execute",
                        "rawInput": {"CommandLine": "echo wrong-session"},
                    },
                    "options": options,
                }
            },
            {
                "$permission_request": {
                    "toolCall": {
                        "name": "run_command",
                        "kind": "execute",
                        "rawInput": {"CommandLine": "git status"},
                    },
                    "options": options,
                }
            },
        ],
        result={"stopReason": "end_turn", "usage": {}},
    )
    ms = create_member(
        _launch(tmp_path, approval=approval),
        gemini_root=tmp_path / "gemini",
        command=fake.command(),
    )
    assert isinstance(ms.driver, AgyDriver)
    try:
        session = await ms.driver.open(ms.spec)
        await ms.driver.send(session, TurnInput(text="check"))
        await collect(ms.driver, session, is_terminal)
        answers = [m for m in fake.received() if "result" in m]
        assert answers[0]["result"] == {"outcome": {"outcome": "selected", "optionId": "deny"}}
        assert answers[1]["result"] == {
            "outcome": {"outcome": "selected", "optionId": "allow_once"}
        }
        assert len(seen_prompts) == 1
        assert seen_prompts[0].detail == "git status"
    finally:
        await ms.driver.aclose()
