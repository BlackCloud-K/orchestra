"""T-093: the reducer rules of the personal requests (state machine, keys, ownership of events)."""

from collections.abc import Callable
from datetime import UTC, datetime

import pytest

from orchestra.kernel.reducers.asks import key_of
from orchestra.kernel.reducers.errors import RejectCode
from orchestra.kernel.reducers.state import KernelState
from orchestra.schemas.common import Vendor
from orchestra.schemas.events import UserActor
from orchestra.schemas.payloads import (
    AcceptedAsk,
    AskAccepted,
    AskCancelRequested,
    AskFinished,
    AskProgress,
    AskStarted,
)
from orchestra.schemas.personal import AskSource, AskStatus, DeniedAction, ModelReport

from support import KERNEL, Run

AT = datetime(2026, 12, 12, 9, 0, tzinfo=UTC)
MCP = UserActor(entry="mcp")
SOURCE = AskSource(entry="mcp", vendor=Vendor.CLAUDE, session="s-1")
HASH = "a" * 64


def accepted(*ids: str, key: str = "k-1", source: AskSource = SOURCE) -> AskAccepted:
    targets = (Vendor.CODEX, Vendor.AGY)
    return AskAccepted(
        request_key=key,
        source=source,
        input_hash=HASH,
        items=tuple(
            AcceptedAsk(id=i, target=t, model=ModelReport(requested="m"), prompt_chars=5)
            for i, t in zip(ids or ("Q-1",), targets, strict=False)
        ),
        at=AT,
    )


def finished(ask_id: str = "Q-1", status: AskStatus = AskStatus.SUCCEEDED) -> AskFinished:
    return AskFinished(id=ask_id, status=status, observed_model="gpt-x", answer_chars=3, at=AT)


def running() -> Run:
    run = Run()
    run.do(accepted(), actor=MCP, mission=None)
    run.do(AskStarted(id="Q-1", at=AT), actor=KERNEL, mission=None)
    return run


def test_an_accepted_request_is_queued_with_its_key() -> None:
    run = Run()
    state = run.do(accepted("Q-1", "Q-2"), actor=MCP, mission=None)
    assert [r.status for r in state.asks.values()] == [AskStatus.QUEUED, AskStatus.QUEUED]
    assert state.asks["Q-2"].target is Vendor.AGY
    batch = state.ask_keys[key_of(SOURCE.key_scope(), "k-1")]
    assert batch.ids == ("Q-1", "Q-2")
    assert batch.input_hash == HASH


def test_the_same_key_of_the_same_source_is_refused_but_another_source_may_use_it() -> None:
    run = Run()
    run.do(accepted("Q-1"), actor=MCP, mission=None)
    error = run.reject(accepted("Q-2"), actor=MCP, mission=None)
    assert error.code is RejectCode.DUPLICATE
    other = AskSource(entry="mcp", vendor=Vendor.CLAUDE, session="s-2")
    run.do(accepted("Q-2", source=other), actor=MCP, mission=None)
    assert set(run.state.asks) == {"Q-1", "Q-2"}


def test_a_used_id_or_a_foreign_entry_is_refused() -> None:
    run = Run()
    run.do(accepted("Q-1"), actor=MCP, mission=None)
    assert run.reject(accepted("Q-1", key="k-2"), actor=MCP, mission=None).code is (
        RejectCode.DUPLICATE
    )
    cli = UserActor(entry="cli")
    assert run.reject(accepted("Q-2", key="k-3"), actor=cli, mission=None).code is (
        RejectCode.NOT_AUTHORIZED
    )
    assert run.reject(accepted("Q-2", key="k-3"), actor=KERNEL, mission=None).code is (
        RejectCode.NOT_AUTHORIZED
    )


def test_ask_events_carry_no_mission() -> None:
    run = Run()
    assert run.reject(accepted(), actor=MCP).code is RejectCode.INVALID_PAYLOAD


def test_the_happy_path_ends_once() -> None:
    run = running()
    run.do(
        AskProgress(id="Q-1", session="th-1", pid=42, pid_token=7, chars=10, steps=2),
        actor=KERNEL,
        mission=None,
    )
    run.do(AskProgress(id="Q-1", chars=4), actor=KERNEL, mission=None)
    record = run.state.asks["Q-1"]
    assert (record.session, record.pid, record.pid_token, record.chars) == ("th-1", 42, 7, 10)
    state = run.do(finished(), actor=KERNEL, mission=None)
    record = state.asks["Q-1"]
    assert record.status is AskStatus.SUCCEEDED
    assert record.model == ModelReport(requested="m", observed="gpt-x")
    assert record.finished_at == AT
    error = run.reject(finished(status=AskStatus.FAILED), actor=KERNEL, mission=None)
    assert error.code is RejectCode.ILLEGAL_TRANSITION


def test_denials_are_kept_apart_from_the_status() -> None:
    run = running()
    denied = (DeniedAction(action="shell command", reason="permission prompts are off"),)
    payload = AskFinished(id="Q-1", status=AskStatus.SUCCEEDED, denied=denied, at=AT)
    state = run.do(payload, actor=KERNEL, mission=None)
    assert state.asks["Q-1"].status is AskStatus.SUCCEEDED
    assert state.asks["Q-1"].denied == denied


def test_only_the_kernel_starts_progresses_and_ends_a_request() -> None:
    run = Run()
    run.do(accepted(), actor=MCP, mission=None)
    for payload in (AskStarted(id="Q-1", at=AT), finished(status=AskStatus.CANCELLED)):
        assert run.reject(payload, actor=MCP, mission=None).code is RejectCode.NOT_AUTHORIZED


def test_a_request_is_started_once_and_progress_needs_it_running() -> None:
    run = Run()
    run.do(accepted(), actor=MCP, mission=None)
    progress = AskProgress(id="Q-1", chars=1)
    assert run.reject(progress, actor=KERNEL, mission=None).code is RejectCode.ILLEGAL_TRANSITION
    run.do(AskStarted(id="Q-1", at=AT), actor=KERNEL, mission=None)
    again = AskStarted(id="Q-1", at=AT)
    assert run.reject(again, actor=KERNEL, mission=None).code is RejectCode.ILLEGAL_TRANSITION


@pytest.mark.parametrize("status", [AskStatus.CANCELLED, AskStatus.FAILED])
def test_a_queued_request_may_end_as_cancelled_or_failed(status: AskStatus) -> None:
    run = Run()
    run.do(accepted(), actor=MCP, mission=None)
    state = run.do(finished(status=status), actor=KERNEL, mission=None)
    assert state.asks["Q-1"].status is status
    assert state.asks["Q-1"].started_at is None


@pytest.mark.parametrize("status", [AskStatus.SUCCEEDED, AskStatus.PARTIAL, AskStatus.INTERRUPTED])
def test_a_queued_request_cannot_claim_a_result(status: AskStatus) -> None:
    run = Run()
    run.do(accepted(), actor=MCP, mission=None)
    error = run.reject(finished(status=status), actor=KERNEL, mission=None)
    assert error.code is RejectCode.ILLEGAL_TRANSITION


def test_a_stop_is_asked_once_while_running_by_the_asking_entry() -> None:
    run = running()
    cancel = AskCancelRequested(id="Q-1", source=SOURCE)
    assert run.reject(cancel, actor=KERNEL, mission=None).code is RejectCode.NOT_AUTHORIZED
    state = run.do(cancel, actor=MCP, mission=None)
    assert state.asks["Q-1"].cancel_requested
    assert state.asks["Q-1"].status is AskStatus.RUNNING
    assert run.reject(cancel, actor=MCP, mission=None).code is RejectCode.ILLEGAL_TRANSITION


def test_unknown_ids_and_non_final_endings_are_refused() -> None:
    run = Run()
    error = run.reject(AskStarted(id="Q-9", at=AT), actor=KERNEL, mission=None)
    assert error.code is RejectCode.UNKNOWN_OBJECT
    with pytest.raises(ValueError, match="final status"):
        AskFinished(id="Q-1", status=AskStatus.RUNNING, at=AT)


def test_an_older_snapshot_has_no_requests() -> None:
    data = Run().state.model_dump(mode="json")
    del data["asks"]
    del data["ask_keys"]
    state = KernelState.model_validate(data)
    assert state.asks == {}
    assert state.ask_keys == {}


# -- continuations of a session (T-106)


def continued(ask_id: str, original: str, *, key: str) -> AskAccepted:
    item = AcceptedAsk(id=ask_id, target=Vendor.CODEX, continue_from=original, prompt_chars=5)
    return AskAccepted(request_key=key, source=SOURCE, input_hash=HASH, items=(item,), at=AT)


def ended_in_session(session: str = "th-1", status: AskStatus = AskStatus.SUCCEEDED) -> Run:
    run = running()
    run.do(AskProgress(id="Q-1", session=session), actor=KERNEL, mission=None)
    run.do(finished(status=status), actor=KERNEL, mission=None)
    return run


def test_a_continuation_joins_the_session_of_its_request_at_once() -> None:
    run = ended_in_session()
    state = run.do(continued("Q-2", "Q-1", key="k-2"), actor=MCP, mission=None)
    record = state.asks["Q-2"]
    assert record.continue_from == "Q-1"
    assert record.session == "th-1"  # busy from acceptance: no second continuation slips in
    assert record.status is AskStatus.QUEUED
    busy = run.reject(continued("Q-3", "Q-1", key="k-3"), actor=MCP, mission=None)
    assert busy.code is RejectCode.ILLEGAL_TRANSITION
    run.do(AskStarted(id="Q-2", at=AT), actor=KERNEL, mission=None)
    run.do(finished("Q-2"), actor=KERNEL, mission=None)
    old = run.reject(continued("Q-3", "Q-1", key="k-3"), actor=MCP, mission=None)
    assert old.code is RejectCode.ILLEGAL_TRANSITION
    assert "Q-2" in str(old)
    run.do(continued("Q-3", "Q-2", key="k-3"), actor=MCP, mission=None)


@pytest.mark.parametrize(
    ("make", "words"),
    [
        (Run, "does not exist"),
        (running, "running"),
        (lambda: ended_in_session(status=AskStatus.INTERRUPTED), "interrupted"),
    ],
    ids=["unknown", "running", "interrupted"],
)
def test_a_continuation_of_an_unready_request_is_refused(
    make: Callable[[], Run], words: str
) -> None:
    error = make().reject(continued("Q-2", "Q-1", key="k-2"), actor=MCP, mission=None)
    assert error.code in (RejectCode.ILLEGAL_TRANSITION, RejectCode.UNKNOWN_OBJECT)
    assert words in str(error)


def test_a_continuation_is_one_request_of_the_same_vendor() -> None:
    run = ended_in_session()
    other = AcceptedAsk(id="Q-2", target=Vendor.AGY, continue_from="Q-1")
    payload = AskAccepted(request_key="k-2", source=SOURCE, input_hash=HASH, items=(other,), at=AT)
    assert run.reject(payload, actor=MCP, mission=None).code is RejectCode.ILLEGAL_TRANSITION
    two = (*continued("Q-2", "Q-1", key="k-2").items, AcceptedAsk(id="Q-3", target=Vendor.AGY))
    batch = AskAccepted(request_key="k-2", source=SOURCE, input_hash=HASH, items=two, at=AT)
    assert run.reject(batch, actor=MCP, mission=None).code is RejectCode.INVALID_PAYLOAD


def test_an_older_log_without_continuations_replays_unchanged() -> None:
    event = accepted().model_dump(mode="json")
    for item in event["items"]:
        item.pop("continue_from")
    replayed = AskAccepted.model_validate(event)
    assert replayed == accepted()
    state = ended_in_session().state
    data = state.model_dump(mode="json")
    for record in data["asks"].values():
        record.pop("continue_from")
    assert KernelState.model_validate(data) == state
    denied = DeniedAction.model_validate({"action": "x"})
    assert denied.kind is None
