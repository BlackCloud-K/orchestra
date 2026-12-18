"""``orchestra task`` CLI subcommands (architecture.md 6.3)."""

import json
from pathlib import Path
from typing import Annotated, Any, cast

import typer
from pydantic import ValidationError

from orchestra.cli.common import echo_json, echo_receipt, run_with_client
from orchestra.schemas.api import BatchResult, TaskDetail, TaskRawResponse
from orchestra.schemas.common import Vendor
from orchestra.schemas.spec import TaskSubmission

task_app = typer.Typer(no_args_is_help=True, help="Task work-order commands.")


@task_app.command("dispatch")
def task_dispatch(
    spec_file: Annotated[Path, typer.Argument(help="Path to task spec.json.")],
    config_dir: Annotated[
        Path | None,
        typer.Option("--config-dir", help="Kernel configuration directory."),
    ] = None,
    as_json: Annotated[bool, typer.Option("--json", help="Output raw JSON.")] = False,
) -> None:
    """Read ``spec.json`` and dispatch a task to the kernel."""
    spec = _load_task_spec(spec_file)
    receipt = run_with_client(config_dir, as_json=as_json, fn=lambda c: c.dispatch_task(spec))
    echo_receipt(receipt, label=f"派发工单 {receipt.task} ", as_json=as_json)
    if not as_json:
        typer.echo(
            _standing(receipt.status, receipt.deferred_reason, receipt.vendor, receipt.model)
        )


@task_app.command("dispatch-batch")
def task_dispatch_batch(
    spec_file: Annotated[Path, typer.Argument(help="Path to a JSON array of task specs.")],
    config_dir: Annotated[
        Path | None,
        typer.Option("--config-dir", help="Kernel configuration directory."),
    ] = None,
    as_json: Annotated[bool, typer.Option("--json", help="Output raw JSON.")] = False,
) -> None:
    """Dispatch several tasks in one call; each is its own event, a bad one stops no other."""
    specs = _load_spec_list(spec_file)
    result = run_with_client(config_dir, as_json=as_json, fn=lambda c: c.dispatch_tasks(specs))
    _echo_batch(result, label="派发", as_json=as_json)


@task_app.command("cancel-batch")
def task_cancel_batch(
    task_ids: Annotated[list[str], typer.Argument(help="Task ids, e.g. T-0001 T-0002.")],
    reason: Annotated[str, typer.Option("--reason", help="Reason for cancelling.")],
    config_dir: Annotated[
        Path | None,
        typer.Option("--config-dir", help="Kernel configuration directory."),
    ] = None,
    as_json: Annotated[bool, typer.Option("--json", help="Output raw JSON.")] = False,
) -> None:
    """Cancel several tasks in one call; each is its own event."""
    result = run_with_client(
        config_dir, as_json=as_json, fn=lambda c: c.cancel_tasks(task_ids, reason)
    )
    _echo_batch(result, label="取消", as_json=as_json)


@task_app.command("get")
def task_get(
    task_id: Annotated[str, typer.Argument(help="Task id, e.g. T-0001.")],
    config_dir: Annotated[
        Path | None,
        typer.Option("--config-dir", help="Kernel configuration directory."),
    ] = None,
    as_json: Annotated[bool, typer.Option("--json", help="Output raw JSON.")] = False,
) -> None:
    """Show details of a task."""
    detail = run_with_client(config_dir, as_json=as_json, fn=lambda c: c.get_task(task_id))
    if as_json:
        echo_json(detail)
        return
    _print_task_detail(detail)


@task_app.command("cancel")
def task_cancel(
    task_id: Annotated[str, typer.Argument(help="Task id, e.g. T-0001.")],
    reason: Annotated[str, typer.Option("--reason", help="Reason for cancelling.")],
    config_dir: Annotated[
        Path | None,
        typer.Option("--config-dir", help="Kernel configuration directory."),
    ] = None,
    as_json: Annotated[bool, typer.Option("--json", help="Output raw JSON.")] = False,
) -> None:
    """Cancel a task."""
    receipt = run_with_client(
        config_dir, as_json=as_json, fn=lambda c: c.cancel_task(task_id, reason)
    )
    echo_receipt(receipt, label=f"取消工单 {task_id} ", as_json=as_json)


@task_app.command("retry")
def task_retry(
    task_id: Annotated[str, typer.Argument(help="Task id, e.g. T-0001.")],
    reason: Annotated[
        str,
        typer.Option("--reason", help="Why and what to change; the executor reads it."),
    ] = "",
    escalate: Annotated[
        bool,
        typer.Option("--escalate", help="Run the next attempt one model rung higher."),
    ] = False,
    config_dir: Annotated[
        Path | None,
        typer.Option("--config-dir", help="Kernel configuration directory."),
    ] = None,
    as_json: Annotated[bool, typer.Option("--json", help="Output raw JSON.")] = False,
) -> None:
    """Retry an interrupted or failed task on the same tier (``--escalate``: one rung up)."""
    receipt = run_with_client(
        config_dir, as_json=as_json, fn=lambda c: c.retry_task(task_id, reason, escalate=escalate)
    )
    echo_receipt(receipt, label=f"重试工单 {task_id} ", as_json=as_json)
    if not as_json and receipt.next_route:
        typer.echo(receipt.next_route)


@task_app.command("review")
def task_review(
    task_id: Annotated[str, typer.Argument(help="A verified task id, e.g. T-0001.")],
    vendor: Annotated[
        Vendor | None,
        typer.Option("--vendor", help="Vendor that reviews (default: another vendor, cheapest)."),
    ] = None,
    config_dir: Annotated[
        Path | None,
        typer.Option("--config-dir", help="Kernel configuration directory."),
    ] = None,
    as_json: Annotated[bool, typer.Option("--json", help="Output raw JSON.")] = False,
) -> None:
    """Ask for an advisory review of a verified task. Its conclusion goes to the commander and
    never changes the task's state."""
    receipt = run_with_client(
        config_dir, as_json=as_json, fn=lambda c: c.review_task(task_id, vendor)
    )
    echo_receipt(receipt, label=f"请求参考评审工单 {task_id} ", as_json=as_json)


@task_app.command("raw")
def task_raw(
    task_id: Annotated[str, typer.Argument(help="Task id, e.g. T-0001.")],
    attempt: Annotated[
        int | None,
        typer.Option("--attempt", min=1, help="Attempt number (default: latest)."),
    ] = None,
    config_dir: Annotated[
        Path | None,
        typer.Option("--config-dir", help="Kernel configuration directory."),
    ] = None,
    as_json: Annotated[bool, typer.Option("--json", help="Output raw JSON.")] = False,
) -> None:
    """Show recorded raw CLI output for a task."""
    raw = run_with_client(
        config_dir, as_json=as_json, fn=lambda c: c.get_task_raw(task_id, attempt=attempt)
    )
    if as_json:
        echo_json(raw)
        return
    _print_task_raw(raw)


@task_app.command("answer")
def task_answer(
    task_id: Annotated[str, typer.Argument(help="Blocked task id, e.g. T-0001.")],
    answer: Annotated[
        str, typer.Option("--answer", help="Answer to the task's blocking questions.")
    ],
    config_dir: Annotated[
        Path | None,
        typer.Option("--config-dir", help="Kernel configuration directory."),
    ] = None,
    as_json: Annotated[bool, typer.Option("--json", help="Output raw JSON.")] = False,
) -> None:
    """Answer blocking questions on a blocked task."""
    receipt = run_with_client(
        config_dir, as_json=as_json, fn=lambda c: c.answer_task(task_id, answer)
    )
    echo_receipt(receipt, label=f"回答工单 {task_id} ", as_json=as_json)


@task_app.command("steer")
def task_steer(
    task_id: Annotated[str, typer.Argument(help="Running task id, e.g. T-0001.")],
    text: Annotated[str, typer.Option("--text", help="Supplementary instructions for the task.")],
    config_dir: Annotated[
        Path | None,
        typer.Option("--config-dir", help="Kernel configuration directory."),
    ] = None,
    as_json: Annotated[bool, typer.Option("--json", help="Output raw JSON.")] = False,
) -> None:
    """Send supplementary instructions to a running task."""
    receipt = run_with_client(config_dir, as_json=as_json, fn=lambda c: c.steer_task(task_id, text))
    echo_receipt(receipt, label=f"插话工单 {task_id} ", as_json=as_json)


@task_app.command("diff")
def task_diff(
    task_id: Annotated[str, typer.Argument(help="Task id, e.g. T-0001.")],
    config_dir: Annotated[
        Path | None,
        typer.Option("--config-dir", help="Kernel configuration directory."),
    ] = None,
    as_json: Annotated[bool, typer.Option("--json", help="Output raw JSON.")] = False,
) -> None:
    """Show git diff patch for a task against its base commit."""
    diff = run_with_client(config_dir, as_json=as_json, fn=lambda c: c.get_task_diff(task_id))
    if as_json:
        echo_json(diff)
        return
    if diff.patch:
        typer.echo(diff.patch, nl=False)
    else:
        typer.echo("无改动")


def _load_spec_list(path: Path) -> list[dict[str, Any]]:
    if not path.is_file():
        typer.echo(f"错误: 工单文件不存在: {path}\n建议: 请检查路径是否正确.", err=True)
        raise typer.Exit(code=1)
    try:
        data: object = json.loads(path.read_text(encoding="utf-8-sig"))
    except (OSError, ValueError) as exc:
        typer.echo(f"错误: 读取 {path} 失败: {exc}\n建议: 请检查 JSON 格式.", err=True)
        raise typer.Exit(code=1) from None
    if (
        not isinstance(data, list)
        or not data
        or not all(isinstance(i, dict) for i in cast("list[object]", data))
    ):
        typer.echo(
            f"错误: {path} 必须是非空的工单数组.\n建议: 把多张工单写成 JSON 数组.",
            err=True,
        )
        raise typer.Exit(code=1)
    return cast("list[dict[str, Any]]", data)


def _echo_batch(result: BatchResult, *, label: str, as_json: bool) -> None:
    if as_json:
        echo_json(result)
    else:
        typer.echo(f"{label}: 成功 {result.succeeded} 张, 失败 {result.failed} 张")
        for item in result.items:
            if item.ok and item.receipt is not None:
                typer.echo(f"  {item.key} 成功 (seq={item.receipt.seq}, {item.receipt.type.value})")
                if item.outcome is not None:
                    outcome = item.outcome
                    standing = _standing(
                        outcome.status, outcome.deferred_reason, outcome.vendor, outcome.model
                    )
                    typer.echo(f"    {standing}")
            elif item.error is not None:
                typer.echo(f"  {item.key} 失败 ({item.error.code}): {item.error.reason}")
                typer.echo(f"    建议: {item.error.hint}")
    if result.failed:
        raise typer.Exit(code=1)


def _standing(status: str, deferred_reason: str | None, vendor: object, model: str | None) -> str:
    if deferred_reason:
        return f"状态: {status}, 已延后: {deferred_reason}"
    if vendor is not None:
        return f"状态: {status}, 执行者: {vendor}/{model}"
    return f"状态: {status}"


def _load_task_spec(path: Path) -> TaskSubmission:
    if not path.is_file():
        typer.echo(
            f"错误: 工单文件不存在: {path}\n建议: 请检查路径是否正确.",
            err=True,
        )
        raise typer.Exit(code=1)
    try:
        # utf-8-sig: Windows PowerShell 5.1 writes a byte-order mark with -Encoding utf8
        return TaskSubmission.model_validate_json(path.read_text(encoding="utf-8-sig"))
    except (OSError, ValidationError, ValueError) as exc:
        typer.echo(
            f"错误: 读取或校验 {path} 失败: {exc}\n建议: 请检查 JSON 格式及 TaskSubmission 字段.",
            err=True,
        )
        raise typer.Exit(code=1) from None


def _print_task_detail(detail: TaskDetail) -> None:
    summary = detail.summary
    model_str = f"{summary.vendor.value}/{summary.model or '-'}" if summary.vendor else "-"
    typer.echo(f"工单: {summary.id}  状态: {summary.status}  类型: {summary.kind}")
    typer.echo(f"任务: {summary.mission}  分支: {summary.branch}  模型: {model_str}")
    typer.echo(f"标题: {summary.title}")
    if detail.report is not None:
        self_ok = "自检通过" if detail.report.self_check.passed else "自检未通过"
        typer.echo(f"报告 ({self_ok}, {detail.report.confidence.value}): {detail.report.summary}")
    if detail.checks is not None:
        passed = sum(1 for r in detail.checks.results if r.passed)
        total = len(detail.checks.results)
        typer.echo(f"验收: {passed}/{total} 通过")
    if detail.delivery is not None:
        _print_delivery(detail)
    _print_integration(detail)
    if detail.questions:
        typer.echo("待回答问题:")
        for q in detail.questions:
            typer.echo(f"  - {q}")


def _print_integration(detail: TaskDetail) -> None:
    status = detail.summary.integration
    if status is None:
        return
    typer.echo(f"合并: {status}")
    if detail.merge_commit:
        typer.echo(f"合并提交: {detail.merge_commit}")
    for path in detail.conflict_files:
        typer.echo(f"  - 冲突文件: {path}")
    if detail.conflict_task:
        typer.echo(f"冲突解决工单: {detail.conflict_task}")
    if detail.integration_note:
        typer.echo(f"合并说明: {detail.integration_note}")


def _print_delivery(detail: TaskDetail) -> None:
    audit = detail.delivery
    if audit is None:
        return
    typer.echo(f"实际改动 (git): {len(audit.actual_files)} 个文件")
    for path in audit.discarded:
        typer.echo(f"  - 已丢弃 (范围外的未跟踪文件, 多半是命令的副产物): {path}")
    if audit.consistent:
        typer.echo("改动核对: 自述与实际一致")
        return
    typer.echo("改动核对: 自述与实际不一致 (不影响验收, 请留意)")
    for path in audit.unreported:
        typer.echo(f"  - 漏报 (实际改了, 自述没写): {path}")
    for path in audit.not_changed:
        typer.echo(f"  - 多报 (自述改了, 实际没改): {path}")


def _print_task_raw(raw: TaskRawResponse) -> None:
    typer.echo(f"工单: {raw.task}  尝试: {raw.attempt}  行数: {len(raw.lines)}")
    if not raw.lines:
        typer.echo("(无原始输出)")
        return
    for entry in raw.lines:
        typer.echo(f"[{entry.stream}] {entry.line}")
