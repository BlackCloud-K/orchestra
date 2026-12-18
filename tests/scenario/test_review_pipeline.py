"""WP2.8, T-063 scenarios: tasks verify without review; an advisory review asked for by the
commander or the user runs, reports and changes nothing about the task it examined (REV-01,
REV-02, RTE-02).

The real reducers, effect runner, scheduler and git run against scripted fake drivers: a codex
author and a claude reviewer. Time only moves with the manual clock.
"""

import asyncio
import shutil
import subprocess
from collections.abc import AsyncIterator, Iterable, Mapping
from dataclasses import dataclass
from pathlib import Path
from typing import Any

import pytest
from pydantic import JsonValue

from effects_support import MemoryKernel, load_policy, runnable
from orchestra.drivers.fake import Delivery, FakeDriver, Reply, ReviewDelivery, ScriptStep
from orchestra.kernel.clock import ManualClock
from orchestra.kernel.effects import EffectRunner
from orchestra.kernel.effects import runner as runner_module
from orchestra.kernel.gitops import GitOps
from orchestra.kernel.pending import WAKE_TYPES, describe_event
from orchestra.kernel.recovery import plan_recovery
from orchestra.kernel.reducers import replay
from orchestra.kernel.reducers.state import TaskRecord, TaskStatus
from orchestra.kernel.review import build_review_spec, next_task_id
from orchestra.schemas.common import Vendor
from orchestra.schemas.events import EventType, UserActor
from orchestra.schemas.payloads import (
    BranchCreated,
    MissionActivated,
    MissionCreated,
    ReviewCompleted,
    ReviewRequested,
    TaskAccepted,
    TaskChecksCompleted,
    TaskDispatched,
    TaskQueued,
    TaskReported,
    TaskStarted,
    TaskSubmitted,
    TaskVerified,
    typed_draft,
)
from orchestra.schemas.review import ReviewFinding, Severity
from orchestra.schemas.spec import ReviewPolicy, TaskKind, TaskSpec

from support import checks, mission_spec, report

AUTHOR = "T-0001"
FINDING = ReviewFinding(
    severity=Severity.MAJOR,
    file="src/a.py",
    line=1,
    issue="The constant is wrong.",
    suggestion="Set x to 2.",
)


class Scripted(FakeDriver):
    def __init__(self, vendor: Vendor) -> None:
        super().__init__((), vendor=vendor)

    def use(self, *steps: ScriptStep) -> None:
        self._script.extend(steps)

    def sends(self) -> list[str]:
        return [call.input.text for call in self.calls if call.method == "send" and call.input]


def work(task: str, text: str) -> Reply:
    """An author's turn: write ``src/a.py`` and a valid report."""
    files = {"src/a.py": text}
    body = report(task).model_copy(update={"files_changed": tuple(files)})
    return Reply("delivered", delivery=Delivery(files, body.model_dump(mode="json")))


def verdict(
    verdict: str, *findings: ReviewFinding, extra: Mapping[str, JsonValue] | None = None
) -> Reply:
    """A reviewer's turn: only ``review.json``."""
    body: dict[str, JsonValue] = {
        "verdict": verdict,
        "findings": [finding.model_dump(mode="json") for finding in findings],
    }
    body.update(extra or {})
    return Reply("reviewed", delivery=ReviewDelivery({}, {}, attempt=None, review=body))


def reviewed_task(task: str = AUTHOR) -> TaskSpec:
    return runnable(task).model_copy(update={"review": ReviewPolicy.REQUIRED})


@dataclass(slots=True)
class Run:
    kernel: MemoryKernel
    runner: EffectRunner
    git: GitOps
    codex: Scripted
    claude: Scripted
    clock: ManualClock

    async def submit(self, spec: TaskSpec) -> None:
        await self.kernel.write(TaskSubmitted(spec=spec), branch=spec.branch)

    async def ask(self, task: str = AUTHOR, vendor: Vendor | None = None) -> None:
        """The user asks for an advisory review of ``task`` (REV-02)."""
        draft = typed_draft(
            ReviewRequested(task=task, vendor=vendor),
            actor=UserActor(entry="cli"),
            mission="M-0001",
            branch="B-01",
        )
        await self.kernel.emit(draft)

    async def settled(self) -> None:
        await asyncio.wait_for(self.runner.wait_idle(), 60)

    def status(self, task: str) -> TaskStatus:
        return self.kernel.state.tasks[task].status

    def kinds(self, kind: TaskKind) -> list[TaskRecord]:
        return [t for t in self.kernel.state.tasks.values() if t.spec.kind is kind]

    def reviews_of(self, task: str) -> list[TaskRecord]:
        return [t for t in self.kernel.state.tasks.values() if t.spec.review_of == task]

    def types(self) -> list[EventType]:
        return [event.type for event in self.kernel.events]

    async def worktree(self, task: str) -> Path:
        return await self.git.task_worktree("M-0001", task)

    async def text(self, task: str, *parts: str) -> str:
        path = (await self.worktree(task)).joinpath(*parts)
        return path.read_text(encoding="utf-8")


async def init_repo(path: Path) -> None:
    path.mkdir()
    executable = shutil.which("git")
    assert executable is not None
    for args in (
        ("init", "-b", "main"),
        ("config", "user.name", "Orchestra Test"),
        ("config", "user.email", "orchestra@example.invalid"),
        ("commit", "--allow-empty", "-m", "baseline"),
    ):
        await asyncio.to_thread(
            subprocess.run, (executable, *args), cwd=path, capture_output=True, check=True
        )


async def start_mission(kernel: MemoryKernel) -> None:
    await kernel.write(MissionCreated(spec=mission_spec()))
    await kernel.write(MissionActivated())
    await kernel.write(BranchCreated(title="main"), branch="B-01")


@pytest.fixture
async def run(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> AsyncIterator[Run]:
    monkeypatch.setenv("GIT_CONFIG_NOSYSTEM", "1")
    monkeypatch.setenv("GIT_CONFIG_GLOBAL", str(tmp_path / "test.gitconfig"))
    monkeypatch.setenv("HOME", str(tmp_path))
    monkeypatch.setenv("USERPROFILE", str(tmp_path))
    await init_repo(tmp_path / "project")
    clock = ManualClock()
    kernel = MemoryKernel(clock)
    await start_mission(kernel)
    config = load_policy(tmp_path / "config")
    limits = config.global_config.concurrency.model_copy(
        update={"claude": 1, "codex": 1, "agy": 1, "total": 1}
    )
    settings: dict[str, object] = {"concurrency": limits}
    config = config.model_copy(
        update={"global_config": config.global_config.model_copy(update=settings)}
    )
    git = GitOps(tmp_path / "project", tmp_path / "worktrees")
    codex, claude = Scripted(Vendor.CODEX), Scripted(Vendor.CLAUDE)
    runner = EffectRunner(
        kernel,
        kernel,
        config,
        git=git,
        drivers={Vendor.CODEX: codex, Vendor.CLAUDE: claude},
        clock=clock,
    )
    try:
        yield Run(kernel, runner, git, codex, claude, clock)
    finally:
        await runner.close()


# ---------------------------------------------------------------------------- no automatic review


@pytest.mark.parametrize("policy", list(ReviewPolicy))
async def test_passing_checks_verify_the_task_with_no_review_whatever_its_policy(
    run: Run, policy: ReviewPolicy
) -> None:
    run.codex.use(work(AUTHOR, "x = 1\n"))
    await run.submit(runnable(AUTHOR).model_copy(update={"review": policy}))
    await run.settled()

    assert run.status(AUTHOR) is TaskStatus.VERIFIED
    assert [t.spec.id for t in run.kernel.state.tasks.values()] == [AUTHOR]  # no review task
    assert not run.claude.calls
    assert not any(t.startswith("review.") for t in run.types())
    assert run.kernel.state.tasks[AUTHOR].review_pending is False


async def test_work_without_checks_is_verified_too(run: Run) -> None:
    run.codex.use(work(AUTHOR, "x = 1\n"))
    spec = runnable(AUTHOR).model_copy(update={"checks": (), "kind": TaskKind.RESEARCH})
    await run.submit(spec)
    await run.settled()
    assert run.status(AUTHOR) is TaskStatus.VERIFIED and not run.reviews_of(AUTHOR)


# ---------------------------------------------------------------------------- advisory review


async def test_a_requested_review_is_advisory_cheap_and_from_another_vendor(run: Run) -> None:
    run.codex.use(work(AUTHOR, "x = 1\n"))
    run.claude.use(verdict("approve"))
    await run.submit(reviewed_task())
    await run.settled()
    await run.ask()
    await run.settled()

    (review,) = run.reviews_of(AUTHOR)
    assert review.spec.kind is TaskKind.REVIEW and review.status is TaskStatus.VERIFIED
    assert review.vendor is Vendor.CLAUDE  # another vendor than the author's codex
    assert (review.model, review.effort) == ("claude-haiku-5-5", "medium")  # the cheapest rung
    author = run.kernel.state.tasks[AUTHOR]
    assert author.status is TaskStatus.VERIFIED and author.vendor is Vendor.CODEX
    assert (author.review_verdict, author.review_pending) == ("approve", False)
    order = [t for t in run.types() if t.startswith(("review.", "task.verified", "task.submitted"))]
    assert order == [
        EventType.TASK_SUBMITTED,  # the author's task
        EventType.TASK_VERIFIED,  # the author's task: no review in between
        EventType.REVIEW_REQUESTED,
        EventType.TASK_SUBMITTED,  # the review task
        EventType.REVIEW_COMPLETED,
        EventType.TASK_VERIFIED,  # the review task
    ]
    # The reviewer found the change, the diff and a read-only, advisory contract.
    assert await run.text(review.spec.id, "src", "a.py") == "x = 1\n"
    assert "+++ b/src/a.py" in await run.text(review.spec.id, ".orchestra-task", "diff.patch")
    context = await run.text(review.spec.id, ".orchestra-task", "context.md")
    assert "do the thing" in context and "shell: `exit 0` passed" in context
    assert "advisory" in context
    contract = await run.text(review.spec.id, ".orchestra-task", "contract.md")
    assert (
        "(review)" in contract
        and "read-only" in contract
        and "advice for the commander" in contract
    )
    assert replay(run.kernel.events) == run.kernel.state


async def test_requested_changes_are_only_an_opinion_for_the_commander(run: Run) -> None:
    run.codex.use(work(AUTHOR, "x = 1\n"))
    run.claude.use(verdict("request_changes", FINDING))
    await run.submit(reviewed_task())
    await run.settled()
    await run.ask()
    await run.settled()

    state = run.kernel.state
    assert [t.spec.id for t in state.tasks.values()] == [AUTHOR, "T-0002"]  # no fix task
    author = state.tasks[AUTHOR]
    assert author.status is TaskStatus.VERIFIED  # untouched by the opinion
    assert (author.review_verdict, author.review_findings) == ("request_changes", (FINDING,))
    assert state.tasks["T-0002"].status is TaskStatus.VERIFIED
    assert len(run.codex.sends()) == 1  # nobody was asked to fix anything
    assert not run.kinds(TaskKind.FIX)
    # The commander is woken with the conclusion in the line it reads.
    (completed,) = [e for e in run.kernel.events if e.type is EventType.REVIEW_COMPLETED]
    line = describe_event(completed)
    assert "The constant is wrong." in line and "只是意见" in line
    assert completed.type in WAKE_TYPES


async def test_the_commander_may_name_the_reviewing_vendor(run: Run) -> None:
    run.codex.use(work(AUTHOR, "x = 1\n"), verdict("approve"))
    await run.submit(reviewed_task())
    await run.settled()
    await run.ask(vendor=Vendor.CODEX)  # even the author's own vendor
    await run.settled()
    (review,) = run.reviews_of(AUTHOR)
    assert review.vendor is Vendor.CODEX and review.status is TaskStatus.VERIFIED
    assert run.status(AUTHOR) is TaskStatus.VERIFIED


async def test_a_second_opinion_may_be_asked_for_after_the_first(run: Run) -> None:
    run.codex.use(work(AUTHOR, "x = 1\n"))
    run.claude.use(verdict("approve"), verdict("request_changes", FINDING))
    await run.submit(reviewed_task())
    await run.settled()
    await run.ask()
    await run.settled()
    await run.ask()
    await run.settled()
    assert [t.spec.id for t in run.reviews_of(AUTHOR)] == ["T-0002", "T-0003"]
    assert run.status(AUTHOR) is TaskStatus.VERIFIED
    assert run.kernel.state.tasks[AUTHOR].review_round == 2
    assert run.kernel.state.tasks[AUTHOR].review_verdict == "request_changes"


# ---------------------------------------------------------------------------- bad deliveries


@pytest.mark.parametrize(
    ("reply", "reason", "excerpt"),
    [
        (Reply("no file", delivery=Delivery({}, {}, attempt=None)), "review.json", False),
        (verdict("maybe"), "verdict", True),
        (verdict("request_changes"), "at least one finding", True),
        (verdict("approve", extra={"mood": "fine"}), "mood", True),
    ],
    ids=["missing", "unknown-verdict", "no-findings", "unknown-field"],
)
async def test_an_unusable_review_fails_only_the_review_and_can_be_asked_again(
    run: Run, reply: Reply, reason: str, excerpt: bool
) -> None:
    run.codex.use(work(AUTHOR, "x = 1\n"))
    run.claude.use(reply, verdict("approve"))
    await run.submit(reviewed_task())
    await run.settled()
    await run.ask()
    await run.settled()

    state = run.kernel.state
    bad = state.tasks["T-0002"]
    assert bad.status is TaskStatus.FAILED
    assert "Incomplete delivery" in (bad.end_reason or "") and reason in (bad.end_reason or "")
    # What the reviewer wrote still reaches the commander through the failure reason.
    assert ("What it wrote" in (bad.end_reason or "")) is excerpt
    waiting = state.tasks[AUTHOR]  # nothing was concluded: the task itself never moved
    assert (waiting.status, waiting.review_pending) == (TaskStatus.VERIFIED, True)
    assert waiting.review_verdict is None
    assert len(run.reviews_of(AUTHOR)) == 1  # no automatic second review

    await run.ask()  # asked for again
    await run.settled()
    assert [t.spec.id for t in run.reviews_of(AUTHOR)] == ["T-0002", "T-0003"]
    assert run.status("T-0003") is TaskStatus.VERIFIED and run.status(AUTHOR) is TaskStatus.VERIFIED
    assert run.kernel.state.tasks[AUTHOR].review_round == 1  # asking again did not use up a round


async def test_a_reviewer_who_edits_files_fails_the_review_not_the_task(run: Run) -> None:
    run.codex.use(work(AUTHOR, "x = 1\n"))
    approval: dict[str, JsonValue] = {"verdict": "approve", "findings": []}
    meddling = ReviewDelivery({"notes.txt": "my edits\n"}, {}, attempt=None, review=approval)
    run.claude.use(Reply("reviewed", delivery=meddling))
    await run.submit(reviewed_task())
    await run.settled()
    await run.ask()
    await run.settled()
    bad = run.kernel.state.tasks["T-0002"]
    assert bad.status is TaskStatus.FAILED and "notes.txt" in (bad.end_reason or "")
    assert run.status(AUTHOR) is TaskStatus.VERIFIED  # an edited review judges nothing


async def test_a_task_number_taken_meanwhile_is_skipped(
    run: Run, monkeypatch: pytest.MonkeyPatch
) -> None:
    run.codex.use(work(AUTHOR, "x = 1\n"))
    run.claude.use(verdict("approve"))
    await run.submit(reviewed_task())
    await run.settled()
    offered: list[str] = []

    def crowded(tasks: Iterable[str]) -> str:
        offered.append("T-0001" if not offered else next_task_id(tasks))  # T-0001 is taken
        return offered[-1]

    monkeypatch.setattr(runner_module, "next_task_id", crowded)
    await run.ask()
    await run.settled()
    assert offered == ["T-0001", "T-0002"] and run.status("T-0002") is TaskStatus.VERIFIED


async def test_without_a_free_task_number_the_review_is_not_made_and_the_task_stays(
    run: Run, monkeypatch: pytest.MonkeyPatch
) -> None:
    run.codex.use(work(AUTHOR, "x = 1\n"))
    await run.submit(reviewed_task())
    await run.settled()

    def taken(tasks: Iterable[str]) -> str:
        return "T-0001"

    monkeypatch.setattr(runner_module, "next_task_id", taken)
    await run.ask()
    await run.settled()
    assert run.status(AUTHOR) is TaskStatus.VERIFIED and not run.reviews_of(AUTHOR)


# ---------------------------------------------------------------------------- restart


async def finished_delivery(run: Run, task: str = AUTHOR, *, verified: bool = True) -> TaskRecord:
    """Write the author's events by hand, as a log a crash left behind: up to ``verified``, or
    (an old log) up to ``verifying``."""
    spec = reviewed_task(task)
    kernel = run.kernel
    await run.submit(spec)
    await kernel.write(TaskQueued(task=task), branch="B-01")
    route = TaskDispatched(task=task, vendor=Vendor.CODEX, model="sol", reason="execute")
    await kernel.write(route, branch="B-01")
    await kernel.write(TaskAccepted(task=task, session="s"), branch="B-01")
    await kernel.write(TaskStarted(task=task), branch="B-01")
    await kernel.write(TaskReported(report=report(task)), branch="B-01")
    await kernel.write(TaskChecksCompleted(checks=checks(task, spec)), branch="B-01")
    if verified:
        await kernel.write(TaskVerified(task=task), branch="B-01")
    return kernel.state.tasks[task]


async def restart(run: Run, tmp_path: Path) -> EffectRunner:
    """A new runner over the same log, resumed the way ``live_effects`` does it."""
    await run.runner.close()
    plan = plan_recovery(run.kernel.state, run.kernel.events)
    config = load_policy(tmp_path / "config")
    runner = EffectRunner(
        run.kernel,
        run.kernel,
        config,
        git=run.git,
        drivers={},
        clock=run.clock,
        resolved=plan.resolved,
        drivers_enabled=False,
    )
    for trigger in plan.pending:
        await runner.on_event(trigger, run.kernel.state)
    await runner.wait_idle()
    return runner


async def test_a_restart_after_review_requested_submits_exactly_one_review(
    run: Run, tmp_path: Path
) -> None:
    await finished_delivery(run)
    await run.ask(vendor=Vendor.AGY)  # the crash came here
    await run.runner.close()
    assert not run.reviews_of(AUTHOR)
    for _ in range(2):  # a second restart finds the review task and adds nothing
        run.runner = await restart(run, tmp_path)
        assert [t.spec.id for t in run.reviews_of(AUTHOR)] == ["T-0002"]
        assert run.status("T-0002") is TaskStatus.DISPATCHED  # queued, routed; no drivers here
        assert run.kernel.state.tasks["T-0002"].vendor is Vendor.AGY  # the commander's choice
    assert run.status(AUTHOR) is TaskStatus.VERIFIED
    await run.runner.close()


async def test_a_restart_after_a_failed_review_does_not_ask_again(run: Run, tmp_path: Path) -> None:
    run.codex.use(work(AUTHOR, "x = 1\n"))
    run.claude.use(Reply("no file", delivery=Delivery({}, {}, attempt=None)))
    await run.submit(reviewed_task())
    await run.settled()
    await run.ask()
    await run.settled()
    assert run.status("T-0002") is TaskStatus.FAILED
    run.runner = await restart(run, tmp_path)
    assert len(run.reviews_of(AUTHOR)) == 1
    await run.runner.close()


# ---------------------------------------------------------------------------- old logs


async def test_a_review_in_flight_at_upgrade_ends_as_advice_and_verifies_the_task(
    run: Run, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Before T-063 the kernel asked for the review of a task in ``verifying`` itself. A log
    that stopped there is finished by the new kernel: the opinion is delivered, no fix task is
    made, and the task is verified. The old kernel is simulated by its own step."""
    current = EffectRunner._after_checks  # pyright: ignore[reportPrivateUsage]

    async def old_after_checks(self: EffectRunner, effect: Any, payload: Any) -> None:
        spec = effect.record.spec
        if spec.kind is not TaskKind.REVIEW and payload.checks.passed:
            await self._emit(effect, ReviewRequested(task=spec.id))  # pyright: ignore
        else:
            await current(self, effect, payload)

    monkeypatch.setattr(EffectRunner, "_after_checks", old_after_checks)
    run.codex.use(work(AUTHOR, "x = 1\n"))
    run.claude.use(verdict("request_changes", FINDING))
    await run.submit(reviewed_task())
    await run.settled()

    state = run.kernel.state
    assert [t.spec.id for t in state.tasks.values()] == [AUTHOR, "T-0002"]
    assert state.tasks[AUTHOR].status is TaskStatus.VERIFIED
    assert state.tasks[AUTHOR].review_verdict == "request_changes"
    assert state.tasks["T-0002"].status is TaskStatus.VERIFIED
    assert replay(run.kernel.events) == state


async def test_a_restart_after_an_old_verdict_verifies_the_task_and_makes_no_fix(
    run: Run, tmp_path: Path
) -> None:
    kernel = run.kernel
    await finished_delivery(run, verified=False)
    await kernel.write(ReviewRequested(task=AUTHOR), branch="B-01")
    review = build_review_spec(kernel.state.tasks[AUTHOR], next_task_id(kernel.state.tasks))
    await run.submit(review)
    await kernel.write(TaskQueued(task=review.id), branch="B-01")
    route = TaskDispatched(task=review.id, vendor=Vendor.CLAUDE, model="sonnet", reason="review")
    await kernel.write(route, branch="B-01")
    done = ReviewCompleted(
        task=AUTHOR, review_task=review.id, verdict="request_changes", findings=(FINDING,)
    )
    await kernel.write(done, branch="B-01")  # the crash came here
    for _ in range(2):
        run.runner = await restart(run, tmp_path)
        assert not run.kinds(TaskKind.FIX)
        assert run.status(AUTHOR) is TaskStatus.VERIFIED
    await run.runner.close()
