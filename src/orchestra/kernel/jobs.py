"""Background job supervision, token auth, and detached wrapper (TSK-11, architecture 3.15).

Can also be invoked as a detached wrapper process:
``python -m orchestra.kernel.jobs <exit_code_path> <log_path> -- <cmd...>``
"""

import asyncio
import contextlib
import hmac
import json
import logging
import secrets
import shlex
import subprocess
import sys
from collections.abc import Sequence
from pathlib import Path

from orchestra.drivers.process import CREATE_NO_WINDOW, get_process_start_token, spawn_detached
from orchestra.kernel.core import ORCHESTRA_DIR, Kernel
from orchestra.kernel.reducers.state import JobStatus, KernelState, TaskStatus
from orchestra.schemas.common import JobId, MissionId, TaskId
from orchestra.schemas.events import Event, KernelActor
from orchestra.schemas.payloads import JobFinished, JobReattached, JobStarted, typed_draft

log = logging.getLogger(__name__)

_ACTIVE_TASK_STATUSES = frozenset({TaskStatus.DISPATCHED, TaskStatus.ACCEPTED, TaskStatus.RUNNING})
DEFAULT_POLL_INTERVAL = 0.2


def next_job_id(state: KernelState) -> JobId:
    """Return the next sequential ``J-xxxx`` identifier."""
    highest = 0
    for existing in state.jobs:
        _, _, num_str = existing.partition("-")
        if num_str.isdigit():
            highest = max(highest, int(num_str))
    return f"J-{highest + 1:04d}"


def job_dir_for(project: Path, mission: MissionId, job_id: JobId) -> Path:
    """``<project>/.orchestra/missions/<mission>/jobs/<job_id>`` (architecture 4.1)."""
    return project / ORCHESTRA_DIR / "missions" / mission / "jobs" / job_id


def _read_exit_code(path: Path) -> int | None:
    if not path.is_file():
        return None
    try:
        return int(path.read_text(encoding="utf-8").strip())
    except (OSError, ValueError):
        return None


class JobManager:
    """Owns in-memory task tokens, detached job spawning, and background exit monitoring."""

    def __init__(self, project: Path, *, poll_interval: float = DEFAULT_POLL_INTERVAL) -> None:
        self._project = project
        self._poll_interval = poll_interval
        self._tokens: dict[TaskId, str] = {}
        self._monitors: dict[JobId, asyncio.Task[None]] = {}

    # ------------------------------------------------------------------ task tokens (memory-only)

    def issue_token(self, task_id: TaskId) -> str:
        """Issue or return the in-memory ``ORCHESTRA_TASK_TOKEN`` for ``task_id``."""
        existing = self._tokens.get(task_id)
        if existing is not None:
            return existing
        token = secrets.token_urlsafe(32)
        self._tokens[task_id] = token
        return token

    def revoke_token(self, task_id: TaskId) -> None:
        """Invalidate the token for ``task_id`` once it leaves active execution."""
        self._tokens.pop(task_id, None)

    def verify_token(self, token: str | None, state: KernelState) -> TaskId | None:
        """Return the owning ``TaskId`` if ``token`` matches an active task, else ``None``."""
        if not token:
            return None
        for task_id, expected in list(self._tokens.items()):
            if hmac.compare_digest(token, expected):
                record = state.tasks.get(task_id)
                if record is not None and record.status in _ACTIVE_TASK_STATUSES:
                    return task_id
                return None
        return None

    # ------------------------------------------------------------------ lifecycle

    async def start_job(
        self,
        kernel: Kernel,
        *,
        task_id: TaskId,
        name: str,
        cmd: Sequence[str],
        cwd: Path,
    ) -> Event:
        """Write ``job.started`` first (ADR-04), then spawn a detached wrapper process."""
        task = kernel.state.tasks[task_id]
        mission = task.spec.mission
        job_id = next_job_id(kernel.state)
        job_dir = job_dir_for(self._project, mission, job_id)
        job_dir.mkdir(parents=True, exist_ok=True)
        log_path = job_dir / "output.log"
        exit_code_path = job_dir / "exit_code"
        meta_path = job_dir / "job.json"
        cmd_str = shlex.join(cmd)

        event = await kernel.emit(
            typed_draft(
                JobStarted(
                    job=job_id,
                    task=task_id,
                    name=name,
                    cmd=cmd_str,
                    pid=None,
                    log_path=str(log_path),
                    cwd=str(cwd),
                ),
                actor=KernelActor(),
                mission=mission,
                branch=task.spec.branch,
            )
        )

        wrapper_argv = [
            sys.executable,
            "-m",
            "orchestra.kernel.jobs",
            str(exit_code_path),
            str(log_path),
            "--",
            *cmd,
        ]
        pid = spawn_detached(wrapper_argv, cwd=cwd)
        start_token = get_process_start_token(pid)
        meta = {
            "job": job_id,
            "task": task_id,
            "mission": mission,
            "name": name,
            "cmd": cmd_str,
            "cwd": str(cwd),
            "pid": pid,
            "start_token": start_token,
            "log_path": str(log_path),
            "exit_code_path": str(exit_code_path),
        }
        meta_path.write_text(json.dumps(meta, indent=2) + "\n", encoding="utf-8", newline="\n")
        self._start_monitor(
            kernel,
            job_id=job_id,
            mission=mission,
            branch=task.spec.branch,
            pid=pid,
            start_token=start_token,
            exit_code_path=exit_code_path,
            log_path=log_path,
        )
        return event

    async def reattach_jobs(self, kernel: Kernel) -> None:
        """Reattach to still-running jobs after kernel restart, or finalize exited ones (5.7)."""
        for job_id, job in list(kernel.state.jobs.items()):
            if job.status is not JobStatus.RUNNING:
                continue
            task = kernel.state.tasks[job.task]
            job_dir = job_dir_for(self._project, job.mission, job_id)
            meta_path = job_dir / "job.json"
            exit_code_path = job_dir / "exit_code"
            pid: int | None = job.pid
            start_token: int | None = None
            if meta_path.is_file():
                with contextlib.suppress(OSError, ValueError):
                    meta = json.loads(meta_path.read_text(encoding="utf-8"))
                    if isinstance(meta.get("pid"), int):
                        pid = meta["pid"]
                    if isinstance(meta.get("start_token"), int):
                        start_token = meta["start_token"]
                    if isinstance(meta.get("exit_code_path"), str):
                        exit_code_path = Path(meta["exit_code_path"])

            exit_code = _read_exit_code(exit_code_path)
            current_token = get_process_start_token(pid) if pid is not None else None
            same_process = (
                pid is not None
                and start_token is not None
                and current_token is not None
                and current_token == start_token
                and exit_code is None
            )
            if same_process and pid is not None:
                await kernel.emit(
                    typed_draft(
                        JobReattached(job=job_id, pid=pid),
                        actor=KernelActor(),
                        mission=job.mission,
                        branch=task.spec.branch,
                    )
                )
                self._start_monitor(
                    kernel,
                    job_id=job_id,
                    mission=job.mission,
                    branch=task.spec.branch,
                    pid=pid,
                    start_token=start_token,
                    exit_code_path=exit_code_path,
                    log_path=Path(job.log_path),
                )
            else:
                await kernel.emit(
                    typed_draft(
                        JobFinished(job=job_id, exit_code=exit_code, log_path=job.log_path),
                        actor=KernelActor(),
                        mission=job.mission,
                        branch=task.spec.branch,
                    )
                )

    def _start_monitor(
        self,
        kernel: Kernel,
        *,
        job_id: JobId,
        mission: MissionId,
        branch: str,
        pid: int,
        start_token: int | None,
        exit_code_path: Path,
        log_path: Path,
    ) -> None:
        if job_id in self._monitors:
            return
        task = asyncio.create_task(
            self._monitor(
                kernel,
                job_id=job_id,
                mission=mission,
                branch=branch,
                pid=pid,
                start_token=start_token,
                exit_code_path=exit_code_path,
                log_path=log_path,
            ),
            name=f"job-monitor-{job_id}",
        )
        self._monitors[job_id] = task
        task.add_done_callback(lambda _t: self._monitors.pop(job_id, None))

    async def _monitor(
        self,
        kernel: Kernel,
        *,
        job_id: JobId,
        mission: MissionId,
        branch: str,
        pid: int,
        start_token: int | None,
        exit_code_path: Path,
        log_path: Path,
    ) -> None:
        try:
            while True:
                exit_code = _read_exit_code(exit_code_path)
                if exit_code is not None:
                    break
                current_token = get_process_start_token(pid)
                if current_token is None or (
                    start_token is not None and current_token != start_token
                ):
                    exit_code = _read_exit_code(exit_code_path)
                    break
                await asyncio.sleep(self._poll_interval)
            job = kernel.state.jobs.get(job_id)
            if job is not None and job.status is JobStatus.RUNNING and not kernel.closed:
                await kernel.emit(
                    typed_draft(
                        JobFinished(job=job_id, exit_code=exit_code, log_path=str(log_path)),
                        actor=KernelActor(),
                        mission=mission,
                        branch=branch,
                    )
                )
        except asyncio.CancelledError:
            raise
        except Exception:
            log.exception("monitoring background job %s failed", job_id)

    async def close(self) -> None:
        """Stop monitoring tasks on kernel shutdown (detached job processes keep running)."""
        tasks = list(self._monitors.values())
        for task in tasks:
            task.cancel()
        if tasks:
            await asyncio.gather(*tasks, return_exceptions=True)
        self._monitors.clear()


def run_wrapper(argv: Sequence[str]) -> int:
    if len(argv) < 4 or argv[2] != "--":
        sys.stderr.write("usage: python -m orchestra.kernel.jobs <exit_code> <log> -- <cmd...>\n")
        return 2
    exit_code_path = Path(argv[0])
    log_path = Path(argv[1])
    cmd = list(argv[3:])
    if not cmd:
        sys.stderr.write("missing command after --\n")
        return 2
    log_path.parent.mkdir(parents=True, exist_ok=True)
    exit_code_path.parent.mkdir(parents=True, exist_ok=True)
    code = 1
    try:
        with log_path.open("w", encoding="utf-8", errors="replace") as log_file:
            flags = CREATE_NO_WINDOW if sys.platform == "win32" else 0
            proc = subprocess.run(  # noqa: S603 - explicit command list, no shell
                cmd,
                stdin=subprocess.DEVNULL,
                stdout=log_file,
                stderr=subprocess.STDOUT,
                creationflags=flags,
                check=False,
            )
            code = proc.returncode
    except OSError as exc:
        with log_path.open("a", encoding="utf-8", errors="replace") as log_file:
            log_file.write(f"failed to start {cmd[0]}: {exc}\n")
        code = 127
    finally:
        tmp = exit_code_path.with_name(exit_code_path.name + ".tmp")
        tmp.write_text(f"{code}\n", encoding="utf-8", newline="\n")
        tmp.replace(exit_code_path)
    return code


if __name__ == "__main__":
    raise SystemExit(run_wrapper(sys.argv[1:]))
