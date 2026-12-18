"""Property tests for the reducer (architecture.md 11).

Random command sequences, biased towards commands the state accepts, are applied the way the
kernel does it: ``check`` the draft, commit, ``reduce``. After every step the state must
satisfy the invariants; at the end, replay from scratch and "snapshot + tail" must both give
the same state as the incremental run.
"""

import asyncio
import random
import tempfile
from collections.abc import Callable
from pathlib import Path

from hypothesis import given, settings
from hypothesis import strategies as st

from orchestra.kernel.reducers import (
    STATE_VERSION,
    InvalidEventError,
    KernelState,
    check,
    initial_state,
    reduce,
    replay,
)
from orchestra.kernel.reducers.state import ApprovalStatus, MissionStatus, TaskStatus
from orchestra.kernel.reducers.tasks import TERMINAL
from orchestra.kernel.store import EventStore, restore, write_snapshot
from orchestra.schemas.common import Vendor
from orchestra.schemas.events import Actor, Event, EventDraft, EventType
from orchestra.schemas.payloads import (
    ApprovalKind,
    ApprovalRequested,
    ApprovalResolved,
    BranchCreated,
    BranchHandedOver,
    CommandRejected,
    ConsentChannel,
    DecisionRecorded,
    DecisionSuperseded,
    Disposition,
    InterruptReason,
    JobFinished,
    JobReattached,
    JobStarted,
    MissionAbandoned,
    MissionActivated,
    MissionCompleted,
    MissionCreated,
    MissionPaused,
    MissionUpdated,
    Payload,
    ReviewCompleted,
    ReviewRequested,
    SeatClaimed,
    SeatReleased,
    SeatTransferred,
    TaskAccepted,
    TaskAnswered,
    TaskBlocked,
    TaskCancelled,
    TaskChecksCompleted,
    TaskCostAttributed,
    TaskDeferred,
    TaskDispatched,
    TaskFailed,
    TaskInterrupted,
    TaskProgress,
    TaskQueued,
    TaskReady,
    TaskRejected,
    TaskReported,
    TaskReworkFlagged,
    TaskStarted,
    TaskSteered,
    TaskSubmitted,
    TaskVerified,
    UserConsent,
    typed_draft,
)
from orchestra.schemas.spec import SupersedeAction

from support import (
    COMMANDER,
    COMMANDER_ID,
    KERNEL,
    OTHER,
    OTHER_ID,
    TOKEN,
    USER,
    as_draft,
    checks,
    commit,
    decision,
    mission_spec,
    report,
    task_spec,
)

MISSIONS = ("M-0001", "M-0002")
BRANCHES = ("B-01", "B-02")
ACTORS: tuple[Actor, ...] = (USER, COMMANDER, OTHER, KERNEL)
MAX_TASKS = 10
MAX_DECISIONS = 4
CONSOLE = UserConsent(channel=ConsentChannel.CONSOLE)
S = TaskStatus
AFTER_READY = frozenset(
    {
        S.READY,
        S.DISPATCHED,
        S.ACCEPTED,
        S.RUNNING,
        S.PAUSED_QUOTA,
        S.INTERRUPTED,
        S.REPORTED,
        S.VERIFYING,
        S.VERIFIED,
        S.FAILED,
    }
)

Thunk = Callable[[], EventDraft]


def _d(
    payload: Payload, actor: Actor = USER, mission: str | None = None, branch: str | None = None
) -> EventDraft:
    return typed_draft(payload, actor=actor, mission=mission, branch=branch)


# ---------------------------------------------------------------------------- candidates


def _mission_candidates(state: KernelState, rng: random.Random) -> tuple[list[Thunk], list[Thunk]]:
    """(setup steps, rare steps that end or reshuffle a mission)."""
    out: list[Thunk] = []
    rare: list[Thunk] = []
    for m in MISSIONS:
        holder_actor = rng.choice(ACTORS)
        out += [
            lambda m=m: _d(MissionCreated(spec=mission_spec(m)), mission=m),
            lambda m=m: _d(MissionActivated(), mission=m),
            lambda m=m: _d(SeatClaimed(holder=COMMANDER_ID, token_sha256=TOKEN), COMMANDER, m),
            lambda m=m: _d(SeatClaimed(holder=OTHER_ID, token_sha256=TOKEN), OTHER, m),
        ]
        rare += [
            lambda m=m: _d(MissionPaused(), mission=m),
            lambda m=m: _d(MissionCompleted(), mission=m),
            lambda m=m: _d(MissionAbandoned(reason="dropped"), mission=m),
            lambda m=m: _d(MissionUpdated(spec=mission_spec(m, title="t2")), mission=m),
            lambda m=m, a=holder_actor: _d(SeatReleased(), a, m),
            lambda m=m: _d(
                SeatTransferred(to=OTHER_ID, token_sha256=TOKEN, consent=CONSOLE), USER, m
            ),
            lambda m=m: _d(
                SeatTransferred(to=COMMANDER_ID, token_sha256=TOKEN, consent=CONSOLE), USER, m
            ),
        ]
        for b in BRANCHES:
            out.append(lambda m=m, b=b: _d(BranchCreated(title="line"), mission=m, branch=b))
            rare += [
                lambda m=m, b=b: _d(
                    BranchHandedOver(to=OTHER_ID, user_quote="give it to agy"), USER, m, b
                ),
                lambda m=m, b=b: _d(BranchHandedOver(to=None, user_quote="back"), USER, m, b),
            ]
    return out, rare


def _decision_candidates(state: KernelState, rng: random.Random) -> list[Thunk]:
    out: list[Thunk] = []
    next_id = f"D-{len(state.decisions) + 1:04d}"
    if len(state.decisions) < MAX_DECISIONS:
        for m in MISSIONS:
            record = decision(next_id, mission=m)
            out.append(lambda r=record, m=m: _d(DecisionRecorded(record=r), USER, m))
    for did, entry in state.decisions.items():
        last = entry.versions[-1]
        old = last.record.ref
        mission = last.record.mission
        in_flight = [
            t
            for t, task in state.tasks.items()
            if task.spec.from_decision == old and task.status in {S.RUNNING, S.VERIFYING}
        ]
        chosen = rng.sample(in_flight, k=rng.randint(0, len(in_flight)))
        dispositions = tuple(
            Disposition(task=t, action=rng.choice(list(SupersedeAction))) for t in chosen
        )
        same = decision(did, old.version + 1, mission=mission, supersedes=old)
        out.append(
            lambda r=same, ds=dispositions, m=mission: _d(
                DecisionSuperseded(record=r, dispositions=ds), rng.choice(ACTORS), m
            )
        )
        if len(state.decisions) < MAX_DECISIONS:
            fresh = decision(next_id, mission=mission, supersedes=old)
            out.append(lambda r=fresh, m=mission: _d(DecisionSuperseded(record=r), USER, m))
    return out


def _submit_candidate(state: KernelState, rng: random.Random) -> list[Thunk]:
    if len(state.tasks) >= MAX_TASKS:
        return []
    task_id = f"T-{len(state.tasks) + 1:04d}"
    mission = rng.choice(MISSIONS)
    same_mission = [t for t, task in state.tasks.items() if task.spec.mission == mission]
    upstream = tuple(rng.sample(same_mission, k=min(len(same_mission), rng.randint(0, 2))))
    refs = [
        v.record.ref
        for entry in state.decisions.values()
        for v in entry.versions
        if v.record.mission == mission
    ]
    ref = rng.choice([None, *refs])
    spec = task_spec(
        task_id,
        mission=mission,
        branch=rng.choice(BRANCHES),
        upstream=upstream,
        decision=ref,
        checks=rng.randint(0, 1),
    )
    actor = USER if rng.random() < 0.6 else rng.choice(ACTORS)
    return [lambda: _d(TaskSubmitted(spec=spec), actor, mission)]


NEXT: dict[TaskStatus, tuple[str, ...]] = {
    S.SUBMITTED: ("queued",),
    S.READY: ("dispatched", "dispatched", "deferred"),
    S.DISPATCHED: ("accepted",) * 3 + ("interrupted",),
    S.ACCEPTED: ("started",) * 3 + ("steered", "interrupted"),
    S.RUNNING: ("reported",) * 4 + ("progress", "interrupted", "job", "failed"),
    S.PAUSED_QUOTA: ("ready",),
    S.INTERRUPTED: ("ready",),
    S.REPORTED: ("checks",) * 3 + ("blocked", "failed"),
    S.BLOCKED: ("answered",),
    S.VERIFYING: ("verified",) * 3 + ("review", "reviewed", "failed"),
}
"""The usual next steps per state, so random histories get deep."""


def _task_candidates(
    state: KernelState, rng: random.Random
) -> tuple[list[Thunk], list[Thunk], list[Thunk]]:
    """(usual next steps, every task event, endings and annotations) for every task."""
    forward: list[Thunk] = []
    noise: list[Thunk] = []
    endings: list[Thunk] = []
    any_task = list(state.tasks)
    for t, task in state.tasks.items():
        m = task.spec.mission
        approval = f"A-{len(state.approvals) + 1:04d}"
        job = f"J-{len(state.jobs) + 1:04d}"
        named: dict[str, Payload] = {
            "queued": TaskQueued(task=t),
            "ready": TaskReady(task=t),
            "deferred": TaskDeferred(task=t, reason=rng.choice(["quota", "concurrency"])),
            "dispatched": TaskDispatched(
                task=t, vendor=rng.choice(list(Vendor)), model="m", reason="r"
            ),
            "accepted": TaskAccepted(task=t),
            "started": TaskStarted(task=t),
            "progress": TaskProgress(task=t, text="..."),
            "steered": TaskSteered(
                task=t, text="also this", queued=task.status.value not in {"accepted", "running"}
            ),
            "interrupted": TaskInterrupted(task=t, reason=rng.choice(list(InterruptReason))),
            "reported": TaskReported(report=report(t, questions=rng.choice([(), ("why?",)]))),
            "blocked": TaskBlocked(task=t, questions=("why?",)),
            "answered": TaskAnswered(task=t, answer="because"),
            "checks": TaskChecksCompleted(checks=checks(t, task.spec, passed=rng.random() < 0.8)),
            "review": ReviewRequested(task=t),
            "reviewed": ReviewCompleted(
                task=t,
                review_task=rng.choice(any_task),
                verdict="approve" if rng.random() < 0.7 else "request_changes",
            ),
            "verified": TaskVerified(task=t),
            "failed": TaskFailed(task=t, reason="checks failed"),
            "approval": ApprovalRequested(
                approval=approval, kind=ApprovalKind.TASK_OVER_QUOTA, question="ok?", task=t
            ),
            "job": JobStarted(job=job, task=t, name="train", cmd="python train.py", log_path="l"),
        }
        ends: list[Payload] = [
            TaskRejected(task=t, reason="bad input"),
            TaskCancelled(task=t, reason="no longer needed"),
            TaskCostAttributed(task=t, vendor=Vendor.CODEX, input_tokens=10, output_tokens=2),
            TaskReworkFlagged(task=t, reason="redo"),
        ]
        actor = KERNEL if rng.random() < 0.9 else rng.choice(ACTORS)
        forward += [lambda p=named[n], m=m, a=actor: _d(p, a, m) for n in NEXT.get(task.status, ())]
        noise += [lambda p=p, m=m, a=actor: _d(p, a, m) for p in named.values()]
        endings += [lambda p=p, m=m, a=actor: _d(p, a, m) for p in ends]
    return forward, noise, endings


def _approval_and_job_candidates(state: KernelState, rng: random.Random) -> list[Thunk]:
    out: list[Thunk] = []
    for a, approval in state.approvals.items():
        if approval.status is ApprovalStatus.PENDING:
            native = UserConsent(
                channel=ConsentChannel.NATIVE, question=approval.question, answer="yes"
            )
            consent = rng.choice([CONSOLE, native])
            resolve = ApprovalResolved(approval=a, approved=rng.random() < 0.85, consent=consent)
            who = USER if consent is CONSOLE else COMMANDER  # a click comes from the console
            out.append(lambda p=resolve, m=approval.mission, w=who: _d(p, w, m))
    for j, job in state.jobs.items():
        out += [
            lambda j=j, m=job.mission: _d(JobFinished(job=j, exit_code=0), KERNEL, m),
            lambda j=j, m=job.mission: _d(JobReattached(job=j, pid=77), KERNEL, m),
        ]
    return out


def _filler() -> list[Thunk]:
    return [
        lambda: EventDraft(type=EventType.TIMER_FIRED, actor=KERNEL, payload={"timer": "x"}),
        lambda: _d(CommandRejected(command="c", code="x", reason="r")),
    ]


def candidates(state: KernelState, rng: random.Random) -> list[Thunk]:
    """Every candidate, ordered so that the group tried first is picked by weight: task work
    dominates, mission endings are rare, filler events are a last resort."""
    setup, rare = _mission_candidates(state, rng)
    forward, noise, endings = _task_candidates(state, rng)
    groups: list[tuple[float, list[Thunk]]] = [
        (4, setup),
        (0.3, rare),
        (0.6, _decision_candidates(state, rng)),
        (6, _submit_candidate(state, rng)),
        (30, forward),
        (2, noise),
        (1, endings),
        (6, _approval_and_job_candidates(state, rng)),
        (0.2, _filler()),
    ]
    ordered: list[Thunk] = []
    remaining = [(w, g) for w, g in groups if g]
    while remaining:
        index = rng.choices(range(len(remaining)), weights=[w for w, _ in remaining])[0]
        _, group = remaining.pop(index)
        rng.shuffle(group)
        ordered += group
    return ordered


# ---------------------------------------------------------------------------- invariants


def check_invariants(prev: KernelState, new: KernelState) -> None:  # noqa: PLR0912
    assert new.seq == prev.seq + 1
    assert set(prev.tasks) <= set(new.tasks)
    for t, old in prev.tasks.items():
        if old.status in TERMINAL:
            assert new.tasks[t].status is old.status, (t, old.status, new.tasks[t].status)

    active = [m for m, ms in new.missions.items() if ms.status is MissionStatus.ACTIVE]
    # Several missions may be active at once (T-049); they are listed in activation order.
    assert set(new.active_missions) == set(active)
    seqs = [new.missions[m].activated_seq for m in new.active_missions]
    assert all(seq > 0 for seq in seqs)
    assert seqs == sorted(seqs)
    for ms in new.missions.values():
        if ms.status is MissionStatus.COMPLETED:
            assert ms.seat is None

    for t, task in new.tasks.items():
        status = task.status
        assert status is not S.QUEUED, t  # settled within the event
        mission = new.missions[task.spec.mission]
        assert task.spec.branch in mission.branches
        deps_ok = all(new.tasks[u].status is S.VERIFIED for u in task.spec.inputs.upstream)
        if status is S.WAITING_DEPS:
            assert not deps_ok, t
        if status in AFTER_READY or (status is S.BLOCKED and not task.blocked_by_approval):
            assert deps_ok, (t, status)
        if task.blocked_by_approval is not None:
            approval = new.approvals[task.blocked_by_approval]
            assert status is S.BLOCKED
            assert approval.status is ApprovalStatus.PENDING
            assert approval.task == t
        if status is S.BLOCKED:
            assert task.blocked_by_approval is not None or task.questions
        ref = task.spec.from_decision
        if ref is not None:
            version = new.decision_version(ref)
            assert version is not None
            if not version.active and status not in {S.CANCELLED, S.REJECTED}:
                assert task.superseded, t
        if status is S.VERIFIED and task.spec.checks:
            assert task.checks is not None
            assert task.checks.passed

    for entry in new.decisions.values():
        assert all(v.superseded_by is not None for v in entry.versions[:-1])
        assert [v.record.version for v in entry.versions] == list(range(1, len(entry.versions) + 1))


# ---------------------------------------------------------------------------- driver


def run_random(seeds: Callable[[], int], steps: int) -> tuple[KernelState, list[Event]]:
    """Apply up to ``steps`` random commands; ``seeds`` gives one RNG seed per step."""
    state = initial_state()
    events: list[Event] = []
    for _ in range(steps):
        rng = random.Random(seeds())
        old = state
        before = old.model_dump_json()
        want_invalid = rng.random() < 0.1
        for thunk in candidates(state, rng):
            draft = thunk()
            try:
                new = check(state, draft)
            except InvalidEventError as exc:
                assert exc.reason
                assert exc.hint
                if want_invalid:
                    break
                continue
            event = commit(draft, state.seq + 1)
            assert reduce(state, event) == new  # validation and replay are one logic
            check_invariants(state, new)
            state = new
            events.append(event)
            break
        # neither the rejected drafts nor the accepted one modified the state they were given
        assert old.model_dump_json() == before
    return state, events


def hypothesis_seeds(data: st.DataObject) -> Callable[[], int]:
    """One drawn seed per step: cheap for Hypothesis, and steps still shrink independently."""
    return lambda: data.draw(st.integers(min_value=0, max_value=2**32), label="seed")


@settings(max_examples=150, deadline=None)
@given(data=st.data(), steps=st.integers(min_value=1, max_value=60))
def test_random_commands_keep_invariants_and_replay_identically(
    data: st.DataObject, steps: int
) -> None:
    final, events = run_random(hypothesis_seeds(data), steps)
    assert replay(events) == final

    cut = data.draw(st.integers(min_value=0, max_value=len(events)), label="cut")
    snapshot_json = replay(events[:cut]).model_dump_json()
    from_snapshot = KernelState.model_validate_json(snapshot_json)
    resumed = replay(events[cut:], from_snapshot)
    assert resumed == final
    assert resumed.model_dump_json() == final.model_dump_json()


async def _restore_via_files(events: list[Event], cut: int, root: Path) -> KernelState:
    snapshot = root / "snapshot.json"
    async with EventStore.open(root / "events.jsonl") as store:
        for event in events:
            await store.append(as_draft(event))
        partial = replay(events[:cut])
        write_snapshot(snapshot, seq=cut, state=partial, state_version=STATE_VERSION)
        restored = restore(
            store,
            snapshot,
            model=KernelState,
            state_version=STATE_VERSION,
            initial=initial_state(),
            reduce=reduce,
        )
        assert restored.from_snapshot
        return restored.state


@settings(max_examples=25, deadline=None)
@given(data=st.data(), steps=st.integers(min_value=1, max_value=40))
def test_snapshot_file_plus_tail_equals_full_replay(data: st.DataObject, steps: int) -> None:
    final, events = run_random(hypothesis_seeds(data), steps)
    cut = data.draw(st.integers(min_value=0, max_value=len(events)), label="cut")
    with tempfile.TemporaryDirectory() as tmp:
        restored = asyncio.run(_restore_via_files(events, cut, Path(tmp)))
    assert restored == final


def test_random_histories_are_deep() -> None:
    """Guard against a generator that only produces trivial histories (fixed seeds)."""
    master = random.Random(20261207)
    seen: set[TaskStatus] = set()
    for _ in range(10):
        final, events = run_random(lambda: master.randrange(2**32), 60)
        assert len(events) >= 30
        seen |= {task.status for task in final.tasks.values()}
    assert {S.VERIFIED, S.FAILED, S.WAITING_DEPS, S.BLOCKED, S.CANCELLED} <= seen, seen
