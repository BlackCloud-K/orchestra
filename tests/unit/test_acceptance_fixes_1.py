"""T-066: fixes from the first v1 acceptance round (INT-02, TSK-11, CON-11)."""

import os
from datetime import UTC, datetime
from importlib.resources import files
from pathlib import Path

import pytest

from effects_support import load_policy, runnable
from orchestra.client import KernelClient, KernelNotRunningError
from orchestra.kernel.config import PROJECT_ENV, LoadedConfigs, kernel_info_path
from orchestra.kernel.context import render_contract, triggering_jobs
from orchestra.kernel.reducers.state import (
    DecisionState,
    DecisionVersion,
    JobState,
    JobStatus,
    KernelState,
    TaskRecord,
    TaskStatus,
)
from orchestra.kernel.scheduler import schedule
from orchestra.kernel.wait_estimate import estimate_wait
from orchestra.schemas.api import KernelInfo
from orchestra.schemas.common import Vendor
from orchestra.schemas.events import EventType
from orchestra.schemas.payloads import TaskDeferred, TaskDispatched
from orchestra.schemas.spec import DecisionRef, OnJobDone

from support import Run, decision

NOW = datetime(2026, 12, 10, 9, 0, tzinfo=UTC)
HOST, FOLLOW = "T-0005", "T-0006"


def _state(tmp_path: Path, **tasks: TaskRecord) -> tuple[KernelState, LoadedConfigs]:
    config = load_policy(tmp_path)
    run = Run()
    run.mission()
    return run.state.model_copy(update={"tasks": dict(tasks)}), config


# ---------------------------------------------------------------- INT-02: let finish, then ask


def _superseded_state(tmp_path: Path, *, attempts: int) -> tuple[KernelState, LoadedConfigs]:
    ref = DecisionRef(id="D-0001", version=1)
    spec = runnable("T-0003").model_copy(update={"from_decision": ref})
    state, config = _state(
        tmp_path,
        **{
            "T-0003": TaskRecord(
                spec=spec,
                status=TaskStatus.READY,
                submitted_seq=3,
                superseded=True,
                attempts=attempts,
            )
        },
    )
    old = DecisionVersion(record=decision(), superseded_by=DecisionRef(id="D-0001", version=2))
    return state.model_copy(update={"decisions": {"D-0001": DecisionState(versions=(old,))}}), (
        config
    )


def test_a_task_let_finish_is_dispatched_again_after_its_decision_went(tmp_path: Path) -> None:
    state, config = _superseded_state(tmp_path, attempts=1)
    (draft,) = schedule(state, config)
    assert draft.type is EventType.TASK_DISPATCHED


def test_a_superseded_task_that_never_ran_is_held_with_a_reason(tmp_path: Path) -> None:
    state, config = _superseded_state(tmp_path, attempts=0)
    (draft,) = schedule(state, config)
    reason = TaskDeferred.model_validate(draft.payload).reason
    assert "superseded" in reason and "Cancel" in reason


def test_the_wait_estimate_names_why_a_ready_task_does_not_start(tmp_path: Path) -> None:
    state, _ = _state(
        tmp_path,
        **{
            "T-0003": TaskRecord(
                spec=runnable("T-0003"),
                status=TaskStatus.READY,
                submitted_seq=3,
                deferred_reason="Its source decision D-0001 v1 is no longer active.",
            )
        },
    )
    estimate = estimate_wait(state, NOW, None)
    assert estimate.held == 1 and estimate.queued == 0 and estimate.minutes_left is None
    assert "T-0003" in estimate.text and "no longer active" in estimate.text
    assert "预计" not in estimate.text


# ---------------------------------------------------------------- TSK-11: host without a job


def _hosted(tmp_path: Path, host_status: TaskStatus) -> tuple[KernelState, LoadedConfigs]:
    host = runnable(HOST).model_copy(
        update={"on_job_done": OnJobDone(action="dispatch", task=FOLLOW)}
    )
    return _state(
        tmp_path,
        **{
            HOST: TaskRecord(spec=host, status=host_status, submitted_seq=5),
            FOLLOW: TaskRecord(spec=runnable(FOLLOW), status=TaskStatus.READY, submitted_seq=6),
        },
    )


@pytest.mark.parametrize("status", [TaskStatus.FAILED, TaskStatus.CANCELLED])
def test_a_follow_up_is_held_when_its_host_ended_without_a_job(
    tmp_path: Path, status: TaskStatus
) -> None:
    state, config = _hosted(tmp_path, status)
    (draft,) = schedule(state, config)
    reason = TaskDeferred.model_validate(draft.payload).reason
    assert HOST in reason and "without starting a background job" in reason
    assert f"Cancel {FOLLOW}" in reason


def test_a_follow_up_still_runs_when_its_verified_host_started_no_job(tmp_path: Path) -> None:
    """The host passed its checks and chose not to start a job: nothing is waited for."""
    state, config = _hosted(tmp_path, TaskStatus.VERIFIED)
    drafts = [d for d in schedule(state, config) if d.payload["task"] == FOLLOW]
    assert [d.type for d in drafts] == [EventType.TASK_DISPATCHED]
    assert TaskDispatched.model_validate(drafts[0].payload).task == FOLLOW


# ---------------------------------------------------------------- job output for the follow-up


def test_the_follow_up_contract_names_the_job_and_where_its_output_is(tmp_path: Path) -> None:
    state, _ = _hosted(tmp_path, TaskStatus.FAILED)
    job = JobState(
        mission="M-0001",
        task=HOST,
        name="sim",
        cmd="python sim.py --n 5",
        log_path="C:/p/jobs/J-0003/output.log",
        cwd="C:/w/T-0005",
        status=JobStatus.FINISHED,
        exit_code=2,
    )
    state = state.model_copy(update={"jobs": {"J-0003": job}})
    jobs = triggering_jobs(state, FOLLOW)
    assert [jid for jid, _ in jobs] == ["J-0003"] and triggering_jobs(state, HOST) == ()
    route = TaskDispatched(task=FOLLOW, vendor=Vendor.CODEX, model="m", effort=None, reason="r")
    contract = render_contract(state.tasks[FOLLOW].spec, route, jobs)
    for text in ("J-0003", "python sim.py --n 5", "Exit code: 2", "output.log", "C:/w/T-0005"):
        assert text in contract
    assert "read-only" in contract
    assert "Background job output" not in render_contract(state.tasks[FOLLOW].spec, route)


# ---------------------------------------------------------------- CON-11: finding the kernel

TS = datetime(2026, 12, 9, 12, 0, tzinfo=UTC)


def _register(config_dir: Path, project: Path, *, port: int, pid: int) -> Path:
    project.mkdir(exist_ok=True)
    info = KernelInfo(port=port, pid=pid, project=str(project.resolve()), started_at=TS)
    path = kernel_info_path(config_dir, project)
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(info.model_dump_json(), encoding="utf-8")
    return path


@pytest.fixture
def config_dir(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    cfg = tmp_path / "cfg"
    cfg.mkdir()
    (cfg / "token").write_text("tok", encoding="utf-8")
    monkeypatch.delenv(PROJECT_ENV, raising=False)
    return cfg


def _dead(monkeypatch: pytest.MonkeyPatch, *dead: int) -> None:
    def alive(pid: int) -> bool:
        return pid not in dead

    monkeypatch.setattr("orchestra.client.is_pid_alive", alive)


def test_a_dead_registration_is_skipped_and_the_live_one_is_chosen(
    tmp_path: Path, config_dir: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    stale = _register(config_dir, tmp_path / "old", port=41001, pid=4001)
    _register(config_dir, tmp_path / "live", port=41002, pid=4002)
    _dead(monkeypatch, 4001)
    with KernelClient.from_config_dir(config_dir, cwd=tmp_path) as client:
        assert client.base_url == "http://127.0.0.1:41002"
    assert stale.is_file()  # only skipped, never deleted


def test_when_every_registered_kernel_has_exited_the_error_says_so(
    tmp_path: Path, config_dir: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _register(config_dir, tmp_path / "old", port=41001, pid=4001)
    _dead(monkeypatch, 4001)
    with pytest.raises(KernelNotRunningError) as caught:
        KernelClient.from_config_dir(config_dir, cwd=tmp_path)
    assert "已退出" in caught.value.reason and "orchestra serve" in caught.value.hint


def test_the_project_environment_variable_picks_the_kernel_outside_any_project(
    tmp_path: Path, config_dir: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    mine, other = tmp_path / "mine", tmp_path / "other"
    _register(config_dir, other, port=41001, pid=os.getpid())
    _register(config_dir, mine, port=41002, pid=os.getpid())
    elsewhere = tmp_path / "wt"
    elsewhere.mkdir()  # no .orchestra here, like a work order's worktree
    with pytest.raises(KernelNotRunningError, match="多个内核"):
        KernelClient.from_config_dir(config_dir, cwd=elsewhere)
    monkeypatch.setenv(PROJECT_ENV, str(mine))
    with KernelClient.from_config_dir(config_dir, cwd=elsewhere) as client:
        assert client.base_url == "http://127.0.0.1:41002"
    explicit = KernelClient.from_config_dir(config_dir, project=other, cwd=elsewhere)
    with explicit as client:  # an explicit project still wins over the variable
        assert client.base_url == "http://127.0.0.1:41001"


def test_the_commander_skill_keeps_its_hands_off_the_kernel_config_and_token() -> None:
    skill = files("orchestra.defaults").joinpath("skills/orchestra-commander/SKILL.md")
    text = " ".join(skill.read_text(encoding="utf-8").split())
    assert "Never read, copy, edit or rename anything in the Orchestra config directory" in text
    assert "token file" in text and "tell the user what you saw" in text
