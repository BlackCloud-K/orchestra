"""Live contract test for the Claude driver. Spends quota: run by hand with ``-m live``.

``pytest -m live tests/live/test_claude_contract.py``. Needs a logged-in ``claude`` on PATH and
uses the cheapest model (haiku). Never part of ``check.ps1`` (it runs ``-m "not live"``). The
temporary repository is created under the system temp directory.

It checks what the fake-CLI tests cannot: a turn completes with usage, ``resume`` continues the
same conversation, ``read_quota`` returns both windows (even mid-turn),
``--dangerously-skip-permissions`` allows tool execution without prompts, ``steer`` merges into
the running turn, ``interrupt`` cancels and lets the session continue, and default lean mode
loads only the kernel MCP server with drastically fewer skills/plugins/tokens than full mode
while still reading ``AGENTS.md``.
"""

import os
import subprocess
import sys
from pathlib import Path

import pytest

from claude_support import collect
from orchestra.drivers.base import Session, SessionSpec, ToolStep, TurnCompleted, TurnInput
from orchestra.drivers.claude import ClaudeDriver, KernelMcpServer, LeanMode

pytestmark = pytest.mark.live

ECHO_SERVER = Path(__file__).resolve().parent / "mcp_echo_server.py"
TURN_LIMIT = 300.0


def _init_repo(path: Path) -> None:
    (path / "AGENTS.md").write_text(
        "# Rules\nReply briefly. Secret code: ZEBRA99.\n", encoding="utf-8", newline="\n"
    )
    subprocess.run(["git", "init", "-q"], cwd=path, check=True)  # noqa: S607


async def _turn(driver: ClaudeDriver, session: Session, text: str) -> TurnCompleted:
    await driver.send(session, TurnInput(text=text))
    events = await collect(driver, session, lambda e: isinstance(e, TurnCompleted), TURN_LIMIT)
    completed = events[-1]
    assert isinstance(completed, TurnCompleted)
    return completed


async def _verify_full_mode(tmp_path: Path, spec: SessionSpec) -> tuple[int, int, int]:
    full = ClaudeDriver(runtime_dir=tmp_path / "full")
    try:
        session = await full.open(spec)
        first = await _turn(
            full,
            session,
            "Remember the code word MANGO. Reply with the single word OK. Do not use tools.",
        )
        assert first.usage.input_tokens > 0
        full_info = full.init_info(session)
        assert full_info is not None

        reading = await full.read_quota()
        assert [w.name for w in reading.windows] == ["five_hour", "weekly"]

        await full.close(session)
        resumed = await full.resume(session.id, spec)
        assert resumed == session
        second = await _turn(full, resumed, "What was the code word? Reply with that word only.")
        assert "MANGO" in second.text.upper()
    finally:
        await full.aclose()
    assert full.process_pid(session) is None
    return full_info.skill_count, full_info.plugin_count, first.usage.input_tokens


async def _verify_lean_mode(
    tmp_path: Path, repo: Path, spec: SessionSpec, full_counts: tuple[int, int, int]
) -> None:
    full_skills, full_plugins, full_input_tokens = full_counts
    env_extra = os.environ.get("ORCHESTRA_CLAUDE_LEAN_ARGS")
    kernel = KernelMcpServer(
        name="orchestra",
        command=sys.executable,
        args=(str(ECHO_SERVER), str(tmp_path / "mcp.jsonl")),
    )
    lean_mode = (
        LeanMode(kernel_mcp=kernel, extra_args=tuple(env_extra.split()))
        if env_extra is not None
        else LeanMode(kernel_mcp=kernel)
    )
    lean = ClaudeDriver(runtime_dir=tmp_path / "lean", lean=lean_mode)
    try:
        session = await lean.open(spec)
        lean_base = await _turn(lean, session, "Reply with the single word OK. Do not use tools.")
        lean_info = lean.init_info(session)
        assert lean_info is not None
        assert set(lean_info.mcp_servers) == {"orchestra"}
        assert lean_info.skill_count < full_skills
        assert lean_info.plugin_count < full_plugins
        assert lean_base.usage.input_tokens < full_input_tokens

        agents_turn = await _turn(
            lean, session, "What is the secret code in AGENTS.md? Reply with just the code."
        )
        assert "ZEBRA99" in agents_turn.text.upper()

        perm_turn = await _turn(
            lean,
            session,
            "Create a file named perm_ok.txt in the current directory containing OK, "
            "then reply DONE.",
        )
        assert perm_turn.text.strip()
        assert (repo / "perm_ok.txt").is_file()

        mcp_turn = await _turn(
            lean,
            session,
            "Call the whoami tool of the MCP server named orchestra exactly once, then reply OK.",
        )
        assert mcp_turn.text.strip()
        assert (tmp_path / "mcp.jsonl").is_file()

        t_steer = await lean.send(
            session,
            TurnInput(
                text='Run `python -c "import time; time.sleep(3); print(123)"` with Bash, '
                "then reply 123."
            ),
        )
        steered = False
        steer_completed: TurnCompleted | None = None
        async for ev in lean.events(session):
            if isinstance(ev, ToolStep) and not steered:
                steered = True
                assert await lean.steer(
                    session, t_steer, TurnInput(text="Also include the word TIGER in your reply.")
                )
            elif isinstance(ev, TurnCompleted):
                steer_completed = ev
                break
        assert steer_completed is not None
        assert "TIGER" in steer_completed.text.upper()

        t_int = await lean.send(
            session,
            TurnInput(text='Run `python -c "import time; time.sleep(30); print(999)"` with Bash.'),
        )
        async for ev in lean.events(session):
            if isinstance(ev, ToolStep):
                mid_quota = await lean.read_quota()
                assert [w.name for w in mid_quota.windows] == ["five_hour", "weekly"]
                await lean.interrupt(session, t_int)
                break

        recovered = await _turn(lean, session, "Reply with the single word RECOVERED.")
        assert "RECOVERED" in recovered.text.upper()
    finally:
        await lean.aclose()
    assert lean.process_pid(session) is None


async def test_claude_driver_contract(tmp_path: Path) -> None:
    repo = tmp_path / "repo"
    repo.mkdir()
    _init_repo(repo)
    spec = SessionSpec(task="T-0001", worktree=repo, model="haiku", effort="low")
    full_counts = await _verify_full_mode(tmp_path, spec)
    await _verify_lean_mode(tmp_path, repo, spec, full_counts)
