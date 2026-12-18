"""HTTP routes of personal requests (T-093, architecture 6.2): submit, wait, cancel, list,
(T-095, for the personal console) one request in full, and (T-121) the claim of a notify hook.

A final result that ``ask`` or ``ask_get`` returns to the MCP session that asked for it is
recorded as delivered (COOP-26), so no hook notices it again; a look from the CLI or the
console records nothing. The MCP proxy defers that record (``delivery: deferred``) and makes
it with ``POST /asks:delivered`` only once its reply reached the host.

Every route needs the access token (the application's middleware answers 401 without it, even
for a known id). Who may see a request is decided by :func:`~orchestra.kernel.personal_asks.
can_see`: an MCP caller its own session's requests only, the CLI and the console all of them.
"""

import asyncio
import logging
from collections.abc import Callable
from datetime import datetime
from pathlib import Path

from fastapi import FastAPI
from fastapi.responses import JSONResponse, Response

from orchestra.kernel.effects.personal_asks import AskService
from orchestra.kernel.personal_asks import (
    MCP_ENTRY,
    AskError,
    not_visible,
    read_request,
    read_result,
    to_detail,
)
from orchestra.kernel.reducers.state import KernelState
from orchestra.schemas.api import ApiError
from orchestra.schemas.common import Vendor
from orchestra.schemas.personal import (
    TERMINAL_ASK_STATUSES,
    AskCancelResponse,
    AskClaimRequest,
    AskClaimResponse,
    AskDeliveredRequest,
    AskDetail,
    AskGetResponse,
    AskGetSubmission,
    AskItem,
    AskListResponse,
    AskResponse,
    AskSource,
    AskSubmission,
    DeliveryRecord,
    effective_wait,
)

log = logging.getLogger(__name__)

ASK_ROUTES: frozenset[tuple[str, str]] = frozenset(
    {
        ("POST", "/asks"),
        ("POST", "/asks:get"),
        ("POST", "/asks:claim"),
        ("POST", "/asks:delivered"),
        ("POST", "/asks/{ask_id}:cancel"),
        ("GET", "/asks"),
        ("GET", "/asks/{ask_id}"),
    }
)


def ask_source(entry: str | None, vendor: str | None, session: str | None) -> AskSource:
    """The caller of a request from its identity headers. Only the MCP entry is scoped by its
    harness and session; any other entry is the user at that entry."""
    name = (entry or "cli").strip() or "cli"
    if name != MCP_ENTRY:
        return AskSource(entry=name)
    harness: Vendor | None = None
    if vendor:
        try:
            harness = Vendor(vendor.strip().lower())
        except ValueError:
            harness = None
    return AskSource(entry=name, vendor=harness, session=(session or "").strip() or None)


def _error(exc: AskError) -> JSONResponse:
    body = ApiError(code=exc.code, reason=exc.reason, hint=exc.hint)
    return JSONResponse(status_code=exc.status, content=body.model_dump(mode="json"))


def _pending_hint(wait: float, pending: list[str], *, anonymous_mcp: bool) -> str:
    ids = " ".join(pending)
    if anonymous_mcp:
        return (
            f"Not finished within {wait:g} s; it keeps running. Because this MCP session's "
            "identity is unknown, ask_get cannot read it later; retrieve it from a terminal with "
            f"`orchestra ask get {ids}` or in the personal Console."
        )
    return (
        f"Not finished within {wait:g} s; it keeps running. Wait for it with ask_get "
        f"(ids: {', '.join(pending)}), or from a terminal run `orchestra ask get {ids}`"
    )


async def _handed(
    asks: AskService, ids: tuple[str, ...], viewer: AskSource, delivery: DeliveryRecord
) -> tuple[AskItem, ...]:
    """The items of ``ids`` as ``viewer`` sees them; the finished ones are then recorded as
    delivered when ``viewer`` is the MCP session that asked for them (COOP-26), unless the
    caller records that itself once they reached its host (``deferred``)."""
    items = tuple([await asks.item(i, viewer) for i in ids])
    if delivery == "deferred":
        return items
    await asks.mark_delivered([i.id for i in items if i.status in TERMINAL_ASK_STATUSES], viewer)
    return items


def _register_claim(app: FastAPI, prefix: str, asks: AskService) -> None:
    from orchestra.kernel.api import CallerDep  # noqa: PLC0415 - api imports this module

    @app.post(f"{prefix}/asks:claim")
    async def claim_asks(body: AskClaimRequest, caller: CallerDep) -> AskClaimResponse:
        """A notify hook of an MCP session claims that session's finished results not handed
        over yet (COOP-26, T-121): ``working`` those not noticed yet, recorded as noticed;
        ``turn_end`` every one not delivered yet, recorded as delivered. Empty for any caller
        that is not an MCP session of known identity, and when nothing is new."""
        return await asks.claim(ask_source(caller.entry, caller.vendor, caller.session), body.phase)

    @app.post(f"{prefix}/asks:delivered", status_code=204, response_class=Response)
    async def record_delivered(body: AskDeliveredRequest, caller: CallerDep) -> None:
        """The MCP proxy records that the final results of ``body.ids`` reached its host
        (COOP-26): those of its own session not delivered yet become delivered; nothing for
        any other caller or id."""
        await asks.mark_delivered(body.ids, ask_source(caller.entry, caller.vendor, caller.session))


def register_ask_routes(  # noqa: PLR0915 - one nested handler per route
    app: FastAPI,
    prefix: str,
    asks: AskService,
    *,
    state: Callable[[], KernelState],
    state_dir: Path,
    now: Callable[[], datetime],
) -> None:
    """Add the routes of :data:`ASK_ROUTES` (the caller is read from the identity headers).
    ``state``, ``state_dir`` and ``now`` serve the detail of one request: its record, its
    private files and the time its waiting reason is judged at."""
    from orchestra.kernel.api import CallerDep  # noqa: PLC0415 - api imports this module

    _register_claim(app, prefix, asks)

    @app.post(f"{prefix}/asks", response_model=None)
    async def submit_ask(body: AskSubmission, caller: CallerDep) -> AskResponse | JSONResponse:
        """Accept the request, then wait (at most 55 s) for every target's result. The MCP
        proxy adds ``host_cwd``, its harness's directory, which bounds an MCP request's ``cwd``
        (COOP-16, T-106)."""
        source = ask_source(caller.entry, caller.vendor, caller.session)
        anonymous_mcp = source.entry == MCP_ENTRY and source.session is None
        wait = effective_wait(body.wait_seconds)
        try:
            accepted = await asks.submit(body, source, host_cwd=body.host_cwd)
            with asks.awaiting(accepted.ids):
                done = await asks.wait(accepted.ids, "all", wait)
                if anonymous_mcp:
                    items = tuple([await asks.receipt_item(i) for i in accepted.ids])
                else:
                    items = await _handed(asks, accepted.ids, source, body.delivery)
        except AskError as exc:
            return _error(exc)
        hint = None
        if not done:
            pending = [i.id for i in items if i.status not in TERMINAL_ASK_STATUSES]
            hint = _pending_hint(wait, pending, anonymous_mcp=anonymous_mcp)
        return AskResponse(
            request_key=accepted.request_key, items=items, wait_seconds=wait, hint=hint
        )

    @app.post(f"{prefix}/asks:get", response_model=None)
    async def get_asks(body: AskGetSubmission, caller: CallerDep) -> AskGetResponse | JSONResponse:
        """Wait (at most 55 s) until any or all of the ids are finished, then show them. A
        caller that goes away ends only its wait."""
        source = ask_source(caller.entry, caller.vendor, caller.session)
        ids = body.all_ids()
        wait = effective_wait(body.wait_seconds)
        try:
            asks.check_visible(ids, source)
            with asks.awaiting(ids):
                done = await asks.wait(ids, body.until, wait)
                items = await _handed(asks, ids, source, body.delivery)
        except AskError as exc:
            return _error(exc)
        pending = tuple(i.id for i in items if i.status not in TERMINAL_ASK_STATUSES)
        return AskGetResponse(
            items=items, until=body.until, done=done, pending=pending, wait_seconds=wait
        )

    @app.post(f"{prefix}/asks/{{ask_id}}:cancel", response_model=None)
    async def cancel_ask(ask_id: str, caller: CallerDep) -> AskCancelResponse | JSONResponse:
        """Stop one request; nothing it wrote is deleted."""
        source = ask_source(caller.entry, caller.vendor, caller.session)
        try:
            return await asks.cancel(ask_id, source)
        except AskError as exc:
            return _error(exc)

    @app.get(f"{prefix}/asks")
    async def list_asks(caller: CallerDep) -> AskListResponse:
        """The requests this caller may see, newest first; no message or answer."""
        return asks.list(ask_source(caller.entry, caller.vendor, caller.session))

    @app.get(f"{prefix}/asks/{{ask_id}}", response_model=None)
    async def get_ask_detail(ask_id: str, caller: CallerDep) -> AskDetail | JSONResponse:
        """One request in full (T-095): its message, working directory, answer, models,
        refusals, reason and hint. Only for a caller who may see it; read on demand, never
        published as an event."""
        source = ask_source(caller.entry, caller.vendor, caller.session)
        try:
            asks.check_visible((ask_id,), source)
        except AskError as exc:
            return _error(exc)
        record = state().asks.get(ask_id)
        if record is None:  # pragma: no cover - check_visible found it a moment ago
            return _error(not_visible(ask_id, source))
        request = await asyncio.to_thread(read_request, state_dir, ask_id)
        result = None
        if record.status in TERMINAL_ASK_STATUSES:
            result = await asyncio.to_thread(read_result, state_dir, ask_id)
        return to_detail(record, request, result, state=state(), now=now())
