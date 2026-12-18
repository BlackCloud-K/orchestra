"""Background jobs started by tasks (TSK-11, architecture.md 3.15)."""

from orchestra.kernel.reducers.context import Ctx, get_task, need_mission_id
from orchestra.kernel.reducers.errors import InvalidEventError, RejectCode
from orchestra.kernel.reducers.state import JobState, JobStatus, KernelState
from orchestra.kernel.reducers.tasks import step
from orchestra.schemas.common import JobId
from orchestra.schemas.payloads import JobFinished, JobReattached, JobStarted


def _put(state: KernelState, job_id: JobId, job: JobState) -> KernelState:
    return state.model_copy(update={"jobs": {**state.jobs, job_id: job}})


def _running_job(state: KernelState, ctx: Ctx, job_id: JobId) -> JobState:
    mission_id = need_mission_id(ctx)
    job = state.jobs.get(job_id)
    if job is None or job.mission != mission_id:
        raise InvalidEventError(
            RejectCode.UNKNOWN_OBJECT,
            f"job {job_id} does not exist in mission {mission_id}",
            "Check the job id",
        )
    if job.status is not JobStatus.RUNNING:
        raise InvalidEventError(
            RejectCode.ILLEGAL_TRANSITION,
            f"job {job_id} already finished with exit code {job.exit_code}",
            "Start a new job to run the command again",
        )
    return job


def started(state: KernelState, ctx: Ctx, p: JobStarted) -> KernelState:
    if p.job in state.jobs:
        raise InvalidEventError(
            RejectCode.DUPLICATE, f"job {p.job} already exists", "Use a new job id"
        )
    task = get_task(state, ctx, p.task)
    step(p.task, task, "job.started")
    job = JobState(
        mission=task.spec.mission,
        task=p.task,
        name=p.name,
        cmd=p.cmd,
        log_path=p.log_path,
        cwd=p.cwd,
        pid=p.pid,
    )
    return _put(state, p.job, job)


def finished(state: KernelState, ctx: Ctx, p: JobFinished) -> KernelState:
    job = _running_job(state, ctx, p.job)
    return _put(
        state,
        p.job,
        job.model_copy(update={"status": JobStatus.FINISHED, "exit_code": p.exit_code}),
    )


def reattached(state: KernelState, ctx: Ctx, p: JobReattached) -> KernelState:
    job = _running_job(state, ctx, p.job)
    return _put(state, p.job, job.model_copy(update={"pid": p.pid}))
