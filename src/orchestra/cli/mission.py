"""``orchestra mission`` CLI subcommands (architecture.md 6.3, PRJ-02)."""

from enum import StrEnum
from pathlib import Path
from typing import Annotated, Literal

import typer
import yaml
from pydantic import ValidationError

from orchestra.cli.common import echo_json, echo_receipt, run_with_client
from orchestra.client import KernelApiError, KernelClient, KernelNotRunningError
from orchestra.schemas.api import ApprovalResolveBody, BranchBody
from orchestra.schemas.mission import MissionSpec
from orchestra.schemas.payloads import ConsentChannel, UserConsent


class ExpectStatus(StrEnum):
    """A mission status a lifecycle command may insist on (T-044: optimistic concurrency)."""

    DRAFT = "draft"
    ACTIVE = "active"
    PAUSED = "paused"
    COMPLETED = "completed"


_EXPECTED: dict[ExpectStatus, Literal["draft", "active", "paused", "completed"]] = {
    ExpectStatus.DRAFT: "draft",
    ExpectStatus.ACTIVE: "active",
    ExpectStatus.PAUSED: "paused",
    ExpectStatus.COMPLETED: "completed",
}


def _expected(
    expect: ExpectStatus | None,
) -> Literal["draft", "active", "paused", "completed"] | None:
    return _EXPECTED[expect] if expect is not None else None


mission_app = typer.Typer(no_args_is_help=True, help="Mission lifecycle commands.")


@mission_app.command("create")
def mission_create(
    mission_file: Annotated[
        Path,
        typer.Argument(help="Path to mission.yaml."),
    ],
    branch: Annotated[
        str,
        typer.Option("--branch", "-b", help="Initial branch id (default: B-01)."),
    ] = "B-01",
    branch_title: Annotated[
        str,
        typer.Option("--branch-title", help="Title for the initial branch."),
    ] = "默认分支",
    config_dir: Annotated[
        Path | None,
        typer.Option("--config-dir", help="Kernel configuration directory."),
    ] = None,
    as_json: Annotated[
        bool,
        typer.Option("--json", help="Output raw JSON."),
    ] = False,
) -> None:
    """Read ``mission.yaml``, create the mission (active) and its initial branch."""
    spec = _load_mission_spec(mission_file)
    try:
        branch_body = BranchBody(id=branch, title=branch_title)
    except ValidationError as exc:
        typer.echo(
            f"错误: 分支参数无效: {exc.errors()[0]['msg']}\n建议: 请使用形如 B-01 的分支编号.",
            err=True,
        )
        raise typer.Exit(code=1) from None

    def _run(client: KernelClient) -> None:
        mission_receipt = client.create_mission(spec, activate=True)
        try:
            branch_receipt = client.create_branch(spec.id, branch_body)
        except KernelApiError as exc:
            if as_json:
                echo_json(
                    {
                        "mission_created": True,
                        "mission_receipt": mission_receipt.model_dump(mode="json"),
                        "branch_created": False,
                        "error": exc.error.model_dump(mode="json"),
                    }
                )
            else:
                typer.echo(
                    f"任务 {spec.id} 已创建 (seq={mission_receipt.seq}), "
                    f"但创建分支 {branch_body.id} 失败 ({exc.error.code}): {exc.error.reason}\n"
                    f"建议: {exc.error.hint}",
                    err=True,
                )
            raise typer.Exit(code=1) from None
        except KernelNotRunningError as exc:
            if as_json:
                echo_json(
                    {
                        "mission_created": True,
                        "mission_receipt": mission_receipt.model_dump(mode="json"),
                        "branch_created": False,
                        "error": {
                            "code": "kernel_not_running",
                            "reason": exc.reason,
                            "hint": exc.hint,
                        },
                    }
                )
            else:
                typer.echo(
                    f"任务 {spec.id} 已创建 (seq={mission_receipt.seq}), "
                    f"但创建分支 {branch_body.id} 时连接内核失败: {exc.reason}\n"
                    f"建议: {exc.hint}",
                    err=True,
                )
            raise typer.Exit(code=1) from None

        if as_json:
            echo_json(
                {
                    "mission": mission_receipt.model_dump(mode="json"),
                    "branch": branch_receipt.model_dump(mode="json"),
                }
            )
            return
        typer.echo(
            f"已创建任务 {spec.id} (seq={mission_receipt.seq}) 并建立分支 {branch_body.id} "
            f"(seq={branch_receipt.seq})"
        )

    run_with_client(config_dir, as_json=as_json, fn=_run)


@mission_app.command("activate")
def mission_activate(
    mission_id: Annotated[str, typer.Argument(help="Mission id, e.g. M-0001.")],
    expect: Annotated[
        ExpectStatus | None,
        typer.Option("--expect", help="Only act if the mission is in this status now."),
    ] = None,
    config_dir: Annotated[
        Path | None,
        typer.Option("--config-dir", help="Kernel configuration directory."),
    ] = None,
    as_json: Annotated[bool, typer.Option("--json", help="Output raw JSON.")] = False,
) -> None:
    """Reactivate an old paused or draft mission (missions are created active)."""
    receipt = run_with_client(
        config_dir, as_json=as_json, fn=lambda c: c.activate_mission(mission_id, _expected(expect))
    )
    echo_receipt(receipt, label=f"激活任务 {mission_id} ", as_json=as_json)


@mission_app.command("complete")
def mission_complete(
    mission_id: Annotated[str, typer.Argument(help="Mission id, e.g. M-0001.")],
    expect: Annotated[
        ExpectStatus | None,
        typer.Option("--expect", help="Only act if the mission is in this status now."),
    ] = None,
    config_dir: Annotated[
        Path | None,
        typer.Option("--config-dir", help="Kernel configuration directory."),
    ] = None,
    as_json: Annotated[bool, typer.Option("--json", help="Output raw JSON.")] = False,
    preview: Annotated[
        bool, typer.Option("--preview", help="Only show what completing would affect.")
    ] = False,
) -> None:
    """Complete a mission. Orders that have not started are withdrawn; --preview lists them."""
    if preview:
        shown = run_with_client(
            config_dir, as_json=as_json, fn=lambda c: c.completion_preview(mission_id)
        )
        if as_json:
            echo_json(shown)
            return
        for title, items in (
            ("阻止完成(进行中)", [f"{t.id} {t.title} ({t.status})" for t in shown.blocking]),
            ("将撤回的工单", [f"{t.id} {t.title} ({t.status})" for t in shown.withdrawn]),
            ("将关闭的审批", [f"{a.id} {a.question}" for a in shown.closed_approvals]),
        ):
            typer.echo(f"{title}: {len(items)}")
            for line in items:
                typer.echo(f"  {line}")
        return
    receipt = run_with_client(
        config_dir, as_json=as_json, fn=lambda c: c.complete_mission(mission_id, _expected(expect))
    )
    echo_receipt(receipt, label=f"完成任务 {mission_id} ", as_json=as_json)
    if not as_json and (receipt.withdrawn_tasks or receipt.closed_approvals):
        typer.echo(f"撤回工单: {', '.join(receipt.withdrawn_tasks) or '-'}")
        typer.echo(f"关闭审批: {', '.join(receipt.closed_approvals) or '-'}")


@mission_app.command("reopen")
def mission_reopen(
    mission_id: Annotated[str, typer.Argument(help="Mission id, e.g. M-0001.")],
    expect: Annotated[
        ExpectStatus | None,
        typer.Option("--expect", help="Only act if the mission is in this status now."),
    ] = None,
    config_dir: Annotated[
        Path | None,
        typer.Option("--config-dir", help="Kernel configuration directory."),
    ] = None,
    as_json: Annotated[bool, typer.Option("--json", help="Output raw JSON.")] = False,
) -> None:
    """Reopen a completed mission; it becomes active."""
    receipt = run_with_client(
        config_dir, as_json=as_json, fn=lambda c: c.reopen_mission(mission_id, _expected(expect))
    )
    echo_receipt(receipt, label=f"重新打开任务 {mission_id} ", as_json=as_json)


@mission_app.command("proposals")
def mission_proposals(
    config_dir: Annotated[
        Path | None,
        typer.Option("--config-dir", help="Kernel configuration directory."),
    ] = None,
    as_json: Annotated[bool, typer.Option("--json", help="Output raw JSON.")] = False,
) -> None:
    """List pending mission proposals."""
    status = run_with_client(config_dir, as_json=as_json, fn=lambda c: c.status())
    proposals = [a for a in status.pending_approvals if a.kind == "mission_proposal"]
    if as_json:
        echo_json([p.model_dump(mode="json") for p in proposals])
        return
    if not proposals:
        typer.echo("没有待审批的任务提议。")
        return
    for p in proposals:
        title = p.proposed_mission.title if p.proposed_mission else p.question
        typer.echo(f"{p.id}: {title}")


@mission_app.command("approve-proposal")
def mission_approve_proposal(
    approval_id: Annotated[str, typer.Argument(help="Approval id, e.g. A-0001.")],
    mode: Annotated[
        str | None,
        typer.Option(
            "--mode",
            help="Only 'activate' (the default): drafts and pausing no longer exist.",
        ),
    ] = None,
    note: Annotated[str | None, typer.Option("--note", help="Optional note.")] = None,
    config_dir: Annotated[
        Path | None,
        typer.Option("--config-dir", help="Kernel configuration directory."),
    ] = None,
    as_json: Annotated[bool, typer.Option("--json", help="Output raw JSON.")] = False,
) -> None:
    """Approve a pending mission proposal."""
    if mode is not None and mode != "activate":
        typer.echo(
            f"错误: --mode '{mode}' 已不存在: 任务不再有草稿, 也不再为新任务暂停旧任务\n"
            "建议: 直接批准(或写 --mode activate); 新任务会与进行中的任务并行.",
            err=True,
        )
        raise typer.Exit(code=1)
    body = ApprovalResolveBody(
        approved=True,
        consent=UserConsent(channel=ConsentChannel.CONSOLE, answer=note),
        resolution_mode=mode,
    )
    receipt = run_with_client(
        config_dir, as_json=as_json, fn=lambda c: c.resolve_approval(approval_id, body)
    )
    echo_receipt(receipt, label=f"批准任务提议 {approval_id} ", as_json=as_json)


@mission_app.command("reject-proposal")
def mission_reject_proposal(
    approval_id: Annotated[str, typer.Argument(help="Approval id, e.g. A-0001.")],
    reason: Annotated[str, typer.Option("--reason", help="Reason for rejecting.")],
    config_dir: Annotated[
        Path | None,
        typer.Option("--config-dir", help="Kernel configuration directory."),
    ] = None,
    as_json: Annotated[bool, typer.Option("--json", help="Output raw JSON.")] = False,
) -> None:
    """Reject a pending mission proposal."""
    body = ApprovalResolveBody(
        approved=False,
        consent=UserConsent(channel=ConsentChannel.CONSOLE, answer=reason),
    )
    receipt = run_with_client(
        config_dir, as_json=as_json, fn=lambda c: c.resolve_approval(approval_id, body)
    )
    echo_receipt(receipt, label=f"拒绝任务提议 {approval_id} ", as_json=as_json)


def _load_mission_spec(path: Path) -> MissionSpec:
    if not path.is_file():
        typer.echo(
            f"错误: 任务文件不存在: {path}\n建议: 请检查路径是否正确.",
            err=True,
        )
        raise typer.Exit(code=1)
    try:
        raw: object = yaml.safe_load(path.read_text(encoding="utf-8-sig"))
    except (OSError, yaml.YAMLError) as exc:
        typer.echo(
            f"错误: 读取或解析 {path} 失败: {exc}\n建议: 请检查 YAML 语法和文件编码 (UTF-8).",
            err=True,
        )
        raise typer.Exit(code=1) from None
    try:
        return MissionSpec.model_validate(raw)
    except ValidationError as exc:
        details = "; ".join(
            f"{'.'.join(str(p) for p in err['loc']) or '<root>'}: {err['msg']}"
            for err in exc.errors()
        )
        typer.echo(
            f"错误: {path} 校验失败: {details}\n建议: 请对照 MissionSpec 补全或修正字段.",
            err=True,
        )
        raise typer.Exit(code=1) from None
