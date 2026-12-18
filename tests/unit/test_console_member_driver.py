"""T-127 (W0): member-mode conventions every adapter and the fake driver follow (13.5):
what confirms a turn, refusal on every failure, and the fake's scripted member behaviours."""

import asyncio
from datetime import UTC, datetime
from pathlib import Path

import pytest

from orchestra.drivers.base import (
    ErrorEvent,
    ExecutionError,
    Progress,
    QuotaReading,
    QuotaUpdated,
    RateLimitError,
    Session,
    SessionSpec,
    TokenUsage,
    Turn,
    TurnCompleted,
    TurnInput,
    TurnStarted,
)
from orchestra.drivers.fake import FakeDriver, Hang, NeedsApproval, Reply, SendFailure
from orchestra.drivers.member import (
    MEMBER_PROFILES,
    Delivery,
    ask_or_refuse,
    confirms_turn,
    delivery_of,
)
from orchestra.schemas.common import Vendor
from orchestra.schemas.console import (
    ApprovalKind,
    ApprovalOption,
    ApprovalPrompt,
    Capability,
)

TURN = Turn(id="t-1")
PROMPT = ApprovalPrompt(
    kind=ApprovalKind.COMMAND,
    title="Run a command",
    detail="git status",
    options=(
        ApprovalOption(id="allow_once", label="Allow once", allow=True),
        ApprovalOption(id="deny", label="Deny", allow=False),
    ),
)


async def completed_text(driver: FakeDriver, session: Session) -> str:
    """Read the session's events up to the end of its turn (the stream itself stays open)."""

    async def read() -> str:
        async for event in driver.events(session):
            if isinstance(event, TurnCompleted):
                return event.text
        raise AssertionError("the stream ended without a completed turn")

    return await asyncio.wait_for(read(), timeout=5)


def spec(tmp_path: Path) -> SessionSpec:
    return SessionSpec(task="C-0001.m1", worktree=tmp_path, model="")


@pytest.mark.parametrize(
    ("vendor", "confirms"), [(Vendor.CLAUDE, False), (Vendor.CODEX, True), (Vendor.AGY, False)]
)
def test_a_local_turn_started_never_confirms_a_turn(vendor: Vendor, confirms: bool) -> None:
    assert confirms_turn(vendor, TurnStarted(turn=TURN)) is confirms
    assert confirms_turn(vendor, Progress(turn=TURN, text="hi"))
    assert confirms_turn(vendor, TurnCompleted(turn=TURN, text="", usage=_usage()))
    resume = ExecutionError(category="fatal", raw="x", resume_failed=True)
    assert not confirms_turn(vendor, ErrorEvent(turn=TURN, error=resume))
    assert not confirms_turn(vendor, ErrorEvent(error=ExecutionError(category="fatal", raw="x")))
    assert not confirms_turn(
        vendor, ErrorEvent(turn=TURN, error=ExecutionError(category="fatal", raw="x"))
    )
    assert not confirms_turn(vendor, QuotaUpdated(reading=QuotaReading()))


@pytest.mark.parametrize("vendor", list(Vendor))
def test_only_positive_evidence_accepts_and_an_error_is_refused_or_unknown(vendor: Vendor) -> None:
    """Review item 4: an error before acceptance never moves the cursor."""
    fatal = ExecutionError(category="fatal", raw="x")
    rejected = ExecutionError(category="fatal", raw="invalid params", input_rejected=True)
    resume = ExecutionError(category="fatal", raw="x", resume_failed=True)
    limit = RateLimitError(resets_at=datetime(2026, 12, 14, 10, tzinfo=UTC), raw="x")
    assert delivery_of(vendor, Progress(turn=TURN, text="hi")) is Delivery.ACCEPTED
    assert delivery_of(vendor, ErrorEvent(turn=TURN, error=rejected)) is Delivery.REFUSED
    assert delivery_of(vendor, ErrorEvent(turn=TURN, error=resume)) is Delivery.REFUSED
    assert delivery_of(vendor, ErrorEvent(turn=TURN, error=fatal)) is Delivery.UNKNOWN
    assert delivery_of(vendor, ErrorEvent(turn=TURN, error=limit)) is Delivery.UNKNOWN
    assert delivery_of(vendor, ErrorEvent(error=rejected)) is None
    assert delivery_of(vendor, QuotaUpdated(reading=QuotaReading())) is None


def _usage() -> TokenUsage:
    return TokenUsage()


def test_every_vendor_capability_starts_unverified() -> None:
    for profile in MEMBER_PROFILES.values():
        assert {profile.approvals, profile.delegate, profile.direct} == {Capability.UNVERIFIED}
    assert MEMBER_PROFILES[Vendor.AGY].steer == "never"
    assert MEMBER_PROFILES[Vendor.CLAUDE].steer == "receipt"


def test_an_approval_always_offers_a_refusal() -> None:
    with pytest.raises(ValueError, match="refusal"):
        ApprovalPrompt(
            kind=ApprovalKind.FILE,
            title="t",
            detail="d",
            options=(ApprovalOption(id="ok", label="OK", allow=True),),
        )
    assert PROMPT.refusal == "deny"


async def test_an_error_or_an_unknown_answer_is_the_refusal() -> None:
    async def broken(prompt: ApprovalPrompt) -> str:
        raise RuntimeError(prompt.title)

    async def odd(prompt: ApprovalPrompt) -> str:
        del prompt
        return "always"

    async def yes(prompt: ApprovalPrompt) -> str:
        del prompt
        return "allow_once"

    assert await ask_or_refuse(broken, PROMPT) == "deny"
    assert await ask_or_refuse(odd, PROMPT) == "deny"
    assert await ask_or_refuse(yes, PROMPT) == "allow_once"


async def test_a_send_failure_raises_before_anything_reached_the_process(tmp_path: Path) -> None:
    driver = FakeDriver([SendFailure()], vendor=Vendor.CLAUDE)
    session = await driver.open(spec(tmp_path))
    with pytest.raises(OSError, match="refused"):
        await driver.send(session, TurnInput(text="hi"))
    events = driver.events(session)
    first = await anext(events)
    assert first.kind == "session.started"
    await driver.close(session)
    assert [e async for e in events] == []


async def test_scripted_steer_results_and_an_ignored_stop(tmp_path: Path) -> None:
    driver = FakeDriver(
        [Hang()],
        vendor=Vendor.CODEX,
        steer_results=[True, False, RuntimeError("lost")],
        ignore_interrupt=True,
    )
    session = await driver.open(spec(tmp_path))
    turn = await driver.send(session, TurnInput(text="hi"))
    assert await driver.steer(session, turn, TurnInput(text="a")) is True
    assert await driver.steer(session, turn, TurnInput(text="b")) is False
    with pytest.raises(RuntimeError):
        await driver.steer(session, turn, TurnInput(text="c"))
    await driver.interrupt(session, turn)
    events = driver.events(session)
    seen = [await anext(events), await anext(events)]
    assert [e.kind for e in seen] == ["session.started", "turn.started"]
    with pytest.raises(TimeoutError):
        await asyncio.wait_for(anext(events), timeout=0.05)
    await driver.close(session)


@pytest.mark.parametrize(("answer", "text"), [("allow_once", "did it"), ("deny", "refused")])
async def test_a_turn_that_needs_approval_asks_the_member_callback(
    tmp_path: Path, answer: str, text: str
) -> None:
    step = NeedsApproval(PROMPT, allowed=Reply("did it"), refused=Reply("refused"))
    driver = FakeDriver([step], vendor=Vendor.CLAUDE)

    async def user(prompt: ApprovalPrompt) -> str:
        assert prompt == PROMPT
        return answer

    driver.attach_approval("C-0001.m1", user)
    session = await driver.open(spec(tmp_path))
    await driver.send(session, TurnInput(text="go"))
    assert await completed_text(driver, session) == text
    assert driver.answers == [answer]


async def test_without_a_callback_the_approval_is_refused(tmp_path: Path) -> None:
    step = NeedsApproval(PROMPT, allowed=Reply("did it"), refused=Reply("refused"))
    driver = FakeDriver([step], vendor=Vendor.AGY)
    session = await driver.open(spec(tmp_path))
    await driver.send(session, TurnInput(text="go"))
    assert await completed_text(driver, session) == "refused"
    assert driver.answers == ["deny"]
