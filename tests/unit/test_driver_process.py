import asyncio
import json
import os
import subprocess
import sys
from pathlib import Path

import pytest

from orchestra.drivers.process import (
    AGENT_MARKER_PREFIXES,
    CliProcess,
    build_env,
    spawn_cli,
    write_prompt_file,
)
from orchestra.drivers.winjob import JobObject
from process_support import (
    CHILD_SCRIPT,
    GRANDCHILD_SCRIPT,
    force_kill,
    pid_alive,
    wait_until,
)

IS_WINDOWS = sys.platform == "win32"

NASTY_PROMPT = "say \"hi\" and 'bye'\nline two\r\n中文 \\ backslash \\n literal %PATH% $HOME `x`\n"


def _scripts(tmp_path: Path) -> tuple[Path, Path]:
    child = tmp_path / "child.py"
    child.write_text(CHILD_SCRIPT, encoding="utf-8")
    grand = tmp_path / "grand.py"
    grand.write_text(GRANDCHILD_SCRIPT, encoding="utf-8")
    return child, grand


async def _read_pids(pids_file: Path) -> dict[str, int]:
    assert wait_until(pids_file.exists)
    assert wait_until(lambda: bool(pids_file.read_text(encoding="utf-8").strip()))
    data: dict[str, int] = json.loads(pids_file.read_text(encoding="utf-8"))
    return data


async def _spawn_chain(tmp_path: Path, mode: str) -> tuple[CliProcess, dict[str, int]]:
    child, grand = _scripts(tmp_path)
    pids_file = tmp_path / "pids.json"
    job = JobObject()
    proc = await spawn_cli(
        [sys.executable, str(child), str(pids_file), mode, str(grand)], cwd=tmp_path, job=job
    )
    pids = await _read_pids(pids_file)
    return proc, pids


async def test_shutdown_closes_stdin_and_child_exits_cleanly(tmp_path: Path) -> None:
    proc, pids = await _spawn_chain(tmp_path, "stdin")
    try:
        code = await proc.shutdown(grace_seconds=10)
        assert code == 0
        assert wait_until(lambda: not pid_alive(pids["grandchild"]))
    finally:
        force_kill(pids["child"])
        force_kill(pids["grandchild"])


async def test_shutdown_kills_whole_tree_when_child_ignores_stdin_close(tmp_path: Path) -> None:
    proc, pids = await _spawn_chain(tmp_path, "forever")
    try:
        await proc.shutdown(grace_seconds=0.3)
        assert proc.returncode is not None
        assert wait_until(lambda: not pid_alive(pids["child"]))
        assert wait_until(lambda: not pid_alive(pids["grandchild"]))
    finally:
        force_kill(pids["child"])
        force_kill(pids["grandchild"])


async def test_kill_tree_ends_child_and_grandchild(tmp_path: Path) -> None:
    proc, pids = await _spawn_chain(tmp_path, "forever")
    try:
        assert pid_alive(pids["grandchild"])
        await proc.kill_tree()
        assert wait_until(lambda: not pid_alive(pids["child"]))
        assert wait_until(lambda: not pid_alive(pids["grandchild"]))
    finally:
        force_kill(pids["child"])
        force_kill(pids["grandchild"])


FAKE_KERNEL = """
import asyncio, sys
from pathlib import Path
from orchestra.drivers.process import spawn_cli
from orchestra.drivers.winjob import JobObject

async def main() -> None:
    job = JobObject()
    await spawn_cli(
        [sys.executable, sys.argv[1], sys.argv[2], "forever", sys.argv[3]],
        cwd=Path.cwd(), job=job,
    )
    Path(sys.argv[4]).write_text("up")
    await asyncio.sleep(600)

asyncio.run(main())
"""


@pytest.mark.skipif(not IS_WINDOWS, reason="Job Objects exist only on Windows")
def test_force_killing_the_kernel_ends_child_and_grandchild(tmp_path: Path) -> None:
    child, grand = _scripts(tmp_path)
    kernel_script = tmp_path / "fake_kernel.py"
    kernel_script.write_text(FAKE_KERNEL, encoding="utf-8")
    pids_file = tmp_path / "pids.json"
    ready = tmp_path / "ready"
    kernel = subprocess.Popen(  # noqa: S603
        [sys.executable, str(kernel_script), str(child), str(pids_file), str(grand), str(ready)],
        cwd=tmp_path,
    )
    pids: dict[str, int] = {}
    try:
        assert wait_until(ready.exists)
        assert wait_until(lambda: pids_file.exists() and bool(pids_file.read_text("utf-8")))
        pids = json.loads(pids_file.read_text(encoding="utf-8"))
        assert pid_alive(pids["child"])
        assert pid_alive(pids["grandchild"])
        kernel.kill()
        kernel.wait(timeout=10)
        assert wait_until(lambda: not pid_alive(pids["child"]))
        assert wait_until(lambda: not pid_alive(pids["grandchild"]))
    finally:
        kernel.kill()
        kernel.wait(timeout=10)
        for pid in pids.values():
            force_kill(pid)


def test_job_object_inactive_after_close() -> None:
    job = JobObject()
    assert job.active == IS_WINDOWS
    job.close()
    job.close()
    assert not job.active
    job.assign(os.getpid())  # inert after close: must not touch the current process


@pytest.mark.skipif(not IS_WINDOWS, reason="Job Objects exist only on Windows")
async def test_assigning_an_unknown_pid_reports_a_helpful_error() -> None:
    job = JobObject()
    try:
        with pytest.raises(OSError, match="OpenProcess"):
            job.assign(0x7FFFFFF0)
    finally:
        job.close()


def test_build_env_applies_whitelist_markers_and_utf8() -> None:
    base = {
        "Path": "C:\\bin",
        "SYSTEMROOT": "C:\\Windows",
        "ANTHROPIC_API_KEY": "secret",
        "OPENAI_API_KEY": "secret",
        "CLAUDECODE": "1",
        "CLAUDE_CODE_ENTRYPOINT": "cli",
        "CODEX_THREAD_ID": "t",
        "PYTHONUTF8": "0",
    }
    env = build_env(base, {"ORCH_SESSION": "s1"})
    assert env == {
        "Path": "C:\\bin",
        "SYSTEMROOT": "C:\\Windows",
        "ORCH_SESSION": "s1",
        "PYTHONUTF8": "1",
    }
    assert "CLAUDECODE" in AGENT_MARKER_PREFIXES


def test_build_env_extra_overrides_and_marker_prefix_never_leaks_from_base() -> None:
    env = build_env({"PATH": "a", "CLAUDE_CODE_SSE_PORT": "1"}, {"PATH": "b"})
    assert env["PATH"] == "b"
    assert "CLAUDE_CODE_SSE_PORT" not in env


async def test_child_receives_whitelisted_environment(tmp_path: Path) -> None:
    script = tmp_path / "env.py"
    script.write_text("import json, os, sys\nprint(json.dumps(dict(os.environ)))\n", "utf-8")
    base = {
        **os.environ,
        "ANTHROPIC_API_KEY": "should-not-pass",
        "CLAUDECODE": "1",
        "CODEX_THREAD_ID": "t1",
        "SOME_RANDOM_VAR": "x",
    }
    proc = await spawn_cli(
        [sys.executable, str(script)],
        cwd=tmp_path,
        extra_env={"ORCH_EXTRA": "yes"},
        base_env=base,
    )
    try:
        line = await asyncio.wait_for(proc.read_stdout_line(), 20)
        assert line is not None
        child_env: dict[str, str] = json.loads(line)
        upper = {k.upper(): v for k, v in child_env.items()}
        assert upper["PYTHONUTF8"] == "1"
        assert upper["ORCH_EXTRA"] == "yes"
        assert "PATH" in upper
        for forbidden in ("ANTHROPIC_API_KEY", "CLAUDECODE", "CODEX_THREAD_ID", "SOME_RANDOM_VAR"):
            assert forbidden not in upper
        assert await proc.read_stdout_line() is None
        assert await proc.read_stderr_line() is None
        assert await proc.shutdown(grace_seconds=10) == 0
    finally:
        await proc.kill_tree()


def test_build_env_never_passes_an_ambient_task_token_or_project() -> None:
    """T-088: the token and project reach a child only through the session's own env."""
    base = {"PATH": "a", "ORCHESTRA_TASK_TOKEN": "ambient", "orchestra_project": "C:\\p"}
    assert build_env(base) == {"PATH": "a", "PYTHONUTF8": "1"}
    explicit = {"ORCHESTRA_TASK_TOKEN": "mine", "ORCHESTRA_PROJECT": "C:\\mine"}
    env = build_env(base, explicit)
    assert env["ORCHESTRA_TASK_TOKEN"] == "mine"  # noqa: S105 - a throwaway test value
    assert env["ORCHESTRA_PROJECT"] == "C:\\mine"
    assert "orchestra_project" not in env


async def test_child_gets_the_token_only_from_extra_env(tmp_path: Path) -> None:
    script = tmp_path / "env.py"
    script.write_text("import json, os\nprint(json.dumps(dict(os.environ)))\n", "utf-8")
    base = {**os.environ, "ORCHESTRA_TASK_TOKEN": "ambient", "ORCHESTRA_PROJECT": "ambient"}
    for extra, expected in ((None, None), ({"ORCHESTRA_TASK_TOKEN": "x"}, "x")):
        proc = await spawn_cli(
            [sys.executable, str(script)], cwd=tmp_path, extra_env=extra, base_env=base
        )
        try:
            line = await asyncio.wait_for(proc.read_stdout_line(), 20)
            assert line is not None
            upper = {k.upper(): v for k, v in json.loads(line).items()}
            token = upper.get("ORCHESTRA_TASK_TOKEN")
            has_project = "ORCHESTRA_PROJECT" in upper
            assert token == expected
            assert not has_project
            assert await proc.shutdown(grace_seconds=10) == 0
        finally:
            await proc.kill_tree()


ECHO_SCRIPT = """
import sys
from pathlib import Path
if sys.argv[1] == "stdin":
    data = sys.stdin.buffer.read()
else:
    data = Path(sys.argv[1]).read_bytes()
sys.stdout.write(data.hex() + "\\n")
"""


async def test_prompt_file_reaches_child_byte_for_byte(tmp_path: Path) -> None:
    session_dir = tmp_path / "session" / "s1"
    prompt_path = write_prompt_file(session_dir, "prompt-1.md", NASTY_PROMPT)
    assert prompt_path.parent == session_dir
    assert prompt_path.read_bytes() == NASTY_PROMPT.encode("utf-8")
    script = tmp_path / "echo.py"
    script.write_text(ECHO_SCRIPT, encoding="utf-8")

    by_path = await spawn_cli([sys.executable, str(script), str(prompt_path)], cwd=tmp_path)
    try:
        line = await asyncio.wait_for(by_path.read_stdout_line(), 20)
        assert line is not None
        assert bytes.fromhex(line.strip()) == NASTY_PROMPT.encode("utf-8")
    finally:
        await by_path.kill_tree()

    by_stdin = await spawn_cli([sys.executable, str(script), "stdin"], cwd=tmp_path)
    try:
        await by_stdin.write_stdin(prompt_path.read_bytes().decode("utf-8"))
        by_stdin.stdin.close()
        line = await asyncio.wait_for(by_stdin.read_stdout_line(), 20)
        assert line is not None
        assert bytes.fromhex(line.strip()) == NASTY_PROMPT.encode("utf-8")
    finally:
        await by_stdin.kill_tree()


def test_prompt_file_rejects_path_in_name(tmp_path: Path) -> None:
    with pytest.raises(ValueError, match="plain file name"):
        write_prompt_file(tmp_path, "../evil.md", "x")
    with pytest.raises(ValueError, match="plain file name"):
        write_prompt_file(tmp_path, "", "x")
