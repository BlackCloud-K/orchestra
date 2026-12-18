"""Helpers shared by tests (importable because pytest puts tests/ on sys.path)."""

import asyncio
import json
import re
from collections.abc import Callable
from datetime import UTC, datetime
from pathlib import Path
from typing import Any, Protocol, cast

import pytest
import yaml

from orchestra.kernel.config import ensure_default_configs
from orchestra.kernel.core import Kernel
from orchestra.kernel.ids import encode_ulid
from orchestra.kernel.reducers import InvalidEventError, KernelState, check, initial_state, reduce
from orchestra.kernel.reducers.state import TaskStatus
from orchestra.schemas.checks import CheckResult, CheckSpec, ChecksReport
from orchestra.schemas.common import Vendor
from orchestra.schemas.decision import DecisionLevel, DecisionRecord, Resolution
from orchestra.schemas.events import (
    Actor,
    BrainActor,
    Event,
    EventDraft,
    EventType,
    KernelActor,
    UserActor,
)
from orchestra.schemas.mission import Budget, MissionSpec, Mode
from orchestra.schemas.payloads import (
    ApprovalKind,
    ApprovalRequested,
    BranchCreated,
    DecisionRecorded,
    InterruptReason,
    MissionActivated,
    MissionCreated,
    Payload,
    SeatClaimed,
    SessionIdentity,
    TaskAccepted,
    TaskBlocked,
    TaskCancelled,
    TaskChecksCompleted,
    TaskDispatched,
    TaskFailed,
    TaskInterrupted,
    TaskQueued,
    TaskRejected,
    TaskReported,
    TaskStarted,
    TaskSubmitted,
    TaskVerified,
    typed_draft,
)
from orchestra.schemas.report import Confidence, SelfCheck, WorkerReport
from orchestra.schemas.spec import (
    DecisionRef,
    ReviewPolicy,
    TaskInputs,
    TaskKind,
    TaskSize,
    TaskSpec,
)

TS = datetime(2026, 12, 7, 21, 3, 11, tzinfo=UTC)

USER = UserActor(entry="console")
KERNEL = KernelActor()
COMMANDER_ID = SessionIdentity(entry="claude-code", harness=Vendor.CLAUDE, session_key="sess-a")
COMMANDER = BrainActor(vendor=Vendor.CLAUDE, session="sess-a")
OTHER_ID = SessionIdentity(entry="agy", harness=Vendor.AGY, session_key="conv-b")
OTHER = BrainActor(vendor=Vendor.AGY, session="conv-b")
TOKEN = "ab" * 32


def make_draft(n: int = 0) -> EventDraft:
    """A minimal valid draft; ``n`` lands in the payload so drafts are distinguishable."""
    return EventDraft(type=EventType.TIMER_FIRED, actor=KernelActor(), payload={"n": n})


# ---------------------------------------------------------------------------- documents


def mission_spec(mission: str = "M-0001", **overrides: object) -> MissionSpec:
    data: dict[str, object] = {
        "id": mission,
        "title": "Reproduce and improve the baseline",
        "mode": Mode.EXPLORE,
        "goal": "Beat the baseline on dataset X",
        "success_criteria": ("val_acc above 0.9",),
        "budget": Budget(claude_weekly_pct=30, codex_weekly_pct=50, agy_weekly_pct=40),
    }
    data.update(overrides)
    return MissionSpec.model_validate(data)


def task_spec(
    task: str,
    *,
    mission: str = "M-0001",
    branch: str = "B-01",
    upstream: tuple[str, ...] = (),
    decision: DecisionRef | None = None,
    checks: int = 1,
    review: ReviewPolicy = ReviewPolicy.AUTO,
    kind: TaskKind | None = None,
) -> TaskSpec:
    return TaskSpec(
        id=task,
        mission=mission,
        branch=branch,
        from_decision=decision,
        kind=kind or (TaskKind.IMPLEMENT if checks else TaskKind.RESEARCH),
        title=f"work {task}",
        objective="do the thing",
        inputs=TaskInputs(upstream=upstream),
        checks=tuple(CheckSpec(name=f"c{i}", cmd="pytest -q", timeout_s=60) for i in range(checks)),
        size=TaskSize.S,
        review=review,
    )


def decision(
    did: str = "D-0001",
    version: int = 1,
    *,
    mission: str = "M-0001",
    supersedes: DecisionRef | None = None,
    level: DecisionLevel = DecisionLevel.L2,
) -> DecisionRecord:
    return DecisionRecord(
        id=did,
        version=version,
        mission=mission,
        level=level,
        title=f"decision {did} v{version}",
        rationale="because",
        resolution=Resolution.COMMANDER,
        supersedes=supersedes,
    )


def report(task: str, *, questions: tuple[str, ...] = ()) -> WorkerReport:
    return WorkerReport(
        task=task,
        summary="done",
        self_check=SelfCheck(passed=True),
        confidence=Confidence.HIGH,
        questions=questions,
    )


def checks(task: str, spec: TaskSpec, *, passed: bool = True) -> ChecksReport:
    return ChecksReport(
        task=task,
        results=tuple(
            CheckResult(name=c.name, passed=passed, exit_code=0 if passed else 1, duration_ms=5)
            for c in spec.checks
        ),
    )


# ---------------------------------------------------------------------------- running events


def commit(draft: EventDraft, seq: int) -> Event:
    return Event.commit(draft, seq=seq, id=encode_ulid(seq), ts=TS)


class Run:
    """Applies events the way the kernel will: ``check`` the draft, commit, ``reduce``."""

    def __init__(self) -> None:
        self.state: KernelState = initial_state()
        self.events: list[Event] = []

    def draft(
        self,
        payload: Payload,
        *,
        actor: Actor = USER,
        mission: str | None = "M-0001",
        branch: str | None = None,
    ) -> EventDraft:
        return typed_draft(payload, actor=actor, mission=mission, branch=branch)

    def do(
        self,
        payload: Payload,
        *,
        actor: Actor = USER,
        mission: str | None = "M-0001",
        branch: str | None = None,
    ) -> KernelState:
        return self.do_draft(self.draft(payload, actor=actor, mission=mission, branch=branch))

    def do_draft(self, draft: EventDraft) -> KernelState:
        checked = check(self.state, draft)
        event = commit(draft, self.state.seq + 1)
        reduced = reduce(self.state, event)
        assert reduced == checked
        self.state = reduced
        self.events.append(event)
        return reduced

    def reject(
        self,
        payload: Payload,
        *,
        actor: Actor = USER,
        mission: str | None = "M-0001",
        branch: str | None = None,
    ) -> InvalidEventError:
        return self.reject_draft(self.draft(payload, actor=actor, mission=mission, branch=branch))

    def reject_draft(self, draft: EventDraft) -> InvalidEventError:
        before = self.state.model_dump_json()
        with pytest.raises(InvalidEventError) as info:
            check(self.state, draft)
        assert self.state.model_dump_json() == before
        assert info.value.reason
        assert info.value.hint
        return info.value

    def status(self, task: str) -> TaskStatus:
        return self.state.tasks[task].status

    # -------------------------------------------------------------- common setups

    def mission(self, mission: str = "M-0001", *, activate: bool = True, seat: bool = True) -> None:
        self.do(MissionCreated(spec=mission_spec(mission)), mission=mission)
        self.do(BranchCreated(title="main line"), mission=mission, branch="B-01")
        if activate:
            self.do(MissionActivated(), mission=mission)
        if seat:
            self.do(
                SeatClaimed(holder=COMMANDER_ID, token_sha256=TOKEN),
                actor=COMMANDER,
                mission=mission,
            )

    def decide(self, did: str = "D-0001", *, mission: str = "M-0001") -> DecisionRef:
        record = decision(did, mission=mission)
        self.do(DecisionRecorded(record=record), actor=COMMANDER, mission=mission)
        return record.ref

    def submit(self, spec: TaskSpec, *, actor: Actor = COMMANDER) -> None:
        self.do(TaskSubmitted(spec=spec), actor=actor, mission=spec.mission)

    def drive(self, task: str, target: TaskStatus, *, approval: bool = False) -> None:
        """Move a just-submitted task to ``target`` along the normal path.

        For ``blocked``: by a pending approval if ``approval``, else by report questions.
        """
        path = ["approval"] if target is TaskStatus.BLOCKED and approval else _PATHS[target]
        mission = self.state.tasks[task].spec.mission
        for step in path:
            self.do(step_payload(self, task, step), actor=KERNEL, mission=mission)
        assert self.status(task) is target, (task, self.status(task), target)


_RUN = ["queued", "dispatched", "accepted", "started"]
_PATHS: dict[TaskStatus, list[str]] = {
    TaskStatus.SUBMITTED: [],
    TaskStatus.REJECTED: ["rejected"],
    TaskStatus.WAITING_DEPS: ["queued"],
    TaskStatus.READY: ["queued"],
    TaskStatus.DISPATCHED: _RUN[:2],
    TaskStatus.ACCEPTED: _RUN[:3],
    TaskStatus.RUNNING: _RUN,
    TaskStatus.PAUSED_QUOTA: [*_RUN, "rate_limited"],
    TaskStatus.INTERRUPTED: [*_RUN, "crashed"],
    TaskStatus.REPORTED: [*_RUN, "reported"],
    TaskStatus.BLOCKED: [*_RUN, "reported", "blocked"],
    TaskStatus.VERIFYING: [*_RUN, "reported", "checks"],
    TaskStatus.VERIFIED: [*_RUN, "reported", "checks", "verified"],
    TaskStatus.FAILED: [*_RUN, "reported", "checks", "failed"],
    TaskStatus.CANCELLED: ["cancelled"],
}


class HasState(Protocol):
    @property
    def state(self) -> KernelState: ...


async def drive_kernel(
    kernel: Kernel, task: str, target: TaskStatus, *, vendor: Vendor = Vendor.CODEX
) -> None:
    """Move a just-submitted task of a live kernel to ``target`` (the kernel's own events)."""
    mission = kernel.state.tasks[task].spec.mission
    branch = kernel.state.tasks[task].spec.branch
    for step in _PATHS[target]:
        payload = step_payload(kernel, task, step, vendor=vendor)
        await kernel.emit(typed_draft(payload, actor=KERNEL, mission=mission, branch=branch))
    assert kernel.state.tasks[task].status is target


def step_payload(run: HasState, task: str, step: str, *, vendor: Vendor = Vendor.CODEX) -> Payload:
    """The payload of one named step of :meth:`Run.drive`."""
    spec = run.state.tasks[task].spec
    approval = f"A-{len(run.state.approvals) + 1:04d}"
    builders: dict[str, Callable[[], Payload]] = {
        "queued": lambda: TaskQueued(task=task),
        "rejected": lambda: TaskRejected(task=task, reason="inputs missing"),
        "dispatched": lambda: TaskDispatched(
            task=task, vendor=vendor, model="sol", reason="default"
        ),
        "accepted": lambda: TaskAccepted(task=task, session="thr-1"),
        "started": lambda: TaskStarted(task=task),
        "rate_limited": lambda: TaskInterrupted(task=task, reason=InterruptReason.RATE_LIMITED),
        "crashed": lambda: TaskInterrupted(task=task, reason=InterruptReason.CRASHED),
        "reported": lambda: TaskReported(report=report(task)),
        "blocked": lambda: TaskBlocked(task=task, questions=("which file?",)),
        "checks": lambda: TaskChecksCompleted(checks=checks(task, spec)),
        "verified": lambda: TaskVerified(task=task),
        "failed": lambda: TaskFailed(task=task, reason="checks failed"),
        "cancelled": lambda: TaskCancelled(task=task, reason="not needed"),
        "approval": lambda: ApprovalRequested(
            approval=approval,
            kind=ApprovalKind.TASK_OVER_QUOTA,
            question=f"Run {task}? It may use 25% of the weekly quota.",
            task=task,
        ),
    }
    return builders[step]()


def as_draft(event: Event) -> EventDraft:
    """The draft a committed event was made from (for re-appending to another store)."""
    return EventDraft.model_validate(event.model_dump(exclude={"v", "seq", "id", "ts"}))


def sample_run() -> Run:
    """A short but varied history: missions, a decision, tasks in several states."""
    run = Run()
    run.mission()
    ref = run.decide()
    run.submit(task_spec("T-0001", decision=ref))
    run.submit(task_spec("T-0002", upstream=("T-0001",)))
    run.drive("T-0001", TaskStatus.VERIFIED)
    run.drive("T-0002", TaskStatus.RUNNING)
    run.submit(task_spec("T-0003"))
    run.drive("T-0003", TaskStatus.BLOCKED, approval=True)
    return run


def write_default_configs(config_dir: Path) -> tuple[dict[str, Any], dict[str, Any]]:
    """Populate ``config_dir`` with default YAML files and return their parsed dicts."""
    ensure_default_configs(config_dir)
    global_raw: object = yaml.safe_load((config_dir / "config.yaml").read_text(encoding="utf-8"))
    routing_raw: object = yaml.safe_load((config_dir / "routing.yaml").read_text(encoding="utf-8"))
    assert isinstance(global_raw, dict)
    assert isinstance(routing_raw, dict)
    return cast("dict[str, Any]", global_raw), cast("dict[str, Any]", routing_raw)


def dump_yaml(path: Path, data: dict[str, Any]) -> None:
    """Write ``data`` as UTF-8 LF YAML (JSON-formatted YAML 1.2) to ``path``."""
    text = json.dumps(data, indent=2, ensure_ascii=False) + "\n"
    path.write_text(text, encoding="utf-8", newline="\n")


def plain(text: str) -> str:
    """``text`` without colour codes. On GitHub Actions typer colours help output even when it is
    captured, and the codes split option names such as ``--format``."""
    return re.sub(r"\x1b\[[0-9;]*m", "", text)


async def poll_until(predicate: Callable[[], bool], limit: float = 20.0) -> None:
    """Wait for ``predicate`` on state that a subprocess changes and no event announces."""
    async with asyncio.timeout(limit):
        while not predicate():  # noqa: ASYNC110 - nothing to await; the change has no signal
            await asyncio.sleep(0.01)
