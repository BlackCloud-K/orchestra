"""Commander CLI subcommands for M3 endpoints (MCP-02, architecture.md 6.1, 6.3)."""

from pathlib import Path
from typing import Annotated

import typer
from pydantic import BaseModel, ValidationError

from orchestra.cli.common import echo_json, echo_receipt, run_with_client
from orchestra.client import KernelClient
from orchestra.schemas.api import (
    ApprovalBody,
    ApprovalDeferred,
    ApprovalDetail,
    ApprovalResolveBody,
    BranchBody,
    DecisionDraft,
    HandoverBody,
    KnowledgeBody,
    PlanBody,
    ProposalBody,
    RelayBody,
    StatusView,
    SupersedeBody,
)
from orchestra.schemas.common import Vendor
from orchestra.schemas.payloads import (
    MAX_PLAN_MINUTES,
    ApprovalKind,
    ConsentChannel,
    SessionIdentity,
    UserConsent,
)
from orchestra.schemas.spec import DecisionRef

seat_app = typer.Typer(no_args_is_help=True, help="Command seat commands.")
decision_app = typer.Typer(no_args_is_help=True, help="Decision record commands.")
approval_app = typer.Typer(no_args_is_help=True, help="Approval commands.")
branch_app = typer.Typer(no_args_is_help=True, help="Mission branch commands.")
knowledge_app = typer.Typer(no_args_is_help=True, help="Shared knowledge commands.")
plan_app = typer.Typer(no_args_is_help=True, help="Branch plan commands.")


@seat_app.command("claim")
def seat_claim(
    mission_id: Annotated[str, typer.Argument(help="Mission id, e.g. M-0001.")],
    config_dir: Annotated[
        Path | None,
        typer.Option("--config-dir", help="Kernel configuration directory."),
    ] = None,
    as_json: Annotated[bool, typer.Option("--json", help="Output raw JSON.")] = False,
) -> None:
    """Claim the command seat for a mission."""
    grant = run_with_client(config_dir, as_json=as_json, fn=lambda c: c.claim_seat(mission_id))
    if grant.receipt is None:
        if as_json:
            echo_json(grant)
        else:
            typer.echo(f"任务 {mission_id} 的席位已由本会话持有, 无需再次领取.")
        return
    echo_receipt(grant.receipt, label=f"领取任务 {mission_id} 席位 ", as_json=as_json)


@seat_app.command("release")
def seat_release(
    mission_id: Annotated[str, typer.Argument(help="Mission id, e.g. M-0001.")],
    reason: Annotated[str, typer.Option("--reason", help="Optional release reason.")] = "",
    config_dir: Annotated[
        Path | None,
        typer.Option("--config-dir", help="Kernel configuration directory."),
    ] = None,
    as_json: Annotated[bool, typer.Option("--json", help="Output raw JSON.")] = False,
) -> None:
    """Release the command seat for a mission."""
    receipt = run_with_client(
        config_dir, as_json=as_json, fn=lambda c: c.release_seat(mission_id, reason=reason)
    )
    echo_receipt(receipt, label=f"释放任务 {mission_id} 席位 ", as_json=as_json)


@decision_app.command("record")
def decision_record(
    mission_id: Annotated[str, typer.Argument(help="Mission id, e.g. M-0001.")],
    draft_file: Annotated[Path, typer.Argument(help="Path to DecisionDraft JSON file.")],
    config_dir: Annotated[
        Path | None,
        typer.Option("--config-dir", help="Kernel configuration directory."),
    ] = None,
    as_json: Annotated[bool, typer.Option("--json", help="Output raw JSON.")] = False,
) -> None:
    """Record a new decision from a ``DecisionDraft`` JSON file."""
    draft = _load_json_model(draft_file, DecisionDraft, label="决策草稿")
    created = run_with_client(
        config_dir, as_json=as_json, fn=lambda c: c.record_decision(mission_id, draft)
    )
    if as_json:
        echo_json(created)
        return
    typer.echo(
        f"已记录决策 {created.decision} (seq={created.receipt.seq}, id={created.receipt.id})"
    )


@decision_app.command("supersede")
def decision_supersede(
    decision_id: Annotated[str, typer.Argument(help="Decision id, e.g. D-0001.")],
    body_file: Annotated[Path, typer.Argument(help="Path to SupersedeBody JSON file.")],
    config_dir: Annotated[
        Path | None,
        typer.Option("--config-dir", help="Kernel configuration directory."),
    ] = None,
    as_json: Annotated[bool, typer.Option("--json", help="Output raw JSON.")] = False,
) -> None:
    """Supersede an existing decision from a ``SupersedeBody`` JSON file."""
    body = _load_json_model(body_file, SupersedeBody, label="取代决策请求")
    created = run_with_client(
        config_dir, as_json=as_json, fn=lambda c: c.supersede_decision(decision_id, body)
    )
    if as_json:
        echo_json(created)
        return
    typer.echo(
        f"已取代决策为 {created.decision} (seq={created.receipt.seq}, id={created.receipt.id})"
    )


@approval_app.command("request")
def approval_request(
    mission_id: Annotated[str, typer.Argument(help="Mission id, e.g. M-0001.")],
    *,
    kind: Annotated[ApprovalKind, typer.Option("--kind", help="Approval kind.")],
    question: Annotated[str, typer.Option("--question", help="Approval question for the user.")],
    task: Annotated[str | None, typer.Option("--task", help="Optional related task id.")] = None,
    config_dir: Annotated[
        Path | None,
        typer.Option("--config-dir", help="Kernel configuration directory."),
    ] = None,
    as_json: Annotated[bool, typer.Option("--json", help="Output raw JSON.")] = False,
) -> None:
    """Create a pending approval request."""
    body = ApprovalBody(kind=kind, question=question, task=task)
    created = run_with_client(
        config_dir, as_json=as_json, fn=lambda c: c.request_approval(mission_id, body)
    )
    if as_json:
        echo_json(created)
        return
    if isinstance(created, ApprovalDeferred):
        typer.echo(f"无人值守运行中, 这个请求已搁置到早上 (seq={created.receipt.seq})")
        return
    typer.echo(
        f"已发起审批 {created.approval} (seq={created.receipt.seq}, id={created.receipt.id})"
    )


@approval_app.command("resolve")
def approval_resolve(
    approval_id: Annotated[str, typer.Argument(help="Approval id, e.g. A-0001.")],
    *,
    approved: Annotated[
        bool,
        typer.Option("--approved/--rejected", help="Approve or reject the request."),
    ],
    question: Annotated[str | None, typer.Option("--question", help="Verbatim question.")] = None,
    answer: Annotated[str | None, typer.Option("--answer", help="Verbatim user answer.")] = None,
    select: Annotated[
        list[int] | None,
        typer.Option(
            "--select",
            min=0,
            help="Night plan: the position (from 0) of a draft to keep; repeat per draft. "
            "Leave out to approve every draft.",
        ),
    ] = None,
    ends_in_minutes: Annotated[
        int | None,
        typer.Option(
            "--ends-in-minutes",
            min=1,
            max=MAX_PLAN_MINUTES,
            help="Night plan: the run lasts this many minutes from the approval.",
        ),
    ] = None,
    budget_pct: Annotated[
        float | None,
        typer.Option(
            "--budget-pct", min=0, max=50, help="Night plan: the budget, 0-50% of weekly quota."
        ),
    ] = None,
    config_dir: Annotated[
        Path | None,
        typer.Option("--config-dir", help="Kernel configuration directory."),
    ] = None,
    as_json: Annotated[bool, typer.Option("--json", help="Output raw JSON.")] = False,
) -> None:
    """Resolve a pending approval request (you, not a model: this is the user's entry)."""
    consent = UserConsent(
        channel=ConsentChannel.CONSOLE,
        question=question,
        answer=answer,
    )
    body = ApprovalResolveBody(
        approved=approved,
        consent=consent,
        selected=tuple(select) if select else None,
        ends_in_minutes=ends_in_minutes,
        budget_pct=budget_pct,
    )
    receipt = run_with_client(
        config_dir, as_json=as_json, fn=lambda c: c.resolve_approval(approval_id, body)
    )
    echo_receipt(receipt, label=f"处理审批 {approval_id} ", as_json=as_json)


@approval_app.command("show")
def approval_show(
    approval_id: Annotated[str, typer.Argument(help="Approval id, e.g. A-0001.")],
    config_dir: Annotated[
        Path | None,
        typer.Option("--config-dir", help="Kernel configuration directory."),
    ] = None,
    project: Annotated[
        Path | None,
        typer.Option("--project", help="Project root directory."),
    ] = None,
    as_json: Annotated[bool, typer.Option("--json", help="Output raw JSON.")] = False,
) -> None:
    """Show an approval: the question, the requirements text, the plan's drafts, the evidence."""

    def fetch(client: KernelClient) -> tuple[ApprovalDetail, StatusView]:
        return client.get_approval(approval_id), client.status()

    detail, status = run_with_client(config_dir, project=project, as_json=as_json, fn=fetch)
    if as_json:
        echo_json(detail)
        return
    typer.echo(format_approval_detail(detail, status))


def format_approval_detail(detail: ApprovalDetail, status: StatusView) -> str:
    """The text of ``approval show`` (T-082): all that the console's card shows."""
    summary = detail.summary
    scope = f" ({summary.mission}{' ' + summary.task if summary.task else ''})"
    lines = [f"{summary.id}{scope if summary.mission else ''} [{summary.kind}] {detail.status}"]
    lines.append(f"问题: {summary.question}")
    if summary.deferred:
        lines.append(f"大脑被告知先去做别的 ({summary.deferred}); 卡片留着等你回答")
    if summary.tool_permission is not None:
        card = summary.tool_permission
        lines.append(f"工具: {card.tool}: {' '.join(card.summary.split())}")
    for warning in summary.budget_warnings:
        lines.append(f"预算提示: {warning}")
    run = status.unattended
    if run is not None and run.approval == summary.id:
        lines.append(f"夜间计划: 预算 {run.budget_pct:g}%, 到 {run.ends_at.isoformat()}")
        for draft in run.drafts:
            task = f" -> {draft.task}" if draft.task else ""
            lines.append(f"  [{draft.index}] {draft.title} ({draft.state}){task}")
    if detail.consent is not None:
        said = detail.consent.answer or "(没有原话)"
        lines.append(f"批准依据: 通道 {detail.consent.channel.value}, 用户原话: {said}")
    if detail.evidence is not None:
        ev = detail.evidence
        lines.append(f"证据: 事件 #{ev.seq} {ev.at.isoformat()} ({ev.harness.value}): {ev.text}")
    if detail.requirements_text is not None:
        lines.append(f"需求全文 (sha256 {detail.requirements_sha256}):")
        lines.append(detail.requirements_text.rstrip())
    elif detail.requirements_sha256 is not None:
        lines.append(f"需求文件已变化, 读不到审批时的全文 (sha256 {detail.requirements_sha256})")
    return "\n".join(lines)


@branch_app.command("create")
def branch_create(
    mission_id: Annotated[str, typer.Argument(help="Mission id, e.g. M-0001.")],
    branch_id: Annotated[str, typer.Option("--id", help="Branch id, e.g. B-02.")],
    title: Annotated[str, typer.Option("--title", help="Branch title.")],
    config_dir: Annotated[
        Path | None,
        typer.Option("--config-dir", help="Kernel configuration directory."),
    ] = None,
    as_json: Annotated[bool, typer.Option("--json", help="Output raw JSON.")] = False,
) -> None:
    """Create a branch under a mission."""
    body = BranchBody(id=branch_id, title=title)
    receipt = run_with_client(
        config_dir, as_json=as_json, fn=lambda c: c.create_branch(mission_id, body)
    )
    echo_receipt(receipt, label=f"创建分支 {branch_id} ", as_json=as_json)


@branch_app.command("complete")
def branch_complete(
    mission_id: Annotated[str, typer.Argument(help="Mission id, e.g. M-0001.")],
    branch_id: Annotated[str, typer.Argument(help="Branch id, e.g. B-01.")],
    config_dir: Annotated[
        Path | None,
        typer.Option("--config-dir", help="Kernel configuration directory."),
    ] = None,
    as_json: Annotated[bool, typer.Option("--json", help="Output raw JSON.")] = False,
) -> None:
    """Mark a branch completed."""
    receipt = run_with_client(
        config_dir, as_json=as_json, fn=lambda c: c.complete_branch(mission_id, branch_id)
    )
    echo_receipt(receipt, label=f"完成分支 {branch_id} ", as_json=as_json)


@branch_app.command("reopen")
def branch_reopen(
    mission_id: Annotated[str, typer.Argument(help="Mission id, e.g. M-0001.")],
    branch_id: Annotated[str, typer.Argument(help="Branch id, e.g. B-01.")],
    config_dir: Annotated[
        Path | None,
        typer.Option("--config-dir", help="Kernel configuration directory."),
    ] = None,
    as_json: Annotated[bool, typer.Option("--json", help="Output raw JSON.")] = False,
) -> None:
    """Reopen a completed branch."""
    receipt = run_with_client(
        config_dir, as_json=as_json, fn=lambda c: c.reopen_branch(mission_id, branch_id)
    )
    echo_receipt(receipt, label=f"重新打开分支 {branch_id} ", as_json=as_json)


@branch_app.command("handover")
def branch_handover(
    mission_id: Annotated[str, typer.Argument(help="Mission id, e.g. M-0001.")],
    branch_id: Annotated[str, typer.Argument(help="Branch id, e.g. B-01.")],
    *,
    user_quote: Annotated[str, typer.Option("--user-quote", help="Verbatim user instruction.")],
    to_entry: Annotated[str | None, typer.Option("--to-entry", help="Target entry.")] = None,
    to_harness: Annotated[
        Vendor | None, typer.Option("--to-harness", help="Target harness.")
    ] = None,
    to_session: Annotated[
        str | None, typer.Option("--to-session", help="Target session id.")
    ] = None,
    config_dir: Annotated[
        Path | None,
        typer.Option("--config-dir", help="Kernel configuration directory."),
    ] = None,
    as_json: Annotated[bool, typer.Option("--json", help="Output raw JSON.")] = False,
) -> None:
    """Hand over a branch to another session, or back to the commander if ``--to-*`` omitted."""
    to: SessionIdentity | None = None
    if to_entry is not None or to_harness is not None or to_session is not None:
        if to_entry is None or to_harness is None or to_session is None:
            typer.echo(
                "错误: 指定移交目标时必须同时提供 --to-entry, --to-harness 和 --to-session.\n"
                "建议: 交回总指挥时请省略所有 --to-* 参数.",
                err=True,
            )
            raise typer.Exit(code=1)
        to = SessionIdentity(entry=to_entry, harness=to_harness, session_key=to_session)
    body = HandoverBody(to=to, user_quote=user_quote)
    receipt = run_with_client(
        config_dir,
        as_json=as_json,
        fn=lambda c: c.handover_branch(mission_id, branch_id, body),
    )
    echo_receipt(receipt, label=f"移交分支 {branch_id} ", as_json=as_json)


def relay_command(
    mission_id: Annotated[str, typer.Argument(help="Mission id, e.g. M-0001.")],
    *,
    branch: Annotated[str, typer.Option("--branch", "-b", help="Target branch id.")],
    text: Annotated[str, typer.Option("--text", help="Verbatim text to relay.")],
    source_entry: Annotated[str, typer.Option("--source-entry", help="Source entry name.")] = "cli",
    config_dir: Annotated[
        Path | None,
        typer.Option("--config-dir", help="Kernel configuration directory."),
    ] = None,
    as_json: Annotated[bool, typer.Option("--json", help="Output raw JSON.")] = False,
) -> None:
    """Relay user words verbatim to a branch holder."""
    body = RelayBody(branch=branch, text=text, source_entry=source_entry)
    receipt = run_with_client(
        config_dir, as_json=as_json, fn=lambda c: c.relay_to_holder(mission_id, body)
    )
    echo_receipt(receipt, label=f"转交消息到分支 {branch} ", as_json=as_json)


@knowledge_app.command("write")
def knowledge_write(
    mission_id: Annotated[str, typer.Argument(help="Mission id, e.g. M-0001.")],
    *,
    title: Annotated[str, typer.Option("--title", help="Knowledge entry title.")],
    body_text: Annotated[str, typer.Option("--body", help="Knowledge markdown body.")],
    source_task: Annotated[
        str | None, typer.Option("--source-task", help="Optional source task id.")
    ] = None,
    config_dir: Annotated[
        Path | None,
        typer.Option("--config-dir", help="Kernel configuration directory."),
    ] = None,
    as_json: Annotated[bool, typer.Option("--json", help="Output raw JSON.")] = False,
) -> None:
    """Write a shared knowledge entry for a mission."""
    body = KnowledgeBody(title=title, body=body_text, source_task=source_task)
    receipt = run_with_client(
        config_dir, as_json=as_json, fn=lambda c: c.write_knowledge(mission_id, body)
    )
    echo_receipt(receipt, label=f"写入知识 {title} ", as_json=as_json)


@plan_app.command("update")
def plan_update(
    mission_id: Annotated[str, typer.Argument(help="Mission id, e.g. M-0001.")],
    branch: Annotated[str, typer.Option("--branch", "-b", help="Branch id.")],
    text: Annotated[str, typer.Option("--text", help="New plan markdown text.")],
    config_dir: Annotated[
        Path | None,
        typer.Option("--config-dir", help="Kernel configuration directory."),
    ] = None,
    as_json: Annotated[bool, typer.Option("--json", help="Output raw JSON.")] = False,
) -> None:
    """Replace the plan markdown text of one branch."""
    body = PlanBody(branch=branch, text=text)
    receipt = run_with_client(
        config_dir, as_json=as_json, fn=lambda c: c.update_plan(mission_id, body)
    )
    echo_receipt(receipt, label=f"更新分支 {branch} 计划 ", as_json=as_json)


def propose_command(
    mission_id: Annotated[str, typer.Argument(help="Mission id, e.g. M-0001.")],
    *,
    text: Annotated[str, typer.Option("--text", help="Proposal text.")],
    task: Annotated[str | None, typer.Option("--task", help="Optional related task id.")] = None,
    decision_id: Annotated[
        str | None, typer.Option("--decision-id", help="Optional related decision id.")
    ] = None,
    decision_version: Annotated[
        int | None,
        typer.Option("--decision-version", min=1, help="Decision version (with --decision-id)."),
    ] = None,
    config_dir: Annotated[
        Path | None,
        typer.Option("--config-dir", help="Kernel configuration directory."),
    ] = None,
    as_json: Annotated[bool, typer.Option("--json", help="Output raw JSON.")] = False,
) -> None:
    """Submit an advisor proposal for a mission without modifying any task (AUT-07)."""
    decision: DecisionRef | None = None
    if decision_id is not None or decision_version is not None:
        if decision_id is None or decision_version is None:
            typer.echo(
                "错误: --decision-id 和 --decision-version 必须同时提供.\n"
                "建议: 请同时传入两个参数, 或都省略.",
                err=True,
            )
            raise typer.Exit(code=1)
        decision = DecisionRef(id=decision_id, version=decision_version)
    body = ProposalBody(text=text, task=task, decision=decision)
    receipt = run_with_client(config_dir, as_json=as_json, fn=lambda c: c.propose(mission_id, body))
    echo_receipt(receipt, label=f"提交建议到 {mission_id} ", as_json=as_json)


def _load_json_model[ModelT: BaseModel](
    path: Path, model_cls: type[ModelT], *, label: str
) -> ModelT:
    if not path.is_file():
        typer.echo(
            f"错误: 未找到{label}文件 {path}.\n建议: 请确认文件路径后重试.",
            err=True,
        )
        raise typer.Exit(code=1)
    try:
        raw = path.read_text(encoding="utf-8")
        return model_cls.model_validate_json(raw)
    except (OSError, ValidationError, ValueError) as exc:
        typer.echo(
            f"错误: {label}文件格式无效 ({path}): {exc}\n建议: 请检查 JSON 字段后重试.",
            err=True,
        )
        raise typer.Exit(code=1) from None
