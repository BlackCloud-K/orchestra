"""HTTP routes of the personal Console V2 (W6, architecture 13.7).

Every route is under ``/api/v1/console`` and exists only in the personal service
(:data:`CONSOLE_ROUTES` is part of ``PERSONAL_ROUTES``); the project service never registers
them. The application's middleware already demands the bearer token. On top of it:

* a member's own MCP tools (entry ``mcp``) may neither read nor write a conversation: blind
  answers and approvals must not reach a member through its tools;
* the page writes every event as the user at the ``console`` entry, so a write needs
  ``X-Orchestra-Entry: console``;
* with ``console.enabled`` off (``service`` is ``None``) every route answers 404 with the
  reason, and nothing of the console is built.

Rule violations raised by the parts (``InvalidEventError``, ``ApprovalClosedError``, store
errors) become :class:`~orchestra.schemas.api.ApiError` responses here, never a 500 without a
reason. The conversation stream (:class:`ConsoleStreams`) sends text deltas only; the page reads
the stored state with ``GET /conversations/{c}?after_seq=`` and uses frames as progress.
"""

import asyncio
import contextlib
import html
import io
import json
import logging
import os
import stat
from collections.abc import AsyncIterator, Awaitable, Callable, Coroutine
from dataclasses import dataclass, field
from pathlib import Path
from typing import Annotated, Any, cast
from urllib.parse import unquote

from fastapi import APIRouter, Depends, FastAPI, Header, Query, Request, Response
from fastapi.responses import FileResponse, HTMLResponse, JSONResponse, RedirectResponse
from fastapi.routing import APIRoute
from PIL import Image
from pydantic import TypeAdapter, ValidationError
from starlette.responses import StreamingResponse

from orchestra.kernel.console.folders import (
    FolderBrowser,
    FolderPicker,
    FolderPickerBusyError,
    FolderPickerUnavailableError,
)
from orchestra.kernel.console.ports import ApprovalClosedError, ConsoleBodies, ConsoleParts
from orchestra.kernel.console.search import (
    DEFAULT_LIMIT,
    MAX_LIMIT,
    MAX_QUERY_CHARS,
    plan_search,
    run_search,
)
from orchestra.kernel.console.store import (
    DEFAULT_MAX_UPLOAD_BYTES,
    ConsoleStore,
    ConsoleStoreError,
    UploadTooLargeError,
    safe_file_name,
)
from orchestra.kernel.console.titles import TitleError
from orchestra.kernel.reducers.console import CONSOLE_ENTRY, stream_visible
from orchestra.kernel.reducers.errors import InvalidEventError, RejectCode
from orchestra.kernel.reducers.state import KernelState
from orchestra.schemas.api import HEADER_ENTRY, ApiError
from orchestra.schemas.console import (
    ApprovalModeBody,
    ApprovalRef,
    ApprovalView,
    ConsoleSettings,
    ConsoleUpload,
    ConversationBody,
    ConversationId,
    ConversationPatch,
    ConversationSummary,
    ConversationView,
    FolderChoice,
    MemberBody,
    MemberId,
    MemberPatch,
    MemberView,
    MessageBody,
    PostResult,
    ProjectBody,
    ProjectView,
    ResolveBody,
    ResolveResult,
    SearchResult,
    StreamFrame,
    TitleResult,
    TurnId,
    UploadId,
)

log = logging.getLogger(__name__)

CONSOLE_ROUTES: frozenset[tuple[str, str]] = frozenset(
    {
        ("GET", "/console/projects"),
        ("POST", "/console/projects"),
        ("POST", "/console/projects:browse"),
        ("GET", "/console/conversations"),
        ("POST", "/console/conversations"),
        ("GET", "/console/conversations/{conversation}"),
        ("PATCH", "/console/conversations/{conversation}"),
        ("POST", "/console/conversations/{conversation}:suggest-title"),
        ("POST", "/console/conversations/{conversation}/members"),
        ("PATCH", "/console/members/{member}"),
        ("DELETE", "/console/members/{member}"),
        ("POST", "/console/members/{member}:resend-history"),
        ("POST", "/console/conversations/{conversation}/messages"),
        ("POST", "/console/turns/{turn}:stop"),
        ("GET", "/console/search"),
        ("GET", "/console/settings"),
        ("PUT", "/console/settings"),
        ("PUT", "/console/conversations/{conversation}/approval"),
        ("GET", "/console/approvals"),
        ("POST", "/console/approvals/{approval}:resolve"),
        ("POST", "/console/uploads"),
        ("GET", "/console/uploads/{upload}/image"),
        ("GET", "/console/conversations/{conversation}/stream"),
    }
)
"""The (method, path below ``/api/v1``) pairs of the console (13.7)."""

DISABLED_REASON = "the console is turned off (console.enabled is false)"
DISABLED_HINT = "Set console.enabled: true in config.yaml and restart the personal service"
CLOSED_HINT = "Each approval takes one answer; a later one changes nothing"
MCP_ENTRY = "mcp"
WRITE_METHODS = frozenset({"POST", "PATCH", "PUT", "DELETE"})
STREAM_QUEUE_SIZE = 256
STREAM_PING_SECONDS = 15.0
UPLOAD_MAX_BYTES = DEFAULT_MAX_UPLOAD_BYTES
IMAGE_MAX_BYTES = 10 * 1024 * 1024
IMAGE_MAX_EDGE = 8192
IMAGE_MAX_PIXELS = 16_000_000
_IMAGE_TYPES = {"PNG": "image/png", "JPEG": "image/jpeg", "WEBP": "image/webp"}

_REJECT_STATUS: dict[RejectCode, int] = {
    RejectCode.UNKNOWN_OBJECT: 404,
    RejectCode.DUPLICATE: 409,
    RejectCode.CONFLICT: 409,
    RejectCode.ILLEGAL_TRANSITION: 409,
    RejectCode.STALE_STATE: 409,
    RejectCode.OUT_OF_ORDER: 409,
    RejectCode.NOT_AUTHORIZED: 403,
}
"""HTTP status of a reducer rejection; any other code is a bad request (422)."""


class ConsoleApiError(Exception):
    """A console request ends with this status and :class:`ApiError` body."""

    def __init__(self, status: int, code: str, reason: str, hint: str) -> None:
        super().__init__(f"{reason}. {hint}")
        self.status = status
        self.body = ApiError(code=code, reason=reason, hint=hint)

    def response(self) -> JSONResponse:
        return JSONResponse(status_code=self.status, content=self.body.model_dump(mode="json"))


def error_for(exc: Exception) -> ConsoleApiError | None:
    """The response a console part's exception maps to; ``None``: not one of ours (500)."""
    if isinstance(exc, ConsoleApiError):
        return exc
    if isinstance(exc, InvalidEventError):
        status = _REJECT_STATUS.get(exc.code, 422)
        return ConsoleApiError(status, exc.code.value, exc.reason, exc.hint)
    if isinstance(exc, ApprovalClosedError):
        return ConsoleApiError(409, RejectCode.ILLEGAL_TRANSITION.value, str(exc), CLOSED_HINT)
    if isinstance(exc, UploadTooLargeError):
        return ConsoleApiError(413, "too_large", str(exc), "Attach a smaller file")
    if isinstance(exc, ConsoleStoreError):
        return ConsoleApiError(
            500,
            "store_failed",
            str(exc),
            "Check the console folder under the personal state directory, then retry",
        )
    return None


class _ConsoleRoute(APIRoute):
    """Turns the parts' rule violations into :class:`ApiError` responses."""

    def get_route_handler(self) -> Callable[[Request], Coroutine[Any, Any, Response]]:
        handler = super().get_route_handler()

        async def guarded(request: Request) -> Response:
            try:
                return await handler(request)
            except Exception as exc:
                mapped = error_for(exc)
                if mapped is None:
                    raise
                return mapped.response()

        return guarded


# ---------------------------------------------------------------------------- stream


@dataclass(slots=True, eq=False)  # identity: each client is its own set member
class _Subscriber:
    conversation: str
    queue: asyncio.Queue[StreamFrame | None]
    closed: bool = False


@dataclass(slots=True)
class ConsoleStreams:
    """The text deltas of running turns, per conversation (13.7 ``/stream``). Nothing is
    stored: a page that falls behind (``queue_size`` frames) or a stopping service ends the
    stream, and the page reads the view again. :meth:`publish` is the session host's
    ``on_stream`` callback and never blocks it."""

    queue_size: int = STREAM_QUEUE_SIZE
    ping_seconds: float = STREAM_PING_SECONDS
    _subscribers: set[_Subscriber] = field(default_factory=set[_Subscriber])
    _closed: bool = False

    @property
    def clients(self) -> int:
        return len(self._subscribers)

    @property
    def closed(self) -> bool:
        return self._closed

    def publish(self, conversation: str, frame: StreamFrame) -> None:
        for sub in tuple(self._subscribers):
            if sub.conversation != conversation or sub.closed:
                continue
            try:
                sub.queue.put_nowait(frame)
            except asyncio.QueueFull:
                # The page reads too slowly: end its stream rather than hold the host back.
                sub.closed = True
                log.info("console stream of %s fell behind; closing it", conversation)

    def close(self) -> None:
        """End every stream (the service is stopping); later subscribers end at once."""
        self._closed = True
        for sub in tuple(self._subscribers):
            sub.closed = True
            with contextlib.suppress(asyncio.QueueFull):
                sub.queue.put_nowait(None)

    async def frames(
        self,
        conversation: str,
        state: Callable[[], KernelState],
    ) -> AsyncIterator[str]:
        """The SSE text of one client: ``ready`` with the current seq, then ``frame`` events
        (checked again against :func:`stream_visible`), ``: ping`` comments when idle."""
        sub = _Subscriber(conversation, asyncio.Queue(self.queue_size))
        if self._closed:
            return
        self._subscribers.add(sub)
        try:
            yield _sse("ready", json.dumps({"seq": state().seq}))
            while not (sub.closed and sub.queue.empty()):
                try:
                    item = await asyncio.wait_for(sub.queue.get(), self.ping_seconds)
                except TimeoutError:
                    yield ": ping\n\n"
                    continue
                if item is None:  # close(): frames queued before it still go out
                    break
                if not _visible(state(), item.turn):
                    continue
                yield _sse("frame", item.model_dump_json())
        finally:
            self._subscribers.discard(sub)


def _visible(state: KernelState, turn: str) -> bool:
    return turn in state.console.turns and stream_visible(state, turn)


def _sse(event: str, data: str) -> str:
    return f"event: {event}\ndata: {data}\n\n"


# ---------------------------------------------------------------------------- service


@dataclass(frozen=True, slots=True)
class ConsoleService:
    """What the routes work with: the assembled parts, the stream hub and the state."""

    parts: ConsoleParts
    streams: ConsoleStreams
    state: Callable[[], KernelState]
    pick_folder: FolderPicker | None = None
    """The dialog of ``POST /projects:browse``; ``None``: the system one (tests inject)."""


_CONVERSATION = TypeAdapter[str](ConversationId)
_MEMBER = TypeAdapter[str](MemberId)
_TURN = TypeAdapter[str](TurnId)
_APPROVAL = TypeAdapter[str](ApprovalRef)
_UPLOAD = TypeAdapter[str](UploadId)


def _checked(adapter: TypeAdapter[str], kind: str, value: str) -> str:
    try:
        return adapter.validate_python(value)
    except ValidationError:
        raise ConsoleApiError(
            422,
            "invalid_request",
            f"{value!r} is not a {kind} id",
            f"Use the {kind} id the console gave out (GET /console/conversations)",
        ) from None


def _missing_upload() -> ConsoleApiError:
    return ConsoleApiError(
        404, "not_found", "no stored upload with that id", "Upload the file again"
    )


def _unsupported_image() -> ConsoleApiError:
    return ConsoleApiError(
        415,
        "unsupported_image",
        "the upload is not a supported static raster image",
        "Attach a valid PNG, JPEG or WebP image",
    )


def _oversized_image() -> ConsoleApiError:
    return ConsoleApiError(
        413,
        "image_too_large",
        "the image exceeds the preview size or pixel limit",
        "Resize the image or attach it as a file without previewing it",
    )


def _upload_file_stat(path: Path, upload: UploadId) -> os.stat_result:
    folder = path.parent
    uploads = folder.parent
    if folder.name != upload or uploads.name != "uploads":
        raise _missing_upload()

    for directory in (folder, uploads, uploads.parent):
        info = directory.lstat()
        if not stat.S_ISDIR(info.st_mode) or directory.is_junction():
            raise _missing_upload()
    info = path.lstat()
    if not stat.S_ISREG(info.st_mode) or info.st_nlink != 1:
        raise _missing_upload()
    return info


def _read_upload_image(bodies: ConsoleBodies, upload: UploadId) -> tuple[bytes, str]:
    try:
        path = bodies.upload_path(upload)
        if path is None:
            raise _missing_upload()
        info = _upload_file_stat(path, upload)
        if info.st_size > IMAGE_MAX_BYTES:
            raise _oversized_image()
        with path.open("rb") as stream:
            # Validate the opened file before reading, including a replacement after lstat.
            opened = os.fstat(stream.fileno())
            if not os.path.samestat(info, opened) or opened.st_nlink != 1:
                raise _missing_upload()
            if not os.path.samestat(opened, _upload_file_stat(path, upload)):
                raise _missing_upload()
            data = stream.read(IMAGE_MAX_BYTES + 1)
    except OSError:
        raise _missing_upload() from None
    if len(data) > IMAGE_MAX_BYTES:
        raise _oversized_image()

    try:
        with Image.open(io.BytesIO(data), formats=tuple(_IMAGE_TYPES)) as image:
            media_type = _IMAGE_TYPES.get(image.format or "")
            if media_type is None or getattr(image, "is_animated", False):
                raise _unsupported_image()
            width, height = image.size
            if max(width, height) > IMAGE_MAX_EDGE or width * height > IMAGE_MAX_PIXELS:
                raise _oversized_image()
            image.verify()
    except (Image.DecompressionBombError, Image.DecompressionBombWarning):
        raise _oversized_image() from None
    except (OSError, SyntaxError, ValueError):
        raise _unsupported_image() from None
    return data, media_type


def register_console_routes(  # noqa: PLR0915 - one flat list of routes
    app: FastAPI,
    prefix: str,
    service: ConsoleService | None,
) -> None:
    """Add :data:`CONSOLE_ROUTES`; ``service`` ``None``: the console is off (404 each)."""
    if service is not None:
        app.state.console_streams = service.streams

    def guard(
        request: Request, entry: Annotated[str | None, Header(alias=HEADER_ENTRY)] = None
    ) -> None:
        if service is None:
            raise ConsoleApiError(404, "not_found", DISABLED_REASON, DISABLED_HINT)
        chosen = (entry or "cli").strip().lower()
        if chosen == MCP_ENTRY:
            raise ConsoleApiError(
                403,
                "console_only",
                "a member's MCP tools cannot read or change console conversations",
                "Open the conversation in the personal Console",
            )
        if request.method in WRITE_METHODS and chosen != CONSOLE_ENTRY:
            raise ConsoleApiError(
                403,
                "console_only",
                f"console changes are made by the user in the Console, not by the {chosen!r} entry",
                f"Send the request from the Console page ({HEADER_ENTRY}: console)",
            )

    router = APIRouter(
        prefix=f"{prefix}/console", route_class=_ConsoleRoute, dependencies=[Depends(guard)]
    )

    browser = FolderBrowser(service.pick_folder if service is not None else None)

    def parts() -> ConsoleParts:
        assert service is not None  # noqa: S101 - the guard answered 404 otherwise
        return service.parts

    def state() -> KernelState:
        assert service is not None  # noqa: S101 - the guard answered 404 otherwise
        return service.state()

    # -------------------------------------------------------------- projects

    @router.get("/projects")
    async def list_projects() -> list[ProjectView]:
        return list(parts().queries.projects())

    @router.post("/projects:browse")
    async def browse_project_folder() -> FolderChoice:
        try:
            return FolderChoice(path=await browser.browse())
        except FolderPickerBusyError as exc:
            raise ConsoleApiError(
                409,
                "folder_dialog_open",
                "a folder dialog is already open",
                "Finish or close the open dialog, then try again",
            ) from exc
        except FolderPickerUnavailableError as exc:
            raise ConsoleApiError(
                503,
                "folder_picker_unavailable",
                str(exc),
                "Type the folder path by hand",
            ) from exc

    @router.post("/projects")
    async def save_project(body: ProjectBody) -> ProjectView:
        return await parts().commands.save_project(body)

    # -------------------------------------------------------------- conversations

    @router.get("/conversations")
    async def list_conversations() -> list[ConversationSummary]:
        return list(parts().queries.conversations())

    @router.post("/conversations")
    async def create_conversation(body: ConversationBody) -> ConversationSummary:
        return await parts().commands.create_conversation(body)

    @router.get("/conversations/{conversation}")
    async def get_conversation(
        conversation: str, after_seq: Annotated[int, Query(ge=0)] = 0
    ) -> ConversationView:
        c = _checked(_CONVERSATION, "conversation", conversation)
        return parts().queries.conversation(c, after_seq)

    @router.patch("/conversations/{conversation}")
    async def patch_conversation(
        conversation: str, patch: ConversationPatch
    ) -> ConversationSummary:
        c = _checked(_CONVERSATION, "conversation", conversation)
        return await parts().commands.patch_conversation(c, patch)

    @router.post("/conversations/{conversation}:suggest-title")
    async def suggest_title(conversation: str) -> TitleResult:
        c = _checked(_CONVERSATION, "conversation", conversation)
        titles = parts().titles
        if titles is None:
            raise ConsoleApiError(
                503,
                "no_vendor",
                "this service has no model that can name a conversation",
                "Rename it by hand, or start the service with its drivers",
            )
        try:
            return await titles.suggest(c)
        except TitleError as exc:
            raise ConsoleApiError(exc.status, exc.code, exc.reason, exc.hint) from exc

    @router.put("/conversations/{conversation}/approval", status_code=204, response_class=Response)
    async def set_conversation_approval(conversation: str, body: ApprovalModeBody) -> None:
        c = _checked(_CONVERSATION, "conversation", conversation)
        await parts().commands.set_approval_mode(c, body.mode)

    @router.get("/search")
    async def search(
        q: Annotated[str, Query(min_length=1, max_length=MAX_QUERY_CHARS)],
        limit: Annotated[int, Query(ge=1, le=MAX_LIMIT)] = DEFAULT_LIMIT,
    ) -> SearchResult:
        # The plan is cheap and reads the state; the file reads run in a worker thread.
        plan = plan_search(state())
        bodies = cast(ConsoleStore, parts().bodies)  # the personal service wires the file store
        return await asyncio.to_thread(run_search, plan, bodies, q, limit)

    @router.get("/settings")
    async def get_settings() -> ConsoleSettings:
        return parts().queries.settings()

    @router.put("/settings")
    async def put_settings(body: ConsoleSettings) -> ConsoleSettings:
        await parts().commands.set_approval_mode(None, body.approval_default)
        return parts().queries.settings()

    @router.post("/conversations/{conversation}/members")
    async def add_member(conversation: str, body: MemberBody) -> MemberView:
        c = _checked(_CONVERSATION, "conversation", conversation)
        return await parts().commands.add_member(c, body)

    @router.patch("/members/{member}")
    async def patch_member(member: str, patch: MemberPatch) -> MemberView:
        m = _checked(_MEMBER, "member", member)
        return await parts().commands.patch_member(m, patch)

    @router.delete("/members/{member}", status_code=204, response_class=Response)
    async def remove_member(member: str) -> None:
        m = _checked(_MEMBER, "member", member)
        await parts().commands.remove_member(m)

    @router.post("/members/{member}:resend-history", status_code=204, response_class=Response)
    async def resend_history(member: str) -> None:
        m = _checked(_MEMBER, "member", member)
        await parts().commands.resend_history(m)

    @router.post("/conversations/{conversation}/messages")
    async def post_message(conversation: str, body: MessageBody) -> PostResult:
        c = _checked(_CONVERSATION, "conversation", conversation)
        return await parts().commands.post(c, body)

    @router.post("/turns/{turn}:stop", status_code=202, response_class=Response)
    async def stop_turn(turn: str) -> None:
        t = _checked(_TURN, "turn", turn)
        await parts().commands.stop(t)

    # -------------------------------------------------------------- approvals

    @router.get("/approvals")
    async def list_approvals() -> list[ApprovalView]:
        return list(parts().queries.approvals())

    @router.post("/approvals/{approval}:resolve")
    async def resolve_approval(approval: str, body: ResolveBody) -> ResolveResult:
        a = _checked(_APPROVAL, "approval", approval)
        record = state().console.approvals.get(a)
        if record is None:
            raise ConsoleApiError(
                404,
                RejectCode.UNKNOWN_OBJECT.value,
                f"approval {a} does not exist",
                "Pick an open approval from GET /console/approvals",
            )
        if record.outcome is not None:
            raise ConsoleApiError(
                409,
                RejectCode.ILLEGAL_TRANSITION.value,
                f"approval {a} was already closed as {record.outcome.value}",
                CLOSED_HINT,
            )
        prompt = await asyncio.to_thread(parts().bodies.read_approval, a)
        if prompt is not None and body.option_id not in {o.id for o in prompt.options}:
            offered = ", ".join(o.id for o in prompt.options)
            raise ConsoleApiError(
                422,
                "invalid_request",
                f"approval {a} has no option {body.option_id!r}",
                f"Answer with one of: {offered}",
            )
        try:
            outcome = await parts().broker.resolve(a, body.option_id)
        except KeyError:
            raise ConsoleApiError(
                404,
                RejectCode.UNKNOWN_OBJECT.value,
                f"approval {a} is not waiting for an answer in this service",
                "Read GET /console/approvals again",
            ) from None
        return ResolveResult(approval=a, outcome=outcome)

    # -------------------------------------------------------------- uploads

    @router.post("/uploads", status_code=201)
    async def upload(
        request: Request,
        filename: Annotated[str | None, Header(alias="X-Filename")] = None,
    ) -> ConsoleUpload:
        too_big = ConsoleApiError(
            413,
            "too_large",
            f"the attachment is larger than the {UPLOAD_MAX_BYTES // (1024 * 1024)} MiB limit",
            "Attach a smaller file, or put it in the working directory and name its path",
        )
        declared = request.headers.get("content-length", "")
        if declared.isdigit() and int(declared) > UPLOAD_MAX_BYTES:
            raise too_big
        chunks: list[bytes] = []
        size = 0
        async for chunk in request.stream():
            size += len(chunk)
            if size > UPLOAD_MAX_BYTES:
                raise too_big
            chunks.append(chunk)
        name = unquote(filename or "", errors="replace")
        bodies = parts().bodies
        upload_id = await asyncio.to_thread(bodies.save_upload, name, b"".join(chunks))
        stored = await asyncio.to_thread(bodies.upload_path, upload_id)
        return ConsoleUpload(
            id=upload_id,
            name=stored.name if stored is not None else safe_file_name(name),
            size=size,
        )

    @router.get("/uploads/{upload}/image")
    async def upload_image(upload: str) -> Response:
        upload_id = _checked(_UPLOAD, "upload", upload)
        data, media_type = await asyncio.to_thread(_read_upload_image, parts().bodies, upload_id)
        return Response(
            content=data,
            media_type=media_type,
            headers={"X-Content-Type-Options": "nosniff", "Cache-Control": "no-store"},
        )

    # -------------------------------------------------------------- stream

    @router.get("/conversations/{conversation}/stream")
    async def stream(conversation: str) -> StreamingResponse:
        c = _checked(_CONVERSATION, "conversation", conversation)
        if c not in state().console.conversations:
            raise ConsoleApiError(
                404,
                RejectCode.UNKNOWN_OBJECT.value,
                f"conversation {c} does not exist",
                "Pick a conversation from GET /console/conversations",
            )
        assert service is not None  # noqa: S101 - the guard answered 404 otherwise
        return StreamingResponse(
            service.streams.frames(c, service.state),
            media_type="text/event-stream",
            headers={"Cache-Control": "no-cache", "X-Accel-Buffering": "no"},
        )

    # Flat APIRoutes (prefix and guard already applied), not ``include_router``: this FastAPI
    # keeps an included router as one opaque node, which the personal route filter
    # (``kernel.api._restrict_to_personal``) could not check route by route.
    app.router.routes.extend(router.routes)


# ---------------------------------------------------------------------------- V2 page

V2_ENTRY = "v2/app.html"
V2_BUILD_COMMAND = "./scripts/build-console.ps1"

_MISSING_PAGE = """<!DOCTYPE html>
<html lang="zh-CN"><head><meta charset="utf-8"><title>Orchestra · 新版 Console 未构建</title>
</head><body style="font-family: system-ui, sans-serif; max-width: 40rem; margin: 3rem auto;">
<h1>新版 Console 的页面文件不在这个安装里</h1>
<p>原因: 找不到 <code>{entry}</code>。从源码安装时前端产物不入 Git, 需要先构建。</p>
<p>下一步: 在仓库根目录运行 <code>{command}</code> (需要 Node), 然后刷新本页;
或安装自带页面文件的 wheel。</p>
<p><a href="../">返回个人页</a></p>
</body></html>
"""


def register_v2_page(app: FastAPI, static_dir: Path) -> None:
    """Serve ``/v2/app.html`` (the W8 build), or a 404 page with the reason and the build
    command when the build is missing (W10). Plain routes, so the personal route filter keeps
    them and the token guard does not apply (the page holds no secret)."""
    entry = static_dir / V2_ENTRY

    async def page(_: Request) -> Response:
        if await asyncio.to_thread(entry.is_file):
            return FileResponse(
                entry, media_type="text/html", headers={"Cache-Control": "no-cache"}
            )
        log.warning("console V2 page missing at %s", entry)
        return HTMLResponse(
            _MISSING_PAGE.format(entry=html.escape(str(entry)), command=V2_BUILD_COMMAND),
            status_code=404,
            headers={"Cache-Control": "no-cache"},
        )

    async def to_page(_: Request) -> Response:
        return RedirectResponse(f"/{V2_ENTRY}", status_code=307)

    app.add_route(f"/{V2_ENTRY}", page, methods=["GET", "HEAD"])
    app.add_route("/v2", to_page, methods=["GET", "HEAD"])
    app.add_route("/v2/", to_page, methods=["GET", "HEAD"])


async def close_quietly(target: object) -> None:
    """The first of ``shutdown()`` (the W7 broker), ``aclose()``, ``close()`` that ``target``
    has; errors are logged, so the rest of a shutdown still runs."""
    for name in ("shutdown", "aclose", "close"):
        method = getattr(target, name, None)
        if not callable(method):
            continue
        try:
            result = method()
            if isinstance(result, Awaitable):
                await result
        except Exception:
            log.warning("closing %s failed", type(target).__name__, exc_info=True)
        return
