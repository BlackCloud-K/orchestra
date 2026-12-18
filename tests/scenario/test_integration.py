"""WP2.13 scenarios: delivery commits, integration merges, conflicts and downstream starts.

The whole kernel runs over real HTTP, log and git with scripted fake drivers. Git runs only in
the harness's temporary repository; the kernel commits as its own identity.
"""

import json
import shutil
import subprocess
from datetime import timedelta

import pytest
from pydantic import JsonValue
from typer.testing import CliRunner

from effects_support import runnable
from orchestra.client import KernelApiError
from orchestra.drivers.base import QuotaWindow
from orchestra.drivers.fake import Reply, ReviewDelivery
from orchestra.kernel.reducers.state import TaskStatus
from orchestra.schemas.common import Vendor
from orchestra.schemas.events import EventType
from orchestra.schemas.spec import ReviewPolicy, TaskKind
from scenario_support import MISSION, KernelHarness, delivered, enable_auto_merge

T1, T2, T3, T4 = "T-0001", "T-0002", "T-0003", "T-0004"
INTEGRATION = f"orchestra/{MISSION}/integration"


def git(harness: KernelHarness, *args: str, check: bool = True) -> str:
    executable = shutil.which("git")
    assert executable is not None
    result = subprocess.run(  # noqa: S603
        (executable, *args), cwd=harness.layout.root, capture_output=True, check=False
    )
    if check:
        assert result.returncode == 0, result.stderr.decode("utf-8", errors="replace")
    return result.stdout.decode("utf-8").strip()


def deferred_reason(harness: KernelHarness, task: str) -> str:
    return harness.client.get_task(task).summary.deferred_reason or ""


def wait_deferred(harness: KernelHarness, task: str) -> str:
    for _ in range(200):
        reason = deferred_reason(harness, task)
        if reason:
            return reason
        harness.clock.advance(timedelta(milliseconds=1))
        import time  # noqa: PLC0415

        time.sleep(0.05)
    raise AssertionError(f"{task} was never deferred")


# ---------------------------------------------------------------------------- delivery commit


def test_a_delivery_is_committed_on_the_task_branch_without_kernel_files(
    harness: KernelHarness,
) -> None:
    """REV-03: the worker's change is a commit by the kernel; metadata and skill stay out."""
    harness.start()
    harness.script(T1, delivered(T1, "Wrote a.", {"src/a.txt": "one\n"}))
    harness.prepare_mission()
    harness.submit(runnable(T1))
    harness.wait_status(T1, TaskStatus.VERIFIED)

    branch = f"orchestra/{MISSION}/{T1}"
    assert git(harness, "log", "-1", "--format=%an <%ae>|%cn <%ce>|%s", branch) == (
        "Orchestra <orchestra@localhost>|Orchestra <orchestra@localhost>|T-0001: work T-0001"
    )
    changed = git(harness, "diff", "--name-only", f"{INTEGRATION}..{branch}").splitlines()
    assert changed == ["src/a.txt"]
    assert git(harness, "rev-list", "--count", f"{INTEGRATION}..{branch}") == "1"
    tracked = git(harness, "ls-tree", "-r", "--name-only", branch).splitlines()
    assert not any(path.startswith((".orchestra-task", ".agents", ".codex")) for path in tracked)
    # The user's own identity was never needed, and the integration branch is untouched.
    assert git(harness, "show", f"{INTEGRATION}:src/a.txt", check=False) == ""


def test_a_delivery_without_changes_adds_no_commit(harness: KernelHarness) -> None:
    harness.start()
    harness.prepare_mission()
    harness.submit(runnable(T1))
    harness.wait_status(T1, TaskStatus.VERIFIED)
    branch = f"orchestra/{MISSION}/{T1}"
    assert git(harness, "rev-list", "--count", f"{INTEGRATION}..{branch}") == "0"


def test_the_scope_check_judges_the_committed_change(harness: KernelHarness) -> None:
    """TSK-13: the verdict is the same before and after the commit. The file outside the scope
    is tracked: a new untracked one would be dropped instead (T-072)."""
    (harness.layout.root / "other").mkdir()
    (harness.layout.root / "other" / "b.txt").write_text("zero\n", encoding="utf-8")
    git(harness, "add", "-A")
    git(harness, "commit", "-q", "-m", "track other/b.txt")
    harness.start()
    harness.script(T1, delivered(T1, "Wrote a.", {"src/a.txt": "one\n", "other/b.txt": "two\n"}))
    harness.prepare_mission()
    spec = runnable(T1).model_copy(
        update={
            "constraints": runnable(T1).constraints.model_copy(
                update={"paths_allowed": ("src/**",)}
            )
        }
    )
    harness.submit(spec)
    with pytest.raises(AssertionError, match=r"other/b\.txt"):
        harness.wait_status(T1, TaskStatus.VERIFIED)


# ---------------------------------------------------------------------------- integrate


def test_integrate_merges_a_verified_task_and_refuses_the_rest(harness: KernelHarness) -> None:
    """REV-03: only verified tasks merge, once; the refusals say why and what next."""
    harness.start()
    harness.script(T1, delivered(T1, "Wrote a.", {"a.txt": "one\n"}))
    harness.prepare_mission()
    harness.submit(runnable(T1))
    harness.wait_status(T1, TaskStatus.VERIFIED)

    receipt = harness.client.integrate_task(T1)
    assert receipt.type is EventType.INTEGRATION_REQUESTED
    (merged,) = harness.wait_events(EventType.INTEGRATION_MERGED, 1)
    assert merged.causation == receipt.id
    assert merged.payload["task"] == T1
    assert git(harness, "show", f"{INTEGRATION}:a.txt") == "one"
    assert git(harness, "rev-parse", INTEGRATION) == merged.payload["commit"]
    assert len(git(harness, "rev-list", "--parents", "-1", INTEGRATION).split()) == 3  # --no-ff
    detail = harness.client.get_task(T1)
    assert (
        detail.summary.integration == "merged" and detail.merge_commit == merged.payload["commit"]
    )

    with pytest.raises(KernelApiError) as again:
        harness.client.integrate_task(T1)
    assert again.value.status_code == 409 and again.value.error.code == "duplicate"
    assert "already merged" in again.value.error.reason and again.value.error.hint

    harness.script(T2, Reply("hangs forever"))  # a reply without delivery: the task fails
    harness.submit(runnable(T2))
    with pytest.raises(AssertionError):
        harness.wait_status(T2, TaskStatus.VERIFIED)
    with pytest.raises(KernelApiError) as early:
        harness.client.integrate_task(T2)
    assert early.value.status_code == 409 and early.value.error.code == "not_verifiable"
    assert "only a verified task can be merged" in early.value.error.reason
    with pytest.raises(KernelApiError) as unknown:
        harness.client.integrate_task("T-0099")
    assert unknown.value.status_code == 404


def test_orchestra_integrate_runs_from_the_command_line(harness: KernelHarness) -> None:
    from orchestra.cli.main import app  # noqa: PLC0415

    harness.start()
    harness.script(T1, delivered(T1, "Wrote a.", {"a.txt": "one\n"}))
    harness.prepare_mission()
    harness.submit(runnable(T1))
    harness.wait_status(T1, TaskStatus.VERIFIED)
    runner = CliRunner()
    cfg = ["--config-dir", str(harness.layout.config)]

    result = runner.invoke(app, ["integrate", T1, *cfg])
    assert result.exit_code == 0, result.output
    assert "请求合并工单" in result.output
    harness.wait_events(EventType.INTEGRATION_MERGED, 1)
    shown = runner.invoke(app, ["task", "get", T1, *cfg])
    assert "合并: merged" in shown.output and "合并提交:" in shown.output
    assert "merged" in runner.invoke(app, ["status", *cfg]).output

    refused = runner.invoke(app, ["integrate", T1, "--json", *cfg])
    assert refused.exit_code == 1
    assert json.loads(refused.output)["code"] == "duplicate"


# ---------------------------------------------------------------------------- downstream


def test_downstream_waits_for_the_merge_and_then_sees_the_upstream_change(
    harness: KernelHarness,
) -> None:
    """TSK-03: the downstream task is deferred with a clear reason until its upstream merged."""
    harness.start()
    harness.script(T1, delivered(T1, "Wrote a.", {"a.txt": "one\n"}))
    harness.prepare_mission()
    harness.submit(runnable(T1))
    harness.submit(runnable(T2, upstream=(T1,)))
    harness.wait_status(T1, TaskStatus.VERIFIED)

    reason = wait_deferred(harness, T2)
    assert "T-0001 is verified but not merged" in reason
    assert "orchestra integrate T-0001" in reason
    assert harness.client.get_task(T2).summary.status == "ready"

    harness.client.integrate_task(T1)
    harness.wait_status(T2, TaskStatus.VERIFIED)
    assert (harness.task_worktree(T2) / "a.txt").read_text(encoding="utf-8").strip() == "one"


def test_with_auto_merge_dependent_tasks_run_one_after_the_other(harness: KernelHarness) -> None:
    """integration.auto_on_verified: no command needed, the downstream starts from the merge."""
    enable_auto_merge(harness)
    harness.start()
    harness.script(T1, delivered(T1, "Wrote a.", {"a.txt": "one\n"}))
    harness.script(T2, delivered(T2, "Wrote b.", {"b.txt": "two\n"}))
    harness.prepare_mission()
    harness.submit(runnable(T1))
    harness.submit(runnable(T2, upstream=(T1,)))

    harness.wait_status(T2, TaskStatus.VERIFIED)
    assert (harness.task_worktree(T2) / "a.txt").read_text(encoding="utf-8").strip() == "one"
    merged = harness.wait_events(EventType.INTEGRATION_MERGED, 2)
    assert [e.payload["task"] for e in merged] == [T1, T2]
    assert git(harness, "show", f"{INTEGRATION}:a.txt") == "one"
    assert git(harness, "show", f"{INTEGRATION}:b.txt") == "two"
    requested = harness.events_of(EventType.INTEGRATION_REQUESTED, T1)[0]
    verified = harness.events_of(EventType.TASK_VERIFIED, T1)[0]
    assert requested.causation == verified.id  # one event answers the other


def test_a_task_without_changes_does_not_hold_back_its_downstream(harness: KernelHarness) -> None:
    harness.start()
    harness.prepare_mission()
    harness.submit(runnable(T1))
    harness.submit(runnable(T2, upstream=(T1,)))
    harness.wait_status(T2, TaskStatus.VERIFIED)  # T-0001 changed nothing: nothing to merge


# ---------------------------------------------------------------------------- conflicts


def conflicting_pair(harness: KernelHarness) -> None:
    """Two verified tasks that both add ``shared.txt``; T-0001 is merged, T-0002 conflicts."""
    harness.script(T1, delivered(T1, "Wrote shared as one.", {"shared.txt": "one\n"}))
    harness.script(T2, delivered(T2, "Wrote shared as two.", {"shared.txt": "two\n"}))
    harness.prepare_mission()
    harness.submit(runnable(T1))
    harness.wait_status(T1, TaskStatus.VERIFIED)
    harness.submit(runnable(T2))
    harness.wait_status(T2, TaskStatus.VERIFIED)
    harness.client.integrate_task(T1)
    harness.wait_events(EventType.INTEGRATION_MERGED, 1)
    harness.client.integrate_task(T2)


def test_a_merge_conflict_becomes_a_conflict_task_that_finishes_the_merge(
    harness: KernelHarness,
) -> None:
    """REV-04: the author's vendor resolves it; its merge commit is then integrated."""
    harness.start()
    conflicting_pair(harness)
    (conflict,) = harness.wait_events(EventType.INTEGRATION_CONFLICT, 1)
    assert conflict.payload["files"] == ["shared.txt"]
    assert conflict.payload["resolution_task"] == T3
    assert git(harness, "show", f"{INTEGRATION}:shared.txt") == "one"  # the merge was aborted

    harness.script(T3, delivered(T3, "Kept both lines.", {"shared.txt": "one\ntwo\n"}))
    detail = harness.wait_status(T3, TaskStatus.VERIFIED)
    assert detail.summary.kind == "conflict" and detail.summary.vendor is Vendor.CODEX
    assert "shared.txt" in detail.spec.objective and "work T-0001" in detail.spec.objective
    assert detail.spec.continue_from == T2
    assert harness.client.get_task(T2).conflict_task == T3
    branch = f"orchestra/{MISSION}/{T3}"
    assert len(git(harness, "rev-list", "--parents", "-1", branch).split()) == 3  # a merge commit

    harness.client.integrate_task(T3)
    harness.wait_events(EventType.INTEGRATION_MERGED, 2)
    assert git(harness, "show", f"{INTEGRATION}:shared.txt") == "one\ntwo"
    merged = harness.client.get_task(T2)
    assert merged.summary.integration == "merged" and merged.merge_commit
    with pytest.raises(KernelApiError):
        harness.client.integrate_task(T2)  # the conflict task carried it: nothing left to merge


def test_unresolved_conflict_markers_fail_the_conflict_task(harness: KernelHarness) -> None:
    harness.start()
    conflicting_pair(harness)
    harness.wait_events(EventType.INTEGRATION_CONFLICT, 1)
    harness.script(T3, delivered(T3, "Did nothing.", {}))
    with pytest.raises(AssertionError, match=r"Conflict markers are still in shared\.txt"):
        harness.wait_status(T3, TaskStatus.VERIFIED)
    assert harness.client.get_task(T3).summary.status == "failed"
    assert harness.client.get_task(T2).summary.integration == "conflict"


def test_auto_merge_resolves_a_conflict_through_the_conflict_task(harness: KernelHarness) -> None:
    enable_auto_merge(harness)
    harness.start()
    harness.script(T1, delivered(T1, "Wrote shared as one.", {"shared.txt": "one\n"}))
    harness.script(T2, delivered(T2, "Wrote shared as two.", {"shared.txt": "two\n"}))
    harness.script(T3, delivered(T3, "Kept both.", {"shared.txt": "one\ntwo\n"}))
    harness.prepare_mission()
    harness.submit(runnable(T1))
    harness.submit(runnable(T2))  # both start from the same baseline
    harness.wait_events(EventType.INTEGRATION_CONFLICT, 1)
    harness.wait_status(T3, TaskStatus.VERIFIED)
    harness.wait_events(EventType.INTEGRATION_MERGED, 2)
    assert git(harness, "show", f"{INTEGRATION}:shared.txt") == "one\ntwo"
    assert harness.client.get_task(T1).summary.integration == "merged"
    assert harness.client.get_task(T2).summary.integration == "merged"


# ---------------------------------------------------------------------------- restart


def test_a_merge_requested_before_a_crash_is_done_after_the_restart(harness: KernelHarness) -> None:
    """ADR-04: the request is on the log, so a restarted kernel finishes the merge."""
    harness.start()
    harness.script(T1, delivered(T1, "Wrote a.", {"a.txt": "one\n"}))
    harness.prepare_mission()
    harness.submit(runnable(T1))
    harness.wait_status(T1, TaskStatus.VERIFIED)
    harness.client.integrate_task(T1)
    harness.wait_events(EventType.INTEGRATION_MERGED, 1)
    harness.stop()
    harness.start()
    harness.advance(timedelta(seconds=1))
    assert len(harness.events_of(EventType.INTEGRATION_MERGED)) == 1  # not merged twice
    assert harness.client.get_task(T1).summary.integration == "merged"


# ---------------------------------------------------------------------------- quota


def test_quota_is_read_as_soon_as_the_kernel_starts(harness: KernelHarness) -> None:
    """The scheduler must not run blind for a whole read interval (QTA-01)."""
    harness.set_quota(
        Vendor.CODEX,
        QuotaWindow(
            name="weekly", used_percent=97, resets_at=harness.clock.now() + timedelta(days=2)
        ),
    )
    harness.start()
    (snapshot,) = harness.wait_events(
        EventType.QUOTA_SNAPSHOT, 1, lambda e: e.payload["vendor"] == "codex"
    )
    assert snapshot.payload["estimated"] is False
    harness.prepare_mission()
    harness.submit(runnable(T1, pin_vendor=Vendor.CODEX))
    assert "quota is nearly used up" in wait_deferred(harness, T1)  # the read was not awaited


# ---------------------------------------------------------------------------- review chain


def test_a_fix_order_continues_the_authors_branch_and_both_merge_cleanly(
    harness: KernelHarness,
) -> None:
    """T-063: the commander asks for an advisory review, then dispatches a fix order that
    continues the author's task. The fix starts from the author's commit, so merging the
    author's task and then the fix (or the other way round) never conflicts."""
    harness.start()
    finding: dict[str, JsonValue] = {
        "severity": "major",
        "file": "a.txt",
        "line": 1,
        "issue": "Wrong value.",
        "suggestion": "Use two.",
    }
    harness.script(T1, delivered(T1, "Wrote a.", {"a.txt": "one\n"}))
    harness.script(
        T2,
        Reply(
            "reviewed",
            delivery=ReviewDelivery(
                {}, {}, attempt=None, review={"verdict": "request_changes", "findings": [finding]}
            ),
        ),
    )
    harness.script(T3, delivered(T3, "Fixed a.", {"a.txt": "two\n"}))
    harness.prepare_mission()
    harness.submit(runnable(T1).model_copy(update={"review": ReviewPolicy.REQUIRED}))
    harness.wait_status(T1, TaskStatus.VERIFIED)  # no automatic review
    assert harness.events_of(EventType.REVIEW_REQUESTED) == []
    harness.client.review_task(T1)  # the commander asks for a second opinion
    harness.wait_events(EventType.TASK_SUBMITTED, 2)
    harness.wait_status(T2, TaskStatus.VERIFIED)
    assert harness.client.get_task(T1).summary.status == TaskStatus.VERIFIED
    harness.submit(
        runnable(T3).model_copy(update={"kind": TaskKind.FIX, "continue_from": T1}),
    )
    harness.wait_status(T3, TaskStatus.VERIFIED)

    author, fix = f"orchestra/{MISSION}/{T1}", f"orchestra/{MISSION}/{T3}"
    assert (
        subprocess.run(  # noqa: S603
            (shutil.which("git") or "git", "merge-base", "--is-ancestor", author, fix),
            cwd=harness.layout.root,
            check=False,
        ).returncode
        == 0
    )
    assert git(harness, "show", f"{fix}:a.txt") == "two"
    diff_patch = harness.task_worktree(T2) / ".orchestra-task" / "diff.patch"
    assert "a.txt" in diff_patch.read_text(encoding="utf-8")

    harness.client.integrate_task(T3)
    harness.client.integrate_task(T1)
    harness.wait_events(EventType.INTEGRATION_MERGED, 2)
    assert git(harness, "show", f"{INTEGRATION}:a.txt") == "two"


def test_a_conflict_that_cannot_get_a_task_is_recorded_and_can_be_asked_again(
    harness: KernelHarness,
) -> None:
    """A completed mission takes no new task: the conflict is recorded with the reason, and a new
    request after the mission is reopened opens the conflict task."""
    harness.start()
    harness.script(T1, delivered(T1, "Wrote shared as one.", {"shared.txt": "one\n"}))
    harness.script(T2, delivered(T2, "Wrote shared as two.", {"shared.txt": "two\n"}))
    harness.prepare_mission()
    harness.submit(runnable(T1))
    harness.wait_status(T1, TaskStatus.VERIFIED)
    harness.submit(runnable(T2))
    harness.wait_status(T2, TaskStatus.VERIFIED)
    harness.client.integrate_task(T1)
    harness.wait_events(EventType.INTEGRATION_MERGED, 1)
    harness.client.complete_mission(MISSION)
    harness.client.integrate_task(T2)

    (conflict,) = harness.wait_events(EventType.INTEGRATION_CONFLICT, 1)
    assert (
        conflict.payload["files"] == ["shared.txt"] and conflict.payload["resolution_task"] is None
    )
    assert "conflict task could not be submitted" in str(conflict.payload["reason"])
    detail = harness.client.get_task(T2)
    assert detail.summary.integration == "conflict" and detail.integration_note

    harness.client.reopen_mission(MISSION)
    harness.client.integrate_task(T2)
    second = harness.wait_events(EventType.INTEGRATION_CONFLICT, 2)
    assert second[1].payload["resolution_task"] == T3
