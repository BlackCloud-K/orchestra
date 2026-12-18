"""T-083: the Codex driver as the host of a chat brain: the thread settings that make Codex ask
the kernel, and the answers to its approval requests (fake app-server, no real CLI)."""

import asyncio
from collections.abc import Mapping
from pathlib import Path
from typing import Any

from codex_support import THREAD, TURN, FakeCodex, collect, fixture, note, running
from orchestra.drivers.base import ErrorEvent, SessionSpec, TurnCompleted, TurnInput
from orchestra.drivers.codex import CodexDriver
from orchestra.drivers.codex.approvals import (
    COMMAND_APPROVAL,
    FILE_CHANGE_APPROVAL,
    ApprovalVerdict,
)

COMMAND = "item/commandExecution/requestApproval"
BRAIN_ARGS = {"brain": True}


def spec(tmp_path: Path) -> SessionSpec:
    return SessionSpec.model_validate(
        {"task": "T-0000", "model": "gpt-6.2-sol", "worktree": tmp_path, "effort": "medium"}
    )


def ask(request_id: int, method: str = COMMAND, **params: Any) -> dict[str, Any]:
    body = {"threadId": THREAD, "turnId": TURN, "itemId": f"item-{request_id}", **params}
    return {"id": request_id, "method": method, "params": body}


def completed() -> dict[str, Any]:
    return note(
        "turn/completed",
        threadId=THREAD,
        turn={"id": TURN, "status": "completed", "items": []},
    )


def replies(fake: FakeCodex, request_id: int) -> list[dict[str, Any]]:
    return [m for m in fake.received() if m.get("id") == request_id and "method" not in m]


async def wait_for_reply(fake: FakeCodex, request_id: int) -> dict[str, Any]:
    for _ in range(400):
        found = replies(fake, request_id)
        if found:
            return found[0]
        await asyncio.sleep(0.05)
    raise AssertionError(f"request {request_id} was never answered")


def scenario(fake: FakeCodex, *, before: list[dict[str, Any]], after: list[dict[str, Any]]) -> None:
    data = fixture("normal_turn")
    fake.add("thread/start", result=data["thread_start_result"])
    fake.add("thread/resume", result=data["thread_start_result"])
    fake.add("turn/steer", result={"turnId": TURN})
    fake.add("turn/interrupt", result={})
    fake.add("turn/start", result=data["turn_start_result"], before=before, after=after)


async def test_a_brain_thread_asks_the_kernel_on_start_and_on_resume(tmp_path: Path) -> None:
    fake = FakeCodex(tmp_path)
    fake.standard()
    async with running(fake, **BRAIN_ARGS) as driver:
        await driver.open(spec(tmp_path))
        (start,) = fake.requests("thread/start")
    wanted = {
        "approvalPolicy": "untrusted",
        "approvalsReviewer": "user",
        "sandbox": "danger-full-access",
    }
    assert {k: start["params"][k] for k in wanted} == wanted

    again = FakeCodex(tmp_path / "again")
    (tmp_path / "again").mkdir()
    again.standard()
    async with running(again, **BRAIN_ARGS) as driver:
        await driver.resume(THREAD, spec(tmp_path))
        (resume,) = again.requests("thread/resume")
    assert {k: resume["params"][k] for k in wanted} == wanted


async def test_a_restarted_server_resumes_the_brain_thread_with_the_same_settings(
    tmp_path: Path,
) -> None:
    fake = FakeCodex(tmp_path)
    fake.standard()
    async with running(fake, **BRAIN_ARGS) as driver:
        await driver.open(spec(tmp_path))
        server = driver._server  # pyright: ignore[reportPrivateUsage]
        assert server is not None
        await server.kill()
        await driver.read_quota()  # the next call boots a new server and resumes the thread
        resumed = fake.requests("thread/resume", instance=1)
    assert resumed and resumed[0]["params"]["approvalPolicy"] == "untrusted"
    assert resumed[0]["params"]["approvalsReviewer"] == "user"
    assert resumed[0]["params"]["sandbox"] == "danger-full-access"


async def test_a_worker_thread_keeps_its_settings(tmp_path: Path) -> None:
    fake = FakeCodex(tmp_path)
    fake.standard()
    async with running(fake) as driver:
        await driver.open(spec(tmp_path))
        (start,) = fake.requests("thread/start")
    assert start["params"]["approvalPolicy"] == "never"
    assert start["params"]["sandbox"] == "workspace-write"
    assert "approvalsReviewer" not in start["params"]


async def run_turn(driver: CodexDriver, tmp_path: Path) -> Any:
    session = await driver.open(spec(tmp_path))
    await driver.send(session, TurnInput(text="go"))
    return session


async def test_allow_answers_accept_and_nothing_else(tmp_path: Path) -> None:
    fake = FakeCodex(tmp_path)
    scenario(fake, before=[ask(900, command="git status")], after=[completed()])
    seen: list[tuple[str, str]] = []

    async def handler(
        thread: str, method: str, params: Mapping[str, Any], item: Mapping[str, Any] | None
    ) -> ApprovalVerdict:
        seen.append((thread, method))
        assert item is None and params["itemId"] == "item-900"
        return ApprovalVerdict(allow=True)

    async with running(fake, **BRAIN_ARGS) as driver:
        driver.set_approval_handler(handler)
        session = await run_turn(driver, tmp_path)
        reply = await wait_for_reply(fake, 900)
        await collect(driver, session, lambda e: isinstance(e, TurnCompleted))
    assert reply["result"] == {"decision": "accept"}
    assert seen == [(THREAD, COMMAND_APPROVAL)]
    assert fake.requests("turn/steer") == []


async def test_decline_is_followed_by_a_steer_with_the_note(tmp_path: Path) -> None:
    fake = FakeCodex(tmp_path)
    scenario(fake, before=[ask(901, command="git push")], after=[completed()])
    told: list[bool] = []

    async def handler(*_args: Any) -> ApprovalVerdict:
        return ApprovalVerdict(allow=False, note="[内核] 用户拒绝", steered=told.append)

    async with running(fake, **BRAIN_ARGS) as driver:
        driver.set_approval_handler(handler)
        await run_turn(driver, tmp_path)
        reply = await wait_for_reply(fake, 901)
        for _ in range(200):
            if told:
                break
            await asyncio.sleep(0.05)
    assert reply["result"] == {"decision": "decline"}
    (steer,) = fake.requests("turn/steer")
    assert steer["params"]["expectedTurnId"] == TURN
    assert steer["params"]["input"] == [{"type": "text", "text": "[内核] 用户拒绝"}]
    assert told == [True]
    order = [m.get("method") or "reply" for m in fake.received()]
    assert order.index("turn/steer") > order.index("reply")  # the decision goes first


async def test_a_steer_that_fails_is_reported_to_the_caller(tmp_path: Path) -> None:
    fake = FakeCodex(tmp_path)
    data = fixture("normal_turn")
    fake.add("thread/start", result=data["thread_start_result"])
    fake.add("turn/steer", error={"code": -32600, "message": "no active turn"})
    fake.add("turn/start", result=data["turn_start_result"], before=[ask(902, command="rm -rf x")])
    told: list[bool] = []

    async def handler(*_args: Any) -> ApprovalVerdict:
        return ApprovalVerdict(allow=False, note="no", steered=told.append)

    async with running(fake, **BRAIN_ARGS) as driver:
        driver.set_approval_handler(handler)
        await run_turn(driver, tmp_path)
        await wait_for_reply(fake, 902)
        for _ in range(200):
            if told:
                break
            await asyncio.sleep(0.05)
    assert told == [False]


async def test_a_file_change_request_gets_the_paths_of_its_item(tmp_path: Path) -> None:
    started = note(
        "item/started",
        threadId=THREAD,
        turnId=TURN,
        item={
            "type": "fileChange",
            "id": "item-903",
            "changes": [{"path": "C:/elsewhere/a.txt", "kind": {"type": "add"}, "diff": ""}],
        },
    )
    fake = FakeCodex(tmp_path)
    scenario(fake, before=[started, ask(903, FILE_CHANGE_APPROVAL)], after=[completed()])
    items: list[Any] = []

    async def handler(
        _thread: str, _method: str, _params: Mapping[str, Any], item: Mapping[str, Any] | None
    ) -> ApprovalVerdict:
        items.append(item)
        return ApprovalVerdict(allow=False)

    async with running(fake, **BRAIN_ARGS) as driver:
        driver.set_approval_handler(handler)
        await run_turn(driver, tmp_path)
        reply = await wait_for_reply(fake, 903)
    assert reply["result"] == {"decision": "decline"}
    assert items[0]["changes"][0]["path"] == "C:/elsewhere/a.txt"


async def test_a_waiting_approval_does_not_block_the_read_loop(tmp_path: Path) -> None:
    fake = FakeCodex(tmp_path)
    progress = note("item/agentMessage/delta", threadId=THREAD, turnId=TURN, itemId="m", delta="hi")
    scenario(fake, before=[ask(904, command="slow")], after=[progress, completed()])
    release = asyncio.Event()

    async def handler(*_args: Any) -> ApprovalVerdict:
        await release.wait()
        return ApprovalVerdict(allow=True)

    async with running(fake, **BRAIN_ARGS) as driver:
        driver.set_approval_handler(handler)
        session = await run_turn(driver, tmp_path)
        events = await collect(driver, session, lambda e: isinstance(e, TurnCompleted))
        assert replies(fake, 904) == []  # still waiting, yet the turn's events came through
        release.set()
        reply = await wait_for_reply(fake, 904)
    assert any(isinstance(e, TurnCompleted) for e in events)
    assert reply["result"] == {"decision": "accept"}


async def test_every_request_is_answered_exactly_once(tmp_path: Path) -> None:
    fake = FakeCodex(tmp_path)
    scenario(
        fake,
        before=[ask(910, command="a"), ask(911, command="b"), ask(912, "item/unknown/request")],
        after=[completed()],
    )

    async def handler(*_args: Any) -> ApprovalVerdict:
        return ApprovalVerdict(allow=True)

    async with running(fake, **BRAIN_ARGS) as driver:
        driver.set_approval_handler(handler)
        session = await run_turn(driver, tmp_path)
        for request_id in (910, 911, 912):
            await wait_for_reply(fake, request_id)
        await collect(driver, session, lambda e: isinstance(e, TurnCompleted))
        await asyncio.sleep(0.2)
    for request_id in (910, 911):
        assert len(replies(fake, request_id)) == 1
    (unknown,) = replies(fake, 912)
    assert unknown["error"]["code"] == -32601


async def test_without_a_handler_every_approval_is_declined(tmp_path: Path) -> None:
    fake = FakeCodex(tmp_path)
    scenario(fake, before=[ask(920, command="x")], after=[completed()])
    async with running(fake, **BRAIN_ARGS) as driver:
        await run_turn(driver, tmp_path)
        reply = await wait_for_reply(fake, 920)
    assert reply["result"] == {"decision": "decline"}


async def test_an_interrupt_declines_what_is_open_before_it_interrupts(tmp_path: Path) -> None:
    fake = FakeCodex(tmp_path)
    scenario(fake, before=[ask(930, command="wait")], after=[])
    cancelled: list[bool] = []

    async def handler(*_args: Any) -> ApprovalVerdict:
        try:
            await asyncio.Event().wait()
        except asyncio.CancelledError:
            cancelled.append(True)
            raise
        return ApprovalVerdict(allow=True)

    async with running(fake, **BRAIN_ARGS) as driver:
        driver.set_approval_handler(handler)
        session = await driver.open(spec(tmp_path))
        turn = await driver.send(session, TurnInput(text="go"))
        await asyncio.sleep(0.5)  # the request is open
        await driver.interrupt(session, turn)
        reply = await wait_for_reply(fake, 930)
    assert reply["result"] == {"decision": "decline"}
    order = [m.get("method") or f"reply-{m.get('id')}" for m in fake.received()]
    assert order.index("reply-930") < order.index("turn/interrupt")
    assert cancelled == [True]
    assert len(replies(fake, 930)) == 1


async def test_a_process_that_exits_releases_the_open_requests(tmp_path: Path) -> None:
    fake = FakeCodex(tmp_path)
    data = fixture("normal_turn")
    fake.add("thread/start", result=data["thread_start_result"])
    fake.add("turn/start", result=data["turn_start_result"], before=[ask(940)], exit=True)
    cancelled: list[bool] = []

    async def handler(*_args: Any) -> ApprovalVerdict:
        try:
            await asyncio.Event().wait()
        except asyncio.CancelledError:
            cancelled.append(True)
            raise
        return ApprovalVerdict(allow=True)

    async with running(fake, **BRAIN_ARGS) as driver:
        driver.set_approval_handler(handler)
        session = await run_turn(driver, tmp_path)
        await collect(driver, session, lambda e: isinstance(e, ErrorEvent))
        for _ in range(100):
            if cancelled:
                break
            await asyncio.sleep(0.05)
    assert cancelled == [True]


async def test_an_executor_driver_still_refuses_approval_requests(tmp_path: Path) -> None:
    fake = FakeCodex(tmp_path)
    scenario(fake, before=[ask(950, command="x")], after=[])
    async with running(fake) as driver:
        await run_turn(driver, tmp_path)
        reply = await wait_for_reply(fake, 950)
    assert reply["error"]["code"] == -32601
