"""T-192: a Console member's turn text holds everything the member wrote; a delegation's
holds only the final answer."""

import asyncio
from pathlib import Path

from test_claude_steer_receipts import feed, lifecycle, result, text, uuids

import claude_support as cs
import codex_support as xs
from orchestra.drivers.base import SessionSpec, TurnCompleted, TurnInput
from orchestra.drivers.member import ApprovalPrompt

TOOL: cs.Json = {
    "type": "assistant",
    "message": {"content": [{"type": "tool_use", "id": "t1", "name": "Bash", "input": {}}]},
}


async def claude_text(tmp_path: Path, *, member: bool, steer: bool = False) -> str:
    fake = cs.FakeClaude(tmp_path)
    fake.add("user", contains="slow", times=1, emit=[cs.fixture("normal_turn")["init"]])
    async with cs.running(fake, tmp_path, member_mode=member) as driver:
        session = await driver.open(cs.make_spec(tmp_path))
        turn = await driver.send(session, TurnInput(text="run slow thing"))
        first = uuids(fake, 1)[0]
        feed(driver, session, lifecycle(first, "started"))
        feed(driver, session, text("OPEN"))
        feed(driver, session, TOOL)
        feed(driver, session, text("MIDDLE"))
        if steer:
            task = asyncio.create_task(driver.steer(session, turn, TurnInput(text="more")))
            second = (await asyncio.to_thread(uuids, fake, 2))[1]
            feed(driver, session, lifecycle(second, "queued"))
            assert await task is True
            feed(driver, session, text("END1"))
            feed(driver, session, lifecycle(first, "completed"))
            feed(driver, session, result("END1"))
            feed(driver, session, lifecycle(second, "started"))
            feed(driver, session, text("ONE"))
            feed(driver, session, TOOL)
            feed(driver, session, text("TWO"))
            feed(driver, session, result("TWO"))
            feed(driver, session, lifecycle(second, "completed"))
        else:
            feed(driver, session, TOOL)
            feed(driver, session, text("END"))
            feed(driver, session, result("END"))
        events = await cs.collect(driver, session, lambda e: isinstance(e, TurnCompleted))
        done = events[-1]
        assert isinstance(done, TurnCompleted)
        return done.text


async def test_claude_member_keeps_every_text_block(tmp_path: Path) -> None:
    assert await claude_text(tmp_path, member=True) == "OPEN\n\nMIDDLE\n\nEND"


async def test_claude_delegation_keeps_only_the_final_answer(tmp_path: Path) -> None:
    assert await claude_text(tmp_path, member=False) == "END"


async def test_claude_member_steer_keeps_all_text_of_every_run(tmp_path: Path) -> None:
    got = await claude_text(tmp_path, member=True, steer=True)
    assert got == "OPEN\n\nMIDDLE\n\nEND1\n\nONE\n\nTWO"


def agent(n: int, words: str) -> xs.Json:
    return {"type": "agentMessage", "id": f"msg-{n}", "text": words}


async def codex_text(tmp_path: Path, *, member: bool) -> str:
    done = xs.note(
        "turn/completed",
        threadId=xs.THREAD,
        turn={
            "id": xs.TURN,
            "status": "completed",
            "items": [agent(1, "FIRST"), agent(2, "SECOND")],
        },
    )
    fake = xs.FakeCodex(tmp_path)
    fake.standard([done])

    async def refuse(prompt: ApprovalPrompt) -> str:
        return prompt.refusal

    kwargs = {"member_approval": refuse} if member else {}
    async with xs.running(fake, **kwargs) as driver:
        spec = SessionSpec.model_validate(
            {"task": "T-0001", "model": "gpt-6-luna", "worktree": tmp_path}
        )
        session = await driver.open(spec)
        await driver.send(session, TurnInput(text="go"))
        events = await xs.collect(driver, session, lambda e: isinstance(e, TurnCompleted))
        last = events[-1]
        assert isinstance(last, TurnCompleted)
        return last.text


async def test_codex_member_keeps_every_message(tmp_path: Path) -> None:
    assert await codex_text(tmp_path, member=True) == "FIRST\n\nSECOND"


async def test_codex_delegation_keeps_only_the_last_message(tmp_path: Path) -> None:
    assert await codex_text(tmp_path, member=False) == "SECOND"
