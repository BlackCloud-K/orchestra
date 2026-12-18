"""Red lines the kernel recognises by itself (DEC-03, DEC-04, DEC-07, QTA-04, QTA-05).

The scheduler turns a dispatch that crosses a red line into an approval request; the task waits
in ``blocked`` until the user answers, while unrelated tasks go on. Changes of the metrics are
caught by the ``PATCH /missions/{id}`` command (see ``test_commander_api.py``); merging into the
project's mainline cannot happen at all, which the last tests pin down.
"""

from pathlib import Path

import pytest

from effects_support import load_policy, runnable
from orchestra.kernel import gitops
from orchestra.kernel.config import LoadedConfigs
from orchestra.kernel.gitops import GitOpsError, integration_branch
from orchestra.kernel.redlines import mission_update_redline, next_approval_id
from orchestra.kernel.reducers.state import ApprovalStatus, TaskStatus
from orchestra.kernel.scheduler import schedule
from orchestra.schemas.common import Vendor
from orchestra.schemas.config import TaskSize
from orchestra.schemas.events import EventDraft
from orchestra.schemas.mission import Budget
from orchestra.schemas.payloads import (
    ApprovalKind,
    ApprovalRequested,
    ApprovalResolved,
    BranchCreated,
    ConsentChannel,
    MissionActivated,
    MissionCreated,
    SeatClaimed,
    TaskDispatched,
    UserConsent,
    parse_payload,
)
from orchestra.schemas.spec import Declares
from orchestra.schemas.spec import TaskSize as SpecSize

from support import COMMANDER, COMMANDER_ID, TOKEN, USER, Run, mission_spec

S = TaskStatus
CLICK = UserConsent(channel=ConsentChannel.CONSOLE)


def estimates(config: LoadedConfigs, **weekly: float) -> LoadedConfigs:
    """``config`` with the codex weekly estimate of each size given as ``S=..``, ``M=..``."""
    table = {size: dict(pairs) for size, pairs in config.routing.cost_estimates.items()}
    for size, pct in weekly.items():
        table[TaskSize(size)][Vendor.CODEX] = (0.0, pct)
    return config.model_copy(
        update={"routing": config.routing.model_copy(update={"cost_estimates": table})}
    )


def start(budget: Budget | None = None) -> Run:
    run = Run()
    spec = mission_spec(budget=budget) if budget is not None else mission_spec()
    run.do(MissionCreated(spec=spec))
    run.do(BranchCreated(title="main line"), branch="B-01")
    run.do(MissionActivated())
    run.do(SeatClaimed(holder=COMMANDER_ID, token_sha256=TOKEN), actor=COMMANDER)
    return run


def ready(run: Run, task: str, size: str = "S", **changes: object) -> None:
    spec = runnable(task).model_copy(update={"size": SpecSize(size), **changes})
    run.submit(spec)
    run.drive(task, S.READY)


def apply_all(run: Run, drafts: tuple[EventDraft, ...]) -> None:
    for draft in drafts:
        run.do_draft(draft)


def asked(drafts: tuple[EventDraft, ...]) -> list[ApprovalRequested]:
    found = [parse_payload(d.type, d.payload) for d in drafts]
    return [p for p in found if isinstance(p, ApprovalRequested)]


def dispatched(drafts: tuple[EventDraft, ...]) -> list[str]:
    found = [parse_payload(d.type, d.payload) for d in drafts]
    return [p.task for p in found if isinstance(p, TaskDispatched)]


def resolve(run: Run, approval: str, *, approved: bool) -> None:
    mission = run.state.approvals[approval].mission
    run.do(ApprovalResolved(approval=approval, approved=approved, consent=CLICK), actor=USER)
    assert run.state.approvals[approval].mission == mission


# ---------------------------------------------------------------------------- 20% of a pool


def test_a_task_above_the_per_task_limit_is_held_for_approval(tmp_path: Path) -> None:
    config = estimates(load_policy(tmp_path), S=25, M=2)
    run = start()
    ready(run, "T-0001", "S")  # expected to use 25% of the weekly pool: over the 20% line
    ready(run, "T-0002", "M")  # 2%: unrelated, goes on
    drafts = schedule(run.state, config)
    (request,) = asked(drafts)
    assert request.kind is ApprovalKind.TASK_OVER_QUOTA
    assert request.task == "T-0001"
    assert "25%" in request.question
    assert dispatched(drafts) == ["T-0002"]
    apply_all(run, drafts)
    assert run.status("T-0001") is S.BLOCKED  # DEC-07: stays put, nothing runs it
    assert run.state.tasks["T-0001"].blocked_by_approval == request.approval
    assert run.status("T-0002") is S.DISPATCHED
    assert schedule(run.state, config) == ()  # nothing is asked twice


def test_an_approved_expensive_task_runs_and_is_not_asked_again(tmp_path: Path) -> None:
    config = estimates(load_policy(tmp_path), S=25)
    run = start()
    ready(run, "T-0001")
    apply_all(run, schedule(run.state, config))
    resolve(run, "A-0001", approved=True)
    assert run.state.approvals["A-0001"].status is ApprovalStatus.APPROVED
    assert run.status("T-0001") is S.READY
    drafts = schedule(run.state, config)
    assert asked(drafts) == []
    assert dispatched(drafts) == ["T-0001"]


def test_a_refused_expensive_task_is_cancelled(tmp_path: Path) -> None:
    config = estimates(load_policy(tmp_path), S=25)
    run = start()
    ready(run, "T-0001")
    apply_all(run, schedule(run.state, config))
    resolve(run, "A-0001", approved=False)
    assert run.status("T-0001") is S.CANCELLED
    assert schedule(run.state, config) == ()


def test_the_per_task_limit_is_configurable(tmp_path: Path) -> None:
    config = estimates(load_policy(tmp_path), S=25)
    quota = config.global_config.quota.model_copy(update={"task_redline_pct": 30})
    config = config.model_copy(
        update={"global_config": config.global_config.model_copy(update={"quota": quota})}
    )
    run = start()
    ready(run, "T-0001")
    assert dispatched(schedule(run.state, config)) == ["T-0001"]  # 25% is within a 30% limit


# ---------------------------------------------------------------------------- budget


def test_a_task_that_would_exceed_the_mission_budget_is_held(tmp_path: Path) -> None:
    config = estimates(load_policy(tmp_path), S=2)
    run = start(Budget(claude_weekly_pct=30, codex_weekly_pct=3, agy_weekly_pct=30))
    ready(run, "T-0001")
    first = schedule(run.state, config)
    assert dispatched(first) == ["T-0001"]  # 2% of a 3% budget
    apply_all(run, first)
    ready(run, "T-0002")
    second = schedule(run.state, config)
    (request,) = asked(second)  # 2% already booked (its estimate) + 2% more is over 3%
    assert request.kind is ApprovalKind.OVER_BUDGET
    assert request.task == "T-0002"
    assert "3%" in request.question
    assert dispatched(second) == []


def test_an_approved_task_over_budget_runs(tmp_path: Path) -> None:
    config = estimates(load_policy(tmp_path), S=4)
    run = start(Budget(claude_weekly_pct=30, codex_weekly_pct=3, agy_weekly_pct=30))
    ready(run, "T-0001")
    (request,) = asked(schedule(run.state, config))
    assert request.kind is ApprovalKind.OVER_BUDGET
    apply_all(run, schedule(run.state, config))
    resolve(run, request.approval, approved=True)
    assert dispatched(schedule(run.state, config)) == ["T-0001"]


# ---------------------------------------------------------------------------- declared operations


@pytest.mark.parametrize(
    ("declares", "kind"),
    [
        (Declares(deletes_data=True), ApprovalKind.DELETE_DATA),
        (Declares(external_ops=True), ApprovalKind.EXTERNAL_OP),
    ],
)
def test_declared_deletion_and_outside_operations_need_approval(
    tmp_path: Path, declares: Declares, kind: ApprovalKind
) -> None:
    config = load_policy(tmp_path)
    run = start()
    ready(run, "T-0001", declares=declares)
    drafts = schedule(run.state, config)
    (request,) = asked(drafts)
    assert request.kind is kind
    assert dispatched(drafts) == []
    apply_all(run, drafts)
    assert run.status("T-0001") is S.BLOCKED
    resolve(run, request.approval, approved=True)
    assert dispatched(schedule(run.state, config)) == ["T-0001"]


# ---------------------------------------------------------------------------- numbering


def test_approval_ids_continue_after_the_existing_ones(tmp_path: Path) -> None:
    config = estimates(load_policy(tmp_path), S=25)
    run = start()
    assert next_approval_id(run.state) == "A-0001"
    ready(run, "T-0001")
    ready(run, "T-0002")
    requests = asked(schedule(run.state, config))
    assert [r.approval for r in requests] == ["A-0001", "A-0002"]  # two in one round
    apply_all(run, schedule(run.state, config))
    assert next_approval_id(run.state) == "A-0003"


# ---------------------------------------------------------------------------- metrics


def test_metric_rules_in_isolation() -> None:
    base = mission_spec(metrics=("acc", "f1"), primary_metric={"name": "acc", "direction": "max"})
    assert mission_update_redline(base, base) is None
    assert mission_update_redline(base, base.model_copy(update={"goal": "other"})) is None
    wider = base.model_copy(update={"metrics": ("acc", "f1", "auc")})
    assert mission_update_redline(base, wider) is None  # adding is free
    narrower = base.model_copy(update={"metrics": ("acc",)})
    red = mission_update_redline(base, narrower)
    assert red is not None
    assert red.kind is ApprovalKind.METRIC_CHANGE
    flipped = base.model_copy(update={"primary_metric": {"name": "acc", "direction": "min"}})
    other = mission_update_redline(base, mission_spec(metrics=("acc", "f1")))
    assert other is not None
    assert other.kind is ApprovalKind.PRIMARY_METRIC_CHANGE  # no primary metric any more
    del flipped


# ---------------------------------------------------------------------------- merge into main


def test_the_integration_target_is_never_a_protected_branch() -> None:
    """The kernel merges only into ``orchestra/<mission>/integration``; there is no command that
    names another target, so a merge into main cannot be requested (DEC-03)."""
    assert integration_branch("M-0001") == "orchestra/M-0001/integration"
    for branch in gitops.PROTECTED_BRANCHES:
        assert branch != integration_branch("M-0001")


def test_a_protected_integration_target_is_refused(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(gitops, "PROTECTED_BRANCHES", frozenset({"orchestra/M-0001/integration"}))
    with pytest.raises(GitOpsError, match="red line"):
        integration_branch("M-0001")
