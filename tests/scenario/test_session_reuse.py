"""WP2.7 scenarios: session reuse, the attempt log and what a fresh session is told (TSK-08/09).

The real reducers, effect runner and git run against the scripted fake driver; time only
moves with the manual clock.
"""

import asyncio
import shutil
import subprocess
from collections.abc import AsyncIterator
from dataclasses import dataclass
from datetime import timedelta
from pathlib import Path

import pytest

from effects_support import MemoryKernel, load_policy, runnable
from orchestra.drivers.base import TokenUsage
from orchestra.drivers.fake import Crash, Delivery, DriverCall, FakeDriver, Reply, ScriptStep
from orchestra.kernel.clock import ManualClock
from orchestra.kernel.effects import EffectRunner
from orchestra.kernel.gitops import GitOps
from orchestra.kernel.reducers.state import AttemptOutcome, TaskStatus
from orchestra.schemas.common import Vendor
from orchestra.schemas.events import EventType
from orchestra.schemas.payloads import (
    BranchCreated,
    MissionActivated,
    MissionCreated,
    TaskAnswered,
    TaskReady,
    TaskSubmitted,
)
from orchestra.schemas.spec import TaskSpec

from support import mission_spec, report

T1 = "T-0001"
T2 = "T-0002"
USAGE = TokenUsage(input_tokens=4000, cached_input_tokens=2000, output_tokens=300)
ATTEMPT_NOTE = (
    "# Attempt\n\n## What was tried\nParsed with the tokenizer.\n\n## Result\nBlocked.\n\n"
    "## Why it failed\nThe tokenizer rejects tabs.\n\n## Next steps\nAsk which format.\n"
)


class ScriptedWorker(FakeDriver):
    def use(self, *steps: ScriptStep) -> None:
        super().__init__(steps)

    def calls_of(self, method: str) -> list[DriverCall]:
        return [call for call in self.calls if call.method == method]


@dataclass(slots=True)
class Run:
    kernel: MemoryKernel
    runner: EffectRunner
    git: GitOps
    driver: ScriptedWorker
    clock: ManualClock

    async def submit(self, spec: TaskSpec) -> None:
        await self.kernel.write(TaskSubmitted(spec=spec), branch=spec.branch)

    async def settled(self) -> None:
        await asyncio.wait_for(self.runner.wait_idle(), 40)

    async def context(self, task: str) -> str:
        worktree = await self.git.task_worktree("M-0001", task)
        return (worktree / ".orchestra-task" / "context.md").read_text(encoding="utf-8")


@pytest.fixture
async def run(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> AsyncIterator[Run]:
    monkeypatch.setenv("GIT_CONFIG_NOSYSTEM", "1")
    monkeypatch.setenv("GIT_CONFIG_GLOBAL", str(tmp_path / "test.gitconfig"))
    monkeypatch.setenv("HOME", str(tmp_path))
    monkeypatch.setenv("USERPROFILE", str(tmp_path))
    repo = tmp_path / "project"
    repo.mkdir()
    executable = shutil.which("git")
    assert executable is not None
    for args in (
        ("init", "-b", "main"),
        ("config", "user.name", "Orchestra Test"),
        ("config", "user.email", "orchestra@example.invalid"),
        ("commit", "--allow-empty", "-m", "baseline"),
    ):
        await asyncio.to_thread(
            subprocess.run, (executable, *args), cwd=repo, capture_output=True, check=True
        )
    clock = ManualClock()
    kernel = MemoryKernel(clock)
    await kernel.write(MissionCreated(spec=mission_spec()))
    await kernel.write(MissionActivated())
    await kernel.write(BranchCreated(title="main"), branch="B-01")
    config = load_policy(tmp_path / "config")
    limits = config.global_config.concurrency.model_copy(
        update={"claude": 1, "codex": 1, "agy": 1, "total": 1}
    )
    # Pin the codex reuse limit so the scenarios do not depend on the shipped default.
    reuse = dict(config.global_config.session_reuse)
    reuse[Vendor.CODEX] = reuse[Vendor.CODEX].model_copy(update={"max_idle_minutes": 5})
    global_config = config.global_config.model_copy(
        update={"concurrency": limits, "session_reuse": reuse}
    )
    config = config.model_copy(update={"global_config": global_config})
    git = GitOps(repo, tmp_path / "worktrees")
    driver = ScriptedWorker(())
    runner = EffectRunner(
        kernel, kernel, config, git=git, drivers={Vendor.CODEX: driver}, clock=clock
    )
    try:
        yield Run(kernel, runner, git, driver, clock)
    finally:
        await runner.close()


def delivery(task: str, *, questions: tuple[str, ...] = (), attempt: str | None = None) -> Reply:
    worker_report = report(task, questions=questions).model_copy(
        update={"summary": f"Summary for {task}"}
    )
    extra = {} if attempt is None else {"attempt": attempt}
    return Reply(
        "delivered",
        usage=USAGE,
        delivery=Delivery({}, worker_report.model_dump(mode="json"), **extra),
    )


async def ask_and_wait(run: Run, minutes: int) -> None:
    """Deliver with a question, let the task block, then answer it ``minutes`` later."""
    run.driver.use(
        delivery(T1, questions=("Which format?",), attempt=ATTEMPT_NOTE),
        delivery(T1),
    )
    await run.submit(runnable(T1))
    await run.settled()
    assert run.kernel.state.tasks[T1].status is TaskStatus.BLOCKED
    run.clock.advance(timedelta(minutes=minutes))
    await run.kernel.write(TaskAnswered(task=T1, answer="Use JSON lines."), branch="B-01")
    await run.settled()
    assert run.kernel.state.tasks[T1].status is TaskStatus.VERIFIED


async def test_an_answer_within_the_limits_resumes_the_same_session(run: Run) -> None:
    await ask_and_wait(run, minutes=2)
    assert [call.method for call in run.driver.calls if call.method in {"open", "resume"}] == [
        "open",
        "resume",
    ]
    resume = run.driver.calls_of("resume")[0]
    assert resume.session == "fake-1"
    sends = run.driver.calls_of("send")
    assert sends[1].session == "fake-1" and sends[1].input is not None
    message = sends[1].input.text
    assert "Continue the work you did before" in message
    assert "Use JSON lines." in message
    assert "Earlier attempts" not in await run.context(T1)  # a resumed session needs no history
    attempts = run.kernel.state.tasks[T1].attempt_log
    assert [attempt.session for attempt in attempts] == ["fake-1", "fake-1"]
    assert attempts[0].context_tokens == 6000 and attempts[0].answer == "Use JSON lines."


async def test_an_answer_after_the_idle_limit_opens_and_context_tells_everything(run: Run) -> None:
    await ask_and_wait(run, minutes=10)  # codex limit pinned to 5 minutes
    assert [call.method for call in run.driver.calls if call.method in {"open", "resume"}] == [
        "open",
        "open",
    ]
    context = await run.context(T1)
    assert "## Answer to your questions\nUse JSON lines." in context
    assert "## Earlier attempts" in context
    assert "The tokenizer rejects tabs." in context  # the earlier attempt.md
    assert "Which format?" in context
    message = run.driver.calls_of("send")[1].input
    assert message is not None and "Continue the work" not in message.text


async def test_a_failed_attempt_is_retried_in_a_new_session_with_its_story(run: Run) -> None:
    run.driver.use(Crash(attempt=ATTEMPT_NOTE), delivery(T1))
    await run.submit(runnable(T1))
    await run.settled()
    record = run.kernel.state.tasks[T1]
    assert record.status is TaskStatus.INTERRUPTED
    first = record.attempt_log[0]
    assert first.outcome is AttemptOutcome.INTERRUPTED and first.session == "fake-1"
    assert first.started_at is not None and first.ended_at is not None
    assert first.note is not None and "tokenizer rejects tabs" in first.note

    run.clock.advance(timedelta(minutes=1))  # within the limit, but its context size is unknown
    await run.kernel.write(TaskReady(task=T1, reason="retry"), branch="B-01")
    await run.settled()
    assert run.kernel.state.tasks[T1].status is TaskStatus.VERIFIED
    assert len(run.driver.calls_of("open")) == 2 and not run.driver.calls_of("resume")
    context = await run.context(T1)
    assert "## Earlier attempts" in context
    assert "Result: interrupted" in context
    assert "Fake process exited unexpectedly" in context  # why it failed
    assert "The tokenizer rejects tabs." in context  # what it wrote in attempt.md
    previous = await run.git.task_worktree("M-0001", T1)
    assert (previous / ".orchestra-task" / "attempt.previous-1.md").exists()


async def test_continue_from_a_finished_task_resumes_its_session(run: Run) -> None:
    run.driver.use(delivery(T1), delivery(T2))
    await run.submit(runnable(T1))
    follower = runnable(T2, upstream=(T1,)).model_copy(update={"continue_from": T1})
    await run.submit(follower)
    await run.settled()
    assert run.kernel.state.tasks[T2].status is TaskStatus.VERIFIED
    resume = run.driver.calls_of("resume")
    assert [call.session for call in resume] == ["fake-1"]
    assert resume[0].spec is not None and resume[0].spec.task == T2
    message = run.driver.calls_of("send")[1].input
    assert message is not None and "It is now T-0002" in message.text
    assert "Your earlier work on T-0001 is delivered" in message.text
    assert "Summary for T-0001" in message.text  # the new task's full context rides along


async def test_continue_from_after_the_idle_limit_opens_a_new_session(run: Run) -> None:
    run.driver.use(delivery(T1), delivery(T2))
    await run.submit(runnable(T1))
    await run.settled()
    run.clock.advance(timedelta(minutes=6))
    follower = runnable(T2, upstream=(T1,)).model_copy(update={"continue_from": T1})
    await run.submit(follower)
    await run.settled()
    assert run.kernel.state.tasks[T2].status is TaskStatus.VERIFIED
    assert not run.driver.calls_of("resume") and len(run.driver.calls_of("open")) == 2
    assert "## Earlier attempts" in await run.context(T2)


async def test_attempt_times_and_tokens_come_from_events(run: Run) -> None:
    run.driver.use(delivery(T1))
    await run.submit(runnable(T1))
    await run.settled()
    (attempt,) = run.kernel.state.tasks[T1].attempt_log
    types = {event.type: event for event in run.kernel.events}
    assert attempt.number == 1 and attempt.vendor is Vendor.CODEX
    assert attempt.started_at == types[EventType.TASK_ACCEPTED].ts
    assert attempt.ended_at == types[EventType.TASK_REPORTED].ts
    assert attempt.session == "fake-1" and attempt.context_tokens == 6000
    assert attempt.outcome is AttemptOutcome.REPORTED
    assert attempt.note is not None and attempt.note.startswith("# Attempt")


async def test_a_session_that_cannot_be_resumed_is_replaced_not_reported_as_an_error(
    run: Run, monkeypatch: pytest.MonkeyPatch
) -> None:
    async def refuse(session_id: str, spec: object) -> object:
        raise RuntimeError(f"conversation {session_id} no longer exists")

    monkeypatch.setattr(run.driver, "resume", refuse)
    await ask_and_wait(run, minutes=1)
    assert len(run.driver.calls_of("open")) == 2
    context = await run.context(T1)
    assert "## Answer to your questions\nUse JSON lines." in context
    assert "The tokenizer rejects tabs." in context


async def test_a_worker_that_crashed_but_left_attempt_md_is_still_remembered_after_a_restart(
    run: Run,
) -> None:
    run.driver.use(Crash(attempt=ATTEMPT_NOTE), delivery(T1))
    await run.submit(runnable(T1))
    await run.settled()
    # A kernel that died mid-turn never stamped the end: forget what the events carried.
    record = run.kernel.state.tasks[T1]
    bare = record.attempt_log[0].model_copy(update={"note": None, "ended_at": None})
    run.kernel.state = run.kernel.state.model_copy(
        update={
            "tasks": {T1: record.model_copy(update={"attempt_log": (bare,)})},
        }
    )
    await run.kernel.write(TaskReady(task=T1), branch="B-01")
    await run.settled()
    assert not run.driver.calls_of("resume")
    assert "The tokenizer rejects tabs." in await run.context(T1)
