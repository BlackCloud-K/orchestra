"""MCP tool registry, HTTP endpoint mapping, and pending piggyback (architecture.md 6.1, 6.2)."""

import json
from collections.abc import Callable
from dataclasses import dataclass
from typing import Any, cast

from pydantic import BaseModel

from orchestra.client import KernelClient
from orchestra.kernel.wait_summary import clip_report
from orchestra.mcp.session import SessionStore
from orchestra.schemas.api import (
    API_PREFIX,
    MAX_BATCH_ITEMS,
    AnswerBody,
    ApprovalBody,
    ApprovalResolveBody,
    BatchResult,
    CompletionPreview,
    DecisionDraft,
    DeliverBody,
    KnowledgeBody,
    LifecycleReceipt,
    ModelCatalog,
    PendingSummary,
    PermissionAskBody,
    PlanBody,
    ProposalBody,
    QuotaView,
    RelayBody,
    ScoreboardBody,
    SeatTransferBody,
    StatusView,
    SteerBody,
    SupersedeBody,
    TaskDetail,
    TaskOutcome,
    TaskSummary,
    UnattendedBody,
    UnattendedView,
)
from orchestra.schemas.common import Vendor
from orchestra.schemas.mission import MissionProposalSpec
from orchestra.schemas.payloads import (
    ApprovalKind,
    AutonomyLevel,
    ConsentChannel,
    ExpectedImpact,
    SessionIdentity,
    UserConsent,
)
from orchestra.schemas.spec import TaskSubmission, Tier

ToolHandler = Callable[
    [KernelClient, dict[str, Any], SessionStore, str | None], BaseModel | dict[str, Any] | str
]


@dataclass(frozen=True)
class ToolSpec:
    """Declarative mapping from an MCP tool to its kernel HTTP endpoint."""

    name: str
    description: str
    http_method: str
    path_template: str
    input_schema: dict[str, Any]
    handler: ToolHandler

    def to_mcp_tool(self) -> dict[str, Any]:
        return {
            "name": self.name,
            "description": self.description,
            "inputSchema": self.input_schema,
        }


def compact_schema(schema: dict[str, Any]) -> dict[str, Any]:
    """``schema`` without the ``title`` annotations pydantic generates for every model and field.

    They tell the model nothing the field names do not, and the model reads the definition on
    every turn. A *property* called ``title`` (a work order has one) is kept. An optional field
    (``anyOf`` the type or ``null``, default ``null``) is shown as the type alone: leaving it out
    says the same.
    """

    def walk(node: Any, *, names: bool = False) -> Any:
        if isinstance(node, dict):
            kept: dict[str, Any] = {}
            for key, value in cast("dict[str, Any]", node).items():
                if key == "title" and isinstance(value, str) and not names:
                    continue
                kept[key] = walk(value, names=key in ("properties", "$defs"))
            if "$ref" in kept and isinstance(kept.get("default"), dict) and not names:
                del kept["default"]  # a nested model's default repeats all its own defaults
            options = kept.get("anyOf")
            if (
                isinstance(options, list)
                and len(cast("list[Any]", options)) == 2
                and {"type": "null"} in cast("list[Any]", options)
                and kept.get("default", 0) is None
                and not names
            ):
                (real,) = (o for o in cast("list[Any]", options) if o != {"type": "null"})
                del kept["anyOf"], kept["default"]
                kept = {**cast("dict[str, Any]", real), **kept}
            return kept
        if isinstance(node, list):
            return [walk(item) for item in cast("list[Any]", node)]
        return node

    return inline_refs(cast("dict[str, Any]", walk(schema)))


def inline_refs(schema: dict[str, Any]) -> dict[str, Any]:
    """``schema`` with every ``{"$ref": "#/$defs/X"}`` replaced by the definition itself, and
    ``$defs`` removed (T-050). agy hands the model each tool's schema as a JSON file and the
    model did not resolve nested ``$ref`` (it never saw ``routing.max_tier``); inline fields are
    plainly visible. A reference to a definition that is already being expanded is left alone."""
    defs = cast("dict[str, Any]", schema.get("$defs", {}))

    def expand(node: Any, active: tuple[str, ...]) -> Any:
        if isinstance(node, list):
            return [expand(item, active) for item in cast("list[Any]", node)]
        if not isinstance(node, dict):
            return node
        fields = cast("dict[str, Any]", node)
        ref = fields.get("$ref")
        if isinstance(ref, str) and ref.startswith("#/$defs/"):
            name = ref.removeprefix("#/$defs/")
            if name in defs and name not in active:
                rest = {k: v for k, v in fields.items() if k != "$ref"}
                merged = {**cast("dict[str, Any]", defs[name]), **rest}
                return expand(merged, (*active, name))
        return {k: expand(v, active) for k, v in fields.items() if k != "$defs"}

    return cast("dict[str, Any]", expand(schema, ()))


_KERNEL_FIELDS = ("review", "review_of", "fix_of")
"""Work order fields the commander never sets: ``review`` is deprecated and ignored (T-063);
the other two mark the review and fix tasks the kernel makes. They still load from older logs,
but listing them in the tool definition would only spend its capped size."""


def _dispatch_schema() -> dict[str, Any]:
    schema = compact_schema(TaskSubmission.model_json_schema())
    props = cast("dict[str, Any]", schema["properties"])
    for name in _KERNEL_FIELDS:
        props.pop(name, None)
    return schema


def _req_str(args: dict[str, Any], key: str) -> str:
    val = args.get(key)
    if not isinstance(val, str) or not val.strip():
        raise ValueError(f"'{key}' must be a non-empty string")
    return val


def _opt_str(args: dict[str, Any], key: str) -> str | None:
    val = args.get(key)
    if val is None:
        return None
    if not isinstance(val, str):
        raise TypeError(f"'{key}' must be a string")
    return val


def _opt_format(args: dict[str, Any]) -> str:
    fmt = _opt_str(args, "format") or "text"
    if fmt not in ("text", "json"):
        raise ValueError(f"unknown format '{fmt}'; expected 'text' or 'json'")
    return fmt


def _task_flags(task: TaskSummary) -> list[str]:
    flags: list[str] = []
    if task.superseded:
        flags.append("superseded")
    if task.rework:
        flags.append("rework")
    if task.deferred_reason:
        flags.append(f"deferred:{task.deferred_reason}")
    if task.end_reason:
        flags.append(f"end:{task.end_reason}")
    if task.integration:
        flags.append(f"merge:{task.integration}")
    return flags


_REPORT_CLIP = 1500
"""The most of a morning report ``mission_status`` shows; ``orchestra status`` prints it whole."""


def _presence_line(view: StatusView) -> str:
    """Whether the user is here: a session that is not hosted reads this where a hosted brain
    reads the ``[用户: ...]`` line of each package (T-082)."""
    if view.presence.present:
        return "Presence: user present"
    reason = view.presence.away_reason or "away"
    return (
        f"Presence: user AWAY ({reason}): skip steps that need the user's answer, carry on "
        "with other work, and list what you skipped in your report"
    )


def _unattended_detail_lines(run: UnattendedView) -> list[str]:
    """What the unattended run put off, why it ended and, once it has, its morning report."""
    lines: list[str] = []
    if run.end_reason is not None:
        lines.append(f"  ended: {run.end_reason}")
    if run.deferred:
        lines.append(f"  Deferred to morning ({len(run.deferred)}):")
        for d in run.deferred:
            when = d.at.isoformat(timespec="minutes") if d.at is not None else "?"
            what = d.task or d.subject
            reason = " ".join(d.reason.split())
            lines.append(f"    {when} {d.kind} {what}: {reason}")
    if run.morning_report:
        report = run.morning_report.strip()
        if len(report) > _REPORT_CLIP:
            report = (
                report[: _REPORT_CLIP - 1]
                + "…\n(cut; the whole report: run `orchestra status` in the project)"
            )
        lines.append("  Morning report:")
        lines.extend("    " + line for line in report.splitlines())
    return lines


def format_status_compact(view: StatusView) -> str:
    """Format a ``StatusView`` as compact text preserving all key identifiers and reasons."""
    lines: list[str] = [
        f"seq={view.seq} active={','.join(view.active_missions) or '-'} "
        f"autonomy={view.autonomy.value}"
    ]
    lines.append(_presence_line(view))
    if view.missions:
        lines.append("Missions:")
        for m in view.missions:
            seat = m.seat_holder or "-"
            counts = ", ".join(f"{k}={v}" for k, v in sorted(m.task_counts.items()))
            count_part = f" ({counts})" if counts else ""
            lines.append(f'  {m.id} {m.status}/{m.mode} seat={seat} "{m.title}"{count_part}')
            sb = m.scoreboard
            if sb.total:
                lines.append(f"    Scoreboard {sb.done_count}/{sb.total}:")
                for item in sb.items:
                    mark = "x" if item.done else " "
                    note = f" - {item.note}" if item.note else ""
                    lines.append(f'      [{mark}] {item.id} "{item.title}"{note}')
    run = view.unattended
    if run is not None:
        approval = "approved" if run.approved else "not approved"
        orders = f"{len(run.drafts)} drafts, " if run.drafts else ""
        lines.append(
            f"Unattended: {run.status} ({approval} {run.approval}), {orders}"
            f"{run.ticket_count} tickets, budget {run.budget_pct:g}%, "
            f"ends {run.ends_at.isoformat(timespec='minutes')}"
        )
        if view.kernel_now is not None:
            lines.append(f"Kernel time now {view.kernel_now.isoformat(timespec='minutes')}")
        lines.extend(_unattended_detail_lines(run))
    if view.tasks:
        lines.append("Tasks:")
        for t in view.tasks:
            model_str = f"{t.vendor.value}/{t.model or '-'}" if t.vendor else "-"
            flags = _task_flags(t)
            flag_part = f" [{', '.join(flags)}]" if flags else ""
            lines.append(f'  {t.id} {t.status} {model_str} "{t.title}"{flag_part}')
    if view.pending_approvals:
        lines.append("Pending approvals:")
        for a in view.pending_approvals:
            task_part = f" {a.task}" if a.task else ""
            lines.append(f'  {a.id} {a.mission}{task_part} {a.kind} "{a.question}"')
    if view.jobs:
        lines.append("Jobs:")
        for j in view.jobs:
            exit_part = f" exit={j.exit_code}" if j.exit_code is not None else ""
            hook_part = (
                f" -> {j.on_job_done_action}"
                + (f"({j.follow_up_task})" if j.follow_up_task else "")
                if j.on_job_done_action
                else ""
            )
            lines.append(f"  {j.id} {j.status} {j.task} {j.name}{exit_part}{hook_part}")
    return "\n".join(lines)


def format_task_summary_compact(detail: TaskDetail) -> str:
    """Format the summary layer of ``TaskDetail`` as compact text."""
    s = detail.summary
    model_str = f"{s.vendor.value}/{s.model or '-'}" if s.vendor else "-"
    flags = _task_flags(s)
    flag_part = f" [{', '.join(flags)}]" if flags else ""
    lines: list[str] = [
        f'{s.id} {s.status} {s.mission} {s.kind} {model_str} "{s.title}"{flag_part}'
    ]
    if detail.checks is not None:
        results = ", ".join(
            f"{r.name}:{'ok' if r.passed else f'fail(exit={r.exit_code})'}"
            for r in detail.checks.results
        )
        lines.append(f"checks: passed={str(detail.checks.passed).lower()} [{results}]")
    if detail.questions:
        lines.append("questions:")
        for q in detail.questions:
            lines.append(f'  "{q}"')
    if s.worktree:
        lines.append(f"workspace: {s.worktree}")
    if detail.merge_commit:
        lines.append(f"merge_commit: {detail.merge_commit}")
    if detail.conflict_task:
        lines.append(f"conflict_task: {detail.conflict_task}")
    if detail.conflict_files:
        lines.append(f"conflict_files: {', '.join(detail.conflict_files)}")
    if detail.integration_note:
        lines.append(f"integration_note: {detail.integration_note}")
    return "\n".join(lines)


def format_model_catalog(catalog: ModelCatalog) -> str:
    """The models each vendor may run and what each tier names, as lines (T-069)."""
    if not catalog.vendors:
        return "models: not known to the kernel"
    lines = ["models (min_tier/max_tier name a ladder rung; CAUTIOUS = only when the user asks):"]
    for item in catalog.vendors:
        listed = (
            ", ".join(
                f"{m.alias}={m.id}(tier {m.tier if m.tier is not None else '?'})"
                + (" CAUTIOUS" if m.cautious else "")
                for m in item.models
            )
            or "none"
        )
        origin = " [read from its CLI]" if item.source == "cli" else ""
        lines.append(f"- {item.vendor.value}{origin}: {listed}")
        if item.error:
            lines.append(f"  list: {item.error}")
        if item.tiers:
            named = ", ".join(f"{t.tier}={t.rung} ({t.model})" for t in item.tiers)
            lines.append(f"  tiers: {named}")
        if item.note:
            lines.append(f"  note: {item.note}")
    if catalog.roles:
        lines.append("roles: " + "; ".join(f"{r}={route}" for r, route in catalog.roles.items()))
    if catalog.cautious:
        lines.append("cautious models (names): " + ", ".join(catalog.cautious))
    if catalog.start_rungs:
        lines.append("start rung: " + ", ".join(f"{k}={v}" for k, v in catalog.start_rungs.items()))
    return "\n".join(lines)


def format_quota_compact(view: QuotaView) -> str:
    """Format a ``QuotaView`` as compact text."""
    if not view.vendors:
        return "No quota data."
    lines: list[str] = []
    for v in view.vendors:
        if v.windows:
            win_str = ", ".join(
                f"{w.name}={w.used_percent:.1f}%"
                f"(reset={w.resets_at.isoformat() if w.resets_at else '-'})"
                for w in v.windows
            )
        else:
            win_str = "no-windows"
        read_at = v.read_at.isoformat() if v.read_at else "-"
        paused = f" paused_until={v.paused_until.isoformat()}" if v.paused_until else ""
        defer = " deferring" if v.deferring else ""
        lines.append(f"{v.vendor.value}: {win_str} read_at={read_at}{paused}{defer}")
    return "\n".join(lines)


# ---------------------------------------------------------------------------- handlers


def _handle_mission_status(
    client: KernelClient,
    args: dict[str, Any],
    _sessions: SessionStore,
    _session_id: str | None,
) -> BaseModel | str:
    mission = _opt_str(args, "mission")
    fmt = _opt_format(args)
    view = client.status(mission=mission)
    if fmt == "json":
        return view
    return format_status_compact(view)


def _handle_seat_claim(
    client: KernelClient,
    args: dict[str, Any],
    sessions: SessionStore,
    session_id: str | None,
) -> dict[str, Any]:
    mission_id = _req_str(args, "mission_id")
    grant = client.claim_seat(mission_id)
    receipt = grant.receipt
    if grant.deferred and receipt is not None:
        return {
            "claimed": False,
            "deferred": True,
            "mission": mission_id,
            "seq": receipt.seq,
            "message": (
                "An unattended run is active: the seat transfer was put off until the user is "
                "back and nobody was asked. The seat stays where it was."
            ),
        }
    if grant.already_held or receipt is None:
        return {
            "claimed": True,
            "already_held": True,
            "mission": mission_id,
            "message": "You already hold this seat; nothing changed. Do not claim again.",
        }
    if grant.pending_approval is not None:
        return {
            "claimed": False,
            "pending_approval": grant.pending_approval,
            "mission": mission_id,
            "seq": receipt.seq,
            "event_id": receipt.id,
            "event_type": receipt.type.value,
            "message": (
                f"Seat transfer approval {grant.pending_approval} requested; "
                "waiting for the user to approve."
            ),
        }
    sessions.set_token(session_id, grant.token)
    # Never expose the seat token to the model or logs.
    return {
        "claimed": True,
        "mission": mission_id,
        "seq": receipt.seq,
        "event_id": receipt.id,
        "event_type": receipt.type.value,
    }


def _handle_seat_release(
    client: KernelClient,
    args: dict[str, Any],
    sessions: SessionStore,
    session_id: str | None,
) -> BaseModel:
    mission_id = _req_str(args, "mission_id")
    reason = _opt_str(args, "reason") or ""
    receipt = client.release_seat(mission_id, reason=reason)
    sessions.clear_token(session_id)
    return receipt


def _handle_seat_transfer(
    client: KernelClient,
    args: dict[str, Any],
    sessions: SessionStore,
    session_id: str | None,
) -> BaseModel:
    mission_id = _req_str(args, "mission_id")
    to = args.get("to")
    body = SeatTransferBody(
        to=None if to is None else SessionIdentity.model_validate(to),
        consent=UserConsent(
            channel=ConsentChannel.NATIVE,
            question=_req_str(args, "question"),
            answer=_req_str(args, "answer"),
        ),
    )
    receipt = client.transfer_seat(mission_id, body)
    sessions.clear_token(session_id)
    return receipt


def _handle_task_dispatch(
    client: KernelClient,
    args: dict[str, Any],
    _sessions: SessionStore,
    _session_id: str | None,
) -> BaseModel:
    spec = TaskSubmission.model_validate(args)
    return client.dispatch_task(spec)


def _handle_task_cancel(
    client: KernelClient,
    args: dict[str, Any],
    _sessions: SessionStore,
    _session_id: str | None,
) -> BaseModel:
    task_id = _req_str(args, "task_id")
    reason = _req_str(args, "reason")
    return client.cancel_task(task_id, reason)


def _standing(outcome: TaskOutcome) -> str:
    """Where a submitted work order stands, appended to its line (T-047)."""
    text = f"; status {outcome.status}"
    if outcome.deferred_reason:
        return f"{text}, deferred: {outcome.deferred_reason}"
    if outcome.worktree:
        return f"{text}, yours to do in workspace {outcome.worktree}"
    if outcome.vendor is not None:
        return f"{text}, running on {outcome.vendor}/{outcome.model}"
    return text


def format_batch_result(result: BatchResult, verb: str) -> str:
    """The per-item outcome of a batch call as compact text: what worked, and why the rest did
    not (T-045)."""
    lines = [f"{verb}: {result.succeeded} ok, {result.failed} failed"]
    for item in result.items:
        if item.ok and item.receipt is not None:
            lines.append(
                f"{item.key} ok (seq {item.receipt.seq}, {item.receipt.type.value})"
                + (_standing(item.outcome) if item.outcome is not None else "")
            )
        elif item.error is not None:
            lines.append(
                f"{item.key} FAILED ({item.error.code}): {item.error.reason} "
                f"Hint: {item.error.hint}"
            )
    return "\n".join(lines)


def _handle_task_dispatch_batch(
    client: KernelClient,
    args: dict[str, Any],
    _sessions: SessionStore,
    _session_id: str | None,
) -> str:
    tasks = args.get("tasks")
    if not isinstance(tasks, list) or not tasks:
        raise ValueError("'tasks' must be a non-empty list of work-order specs")
    specs: list[dict[str, Any]] = []
    for index, item in enumerate(cast("list[object]", tasks), start=1):
        if not isinstance(item, dict):
            raise TypeError(f"tasks[{index}] must be an object with the fields of task_dispatch")
        specs.append(cast("dict[str, Any]", item))
    return format_batch_result(client.dispatch_tasks(specs), "task_dispatch_batch")


def _handle_task_cancel_batch(
    client: KernelClient,
    args: dict[str, Any],
    _sessions: SessionStore,
    _session_id: str | None,
) -> str:
    ids = args.get("task_ids")
    if (
        not isinstance(ids, list)
        or not ids
        or not all(isinstance(i, str) for i in cast("list[object]", ids))
    ):
        raise ValueError("'task_ids' must be a non-empty list of work-order ids")
    reason = _req_str(args, "reason")
    return format_batch_result(
        client.cancel_tasks(cast("list[str]", ids), reason), "task_cancel_batch"
    )


def _handle_task_answer(
    client: KernelClient,
    args: dict[str, Any],
    _sessions: SessionStore,
    _session_id: str | None,
) -> BaseModel:
    task_id = _req_str(args, "task_id")
    body = AnswerBody(answer=_req_str(args, "answer"))
    return client.answer_task(task_id, body.answer)


def _handle_task_steer(
    client: KernelClient,
    args: dict[str, Any],
    _sessions: SessionStore,
    _session_id: str | None,
) -> BaseModel:
    task_id = _req_str(args, "task_id")
    body = SteerBody(text=_req_str(args, "text"))
    return client.steer_task(task_id, body.text)


def _handle_task_retry(
    client: KernelClient,
    args: dict[str, Any],
    _sessions: SessionStore,
    _session_id: str | None,
) -> BaseModel:
    task_id = _req_str(args, "task_id")
    reason = _opt_str(args, "reason") or ""
    escalate = args.get("escalate", False)
    if not isinstance(escalate, bool):
        raise TypeError("'escalate' must be a boolean")
    tier = _opt_str(args, "max_tier")
    return client.retry_task(
        task_id, reason=reason, escalate=escalate, max_tier=None if tier is None else Tier(tier)
    )


def _handle_task_get(
    client: KernelClient,
    args: dict[str, Any],
    _sessions: SessionStore,
    _session_id: str | None,
) -> BaseModel | dict[str, Any] | str:
    task_id = _req_str(args, "task_id")
    detail = _opt_str(args, "detail") or "summary"
    fmt = _opt_format(args)
    if detail == "summary":
        full = client.get_task(task_id)
        if fmt == "text":
            return format_task_summary_compact(full)
        return {
            "summary": full.summary.model_dump(mode="json"),
            "questions": list(full.questions),
            "checks": full.checks.model_dump(mode="json") if full.checks else None,
            "merge_commit": full.merge_commit,
            "conflict_files": list(full.conflict_files),
            "conflict_task": full.conflict_task,
            "integration_note": full.integration_note,
        }
    if detail == "report":
        full = client.get_task(task_id)
        return {
            "summary": full.summary.model_dump(mode="json"),
            "report": full.report.model_dump(mode="json") if full.report else None,
            "delivery": full.delivery.model_dump(mode="json") if full.delivery else None,
        }
    if detail == "attempt":
        return client.get_task(task_id)
    if detail == "diff":
        return client.get_task_diff(task_id)
    if detail == "log":
        attempt_raw = args.get("attempt")
        attempt: int | None = None
        if attempt_raw is not None:
            if not isinstance(attempt_raw, int) or isinstance(attempt_raw, bool) or attempt_raw < 1:
                raise ValueError("'attempt' must be a positive integer")
            attempt = attempt_raw
        return client.get_task_raw(task_id, attempt=attempt)
    raise ValueError(
        f"unknown detail level '{detail}'; expected summary, report, diff, log, or attempt"
    )


def _handle_decision_record(
    client: KernelClient,
    args: dict[str, Any],
    _sessions: SessionStore,
    _session_id: str | None,
) -> BaseModel:
    mission_id = _req_str(args, "mission_id")
    draft_data = {k: v for k, v in args.items() if k != "mission_id"}
    draft = DecisionDraft.model_validate(draft_data)
    return client.record_decision(mission_id, draft)


def _handle_decision_supersede(
    client: KernelClient,
    args: dict[str, Any],
    _sessions: SessionStore,
    _session_id: str | None,
) -> BaseModel:
    decision_id = _req_str(args, "decision_id")
    body_data = {k: v for k, v in args.items() if k != "decision_id"}
    body = SupersedeBody.model_validate(body_data)
    return client.supersede_decision(decision_id, body)


def _handle_approval_request(
    client: KernelClient,
    args: dict[str, Any],
    _sessions: SessionStore,
    _session_id: str | None,
) -> BaseModel:
    mission_id = _req_str(args, "mission_id")
    body_data = {k: v for k, v in args.items() if k != "mission_id"}
    body = ApprovalBody.model_validate(body_data)
    return client.request_approval(mission_id, body)


def _handle_approval_record(
    client: KernelClient,
    args: dict[str, Any],
    _sessions: SessionStore,
    _session_id: str | None,
) -> BaseModel:
    approval_id = _req_str(args, "approval_id")
    approved = args.get("approved")
    if not isinstance(approved, bool):
        raise TypeError("'approved' must be a boolean")
    picked = args.get("selected")
    minutes = args.get("ends_in_minutes")
    budget = args.get("budget_pct")
    body = ApprovalResolveBody(
        approved=approved,
        consent=UserConsent(
            channel=ConsentChannel.NATIVE,
            question=_req_str(args, "question"),
            answer=_req_str(args, "answer"),
        ),
        selected=None if picked is None else tuple(picked),
        ends_in_minutes=None if minutes is None else int(minutes),
        budget_pct=None if budget is None else float(budget),
    )
    return client.resolve_approval(approval_id, body)


def _handle_review_request(
    client: KernelClient,
    args: dict[str, Any],
    _sessions: SessionStore,
    _session_id: str | None,
) -> BaseModel:
    task_id = _req_str(args, "task_id")
    picked = _opt_str(args, "vendor")
    return client.review_task(task_id, Vendor(picked) if picked else None)


def _handle_integration_request(
    client: KernelClient,
    args: dict[str, Any],
    _sessions: SessionStore,
    _session_id: str | None,
) -> BaseModel:
    approval = _opt_str(args, "approval_id")
    if approval:
        return client.merge_main(approval)
    return client.integrate_task(_req_str(args, "task_id"))


def _expected_status(args: dict[str, Any]) -> str | None:
    expected = args.get("expected_status")
    if expected is not None and expected not in ("draft", "active", "paused", "completed"):
        raise ValueError("expected_status must be active or completed (or draft or paused)")
    return cast("str | None", expected)


def _lifecycle_answer(
    result: BaseModel, sessions: SessionStore, session_id: str | None
) -> BaseModel | dict[str, Any]:
    """A reopen or activation's answer: what the proposal tool returns when the brain now
    commands the mission (T-075); the seat token stays with the session, not in the text."""
    if not isinstance(result, LifecycleReceipt):
        return result
    if result.seat_token:
        sessions.set_token(session_id, result.seat_token)
    found = result.model_dump(mode="json", exclude={"seat_token", "note"})
    found["seat_held"] = result.seat_held
    if result.note:
        found["note"] = result.note
    return found


def _handle_mission_activate(
    client: KernelClient,
    args: dict[str, Any],
    sessions: SessionStore,
    session_id: str | None,
) -> BaseModel | dict[str, Any]:
    expected = _expected_status(args)
    return _lifecycle_answer(
        client.lifecycle_mission(
            _req_str(args, "mission_id"),
            "activate",
            expected=cast("Any", expected),
        ),
        sessions,
        session_id,
    )


def _handle_mission_complete(
    client: KernelClient,
    args: dict[str, Any],
    _sessions: SessionStore,
    _session_id: str | None,
) -> BaseModel:
    expected = _expected_status(args)
    impact = args.get("expected_impact")
    return client.lifecycle_mission(
        _req_str(args, "mission_id"),
        "complete",
        expected=cast("Any", expected),
        expected_impact=ExpectedImpact.model_validate(impact) if impact is not None else None,
    )


def format_completion_preview(preview: CompletionPreview) -> str:
    """The impact of completing a mission as text, with the ``expected_impact`` to hand back."""
    lines = [f"Completing {preview.mission} would:"]
    if preview.blocking:
        listed = ", ".join(f'{t.id} {t.status} "{t.title}"' for t in preview.blocking)
        lines.append(f"- be REFUSED while these are in progress: {listed}")
    if preview.withdrawn:
        listed = ", ".join(f'{t.id} {t.status} "{t.title}"' for t in preview.withdrawn)
        lines.append(f"- withdraw (cancel) work orders: {listed}")
    if preview.closed_approvals:
        listed = ", ".join(f'{a.id} "{a.question}"' for a in preview.closed_approvals)
        lines.append(f"- close (reject) approvals: {listed}")
    if len(lines) == 1:
        lines.append("- withdraw no work orders and close no approvals")
    impact = ExpectedImpact(
        withdrawn_tasks=tuple(t.id for t in preview.withdrawn),
        closed_approvals=tuple(a.id for a in preview.closed_approvals),
    )
    lines.append("expected_impact: " + impact.model_dump_json())
    lines.append(
        "Next step: tell the user this impact and confirm once in the chat; after they agree, "
        "call mission_complete."
        if preview.confirm_in_chat
        else "Next step: call mission_complete now (with expected_impact); it opens an approval. "
        "Then tell the user it needs their approval, ask a yes/no question, and record the "
        "answer with approval_record."
    )
    return "\n".join(lines)


def _handle_mission_completion_preview(
    client: KernelClient,
    args: dict[str, Any],
    _sessions: SessionStore,
    _session_id: str | None,
) -> str:
    return format_completion_preview(client.completion_preview(_req_str(args, "mission_id")))


def _handle_mission_reopen(
    client: KernelClient,
    args: dict[str, Any],
    sessions: SessionStore,
    session_id: str | None,
) -> BaseModel | dict[str, Any]:
    expected = _expected_status(args)
    return _lifecycle_answer(
        client.lifecycle_mission(
            _req_str(args, "mission_id"),
            "reopen",
            expected=cast("Any", expected),
        ),
        sessions,
        session_id,
    )


def _handle_relay_to_holder(
    client: KernelClient,
    args: dict[str, Any],
    _sessions: SessionStore,
    _session_id: str | None,
) -> BaseModel:
    mission_id = _req_str(args, "mission_id")
    body = RelayBody(
        branch=_req_str(args, "branch"),
        text=_req_str(args, "text"),
        source_entry=_opt_str(args, "source_entry") or "mcp",
    )
    return client.relay_to_holder(mission_id, body)


def _handle_plan_update(
    client: KernelClient,
    args: dict[str, Any],
    _sessions: SessionStore,
    _session_id: str | None,
) -> BaseModel:
    mission_id = _req_str(args, "mission_id")
    body = PlanBody(branch=_opt_str(args, "branch") or "B-01", text=_req_str(args, "text"))
    return client.update_plan(mission_id, body)


def _handle_scoreboard(
    client: KernelClient,
    args: dict[str, Any],
    _sessions: SessionStore,
    _session_id: str | None,
) -> BaseModel:
    mission_id = _req_str(args, "mission_id")
    body = ScoreboardBody.model_validate({k: v for k, v in args.items() if k != "mission_id"})
    return client.change_scoreboard(mission_id, body)


def _handle_unattended(
    client: KernelClient,
    args: dict[str, Any],
    _sessions: SessionStore,
    _session_id: str | None,
) -> BaseModel:
    return client.change_unattended(UnattendedBody.model_validate(args))


def _handle_knowledge_write(
    client: KernelClient,
    args: dict[str, Any],
    _sessions: SessionStore,
    _session_id: str | None,
) -> BaseModel:
    mission_id = _req_str(args, "mission_id")
    body_data = {k: v for k, v in args.items() if k != "mission_id"}
    body = KnowledgeBody.model_validate(body_data)
    return client.write_knowledge(mission_id, body)


def _handle_mission_doc(
    client: KernelClient,
    args: dict[str, Any],
    _sessions: SessionStore,
    _session_id: str | None,
) -> str:
    mission_id = _req_str(args, "mission_id")
    op = _opt_str(args, "op") or "list"
    if op == "list":
        docs = client.list_docs(mission_id).docs
        if not docs:
            return f"{mission_id} has no documents yet"
        return "\n".join(f"{d.name} ({d.size} bytes, sha256 {d.sha256[:12]})" for d in docs)
    name = _req_str(args, "name")
    if op == "read":
        return client.read_doc(mission_id, name).text
    if op != "write":
        raise ValueError(f"unknown op '{op}'; expected list, read or write")
    written = client.write_doc(mission_id, name, _req_str(args, "text"))
    text = f"wrote {name} (sha256 {written.sha256[:12]}, event {written.receipt.seq})"
    if written.approval is not None:
        text += f"; user review {written.approval} is open, the earlier approval no longer counts"
    return text


def _handle_task_deliver(
    client: KernelClient,
    args: dict[str, Any],
    _sessions: SessionStore,
    _session_id: str | None,
) -> BaseModel:
    task_id = _req_str(args, "task_id")
    body = DeliverBody.model_validate({k: v for k, v in args.items() if k != "task_id"})
    return client.deliver_task(task_id, body)


def _handle_quota_get(
    client: KernelClient,
    args: dict[str, Any],
    _sessions: SessionStore,
    _session_id: str | None,
) -> BaseModel | str:
    fmt = _opt_format(args)
    view = client.refresh_quota() if args.get("refresh") is True else client.get_quota()
    if fmt == "json":
        return view
    return format_quota_compact(view)


def _handle_project_settings(
    client: KernelClient,
    args: dict[str, Any],
    _sessions: SessionStore,
    _session_id: str | None,
) -> str:
    op = _req_str(args, "op")
    notes: list[str] = []
    if op == "set":
        autonomy = _opt_str(args, "autonomy")
        five_hour, weekly = args.get("five_hour"), args.get("weekly")
        if autonomy is None and five_hour is None and weekly is None:
            raise ValueError("op=set needs autonomy, or five_hour and weekly, or both")
        if autonomy is not None:
            client.set_autonomy(AutonomyLevel(autonomy))
            notes.append(f"autonomy set to {autonomy}")
        if five_hour is not None or weekly is not None:
            if five_hour is None or weekly is None:
                raise ValueError("a reserve needs both five_hour and weekly (0-50 each)")
            client.set_reserve(float(five_hour), float(weekly))
            notes.append("reserve set (affects work orders submitted from now on)")
        return "\n".join(notes)
    if op != "get":
        raise ValueError("'op' must be get or set")
    reserve = client.get_reserve()
    held = "default" if reserve.is_default else "set by the user"
    settings = (
        f"autonomy={client.get_autonomy().autonomy.value} reserve five_hour={reserve.five_hour:g}% "
        f"weekly={reserve.weekly:g}% ({held})"
    )
    return f"{settings}\n{format_model_catalog(client.get_models())}"


def _handle_propose(
    client: KernelClient,
    args: dict[str, Any],
    _sessions: SessionStore,
    _session_id: str | None,
) -> BaseModel:
    mission_id = _req_str(args, "mission_id")
    body_data = {k: v for k, v in args.items() if k != "mission_id"}
    body = ProposalBody.model_validate(body_data)
    return client.propose(mission_id, body)


def _handle_mission_propose(
    client: KernelClient,
    args: dict[str, Any],
    sessions: SessionStore,
    session_id: str | None,
) -> BaseModel | dict[str, Any]:
    spec = MissionProposalSpec.model_validate(args)
    result = client.propose_mission(spec)
    if result.seat_token:
        sessions.set_token(session_id, result.seat_token)
    if result.mission is not None:
        found: dict[str, Any] = {
            "mission": result.mission,
            "activated": result.activated,
            "seat_held": result.seat_held,
            "seq": result.receipt.seq,
            "event_id": result.receipt.id,
        }
        if result.note:
            found["note"] = result.note
        return found
    return result.model_dump(mode="json", exclude={"seat_token"})


def _handle_repo_init_request(
    client: KernelClient,
    args: dict[str, Any],
    _sessions: SessionStore,
    _session_id: str | None,
) -> BaseModel:
    mission_id = _req_str(args, "mission_id")
    commit_message = args.get("commit_message")
    if commit_message is not None and not isinstance(commit_message, str):
        raise TypeError("'commit_message' must be a string")
    return client.request_repo_init(mission_id, commit_message=commit_message)


def _handle_permission_prompt(
    client: KernelClient,
    args: dict[str, Any],
    _sessions: SessionStore,
    _session_id: str | None,
) -> str:
    """Claude Code's ``--permission-prompt-tool`` call: the answer is the JSON it expects."""
    tool_name = _req_str(args, "tool_name")
    raw_input = args.get("input")
    if raw_input is not None and not isinstance(raw_input, dict):
        raise TypeError("'input' must be an object")
    tool_use_id = args.get("tool_use_id")
    answer = client.ask_permission(
        PermissionAskBody(
            tool_name=tool_name,
            input=cast("dict[str, object]", raw_input or {}),
            tool_use_id=tool_use_id if isinstance(tool_use_id, str) else None,
        )
    )
    if answer.behavior == "allow":
        return json.dumps(
            {"behavior": "allow", "updatedInput": answer.updated_input or {}}, ensure_ascii=False
        )
    return json.dumps({"behavior": "deny", "message": answer.message}, ensure_ascii=False)


# ---------------------------------------------------------------------------- tool registry

_SESSION_IDENTITY_SCHEMA: dict[str, Any] = {
    "type": "object",
    "properties": {
        "entry": {"type": "string", "description": "e.g. 'claude-code', 'codex', 'agy'."},
        "harness": {"type": "string", "enum": ["claude", "codex", "agy"]},
        "session_key": {"type": "string"},
    },
    "required": ["entry", "harness", "session_key"],
    "additionalProperties": False,
}

_DECISION_DRAFT_PROPS: dict[str, Any] = {
    "level": {
        "type": "string",
        "enum": ["L0", "L1", "L2", "L3"],
        "description": (
            "L0 plan execution, L1 local/reversible, L2 scope/direction, L3 red-line/irreversible."
        ),
    },
    "title": {"type": "string"},
    "rationale": {"type": "string"},
    "alternatives": {
        "type": "array",
        "items": {
            "type": "object",
            "properties": {"title": {"type": "string"}, "why_not": {"type": "string"}},
            "required": ["title"],
        },
    },
    "advisors": {
        "type": "array",
        "items": {
            "type": "object",
            "properties": {
                "advisor": {"type": "string"},
                "position": {"type": "string"},
                "changed": {"type": "boolean"},
                "persuaded_by": {"type": "string"},
            },
            "required": ["advisor", "position"],
        },
    },
    "resolution": {
        "type": "string",
        "enum": ["consensus", "commander", "user", "experiment", "parallel"],
    },
    "approval_qa": {
        "type": "array",
        "items": {
            "type": "object",
            "properties": {"question": {"type": "string"}, "answer": {"type": "string"}},
            "required": ["question", "answer"],
        },
    },
}

_EXPECTED_STATUS: dict[str, Any] = {
    "type": "string",
    "description": "The mission status you last saw; a changed status refuses the call.",
}

TOOL_SPECS: tuple[ToolSpec, ...] = (
    ToolSpec(
        name="mission_status",
        description=("Overview of missions, tasks, pending approvals and background jobs."),
        http_method="GET",
        path_template=f"{API_PREFIX}/status",
        input_schema={
            "type": "object",
            "properties": {
                "mission": {
                    "type": "string",
                    "description": "Mission id (default: the only active one).",
                },
                "format": {
                    "type": "string",
                    "enum": ["text", "json"],
                    "default": "text",
                    "description": "Output format: compact text (default) or full JSON.",
                },
                "refresh": {"type": "boolean", "description": "read the windows now"},
            },
            "additionalProperties": False,
        },
        handler=_handle_mission_status,
    ),
    ToolSpec(
        name="seat_claim",
        description=(
            "Claim a mission's command seat ONCE (already_held: no-op). If another session "
            "holds it, ask the user to transfer; do not retry rejected commands."
        ),
        http_method="POST",
        path_template=f"{API_PREFIX}/missions/{{mission_id}}/seat:claim",
        input_schema={
            "type": "object",
            "properties": {
                "mission_id": {"type": "string", "description": "Mission id, e.g. M-0001."}
            },
            "required": ["mission_id"],
            "additionalProperties": False,
        },
        handler=_handle_seat_claim,
    ),
    ToolSpec(
        name="seat_release",
        description=("Release the command seat this session holds."),
        http_method="POST",
        path_template=f"{API_PREFIX}/missions/{{mission_id}}/seat:release",
        input_schema={
            "type": "object",
            "properties": {
                "mission_id": {"type": "string"},
                "reason": {
                    "type": "string",
                    "description": "Optional reason for releasing the seat.",
                },
            },
            "required": ["mission_id"],
            "additionalProperties": False,
        },
        handler=_handle_seat_release,
    ),
    ToolSpec(
        name="seat_transfer",
        description=(
            "Transfer the command seat with the user's verbatim consent; omit 'to' to take it "
            "yourself."
        ),
        http_method="POST",
        path_template=f"{API_PREFIX}/missions/{{mission_id}}/seat:transfer",
        input_schema={
            "type": "object",
            "properties": {
                "mission_id": {"type": "string"},
                "to": _SESSION_IDENTITY_SCHEMA,
                "question": {
                    "type": "string",
                    "description": "Verbatim confirmation question asked to the user.",
                },
                "answer": {
                    "type": "string",
                    "description": "Verbatim explicit approval answer from the user.",
                },
            },
            "required": ["mission_id", "question", "answer"],
            "additionalProperties": False,
        },
        handler=_handle_seat_transfer,
    ),
    ToolSpec(
        name="task_dispatch",
        description=(
            "Dispatch ONE work order (several: task_dispatch_batch). Omit id. Use "
            "routing.pin_vendor (agy = Gemini) and min_tier/max_tier (e.g. max_tier='low' "
            "for simple work; see routing.yaml). "
            "Cautious models (costly): only when the user names one, via confirm_cautious + "
            "cautious_reason. Report returned status/deferred_reason to user."
        ),
        http_method="POST",
        path_template=f"{API_PREFIX}/tasks",
        input_schema=_dispatch_schema(),
        handler=_handle_task_dispatch,
    ),
    ToolSpec(
        name="task_cancel",
        description=("Cancel ONE pending or running task (several: task_cancel_batch)."),
        http_method="POST",
        path_template=f"{API_PREFIX}/tasks/{{task_id}}:cancel",
        input_schema={
            "type": "object",
            "properties": {
                "task_id": {"type": "string"},
                "reason": {"type": "string"},
            },
            "required": ["task_id", "reason"],
            "additionalProperties": False,
        },
        handler=_handle_task_cancel,
    ),
    ToolSpec(
        name="task_dispatch_batch",
        description=(
            "Dispatch several work orders in ONE call (never loop task_dispatch). Same fields as "
            "task_dispatch (omit id; routing.pin_vendor/min_tier/max_tier); a failing item stops "
            "no other. Report each status/deferred_reason."
        ),
        http_method="POST",
        path_template=f"{API_PREFIX}/tasks:dispatch_batch",
        input_schema={
            "type": "object",
            "properties": {
                "tasks": {
                    "type": "array",
                    "minItems": 1,
                    "maxItems": MAX_BATCH_ITEMS,
                    "items": {
                        "type": "object",
                        "description": "A work order: exactly the fields of task_dispatch.",
                    },
                },
            },
            "required": ["tasks"],
            "additionalProperties": False,
        },
        handler=_handle_task_dispatch_batch,
    ),
    ToolSpec(
        name="task_cancel_batch",
        description=(
            "Cancel several tasks with one reason: list ALL ids in this one call, never one "
            "task_cancel each. A task that cannot be cancelled is reported; the others proceed."
        ),
        http_method="POST",
        path_template=f"{API_PREFIX}/tasks:cancel_batch",
        input_schema={
            "type": "object",
            "properties": {
                "task_ids": {
                    "type": "array",
                    "minItems": 1,
                    "maxItems": MAX_BATCH_ITEMS,
                    "items": {"type": "string"},
                },
                "reason": {"type": "string"},
            },
            "required": ["task_ids", "reason"],
            "additionalProperties": False,
        },
        handler=_handle_task_cancel_batch,
    ),
    ToolSpec(
        name="task_answer",
        description=("Answer blocking questions on a blocked task so it can resume."),
        http_method="POST",
        path_template=f"{API_PREFIX}/tasks/{{task_id}}:answer",
        input_schema={
            "type": "object",
            "properties": {
                "task_id": {"type": "string"},
                "answer": {"type": "string"},
            },
            "required": ["task_id", "answer"],
            "additionalProperties": False,
        },
        handler=_handle_task_answer,
    ),
    ToolSpec(
        name="task_steer",
        description=("Send supplementary instructions to a running task."),
        http_method="POST",
        path_template=f"{API_PREFIX}/tasks/{{task_id}}:steer",
        input_schema={
            "type": "object",
            "properties": {
                "task_id": {"type": "string"},
                "text": {"type": "string"},
            },
            "required": ["task_id", "text"],
            "additionalProperties": False,
        },
        handler=_handle_task_steer,
    ),
    ToolSpec(
        name="task_retry",
        description=("Retry a failed or interrupted task, same tier unless escalate=true."),
        http_method="POST",
        path_template=f"{API_PREFIX}/tasks/{{task_id}}:retry",
        input_schema={
            "type": "object",
            "properties": {
                "task_id": {"type": "string"},
                "reason": {
                    "type": "string",
                    "description": "Optional guidance for the next attempt.",
                },
                "escalate": {"type": "boolean"},
                "max_tier": {"type": "string", "enum": ["low", "mid", "high"]},
            },
            "required": ["task_id"],
            "additionalProperties": False,
        },
        handler=_handle_task_retry,
    ),
    ToolSpec(
        name="task_get",
        description=(
            "Inspect a task progressively: summary, report, diff, log (raw output), or attempt "
            "(full detail)."
        ),
        http_method="GET",
        path_template=f"{API_PREFIX}/tasks/{{task_id}}",
        input_schema={
            "type": "object",
            "properties": {
                "task_id": {"type": "string"},
                "detail": {
                    "type": "string",
                    "enum": ["summary", "report", "diff", "log", "attempt"],
                    "default": "summary",
                },
                "attempt": {
                    "type": "integer",
                    "minimum": 1,
                    "description": "Attempt number (detail 'log').",
                },
                "format": {
                    "type": "string",
                    "enum": ["text", "json"],
                    "default": "text",
                    "description": "Summary format: compact text (default) or JSON.",
                },
            },
            "required": ["task_id"],
            "additionalProperties": False,
        },
        handler=_handle_task_get,
    ),
    ToolSpec(
        name="decision_record",
        description=("Record a new architectural or planning decision for a mission."),
        http_method="POST",
        path_template=f"{API_PREFIX}/missions/{{mission_id}}/decisions",
        input_schema={
            "type": "object",
            "properties": {
                "mission_id": {"type": "string"},
                **_DECISION_DRAFT_PROPS,
            },
            "required": ["mission_id", "level", "title", "rationale", "resolution"],
            "additionalProperties": False,
        },
        handler=_handle_decision_record,
    ),
    ToolSpec(
        name="decision_supersede",
        description=(
            "Supersede an existing decision with a new version and optional task dispositions. "
        ),
        http_method="POST",
        path_template=f"{API_PREFIX}/decisions/{{decision_id}}:supersede",
        input_schema={
            "type": "object",
            "properties": {
                "decision_id": {"type": "string"},
                "draft": {
                    "type": "object",
                    "properties": _DECISION_DRAFT_PROPS,
                    "required": ["level", "title", "rationale", "resolution"],
                },
                "dispositions": {
                    "type": "array",
                    "items": {
                        "type": "object",
                        "properties": {
                            "task": {"type": "string"},
                            "action": {"type": "string", "enum": ["finish", "stop"]},
                        },
                        "required": ["task", "action"],
                    },
                },
            },
            "required": ["decision_id", "draft"],
            "additionalProperties": False,
        },
        handler=_handle_decision_supersede,
    ),
    ToolSpec(
        name="approval_request",
        description="Create a pending L3 approval request for the user.",
        http_method="POST",
        path_template=f"{API_PREFIX}/missions/{{mission_id}}/approvals",
        input_schema={
            "type": "object",
            "properties": {
                "mission_id": {"type": "string"},
                "kind": {
                    "type": "string",
                    "enum": [
                        k.value for k in ApprovalKind if k is not ApprovalKind.TOOL_PERMISSION
                    ],
                },
                "question": {"type": "string"},
                "task": {"type": "string"},
                "merge_mission": {"type": "string", "description": "merge_main: mission to merge"},
                "requirements": {"type": "string"},
            },
            "required": ["mission_id", "kind", "question"],
            "additionalProperties": False,
        },
        handler=_handle_approval_request,
    ),
    ToolSpec(
        name="approval_record",
        description=(
            "Record the user's answer to an approval (DEC-06): question as asked, answer "
            "verbatim. Night plan: may set ends_in_minutes, budget_pct, selected."
        ),
        http_method="POST",
        path_template=f"{API_PREFIX}/approvals/{{approval_id}}:resolve",
        input_schema={
            "type": "object",
            "properties": {
                "approval_id": {"type": "string"},
                "approved": {"type": "boolean"},
                "question": {
                    "type": "string",
                    "description": "Verbatim confirmation question asked to the user.",
                },
                "answer": {"type": "string", "description": "Verbatim explicit user response."},
                "selected": {
                    "type": "array",
                    "items": {"type": "integer"},
                    "description": "night plan: ticked draft positions (default all)",
                },
                "ends_in_minutes": {"type": "integer"},
                "budget_pct": {"type": "number"},
            },
            "required": ["approval_id", "approved", "question", "answer"],
            "additionalProperties": False,
        },
        handler=_handle_approval_record,
    ),
    ToolSpec(
        name="review_request",
        description="Advisory review of a verified task; opinion only.",
        http_method="POST",
        path_template=f"{API_PREFIX}/tasks/{{task_id}}:review",
        input_schema={
            "type": "object",
            "properties": {
                "task_id": {"type": "string"},
                "vendor": {"enum": ["claude", "codex", "agy"]},
            },
            "required": ["task_id"],
            "additionalProperties": False,
        },
        handler=_handle_review_request,
    ),
    ToolSpec(
        name="integration_request",
        description=(
            "Merge a verified task into the integration line (task_id), or an approved "
            "merge_main approval's mission into the mainline (approval_id)."
        ),
        http_method="POST",
        path_template=f"{API_PREFIX}/integrations",
        input_schema={
            "type": "object",
            "properties": {"task_id": {"type": "string"}, "approval_id": {"type": "string"}},
            "additionalProperties": False,
        },
        handler=_handle_integration_request,
    ),
    ToolSpec(
        name="mission_activate",
        description=("Reactivate an old paused or draft mission."),
        http_method="POST",
        path_template=f"{API_PREFIX}/missions/{{mission_id}}:activate",
        input_schema={
            "type": "object",
            "properties": {"mission_id": {"type": "string"}, "expected_status": _EXPECTED_STATUS},
            "required": ["mission_id"],
            "additionalProperties": False,
        },
        handler=_handle_mission_activate,
    ),
    ToolSpec(
        name="mission_completion_preview",
        description=(
            "What completing a mission would do: orders blocking it, orders withdrawn, "
            "approvals closed. Read-only; pass expected_impact to mission_complete."
        ),
        http_method="GET",
        path_template=f"{API_PREFIX}/missions/{{mission_id}}/completion-preview",
        input_schema={
            "type": "object",
            "properties": {"mission_id": {"type": "string"}},
            "required": ["mission_id"],
            "additionalProperties": False,
        },
        handler=_handle_mission_completion_preview,
    ),
    ToolSpec(
        name="mission_complete",
        description=(
            "Complete a mission, only when the user asked to end it. Needs expected_impact "
            "from mission_completion_preview; refused if the impact changed. Its commander in "
            "'auto' (after telling the user the impact and asking once) completes at once; "
            "otherwise it opens an approval: ask the user in chat, then approval_record."
        ),
        http_method="POST",
        path_template=f"{API_PREFIX}/missions/{{mission_id}}:complete",
        input_schema={
            "type": "object",
            "properties": {
                "mission_id": {"type": "string"},
                "expected_impact": {
                    "type": "object",
                    "properties": {
                        "withdrawn_tasks": {"type": "array", "items": {"type": "string"}},
                        "closed_approvals": {"type": "array", "items": {"type": "string"}},
                    },
                },
                "expected_status": _EXPECTED_STATUS,
            },
            "required": ["mission_id", "expected_impact"],
            "additionalProperties": False,
        },
        handler=_handle_mission_complete,
    ),
    ToolSpec(
        name="mission_reopen",
        description=(
            "Reopen a completed mission; you command it if it has no commander. "
            "'ask' mode: user approves first."
        ),
        http_method="POST",
        path_template=f"{API_PREFIX}/missions/{{mission_id}}:reopen",
        input_schema={
            "type": "object",
            "properties": {"mission_id": {"type": "string"}, "expected_status": _EXPECTED_STATUS},
            "required": ["mission_id"],
            "additionalProperties": False,
        },
        handler=_handle_mission_reopen,
    ),
    ToolSpec(
        name="relay_to_holder",
        description="Relay user words verbatim to a branch holder.",
        http_method="POST",
        path_template=f"{API_PREFIX}/missions/{{mission_id}}/relay",
        input_schema={
            "type": "object",
            "properties": {
                "mission_id": {"type": "string"},
                "branch": {"type": "string"},
                "text": {"type": "string"},
                "source_entry": {"type": "string"},
            },
            "required": ["mission_id", "branch", "text"],
            "additionalProperties": False,
        },
        handler=_handle_relay_to_holder,
    ),
    ToolSpec(
        name="plan_update",
        description="Replace the mission plan markdown text.",
        http_method="POST",
        path_template=f"{API_PREFIX}/missions/{{mission_id}}/plans",
        input_schema={
            "type": "object",
            "properties": {
                "mission_id": {"type": "string"},
                "text": {"type": "string"},
            },
            "required": ["mission_id", "text"],
            "additionalProperties": False,
        },
        handler=_handle_plan_update,
    ),
    ToolSpec(
        name="scoreboard",
        description="Edit the mission's progress checklist.",
        http_method="POST",
        path_template=f"{API_PREFIX}/missions/{{mission_id}}/scoreboard",
        input_schema={
            "type": "object",
            "properties": {
                "mission_id": {"type": "string"},
                "op": {"enum": ["add", "update", "remove"]},
                "item": {"type": "string", "description": "id like s1 (update, remove)"},
                "title": {"type": "string", "description": "max 120 chars"},
                "note": {"type": "string", "description": "max 200; empty clears"},
                "done": {"type": "boolean"},
            },
            "required": ["mission_id", "op"],
            "additionalProperties": False,
        },
        handler=_handle_scoreboard,
    ),
    ToolSpec(
        name="unattended",
        description=(
            "Unattended run. Explain the plan in chat first (orders, executors, budget, end). "
            "plan: tasks (drafts like task_dispatch, no id, none submitted yet), ends_in_minutes "
            "(counted from approval), budget_pct; then ask the user to approve: approval_record "
            "submits the tasks and starts the run. end: stop. budget: change budget_pct, "
            "with a reason."
        ),
        http_method="POST",
        path_template=f"{API_PREFIX}/project/unattended",
        input_schema={
            "type": "object",
            "properties": {
                "op": {"enum": ["plan", "end", "budget"]},
                "tasks": {"type": "array", "items": {"type": "object"}},
                "ends_in_minutes": {"type": "integer"},
                "budget_pct": {"type": "number", "description": "0-50, default 20"},
                "reason": {"type": "string", "description": "why (op=budget)"},
            },
            "required": ["op"],
            "additionalProperties": False,
        },
        handler=_handle_unattended,
    ),
    ToolSpec(
        name="project_settings",
        description=(
            "get/set autonomy (auto|ask) and quota reserve (% of each window kept back; give "
            "five_hour and weekly together; later orders only). Change only when the user "
            "explicitly asks."
        ),
        http_method="PUT",
        path_template=f"{API_PREFIX}/project/autonomy",
        input_schema={
            "type": "object",
            "properties": {
                "op": {"enum": ["get", "set"]},
                "autonomy": {"enum": ["auto", "ask"]},
                "five_hour": {"type": "number", "minimum": 0, "maximum": 50},
                "weekly": {"type": "number", "minimum": 0, "maximum": 50},
            },
            "required": ["op"],
            "additionalProperties": False,
        },
        handler=_handle_project_settings,
    ),
    ToolSpec(
        name="knowledge_write",
        description="Write a shared knowledge entry for a mission.",
        http_method="POST",
        path_template=f"{API_PREFIX}/missions/{{mission_id}}/knowledge",
        input_schema={
            "type": "object",
            "properties": {
                "mission_id": {"type": "string"},
                "title": {"type": "string"},
                "body": {"type": "string"},
                "source_task": {"type": "string"},
                "source_decision": {
                    "type": "object",
                    "properties": {
                        "id": {"type": "string"},
                        "version": {"type": "integer", "minimum": 1},
                    },
                    "required": ["id", "version"],
                },
            },
            "required": ["mission_id", "title", "body"],
            "additionalProperties": False,
        },
        handler=_handle_knowledge_write,
    ),
    ToolSpec(
        name="mission_doc",
        description=(
            "Mission documents (plans, notes, long briefs): list/read/write. Write: commander "
            "only; requirements.md opens a user review. Cite in inputs.files as "
            ".orchestra/missions/<M>/docs/<name>."
        ),
        http_method="GET",
        path_template=f"{API_PREFIX}/missions/{{mission_id}}/docs",
        input_schema={
            "type": "object",
            "properties": {
                "mission_id": {"type": "string"},
                "op": {"type": "string", "enum": ["list", "read", "write"], "default": "list"},
                "name": {"type": "string", "description": "e.g. plan.md or notes/api.md"},
                "text": {"type": "string", "description": "write: the full text"},
            },
            "required": ["mission_id"],
            "additionalProperties": False,
        },
        handler=_handle_mission_doc,
    ),
    ToolSpec(
        name="task_deliver",
        description=(
            "Hand in your routing.self_run order once edited in its workspace; the kernel "
            "commits and checks it."
        ),
        http_method="POST",
        path_template=f"{API_PREFIX}/tasks/{{task_id}}:deliver",
        input_schema={
            "type": "object",
            "properties": {
                "task_id": {"type": "string"},
                "summary": {"type": "string"},
                "files_changed": {"type": "array", "items": {"type": "string"}},
                "notes": {"type": "string", "description": "what you did and why"},
            },
            "required": ["task_id", "summary"],
            "additionalProperties": False,
        },
        handler=_handle_task_deliver,
    ),
    ToolSpec(
        name="quota_get",
        description=("Get quota window usage, pause status, and deferring state for all vendors. "),
        http_method="GET",
        path_template=f"{API_PREFIX}/quota",
        input_schema={
            "type": "object",
            "properties": {
                "format": {
                    "type": "string",
                    "enum": ["text", "json"],
                    "default": "text",
                    "description": "Output format: compact text (default) or full JSON.",
                },
                "refresh": {"type": "boolean", "description": "read the windows now"},
            },
            "additionalProperties": False,
        },
        handler=_handle_quota_get,
    ),
    ToolSpec(
        name="mission_propose",
        description=(
            "Propose a new mission (one goal, one mission), also on \"新建任务\". In 'auto' "
            "autonomy with no budget warnings it is created active and you get the seat, unless "
            "you already command a mission (then it has no commander: see note); otherwise the "
            "user must approve: ask in chat, then approval_record."
        ),
        http_method="POST",
        path_template=f"{API_PREFIX}/mission-proposals",
        input_schema={
            "type": "object",
            "properties": {
                "title": {"type": "string"},
                "profile": {
                    "type": "array",
                    "items": {"type": "string", "enum": ["research", "engineering"]},
                },
                "mode": {"type": "string", "enum": ["explore", "collab", "night"]},
                "goal": {"type": "string"},
                "success_criteria": {
                    "type": "array",
                    "items": {"type": "string"},
                    "minItems": 1,
                },
                "primary_metric": {
                    "type": "object",
                    "properties": {
                        "name": {"type": "string"},
                        "direction": {"type": "string", "enum": ["max", "min"]},
                    },
                    "required": ["name", "direction"],
                },
                "metrics": {"type": "array", "items": {"type": "string"}},
                "budget": {
                    "type": "object",
                    "properties": {
                        "claude_weekly_pct": {"type": "number", "minimum": 0, "maximum": 100},
                        "codex_weekly_pct": {"type": "number", "minimum": 0, "maximum": 100},
                        "agy_weekly_pct": {"type": "number", "minimum": 0, "maximum": 100},
                    },
                    "required": ["claude_weekly_pct", "codex_weekly_pct", "agy_weekly_pct"],
                },
                "overrides": {"type": "object"},
            },
            "required": ["title", "mode", "goal", "success_criteria", "budget"],
            "additionalProperties": False,
        },
        handler=_handle_mission_propose,
    ),
    ToolSpec(
        name="repo_init_request",
        description=(
            "Ask the user to approve a git init (if needed) and the first commit, so task "
            "worktrees can be created; only the user can approve."
        ),
        http_method="POST",
        path_template=f"{API_PREFIX}/missions/{{mission_id}}/repo-init",
        input_schema={
            "type": "object",
            "properties": {
                "mission_id": {"type": "string", "description": "Mission ID (e.g. 'M-0001')."},
                "commit_message": {
                    "type": "string",
                    "description": "Optional commit message for the initial commit.",
                },
            },
            "required": ["mission_id"],
            "additionalProperties": False,
        },
        handler=_handle_repo_init_request,
    ),
    ToolSpec(
        name="propose",
        description=(
            "Submit an advisor proposal for a mission. Changes no tasks; reaches the commander "
            "as a pending event."
        ),
        http_method="POST",
        path_template=f"{API_PREFIX}/missions/{{mission_id}}/proposals",
        input_schema={
            "type": "object",
            "properties": {
                "mission_id": {"type": "string"},
                "text": {"type": "string"},
                "task": {"type": "string"},
                "decision": {
                    "type": "object",
                    "properties": {
                        "id": {"type": "string"},
                        "version": {"type": "integer", "minimum": 1},
                    },
                    "required": ["id", "version"],
                },
            },
            "required": ["mission_id", "text"],
            "additionalProperties": False,
        },
        handler=_handle_propose,
    ),
)

TOOLS_BY_NAME: dict[str, ToolSpec] = {spec.name: spec for spec in TOOL_SPECS}

PERMISSION_TOOL_NAME = "permission_prompt"
PERMISSION_TOOL = ToolSpec(
    name=PERMISSION_TOOL_NAME,
    description="Internal: Claude Code asks it whether a tool call may run. Never call it.",
    http_method="POST",
    path_template=f"{API_PREFIX}/permissions/ask",
    input_schema={
        "type": "object",
        "properties": {
            "tool_name": {"type": "string"},
            "input": {"type": "object"},
            "tool_use_id": {"type": "string"},
        },
        "required": ["tool_name"],
        "additionalProperties": False,
    },
    handler=_handle_permission_prompt,
)
"""The tool Claude Code's ``--permission-prompt-tool`` names (T-079). It is offered to a hosted
chat brain only (``--entry chat``) and is not one of :data:`TOOL_SPECS`: the model never needs it,
so it stays out of the definitions every turn carries."""


def format_pending_block(pending: PendingSummary) -> str | None:
    """Format a ``PendingSummary`` as a second MCP text block, or ``None`` if nothing is new."""
    if pending.count <= 0 and not pending.lines:
        return None
    header = (
        f"[orchestra pending] count={pending.count} urgent={str(pending.urgent).lower()} "
        f"latest_seq={pending.latest_seq}"
    )
    text = header + "\n" + "\n".join(pending.lines) if pending.lines else header
    if pending.morning_report:
        text += "\n" + clip_report(pending.morning_report)
    return text
