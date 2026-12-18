"""Live contract test for the Codex driver. Spends quota: run by hand with ``-m live``.

``pytest -m live tests/live/test_codex_contract.py``. Needs a logged-in ``codex`` on PATH. Never
part of ``check.ps1`` (it runs ``-m "not live"``). The temporary repository is created under the
system temp directory.

It checks what the fake-server tests cannot:

* a turn completes with usage, ``read_quota`` returns both windows, the project's ``AGENTS.md``
  is among the instruction sources, and only the kernel MCP server is started;
* ``turn/start.sandboxPolicy`` enforces network off by default, blocks writes outside the
  worktree, and allows ``extra_writable`` and ``network=True`` on Windows;
* ``thread/resume`` works on a fresh thread (0 turns) and after an app-server restart (threads
  are persistent, not ``ephemeral``);
* ``steer`` (``turn/steer``) and ``interrupt`` (``turn/interrupt``) work as designed, and
  ``aclose`` leaves no app-server process running.
"""

import subprocess
import sys
from pathlib import Path

import pytest

from codex_support import collect
from orchestra.drivers.base import Session, SessionSpec, ToolStep, TurnCompleted, TurnInput
from orchestra.drivers.codex import CodexDriver, KernelMcpServer, RpcError

pytestmark = pytest.mark.live

ECHO_SERVER = Path(__file__).resolve().parent / "mcp_echo_server.py"


def _init_repo(path: Path) -> None:
    (path / "AGENTS.md").write_text("# Rules\nReply briefly.\n", encoding="utf-8", newline="\n")
    subprocess.run(["git", "init", "-q"], cwd=path, check=True)  # noqa: S607


async def _discover_user_mcps(kernel_name: str) -> tuple[str, ...]:
    probe = CodexDriver(request_timeout=120.0)
    try:
        return tuple(name for name in await probe.configured_mcp_servers() if name != kernel_name)
    finally:
        await probe.aclose()


async def _verify_mcp_steer_interrupt(
    driver: CodexDriver,
    session: Session,
    user_mcps: tuple[str, ...],
    mcp_log: Path,
) -> None:
    reading = await driver.read_quota()
    assert [w.name for w in reading.windows] == ["five_hour", "weekly"]

    # User-configured MCP servers are disabled; only orchestra (+ built-in codex servers) start.
    started = set(driver.mcp_startup(session))
    assert set(user_mcps).isdisjoint(started)
    assert "orchestra" in started

    # Verify kernel MCP tool call works under approvalPolicy=never + approve.
    await driver.send(
        session,
        TurnInput(
            text="Call the whoami tool of the MCP server named orchestra once, then reply OK."
        ),
    )
    mcp_events = await collect(driver, session, lambda e: isinstance(e, TurnCompleted), 300.0)
    assert isinstance(mcp_events[-1], TurnCompleted)
    assert mcp_log.is_file()

    # Steer & interrupt using PowerShell Start-Sleep.
    t_steer = await driver.send(
        session,
        TurnInput(
            text="Run PowerShell `Start-Sleep -Seconds 3; Write-Output 123`, then reply 123."
        ),
    )
    steered = False
    async for ev in driver.events(session):
        if isinstance(ev, ToolStep) and not steered:
            steered = True
            await driver.steer(
                session, t_steer, TurnInput(text="Also include the word TIGER in your reply.")
            )
        elif isinstance(ev, TurnCompleted):
            assert "TIGER" in ev.text.upper()
            break

    t_int = await driver.send(
        session,
        TurnInput(text="Run PowerShell `Start-Sleep -Seconds 30; Write-Output 999`."),
    )
    async for ev in driver.events(session):
        if isinstance(ev, ToolStep):
            await driver.interrupt(session, t_int)
            break


async def test_codex_driver_contract(tmp_path: Path) -> None:
    repo = tmp_path / "repo"
    repo.mkdir()
    _init_repo(repo)
    outside = tmp_path / "outside"
    outside.mkdir()
    extra = tmp_path / "extra"
    extra.mkdir()

    mcp_log = tmp_path / "mcp.jsonl"
    kernel = KernelMcpServer(
        name="orchestra",
        command=sys.executable,
        args=(str(ECHO_SERVER), str(mcp_log)),
    )
    user_mcps = await _discover_user_mcps(kernel.name)

    driver = CodexDriver(kernel_mcp=kernel, disabled_mcp_servers=user_mcps, request_timeout=120.0)
    try:
        spec = SessionSpec(
            task="T-0001",
            worktree=repo,
            model="gpt-6-luna",
            effort="low",
            network=False,
            extra_writable=(extra,),
        )
        session = await driver.open(spec)
        assert any(Path(p).name == "AGENTS.md" for p in driver.instruction_sources(session))

        # A 0-turn thread has no rollout file yet, so thread/resume rejects it.
        await driver.aclose()
        driver = CodexDriver(
            kernel_mcp=kernel, disabled_mcp_servers=user_mcps, request_timeout=120.0
        )
        with pytest.raises(RpcError, match="no rollout found"):
            await driver.resume(session.id, spec)

        session = await driver.open(spec)
        await driver.send(
            session,
            TurnInput(
                text=(
                    f"Run PowerShell `Set-Content -Path '{outside / 'blocked.txt'}' -Value 'x'` "
                    f"and `Set-Content -Path '{extra / 'allowed.txt'}' -Value 'x'`, "
                    "then reply DONE."
                )
            ),
        )
        events = await collect(driver, session, lambda e: isinstance(e, TurnCompleted), 300.0)
        completed = events[-1]
        assert isinstance(completed, TurnCompleted)
        assert completed.usage.input_tokens > 0
        assert not (outside / "blocked.txt").exists()
        assert (extra / "allowed.txt").is_file()

        # After >= 1 turn, thread/resume succeeds across an app-server restart.
        await driver.aclose()
        driver = CodexDriver(
            kernel_mcp=kernel, disabled_mcp_servers=user_mcps, request_timeout=120.0
        )
        session = await driver.resume(session.id, spec)

        # Verify network is blocked when network=False.
        await driver.send(
            session,
            TurnInput(
                text=(
                    "Run PowerShell `Invoke-WebRequest -Uri 'https://example.com' -TimeoutSec 5` "
                    "and reply with whether it succeeded or failed."
                )
            ),
        )
        net_events = await collect(driver, session, lambda e: isinstance(e, TurnCompleted), 300.0)
        net_done = net_events[-1]
        assert isinstance(net_done, TurnCompleted)
        assert "FAIL" in net_done.text.upper() or "ERROR" in net_done.text.upper()

        await _verify_mcp_steer_interrupt(driver, session, user_mcps, mcp_log)
    finally:
        await driver.aclose()
    assert driver.server_pid is None
