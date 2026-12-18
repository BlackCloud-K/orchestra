"""``:retry`` and ``:review`` through the real service, client and CLI (TSK-10, REV-02)."""

import json
from datetime import timedelta

import pytest
from typer.testing import CliRunner

from effects_support import runnable
from orchestra.cli.main import app
from orchestra.client import KernelApiError
from orchestra.drivers.fake import Crash, Hang
from orchestra.kernel.reducers.state import TaskStatus
from orchestra.schemas.events import Event, EventType
from orchestra.schemas.spec import ReviewPolicy
from scenario_support import KernelHarness

T1 = "T-0001"
runner = CliRunner()


def cli(harness: KernelHarness, *args: str) -> tuple[int, str]:
    result = runner.invoke(app, [*args, "--config-dir", str(harness.layout.config)])
    return result.exit_code, result.output


def test_a_crashed_task_is_retried_with_a_reason_through_the_client(
    harness: KernelHarness,
) -> None:
    harness.start()
    harness.prepare_mission()
    harness.script(T1, Crash())
    harness.submit(runnable(T1))
    harness.wait_status(T1, TaskStatus.INTERRUPTED)

    receipt = harness.client.retry_task(T1, "the first run crashed; keep it small")
    assert receipt.type is EventType.TASK_READY
    harness.wait_status(T1, TaskStatus.VERIFIED, tolerate=frozenset({TaskStatus.INTERRUPTED}))

    (ready,) = harness.events_of(EventType.TASK_READY, T1)
    assert ready.payload["retry"] == "user"
    assert ready.payload["reason"] == "the first run crashed; keep it small"
    assert ready.actor.kind == "user"
    context = harness.task_worktree(T1) / ".orchestra-task" / "context.md"
    assert "keep it small" in context.read_text(encoding="utf-8")


def test_a_retry_that_does_not_apply_is_refused_with_a_reason_and_a_next_step(
    harness: KernelHarness,
) -> None:
    harness.start()
    harness.prepare_mission()
    harness.submit(runnable(T1).model_copy(update={"review": ReviewPolicy.NONE}))
    harness.wait_status(T1, TaskStatus.VERIFIED)

    with pytest.raises(KernelApiError) as raised:
        harness.client.retry_task(T1)
    error = raised.value.error
    assert raised.value.status_code == 409
    assert "only interrupted or failed" in error.reason and error.hint
    assert harness.events_of(EventType.COMMAND_REJECTED)

    code, output = cli(harness, "task", "retry", T1, "--reason", "again")
    assert code == 1 and "建议:" in output and "only interrupted or failed" in output
    code, output = cli(harness, "task", "retry", "T-9999")
    assert code == 1 and "does not exist" in output


def test_the_cli_retries_and_asks_for_a_review(harness: KernelHarness) -> None:
    harness.start()
    harness.prepare_mission()
    harness.script(T1, Crash())
    harness.submit(runnable(T1).model_copy(update={"review": ReviewPolicy.NONE}))
    harness.wait_status(T1, TaskStatus.INTERRUPTED)

    code, output = cli(harness, "task", "retry", T1, "--reason", "once more", "--json")
    assert code == 0 and json.loads(output)["type"] == "task.ready"
    harness.wait_status(T1, TaskStatus.VERIFIED, tolerate=frozenset({TaskStatus.INTERRUPTED}))

    # T-063: a verified task may be reviewed on request; the review is advice only.
    code, output = cli(harness, "task", "review", T1, "--vendor", "codex", "--json")
    assert code == 0 and json.loads(output)["type"] == "review.requested"
    (requested,) = harness.events_of(EventType.REVIEW_REQUESTED)
    assert requested.payload["vendor"] == "codex"
    harness.wait_status("T-0002", TaskStatus.VERIFIED)
    assert harness.client.get_task(T1).summary.status == TaskStatus.VERIFIED

    code, output = cli(harness, "task", "review", "T-9999")
    assert code == 1 and "does not exist" in output


def test_a_stalled_task_ends_interrupted_through_the_real_service(
    harness: KernelHarness,
) -> None:
    harness.start()
    harness.prepare_mission()
    harness.script(T1, Hang())
    harness.submit(runnable(T1))
    harness.wait_status(T1, TaskStatus.RUNNING)

    def stalls(fired: tuple[Event, ...]) -> list[Event]:
        return [e for e in fired if str(e.payload.get("name", "")).startswith("task-stall:")]

    assert stalls(harness.advance_and_fire(timedelta(minutes=14))) == []
    assert len(stalls(harness.advance_and_fire(timedelta(minutes=2)))) == 1
    harness.wait_status(T1, TaskStatus.INTERRUPTED)
    (interrupted,) = harness.events_of(EventType.TASK_INTERRUPTED, T1)
    assert interrupted.payload["reason"] == "stalled"
    assert harness.task_worktree(T1).is_dir()


def test_a_retry_keeps_its_tier_unless_escalation_is_asked_for(harness: KernelHarness) -> None:
    """T-072: the receipt says what the next attempt will run on; no climb by itself."""
    harness.start()
    harness.prepare_mission()
    harness.script(T1, Crash(), Crash(), Crash())
    harness.submit(runnable(T1))
    harness.wait_status(T1, TaskStatus.INTERRUPTED)

    plain = harness.client.retry_task(T1, "again")
    assert not plain.escalated
    assert "No escalation was asked for" in plain.next_route
    harness.wait_events(EventType.TASK_INTERRUPTED, 2)
    harness.wait_status(T1, TaskStatus.INTERRUPTED)

    asked = harness.client.retry_task(T1, "weak model", escalate=True)
    assert asked.escalated and "Escalated one rung" in asked.next_route
    harness.wait_events(EventType.TASK_DISPATCHED, 3)
    first, second, third = harness.events_of(EventType.TASK_DISPATCHED, T1)[:3]
    assert (first.payload["model"], first.payload["effort"]) == (
        second.payload["model"],
        second.payload["effort"],
    )
    assert (third.payload["model"], third.payload["effort"]) != (
        second.payload["model"],
        second.payload["effort"],
    )
    assert "escalated_by_commander" in str(third.payload["reason"])
