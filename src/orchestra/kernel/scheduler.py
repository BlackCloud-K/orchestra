"""Deterministic dispatch planning (architecture 3.5 and 3.6, quota braking 5.3)."""

from collections import Counter, deque
from collections.abc import Mapping, Sequence

from pydantic import AwareDatetime

from orchestra.kernel.cautious import PinnedModel, auto_ladder, resolve_pin
from orchestra.kernel.config import LoadedConfigs
from orchestra.kernel.integration import wait_reason
from orchestra.kernel.model_directory import ModelDirectory
from orchestra.kernel.quota import block_reason
from orchestra.kernel.redlines import (
    BUDGET_BLOCK_MARK,
    RedLine,
    already_deferred,
    declared_redline,
    estimate_weekly_pct,
    next_approval_id,
    quota_redline,
    run_is_active,
    unattended_budget_block,
)
from orchestra.kernel.reducers.state import (
    JobState,
    JobStatus,
    KernelState,
    TaskRecord,
    TaskStatus,
)
from orchestra.kernel.requirements import REVIEW_HINT, needs_review, review_block
from orchestra.schemas.common import JobId, MissionId, Vendor
from orchestra.schemas.config import LadderRung, ModelRef, RolesConfig, StartRung
from orchestra.schemas.events import EventDraft, EventType, KernelActor
from orchestra.schemas.payloads import (
    ApprovalRequested,
    TaskDeferred,
    TaskDispatched,
    UnattendedDeferralKind,
    UnattendedDeferred,
    typed_draft,
)
from orchestra.schemas.spec import TaskKind, Tier

WORKER_STATES = frozenset({TaskStatus.DISPATCHED, TaskStatus.ACCEPTED, TaskStatus.RUNNING})


def _ineligible_reason(task: TaskRecord, state: KernelState) -> str | None:
    """Why ``task`` cannot be dispatched whatever the quota, or ``None`` when it can (INT-02).

    A work order that already ran and was let finish when its source decision was superseded
    is still dispatched after a question was answered or an interruption: the decision's
    version no longer matters to it. One that never ran is not."""
    spec = task.spec
    if task.superseded and not task.let_finish:
        return (
            "Its source decision was superseded before it started. Cancel it and submit a new "
            "work order under the current decision."
        )
    if task.blocked_by_approval is not None:
        return f"Waiting for approval {task.blocked_by_approval}."
    if spec.from_decision is not None and not task.let_finish:
        version = state.decision_version(spec.from_decision)
        if version is None or not version.active or version.record.mission != spec.mission:
            return (
                f"Its source decision {spec.from_decision} is no longer active. Cancel it and "
                "submit a new work order under the current decision."
            )
    for task_id in spec.inputs.upstream:
        upstream = state.tasks.get(task_id)
        if upstream is None or upstream.status is not TaskStatus.VERIFIED:
            return f"Waiting for upstream task {task_id} to be verified."
    return None


REVIEW_RULE = "vendor_differs_from_author"


def _reviewers(roles: RolesConfig, author: Vendor | None) -> tuple[str, ...]:
    """The review candidates in the order to try them (RTE-02, T-063): those whose vendor did not
    do the reviewed work first, best first, then the author's own vendor as a last resort."""
    candidates = roles.review.candidates
    other = tuple(c for c in candidates if author is None or ModelRef.parse(c).vendor is not author)
    return other + tuple(c for c in candidates if c not in other)


def _reviewer(roles: RolesConfig, author: Vendor | None) -> str | None:
    """The first review candidate to try: another vendor than the author's when one is listed."""
    return next(iter(_reviewers(roles, author)), None)


def _job_block_reason(task: TaskRecord, state: KernelState) -> str | None:
    """Return a defer reason if ``task`` is gated by a background job's ``on_job_done.dispatch``."""
    for owner in state.tasks.values():
        hook = owner.spec.on_job_done
        if hook is None or hook.action != "dispatch" or hook.task != task.spec.id:
            continue
        owner_jobs: list[tuple[JobId, JobState]] = [
            (jid, job) for jid, job in state.jobs.items() if job.task == owner.spec.id
        ]
        for jid, job in owner_jobs:
            if job.status is JobStatus.RUNNING:
                return f"Waiting for background job {jid} ({job.name}) to finish."
        if owner_jobs:
            last_id, last_job = owner_jobs[-1]
            if last_job.exit_code != 0:
                return (
                    f"Background job {last_id} ({last_job.name}) exited with code "
                    f"{last_job.exit_code}; inspect {last_job.log_path} before proceeding."
                )
        elif owner.status in (TaskStatus.FAILED, TaskStatus.CANCELLED):
            # The host ended without ever starting a job: nothing will ever finish (TSK-11).
            return (
                f"{owner.spec.id} ended ({owner.status}) without starting a background job, so "
                f"{task.spec.id} will not be dispatched. Cancel {task.spec.id}, or let another "
                "work order pick it up."
            )
        elif owner.status is not TaskStatus.VERIFIED:
            return f"Waiting for {owner.spec.id} to start and finish its background job."
    return None


def _fallbacks(roles: RolesConfig, role: str) -> tuple[str, ...]:
    """The routing table's fallback executors for ``role``, best first."""
    route = {"execute": roles.execute, "research": roles.research, "plan": roles.plan}.get(role)
    return route.fallback if route is not None else ()


def _primary(roles: RolesConfig, role: str, author: Vendor | None = None) -> str | None:
    if role == "review":
        return _reviewer(roles, author)
    return {
        "execute": roles.execute.primary,
        "research": roles.research.primary,
        "plan": roles.plan.primary,
    }.get(role)


BRAIN_MODEL = "opus"
"""The model alias kept for the brain: a claude executor skips it unless asked (RTE-05)."""
GUARDED_ROLES = frozenset({"execute", "research"})


def escalated_rung(start_idx: int, escalations: int, top_idx: int) -> int:
    """The ladder index for a task whose commander asked for ``escalations`` rungs up (RTE-03).

    Each request moves the start one rung up; the top rung is never passed. A failure alone
    does not move it (2026-12-10: the commander decides, T-072). Pure."""
    return max(start_idx, min(start_idx + max(escalations, 0), top_idx))


def brain_guard_cap(ladder: Sequence[str], vendor: Vendor, role: str) -> int | None:
    """The highest rung index a ``vendor`` executor may use without being asked, or ``None`` when
    nothing is held back (RTE-05): a claude executor stops below the brain's model (opus). Pure."""
    if vendor is not Vendor.CLAUDE or role not in GUARDED_ROLES:
        return None
    allowed = [
        index for index, rung in enumerate(ladder) if LadderRung.parse(rung).model != BRAIN_MODEL
    ]
    return max(allowed) if allowed and len(allowed) < len(ladder) else None


DEFAULT_PINNED_EFFORT = "medium"
"""The effort of a pinned model whose work order names none and the directory has no default."""


_UNCHECKED = (
    " model_list_unchecked: {model} is not in config.yaml and the {vendor} model list was "
    "not read from the CLI, so the name was not checked."
)


def _effort_refusal(
    asked: str | None, pinned: PinnedModel | None, configs: LoadedConfigs, vendor: Vendor
) -> str | None:
    """Why the effort a work order names cannot be used, for a model the router chose (a pinned
    model's efforts were checked at submission, against the model list)."""
    offered = configs.global_config.vendors[vendor].efforts
    if asked is None or pinned is not None or asked in offered:
        return None
    return (
        f"routing.effort {asked!r} is not an effort of {vendor}. Supported: "
        f"{', '.join(offered)}. Resubmit with one of them or without routing.effort"
    )


def _listed(models: ModelDirectory | None, vendor: Vendor, model_id: str) -> bool:
    """Whether the vendor's CLI listed ``model_id`` (so its name was checked at submission)."""
    if models is None:
        return False
    listing = models.listing(vendor)
    return listing.source == "cli" and any(m.id.lower() == model_id.lower() for m in listing.models)


def _selection(
    pinned: PinnedModel | None, pin_vendor: Vendor | None, vendor: Vendor, route: str
) -> str:
    """How the executor was chosen, for the dispatch reason."""
    if pinned is not None:
        return f"pinned model {pinned.id} (tier {pinned.tier or 'unknown'})"
    return f"pinned vendor {vendor}" if pin_vendor else route


def _route(  # noqa: PLR0911 - one flat routing decision
    task: TaskRecord,
    configs: LoadedConfigs,
    author: Vendor | None = None,
    candidate: str | None = None,
    *,
    fallback: bool = False,
    models: ModelDirectory | None = None,
) -> TaskDispatched | str:
    """Choose vendor, model and effort, or say why the task cannot be placed.

    ``author`` is the vendor that did the work a review task examines; a review prefers another
    vendor and uses the author's only when no other is available or the commander pinned it.
    ``candidate`` names the review candidate (or, with ``fallback``, the fallback executor) to try
    instead of the primary one. Its vendor is what counts: the rung comes from the same
    relative-position rule on that vendor's ladder, so ``min_tier`` / ``max_tier`` hold there too.
    """
    spec = task.spec
    routing = configs.routing
    role = spec.routing.role
    if role == "review" and routing.roles.review.rule != REVIEW_RULE:
        return (
            f"Unsupported review rule {routing.roles.review.rule!r}. "
            f"Set roles.review.rule to {REVIEW_RULE!r} in routing.yaml."
        )
    primary = candidate or _primary(routing.roles, role, author)
    if primary is None:
        return f"No primary route for role {role!r}. Choose a configured role or add its route."
    pinned: PinnedModel | None = None
    if spec.routing.pin_model is not None:
        pin = resolve_pin(spec.routing, configs)
        if isinstance(pin, str):
            return pin
        pinned = pin
    vendor = (
        pinned.vendor
        if pinned is not None
        else spec.routing.pin_vendor or ModelRef.parse(primary).vendor
    )
    full_ladder = routing.ladders.get(vendor, ())
    # Automatic routing never picks a cautious model (T-076): its rungs are not on the ladder
    # the router walks. A pinned model only borrows the effort of the rung its tier names.
    ladder = full_ladder if pinned is not None else auto_ladder(full_ladder, configs, vendor)
    if not full_ladder:
        return f"No ladder for {vendor}. Configure a ladder in routing.yaml and retry."
    if not ladder:
        return (
            f"Every rung of the {vendor} ladder is a cautious model, which the router never "
            "picks by itself. Put a model that is not cautious on the ladder in routing.yaml, "
            "or pin the model the user asked for with routing.pin_model"
        )

    starts = routing.start_rung
    start = (
        starts.foundation
        if spec.foundation
        else {
            TaskKind.EXPLORE: starts.explore,
            TaskKind.EXPERIMENT: starts.experiment,
        }.get(spec.kind, starts.default)
    )
    positions = {
        StartRung.BOTTOM: 0,
        StartRung.MIDDLE: (len(ladder) - 1) // 2,
        StartRung.TOP: len(ladder) - 1,
    }
    start_idx = positions[start]
    tier_index = {
        Tier.LOW: positions[StartRung.BOTTOM],
        Tier.MID: positions[StartRung.MIDDLE],
        Tier.HIGH: positions[StartRung.TOP],
    }
    min_idx = tier_index[spec.routing.min_tier] if spec.routing.min_tier is not None else 0
    max_idx = (
        tier_index[spec.routing.max_tier] if spec.routing.max_tier is not None else len(ladder) - 1
    )
    escalations = task.escalations
    cap = None if pinned is not None else brain_guard_cap(ladder, vendor, role)
    guarded = cap is not None and not (spec.routing.min_tier is not None and min_idx > cap)
    top_idx = cap if cap is not None and guarded else len(ladder) - 1
    held_back = guarded and start_idx > top_idx
    start_idx = min(start_idx, top_idx)
    escalated_idx = escalated_rung(start_idx, escalations, top_idx)
    after_min = max(escalated_idx, min_idx)
    chosen_idx = min(after_min, max_idx)
    rung = LadderRung.parse(ladder[chosen_idx])
    model = configs.global_config.vendors[vendor].models[rung.model]
    if (refusal := _effort_refusal(spec.routing.effort, pinned, configs, vendor)) is not None:
        return refusal
    effort = spec.routing.effort or (DEFAULT_PINNED_EFFORT if pinned is not None else rung.effort)
    kind = "fallback" if fallback else "primary"
    selection = _selection(pinned, spec.routing.pin_vendor, vendor, f"{kind} route {primary}")
    min_note = (
        f"min_tier={spec.routing.min_tier.value} (raised to rung {after_min})"
        if spec.routing.min_tier is not None and after_min > start_idx
        else (
            f"min_tier={spec.routing.min_tier.value} (no raise)"
            if spec.routing.min_tier is not None
            else "min_tier=none"
        )
    )
    max_note = (
        f"max_tier={spec.routing.max_tier.value} (capped to rung {chosen_idx})"
        if spec.routing.max_tier is not None and chosen_idx < after_min
        else (
            f"max_tier={spec.routing.max_tier.value} (within cap)"
            if spec.routing.max_tier is not None
            else "max_tier=none"
        )
    )
    extra = ""
    if escalated_idx > start_idx:
        extra += (
            f" escalated_by_commander: {escalations} requested rung(s) raised the start "
            f"to rung {escalated_idx}."
        )
    if held_back and cap is not None:
        extra += f" brain_guard: {vendor} executors stop at rung {cap}, below {BRAIN_MODEL}."
    if pinned is not None and pinned.cautious:
        extra += (
            f" cautious_model_confirmed: {pinned.id}, the user's words: "
            f"{spec.routing.cautious_reason}"
        )
    if pinned is not None and pinned.alias is None and not _listed(models, vendor, pinned.id):
        extra += _UNCHECKED.format(model=pinned.id, vendor=vendor)
    return TaskDispatched(
        task=spec.id,
        vendor=vendor,
        model=pinned.id if pinned is not None else model.id,
        effort=effort,
        reason=(
            f"{role} uses {selection}. The {start} start (rung {start_idx}), "
            f"{min_note}, {max_note} -> "
            f"{pinned.id if pinned is not None else rung.model}/{effort}.{extra}"
        ),
    )


def _deferral(
    state: KernelState,
    task: TaskRecord,
    now: AwareDatetime | None,
    *,
    kind: UnattendedDeferralKind,
    subject: str,
    reason: str,
) -> tuple[EventDraft, ...]:
    """The record that the active unattended run puts ``task`` off until morning, once (T-055).
    Nothing when it was recorded already."""
    run = state.unattended
    if run is None or already_deferred(state, kind, task.spec.id, subject):
        return ()
    return (
        typed_draft(
            UnattendedDeferred(
                approval=run.approval,
                kind=kind,
                at=now,
                task=task.spec.id,
                subject=subject,
                reason=reason,
            ),
            actor=KernelActor(),
        ),
    )


def _budget_deferral(
    state: KernelState, task: TaskRecord, reason: str, now: AwareDatetime | None
) -> tuple[EventDraft, ...]:
    """A work order the active run's budget keeps from dispatch is put off until morning."""
    if not run_is_active(state) or BUDGET_BLOCK_MARK not in reason:
        return ()
    return _deferral(state, task, now, kind="budget", subject="budget", reason=reason)


def _ask(
    state: KernelState,
    task: TaskRecord,
    red: RedLine,
    planned: Sequence[EventDraft],
    now: AwareDatetime | None,
) -> tuple[EventDraft, ...]:
    """The approval that holds ``task`` back (DEC-03, DEC-07): the task goes to blocked. While an
    unattended run is active the user is not asked: the item is put off until morning and the
    work order stays queued (T-055). ``planned`` are the drafts of this round, whose approval ids
    are already taken."""
    if run_is_active(state):
        return _deferral(
            state, task, now, kind="needs_approval", subject=red.kind.value, reason=red.question
        )
    taken = sum(1 for draft in planned if draft.type is EventType.APPROVAL_REQUESTED)
    return (
        typed_draft(
            ApprovalRequested(
                approval=next_approval_id(state, taken=taken),
                kind=red.kind,
                question=red.question,
                task=task.spec.id,
            ),
            actor=KernelActor(),
            mission=task.spec.mission,
            branch=task.spec.branch,
        ),
    )


def _place(
    task: TaskRecord,
    state: KernelState,
    configs: LoadedConfigs,
    placed_pct: Mapping[Vendor, float],
    models: ModelDirectory | None = None,
) -> tuple[TaskDispatched | None, str]:
    """The route to dispatch ``task`` on, or ``None`` and the reason it cannot be placed.

    A review goes to the first candidate of another vendor than the author's that has quota,
    else to one of the author's own vendor. When the preferred one has none, the next candidate
    takes it; only when every candidate fails is the review deferred, with the reason of each.
    """
    author = _author(task, state)
    spec = task.spec
    is_review = spec.routing.role == "review"
    candidates: tuple[str | None, ...] = (None,)
    if is_review and author is not None:
        candidates = _reviewers(configs.routing.roles, author) or (None,)
    elif not is_review and spec.routing.pin_vendor is None and spec.routing.pin_model is None:
        candidates = (None, *_fallbacks(configs.routing.roles, spec.routing.role))
    reasons: list[str] = []
    tried: list[Vendor] = []
    primary = _primary(configs.routing.roles, spec.routing.role)
    primary_vendor = ModelRef.parse(primary).vendor if primary is not None else None
    for index, candidate in enumerate(candidates):
        route = _route(
            task,
            configs,
            author,
            candidate,
            fallback=bool(index) and not is_review,
            models=models,
        )
        if isinstance(route, str):
            reasons.append(route)
            continue
        if route.vendor in tried:
            continue  # a fallback on a vendor that was already refused
        tried.append(route.vendor)
        blocked = block_reason(
            route.vendor, state.vendors.get(route.vendor), configs.global_config, task.reserve
        ) or unattended_budget_block(
            state, task, route.vendor, configs, placed_pct.get(route.vendor, 0.0)
        )
        if blocked is None:
            if index and is_review:
                skipped = ", ".join(dict.fromkeys(reasons))
                route = route.model_copy(
                    update={
                        "reason": f"{route.reason} The preferred reviewer had no quota "
                        f"({skipped}); {route.vendor} reviews instead."
                    }
                )
            elif index and primary_vendor is not None:
                skipped = " ".join(dict.fromkeys(reasons))
                route = route.model_copy(
                    update={
                        "reason": f"The primary executor {primary_vendor} cannot take it "
                        f"({skipped}); fallback {route.vendor} is used instead. {route.reason}"
                    }
                )
            return route, ""
        reasons.append(blocked)
    if len(set(reasons)) == 1:
        return None, reasons[0]
    who = "review candidate" if is_review else "executor"
    return None, (
        f"No {who} can take the task: "
        + " | ".join(dict.fromkeys(reasons))
        + (
            " Wait for a quota reset, or add a reviewer from another vendor to roles.review "
            "in routing.yaml."
            if is_review
            else " Wait for a quota reset, or add another executor to roles.execute.fallback "
            "in routing.yaml."
        )
    )


def _at_guard_cap(task: TaskRecord, route: TaskDispatched, configs: LoadedConfigs) -> bool:
    ladder = configs.routing.ladders.get(route.vendor, ())
    cap = brain_guard_cap(ladder, route.vendor, task.spec.routing.role)
    if cap is None:
        return False
    models = configs.global_config.vendors[route.vendor].models
    rung = LadderRung.parse(ladder[cap])
    return models[rung.model].id == route.model and rung.effort == route.effort


def describe_next_route(
    task: TaskRecord, configs: LoadedConfigs, *, asked_to_escalate: bool
) -> tuple[str, bool]:
    """What a retry of ``task`` (already updated by the retry) is expected to run on, in words
    for the commander, and whether it runs higher than without the request (T-072).

    It follows the primary route of the role; quota and fallbacks decide at dispatch, so the
    text says "expected". Pure."""
    if task.spec.routing.self_run:
        return "", False
    route = _route(task, configs)
    if isinstance(route, str):
        return f"No route can be told yet: {route}", False
    head = f"Expected next attempt: {route.vendor} {route.model} (effort {route.effort})."
    if not asked_to_escalate:
        return f"{head} No escalation was asked for, so it keeps its tier. {route.reason}", False
    before = _route(task.model_copy(update={"escalations": task.escalations - 1}), configs)
    if isinstance(before, TaskDispatched) and (before.model, before.effort) != (
        route.model,
        route.effort,
    ):
        return f"{head} Escalated one rung as asked. {route.reason}", True
    if "capped to rung" in route.reason:
        why = "its max_tier caps the rung; call task_retry again with a higher max_tier to pass it"
    elif _at_guard_cap(task, route, configs):
        why = "the brain guard keeps this vendor's executors below the brain's own model"
    else:
        why = "it already runs on the top rung of this vendor's ladder"
    return f"{head} Not escalated: {why}. {route.reason}", False


COMMANDER_MODEL = "commander"
"""The model recorded for a work order the commander does itself (T-071)."""


def _self_route(task: TaskRecord, state: KernelState) -> TaskDispatched | str:
    """The dispatch of a self-run work order (T-071): it goes to the session that commands the
    mission, whatever its vendor, and takes no executor slot and no quota of its own (the
    commander's turns are what is counted). Without a commander it waits."""
    spec = task.spec
    seat = state.missions[spec.mission].seat
    if seat is None:
        return (
            f"{spec.id} is for the commander to do, and nobody holds the command seat of "
            f"{spec.mission}. Claim the seat, or cancel it and submit the order without "
            "routing.self_run."
        )
    return TaskDispatched(
        task=spec.id,
        vendor=seat.holder.harness,
        model=COMMANDER_MODEL,
        reason=(
            f"self_run: the commander ({seat.holder.harness} session {seat.holder.session_key}) "
            "does it in a workspace the kernel prepares; it is checked and merged like an "
            "executor's work."
        ),
    )


def _author(task: TaskRecord, state: KernelState) -> Vendor | None:
    """For a review task, the vendor of the work it examines."""
    reviewed = state.tasks.get(task.spec.review_of) if task.spec.review_of else None
    return reviewed.vendor if reviewed is not None else None


def fair_pick(
    order: Sequence[MissionId],
    queues: Mapping[MissionId, Sequence[object]],
    in_flight: Mapping[MissionId, int],
) -> MissionId | None:
    """The mission whose next work order the scheduler looks at (T-049): among the missions that
    still have work orders waiting, the one with the fewest orders running or already placed this
    round; a tie goes to the mission that was activated first. Pure.

    Looking at the orders one by one in this order shares the quota and the concurrency limits
    between missions evenly, so a mission with a long queue cannot starve one with a short one:
    with two free slots and two missions that have nothing running, each gets one."""
    waiting = [mission for mission in order if queues.get(mission)]
    if not waiting:
        return None
    return min(waiting, key=lambda mission: (in_flight.get(mission, 0), order.index(mission)))


def schedule(  # noqa: PLR0915 - one flat planning round
    state: KernelState,
    configs: LoadedConfigs,
    *,
    requirements_sha256: str | Mapping[MissionId, str | None] | None = None,
    now: AwareDatetime | None = None,
    models: ModelDirectory | None = None,
) -> tuple[EventDraft, ...]:
    """Plan one round using the loaded, whitelist-validated configuration.

    Every active mission is served; the quota and the concurrency limits are shared, and the
    missions take turns (:func:`fair_pick`). ``requirements_sha256`` is the digest of each
    mission's requirements (one digest for all of them is accepted).

    While an unattended run is active, what would need the user (a red line) or is held back by
    the run's budget is put off until morning instead: the work order stays queued and an
    ``unattended.deferred`` records it once (T-055). ``now`` is the time to record in it; the
    scheduler reads no clock."""
    order = state.active_missions
    if not order:
        return ()
    running = [task for task in state.tasks.values() if task.status in WORKER_STATES]
    # What the commander does itself uses no executor slot (T-071).
    executing = [task for task in running if not task.spec.routing.self_run]
    counts = Counter(task.vendor for task in executing)
    in_flight = Counter(task.spec.mission for task in running)
    total = len(executing)
    limits = configs.global_config.concurrency
    vendor_limits = {
        Vendor.CODEX: limits.codex,
        Vendor.CLAUDE: limits.claude,
        Vendor.AGY: limits.agy,
    }
    queues = {
        mission: deque(
            sorted(
                (
                    task
                    for task in state.tasks.values()
                    if task.status is TaskStatus.READY and task.spec.mission == mission
                ),
                key=lambda task: (task.submitted_seq, task.spec.id),
            )
        )
        for mission in order
    }

    planned: list[EventDraft] = []
    placed_pct: dict[Vendor, float] = {}
    # What this round dispatched per mission and pool, for the mission budgets (T-096).
    reserved_pct: dict[tuple[MissionId, Vendor], float] = {}

    def digest_of(mission: MissionId) -> str | None:
        if isinstance(requirements_sha256, Mapping):
            return requirements_sha256.get(mission)
        return requirements_sha256

    def plan(task: TaskRecord) -> bool:
        """Plan what happens to ``task``; whether it is dispatched."""
        nonlocal total
        mission = task.spec.mission
        reason = _ineligible_reason(task, state)
        blocked = (
            review_block(state, mission, digest_of(mission))
            if reason is None and needs_review(state, task.spec)
            else None
        )
        if (
            reason is None
            and blocked is None
            and (red := declared_redline(state, task)) is not None
        ):
            planned.extend(_ask(state, task, red, planned, now))
            return False
        if reason is None:
            reason = (
                f"{blocked}. {REVIEW_HINT}"
                if blocked is not None
                else _job_block_reason(task, state)
                or wait_reason(state, task, auto=configs.global_config.integration.auto_on_verified)
            )
        if reason is None and task.spec.routing.self_run:
            route = _self_route(task, state)
            if isinstance(route, str):
                reason = route
            else:
                planned.append(
                    typed_draft(
                        route, actor=KernelActor(), mission=mission, branch=task.spec.branch
                    )
                )
                return True
        if reason is None:
            route, why = _place(task, state, configs, placed_pct, models)
            if (
                route is not None
                and (
                    red := quota_redline(
                        state,
                        task,
                        route.vendor,
                        configs,
                        reserved_pct.get((mission, route.vendor), 0.0),
                    )
                )
                is not None
            ):
                planned.extend(_ask(state, task, red, planned, now))
                return False
            if route is None:
                reason = why
            elif total >= limits.total:
                reason = "Global concurrency limit reached. Wait for a worker to finish."
            elif counts[route.vendor] >= vendor_limits[route.vendor]:
                reason = f"{route.vendor} concurrency limit reached. Wait for a worker slot."
            else:
                counts[route.vendor] += 1
                total += 1
                estimate = estimate_weekly_pct(task, route.vendor, configs)
                placed_pct[route.vendor] = placed_pct.get(route.vendor, 0.0) + estimate
                key = (mission, route.vendor)
                reserved_pct[key] = reserved_pct.get(key, 0.0) + estimate
                planned.append(
                    typed_draft(
                        route,
                        actor=KernelActor(),
                        mission=mission,
                        branch=task.spec.branch,
                    )
                )
                return True
        planned.extend(_budget_deferral(state, task, reason, now))
        if reason != task.deferred_reason:
            planned.append(
                typed_draft(
                    TaskDeferred(
                        task=task.spec.id,
                        reason=reason,
                        repeat=reason == task.last_deferred_reason,
                    ),
                    actor=KernelActor(),
                    mission=mission,
                    branch=task.spec.branch,
                )
            )
        return False

    while (turn := fair_pick(order, queues, in_flight)) is not None:
        if plan(queues[turn].popleft()):
            in_flight[turn] += 1
    return tuple(planned)
