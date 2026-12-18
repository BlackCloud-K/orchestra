"""T-132 (W4a): Claude as a console member: spec, flags, environment, MCP and approvals."""

import asyncio
import contextlib
import json
from collections.abc import AsyncGenerator
from pathlib import Path
from typing import Any

import pytest

from claude_support import FakeClaude, await_until, collect, make_spec, running
from orchestra.drivers.base import (
    ErrorEvent,
    ExecutionError,
    Progress,
    SessionSpec,
    ToolStep,
    TurnCompleted,
    TurnInput,
)
from orchestra.drivers.claude import ClaudeDriver, KernelMcpServer
from orchestra.drivers.claude.driver import ClaudeSteerUnconfirmedError
from orchestra.drivers.claude.member import (
    ALLOW_ONCE,
    DENY,
    ClaudeMemberConfig,
    create_member,
    prompt_for,
)
from orchestra.drivers.member import Delivery, MemberApproval, delivery_of
from orchestra.kernel.clock import ManualClock
from orchestra.kernel.console.ports import MemberLaunch
from orchestra.schemas.common import Vendor
from orchestra.schemas.console import ApprovalKind, ApprovalPrompt
from process_support import force_kill, pid_alive

MEMBER = "C-0001.m1"
SID = "00000000-0000-4000-8000-0000000000aa"


async def refuse_all(prompt: ApprovalPrompt) -> str:
    return prompt.refusal


def launch(approval: MemberApproval = refuse_all, **kwargs: Any) -> MemberLaunch:
    values: dict[str, Any] = {
        "vendor": Vendor.CLAUDE,
        "member": MEMBER,
        "cwd": Path.cwd(),
        "model": None,
        "effort": None,
        "approval": approval,
    }
    return MemberLaunch(**{**values, **kwargs})


def tool_request(rid: str = "req-1", name: str = "Bash", **tool_input: Any) -> dict[str, Any]:
    return {
        "type": "control_request",
        "request_id": rid,
        "request": {
            "subtype": "can_use_tool",
            "tool_name": name,
            "input": tool_input or {"command": "git push"},
        },
    }


@contextlib.asynccontextmanager
async def member(
    fake: FakeClaude, tmp_path: Path, answer: MemberApproval = refuse_all, **config: Any
) -> AsyncGenerator[tuple[ClaudeDriver, SessionSpec]]:
    cfg = ClaudeMemberConfig(
        command=fake.command(),
        runtime_dir=tmp_path / "runtime",
        environ=config.pop("environ", {}),
        clock=ManualClock(),
        request_timeout=10.0,
        interrupt_timeout=3.0,
        shutdown_grace=3.0,
        **config,
    )
    made = create_member(launch(answer, cwd=tmp_path), cfg)
    assert isinstance(made.driver, ClaudeDriver)
    try:
        yield made.driver, made.spec
    finally:
        try:
            await asyncio.wait_for(made.driver.aclose(), 20)
        finally:
            for pid in fake.pids():
                force_kill(pid)


def responses(fake: FakeClaude) -> list[dict[str, Any]]:
    return [m for m in fake.received() if m.get("type") == "control_response"]


async def answered(fake: FakeClaude, count: int = 1) -> list[dict[str, Any]]:
    assert await await_until(lambda: len(responses(fake)) >= count)
    return responses(fake)


def decision(reply: dict[str, Any]) -> dict[str, Any]:
    inner = reply["response"]
    assert inner["subtype"] == "success"
    body: dict[str, Any] = inner["response"]
    return body


# ------------------------------------------------------------------ spec, flags, environment


def test_spec_names_the_member_directory_and_the_cleaned_environment(tmp_path: Path) -> None:
    environ = {
        "PATH": "p",
        "MY_TOOL_KEY": "k",
        "CLAUDECODE": "1",
        "CLAUDE_CODE_SESSION_ID": "s",
        "ORCHESTRA_TASK_TOKEN": "t",
        "ORCHESTRA_DELEGATED": "1",
    }
    made = create_member(
        launch(cwd=tmp_path, model="sonnet", effort="high"),
        ClaudeMemberConfig(environ=environ),
    )
    spec = made.spec
    assert (spec.task, spec.worktree) == (MEMBER, tmp_path)
    assert (spec.model, spec.effort) == ("sonnet", "high")
    assert dict(spec.env) == {"PATH": "p", "MY_TOOL_KEY": "k"}
    assert not spec.bare and not spec.instructions


def test_no_model_means_the_users_own_default(tmp_path: Path) -> None:
    made = create_member(launch(cwd=tmp_path), ClaudeMemberConfig(environ={}))
    assert made.spec.model == ""


def test_another_vendor_is_refused_with_a_hint(tmp_path: Path) -> None:
    with pytest.raises(ValueError, match="factory of that vendor"):
        create_member(launch(vendor=Vendor.CODEX, cwd=tmp_path), ClaudeMemberConfig())


async def test_flags_keep_the_users_permissions_and_settings(tmp_path: Path) -> None:
    fake = FakeClaude(tmp_path)
    async with member(fake, tmp_path) as (driver, spec):
        await driver.open(spec)
        argv = fake.argvs()[0]
    for absent in (
        "--dangerously-skip-permissions",
        "--permission-mode",
        "--strict-mcp-config",
        "--setting-sources",
        "--disable-slash-commands",
        "--settings",
        "--permission-prompts",
        "--model",
        "--add-dir",
        "--allowedTools",
        "--disallowedTools",
    ):
        assert absent not in argv
    assert argv[argv.index("--permission-prompt-tool") + 1] == "stdio"
    assert "--session-id" in argv
    assert "--include-partial-messages" in argv


async def test_native_resume_keeps_every_flag(tmp_path: Path) -> None:
    fake = FakeClaude(tmp_path)
    async with member(fake, tmp_path) as (driver, spec):
        await driver.resume(SID, spec)
        argv = fake.argvs()[0]
    assert argv[argv.index("--resume") + 1] == SID
    assert "--include-partial-messages" in argv
    assert argv[argv.index("--permission-prompt-tool") + 1] == "stdio"
    assert "--dangerously-skip-permissions" not in argv


async def test_the_process_does_not_see_orchestra_marks(tmp_path: Path) -> None:
    fake = FakeClaude(tmp_path)
    environ = {"ORCHESTRA_TASK_TOKEN": "t", "ORCHESTRA_DELEGATED": "1", "SENTINEL_KEEP": "1"}
    async with member(fake, tmp_path, environ=environ) as (driver, spec):
        await driver.open(spec)
        seen = fake.envs()[0]
    assert seen.get("SENTINEL_KEEP") == "1"
    assert not any(name.startswith("ORCHESTRA_") for name in seen)


def mcp_servers(fake: FakeClaude, runtime: Path) -> dict[str, Any]:
    argv = fake.argvs()[0]
    path = Path(argv[argv.index("--mcp-config") + 1])
    assert path.is_relative_to(runtime)
    data: dict[str, Any] = json.loads(path.read_text(encoding="utf-8"))
    servers: dict[str, Any] = data["mcpServers"]
    return servers


async def test_no_personal_entry_given_means_nothing_is_injected(tmp_path: Path) -> None:
    fake = FakeClaude(tmp_path)
    async with member(fake, tmp_path) as (driver, spec):
        await driver.open(spec)
        assert mcp_servers(fake, tmp_path / "runtime") == {}


async def test_the_personal_orchestra_is_the_only_server_added(tmp_path: Path) -> None:
    fake = FakeClaude(tmp_path)
    personal = KernelMcpServer(name="orchestra", command="orchestra", args=("mcp",))
    async with member(fake, tmp_path, personal_mcp=personal) as (driver, spec):
        await driver.open(spec)
        servers = mcp_servers(fake, tmp_path / "runtime")
    assert list(servers) == ["orchestra"]
    assert servers["orchestra"]["args"] == ["mcp"]


async def test_a_resumed_member_gets_the_same_personal_entry(tmp_path: Path) -> None:
    fake = FakeClaude(tmp_path)
    personal = KernelMcpServer(
        name="orchestra",
        command="orchestra",
        args=("mcp", "--personal", "--harness", "claude", "--state-dir", "S"),
    )
    async with member(fake, tmp_path, personal_mcp=personal) as (driver, spec):
        await driver.resume(SID, spec)
        servers = mcp_servers(fake, tmp_path / "runtime")
    assert "--resume" in fake.argvs()[0]
    assert list(servers) == ["orchestra"]
    assert servers["orchestra"]["args"] == list(personal.args)


def test_only_the_personal_entry_may_be_injected(tmp_path: Path) -> None:
    other = KernelMcpServer(name="orchestra-brain", command="orchestra")
    with pytest.raises(ValueError, match="personal 'orchestra'"):
        create_member(launch(cwd=tmp_path), ClaudeMemberConfig(personal_mcp=other))


# ------------------------------------------------------------------ the mcp approval route


def approval_server(_launch: MemberLaunch) -> KernelMcpServer:
    return KernelMcpServer(
        name="orchestra-approval",
        command="python",
        args=("-m", "orchestra.mcp.approval"),
        env={"TICKET": "x"},
    )


async def test_mcp_route_adds_only_the_approval_server_and_its_tool(tmp_path: Path) -> None:
    fake = FakeClaude(tmp_path)
    personal = KernelMcpServer(name="orchestra", command="orchestra", args=("mcp",))
    async with member(
        fake, tmp_path, approval="mcp", approval_mcp=approval_server, personal_mcp=personal
    ) as (driver, spec):
        await driver.open(spec)
        argv = fake.argvs()[0]
        servers = mcp_servers(fake, tmp_path / "runtime")
    assert set(servers) == {"orchestra", "orchestra-approval"}
    assert servers["orchestra-approval"]["env"] == {"TICKET": "x"}
    assert argv[argv.index("--permission-prompts") + 1] == "host"
    tool = argv[argv.index("--permission-prompt-tool") + 1]
    assert tool == "mcp__orchestra_approval__permission_prompt"
    assert "--dangerously-skip-permissions" not in argv
    assert "--strict-mcp-config" not in argv


def test_mcp_route_needs_the_w7_server(tmp_path: Path) -> None:
    with pytest.raises(ValueError, match="approval_mcp"):
        create_member(launch(cwd=tmp_path), ClaudeMemberConfig(approval="mcp"))


def test_the_approval_server_cannot_take_the_personal_name(tmp_path: Path) -> None:
    def clash(_launch: MemberLaunch) -> KernelMcpServer:
        return KernelMcpServer(name="Orchestra", command="x")

    config = ClaudeMemberConfig(approval="mcp", approval_mcp=clash)
    with pytest.raises(ValueError, match="own name"):
        create_member(launch(cwd=tmp_path), config)


# ------------------------------------------------------------------ approvals over stdio


def test_prompts_describe_the_call_and_always_offer_a_refusal() -> None:
    bash = prompt_for("Bash", {"command": "git push"})
    assert (bash.kind, bash.detail) == (ApprovalKind.COMMAND, "git push")
    edit = prompt_for("Edit", {"file_path": "a.py"})
    assert (edit.kind, edit.detail) == (ApprovalKind.FILE, "a.py")
    assert prompt_for("mcp__x__y", {"a": 1}).kind is ApprovalKind.MCP
    other = prompt_for("WebFetch", {"url": "u" * 9000})
    assert other.kind is ApprovalKind.OTHER and len(other.detail) <= 4000
    for prompt in (bash, edit, other):
        assert [(o.id, o.allow) for o in prompt.options] == [(ALLOW_ONCE, True), (DENY, False)]


async def ask_once(
    fake: FakeClaude, tmp_path: Path, approval: MemberApproval, **config: Any
) -> dict[str, Any]:
    fake.add("user", emit=[tool_request()])
    async with member(fake, tmp_path, approval, **config) as (driver, spec):
        session = await driver.open(spec)
        await driver.send(session, TurnInput(text="go"))
        (reply,) = await answered(fake)
    assert reply["response"]["request_id"] == "req-1"
    return decision(reply)


async def test_an_allowed_call_is_answered_allow_with_its_input(tmp_path: Path) -> None:
    seen: list[ApprovalPrompt] = []

    async def allow(prompt: ApprovalPrompt) -> str:
        seen.append(prompt)
        return ALLOW_ONCE

    body = await ask_once(FakeClaude(tmp_path), tmp_path, allow)
    assert body == {"behavior": "allow", "updatedInput": {"command": "git push"}}
    assert [p.detail for p in seen] == ["git push"]


async def test_a_refused_call_is_answered_deny(tmp_path: Path) -> None:
    body = await ask_once(FakeClaude(tmp_path), tmp_path, refuse_all)
    assert body["behavior"] == "deny" and body["message"]


@pytest.mark.parametrize("failure", ["raises", "unknown_option"])
async def test_a_failing_callback_or_a_bad_answer_is_a_refusal(
    tmp_path: Path, failure: str
) -> None:
    async def broken(_prompt: ApprovalPrompt) -> str:
        if failure == "raises":
            raise RuntimeError("broker is gone")
        return "allow_forever"

    body = await ask_once(FakeClaude(tmp_path), tmp_path, broken)
    assert body["behavior"] == "deny"


async def test_no_answer_in_time_is_a_refusal(tmp_path: Path) -> None:
    async def silent(_prompt: ApprovalPrompt) -> str:
        await asyncio.Event().wait()
        return ALLOW_ONCE

    body = await ask_once(FakeClaude(tmp_path), tmp_path, silent, approval_timeout=0.2)
    assert body["behavior"] == "deny"


async def test_a_withdrawn_request_cancels_the_question_and_sends_no_answer(
    tmp_path: Path,
) -> None:
    started, cancelled = asyncio.Event(), asyncio.Event()

    async def waiting(_prompt: ApprovalPrompt) -> str:
        started.set()
        try:
            await asyncio.Event().wait()
        except asyncio.CancelledError:
            cancelled.set()
            raise
        return ALLOW_ONCE

    withdraw = {"type": "control_cancel_request", "request_id": "req-1"}
    fake = FakeClaude(tmp_path)
    fake.add("user", emit=[tool_request()])
    fake.add("control", subtype="interrupt", emit=[withdraw])
    async with member(fake, tmp_path, waiting) as (driver, spec):
        session = await driver.open(spec)
        turn = await driver.send(session, TurnInput(text="go"))
        await asyncio.wait_for(started.wait(), 20)
        interrupt = asyncio.create_task(driver.interrupt(session, turn))
        await asyncio.wait_for(cancelled.wait(), 20)
        interrupt.cancel()
        await asyncio.gather(interrupt, return_exceptions=True)
    assert responses(fake) == []


async def test_two_questions_are_answered_independently(tmp_path: Path) -> None:
    gate = asyncio.Event()

    async def by_command(prompt: ApprovalPrompt) -> str:
        if prompt.detail == "slow":
            await gate.wait()
        return ALLOW_ONCE if prompt.detail == "fast" else prompt.refusal

    fake = FakeClaude(tmp_path)
    fake.add(
        "user",
        emit=[tool_request("r-slow", command="slow"), tool_request("r-fast", command="fast")],
    )
    async with member(fake, tmp_path, by_command) as (driver, spec):
        session = await driver.open(spec)
        await driver.send(session, TurnInput(text="go"))
        (first,) = await answered(fake)
        assert first["response"]["request_id"] == "r-fast"
        gate.set()
        _first, second = await answered(fake, 2)
    assert second["response"]["request_id"] == "r-slow"
    assert decision(second)["behavior"] == "deny"


# ------------------------------------------------------------------ turns and resume


def is_terminal(event: object) -> bool:
    return isinstance(event, TurnCompleted | ErrorEvent)


async def test_a_resumed_member_whose_session_is_gone_reports_resume_failed(
    tmp_path: Path,
) -> None:
    failure: dict[str, Any] = {
        "type": "result",
        "subtype": "error_during_execution",
        "is_error": True,
        "num_turns": 0,
        "result": "",
        "session_id": "new-id",
        "usage": {},
    }
    fake = FakeClaude(tmp_path)
    fake.add("user", emit=[failure])
    async with member(fake, tmp_path) as (driver, spec):
        session = await driver.resume(SID, spec)
        await driver.send(session, TurnInput(text="hi"))
        events = await collect(driver, session, is_terminal)
    error = events[-1]
    assert isinstance(error, ErrorEvent) and isinstance(error.error, ExecutionError)
    assert error.error.resume_failed
    assert delivery_of(Vendor.CLAUDE, error) is Delivery.REFUSED


async def test_stop_interrupts_the_turn_and_close_ends_the_process(tmp_path: Path) -> None:
    ok = {"type": "control_response", "response": {"subtype": "success", "request_id": "$REQ"}}
    fake = FakeClaude(tmp_path)
    fake.add("control", subtype="interrupt", emit=[ok])
    async with member(fake, tmp_path) as (driver, spec):
        session = await driver.open(spec)
        turn = await driver.send(session, TurnInput(text="go"))
        await driver.interrupt(session, turn)
        await driver.close(session)
    assert fake.controls("interrupt")


def stream_delta(text: str, *, parent: str | None = None) -> dict[str, Any]:
    return {
        "type": "stream_event",
        "event": {
            "type": "content_block_delta",
            "index": 0,
            "delta": {"type": "text_delta", "text": text},
        },
        "parent_tool_use_id": parent,
    }


def assistant_text(text: str) -> dict[str, Any]:
    return {"type": "assistant", "message": {"content": [{"type": "text", "text": text}]}}


def turn_result(text: str) -> dict[str, Any]:
    return {"type": "result", "subtype": "success", "result": text}


async def test_member_streams_before_result_and_skips_repeated_text(tmp_path: Path) -> None:
    fake = FakeClaude(tmp_path)
    fake.add(
        "user",
        contains="first",
        emit=[stream_delta("subagent", parent="tool"), stream_delta("one")],
    )
    fake.add(
        "user",
        contains="follow",
        emit=[
            stream_delta(" two"),
            assistant_text("one two"),
            {
                "type": "assistant",
                "message": {
                    "content": [{"type": "tool_use", "name": "Read", "input": {"file_path": "a"}}]
                },
            },
            assistant_text("after tool"),
            turn_result("complete result"),
        ],
    )
    async with member(fake, tmp_path, steer_receipt_timeout=0.2) as (driver, spec):
        session = await driver.open(spec)
        turn = await driver.send(session, TurnInput(text="first"))
        before_result = await collect(driver, session, lambda event: isinstance(event, Progress), 3)
        assert delivery_of(Vendor.CLAUDE, before_result[-1]) is Delivery.ACCEPTED
        assert isinstance(before_result[-1], Progress) and before_result[-1].text == "one"
        # This fake CLI sends no command_lifecycle receipt (an older CLI): written, unconfirmed.
        with pytest.raises(ClaudeSteerUnconfirmedError):
            await driver.steer(session, turn, TurnInput(text="follow"))
        rest = await collect(driver, session, is_terminal)

    assert [event.text for event in rest if isinstance(event, Progress)] == [" two", "after tool"]
    assert [event.name for event in rest if isinstance(event, ToolStep)] == ["Read"]
    done = rest[-1]
    assert isinstance(done, TurnCompleted) and done.text == "one two\n\nafter tool"


async def test_non_member_ignores_partial_stream_events(tmp_path: Path) -> None:
    fake = FakeClaude(tmp_path)
    fake.standard([stream_delta("one"), assistant_text("one two"), turn_result("one two")])
    async with running(fake, tmp_path) as driver:
        session = await driver.open(make_spec(tmp_path))
        await driver.send(session, TurnInput(text="first"))
        events = await collect(driver, session, is_terminal)

    assert "--include-partial-messages" not in fake.argvs()[0]
    assert [event.text for event in events if isinstance(event, Progress)] == ["one two"]


@pytest.mark.parametrize("ending", ["result", "exit", "kill"])
async def test_member_stop_reports_observed_termination(tmp_path: Path, ending: str) -> None:
    fake = FakeClaude(tmp_path)
    fake.add("user", emit=[assistant_text("partial")])
    response: dict[str, Any] = {
        "type": "control_response",
        "response": {"subtype": "success", "request_id": "$REQ"},
    }
    if ending == "result":
        fake.add("control", subtype="interrupt", emit=[response, turn_result("")])
    elif ending == "exit":
        fake.add("control", subtype="interrupt", emit=[response], exit=0)
    else:
        response["response"].update(subtype="error", error="no")
        fake.add("control", subtype="interrupt", emit=[response])

    async with member(fake, tmp_path) as (driver, spec):
        session = await driver.open(spec)
        turn = await driver.send(session, TurnInput(text="first"))
        await collect(driver, session, lambda event: isinstance(event, Progress))
        pid = driver.process_pid(session)
        assert pid is not None
        await driver.interrupt(session, turn)
        events = await collect(driver, session, is_terminal, 3)
        assert pid_alive(pid) == (ending == "result")

    assert isinstance(events[-1], ErrorEvent) and events[-1].turn == turn


async def test_member_stop_waits_for_result_after_control_ack(tmp_path: Path) -> None:
    fake = FakeClaude(tmp_path)
    finish = tmp_path / "finish-stop"
    ack = asyncio.Event()
    response = {
        "type": "control_response",
        "response": {"subtype": "success", "request_id": "$REQ"},
    }
    fake.add("user", emit=[assistant_text("partial")])
    fake.add(
        "control",
        subtype="interrupt",
        emit=[response, {"$wait_file": str(finish)}, turn_result("")],
    )

    def observe(stream: str, line: str) -> None:
        if stream == "stdout" and "control_response" in line:
            ack.set()

    async with member(fake, tmp_path) as (driver, spec):
        driver.attach_raw_sink(spec.task, observe)
        session = await driver.open(spec)
        turn = await driver.send(session, TurnInput(text="first"))
        await collect(driver, session, lambda event: isinstance(event, Progress))
        async with asyncio.TaskGroup() as tasks:
            interrupt = tasks.create_task(driver.interrupt(session, turn))
            terminal = tasks.create_task(collect(driver, session, is_terminal))
            try:
                async with asyncio.timeout(5):
                    await ack.wait()
                assert not interrupt.done()
                assert not terminal.done()
            finally:
                finish.touch()

    assert isinstance(terminal.result()[-1], ErrorEvent)
