"""What ``orchestra wait`` prints when it returns (T-061): a short Chinese summary.

Pure text assembly from a :class:`PendingSummary` and, on a timeout, a :class:`WaitEstimate`. The
summary never exceeds ``MAX_CHARS``; it says what happened, which work orders and missions are
concerned, what to do next, and the ``--after`` value for the next wait.
"""

from orchestra.schemas.api import PendingSummary, WaitEstimate

MAX_CHARS = 1500
"""The most characters a summary may have."""
_LINE = 160
_RELAY_LINE = 400
_REPORT_CHARS = 700
"""The most of a morning report shown; the rest is in the chat."""
_ADVICE: tuple[tuple[str, str], ...] = (
    (
        "approval.requested",
        "有审批等用户决定: 说明要他批准什么, 问明确的是或否; 他答复后用 approval_record 记录原话 "
        "(他说已批过, 先看审批状态)",
    ),
    ("relay.forwarded", "用户有话转给你: 按原话处理"),
    ("task.blocked", "有工单被阻塞在问题上: 能答就用 task_answer, 不能就问用户"),
    (
        "task.failed",
        "有工单失败: 用 task_get 看原因, 用 task_retry 重试(默认不升档, 模型太弱才加 escalate), "
        "不要新开工单",
    ),
    ("task.interrupted", "有工单被打断: 用 task_get 看原因再决定重试"),
    ("integration.conflict", "合并冲突: 按冲突工单处理"),
    ("vendor.paused", "某家额度用完已暂停: 告诉用户恢复时间"),
    ("task.deferred", "有工单被暂缓、没有在跑: 告诉用户原因"),
    ("unattended.deferred", "无人值守运行把一件事搁置到早上"),
    ("unattended.ended", "无人值守运行已结束: 把下面的早报汇报给用户"),
    ("mission.work_finished", "任务的工单全部结束: 向用户汇报结果, 再决定是否结束任务"),
    ("task.verified", "有工单通过验证: 可用 integration_request 合入, 并更新计分板"),
)


def _clip(line: str, limit: int) -> str:
    return line if len(line) <= limit else line[: limit - 1] + "…"


def clip_report(report: str) -> str:
    """A morning report cut the way ``wait`` and the MCP pending block show it (T-082)."""
    return _clip(report.strip(), _REPORT_CHARS)


def _advice(kinds: tuple[str, ...]) -> list[str]:
    return [text for kind, text in _ADVICE if kind in kinds][:3]


def wait_summary(pending: PendingSummary) -> str:
    """The summary of a wait that returned on events (at most ``MAX_CHARS`` characters)."""
    tag = ", 含紧急事项" if pending.urgent else ""
    head = f"Orchestra 有新进展 ({pending.count} 件{tag}):"
    foot: list[str] = []
    involved: list[str] = []
    if pending.tasks:
        involved.append("工单 " + ", ".join(pending.tasks[:12]))
    if pending.missions:
        involved.append("任务 " + ", ".join(pending.missions[:6]))
    if involved:
        foot.append("涉及: " + "; ".join(involved))
    advice = _advice(pending.kinds)
    if advice:
        foot.append("建议: " + "; ".join(advice))
    foot.append(f"下一次等待: orchestra wait --after {pending.latest_seq} --timeout auto")
    if pending.morning_report:
        foot.insert(0, clip_report(pending.morning_report))
    budget = MAX_CHARS - len(head) - sum(len(f) + 1 for f in foot) - 40
    body: list[str] = []
    for index, line in enumerate(pending.lines):
        limit = _RELAY_LINE if " relay for " in line else _LINE
        text = "  " + _clip(line, limit)
        if len(text) + 1 > budget:
            body.append(f"  ... 另有 {len(pending.lines) - index} 条, 用 mission_status 查看")
            break
        body.append(text)
        budget -= len(text) + 1
    return "\n".join([head, *body, *foot])


def timeout_summary(estimate: WaitEstimate, after: int) -> str:
    """The line printed when a wait ended with nothing new."""
    return (
        f"暂无新进展: {estimate.text}.\n下一次等待: orchestra wait --after {after} --timeout auto"
    )
