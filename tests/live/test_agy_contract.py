"""Live contract test for the agy ACP driver. Spends quota: run by hand with ``-m live``.

``pytest -m live tests/live/test_agy_contract.py``. Needs a logged-in ``agy`` (on PATH or in
``%LOCALAPPDATA%\\agy\\bin``) and uses the cheapest model (``gemini-4-hydrogen-low``). Never part
of ``check.ps1`` (it runs ``-m "not live"``). Everything lives under the pytest temp directory.

It checks what the fake-CLI tests cannot:

* a session opens via ``agy acp``, ``session.started`` carries the ACP ``sessionId``, one turn
  completes with per-turn usage, and ``AGENTS.md`` is read;
* ``read_quota`` returns both windows (with an isolated ``quota_gemini_dir``);
* ``resume`` (a new ``agy acp`` process calling ``session/load``) continues the same session:
  the model remembers a code word and the session id does not change;
* a separate ``--gemini_dir`` still works without a new login, and ``mcpServers`` in
  ``session/new`` / ``session/load`` starts the kernel MCP echo server without touching the
  user's own agy configuration;
* ``ToolStep`` is emitted for built-in tool calls, ``steer`` returns ``False``, ``interrupt``
  sends ``session/cancel`` without killing the process and lets the next ``send`` continue on the
  same process and session, and ``aclose`` leaves no running process.
"""

import logging
import sys
from pathlib import Path

import pytest

from agy_support import collect
from orchestra.drivers.agy import AgyDriver, KernelMcpServer
from orchestra.drivers.base import (
    Session,
    SessionSpec,
    SessionStarted,
    ToolStep,
    TurnCompleted,
    TurnInput,
)

pytestmark = pytest.mark.live

ECHO_SERVER = Path(__file__).resolve().parent / "mcp_echo_server.py"
TURN_LIMIT = 300.0


async def _turn(
    driver: AgyDriver, session: Session, text: str
) -> tuple[list[object], TurnCompleted]:
    await driver.send(session, TurnInput(text=text))
    events = await collect(driver, session, lambda e: isinstance(e, TurnCompleted), TURN_LIMIT)
    completed = events[-1]
    assert isinstance(completed, TurnCompleted)
    return list(events), completed


async def test_agy_driver_contract(tmp_path: Path) -> None:
    repo = tmp_path / "repo"
    repo.mkdir()
    (repo / "AGENTS.md").write_text(
        "# Rules\nReply briefly. Secret code: OTTER42.\n", encoding="utf-8", newline="\n"
    )
    spec = SessionSpec(task="T-0001", worktree=repo, model="gemini-4-hydrogen", effort="low")
    kernel = KernelMcpServer(
        name="orchestra",
        command=sys.executable,
        args=(str(ECHO_SERVER), str(tmp_path / "mcp.jsonl")),
    )
    quota_dir = tmp_path / "quota_gemini"
    quota_dir.mkdir()
    driver = AgyDriver(
        gemini_root=tmp_path / "gemini", kernel_mcp=kernel, quota_gemini_dir=quota_dir
    )
    try:
        quota_before = await driver.read_quota()
        assert {w.name for w in quota_before.windows} == {"five_hour", "weekly"}
        logging.getLogger(__name__).info("QUOTA_BEFORE: %s", quota_before.model_dump(mode="json"))

        session = await driver.open(spec)
        events1, first = await _turn(
            driver,
            session,
            "Remember the code word MANGO. Also what is the secret code in AGENTS.md? "
            "Reply with OK and that secret code.",
        )
        assert events1[0] == SessionStarted(session=session)
        assert first.usage.input_tokens > 0
        assert "OTTER42" in first.text.upper()

        await driver.close(session)
        resumed = await driver.resume(session.id, spec)
        assert resumed == session
        _, second = await _turn(
            driver, resumed, "What was the code word? Reply with that word only."
        )
        assert "MANGO" in second.text.upper()

        # Built-in ToolStep + permission skip.
        tool_events, _ = await _turn(
            driver,
            resumed,
            "Create a file named hello.txt in the current directory containing HI. Reply DONE.",
        )
        assert any(isinstance(e, ToolStep) for e in tool_events)
        assert (repo / "hello.txt").is_file()

        # Kernel MCP call via mcpServers.
        _, third = await _turn(
            driver,
            resumed,
            "Call the whoami tool of the MCP server named orchestra exactly once, then reply OK.",
        )
        assert third.text.strip()
        assert (tmp_path / "mcp.jsonl").is_file()

        # steer is unsupported (returns False) and interrupt cancels cleanly without killing.
        pid_before = driver.process_pid(resumed)
        assert pid_before is not None
        t_int = await driver.send(
            resumed,
            TurnInput(
                text='Run `python -c "import time; time.sleep(30); print(999)"` using run_command.'
            ),
        )
        async for ev in driver.events(resumed):
            if isinstance(ev, ToolStep):
                assert not await driver.steer(resumed, t_int, TurnInput(text="ignored"))
                await driver.interrupt(resumed, t_int)
                break
        assert driver.process_pid(resumed) == pid_before
        _, fourth = await _turn(
            driver, resumed, "What was the code word? Reply with that word only."
        )
        assert "MANGO" in fourth.text.upper()

        quota_after = await driver.read_quota()
        assert {w.name for w in quota_after.windows} == {"five_hour", "weekly"}
        logging.getLogger(__name__).info("QUOTA_AFTER: %s", quota_after.model_dump(mode="json"))
    finally:
        await driver.aclose()
    assert driver.process_pid(resumed) is None
