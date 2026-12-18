"""The chat brains' HTTP routes (architecture.md 6.1; CON-06).

``GET  /api/v1/brains[?thread=T]``: both brains' model, effort, whitelist and state; with a
thread, what applies in that conversation and whether it is the conversation's own choice.
``POST /api/v1/brains/{member}``: choose a brain's model and effort (for the conversation named
by the optional ``thread``, else as the default); it takes effect at the brain's next turn.
``DELETE /api/v1/brains/{member}?thread=T``: drop the conversation's own choice (T-075).

:func:`register_brain_routes` adds both to an existing application; token and Host checks come
from the application's own middleware. Failures answer with an
:class:`~orchestra.schemas.api.ApiError`.
"""

from fastapi import FastAPI, Request
from fastapi.responses import JSONResponse
from pydantic import ValidationError

from orchestra.kernel.brains import BRAINS, BrainHost
from orchestra.kernel.commands import CommandError
from orchestra.schemas.api import API_PREFIX, ApiError
from orchestra.schemas.brains import BrainChoice, BrainRequest
from orchestra.schemas.payloads import ChatMember


def _error(status: int, code: str, reason: str, hint: str) -> JSONResponse:
    body = ApiError(code=code, reason=reason, hint=hint)
    return JSONResponse(status_code=status, content=body.model_dump(mode="json"))


def _brain_of(member: str) -> ChatMember | None:
    try:
        who = ChatMember(member)
    except ValueError:
        return None
    return who if who in BRAINS else None


def _unknown(member: str) -> JSONResponse:
    return _error(
        404,
        "not_found",
        f"there is no brain called {member!r}",
        "Use 'claude', 'gemini' or 'codex'",
    )


def _failed(exc: CommandError) -> JSONResponse:
    status = 422 if exc.code == "invalid_request" else 404 if exc.code == "not_found" else 409
    return _error(status, exc.code, exc.reason, exc.hint)


def register_brain_routes(app: FastAPI, host: BrainHost) -> None:
    """Add the brain settings routes to ``app``."""

    @app.get(f"{API_PREFIX}/brains", response_model=None)
    async def get_brains(thread: str | None = None) -> JSONResponse:
        try:
            view = host.view(thread)
        except CommandError as exc:
            return _error(404 if exc.code == "not_found" else 422, exc.code, exc.reason, exc.hint)
        return JSONResponse(content=view.model_dump(mode="json"))

    @app.post(f"{API_PREFIX}/brains/{{member}}", response_model=None)
    async def choose(member: str, request: Request) -> JSONResponse:
        who = _brain_of(member)
        if who is None:
            return _unknown(member)
        try:
            wanted = BrainRequest.model_validate_json(await request.body())
        except ValidationError:
            return _error(
                422,
                "invalid_request",
                "the choice is not valid",
                "Send JSON with 'model' and 'effort', both non-empty (and optionally 'thread')",
            )
        try:
            changed = await host.configure(
                who, BrainChoice(model=wanted.model, effort=wanted.effort), wanted.thread
            )
        except CommandError as exc:
            return _failed(exc)
        return JSONResponse(content=changed.model_dump(mode="json"))

    @app.delete(f"{API_PREFIX}/brains/{{member}}", response_model=None)
    async def restore_default(member: str, thread: str | None = None) -> JSONResponse:
        who = _brain_of(member)
        if who is None:
            return _unknown(member)
        if thread is None:
            return _error(
                422,
                "invalid_request",
                "say which conversation's choice to drop",
                "Add ?thread=<conversation id>",
            )
        try:
            changed = await host.reset(who, thread)
        except CommandError as exc:
            return _failed(exc)
        return JSONResponse(content=changed.model_dump(mode="json"))
