"""T-072: the system report of a verified order names the by-products the kernel dropped."""

from orchestra.kernel.chat import describe_source
from orchestra.kernel.reducers.state import TaskStatus
from orchestra.schemas.events import Event, KernelActor
from orchestra.schemas.payloads import TaskVerified, typed_draft
from orchestra.schemas.report import DeliveryAudit

from support import Run, task_spec


def test_a_verified_report_names_the_files_the_kernel_dropped() -> None:
    run = Run()
    run.mission()
    run.submit(task_spec("T-0001"))
    run.drive("T-0001", TaskStatus.VERIFIED)
    record = run.state.tasks["T-0001"]
    audit = DeliveryAudit(discarded=("out.csv",))
    state = run.state.model_copy(
        update={"tasks": {"T-0001": record.model_copy(update={"delivery": audit})}}
    )
    draft = typed_draft(TaskVerified(task="T-0001"), actor=KernelActor(), mission="M-0001")
    event = Event.commit(draft, seq=99, id="01M9HHCVG266HGCVWY5Q342Q01", ts=run.events[-1].ts)
    described = describe_source(event, state)
    assert described is not None and "out.csv" in described[1]
    plain = describe_source(event, run.state)
    assert plain is not None and "out.csv" not in plain[1]
