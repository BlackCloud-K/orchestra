"""WP2.6: the worker skill, strict delivery checks, and actual-versus-reported changes."""

import json
import re
import shutil
import subprocess
from pathlib import Path

import pytest

from effects_support import runnable
from orchestra.cli.task import _print_task_detail  # pyright: ignore[reportPrivateUsage]
from orchestra.drivers.caps import capabilities_for
from orchestra.kernel.context import render_context, render_contract
from orchestra.kernel.effects.artifacts import audit_delivery, check_attempt_log, prepare
from orchestra.kernel.effects.skills import install_worker_skill, skill_text
from orchestra.kernel.gitops import WORKER_SKILL, GitOps
from orchestra.kernel.reducers import KernelState
from orchestra.kernel.reducers.state import TaskRecord
from orchestra.kernel.views import task_detail
from orchestra.schemas.api import TaskDetail
from orchestra.schemas.common import Vendor
from orchestra.schemas.events import EventType
from orchestra.schemas.payloads import TaskChecksCompleted, TaskDispatched, parse_payload
from orchestra.schemas.report import DeliveryAudit, WorkerReport
from orchestra.schemas.spec import TaskInputs

from support import checks, report, sample_run

MISSION = "M-0001"


def _route(vendor: Vendor = Vendor.CODEX) -> TaskDispatched:
    return TaskDispatched(task="T-0001", vendor=vendor, model="m", effort=None, reason="test")


# ------------------------------------------------------------------ the skill


def test_skill_has_frontmatter_and_an_example_report_that_matches_the_schema() -> None:
    text = skill_text()
    assert text.startswith("---\nname: orchestra-worker\ndescription: ")
    example = re.search(r"```json\n(.*?)```", text, re.DOTALL)
    assert example is not None
    parsed = WorkerReport.model_validate_json(example.group(1))
    # Every schema field appears in the example, so the skill documents the whole report.
    assert set(json.loads(example.group(1))) == set(WorkerReport.model_fields)
    assert parsed.task == "T-0007"
    for section in ("What was tried", "Result", "Why it failed", "Next steps"):
        assert f"## {section}" in text
    assert "orchestra job start" in text and "questions" in text


# ------------------------------------------------------------------ contract and context


@pytest.mark.parametrize("vendor", list(Vendor))
def test_contract_contains_the_required_report_fields_and_rules(vendor: Vendor) -> None:
    contract = render_contract(runnable("T-0001"), _route(vendor))
    assert "orchestra-worker skill" in contract
    example = next(line for line in contract.splitlines() if line.startswith('  {"task"'))
    assert set(json.loads(example)) == {
        name for name, field in WorkerReport.model_fields.items() if field.is_required()
    }
    assert WorkerReport.model_validate_json(example).task == "T-0001"
    assert ".orchestra-task/report.json" in contract and ".orchestra-task/attempt.md" in contract
    assert "For a simple task, skip reading the orchestra-worker skill" in contract
    assert "Do not push, commit, merge" in contract
    assert "delete files outside the worktree" in contract
    assert "Do not change anything else inside .orchestra-task/" in contract
    assert "AGENTS.md at the repository root" in contract and "this contract wins" in contract


def test_context_uses_actual_changes_and_marks_claims_that_did_not_happen() -> None:
    spec = runnable("T-0002").model_copy(update={"inputs": TaskInputs(upstream=("T-0001",))})
    upstream = report("T-0001").model_copy(
        update={
            "files_changed": ("src/a.py", "src/claimed_only.py"),
            "findings": ("The parser ignores empty lines.",),
        }
    )
    audit = audit_delivery(upstream, ["src/a.py", "src/extra.py"])
    context = render_context(spec, {"T-0001": upstream}, {"T-0001": audit})
    assert "Files actually changed upstream (from git):\n- src/a.py\n- src/extra.py" in context
    assert (
        "Reported by the upstream worker but not actually changed:\n- src/claimed_only.py"
        in context
    )
    assert "Findings reported upstream:\n- The parser ignores empty lines." in context
    assert "Changed files reported upstream" not in context


def test_context_without_an_audit_falls_back_to_the_report() -> None:
    spec = runnable("T-0002").model_copy(update={"inputs": TaskInputs(upstream=("T-0001",))})
    upstream = report("T-0001").model_copy(update={"files_changed": ("old.py",)})
    context = render_context(spec, {"T-0001": upstream})
    assert "Changed files reported upstream:\n- old.py" in context


def test_audit_normalizes_paths_and_sorts() -> None:
    claimed = report("T-0001").model_copy(update={"files_changed": ("./src\\b.py", "a.py")})
    audit = audit_delivery(claimed, ["src/b.py", "c.py"])
    assert audit.actual_files == ("c.py", "src/b.py")
    assert audit.unreported == ("c.py",)
    assert audit.not_changed == ("a.py",)
    assert not audit.consistent
    assert audit_delivery(claimed, ["a.py", "src/b.py"]).consistent


# ------------------------------------------------------------------ attempt.md


def test_attempt_log_must_exist_and_have_content(tmp_path: Path) -> None:
    (tmp_path / ".orchestra-task").mkdir()
    with pytest.raises(ValueError, match=r"attempt\.md is missing.*deliver again"):
        check_attempt_log(tmp_path)
    attempt = tmp_path / ".orchestra-task" / "attempt.md"
    attempt.write_text("  \n", encoding="utf-8")
    with pytest.raises(ValueError, match=r"attempt\.md is empty.*deliver again"):
        check_attempt_log(tmp_path)
    attempt.write_text("# Attempt\n", encoding="utf-8")
    check_attempt_log(tmp_path)


def test_prepare_archives_the_previous_attempt(tmp_path: Path) -> None:
    task_dir = tmp_path / ".orchestra-task"
    task_dir.mkdir()
    (task_dir / "attempt.md").write_text("first", encoding="utf-8")
    (task_dir / "report.json").write_text("{}", encoding="utf-8")
    prepare(tmp_path, runnable("T-0001"), _route(), {})
    assert not (task_dir / "attempt.md").exists()
    assert (task_dir / "attempt.previous-1.md").read_text(encoding="utf-8") == "first"
    assert (task_dir / "report.previous-1.json").exists()
    with pytest.raises(ValueError, match="missing"):
        check_attempt_log(tmp_path)


# ------------------------------------------------------------------ old logs and snapshots


def test_old_checks_event_and_old_state_still_load() -> None:
    spec = runnable("T-0001")
    payload = TaskChecksCompleted(checks=checks("T-0001", spec)).model_dump(mode="json")
    del payload["delivery"]  # what a log written before WP2.6 holds
    parsed = parse_payload(EventType.TASK_CHECKS_COMPLETED, payload)
    assert isinstance(parsed, TaskChecksCompleted) and parsed.delivery is None

    state = sample_run().state.model_dump(mode="json")
    for task in state["tasks"].values():
        del task["delivery"]
    restored = KernelState.model_validate(state)
    assert all(record.delivery is None for record in restored.tasks.values())


# ------------------------------------------------------------------ visibility


def _detail(audit: DeliveryAudit | None) -> TaskDetail:
    spec = runnable("T-0001")
    record = TaskRecord.model_validate(
        {
            "spec": spec.model_dump(mode="json"),
            "status": "verified",
            "submitted_seq": 1,
            "delivery": audit.model_dump(mode="json") if audit else None,
        }
    )
    return task_detail(record)


def test_task_detail_and_cli_show_the_difference(capsys: pytest.CaptureFixture[str]) -> None:
    audit = DeliveryAudit(
        actual_files=("a.py", "b.py"), unreported=("b.py",), not_changed=("ghost.py",)
    )
    detail = _detail(audit)
    assert detail.delivery == audit
    assert json.loads(detail.model_dump_json())["delivery"]["unreported"] == ["b.py"]
    _print_task_detail(detail)
    out = capsys.readouterr().out
    assert "漏报" in out and "b.py" in out and "多报" in out and "ghost.py" in out
    _print_task_detail(_detail(DeliveryAudit(actual_files=("a.py",))))
    assert "自述与实际一致" in capsys.readouterr().out
    _print_task_detail(_detail(None))
    assert "改动核对" not in capsys.readouterr().out


# ------------------------------------------------------------------ installation (real git)


def _git(repo: Path, *args: str) -> str:
    executable = shutil.which("git")
    assert executable is not None
    done = subprocess.run(  # noqa: S603
        (executable, *args), cwd=repo, capture_output=True, check=True, text=True, encoding="utf-8"
    )
    return done.stdout


@pytest.fixture
def project(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    monkeypatch.setenv("GIT_CONFIG_NOSYSTEM", "1")
    monkeypatch.setenv("GIT_CONFIG_GLOBAL", str(tmp_path / "test.gitconfig"))
    monkeypatch.setenv("HOME", str(tmp_path))
    monkeypatch.setenv("USERPROFILE", str(tmp_path))
    repo = tmp_path / "project"
    repo.mkdir()
    for args in (
        ("init", "-b", "main"),
        ("config", "user.name", "Test"),
        ("config", "user.email", "test@example.invalid"),
    ):
        _git(repo, *args)
    (repo / "base.txt").write_text("base\n", encoding="utf-8")
    _git(repo, "add", "-A")
    _git(repo, "commit", "-m", "baseline")
    return repo


@pytest.mark.parametrize(
    ("vendor", "directory"),
    [
        (Vendor.CLAUDE, ".claude/skills"),
        (Vendor.CODEX, ".agents/skills"),
        (Vendor.AGY, ".agents/skills"),
    ],
)
async def test_skill_is_installed_hidden_and_never_counted(
    project: Path, tmp_path: Path, vendor: Vendor, directory: str
) -> None:
    assert capabilities_for(vendor).skill_directories[0].strip("/") == directory
    ops = GitOps(project, tmp_path / "w")
    base = await ops.create_integration(MISSION, "main")
    task = await ops.create_task(MISSION, "T-0001")
    installed = await install_worker_skill(ops, task, vendor)
    assert installed is not None and installed == task / directory / WORKER_SKILL
    assert (installed / "SKILL.md").read_text(encoding="utf-8") == skill_text()
    assert _git(task, "status", "--porcelain", "--untracked-files=all") == ""
    assert await ops.changed_files(task, base) == ()
    _git(task, "add", "-A")
    assert _git(task, "diff", "--cached", "--name-only") == ""
    # A real change still shows, and a refresh of our own copy is allowed.
    (task / "work.txt").write_text("w\n", encoding="utf-8")
    assert await install_worker_skill(ops, task, vendor) == installed
    assert await ops.changed_files(task, base) == ("work.txt",)
    # Cleanup of a clean task does not trip over the ignored skill files.
    _git(task, "add", "-A")
    _git(task, "commit", "-m", "work")
    await ops.remove_task(MISSION, "T-0001")
    assert not task.exists()
    merged = await ops.create_task(
        MISSION, "T-0002", start=f"refs/heads/orchestra/{MISSION}/T-0001"
    )
    tree = _git(merged, "ls-tree", "-r", "--name-only", "HEAD")
    assert WORKER_SKILL not in tree and "work.txt" in tree


async def test_an_existing_project_skill_is_not_overwritten(
    project: Path, tmp_path: Path, caplog: pytest.LogCaptureFixture
) -> None:
    own = project / ".claude" / "skills" / WORKER_SKILL
    own.mkdir(parents=True)
    (own / "SKILL.md").write_text("the project's own skill\n", encoding="utf-8")
    _git(project, "add", "-A")
    _git(project, "commit", "-m", "own skill")
    ops = GitOps(project, tmp_path / "w")
    await ops.create_integration(MISSION, "main")
    task = await ops.create_task(MISSION, "T-0001")
    with caplog.at_level("WARNING"):
        assert await install_worker_skill(ops, task, Vendor.CLAUDE) is None
    assert (task / ".claude/skills" / WORKER_SKILL / "SKILL.md").read_text(
        encoding="utf-8"
    ) == "the project's own skill\n"
    assert "already has its own orchestra-worker skill" in caplog.text
    assert _git(task, "status", "--porcelain") == ""
