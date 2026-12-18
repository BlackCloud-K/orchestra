"""Engineering cost defects (T-096, ACC-18).

1. Two ready work orders of one mission in the same round: each was compared with what was
   spent before the round, not with what the round had already placed, so both went out
   although together they exceed the mission's budget.
2. A work order that ran on Codex and was rerouted to Claude: its Codex spending was counted
   against Claude, the vendor of the latest dispatch.
"""

import json
from pathlib import Path

import pytest

from effects_support import load_policy, runnable
from orchestra.kernel.clock import ManualClock
from orchestra.kernel.config import LoadedConfigs
from orchestra.kernel.redlines import pool_spent_weekly_pct, spent_weekly_pct
from orchestra.kernel.reducers import STATE_VERSION, KernelState, initial_state, reduce, replay
from orchestra.kernel.reducers.state import MAX_ATTEMPTS_KEPT, TaskRecord, TaskStatus
from orchestra.kernel.scheduler import schedule
from orchestra.kernel.store import EventStore, restore, write_snapshot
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
    InterruptReason,
    MissionActivated,
    MissionCreated,
    SeatClaimed,
    TaskAccepted,
    TaskCostAttributed,
    TaskDispatched,
    TaskInterrupted,
    TaskReady,
    TaskStarted,
    UserConsent,
    parse_payload,
)
from orchestra.schemas.spec import TaskSize as SpecSize

from support import COMMANDER, COMMANDER_ID, KERNEL, TOKEN, USER, Run, as_draft, mission_spec

S = TaskStatus
BUDGET = Budget(claude_weekly_pct=30, codex_weekly_pct=3, agy_weekly_pct=30)
CLICK = UserConsent(channel=ConsentChannel.CONSOLE)


def estimates(config: LoadedConfigs, size: str = "S", **weekly: float) -> LoadedConfigs:
    """``config`` with the weekly estimate of ``size`` per vendor given as ``codex=..``."""
    table = {s: dict(pairs) for s, pairs in config.routing.cost_estimates.items()}
    for vendor, pct in weekly.items():
        table[TaskSize(size)][Vendor(vendor)] = (0.0, pct)
    return config.model_copy(
        update={"routing": config.routing.model_copy(update={"cost_estimates": table})}
    )


def start(budget: Budget = BUDGET) -> Run:
    run = Run()
    run.do(MissionCreated(spec=mission_spec(budget=budget)))
    run.do(BranchCreated(title="main line"), branch="B-01")
    run.do(MissionActivated())
    run.do(SeatClaimed(holder=COMMANDER_ID, token_sha256=TOKEN), actor=COMMANDER)
    return run


def ready(run: Run, task: str, size: str = "S") -> None:
    run.submit(runnable(task).model_copy(update={"size": SpecSize(size)}))
    run.drive(task, S.READY)


def asked(drafts: tuple[EventDraft, ...]) -> list[ApprovalRequested]:
    found = [parse_payload(d.type, d.payload) for d in drafts]
    return [p for p in found if isinstance(p, ApprovalRequested)]


def dispatched(drafts: tuple[EventDraft, ...]) -> list[str]:
    found = [parse_payload(d.type, d.payload) for d in drafts]
    return [p.task for p in found if isinstance(p, TaskDispatched)]


def run_on(run: Run, task: str, vendor: Vendor) -> None:
    """Dispatch a ready ``task`` to ``vendor`` and let it start."""
    run.do(TaskDispatched(task=task, vendor=vendor, model="m", reason="test"), actor=KERNEL)
    run.do(TaskAccepted(task=task, session="s"), actor=KERNEL)
    run.do(TaskStarted(task=task), actor=KERNEL)


def pause_and_ready(run: Run, task: str) -> None:
    run.do(TaskInterrupted(task=task, reason=InterruptReason.RATE_LIMITED), actor=KERNEL)
    run.do(TaskReady(task=task), actor=KERNEL)


def attribute(run: Run, task: str, vendor: Vendor, pct: float | None) -> None:
    run.do(
        TaskCostAttributed(
            task=task, vendor=vendor, input_tokens=100, output_tokens=10, quota_pct=pct
        ),
        actor=KERNEL,
    )


# ---------------------------------------------------------------------------- defect 1


def test_two_tasks_of_one_round_cannot_both_exceed_the_budget(tmp_path: Path) -> None:
    config = estimates(load_policy(tmp_path), codex=2)
    run = start()
    ready(run, "T-0001")
    ready(run, "T-0002")
    drafts = schedule(run.state, config)
    assert dispatched(drafts) == ["T-0001"]  # 2% of a 3% budget
    (request,) = asked(drafts)  # 2% placed this round + 2% more is over 3%
    assert request.kind is ApprovalKind.OVER_BUDGET
    assert request.task == "T-0002"
    assert "4%" in request.question


def test_an_approved_task_over_budget_still_goes_and_counts_for_the_round(tmp_path: Path) -> None:
    config = estimates(estimates(load_policy(tmp_path), "S", codex=4), "M", codex=2)
    run = start()
    ready(run, "T-0001", "S")
    for draft in schedule(run.state, config):  # 4% of a 3% budget: asked first
        run.do_draft(draft)
    run.do(ApprovalResolved(approval="A-0001", approved=True, consent=CLICK), actor=USER)
    ready(run, "T-0002", "M")
    drafts = schedule(run.state, config)
    assert dispatched(drafts) == ["T-0001"]  # approved: it goes, as before
    (request,) = asked(drafts)  # 4% placed this round + 2% is over 3%
    assert request.task == "T-0002"
    assert request.kind is ApprovalKind.OVER_BUDGET


def test_the_round_reserves_per_mission_and_per_pool(tmp_path: Path) -> None:
    config = estimates(load_policy(tmp_path), codex=2, claude=2)
    run = start()
    run.do(MissionCreated(spec=mission_spec("M-0002", budget=BUDGET)), mission="M-0002")
    run.do(BranchCreated(title="main line"), mission="M-0002", branch="B-01")
    run.do(MissionActivated(), mission="M-0002")
    run.do(SeatClaimed(holder=COMMANDER_ID, token_sha256=TOKEN), actor=COMMANDER, mission="M-0002")
    ready(run, "T-0001")
    run.submit(runnable("T-0002").model_copy(update={"mission": "M-0002"}))
    run.drive("T-0002", S.READY)
    run.submit(runnable("T-0003", pin_vendor=Vendor.CLAUDE))
    run.drive("T-0003", S.READY)
    drafts = schedule(run.state, config)
    # Another mission's reservation and another pool's do not count against M-0001's codex.
    assert sorted(dispatched(drafts)) == ["T-0001", "T-0002", "T-0003"]
    assert asked(drafts) == []


# ---------------------------------------------------------------------------- defect 2


def test_codex_spending_stays_with_codex_after_a_reroute_to_claude(tmp_path: Path) -> None:
    config = estimates(load_policy(tmp_path), codex=2, claude=5)
    run = start()
    ready(run, "T-0001")
    run_on(run, "T-0001", Vendor.CODEX)
    attribute(run, "T-0001", Vendor.CODEX, 1.7)
    pause_and_ready(run, "T-0001")
    run_on(run, "T-0001", Vendor.CLAUDE)  # rerouted: Claude runs the next attempt
    ready(run, "T-0002")
    other = run.state.tasks["T-0002"]
    assert spent_weekly_pct(run.state, other, Vendor.CODEX, config) == 1.7
    # Claude's attempt has no attribution yet: its estimate counts, not Codex's 1.7%.
    assert spent_weekly_pct(run.state, other, Vendor.CLAUDE, config) == 5


def test_a_rerouted_tasks_codex_spending_still_counts_against_the_codex_budget(
    tmp_path: Path,
) -> None:
    config = estimates(load_policy(tmp_path), codex=2)
    run = start()
    ready(run, "T-0001")
    run_on(run, "T-0001", Vendor.CODEX)
    attribute(run, "T-0001", Vendor.CODEX, 1.7)
    pause_and_ready(run, "T-0001")
    run_on(run, "T-0001", Vendor.CLAUDE)
    ready(run, "T-0002")
    drafts = schedule(run.state, config)
    (request,) = asked(drafts)  # 1.7% already spent on Codex + 2% is over the 3% budget
    assert request.kind is ApprovalKind.OVER_BUDGET
    assert request.task == "T-0002"
    assert dispatched(drafts) == []


def test_a_known_zero_is_nothing_spent_and_an_unknown_share_counts_the_estimate(
    tmp_path: Path,
) -> None:
    config = estimates(load_policy(tmp_path), codex=2, claude=5)
    run = start()
    ready(run, "T-0001")
    run_on(run, "T-0001", Vendor.CODEX)
    attribute(run, "T-0001", Vendor.CODEX, 0.0)  # measured: nothing
    pause_and_ready(run, "T-0001")
    run_on(run, "T-0001", Vendor.CLAUDE)
    attribute(run, "T-0001", Vendor.CLAUDE, None)  # no conversion coefficient: unknown
    ready(run, "T-0002")
    other = run.state.tasks["T-0002"]
    assert run.state.tasks["T-0001"].cost.quota_by_vendor == {Vendor.CODEX: 0.0}
    assert spent_weekly_pct(run.state, other, Vendor.CODEX, config) == 0.0
    assert spent_weekly_pct(run.state, other, Vendor.CLAUDE, config) == 5
    assert spent_weekly_pct(run.state, other, Vendor.AGY, config) == 0.0  # never ran there


def test_spending_survives_more_retries_than_the_attempt_log_keeps(tmp_path: Path) -> None:
    config = estimates(load_policy(tmp_path), codex=2, claude=5)
    run = start()
    ready(run, "T-0001")
    run_on(run, "T-0001", Vendor.CODEX)  # its share is never known: the estimate stands
    for _ in range(MAX_ATTEMPTS_KEPT + 1):
        pause_and_ready(run, "T-0001")
        run_on(run, "T-0001", Vendor.CLAUDE)
        attribute(run, "T-0001", Vendor.CLAUDE, 0.5)
    task = run.state.tasks["T-0001"]
    assert all(a.vendor is Vendor.CLAUDE for a in task.attempt_log)  # codex's attempt is cut
    assert task.ran_on == (Vendor.CODEX, Vendor.CLAUDE)
    assert pool_spent_weekly_pct(run.state, Vendor.CODEX, config) == 2
    assert pool_spent_weekly_pct(run.state, Vendor.CLAUDE, config) == pytest.approx(3.0)


def test_the_pool_keeps_codex_spending_after_a_reroute(tmp_path: Path) -> None:
    config = estimates(load_policy(tmp_path), codex=2, claude=5)
    run = start()
    ready(run, "T-0001")
    run_on(run, "T-0001", Vendor.CODEX)
    attribute(run, "T-0001", Vendor.CODEX, 1.7)
    pause_and_ready(run, "T-0001")
    run_on(run, "T-0001", Vendor.CLAUDE)
    attribute(run, "T-0001", Vendor.CLAUDE, 0.6)
    assert pool_spent_weekly_pct(run.state, Vendor.CODEX, config) == 1.7
    assert pool_spent_weekly_pct(run.state, Vendor.CLAUDE, config) == 0.6
    assert run.state.tasks["T-0001"].cost.quota_pct == pytest.approx(2.3)  # the total is kept


# ---------------------------------------------------------------------------- old data


def _rerouted() -> Run:
    run = start()
    ready(run, "T-0001")
    run_on(run, "T-0001", Vendor.CODEX)
    attribute(run, "T-0001", Vendor.CODEX, 1.7)
    pause_and_ready(run, "T-0001")
    run_on(run, "T-0001", Vendor.CLAUDE)
    return run


def test_a_task_record_without_the_new_fields_still_loads() -> None:
    record = _rerouted().state.tasks["T-0001"]
    data = json.loads(record.model_dump_json())
    del data["ran_on"]
    del data["cost"]["quota_by_vendor"]
    loaded = TaskRecord.model_validate(data)
    assert loaded.ran_on == () and loaded.cost.quota_by_vendor == {}
    assert loaded.cost.quota_pct == 1.7


def test_replaying_an_old_log_books_spending_to_the_vendor_in_its_events() -> None:
    run = _rerouted()
    replayed = replay(run.events)
    task = replayed.tasks["T-0001"]
    assert task.cost.quota_by_vendor == {Vendor.CODEX: 1.7}
    assert task.ran_on == (Vendor.CODEX, Vendor.CLAUDE)
    assert replayed == run.state


async def test_a_version_38_snapshot_is_replaced_by_a_replay(
    tmp_path: Path, clock: ManualClock
) -> None:
    assert STATE_VERSION >= 39
    run = _rerouted()
    log = tmp_path / "log" / "events.jsonl"
    store = EventStore.open(log, clock=clock)
    try:
        for event in run.events:
            await store.append(as_draft(event))
        task = run.state.tasks["T-0001"]
        old_task = task.model_copy(
            update={"ran_on": (), "cost": task.cost.model_copy(update={"quota_by_vendor": {}})}
        )
        old = run.state.model_copy(update={"tasks": {**run.state.tasks, "T-0001": old_task}})
        snapshot = tmp_path / "log" / "snapshot.json"
        write_snapshot(snapshot, seq=old.seq, state=old, state_version=38)
        restored = restore(
            store,
            snapshot,
            model=KernelState,
            state_version=STATE_VERSION,
            initial=initial_state(),
            reduce=reduce,
        )
    finally:
        await store.close()
    assert not restored.from_snapshot
    assert restored.state == run.state
    assert restored.state.tasks["T-0001"].cost.quota_by_vendor == {Vendor.CODEX: 1.7}


def test_same_vendor_retry_includes_prior_attributed_spend_and_dispatches_after_approval(
    tmp_path: Path,
) -> None:
    config = estimates(load_policy(tmp_path), codex=2)
    run = start()
    ready(run, "T-0001")
    run_on(run, "T-0001", Vendor.CODEX)
    attribute(run, "T-0001", Vendor.CODEX, 1.7)
    pause_and_ready(run, "T-0001")

    drafts = schedule(run.state, config)
    assert dispatched(drafts) == []
    (req,) = asked(drafts)
    assert req.kind is ApprovalKind.OVER_BUDGET

    # Approve and verify normal dispatch follows.
    for draft in drafts:
        run.do_draft(draft)
    run.do(ApprovalResolved(approval=req.approval, approved=True, consent=CLICK), actor=USER)
    after_approval = schedule(run.state, config)
    assert dispatched(after_approval) == ["T-0001"]

    # Replay preserves the same cost and approval state.
    assert replay(run.events).tasks["T-0001"].cost.quota_by_vendor == {Vendor.CODEX: 1.7}


def test_rerouted_back_to_codex_still_counts_codex_historical_spend(tmp_path: Path) -> None:
    config = estimates(load_policy(tmp_path), codex=2, claude=1)
    run = start()
    ready(run, "T-0001")
    run_on(run, "T-0001", Vendor.CODEX)
    attribute(run, "T-0001", Vendor.CODEX, 1.7)
    pause_and_ready(run, "T-0001")
    run_on(run, "T-0001", Vendor.CLAUDE)
    attribute(run, "T-0001", Vendor.CLAUDE, 0.5)
    pause_and_ready(run, "T-0001")

    drafts = schedule(run.state, config)
    assert dispatched(drafts) == []
    (req,) = asked(drafts)
    assert req.kind is ApprovalKind.OVER_BUDGET


def test_known_zero_and_unknown_cost_do_not_overcount_on_retry(tmp_path: Path) -> None:
    config = estimates(load_policy(tmp_path), codex=2)

    # Known 0.0 spend + 2.0 estimate <= 3.0 budget -> dispatches without OVER_BUDGET.
    run_zero = start()
    ready(run_zero, "T-0001")
    run_on(run_zero, "T-0001", Vendor.CODEX)
    attribute(run_zero, "T-0001", Vendor.CODEX, 0.0)
    pause_and_ready(run_zero, "T-0001")
    assert dispatched(schedule(run_zero.state, config)) == ["T-0001"]

    # Unknown spend (None) + 2.0 estimate <= 3.0 budget -> does not double-count estimate.
    run_unknown = start()
    ready(run_unknown, "T-0001")
    run_on(run_unknown, "T-0001", Vendor.CODEX)
    attribute(run_unknown, "T-0001", Vendor.CODEX, None)
    pause_and_ready(run_unknown, "T-0001")
    assert dispatched(schedule(run_unknown.state, config)) == ["T-0001"]


def test_retry_and_peer_in_same_round_respect_combined_budget(tmp_path: Path) -> None:
    config = estimates(load_policy(tmp_path), codex=1)
    run = start(budget=Budget(claude_weekly_pct=30, codex_weekly_pct=2.5, agy_weekly_pct=30))
    ready(run, "T-0001")
    run_on(run, "T-0001", Vendor.CODEX)
    attribute(run, "T-0001", Vendor.CODEX, 1.0)
    pause_and_ready(run, "T-0001")
    ready(run, "T-0002")

    # T-0001 (1.0 spent + 1.0 est = 2.0 <= 2.5) dispatches;
    # T-0002 (1.0 spent + 1.0 reserved + 1.0 est = 3.0 > 2.5) asks OVER_BUDGET.
    drafts = schedule(run.state, config)
    assert dispatched(drafts) == ["T-0001"]
    (req,) = asked(drafts)
    assert req.kind is ApprovalKind.OVER_BUDGET
    assert req.task == "T-0002"


def test_cross_round_active_retry_reserves_estimate_alongside_prior_spend(
    tmp_path: Path,
) -> None:
    config = estimates(load_policy(tmp_path), codex=2)
    run = start()  # codex weekly budget = 3%
    ready(run, "T-0001")
    run_on(run, "T-0001", Vendor.CODEX)
    attribute(run, "T-0001", Vendor.CODEX, 0.5)
    pause_and_ready(run, "T-0001")

    # T-0001 retries on Codex and is currently running (0.5% spent + 2.0% active retry = 2.5%).
    run_on(run, "T-0001", Vendor.CODEX)
    assert pool_spent_weekly_pct(run.state, Vendor.CODEX, config) == 2.5

    # Next round tries to dispatch T-0002 (2.0%): 2.5% + 2.0% = 4.5% > 3.0% -> OVER_BUDGET.
    ready(run, "T-0002")
    drafts = schedule(run.state, config)
    assert dispatched(drafts) == []
    (req,) = asked(drafts)
    assert req.kind is ApprovalKind.OVER_BUDGET
    assert req.task == "T-0002"

    # Once T-0002 is approved, it dispatches normally.
    for draft in drafts:
        run.do_draft(draft)
    run.do(ApprovalResolved(approval=req.approval, approved=True, consent=CLICK), actor=USER)
    assert dispatched(schedule(run.state, config)) == ["T-0002"]


def test_active_attempt_already_attributed_does_not_double_count_estimate(
    tmp_path: Path,
) -> None:
    config = estimates(load_policy(tmp_path), codex=2)
    run = start()
    ready(run, "T-0001")
    run_on(run, "T-0001", Vendor.CODEX)
    attribute(run, "T-0001", Vendor.CODEX, 0.5)
    ready(run, "T-0002")
    # T-0001's current attempt (attempt 1) is already attributed at 0.5%; 0.5 + 2.0 <= 3.0.
    assert dispatched(schedule(run.state, config)) == ["T-0002"]


async def test_a_version_39_snapshot_is_replaced_by_a_replay(
    tmp_path: Path, clock: ManualClock
) -> None:
    assert STATE_VERSION >= 40
    config = estimates(load_policy(tmp_path), codex=2)
    run = start()
    ready(run, "T-0001")
    run_on(run, "T-0001", Vendor.CODEX)
    attribute(run, "T-0001", Vendor.CODEX, 0.5)
    pause_and_ready(run, "T-0001")

    log = tmp_path / "log" / "events.jsonl"
    store = EventStore.open(log, clock=clock)
    try:
        for event in run.events:
            await store.append(as_draft(event))
        task = run.state.tasks["T-0001"]
        old_task = task.model_copy(
            update={"cost": task.cost.model_copy(update={"attributed_attempt_by_vendor": {}})}
        )
        old = run.state.model_copy(update={"tasks": {**run.state.tasks, "T-0001": old_task}})
        snapshot = tmp_path / "log" / "snapshot.json"
        write_snapshot(snapshot, seq=old.seq, state=old, state_version=39)
        restored = restore(
            store,
            snapshot,
            model=KernelState,
            state_version=STATE_VERSION,
            initial=initial_state(),
            reduce=reduce,
        )
    finally:
        await store.close()

    assert not restored.from_snapshot
    assert restored.state == run.state
    assert restored.state.tasks["T-0001"].cost.attributed_attempt_by_vendor == {Vendor.CODEX: 1}
    assert pool_spent_weekly_pct(restored.state, Vendor.CODEX, config) == 0.5
    assert dispatched(schedule(restored.state, config)) == ["T-0001"]
