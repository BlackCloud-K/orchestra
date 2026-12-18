"""WP2.6 scenarios: skill installation, strict delivery and actual changes (real git)."""

import asyncio
import json
import shutil
import subprocess
from pathlib import Path

from typer.testing import CliRunner

from effects_support import runnable
from orchestra.drivers.fake import Delivery, Reply
from orchestra.kernel.reducers.state import TaskStatus
from orchestra.schemas.common import Vendor
from orchestra.schemas.report import Confidence, SelfCheck, WorkerReport
from orchestra.schemas.spec import RoutingHint, TaskConstraints, TaskSpec
from scenario_support import MISSION, KernelHarness, delivered, enable_auto_merge

T1, T2, T3 = "T-0001", "T-0002", "T-0003"
SKILL = "orchestra-worker"


def _git(repo: Path, *args: str) -> str:
    executable = shutil.which("git")
    assert executable is not None
    done = subprocess.run(  # noqa: S603
        (executable, *args), cwd=repo, capture_output=True, check=True, text=True, encoding="utf-8"
    )
    return done.stdout


def _spec(task: str, vendor: Vendor, **extra: object) -> TaskSpec:
    update: dict[str, object] = {
        "routing": RoutingHint(pin_vendor=vendor),
        "constraints": TaskConstraints(paths_allowed=("src/**",)),
        **extra,
    }
    return runnable(task).model_copy(update=update)


def test_each_vendor_gets_the_skill_in_its_directory_and_it_never_leaks(
    harness: KernelHarness,
) -> None:
    harness.start()
    harness.prepare_mission()
    plan = {
        T1: (Vendor.CLAUDE, ".claude/skills"),
        T2: (Vendor.CODEX, ".agents/skills"),
        T3: (Vendor.AGY, ".agents/skills"),
    }
    for task, (vendor, _) in plan.items():
        harness.script(task, delivered(task, f"done {task}", {f"src/{task}.py": "x = 1\n"}))
        harness.submit(_spec(task, vendor))
    for task in plan:
        # Three checked deliveries, one after another on a loaded machine: a longer bound.
        harness.wait_status(task, TaskStatus.VERIFIED, limit=90.0)  # in scope

    for task, (_, directory) in plan.items():
        worktree = harness.task_worktree(task)
        skill = worktree / directory / SKILL / "SKILL.md"
        assert skill.read_text(encoding="utf-8").startswith("---\nname: orchestra-worker")
        status = _git(worktree, "status", "--porcelain", "--untracked-files=all")
        assert status == ""  # the change is committed; the skill and metadata are ignored
        committed = _git(worktree, "show", "--name-only", "--format=", "HEAD").split()
        assert committed == [f"src/{task}.py"]
        changed = asyncio.run(
            harness.git.changed_files(worktree, f"refs/heads/orchestra/{MISSION}/integration")
        )
        assert changed == (f"src/{task}.py",)
        detail = harness.client.get_task(task)
        assert detail.delivery is not None and detail.delivery.consistent
        _git(worktree, "add", "-A")  # what an executor's own `git add -A` would do
        # Nothing is left to stage: the delivery is committed, and the skill and metadata are not.
        assert _git(worktree, "diff", "--cached", "--name-only") == ""
        merged = asyncio.run(harness.git.merge_task(MISSION, task))
        assert merged.commit is not None and not merged.conflicts
    tree = _git(
        harness.layout.root, "ls-tree", "-r", "--name-only", f"orchestra/{MISSION}/integration"
    )
    assert SKILL not in tree and ".orchestra-task" not in tree
    assert "src/T-0001.py" in tree and "src/T-0003.py" in tree


def test_a_delivery_without_attempt_md_fails_with_a_readable_reason(
    harness: KernelHarness,
) -> None:
    harness.start()
    harness.prepare_mission()
    worker_report = WorkerReport(
        task=T1, summary="s", self_check=SelfCheck(passed=True), confidence=Confidence.HIGH
    )
    harness.script(
        T1,
        Reply("done", delivery=Delivery({}, worker_report.model_dump(mode="json"), attempt=None)),
    )
    harness.submit(runnable(T1))
    detail = harness.wait_status(T1, TaskStatus.FAILED)
    reason = detail.summary.end_reason or ""
    assert "Incomplete delivery" in reason and "attempt.md is missing" in reason
    assert "deliver again" in reason
    assert detail.checks is None


def test_empty_attempt_md_fails_too(harness: KernelHarness) -> None:
    harness.start()
    harness.prepare_mission()
    worker_report = WorkerReport(
        task=T1, summary="s", self_check=SelfCheck(passed=True), confidence=Confidence.HIGH
    )
    harness.script(
        T1,
        Reply("done", delivery=Delivery({}, worker_report.model_dump(mode="json"), attempt="\n")),
    )
    harness.submit(runnable(T1))
    detail = harness.wait_status(T1, TaskStatus.FAILED)
    assert "attempt.md is empty" in (detail.summary.end_reason or "")


def _mismatched(task: str) -> Reply:
    """Reports ``ghost.py`` and ``a.py`` but really changes ``a.py`` and ``extra.py``."""
    worker_report = WorkerReport(
        task=task,
        summary=f"Summary of {task}",
        files_changed=("a.py", "ghost.py"),
        self_check=SelfCheck(passed=True),
        confidence=Confidence.MEDIUM,
        findings=("Beware the tokenizer.",),
    )
    return Reply(
        "done",
        delivery=Delivery(
            {"a.py": "1\n", "extra.py": "2\n"}, worker_report.model_dump(mode="json")
        ),
    )


def test_a_mismatch_is_recorded_shown_and_fed_downstream(harness: KernelHarness) -> None:
    from orchestra.cli.main import app  # noqa: PLC0415

    enable_auto_merge(harness)  # the downstream starts from the merged upstream work
    harness.start()
    harness.prepare_mission()
    harness.script(T1, _mismatched(T1))
    harness.submit(runnable(T1))
    harness.submit(runnable(T2, upstream=(T1,)))
    detail = harness.wait_status(T1, TaskStatus.VERIFIED)  # the task still goes to acceptance
    harness.wait_status(T2, TaskStatus.VERIFIED)

    assert detail.delivery is not None
    assert detail.delivery.actual_files == ("a.py", "extra.py")
    assert detail.delivery.unreported == ("extra.py",)
    assert detail.delivery.not_changed == ("ghost.py",)

    cfg = ["--config-dir", str(harness.layout.config)]
    runner = CliRunner()
    human = runner.invoke(app, ["task", "get", T1, *cfg])
    assert human.exit_code == 0, human.output
    assert "漏报" in human.output and "extra.py" in human.output
    assert "多报" in human.output and "ghost.py" in human.output
    as_json = json.loads(runner.invoke(app, ["task", "get", T1, "--json", *cfg]).output)
    assert as_json["delivery"]["not_changed"] == ["ghost.py"]

    context = (harness.task_worktree(T2) / ".orchestra-task" / "context.md").read_text(
        encoding="utf-8"
    )
    assert "Files actually changed upstream (from git):\n- a.py\n- extra.py" in context
    assert "not actually changed:\n- ghost.py" in context
    assert "Beware the tokenizer." in context
    contract = (harness.task_worktree(T2) / ".orchestra-task" / "contract.md").read_text(
        encoding="utf-8"
    )
    assert "orchestra-worker skill" in contract
