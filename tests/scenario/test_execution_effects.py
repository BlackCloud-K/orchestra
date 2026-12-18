import asyncio
import shutil
import subprocess
from collections.abc import AsyncIterator
from dataclasses import dataclass
from itertools import pairwise
from pathlib import Path

import pytest

from effects_support import MemoryKernel, load_policy, runnable
from orchestra.drivers.base import (
    DriverEvent,
    ExecutionError,
    RateLimitError,
    Session,
    TurnCompleted,
)
from orchestra.drivers.fake import Crash, Delivery, FakeDriver, Hang, Reply, ScriptStep
from orchestra.kernel.clock import ManualClock
from orchestra.kernel.effects import EffectRunner
from orchestra.kernel.gitops import GitOps
from orchestra.kernel.reducers.state import TaskStatus
from orchestra.schemas.checks import ChecksReport
from orchestra.schemas.common import Vendor
from orchestra.schemas.events import Event, EventDraft, EventType, KernelActor, UserActor
from orchestra.schemas.payloads import (
    ApprovalKind,
    ApprovalRequested,
    ApprovalResolved,
    BranchCreated,
    ConsentChannel,
    DecisionRecorded,
    DecisionSuperseded,
    Disposition,
    IntegrationRequested,
    InterruptReason,
    MissionActivated,
    MissionCreated,
    MissionUpdated,
    TaskAnswered,
    TaskCancelled,
    TaskSubmitted,
    UserConsent,
    typed_draft,
)
from orchestra.schemas.spec import (
    DecisionRef,
    ReviewPolicy,
    RoutingHint,
    SupersedeAction,
    TaskConstraints,
    TaskKind,
    TaskSpec,
)

from support import decision, mission_spec, report

T1 = "T-0001"
T2 = "T-0002"


class ScriptedWorker(FakeDriver):
    def use(self, *steps: ScriptStep) -> None:
        super().__init__(steps)


@dataclass(slots=True)
class Execution:
    kernel: MemoryKernel
    runner: EffectRunner
    git: GitOps
    driver: ScriptedWorker
    repo: Path

    async def submit(self, spec: TaskSpec) -> Event:
        return await self.kernel.write(TaskSubmitted(spec=spec), branch=spec.branch)

    async def settled(self) -> None:
        await asyncio.wait_for(self.runner.wait_idle(), 40)

    async def artifacts(self, task: str = T1) -> Path:
        return await self.git.task_worktree("M-0001", task) / ".orchestra-task"


@pytest.fixture
async def execution(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> AsyncIterator[Execution]:
    monkeypatch.setenv("GIT_CONFIG_NOSYSTEM", "1")
    monkeypatch.setenv("GIT_CONFIG_GLOBAL", str(tmp_path / "test.gitconfig"))
    monkeypatch.setenv("HOME", str(tmp_path))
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
            subprocess.run,
            (executable, *args),
            cwd=repo,
            capture_output=True,
            check=True,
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
    config = config.model_copy(
        update={
            "global_config": config.global_config.model_copy(update={"concurrency": limits}),
        }
    )
    git = GitOps(repo, tmp_path / "w")  # short: the integration checkout has a longer name
    driver = ScriptedWorker(())
    runner = EffectRunner(
        kernel, kernel, config, git=git, drivers={Vendor.CODEX: driver}, clock=clock
    )
    try:
        yield Execution(kernel, runner, git, driver, repo)
    finally:
        await runner.close()


def delivery(task: str, *, questions: tuple[str, ...] = (), name: str = "src/output.py") -> Reply:
    worker_report = report(task, questions=questions).model_copy(
        update={
            "summary": f"Summary for {task}",
            "files_changed": (name,),
        }
    )
    return Reply(
        "delivered",
        delivery=Delivery(
            {name: "hi\n"},
            worker_report.model_dump(mode="json"),
        ),
    )


async def test_approval_arriving_during_requirements_read_replans(
    execution: Execution, monkeypatch: pytest.MonkeyPatch
) -> None:
    kernel = execution.kernel
    digest = "a" * 64
    approve_during_read = False

    async def read_digest(_root: Path, mission: str) -> str:
        nonlocal approve_during_read
        if approve_during_read:
            approve_during_read = False
            await kernel.emit(
                typed_draft(
                    ApprovalResolved(
                        approval="A-0001",
                        approved=True,
                        consent=UserConsent(channel=ConsentChannel.CONSOLE),
                    ),
                    actor=UserActor(entry="console"),
                    mission=mission,
                )
            )
        return digest

    monkeypatch.setattr("orchestra.kernel.effects.runner.requirements_digest", read_digest)
    await kernel.write(MissionUpdated(spec=mission_spec(profile=["engineering"])))
    await kernel.write(
        ApprovalRequested(
            approval="A-0001",
            kind=ApprovalKind.REQUIREMENTS_REVIEW,
            question="Approve requirements?",
            requirements_sha256=digest,
        )
    )
    execution.driver.use(delivery(T1))
    await execution.submit(runnable(T1).model_copy(update={"kind": TaskKind.IMPLEMENT}))
    await execution.settled()
    task = kernel.state.tasks[T1]
    assert task.status is TaskStatus.READY and task.deferred_reason is not None

    approve_during_read = True
    execution.runner.request_schedule()
    await execution.settled()
    assert kernel.state.tasks[T1].status is TaskStatus.VERIFIED


async def test_submitted_to_verified_and_duplicate_triggers(execution: Execution) -> None:
    execution.driver.use(delivery(T1))
    spec = runnable(T1).model_copy(
        update={"constraints": TaskConstraints(paths_allowed=("src/**",))}
    )
    submitted = await execution.submit(spec)
    await execution.runner.on_event(submitted, execution.kernel.states[submitted.id])
    await execution.settled()
    assert execution.kernel.state.tasks[T1].status is TaskStatus.VERIFIED
    artifacts = await execution.artifacts()
    assert TaskSpec.model_validate_json((artifacts / "spec.json").read_bytes()) == spec
    context = (artifacts / "context.md").read_text(encoding="utf-8")
    contract = (artifacts / "contract.md").read_text(encoding="utf-8")
    assert spec.objective in context
    for term in ("src/**", "Do not push", "exit 0", "report.json", "attempt.md", "Network access"):
        assert term in contract
    accepted_call = next(call for call in execution.driver.calls if call.method == "open")
    sent_call = next(call for call in execution.driver.calls if call.method == "send")
    assert accepted_call.spec is not None and accepted_call.spec.instructions == contract
    assert sent_call.input is not None and sent_call.input.text == context + "\n" + contract
    checks = ChecksReport.model_validate_json((artifacts / "checks.json").read_bytes())
    assert checks.passed and checks == execution.kernel.state.tasks[T1].checks

    task_events = [
        event for event in execution.kernel.events if event.type.value.startswith("task.")
    ]
    assert [event.type for event in task_events] == [
        EventType.TASK_SUBMITTED,
        EventType.TASK_QUEUED,
        EventType.TASK_DISPATCHED,
        EventType.TASK_ACCEPTED,
        EventType.TASK_STARTED,
        EventType.TASK_REPORTED,
        EventType.TASK_CHECKS_COMPLETED,
        EventType.TASK_VERIFIED,
    ]
    for previous, current in pairwise(task_events):
        assert current.causation == previous.id
    before_calls = tuple(execution.driver.calls)
    for event in task_events:
        await execution.runner.on_event(event, execution.kernel.states[event.id])
    await execution.settled()
    assert execution.kernel.events[-1] == task_events[-1]
    assert tuple(execution.driver.calls) == before_calls


@pytest.mark.parametrize(
    ("case", "reason"),
    [
        ("missing", "Incomplete delivery"),
        ("bad_report", "expected T-0001"),
        ("out_of_scope", "docs/guide.md"),
        ("check_failed", "Checks failed: shell"),
    ],
)
async def test_delivery_and_check_failures(execution: Execution, case: str, reason: str) -> None:
    spec = runnable(T1, command="exit 3" if case == "check_failed" else "exit 0")
    spec = spec.model_copy(update={"constraints": TaskConstraints(paths_allowed=("src/**",))})
    await _track(execution.repo, "docs/guide.md")  # a tracked file outside the scope
    steps = {
        "missing": Reply("no report"),
        "bad_report": delivery(T2),
        "out_of_scope": delivery(T1, name="docs/guide.md"),
        "check_failed": delivery(T1),
    }
    execution.driver.use(steps[case])
    await execution.submit(spec)
    await execution.settled()
    task = execution.kernel.state.tasks[T1]
    assert task.status is TaskStatus.FAILED and task.end_reason and reason in task.end_reason
    if case == "out_of_scope":  # T-066: the advice can be followed
        assert "continue_from=T-0001" in task.end_reason and "paths_allowed" in task.end_reason
        assert "authorize" not in task.end_reason
    if case == "check_failed":
        assert task.checks is not None and task.checks.results[0].exit_code == 3
    else:
        assert task.checks is None


async def _track(repo: Path, name: str) -> None:
    executable = shutil.which("git")
    assert executable is not None
    (repo / name).parent.mkdir(parents=True, exist_ok=True)
    (repo / name).write_text("original\n", encoding="utf-8")
    for args in (("add", "-A"), ("commit", "-q", "-m", "track a file")):
        await asyncio.to_thread(
            subprocess.run, (executable, *args), cwd=repo, capture_output=True, check=True
        )


async def test_an_untracked_file_outside_the_scope_is_dropped_not_a_failure(
    execution: Execution,
) -> None:
    """T-072 (trial T-0018): a command's by-product does not fail the order; it is deleted,
    left out of the commit and listed in the delivery audit."""
    worker = delivery(T1)
    assert worker.delivery is not None
    files = {**worker.delivery.files, "out.csv": "a,b\n", "tmp/deep/x.log": "x\n"}
    execution.driver.use(Reply("delivered", delivery=Delivery(files, worker.delivery.report)))
    spec = runnable(T1).model_copy(
        update={"constraints": TaskConstraints(paths_allowed=("src/**",))}
    )
    await execution.submit(spec)
    await execution.settled()
    record = execution.kernel.state.tasks[T1]
    assert record.status is TaskStatus.VERIFIED
    assert record.delivery is not None
    assert record.delivery.discarded == ("out.csv", "tmp/deep/x.log")
    assert record.delivery.actual_files == ("src/output.py",)
    worktree = await execution.git.task_worktree("M-0001", T1)
    assert not (worktree / "out.csv").exists() and not (worktree / "tmp").exists()
    assert (worktree / "src" / "output.py").is_file()


async def test_a_new_file_inside_the_scope_is_committed_as_before(execution: Execution) -> None:
    execution.driver.use(delivery(T1))
    spec = runnable(T1).model_copy(
        update={"constraints": TaskConstraints(paths_allowed=("src/**",))}
    )
    await execution.submit(spec)
    await execution.settled()
    record = execution.kernel.state.tasks[T1]
    assert record.status is TaskStatus.VERIFIED
    assert record.delivery is not None and record.delivery.discarded == ()
    assert record.delivery.actual_files == ("src/output.py",)


async def test_questions_block_and_retry_requires_a_new_report(execution: Execution) -> None:
    execution.driver.use(delivery(T1, questions=("Which format?",)), Reply("no new report"))
    await execution.submit(runnable(T1))
    await execution.settled()
    record = execution.kernel.state.tasks[T1]
    assert record.status is TaskStatus.BLOCKED and record.questions == ("Which format?",)
    assert record.checks is None
    await execution.kernel.write(TaskAnswered(task=T1, answer="JSON"), branch="B-01")
    await execution.settled()
    record = execution.kernel.state.tasks[T1]
    assert record.status is TaskStatus.FAILED and "Incomplete delivery" in (record.end_reason or "")
    former = await execution.artifacts() / "report.previous-1.json"
    assert "Which format?" in former.read_text(encoding="utf-8")


@pytest.mark.parametrize("cascade", [False, True])
async def test_running_cancellation_interrupts_once(execution: Execution, cascade: bool) -> None:
    execution.driver.use(Hang())
    spec = runnable(T1)
    ref = DecisionRef(id="D-0001", version=1)
    if cascade:
        await execution.kernel.write(DecisionRecorded(record=decision()))
        spec = spec.model_copy(update={"from_decision": ref})
    await execution.submit(spec)
    await execution.kernel.until(lambda state: state.tasks[T1].status is TaskStatus.RUNNING)
    if cascade:
        event = await execution.kernel.write(
            DecisionSuperseded(
                record=decision(version=2, supersedes=ref),
                dispositions=(Disposition(task=T1, action=SupersedeAction.STOP),),
            )
        )
    else:
        event = await execution.kernel.write(TaskCancelled(task=T1, reason="stop"), branch="B-01")
    await execution.runner.on_event(event, execution.kernel.states[event.id])
    await execution.settled()
    assert execution.kernel.state.tasks[T1].status is TaskStatus.CANCELLED
    assert [call.method for call in execution.driver.calls].count("interrupt") == 1
    assert not any(entry.type is EventType.TASK_INTERRUPTED for entry in execution.kernel.events)


async def test_upstream_verified_before_downstream_and_context_includes_report(
    execution: Execution,
) -> None:
    execution.driver.use(delivery(T1), delivery(T2))
    await execution.submit(runnable(T1))
    await execution.submit(runnable(T2, upstream=(T1,)))
    await execution.settled()
    # The downstream task waits until the upstream work is merged (TSK-03, REV-03).
    assert execution.kernel.state.tasks[T2].status is TaskStatus.READY
    assert "orchestra integrate T-0001" in (execution.kernel.state.tasks[T2].deferred_reason or "")
    await execution.kernel.write(IntegrationRequested(task=T1), branch="B-01")
    await execution.settled()
    assert [execution.kernel.state.tasks[task].status for task in (T1, T2)] == [
        TaskStatus.VERIFIED,
        TaskStatus.VERIFIED,
    ]
    upstream_verified = next(
        e.seq
        for e in execution.kernel.events
        if e.type is EventType.TASK_VERIFIED and e.payload["task"] == T1
    )
    downstream_dispatched = next(
        e.seq
        for e in execution.kernel.events
        if e.type is EventType.TASK_DISPATCHED and e.payload["task"] == T2
    )
    assert upstream_verified < downstream_dispatched
    context = (await execution.artifacts(T2) / "context.md").read_text(encoding="utf-8")
    assert "Summary for T-0001" in context and "src/output.py" in context


async def test_waits_for_a_worker_slot_and_dispatches_after_cancel(execution: Execution) -> None:
    execution.driver.use(Hang(), delivery(T2))
    await execution.submit(runnable(T1))
    await execution.submit(runnable(T2))
    await execution.kernel.until(
        lambda state: (
            state.tasks[T1].status is TaskStatus.RUNNING
            and state.tasks[T2].deferred_reason is not None
        ),
    )
    assert execution.kernel.state.tasks[T2].status is TaskStatus.READY
    await execution.kernel.write(TaskCancelled(task=T1, reason="stop"), branch="B-01")
    await execution.settled()
    assert execution.kernel.state.tasks[T2].status is TaskStatus.VERIFIED
    events = execution.kernel.events
    cancel = next(event.seq for event in events if event.type is EventType.TASK_CANCELLED)
    dispatch = next(
        event.seq
        for event in events
        if event.type is EventType.TASK_DISPATCHED and event.payload["task"] == T2
    )
    assert cancel < dispatch
    assert sum(event.type is EventType.TASK_DEFERRED for event in events) == 1


async def test_a_crash_is_recorded_and_a_review_policy_no_longer_gates(
    execution: Execution,
) -> None:
    execution.driver.use(Crash(), delivery(T2))
    await execution.submit(runnable(T1))
    await execution.settled()
    record = execution.kernel.state.tasks[T1]
    assert (
        record.status is TaskStatus.INTERRUPTED
        and record.interrupt_reason is InterruptReason.CRASHED
    )
    await execution.submit(runnable(T2).model_copy(update={"review": ReviewPolicy.REQUIRED}))
    await execution.settled()
    record = execution.kernel.state.tasks[T2]
    # T-063: passing checks verify the task at once, even with review="required".
    assert (
        record.status is TaskStatus.VERIFIED and record.checks is not None and record.checks.passed
    )
    assert not [t for t in execution.kernel.state.tasks.values() if t.spec.review_of]


@pytest.mark.parametrize("limited", [True, False])
async def test_limit_and_transient_error_have_distinct_interrupts(
    execution: Execution,
    limited: bool,
) -> None:
    reset = execution.kernel.clock.now()
    if limited:
        execution.driver.use(RateLimitError(resets_at=reset, raw={"error": "quota"}))
    else:  # the kernel retries a transient error once by itself (TSK-10); the second one stays
        outage = ExecutionError(category="transient", raw="temporary outage")
        execution.driver.use(outage, outage)
    await execution.submit(runnable(T1))
    await execution.settled()
    record = execution.kernel.state.tasks[T1]
    if limited:
        assert record.status is TaskStatus.PAUSED_QUOTA
        assert record.interrupt_reason is InterruptReason.RATE_LIMITED
        assert execution.kernel.events[-1].payload["until"] == reset.strftime("%Y-%m-%dT%H:%M:%SZ")
    else:
        assert record.status is TaskStatus.INTERRUPTED
        assert record.interrupt_reason is InterruptReason.TRANSIENT_ERROR


async def test_missing_driver_and_failed_verification_io_are_recorded(
    execution: Execution,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    await execution.submit(
        runnable(T1).model_copy(update={"routing": RoutingHint(role="research")})
    )
    await execution.settled()
    assert execution.kernel.state.tasks[T1].status is TaskStatus.INTERRUPTED
    assert "Configure it before retrying" in str(execution.kernel.events[-1].payload["detail"])

    async def missing_checkout(mission: str, task: str) -> Path:
        raise OSError(f"missing checkout for {mission}/{task}")

    monkeypatch.setattr(execution.git, "task_worktree", missing_checkout)
    execution.driver.use(delivery(T2))
    await execution.submit(runnable(T2))
    await execution.settled()
    record = execution.kernel.state.tasks[T2]
    assert record.status is TaskStatus.FAILED
    assert "missing checkout" in (record.end_reason or "")


async def test_driver_stream_without_completion_is_recorded_as_crash(
    execution: Execution,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    execution.driver.use(Reply("no completion"))
    events = execution.driver.events

    async def lose_stream(session: Session) -> AsyncIterator[DriverEvent]:
        async for event in events(session):
            if isinstance(event, TurnCompleted):
                return
            yield event

    monkeypatch.setattr(execution.driver, "events", lose_stream)
    await execution.submit(runnable(T1))
    await execution.settled()
    record = execution.kernel.state.tasks[T1]
    assert record.status is TaskStatus.INTERRUPTED
    assert record.interrupt_reason is InterruptReason.CRASHED
    assert "stream ended before completion" in str(execution.kernel.events[-1].payload["detail"])


async def test_dispatch_replans_when_a_competing_cancellation_wins(
    execution: Execution,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    execution.driver.use(delivery(T2))
    emit = execution.kernel.emit

    async def cancel_before_dispatch(draft: EventDraft) -> Event:
        if draft.type is EventType.TASK_DISPATCHED and draft.payload["task"] == T1:
            await emit(
                typed_draft(
                    TaskCancelled(task=T1, reason="lost dispatch race"),
                    actor=KernelActor(),
                    mission="M-0001",
                    branch="B-01",
                )
            )
        return await emit(draft)

    monkeypatch.setattr(execution.kernel, "emit", cancel_before_dispatch)
    await execution.submit(runnable(T1))
    await execution.submit(runnable(T2))
    await execution.settled()
    assert execution.kernel.state.tasks[T1].status is TaskStatus.CANCELLED
    assert execution.kernel.state.tasks[T2].status is TaskStatus.VERIFIED


async def test_queue_failure_records_a_rejection(
    execution: Execution,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    emit = execution.kernel.emit

    async def lose_queue_write(draft: EventDraft) -> Event:
        if draft.type is EventType.TASK_QUEUED:
            raise OSError("queue write failed")
        return await emit(draft)

    monkeypatch.setattr(execution.kernel, "emit", lose_queue_write)
    await execution.submit(runnable(T1))
    await execution.settled()
    record = execution.kernel.state.tasks[T1]
    assert record.status is TaskStatus.REJECTED
    assert "queue write failed" in (record.end_reason or "")


async def test_runner_shutdown_waits_for_driver_cleanup(execution: Execution) -> None:
    execution.driver.use(Hang())
    await execution.submit(runnable(T1))
    await execution.kernel.until(lambda state: state.tasks[T1].status is TaskStatus.RUNNING)
    await execution.runner.close()
    assert [call.method for call in execution.driver.calls][-2:] == ["interrupt", "close"]


async def test_a_task_let_finish_after_its_decision_went_continues_after_its_question(
    execution: Execution,
) -> None:
    """INT-02: superseded with the disposition ``finish``, it asks, is answered and still runs."""
    execution.driver.use(delivery(T1, questions=("Which format?",)), delivery(T1))
    ref = DecisionRef(id="D-0001", version=1)
    await execution.kernel.write(DecisionRecorded(record=decision()))
    await execution.submit(runnable(T1).model_copy(update={"from_decision": ref}))
    await execution.settled()
    assert execution.kernel.state.tasks[T1].status is TaskStatus.BLOCKED

    await execution.kernel.write(
        DecisionSuperseded(
            record=decision(version=2, supersedes=ref),
            dispositions=(Disposition(task=T1, action=SupersedeAction.FINISH),),
        )
    )
    record = execution.kernel.state.tasks[T1]
    assert record.superseded and record.status is TaskStatus.BLOCKED

    await execution.kernel.write(TaskAnswered(task=T1, answer="JSON"), branch="B-01")
    await execution.settled()
    record = execution.kernel.state.tasks[T1]
    assert record.status is TaskStatus.VERIFIED and record.attempts == 2
    assert record.deferred_reason is None
