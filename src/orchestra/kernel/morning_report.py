"""The morning report of an unattended run (T-055).

Pure text assembly from the run's record and the state: no model, no clock, no I/O. The kernel
posts it to the project chat when ``unattended.ended`` is committed; the time of each deferral
comes from the record, never from a clock (ADR-08).
"""

from orchestra.kernel.reducers.state import (
    ApprovalStatus,
    BudgetChange,
    Deferral,
    KernelState,
    TaskStatus,
    UnattendedRun,
)
from orchestra.schemas.common import Vendor
from orchestra.schemas.payloads import UnattendedEnded, UnattendedStatus

NOTHING = "无事项"
"""What the report says when the run completed, failed and put off nothing."""

_REASONS = {
    "expired": "到期 (计划的结束时间已到)",
    "requested": "提前结束 (用户或总指挥要求结束)",
    "budget_exhausted": "预算用完 (没有在跑的工单, 剩下的都被预算挡在队列里)",
    "plan_complete": "计划完成 (计划里的工单都已有结局)",
}

_KINDS = {
    "needs_approval": "需要你确认才能派发",
    "unplanned_approval": "计划外的审批请求",
    "budget": "被预算挡住, 没有派发",
    "dropped_draft": "批准的草稿没能提交",
}


def _title(state: KernelState, task: str) -> str:
    record = state.tasks.get(task)
    return f"{task}「{record.spec.title}」" if record is not None else task


def _cautious(state: KernelState, task: str) -> str:
    """The cautious model and the user's words for a work order that pinned one with the user's
    confirmation (T-076), else nothing."""
    record = state.tasks.get(task)
    routing = record.spec.routing if record is not None else None
    if routing is None or routing.pin_model is None or not routing.confirm_cautious:
        return ""
    reason = " ".join((routing.cautious_reason or "").split())
    return f" (谨慎模型：{routing.pin_model}，依据：{reason})"  # noqa: RUF001


def _deferral_line(state: KernelState, item: Deferral) -> str:
    when = item.at.isoformat(timespec="minutes") if item.at is not None else "时间未记录"
    what = _title(state, item.task) if item.task is not None else item.subject
    reason = " ".join(item.reason.split())
    return f"- {when} {what}: {_KINDS[item.kind]} ({item.subject}). {reason}"


def _budget_line(item: BudgetChange) -> str:
    when = item.at.isoformat(timespec="minutes") if item.at is not None else "时间未记录"
    reason = " ".join(item.reason.split()) or "未写理由"
    return f"- {when} 预算 {item.previous_pct:g}% 改为 {item.budget_pct:g}%: {reason}"


def _outcomes(run: UnattendedRun, state: KernelState) -> tuple[list[str], list[str]]:
    """The plan's work orders that were verified, and those that failed (with the reason)."""
    done: list[str] = []
    failed: list[str] = []
    for ticket in run.tickets:
        record = state.tasks.get(ticket)
        if record is None:
            continue
        if record.status is TaskStatus.VERIFIED:
            done.append(f"- {_title(state, ticket)}{_cautious(state, ticket)}")
        elif record.status is TaskStatus.FAILED:
            why = " ".join((record.end_reason or "原因未记录").split())
            failed.append(f"- {_title(state, ticket)}{_cautious(state, ticket)}: {why}")
    return done, failed


def _waiting_calls(state: KernelState) -> list[str]:
    """The questions about a tool the brains were refused while the user was away (T-079) and
    that nobody has answered yet: which brain, what, where, and the approval it waits on."""
    found: list[str] = []
    for approval_id, approval in state.approvals.items():
        card = approval.tool_permission
        if (
            approval.status is not ApprovalStatus.PENDING
            or card is None
            or approval.deferred is None
        ):
            continue
        what = " ".join(card.summary.split())
        who = {Vendor.CLAUDE: "Claude", Vendor.CODEX: "Codex"}.get(card.brain, "Gemini")
        found.append(f"- {who} 想用 {card.tool}: {what} (对话 {card.thread}, 审批 {approval_id})")
    return found


def morning_report(run: UnattendedRun, ended: UnattendedEnded, state: KernelState) -> str:
    """The report for the end of ``run``: why it ended, what was completed, failed and put off,
    what it used of each pool's weekly quota, and how many approvals still wait for the user."""
    done, failed = _outcomes(run, state)
    put_off = [_deferral_line(state, item) for item in run.deferred]
    pending = sum(1 for a in state.approvals.values() if a.status is ApprovalStatus.PENDING)

    changes = [_budget_line(item) for item in run.budget_changes]
    lines = ["无人值守运行早报", f"结束原因: {_REASONS[ended.reason]}"]
    if not ended.started:
        lines.append("这份计划在开跑之前就撤回了, 没有运行.")
    if not (done or failed or put_off):
        lines.append(f"本次运行{NOTHING} (没有完成, 失败或搁置的工单).")
    else:
        lines.append("完成的工单:" if done else "完成的工单: 无")
        lines.extend(done)
        lines.append("失败的工单:" if failed else "失败的工单: 无")
        lines.extend(failed)
        lines.append("搁置事项 (不算失败, 留给你处理):" if put_off else "搁置事项: 无")
        lines.extend(put_off)
    if changes:
        lines.append("运行中的预算修改 (已直接生效):")
        lines.extend(changes)
    if ended.spent:
        pools = sorted(ended.spent.items())
        used = "; ".join(f"{vendor.value} {pct:.1f}%" for vendor, pct in pools)
        lines.append(f"额度消耗 (自运行开始以来, 占各池周额度): {used}")
    else:
        lines.append("额度消耗: 没有记录到消耗")
    waiting = _waiting_calls(state)
    if waiting:
        lines.append("待你确认的操作 (大脑想做, 你不在时被拦下, 它已去做别的):")
        lines.extend(waiting)
    lines.append(f"仍待审批: {pending} 项")
    return "\n".join(lines)


def ended_run_report(state: KernelState) -> str | None:
    """The morning report of the project's run once it has ended, rebuilt from the state
    (T-082), or ``None`` while there is no run or it has not ended. It is the text the chat got
    when ``unattended.ended`` was committed, so a native session can read it again at any time."""
    run = state.unattended
    if run is None or run.status is not UnattendedStatus.ENDED or run.end_reason is None:
        return None
    ended = UnattendedEnded(
        approval=run.approval,
        reason=run.end_reason,
        spent=dict(run.end_spent),
        started=run.end_started,
    )
    return morning_report(run, ended, state)
