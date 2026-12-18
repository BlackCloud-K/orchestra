"""Helpers of the unattended-run tests that go through the HTTP interface (T-060).

The effect runner is what turns an approved plan into a started run and submitted work orders;
a kernel opened without one needs :func:`advance_plan` to do the same, with the same pure
function the runner calls."""

from typing import Any

from orchestra.kernel.config import LoadedConfigs
from orchestra.kernel.core import Kernel
from orchestra.kernel.plan_flow import plan_steps
from orchestra.schemas.spec import TaskSubmission

from support import task_spec


def draft(title: str = "work", **extra: Any) -> dict[str, Any]:
    """A plan draft as the tool sends it: the fields of ``task_dispatch``, no id."""
    spec = task_spec("T-0001").model_dump(mode="json", exclude={"id", "branch"})
    spec["title"] = title
    spec.update(extra)
    TaskSubmission.model_validate(spec)  # a draft the kernel would accept
    return spec


def submission(title: str = "work", mission: str = "M-0001") -> TaskSubmission:
    return TaskSubmission.model_validate(draft(title, mission=mission))


async def advance_plan(kernel: Kernel, configs: LoadedConfigs) -> int:
    """Commit the plan's next steps until there is none; returns how many were written."""
    written = 0
    while steps := plan_steps(kernel.state, configs, kernel.clock.now()):
        await kernel.emit(steps[0])
        written += 1
    return written
