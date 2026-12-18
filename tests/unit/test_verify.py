import asyncio
import sys
from pathlib import Path

import pytest

from orchestra.kernel.clock import ManualClock
from orchestra.kernel.verify import OUTPUT_TAIL_BYTES, run_checks, write_checks_report
from orchestra.schemas.checks import CheckSpec, ChecksReport

TASK = "T-0001"


def script(root: Path, name: str, code: str) -> str:
    (root / f"{name}.py").write_text(code, encoding="utf-8", newline="\n")
    return f'"{sys.executable}" {name}.py'


async def test_mixed_checks_keep_real_exit_codes_and_order(tmp_path: Path) -> None:
    write = script(
        tmp_path,
        "write",
        "from pathlib import Path\n"
        "import os\n"
        "Path('marker').write_text(os.environ['ORCHESTRA_TEST_VALUE'], encoding='utf-8')\n"
        "raise SystemExit(3)\n",
    )
    read = script(
        tmp_path,
        "read",
        "from pathlib import Path\n"
        "assert Path('marker').read_text(encoding='utf-8') == 'worktree'\n",
    )
    checks = [
        CheckSpec(name="fails", cmd=write, timeout_s=10),
        CheckSpec(name="passes", cmd=read, timeout_s=10),
        CheckSpec(name="expected", cmd=write, timeout_s=10, expect_exit=3),
    ]
    report = await run_checks(
        TASK, tmp_path, checks, clock=ManualClock(), env={"ORCHESTRA_TEST_VALUE": "worktree"}
    )
    assert [(r.name, r.exit_code, r.passed) for r in report.results] == [
        ("fails", 3, False),
        ("passes", 0, True),
        ("expected", 3, True),
    ]
    assert not report.passed
    assert all(r.duration_ms == 0 for r in report.results)


async def test_output_tail_and_report_roundtrip(tmp_path: Path) -> None:
    cmd = script(
        tmp_path,
        "output",
        f"import os\nos.write(1, b'x' * {OUTPUT_TAIL_BYTES * 2})\n"
        "os.write(2, b'\\xff\\xe4\\xb8\\xad')\n",
    )
    report = await run_checks(
        TASK, tmp_path, [CheckSpec(name="decode", cmd=cmd, timeout_s=10)], clock=ManualClock()
    )
    assert report.passed
    tail = report.results[0].output_tail
    assert tail == "x" * (OUTPUT_TAIL_BYTES - 4) + "�中"
    path = await write_checks_report(report, tmp_path)
    data = path.read_bytes()
    assert path == tmp_path / "checks.json"
    assert data.endswith(b"\n") and b"\r\n" not in data
    assert ChecksReport.model_validate_json(data) == report
    await write_checks_report(report, tmp_path)
    assert path.read_bytes() == data


async def test_check_start_failure_is_reported(tmp_path: Path) -> None:
    report = await run_checks(
        TASK,
        tmp_path / "missing",
        [CheckSpec(name="missing", cmd="exit 0", timeout_s=10)],
        clock=ManualClock(),
    )
    result = report.results[0]
    assert result.exit_code is None and not result.timed_out and not result.passed
    assert "Check could not start" in result.output_tail


async def test_timeout_kills_process_tree_and_runs_next_check(tmp_path: Path) -> None:
    child = (
        "import os, threading\n"
        "from pathlib import Path\n"
        "Path('pid').write_text(str(os.getpid()), encoding='utf-8')\n"
        "os.write(1, b'child ready\\n')\n"
        "threading.Event().wait()\n"
    )
    script(tmp_path, "grandchild", child)
    cmd = script(
        tmp_path,
        "parent",
        "import subprocess, sys\nsubprocess.run([sys.executable, 'grandchild.py'], check=True)\n",
    )
    report = await asyncio.wait_for(
        run_checks(
            TASK,
            tmp_path,
            [
                # Generous: under a loaded full-suite run, starting the launcher, the parent
                # and the grandchild can take more than two seconds.
                CheckSpec(name="timeout", cmd=cmd, timeout_s=8),
                CheckSpec(name="after", cmd="exit 0", timeout_s=10),
            ],
            clock=ManualClock(),
        ),
        timeout=40,
    )
    timeout, after = report.results
    assert timeout.timed_out and timeout.exit_code is None and not timeout.passed
    assert "child ready" in timeout.output_tail
    assert after.passed
    pid = int((tmp_path / "pid").read_text(encoding="utf-8"))
    assert_process_stopped(pid)


def assert_process_stopped(pid: int) -> None:
    if sys.platform == "win32":
        # Wait on the OS process handle in case termination is still completing.
        import ctypes  # noqa: PLC0415
        from ctypes import wintypes  # noqa: PLC0415

        kernel = ctypes.WinDLL("kernel32", use_last_error=True)
        kernel.OpenProcess.argtypes = [wintypes.DWORD, wintypes.BOOL, wintypes.DWORD]
        kernel.OpenProcess.restype = wintypes.HANDLE
        kernel.WaitForSingleObject.argtypes = [wintypes.HANDLE, wintypes.DWORD]
        kernel.WaitForSingleObject.restype = wintypes.DWORD
        kernel.CloseHandle.argtypes = [wintypes.HANDLE]
        handle = kernel.OpenProcess(0x100000, 0, pid)
        if handle:
            try:
                assert kernel.WaitForSingleObject(handle, 2000) == 0
            finally:
                kernel.CloseHandle(handle)
        else:
            assert ctypes.get_last_error() == 87  # ERROR_INVALID_PARAMETER: PID no longer exists.
    else:
        # Linux can leave an already-exited orphan as a zombie until its parent reaps it.
        stat = Path(f"/proc/{pid}/stat")
        assert not stat.exists() or stat.read_text(encoding="utf-8").split(") ")[1][0] == "Z"


@pytest.mark.skipif(sys.platform != "win32", reason="Verifies Windows Job handle lifetime")
async def test_windows_job_cleans_up_even_when_shell_exits_first(tmp_path: Path) -> None:
    script(
        tmp_path,
        "background",
        "import threading\nprint('ready', flush=True)\nthreading.Event().wait()\n",
    )
    cmd = script(
        tmp_path,
        "exit_early",
        "import subprocess, sys\n"
        "child = subprocess.Popen([sys.executable, 'background.py'], stdout=subprocess.PIPE)\n"
        "assert child.stdout.readline().strip() == b'ready'\n"
        "print(child.pid, flush=True)\n",
    )
    report = await asyncio.wait_for(
        run_checks(
            TASK,
            tmp_path,
            [CheckSpec(name="background", cmd=cmd, timeout_s=5)],
            clock=ManualClock(),
        ),
        timeout=10,
    )
    assert report.passed, report.results
    assert_process_stopped(int(report.results[0].output_tail.strip()))


async def test_cancel_during_check_launch_cleans_up(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    launch = asyncio.create_subprocess_exec
    spawned = asyncio.get_running_loop().create_future()
    release = asyncio.Event()

    async def paused_spawn(*argv: str, **kwargs: object) -> asyncio.subprocess.Process:
        proc = await spawn_from_options(argv, kwargs)
        spawned.set_result(proc)
        await release.wait()
        return proc

    async def spawn_from_options(
        argv: tuple[str, ...], kwargs: dict[str, object]
    ) -> asyncio.subprocess.Process:
        assert kwargs["cwd"] == tmp_path
        return await launch(
            *argv,
            cwd=tmp_path,
            stdin=asyncio.subprocess.DEVNULL,
            stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.STDOUT,
            start_new_session=sys.platform != "win32",
        )

    monkeypatch.setattr(asyncio, "create_subprocess_exec", paused_spawn)
    cmd = script(tmp_path, "block", "import threading\nthreading.Event().wait()\n")
    pending = asyncio.create_task(
        run_checks(
            TASK, tmp_path, [CheckSpec(name="block", cmd=cmd, timeout_s=10)], clock=ManualClock()
        )
    )
    process = await asyncio.wait_for(spawned, timeout=10)
    pending.cancel()
    release.set()
    with pytest.raises(asyncio.CancelledError):
        await asyncio.wait_for(pending, timeout=10)
    assert process.returncode is not None


async def test_cancel_running_check_kills_descendants(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    read = asyncio.StreamReader.read
    ready: asyncio.Future[int] = asyncio.get_running_loop().create_future()

    async def observe(stream: asyncio.StreamReader, n: int = -1) -> bytes:
        output = await read(stream, n)
        if output and not ready.done():
            ready.set_result(int(output.strip()))
        return output

    monkeypatch.setattr(asyncio.StreamReader, "read", observe)
    script(
        tmp_path,
        "worker",
        "import os, threading\nprint(os.getpid(), flush=True)\nthreading.Event().wait()\n",
    )
    cmd = script(
        tmp_path,
        "wait_for_worker",
        "import subprocess, sys\nsubprocess.run([sys.executable, 'worker.py'], check=True)\n",
    )
    pending = asyncio.create_task(
        run_checks(
            TASK, tmp_path, [CheckSpec(name="block", cmd=cmd, timeout_s=15)], clock=ManualClock()
        )
    )
    try:
        pid = await asyncio.wait_for(ready, timeout=10)
    finally:
        pending.cancel()
        with pytest.raises(asyncio.CancelledError):
            await asyncio.wait_for(pending, timeout=10)
    assert_process_stopped(pid)
