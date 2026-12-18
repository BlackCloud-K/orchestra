"""T-071: the commander does a small work order itself (whole kernel, real git, fake drivers).

The commander is a brain session that holds the seat. The kernel makes the workspace, no executor
starts, the commander edits files there and hands in with ``task_deliver``, and the order goes
through the same delivery, scope check, checks and merge as an executor's work.
"""

import shutil
import subprocess
import sys
from datetime import timedelta
from pathlib import Path

import pytest

from effects_support import runnable
from orchestra.client import KernelApiError, KernelClient
from orchestra.kernel.reducers.state import TaskStatus
from orchestra.schemas.api import DeliverBody
from orchestra.schemas.checks import CheckSpec
from orchestra.schemas.common import Vendor
from orchestra.schemas.events import EventType
from orchestra.schemas.payloads import BrainSessionStarted, ChatMember
from orchestra.schemas.spec import RoutingHint, TaskConstraints, TaskKind, TaskSize, TaskSpec
from scenario_support import MISSION, KernelHarness, enable_auto_merge

T1, T2 = "T-0001", "T-0002"
SESSION = "cmd-1"


def commander(harness: KernelHarness, *, vendor: Vendor = Vendor.CLAUDE) -> KernelClient:
    """A native commander session: it claims the seat and proves it with the token."""
    base = harness.client.for_brain(vendor=vendor, session_id=SESSION)
    grant = base.claim_seat(MISSION)
    assert grant.token is not None
    return harness.client.for_brain(vendor=vendor, session_id=SESSION, seat_token=grant.token)


def own_order(task: str, *, paths: tuple[str, ...] = ("src/**",), **update: object) -> TaskSpec:
    spec = runnable(task)
    return spec.model_copy(
        update={
            "routing": RoutingHint(self_run=True),
            "constraints": TaskConstraints(paths_allowed=paths, max_minutes=30),
            **update,
        }
    )


def git(repo: Path, *args: str) -> str:
    executable = shutil.which("git")
    assert executable is not None
    done = subprocess.run(  # noqa: S603
        (executable, *args), cwd=repo, capture_output=True, check=True, text=True, encoding="utf-8"
    )
    return done.stdout


def deliver(client: KernelClient, task: str, *files: str) -> None:
    client.deliver_task(
        task, DeliverBody(summary=f"edited {', '.join(files)}", files_changed=files)
    )


def start(harness: KernelHarness) -> KernelClient:
    harness.start()
    harness.prepare_mission()
    return commander(harness)


# ---------------------------------------------------------------------------- the whole way


def test_submit_edit_deliver_verify_and_merge(harness: KernelHarness) -> None:
    enable_auto_merge(harness)
    boss = start(harness)

    receipt = boss.dispatch_task(own_order(T1))
    # The reply to the dispatch already says where to work: no executor was started.
    assert receipt.status == "running" and receipt.worktree is not None
    workspace = Path(receipt.worktree)
    assert workspace == harness.task_worktree(T1)
    assert (workspace / ".orchestra-task" / "contract.md").is_file()
    contract = (workspace / ".orchestra-task" / "contract.md").read_text(encoding="utf-8")
    assert "task_deliver" in contract and "Edit or Write" in contract

    started = harness.events_of(EventType.TASK_STARTED, T1)
    assert len(started) == 1 and started[0].payload["worktree"] == str(workspace)
    assert started[0].payload.get("session") is None  # nobody's session: the commander's own

    (workspace / "src").mkdir()
    (workspace / "src" / "hello.py").write_text("print('hi')\n", encoding="utf-8")
    deliver(boss, T1, "src/hello.py")

    detail = harness.wait_status(T1, TaskStatus.VERIFIED)
    assert detail.report is not None and detail.report.summary == "edited src/hello.py"
    assert detail.delivery is not None and detail.delivery.consistent
    assert detail.checks is not None and detail.checks.passed
    harness.wait_events(EventType.INTEGRATION_MERGED, 1)
    tree = git(
        harness.layout.root, "ls-tree", "-r", "--name-only", f"orchestra/{MISSION}/integration"
    )
    assert "src/hello.py" in tree and ".orchestra-task" not in tree
    committed = git(workspace, "show", "--name-only", "--format=%s", "HEAD").splitlines()
    assert committed[0].startswith(f"{T1}:") and committed[-1] == "src/hello.py"

    # The kernel made the report and the attempt note; no executor was ever opened or paid for.
    assert (workspace / ".orchestra-task" / "attempt.md").read_text(encoding="utf-8").strip()
    assert harness.events_of(EventType.TASK_COST_ATTRIBUTED) == []
    sequence = [
        e.type
        for e in harness.events()
        if e.payload.get("task") == T1 or e.type.name == "TASK_REPORTED"
    ]
    assert EventType.TASK_DELIVERED in sequence
    assert sequence.index(EventType.TASK_DELIVERED) < sequence.index(EventType.TASK_REPORTED)
    delivered = harness.events_of(EventType.TASK_DELIVERED, T1)[0]
    assert delivered.actor.model_dump()["session"] == SESSION  # who said it is done


def test_a_change_outside_the_scope_fails_the_order_like_an_executors(
    harness: KernelHarness,
) -> None:
    """The file outside the scope is tracked: a new untracked one would be dropped (T-072)."""
    (harness.layout.root / "docs").mkdir()
    (harness.layout.root / "docs" / "notes.md").write_text("before\n", encoding="utf-8")
    for args in (("add", "-A"), ("commit", "-q", "-m", "track notes")):
        subprocess.run(  # noqa: S603
            (shutil.which("git") or "git", *args), cwd=harness.layout.root, check=True
        )
    boss = start(harness)
    receipt = boss.dispatch_task(own_order(T1))
    workspace = Path(receipt.worktree or "")
    (workspace / "docs" / "notes.md").write_text("outside\n", encoding="utf-8")
    deliver(boss, T1, "docs/notes.md")

    detail = harness.wait_status(T1, TaskStatus.FAILED)
    reason = detail.summary.end_reason or ""
    assert "Paths outside the task scope" in reason and "docs/notes.md" in reason


def test_a_failed_order_can_be_retried_and_delivered_again(harness: KernelHarness) -> None:
    boss = start(harness)
    probe = f'"{sys.executable}" -c "import os,sys; sys.exit(not os.path.exists(\'src/ok.txt\'))"'
    failing = own_order(T1, checks=(CheckSpec(name="needs-file", cmd=probe, timeout_s=60),))
    receipt = boss.dispatch_task(failing)
    workspace = Path(receipt.worktree or "")
    (workspace / "src").mkdir()
    (workspace / "src" / "wrong.txt").write_text("x\n", encoding="utf-8")
    deliver(boss, T1, "src/wrong.txt")
    detail = harness.wait_status(T1, TaskStatus.FAILED)
    assert "Checks failed: needs-file" in (detail.summary.end_reason or "")

    boss.retry_task(T1, "add src/ok.txt")
    harness.wait_events(EventType.TASK_STARTED, 2, lambda e: e.payload.get("task") == T1)
    again = Path(boss.get_task(T1).summary.worktree or "")
    assert again == workspace  # the same workspace; the change is still there
    (again / "src" / "ok.txt").write_text("ok\n", encoding="utf-8")
    deliver(boss, T1, "src/ok.txt")
    harness.wait_status(T1, TaskStatus.VERIFIED)
    assert len(harness.events_of(EventType.TASK_DELIVERED, T1)) == 2


def test_a_hosted_claude_brain_may_do_work_itself(harness: KernelHarness) -> None:
    harness.start()
    harness.prepare_mission()
    harness.emit(
        BrainSessionStarted(
            member=ChatMember.CLAUDE, session_id="hosted-1", model="opus", effort="high"
        )
    )
    base = harness.client.for_brain(vendor=Vendor.CLAUDE, session_id="hosted-1", brain_entry="chat")
    grant = base.claim_seat(MISSION)
    hosted = harness.client.for_brain(
        vendor=Vendor.CLAUDE, session_id="hosted-1", seat_token=grant.token, brain_entry="chat"
    )
    receipt = hosted.dispatch_task(own_order(T1))
    assert receipt.worktree is not None


# ---------------------------------------------------------------------------- refused


def refusal(client: KernelClient, spec: TaskSpec) -> KernelApiError:
    with pytest.raises(KernelApiError) as caught:
        client.dispatch_task(spec)
    return caught.value


def test_the_wrong_size_or_kind_is_refused_at_submission_with_the_reason(
    harness: KernelHarness,
) -> None:
    boss = start(harness)
    too_big = refusal(boss, own_order(T1, size=TaskSize.M))
    assert "size S" in too_big.reason
    wrong_kind = refusal(boss, own_order(T1, kind=TaskKind.EXPLORE))
    assert "implement or fix" in wrong_kind.reason
    assert not any(e.type is EventType.TASK_SUBMITTED for e in harness.events())
    assert sum(e.type is EventType.COMMAND_REJECTED for e in harness.events()) == 2


def test_the_user_cannot_submit_an_order_for_the_commander(harness: KernelHarness) -> None:
    start(harness)
    error = refusal(harness.client, own_order(T1))  # the CLI is the user's entry
    assert "commands the mission" in error.reason
    assert not any(e.type is EventType.TASK_SUBMITTED for e in harness.events())


def test_a_hosted_gemini_is_told_to_hand_it_to_an_executor(harness: KernelHarness) -> None:
    harness.start()
    harness.prepare_mission()
    harness.emit(
        BrainSessionStarted(
            member=ChatMember.GEMINI, session_id="hy-1", model="gemini", effort="high"
        )
    )
    base = harness.client.for_brain(vendor=Vendor.AGY, session_id="hy-1", brain_entry="chat")
    grant = base.claim_seat(MISSION)
    hydrogen = harness.client.for_brain(
        vendor=Vendor.AGY, session_id="hy-1", seat_token=grant.token, brain_entry="chat"
    )
    error = refusal(hydrogen, own_order(T1))
    assert "Gemini" in error.reason and "executor does it" in error.hint


def test_a_session_without_the_seat_cannot_deliver_another_commanders_order(
    harness: KernelHarness,
) -> None:
    boss = start(harness)
    boss.dispatch_task(own_order(T1))
    stranger = harness.client.for_brain(vendor=Vendor.CODEX, session_id="not-the-boss")
    with pytest.raises(KernelApiError) as caught:
        stranger.deliver_task(T1, DeliverBody(summary="not mine"))
    assert caught.value.status_code in (403, 409)
    assert "commander" in caught.value.reason
    with pytest.raises(KernelApiError):  # nor can the user's own entry
        harness.client.deliver_task(T1, DeliverBody(summary="not mine either"))
    assert harness.events_of(EventType.TASK_DELIVERED) == []
    assert boss.get_task(T1).summary.status == "running"


def test_an_executors_order_is_not_delivered_by_the_commander(harness: KernelHarness) -> None:
    boss = start(harness)
    boss.dispatch_task(runnable(T1).model_copy(update={"constraints": TaskConstraints()}))
    with pytest.raises(KernelApiError) as caught:
        boss.deliver_task(T1, DeliverBody(summary="x"))
    assert caught.value.status_code in (403, 409)
    assert harness.events_of(EventType.TASK_DELIVERED) == []


# ---------------------------------------------------------------------------- time


def test_the_orders_own_time_limit_applies_and_the_stall_watch_does_not(
    harness: KernelHarness,
) -> None:
    boss = start(harness)
    boss.dispatch_task(own_order(T1))  # max_minutes = 30
    # The commander sends no driver events, so the stall limit must not fire (config: minutes).
    harness.advance_and_fire(timedelta(minutes=29))
    assert boss.get_task(T1).summary.status == "running"
    harness.advance_and_fire(timedelta(minutes=2))
    detail = harness.wait_status(T1, TaskStatus.INTERRUPTED)
    assert "30-minute runtime limit" in (detail.summary.reason or "")
    interrupted = harness.events_of(EventType.TASK_INTERRUPTED, T1)
    assert interrupted[-1].payload["reason"] == "timeout"
    # No automatic retry: the commander decides (it is woken by the interruption).
    assert len(harness.events_of(EventType.TASK_DISPATCHED, T1)) == 1
