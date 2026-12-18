from datetime import UTC, datetime

import pytest
from pydantic import TypeAdapter, ValidationError

from orchestra.schemas.common import Vendor
from orchestra.schemas.events import (
    Actor,
    BrainActor,
    Event,
    EventDraft,
    EventType,
    KernelActor,
    UserActor,
    WorkerActor,
)

TS = datetime(2026, 12, 7, 21, 3, 11, tzinfo=UTC)
EID = "01JF8Q6Z3H4K9W2M7N5P0R1S2T"


def committed(draft: EventDraft) -> Event:
    return Event.commit(draft, seq=1, id=EID, ts=TS)


def test_commit_copies_every_draft_field() -> None:
    draft = EventDraft(
        type=EventType.TASK_DISPATCHED,
        actor=BrainActor(vendor=Vendor.CLAUDE, session="s1", seat="M-0001"),
        mission="M-0001",
        branch="B-01",
        causation=EID,
        payload={"task": "T-0001", "nested": {"a": [1, None, "x"]}},
    )
    event = committed(draft)
    assert event.model_dump(exclude={"v", "seq", "id", "ts"}) == draft.model_dump()
    assert (event.v, event.seq, event.id, event.ts) == (1, 1, EID, TS)


def test_json_round_trip_preserves_none_inside_payload() -> None:
    event = committed(
        EventDraft(type=EventType.TIMER_FIRED, actor=KernelActor(), payload={"x": None})
    )
    assert Event.model_validate_json(event.model_dump_json()) == event


@pytest.mark.parametrize(
    "actor",
    [
        UserActor(entry="console"),
        BrainActor(vendor=Vendor.AGY, session="conv-1"),
        WorkerActor(task="T-0042"),
        KernelActor(),
    ],
)
def test_actor_discriminator_round_trips(actor: Actor) -> None:
    adapter: TypeAdapter[Actor] = TypeAdapter(Actor)
    assert adapter.validate_json(adapter.dump_json(actor)) == actor


def test_unknown_fields_are_rejected() -> None:
    with pytest.raises(ValidationError):
        EventDraft.model_validate({"type": "timer.fired", "actor": {"kind": "kernel"}, "extra": 1})


def test_unknown_event_type_is_rejected() -> None:
    with pytest.raises(ValidationError):
        EventDraft.model_validate({"type": "task.exploded", "actor": {"kind": "kernel"}})


@pytest.mark.parametrize(
    ("field", "value"),
    [("mission", "M-1"), ("branch", "B1"), ("causation", "not-a-ulid"), ("causation", "I" * 26)],
)
def test_malformed_ids_are_rejected(field: str, value: str) -> None:
    with pytest.raises(ValidationError):
        EventDraft.model_validate(
            {"type": "timer.fired", "actor": {"kind": "kernel"}, field: value}
        )


def test_naive_timestamp_is_rejected() -> None:
    draft = EventDraft(type=EventType.TIMER_FIRED, actor=KernelActor())
    with pytest.raises(ValidationError):
        Event.commit(draft, seq=1, id=EID, ts=datetime(2026, 1, 1))  # noqa: DTZ001


def test_seq_must_be_positive() -> None:
    draft = EventDraft(type=EventType.TIMER_FIRED, actor=KernelActor())
    with pytest.raises(ValidationError):
        Event.commit(draft, seq=0, id=EID, ts=TS)


def test_models_are_frozen() -> None:
    event = committed(EventDraft(type=EventType.TIMER_FIRED, actor=KernelActor()))
    with pytest.raises(ValidationError):
        event.seq = 2  # type: ignore[misc]


def test_catalog_values_are_unique_and_dotted() -> None:
    values = [t.value for t in EventType]
    assert len(values) == len(set(values))
    assert all(v.count(".") == 1 for v in values)
