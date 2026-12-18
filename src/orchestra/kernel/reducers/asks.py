"""Reducer rules of the personal requests (T-093, architecture 1.3).

``queued -> running -> succeeded / partial / failed / cancelled / interrupted``; a request that
never started may end at once (cancelled before it started, or refused). The terminal status
is written once: a second ``ask.finished`` is refused. Once ended, a request may be recorded as
noticed, then as delivered, by the MCP session that asked for it (``ask.delivered``, T-121),
each once. Pure functions, like every reducer.
"""

from orchestra.kernel.reducers.console import parent_refusal
from orchestra.kernel.reducers.context import Ctx
from orchestra.kernel.reducers.errors import InvalidEventError, RejectCode
from orchestra.kernel.reducers.state import AskBatch, AskRecord, KernelState
from orchestra.schemas.common import Vendor
from orchestra.schemas.events import KernelActor, UserActor
from orchestra.schemas.payloads import (
    AskAccepted,
    AskCancelRequested,
    AskDelivered,
    AskFinished,
    AskProgress,
    AskStarted,
)
from orchestra.schemas.personal import TERMINAL_ASK_STATUSES, AskSource, AskStatus


def key_of(scope: str, request_key: str) -> str:
    """The ``KernelState.ask_keys`` key of a request key within one source's scope."""
    return f"{scope}|{request_key}"


def _no_scope(ctx: Ctx) -> None:
    if ctx.mission is not None or ctx.branch is not None:
        raise InvalidEventError(
            RejectCode.INVALID_PAYLOAD,
            f"{ctx.type} does not belong to a mission or branch",
            "Omit mission and branch from the event envelope",
        )


def _kernel_only(ctx: Ctx) -> None:
    if not isinstance(ctx.actor, KernelActor):
        raise InvalidEventError(
            RejectCode.NOT_AUTHORIZED,
            f"only the kernel writes {ctx.type}",
            "Submit, wait for or cancel the request through the personal service instead",
        )


def _record(state: KernelState, ask_id: str) -> AskRecord:
    record = state.asks.get(ask_id)
    if record is None:
        raise InvalidEventError(
            RejectCode.UNKNOWN_OBJECT,
            f"personal request {ask_id} does not exist",
            "Use an id returned by ask; `orchestra ask list` shows them",
        )
    return record


def _put(state: KernelState, record: AskRecord) -> KernelState:
    return state.model_copy(update={"asks": {**state.asks, record.id: record}})


def session_asks(state: KernelState, target: Vendor, session: str) -> list[AskRecord]:
    """The requests that ran, or will run, in ``session`` of ``target``, oldest first: the one
    that opened it and every continuation of it (COOP-24)."""
    return sorted(
        (r for r in state.asks.values() if r.target is target and r.session == session),
        key=lambda r: r.accepted_seq,
    )


def continue_refusal(  # noqa: PLR0911 - one answer per precondition
    state: KernelState, original_id: str, target: Vendor
) -> str | None:
    """Why a request for ``target`` may not continue the session of ``original_id``, or
    ``None`` (COOP-24): it must exist, be of the same vendor, have ended with a known outcome
    (not ``interrupted``), have a session, be the latest request of that session, and no other
    request of the session may be queued or running. Pure."""
    original = state.asks.get(original_id)
    if original is None:
        return f"personal request {original_id} does not exist"
    if original.target is not target:
        return f"{original_id} ran on {original.target.value}, not {target.value}"
    if original.status not in TERMINAL_ASK_STATUSES:
        return f"{original_id} is still {original.status.value}"
    if original.status is AskStatus.INTERRUPTED:
        return f"the outcome of {original_id} is unknown (interrupted)"
    if original.session is None:
        return f"{original_id} has no session to continue"
    chain = session_asks(state, original.target, original.session)
    busy = [r.id for r in chain if r.status not in TERMINAL_ASK_STATUSES]
    if busy:
        return f"{busy[0]} is still queued or running in that session"
    if chain[-1].id != original_id:
        return f"{original_id} is not the latest request of its session; {chain[-1].id} is"
    return None


def accepted(state: KernelState, ctx: Ctx, p: AskAccepted) -> KernelState:
    _no_scope(ctx)
    if not isinstance(ctx.actor, UserActor) or ctx.actor.entry != p.source.entry:
        raise InvalidEventError(
            RejectCode.NOT_AUTHORIZED,
            "a personal request is accepted for the entry that submitted it",
            "Write ask.accepted as the user at the submitting entry",
        )
    anonymous_mcp = p.source.entry == "mcp" and p.source.session is None
    key = key_of(p.source.key_scope(), p.request_key)
    if not anonymous_mcp and key in state.ask_keys:
        raise InvalidEventError(
            RejectCode.DUPLICATE,
            f"request key {p.request_key!r} was already accepted for this source",
            "Retry with the same input to get the original ids, or use a new request_key",
        )
    ids = [item.id for item in p.items]
    targets = [item.target for item in p.items]
    if len(set(ids)) != len(ids) or len(set(targets)) != len(targets):
        raise InvalidEventError(
            RejectCode.INVALID_PAYLOAD,
            "a submission names an id or a target twice",
            "Give each target once, with its own id",
        )
    taken = [ask_id for ask_id in ids if ask_id in state.asks]
    if taken:
        raise InvalidEventError(
            RejectCode.DUPLICATE,
            f"personal request id {taken[0]} is already used",
            "Take the next free id (orchestra.kernel.personal_asks.next_ask_ids)",
        )
    continued = [item for item in p.items if item.continue_from is not None]
    if continued and len(p.items) != 1:
        raise InvalidEventError(
            RejectCode.INVALID_PAYLOAD,
            "a continuation names one target only",
            "Continue one session per submission",
        )
    if p.parent is not None:
        refusal = parent_refusal(state, p.source, p.parent)
        if refusal is not None:
            raise InvalidEventError(
                RejectCode.NOT_AUTHORIZED,
                f"the request cannot belong to {p.parent.member}: {refusal}",
                "Resolve the parent with console.parent_for at acceptance; never from the body",
            )
    if p.wake and p.parent is None:
        raise InvalidEventError(
            RejectCode.INVALID_PAYLOAD,
            "wake is for a request a console member asked",
            "Set wake only together with the parent resolved at acceptance",
        )
    asks = dict(state.asks)
    for item in p.items:
        session = None
        if item.continue_from is not None:
            refusal = continue_refusal(state, item.continue_from, item.target)
            if refusal is not None:
                raise InvalidEventError(
                    RejectCode.ILLEGAL_TRANSITION,
                    f"{item.id} cannot continue {item.continue_from}: {refusal}",
                    "Check the session with ask_get, then continue from its latest request",
                )
            session = state.asks[item.continue_from].session
        asks[item.id] = AskRecord(
            id=item.id,
            target=item.target,
            source=p.source,
            request_key=p.request_key,
            model=item.model,
            effort=item.effort,
            prompt_chars=item.prompt_chars,
            accepted_seq=ctx.seq,
            accepted_at=p.at,
            session=session,
            continue_from=item.continue_from,
            parent=p.parent,
            wake=p.wake,
        )
    batch = AskBatch(ids=tuple(ids), input_hash=p.input_hash)
    ask_keys = state.ask_keys if anonymous_mcp else {**state.ask_keys, key: batch}
    return state.model_copy(update={"asks": asks, "ask_keys": ask_keys})


def started(state: KernelState, ctx: Ctx, p: AskStarted) -> KernelState:
    _no_scope(ctx)
    _kernel_only(ctx)
    record = _record(state, p.id)
    if record.status is not AskStatus.QUEUED:
        raise InvalidEventError(
            RejectCode.ILLEGAL_TRANSITION,
            f"personal request {p.id} is {record.status.value}, not queued",
            "Only a queued request is started; it is never started twice",
        )
    return _put(state, record.model_copy(update={"status": AskStatus.RUNNING, "started_at": p.at}))


def progress(state: KernelState, ctx: Ctx, p: AskProgress) -> KernelState:
    _no_scope(ctx)
    _kernel_only(ctx)
    record = _record(state, p.id)
    if record.status is not AskStatus.RUNNING:
        raise InvalidEventError(
            RejectCode.ILLEGAL_TRANSITION,
            f"personal request {p.id} is {record.status.value}, not running",
            "Progress is only recorded while the request runs",
        )
    update: dict[str, object] = {
        "chars": max(record.chars, p.chars),
        "steps": max(record.steps, p.steps),
    }
    if p.session is not None:
        update["session"] = p.session
    if p.pid is not None:
        update["pid"] = p.pid
        update["pid_token"] = p.pid_token
    return _put(state, record.model_copy(update=update))


def cancel_requested(state: KernelState, ctx: Ctx, p: AskCancelRequested) -> KernelState:
    _no_scope(ctx)
    if not isinstance(ctx.actor, UserActor) or ctx.actor.entry != p.source.entry:
        raise InvalidEventError(
            RejectCode.NOT_AUTHORIZED,
            "a cancellation is written for the entry that asked for it",
            "Write ask.cancel_requested as the user at the cancelling entry",
        )
    record = _record(state, p.id)
    if record.status is not AskStatus.RUNNING or record.cancel_requested:
        raise InvalidEventError(
            RejectCode.ILLEGAL_TRANSITION,
            f"personal request {p.id} is {record.status.value}"
            + (" and its stop was already asked for" if record.cancel_requested else ""),
            "Only a running request takes a stop request, once; a queued one is ended at once",
        )
    return _put(state, record.model_copy(update={"cancel_requested": True}))


def finished(state: KernelState, ctx: Ctx, p: AskFinished) -> KernelState:
    _no_scope(ctx)
    _kernel_only(ctx)
    record = _record(state, p.id)
    if record.status in TERMINAL_ASK_STATUSES:
        raise InvalidEventError(
            RejectCode.ILLEGAL_TRANSITION,
            f"personal request {p.id} already ended as {record.status.value}",
            "The final status is written once; read it with ask_get",
        )
    if record.status is AskStatus.QUEUED and p.status not in (
        AskStatus.CANCELLED,
        AskStatus.FAILED,
    ):
        raise InvalidEventError(
            RejectCode.ILLEGAL_TRANSITION,
            f"personal request {p.id} never started, so it cannot end as {p.status.value}",
            "A request that did not start ends as cancelled or failed",
        )
    model = record.model.model_copy(update={"observed": p.observed_model})
    return _put(
        state,
        record.model_copy(
            update={
                "status": p.status,
                "finished_at": p.at,
                "model": model,
                "denied": p.denied,
                "answer_chars": p.answer_chars,
                "reason": p.reason,
                "hint": p.hint,
                "resumes_at": p.resumes_at,
            }
        ),
    )


def _asked_by(record: AskRecord, session: AskSource) -> bool:
    """Whether ``session``, an MCP session of known identity, submitted ``record`` (the rule of
    ``personal_asks.can_see`` for an MCP viewer; that module imports this one)."""
    return (
        session.entry == "mcp"
        and session.session is not None
        and record.source.entry == "mcp"
        and record.source.vendor == session.vendor
        and record.source.session == session.session
    )


def delivered(state: KernelState, ctx: Ctx, p: AskDelivered) -> KernelState:
    """Record that final results reached the session that asked for them (COOP-26). Each
    request is noticed at most once and delivered at most once; a delivered one is never
    noticed afterwards. Only the asking MCP session counts, never another entry."""
    _no_scope(ctx)
    _kernel_only(ctx)
    if len(set(p.ids)) != len(p.ids):
        raise InvalidEventError(
            RejectCode.INVALID_PAYLOAD,
            "ask.delivered names a request twice",
            "Name each request once",
        )
    asks = dict(state.asks)
    for ask_id in p.ids:
        record = _record(state, ask_id)
        if not _asked_by(record, p.source):
            raise InvalidEventError(
                RejectCode.NOT_AUTHORIZED,
                f"personal request {ask_id} was not asked by this MCP session",
                "Only the MCP session that submitted a request is notified of it or handed it",
            )
        if record.status not in TERMINAL_ASK_STATUSES:
            raise InvalidEventError(
                RejectCode.ILLEGAL_TRANSITION,
                f"personal request {ask_id} is {record.status.value}, not finished",
                "Only a final result is noticed or delivered",
            )
        if record.delivered_at is not None or (
            p.level == "notified" and record.notified_at is not None
        ):
            raise InvalidEventError(
                RejectCode.ILLEGAL_TRANSITION,
                f"personal request {ask_id} was already "
                + ("delivered" if record.delivered_at is not None else "noticed"),
                "Claim only what was not noticed or delivered yet; ask_get still reads it",
            )
        update: dict[str, object] = (
            {"notified_at": p.at} if p.level == "notified" else {"delivered_at": p.at}
        )
        if p.level != "notified":
            update["delivered_seq"] = ctx.seq
        asks[ask_id] = record.model_copy(update=update)
    return state.model_copy(update={"asks": asks})
