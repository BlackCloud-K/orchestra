"""T-093: random personal-request histories keep the state machine and replay identically."""

from datetime import UTC, datetime

from hypothesis import given, settings
from hypothesis import strategies as st

from orchestra.kernel.reducers import InvalidEventError, check, initial_state, reduce
from orchestra.kernel.reducers.state import KernelState
from orchestra.schemas.common import Vendor
from orchestra.schemas.events import Actor, Event, KernelActor, UserActor
from orchestra.schemas.payloads import (
    AcceptedAsk,
    AskAccepted,
    AskCancelRequested,
    AskFinished,
    AskProgress,
    AskStarted,
    Payload,
    typed_draft,
)
from orchestra.schemas.personal import TERMINAL_ASK_STATUSES, AskSource, AskStatus

from support import commit

AT = datetime(2026, 12, 12, tzinfo=UTC)
MCP = UserActor(entry="mcp")
KERNEL = KernelActor()
SOURCE = AskSource(entry="mcp", vendor=Vendor.CODEX, session="s")
IDS = ("Q-1", "Q-2", "Q-3")
ORDER = {
    AskStatus.QUEUED: 0,
    AskStatus.RUNNING: 1,
    **dict.fromkeys(TERMINAL_ASK_STATUSES, 2),
}

STEP = st.tuples(
    st.sampled_from(["accept", "start", "progress", "cancel", "finish"]),
    st.sampled_from(IDS),
    st.sampled_from(sorted(TERMINAL_ASK_STATUSES)),
    st.integers(min_value=0, max_value=50),
)


def payload_for(step: tuple[str, str, AskStatus, int]) -> tuple[Payload, Actor]:
    kind, ask_id, status, number = step
    match kind:
        case "accept":
            item = AcceptedAsk(id=ask_id, target=Vendor.CODEX)
            key = f"k-{number % 4}"
            return (
                AskAccepted(
                    request_key=key, source=SOURCE, input_hash="0" * 64, items=(item,), at=AT
                ),
                MCP,
            )
        case "start":
            return AskStarted(id=ask_id, at=AT), KERNEL
        case "progress":
            return AskProgress(id=ask_id, chars=number, pid=number + 1, pid_token=number), KERNEL
        case "cancel":
            return AskCancelRequested(id=ask_id, source=SOURCE), MCP
        case _:
            return AskFinished(id=ask_id, status=status, answer_chars=number, at=AT), KERNEL


def check_step(prev: KernelState, new: KernelState) -> None:
    for ask_id, before in prev.asks.items():
        after = new.asks[ask_id]
        assert ORDER[after.status] >= ORDER[before.status]
        if before.status in TERMINAL_ASK_STATUSES:
            assert after == before  # the final status is published once and never changes
        assert after.chars >= before.chars
    for batch in new.ask_keys.values():
        assert all(ask_id in new.asks for ask_id in batch.ids)


@settings(max_examples=150, deadline=None)
@given(st.lists(STEP, max_size=40))
def test_random_ask_histories_keep_the_state_machine(
    steps: list[tuple[str, str, AskStatus, int]],
) -> None:
    state = initial_state()
    events: list[Event] = []
    for step in steps:
        payload, actor = payload_for(step)
        draft = typed_draft(payload, actor=actor)
        try:
            new = check(state, draft)
        except InvalidEventError as error:
            assert error.reason and error.hint
            continue
        check_step(state, new)
        event = commit(draft, state.seq + 1)
        events.append(event)
        state = new
    replayed = initial_state()
    for event in events:
        replayed = reduce(replayed, event)
    assert replayed == state
