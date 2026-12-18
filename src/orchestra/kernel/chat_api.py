"""The group chat's HTTP routes (architecture.md 6.1; CHT-09).

``POST /api/v1/chat/messages``: the user says something to the group, through the console.
``GET  /api/v1/chat?after=<seq>``: the chat as a projection of the event log, for the console's
first load (it follows the event stream from there).

:func:`register_chat_routes` adds both to an existing application; token and Host checks come
from the application's own middleware. The routes answer every failure with an
:class:`~orchestra.schemas.api.ApiError`, so they behave the same on an application that has no
exception handlers of its own.
"""

import logging

from fastapi import FastAPI, Request
from fastapi.responses import JSONResponse
from pydantic import ValidationError

from orchestra.kernel.brains import BrainHost
from orchestra.kernel.chat import ChatCommands, ChatError
from orchestra.kernel.commands import CommandError, CommandRejectedError, NotFoundError
from orchestra.schemas.api import API_PREFIX, ApiError
from orchestra.schemas.chat import (
    DEFAULT_HISTORY,
    MAX_HISTORY,
    ChatMessageBody,
    ChatStopBody,
    ChatStopped,
    ChatThreadBody,
    ChatThreadRenameBody,
    ChatThreadTitled,
)
from orchestra.schemas.payloads import DEFAULT_THREAD_ID

log = logging.getLogger(__name__)


def _error(status: int, code: str, reason: str, hint: str) -> JSONResponse:
    body = ApiError(code=code, reason=reason, hint=hint)
    return JSONResponse(status_code=status, content=body.model_dump(mode="json"))


def _invalid(reason: str, hint: str) -> JSONResponse:
    return _error(422, "invalid_request", reason, hint)


def _problems(exc: ValidationError) -> str:
    return "; ".join(
        f"{'.'.join(str(part) for part in err['loc']) or 'body'}: {err['msg']}"
        for err in exc.errors(include_url=False)
    )


def _query_int(request: Request, name: str, default: int, *, low: int, high: int) -> int | str:
    """The integer query parameter ``name``, or a message saying what is wrong with it."""
    raw = request.query_params.get(name)
    if raw is None:
        return default
    try:
        value = int(raw)
    except ValueError:
        return f"'{name}' must be an integer, not {raw!r}"
    if not low <= value <= high:
        return f"'{name}' must be between {low} and {high}, not {value}"
    return value


def _register_stop_route(app: FastAPI, chat: ChatCommands, brains: BrainHost | None) -> None:
    """The stop button's route (T-050)."""

    @app.post(f"{API_PREFIX}/chat/threads/{{thread}}:stop", response_model=None)
    async def stop_thread(thread: str, request: Request) -> JSONResponse:
        """The stop button: end the running turn of the brains answering in this conversation
        (T-050). The sessions stay; work orders already dispatched are not touched."""
        if brains is None:
            return _error(
                409,
                "conflict",
                "no brains are hosted by this kernel",
                "Start the kernel with its chat brains",
            )
        raw = await request.body()
        try:
            body = ChatStopBody.model_validate_json(raw) if raw.strip() else ChatStopBody()
        except ValidationError as exc:
            return _invalid(
                f"the stop request is not valid ({_problems(exc)})",
                "Send JSON with an optional 'members' list of 'claude' / 'gemini' / 'codex'",
            )
        if any(not member.is_brain for member in body.members):
            return _invalid(
                "only a brain's turn can be stopped", "List 'claude', 'gemini' or 'codex'"
            )
        try:
            chat.thread_view(thread)
            stopped = await brains.stop_turns(thread, body.members)
        except NotFoundError as exc:
            return _error(404, exc.code, exc.reason, exc.hint)
        except CommandError as exc:
            return _error(409, exc.code, exc.reason, exc.hint)
        result = ChatStopped(thread=thread, stopped=stopped)
        return JSONResponse(content=result.model_dump(mode="json"))


def _register_thread_routes(app: FastAPI, chat: ChatCommands, brains: BrainHost | None) -> None:
    """The conversations' routes (CHT-11): list, create, rename, delete, name by model."""

    @app.get(f"{API_PREFIX}/chat/threads", response_model=None)
    async def list_threads() -> JSONResponse:
        threads = [t.model_dump(mode="json") for t in chat.list_threads()]
        return JSONResponse(content={"threads": threads})

    @app.post(f"{API_PREFIX}/chat/threads", status_code=201, response_model=None)
    async def create_thread(request: Request) -> JSONResponse:
        raw = await request.body()
        if raw.strip():
            try:
                body = ChatThreadBody.model_validate_json(raw)
            except ValidationError as exc:
                return _invalid(
                    f"the thread request is not valid ({_problems(exc)})",
                    "Send JSON with optional 'title' (non-empty)",
                )
        else:
            body = ChatThreadBody()
        try:
            _, view = await chat.create_thread(body)
        except CommandError as exc:
            return _error(409, exc.code, exc.reason, exc.hint)
        return JSONResponse(status_code=201, content=view.model_dump(mode="json"))

    @app.post(f"{API_PREFIX}/chat/threads/{{thread}}:rename", response_model=None)
    async def rename_thread(thread: str, request: Request) -> JSONResponse:
        try:
            body = ChatThreadRenameBody.model_validate_json(await request.body())
        except ValidationError as exc:
            return _invalid(
                f"the new title is not valid ({_problems(exc)})",
                "Send JSON with 'title' (non-empty)",
            )
        try:
            await chat.rename_thread(thread, body.title)
            view = chat.thread_view(thread)
        except NotFoundError as exc:
            return _error(404, exc.code, exc.reason, exc.hint)
        except CommandError as exc:
            return _error(409, exc.code, exc.reason, exc.hint)
        return JSONResponse(content=view.model_dump(mode="json"))

    @app.post(f"{API_PREFIX}/chat/threads/{{thread}}:hide", response_model=None)
    async def hide_thread(thread: str) -> JSONResponse:
        """Delete a conversation (it is hidden; its messages stay in the log)."""
        if brains is not None:
            busy = brains.generating_in(thread)
            if busy:
                return _error(
                    409,
                    "conflict",
                    f"{', '.join(busy)} is generating an answer in this conversation",
                    "Wait for the answer to finish, then delete the conversation",
                )
        try:
            event = await chat.hide_thread(thread)
        except NotFoundError as exc:
            return _error(404, exc.code, exc.reason, exc.hint)
        except CommandError as exc:
            return _error(409, exc.code, exc.reason, exc.hint)
        return JSONResponse(content={"seq": event.seq, "thread": thread})

    @app.post(f"{API_PREFIX}/chat/threads/{{thread}}:suggest_title", response_model=None)
    async def suggest_title(thread: str) -> JSONResponse:
        """Name the conversation with the cheapest model, once (the old name stays on failure)."""
        if brains is None:
            return _error(
                409,
                "unavailable",
                "this kernel hosts no chat brains, so no model can name the conversation",
                "Rename the conversation by hand",
            )
        try:
            chat.thread_view(thread)
            member, alias, title = await brains.suggest_title(thread)
            await chat.rename_thread(thread, title)
            view = chat.thread_view(thread)
        except NotFoundError as exc:
            return _error(404, exc.code, exc.reason, exc.hint)
        except ChatError as exc:
            status = {"invalid_request": 422, "not_found": 404}.get(exc.code, 502)
            return _error(status, exc.code, exc.reason, exc.hint)
        except CommandError as exc:
            return _error(409, exc.code, exc.reason, exc.hint)
        titled = ChatThreadTitled(thread=view, by=member, model=alias)
        return JSONResponse(content=titled.model_dump(mode="json"))


def register_chat_routes(app: FastAPI, chat: ChatCommands, brains: BrainHost | None = None) -> None:
    """Add the group chat's routes to ``app``. ``brains`` hosts the conversations' brains: with
    it, a conversation in which a brain is generating cannot be deleted and titles can be
    suggested by the cheapest model."""

    @app.post(f"{API_PREFIX}/chat/messages", status_code=201, response_model=None)
    async def send_message(request: Request) -> JSONResponse:
        raw = await request.body()
        try:
            body = ChatMessageBody.model_validate_json(raw)
        except ValidationError as exc:
            return _invalid(
                f"the message is not valid ({_problems(exc)})",
                "Send JSON with 'text' (non-empty) and optionally 'mentions' (claude, gemini, "
                "codex), 'both' (sequential or blind) and 'attachments' (paths inside the project)",
            )
        try:
            sent = await chat.send_user_message(body)
        except CommandRejectedError as exc:
            return _error(409, exc.code, exc.reason, exc.hint)
        except NotFoundError as exc:
            return _error(404, exc.code, exc.reason, exc.hint)
        except CommandError as exc:
            return _error(409, exc.code, exc.reason, exc.hint)
        return JSONResponse(status_code=201, content=sent.model_dump(mode="json"))

    _register_thread_routes(app, chat, brains)
    _register_stop_route(app, chat, brains)

    @app.get(f"{API_PREFIX}/chat", response_model=None)
    async def get_history(request: Request) -> JSONResponse:
        after = _query_int(request, "after", 0, low=0, high=2**62)
        limit = _query_int(request, "limit", DEFAULT_HISTORY, low=1, high=MAX_HISTORY)
        thread = request.query_params.get("thread") or DEFAULT_THREAD_ID
        for problem in (after, limit):
            if isinstance(problem, str):
                return _invalid(
                    problem,
                    "Pass 'after' as the sequence number of the last chat event you have "
                    f"(0 for all) and 'limit' as at most {MAX_HISTORY}",
                )
        assert isinstance(after, int)  # noqa: S101 - narrowed by the loop above
        assert isinstance(limit, int)  # noqa: S101 - narrowed by the loop above
        history = await chat.history(after, limit, thread=thread)
        return JSONResponse(content=history.model_dump(mode="json"))
