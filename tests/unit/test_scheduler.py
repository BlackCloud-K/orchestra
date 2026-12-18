from pathlib import Path

from effects_support import load_policy, runnable
from orchestra.kernel.reducers.state import DecisionState, DecisionVersion, TaskRecord, TaskStatus
from orchestra.kernel.scheduler import schedule
from orchestra.schemas.common import Vendor
from orchestra.schemas.config import ConcurrencyConfig
from orchestra.schemas.payloads import TaskDeferred, TaskDispatched
from orchestra.schemas.spec import DecisionRef, RoutingHint, TaskKind, Tier

from support import Run, decision


def test_scheduler_filters_inactive_dependencies_decision_and_approval(tmp_path: Path) -> None:
    config = load_policy(tmp_path)
    run = Run()
    run.mission()
    valid = runnable("T-0001")
    upstream = runnable("T-0002", upstream=("T-0001",))
    obsolete = runnable("T-0003").model_copy(
        update={"from_decision": DecisionRef(id="D-0001", version=1)}
    )
    state = run.state.model_copy(
        update={
            "tasks": {
                valid.id: TaskRecord(spec=valid, status=TaskStatus.FAILED, submitted_seq=3),
                upstream.id: TaskRecord(spec=upstream, status=TaskStatus.READY, submitted_seq=4),
                obsolete.id: TaskRecord(spec=obsolete, status=TaskStatus.READY, submitted_seq=5),
                "T-0004": TaskRecord(
                    spec=runnable("T-0004"),
                    status=TaskStatus.READY,
                    submitted_seq=6,
                    blocked_by_approval="A-0001",
                ),
                "T-0005": TaskRecord(
                    spec=runnable("T-0005"), status=TaskStatus.WAITING_DEPS, submitted_seq=7
                ),
            },
            "decisions": {
                "D-0001": DecisionState(
                    versions=(
                        DecisionVersion(
                            record=decision(), superseded_by=DecisionRef(id="D-0001", version=2)
                        ),
                    )
                ),
            },
        }
    )
    held = {d.payload["task"]: str(d.payload["reason"]) for d in schedule(state, config)}
    assert set(held) == {"T-0002", "T-0003", "T-0004"}  # each says why it does not start
    assert "upstream task T-0001" in held["T-0002"]
    assert "D-0001 v1 is no longer active" in held["T-0003"]
    assert "approval A-0001" in held["T-0004"]
    active_upstream = state.tasks[valid.id].model_copy(update={"status": TaskStatus.VERIFIED})
    state = state.model_copy(update={"tasks": {**state.tasks, valid.id: active_upstream}})
    after = {d.payload["task"]: str(d.payload["reason"]) for d in schedule(state, config)}
    assert "merged into the integration branch" in after["T-0002"]  # upstream verified, not merged
    assert schedule(state.model_copy(update={"missions": {}}), config) == ()


def test_scheduler_routes_by_role_and_start_rung(tmp_path: Path) -> None:
    config = load_policy(tmp_path)
    run = Run()
    run.mission()
    inputs = [
        (TaskKind.EXPLORE, "execute", False, None, None, Vendor.CODEX, 0),
        (TaskKind.EXPERIMENT, "research", False, None, None, Vendor.AGY, 1),
        (TaskKind.IMPLEMENT, "execute", True, None, None, Vendor.CODEX, 3),
        (TaskKind.EXPLORE, "plan", False, Tier.MID, Vendor.CLAUDE, Vendor.CLAUDE, 1),
    ]
    for kind, role, foundation, minimum, pin, vendor, rung in inputs:
        spec = runnable("T-0001").model_copy(
            update={
                "kind": kind,
                "foundation": foundation,
                "routing": RoutingHint(role=role, min_tier=minimum, pin_vendor=pin),
            }
        )
        state = run.state.model_copy(
            update={
                "tasks": {spec.id: TaskRecord(spec=spec, status=TaskStatus.READY, submitted_seq=7)}
            }
        )
        (draft,) = schedule(state, config)
        route = TaskDispatched.model_validate(draft.payload)
        alias, effort = config.routing.ladders[vendor][rung].split("/")
        assert (route.vendor, route.model, route.effort) == (
            vendor,
            config.global_config.vendors[vendor].models[alias].id,
            effort,
        )
        assert draft.mission == spec.mission and draft.branch == spec.branch


def test_scheduler_reserves_capacity_in_submit_order_and_deduplicates_deferrals(
    tmp_path: Path,
) -> None:
    config = load_policy(tmp_path)
    config = config.model_copy(
        update={
            "global_config": config.global_config.model_copy(
                update={"concurrency": ConcurrencyConfig(claude=1, codex=1, agy=1, total=2)}
            )
        }
    )
    run = Run()
    run.mission()
    tasks = {
        "T-0004": TaskRecord(
            spec=runnable("T-0004").model_copy(
                update={
                    "routing": RoutingHint(role="plan"),
                }
            ),
            status=TaskStatus.READY,
            submitted_seq=8,
        ),
        "T-0003": TaskRecord(
            spec=runnable("T-0003").model_copy(
                update={
                    "routing": RoutingHint(role="research"),
                }
            ),
            status=TaskStatus.READY,
            submitted_seq=7,
        ),
        "T-0002": TaskRecord(spec=runnable("T-0002"), status=TaskStatus.READY, submitted_seq=6),
        "T-0001": TaskRecord(
            spec=runnable("T-0001"),
            status=TaskStatus.ACCEPTED,
            submitted_seq=5,
            vendor=Vendor.CODEX,
        ),
    }
    state = run.state.model_copy(update={"tasks": tasks})
    vendor, dispatch, total = schedule(state, config)
    assert TaskDeferred.model_validate(vendor.payload).reason.startswith("codex concurrency")
    assert TaskDispatched.model_validate(dispatch.payload).task == "T-0003"
    assert TaskDeferred.model_validate(total.payload).reason.startswith("Global concurrency")
    tasks["T-0002"] = tasks["T-0002"].model_copy(
        update={"deferred_reason": vendor.payload["reason"]}
    )
    tasks["T-0004"] = tasks["T-0004"].model_copy(
        update={"deferred_reason": total.payload["reason"]}
    )
    assert schedule(state, config) == (dispatch,)


def test_scheduler_defers_unconfigured_routes_and_missing_ladders(tmp_path: Path) -> None:
    config = load_policy(tmp_path)
    config = config.model_copy(
        update={"routing": config.routing.model_copy(update={"ladders": {}})}
    )
    run = Run()
    run.mission()
    for role, reason in (("custom", "No primary route"), ("review", "No ladder for claude")):
        spec = runnable("T-0001").model_copy(update={"routing": RoutingHint(role=role)})
        run.state = run.state.model_copy(
            update={
                "tasks": {spec.id: TaskRecord(spec=spec, status=TaskStatus.READY, submitted_seq=4)}
            }
        )
        (draft,) = schedule(run.state, config)
        assert TaskDeferred.model_validate(draft.payload).reason.startswith(reason)
