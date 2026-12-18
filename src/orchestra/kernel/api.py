"""The kernel's local HTTP API (architecture.md 6.1, "M1 先实现的端点").

:func:`create_app` builds the FastAPI application around a :class:`Kernel`. Two middlewares
guard it (section 8): the Host header must be ``127.0.0.1:<port>`` or ``localhost:<port>``
(DNS rebinding), and every API path except ``/health`` needs ``Authorization: Bearer <token>``,
compared in constant time; the console page at ``/`` is served without it. Every error response
body is an :class:`ApiError`.
"""

import asyncio
import hashlib
import hmac
import logging
import mimetypes
import os
import signal
from collections.abc import AsyncGenerator, Awaitable, Callable
from contextlib import asynccontextmanager, suppress
from dataclasses import dataclass
from datetime import datetime, timedelta
from pathlib import Path
from typing import Annotated, Any, Literal
from urllib.parse import unquote

from fastapi import Depends, FastAPI, Header, Query, Request, Response
from fastapi.exceptions import RequestValidationError
from fastapi.responses import FileResponse, JSONResponse, StreamingResponse
from fastapi.routing import APIRoute
from fastapi.staticfiles import StaticFiles
from pydantic import ValidationError
from starlette.exceptions import HTTPException
from starlette.routing import BaseRoute

from orchestra import __version__
from orchestra.autostart import AUTOSTART_NAME, AutostartError, AutostartStore
from orchestra.console import STATIC_DIR
from orchestra.drivers.delegate_caps import delegate_capabilities
from orchestra.kernel.brains import BrainHost
from orchestra.kernel.brains_api import register_brain_routes
from orchestra.kernel.chat import ChatCommands, ChatReporter
from orchestra.kernel.chat_api import register_chat_routes
from orchestra.kernel.commands import (
    AmbiguousMissionError,
    CommandError,
    CommandRejectedError,
    Commands,
    InvalidInputError,
    MainlineMergeError,
    MissionChange,
    NotFoundError,
    require_mission,
    require_task,
)
from orchestra.kernel.config import (
    AskDefaultsError,
    LoadedConfigs,
    load_ask_defaults,
    save_ask_defaults,
)
from orchestra.kernel.console.api import (
    CONSOLE_ROUTES,
    ConsoleService,
    register_console_routes,
    register_v2_page,
)
from orchestra.kernel.core import Kernel
from orchestra.kernel.effects.commander import CommanderFiles
from orchestra.kernel.effects.personal_asks import AskService
from orchestra.kernel.gitops import GitOps, GitOpsError
from orchestra.kernel.identity import chat_entry_for, resolve_brain
from orchestra.kernel.jobs import JobManager
from orchestra.kernel.model_catalog import model_catalog
from orchestra.kernel.model_directory import (
    ModelDirectory,
    current_capabilities,
    model_capabilities,
    usable_now,
)
from orchestra.kernel.pending import (
    Viewer,
    WakeHub,
    decide_wake,
    is_quiet,
    is_wake_event,
    native_relevant_events,
    relevant_events,
    summarize,
)
from orchestra.kernel.personal_asks import running_asks as unfinished_asks
from orchestra.kernel.personal_asks_api import ASK_ROUTES, register_ask_routes
from orchestra.kernel.prefs import PREFS_MAX_BYTES, PrefsStore, PrefsTooLargeError
from orchestra.kernel.projectfiles import (
    kind_of,
    resolve_readable,
    sanitize_name,
    upload_target,
)
from orchestra.kernel.reducers.context import same_session
from orchestra.kernel.reducers.missions import mission_completion_impact
from orchestra.kernel.reducers.state import KernelState, TaskStatus, VendorState
from orchestra.kernel.requirements import requirements_text
from orchestra.kernel.skill_status import install_skills, skill_status
from orchestra.kernel.stats import stats_csv, task_stats
from orchestra.kernel.stream import (
    DEFAULT_PING_SECONDS,
    DEFAULT_QUEUE_SIZE,
    EventBroadcaster,
    resume_cursor,
)
from orchestra.kernel.tool_permissions import PermissionBroker
from orchestra.kernel.usage import UsageLedger, aggregate_usage
from orchestra.kernel.views import (
    approval_summary,
    job_summary,
    quota_view,
    status_view,
    task_detail,
    task_raw,
)
from orchestra.kernel.wait_estimate import estimate_wait
from orchestra.schemas.api import (
    API_PREFIX,
    CHAT_BRAIN_ENTRY,
    HEADER_BRAIN_ENTRY,
    HEADER_ENTRY,
    HEADER_SEAT_TOKEN,
    HEADER_SESSION,
    HEADER_VENDOR,
    MAX_WAIT_SECONDS,
    UPLOAD_MAX_BYTES,
    AnswerBody,
    ApiError,
    ApprovalBody,
    ApprovalCreated,
    ApprovalDeferred,
    ApprovalDetail,
    ApprovalResolveBody,
    AutonomyBody,
    AutonomyView,
    BatchItemResult,
    BatchResult,
    BranchBody,
    CancelBatchBody,
    CompleteBody,
    CompletionPreview,
    CompletionReceipt,
    ConsolePrefs,
    ConsolePrefsUpdate,
    DecisionCreated,
    DecisionDraft,
    DeliverBody,
    DispatchBatchBody,
    DocBody,
    DocList,
    DocView,
    DocWritten,
    ExpectBody,
    HandoverBody,
    IntegrationBody,
    JobStartBody,
    JobSummary,
    KnowledgeBody,
    LifecycleReceipt,
    MainlineMergeReceipt,
    MissionProposalResponse,
    ModelCatalog,
    PendingSummary,
    PermissionAskBody,
    PermissionAskResult,
    PlanBody,
    PresenceBody,
    PreviewApproval,
    PreviewTask,
    ProposalBody,
    QuotaView,
    ReasonBody,
    Receipt,
    RelayBody,
    RepoInitRequestBody,
    ReserveBody,
    ReserveView,
    RetryBody,
    RetryReceipt,
    ReviewBody,
    ScoreboardBody,
    ScoreboardReceipt,
    SeatGrant,
    SeatReleaseBody,
    SeatTransferBody,
    SkillStatusView,
    StatusView,
    SteerBody,
    SupersedeBody,
    TaskDetail,
    TaskDiffResponse,
    TaskOutcome,
    TaskRawResponse,
    TaskReceipt,
    TaskStatRow,
    UnattendedBody,
    UnattendedReceipt,
    UploadReceipt,
    UtteranceBody,
    UtteranceEvidence,
    UtteranceIgnored,
    WaitEstimate,
)
from orchestra.schemas.common import Vendor
from orchestra.schemas.config import ChatConfig, QuotaConfig, ReservePctConfig
from orchestra.schemas.events import Actor, BrainActor, Event, EventType, UserActor
from orchestra.schemas.mission import MissionProposalSpec, MissionSpec
from orchestra.schemas.payloads import (
    ApprovalKind,
    AutonomyLevel,
    MissionCompleted,
    TaskSubmitted,
    UserUtterance,
)
from orchestra.schemas.personal import (
    AskDefaults,
    CapabilityItem,
    CapabilityValue,
    DefaultModelBody,
    DefaultModelChoice,
    DirectoryModel,
    ModelDirectoryView,
    PersonalServiceView,
    PoolState,
    PoolWindow,
    QuotaPool,
    RunningAsk,
    ServiceInfo,
    ServiceStopBody,
    ServiceStopResult,
    VendorDirectory,
    parse_target,
)
from orchestra.schemas.spec import TaskSubmission
from orchestra.schemas.usage import UsageRange, UsageView

log = logging.getLogger(__name__)

ENTRY_HEADER = HEADER_ENTRY
TASK_TOKEN_HEADER = "X-Orchestra-Task-Token"  # noqa: S105 - header name, not a secret
ENTRIES = frozenset({"cli", "console"})
SETTLE_POLLS = 10
SETTLE_STEP = 0.02
SELF_SETTLE_POLLS = 500
"""A self-run order (T-071) is answered once its workspace exists, which takes git a moment."""
_UNSETTLED = frozenset({TaskStatus.SUBMITTED, TaskStatus.QUEUED, TaskStatus.READY})
_SELF_UNSETTLED = _UNSETTLED | {TaskStatus.DISPATCHED, TaskStatus.ACCEPTED}
"""A submitted work order in one of these states is still waiting for the scheduler's first
word (T-047)."""
DEFAULT_EVENT_LIMIT = 100
MAX_EVENT_LIMIT = 1000
DEFAULT_WAIT_SECONDS = 55.0
DEFAULT_WAKE_WINDOW = timedelta(seconds=180)

Entry = Annotated[str | None, Header(alias=ENTRY_HEADER)]
VendorHeader = Annotated[str | None, Header(alias=HEADER_VENDOR)]
SessionHeader = Annotated[str | None, Header(alias=HEADER_SESSION)]
SeatTokenHeader = Annotated[str | None, Header(alias=HEADER_SEAT_TOKEN)]
BrainEntryHeader = Annotated[str | None, Header(alias=HEADER_BRAIN_ENTRY)]
TaskToken = Annotated[str | None, Header(alias=TASK_TOKEN_HEADER)]
_Next = Callable[[Request], Awaitable[Response]]


def error_response(status: int, code: str, reason: str, hint: str) -> JSONResponse:
    body = ApiError(code=code, reason=reason, hint=hint)
    return JSONResponse(status_code=status, content=body.model_dump(mode="json"))


def allowed_hosts(port: int) -> frozenset[str]:
    return frozenset({f"127.0.0.1:{port}", f"localhost:{port}"})


SESSION_COOKIE = "orchestra_console"
"""The base name of the Console page's login cookie (T-160); see :func:`session_cookie_name`.
Its value is :func:`session_value`, never the token."""
SESSION_HEADER = "x-orchestra-console"
"""A request that relies on the cookie alone must carry this header (value ``1``): a browser
sends such a header cross-origin only after a preflight, and no CORS is enabled."""
SESSION_MAX_AGE = 30 * 24 * 3600
SESSION_PATH = "/console/session"


def session_cookie_name(port: int) -> str:
    """The login cookie's name for the service on ``port`` (T-184). A browser keeps cookies per
    host, not per port, so two services on this machine (a preview and the daily one) would
    overwrite one cookie of the same name and log each other out."""
    return f"{SESSION_COOKIE}_{port}"


def session_value(token: str) -> str:
    """The cookie value for ``token``: an HMAC of a fixed label, so it proves knowledge of the
    token without revealing it, and every cookie dies when the token is replaced."""
    return hmac.new(token.encode("utf-8"), b"console-session-v1", hashlib.sha256).hexdigest()


def allowed_origins(port: int) -> frozenset[str]:
    return frozenset({f"http://127.0.0.1:{port}", f"http://localhost:{port}"})


def receipt(event: Event) -> Receipt:
    return Receipt(seq=event.seq, id=event.id, type=event.type)


def lifecycle_receipt(change: MissionChange) -> LifecycleReceipt:
    """The answer to a reopen or activate: the event and whether the caller commands now."""
    return LifecycleReceipt(
        **receipt(change.event).model_dump(),
        seat_held=change.seat_held,
        seat_token=change.seat_token,
        note=change.note,
    )


DEFERRED_NOTE = (
    "An unattended run is active and this request is outside its plan: it was put off until "
    "the user is back, nobody was asked and nothing was applied. Carry on with the plan."
)


def deferred_answer(event: Event) -> JSONResponse:
    """The 202 answer to an approval request that an active unattended run put off (T-055,
    T-059): ``event`` is the ``unattended.deferred`` event."""
    put_off = ApprovalDeferred(receipt=receipt(event), note=DEFERRED_NOTE)
    return JSONResponse(status_code=202, content=put_off.model_dump(mode="json"))


@dataclass(frozen=True, slots=True)
class Caller:
    """The identity headers of one request (6.1, "大脑身份")."""

    entry: str | None = None
    vendor: str | None = None
    session: str | None = None
    seat_token: str | None = None
    brain_entry: str | None = None


def get_caller(
    entry: Entry = None,
    vendor: VendorHeader = None,
    session: SessionHeader = None,
    seat_token: SeatTokenHeader = None,
    brain_entry: BrainEntryHeader = None,
) -> Caller:
    return Caller(entry, vendor, session, seat_token, brain_entry)


CallerDep = Annotated[Caller, Depends(get_caller)]


class _ConsoleFiles(StaticFiles):
    """The console page; the webview must revalidate it so an upgrade never runs stale scripts."""

    def file_response(self, *args: Any, **kwargs: Any) -> Response:  # Any: mirrors Starlette
        response = super().file_response(*args, **kwargs)
        response.headers["Cache-Control"] = "no-cache"
        return response


PERSONAL_PAGE = "personal.html"
"""The personal console's page (T-095): what the personal service serves at ``/``."""


class _PersonalConsoleFiles(_ConsoleFiles):
    """The console files of the personal service: ``/`` (and ``index.html``) is the personal
    page, so the project console, which needs the project routes, is never opened there. The
    files hold no secret; the data comes from the token-guarded API."""

    def lookup_path(self, path: str) -> tuple[str, os.stat_result | None]:
        if Path(path).name == "index.html":
            path = str(Path(path).with_name(PERSONAL_PAGE))
        return super().lookup_path(path)


def create_app(  # noqa: PLR0915 - one flat list of routes
    kernel: Kernel,
    token: str,
    port: int,
    *,
    jobs: JobManager | None = None,
    git: GitOps | None = None,
    can_steer: Callable[[str], bool] | None = None,
    wake_window: timedelta = DEFAULT_WAKE_WINDOW,
    quota_config: QuotaConfig | None = None,
    default_reserve: ReservePctConfig | None = None,
    refresh_quota: Callable[[], Awaitable[None]] | None = None,
    stream_ping: float = DEFAULT_PING_SECONDS,
    stream_queue: int = DEFAULT_QUEUE_SIZE,
    chat_config: ChatConfig | None = None,
    chat_commands: ChatCommands | None = None,
    brains: BrainHost | None = None,
    configs: LoadedConfigs | None = None,
    models: ModelDirectory | None = None,
    permissions: PermissionBroker | None = None,
    personal: bool = False,
    request_stop: Callable[[], None] | None = None,
    asks: AskService | None = None,
    autostart: AutostartStore | None = None,
    console: ConsoleService | None = None,
) -> FastAPI:
    """Build the API for ``kernel``; ``port`` is the one the service listens on.

    ``personal`` builds the personal kernel's application (COOP-10): no commander files, no job
    manager, and only the routes of :data:`PERSONAL_ROUTES`; every other API path answers 404
    with the reason (T-087). The default builds the project API unchanged.

    ``git`` serves task diffs and ``can_steer`` tells whether a task's turn takes steering notes
    (both come from the running effects); ``wake_window`` is the coalescing window of
    ``/events/wait`` (CHT-10); ``stream_ping`` and ``stream_queue`` are the idle ping interval
    and the per-client queue size of ``/stream`` (CON-09); ``chat_config`` configures the group
    chat (CHT-03). ``chat_commands`` is the chat the brain host works with (made here when not
    given: a kernel has one chat) and ``brains`` the host of Claude and Gemini: it starts and
    stops with the application and its settings are served under ``/brains`` (WP4.4). ``models``
    is the directory of the models the CLIs offer (T-076; the brain host's when not given).
    ``permissions`` answers the permission-prompt calls of a hosted Claude (T-079).
    ``request_stop`` ends the personal service after ``POST /service:stop`` answered (T-092; by
    default it interrupts this process the way Ctrl+C does, so the normal shutdown runs).
    ``asks`` is the personal request queue (T-093); its routes exist only with it.
    ``autostart`` is where the personal service's login autostart is read (T-095, read only;
    the current user's Run key when not given).
    ``console`` is the personal Console V2 (T-136, architecture 13.7); ``None`` (the switch is
    off) keeps its routes answering 404 with the reason. Only the personal service has them.
    """
    directory = models or (
        brains.models
        if brains is not None
        else ModelDirectory(configs.global_config)
        if configs is not None
        else None
    )
    project = kernel.paths.events.parent.parent
    files = None if personal else CommanderFiles(project)
    quota = quota_config or QuotaConfig()
    config_reserve = default_reserve or ReservePctConfig(weekly=10, five_hour=10)

    def reserve_view() -> ReserveView:
        set_by_user = kernel.state.reserve
        held = config_reserve if set_by_user is None else set_by_user
        return ReserveView(
            five_hour=held.five_hour, weekly=held.weekly, is_default=set_by_user is None
        )

    hub = WakeHub()
    ledger = UsageLedger(kernel)
    if files is not None:
        kernel.subscribe(files.on_event)
    kernel.subscribe(hub.on_event)
    broadcaster = EventBroadcaster(stream_queue)
    kernel.subscribe(broadcaster.on_event)

    @asynccontextmanager
    async def lifespan(_: FastAPI) -> AsyncGenerator[None]:
        if files is not None:
            commander = files
            await asyncio.to_thread(lambda: commander.sync(kernel.events(), kernel.state))
        # Group chat: finish what a crash left half done (report lines, blind reveals).
        await asyncio.to_thread(lambda: reporter.sync(kernel.events()))
        await reporter.catch_up(kernel.events())
        await chat.recover()
        if permissions is not None:
            await permissions.recover()
        if directory is not None:
            directory.start()
        if brains is not None:
            await brains.start()
        try:
            yield
        finally:
            if brains is not None:
                await brains.stop()
            if directory is not None:
                await directory.aclose()

    app = FastAPI(
        title="Orchestra kernel",
        docs_url=None,
        redoc_url=None,
        openapi_url=None,
        lifespan=lifespan,
    )
    # The server ends open streams as soon as it is asked to stop (T-039, item 5).
    app.state.broadcaster = broadcaster
    commands = Commands(kernel, can_steer=can_steer, configs=configs, models=directory)
    chat = chat_commands or ChatCommands(commands, chat_config)
    reporter = ChatReporter(chat)
    kernel.subscribe(reporter.on_event)
    job_mgr = (
        None
        if personal
        else jobs
        if jobs is not None
        else JobManager(kernel.paths.events.parent.parent)
    )
    hosts = allowed_hosts(port)
    origins = allowed_origins(port)
    expected = token.encode("utf-8")
    expected_cookie = session_value(token).encode("utf-8")
    cookie_name = session_cookie_name(port)

    def bearer_ok(request: Request) -> bool | None:
        """``None``: no Authorization header; else whether its bearer token is right."""
        header = request.headers.get("authorization")
        if header is None:
            return None
        scheme, _, supplied = header.partition(" ")
        return scheme.lower() == "bearer" and hmac.compare_digest(
            supplied.strip().encode("utf-8"), expected
        )

    def cookie_ok(request: Request) -> bool:
        """The Console login cookie (personal service only), with the two anti-forgery checks:
        the custom header and, when a browser sent one, an Origin of this very service."""
        if not personal:
            return False
        supplied = request.cookies.get(cookie_name)
        if supplied is None or not hmac.compare_digest(supplied.encode("utf-8"), expected_cookie):
            return False
        if request.headers.get(SESSION_HEADER) != "1":
            return False
        origin = request.headers.get("origin")
        return origin is None or origin in origins

    # ------------------------------------------------------------------ guards

    @app.middleware("http")
    async def guard(request: Request, call_next: _Next) -> Response:
        host = request.headers.get("host", "")
        if host not in hosts:
            return error_response(
                403,
                "bad_host",
                f"the Host header {host!r} is not accepted",
                f"Connect to 127.0.0.1:{port} or localhost:{port}",
            )
        path = request.url.path
        # Only the API needs the token; the console page and its assets hold no secrets.
        if path.startswith(API_PREFIX) and path != f"{API_PREFIX}/health":
            bearer = bearer_ok(request)
            # A request that names a bearer token is judged by it alone; the cookie only
            # serves requests without one.
            if not (bearer if bearer is not None else cookie_ok(request)):
                return error_response(
                    401,
                    "unauthorized",
                    "the access token is missing or wrong",
                    "Send 'Authorization: Bearer <token>'; the token is in the 'token' file "
                    "of the Orchestra config directory. In a browser, run `orchestra chat` "
                    "once to log the page in again (a login from before an upgrade or from "
                    "another service does not carry over)",
                )
        return await call_next(request)

    # ------------------------------------------------------------------ errors

    @app.exception_handler(CommandRejectedError)
    async def rejected(_: Request, exc: CommandRejectedError) -> JSONResponse:
        return error_response(409, exc.code, exc.reason, exc.hint)

    @app.exception_handler(MainlineMergeError)
    async def mainline_failed(_: Request, exc: MainlineMergeError) -> JSONResponse:
        return error_response(409, exc.code, exc.reason, exc.hint)

    @app.exception_handler(AmbiguousMissionError)
    async def ambiguous(_: Request, exc: AmbiguousMissionError) -> JSONResponse:
        return error_response(409, exc.code, exc.reason, exc.hint)

    @app.exception_handler(NotFoundError)
    async def not_found(_: Request, exc: NotFoundError) -> JSONResponse:
        return error_response(404, exc.code, exc.reason, exc.hint)

    @app.exception_handler(InvalidInputError)
    async def invalid_input(_: Request, exc: InvalidInputError) -> JSONResponse:
        return error_response(422, exc.code, exc.reason, exc.hint)

    @app.exception_handler(RequestValidationError)
    async def invalid(_: Request, exc: RequestValidationError) -> JSONResponse:
        problems = "; ".join(
            f"{'.'.join(str(p) for p in err['loc'])}: {err['msg']}" for err in exc.errors()
        )
        return error_response(
            422,
            "invalid_request",
            f"the request is not valid ({problems})",
            "Fix the listed fields; the request shapes are in orchestra.schemas.api",
        )

    @app.exception_handler(HTTPException)
    async def http_error(_: Request, exc: HTTPException) -> JSONResponse:
        if exc.status_code == 404:
            return error_response(
                404,
                "not_found",
                "no such endpoint",
                f"See architecture.md 6.1; paths start {API_PREFIX}",
            )
        if exc.status_code == 405:
            return error_response(
                405, "invalid_request", "the method is not allowed here", "Check the HTTP method"
            )
        return error_response(
            exc.status_code, "invalid_request", str(exc.detail), "Check the request"
        )

    @app.exception_handler(Exception)
    async def internal(_: Request, exc: Exception) -> JSONResponse:
        log.error("unhandled error in the kernel API", exc_info=exc)
        return error_response(
            500,
            "internal",
            f"the kernel failed unexpectedly ({type(exc).__name__})",
            "Look at the kernel's log; if the state looks wrong, restart the kernel",
        )

    # ------------------------------------------------------------------ helpers

    async def actor_for(
        caller: Caller, mission: str | None, command: str, *, prove: bool = True
    ) -> Actor:
        """The actor of a command: the user at an entry, or a brain session (6.1).

        A session that holds the mission's seat must prove it with the seat token; otherwise the
        command is rejected here and a ``command.rejected`` is written. Claiming the seat is the
        one command that does not prove it: it is how a holder gets a token.
        """
        chosen = caller.entry or "cli"
        if chosen == "mcp":
            try:
                vendor = Vendor(caller.vendor or "")
            except ValueError:
                raise RequestValidationError(
                    [{"loc": ("header", HEADER_VENDOR), "msg": "must be claude, codex or agy"}]
                ) from None
            found = kernel.state.missions.get(mission) if mission else None
            hosted = (
                chat_entry_for(kernel.state, vendor, caller.session, caller.brain_entry)
                == CHAT_BRAIN_ENTRY
            )
            identity = resolve_brain(
                vendor, caller.session, caller.seat_token, found, mission, hosted=hosted
            )
            if prove and identity.token_problem is not None:
                raise await commands.refuse(
                    command,
                    identity.actor,
                    mission,
                    identity.token_problem,
                    "Call seat:claim again; the holder gets a new token that way",
                )
            return identity.actor
        if chosen not in ENTRIES:
            raise RequestValidationError(
                [{"loc": ("header", ENTRY_HEADER), "msg": "must be 'cli', 'console' or 'mcp'"}]
            )
        return UserActor(entry=chosen)

    def viewer_of(caller: Caller) -> Viewer:
        if caller.entry == "mcp" and caller.session:
            try:
                return Viewer(brain=(Vendor(caller.vendor or ""), caller.session))
            except ValueError:
                return Viewer()
        return Viewer()

    def mission_of_task(task_id: str) -> str:
        require_task(kernel.state, task_id)
        return kernel.state.tasks[task_id].spec.mission

    prefix = API_PREFIX

    # ------------------------------------------------------------------ reads

    @app.get(f"{prefix}/health")
    async def health() -> dict[str, Any]:
        return {"ok": True, "seq": kernel.state.seq}

    @app.get(f"{prefix}/project/autonomy")
    async def get_autonomy() -> AutonomyView:
        return AutonomyView(autonomy=kernel.state.autonomy)

    @app.put(f"{prefix}/project/autonomy")
    async def set_autonomy(body: AutonomyBody, caller: CallerDep) -> Receipt:
        actor = await actor_for(caller, None, "project.autonomy_set", prove=False)
        return receipt(await commands.set_autonomy(body.autonomy, actor=actor))

    @app.post(f"{prefix}/project/unattended")
    async def change_unattended(body: UnattendedBody, caller: CallerDep) -> UnattendedReceipt:
        actor = await actor_for(caller, None, f"unattended.{body.op}", prove=False)
        if body.op == "plan":
            event, approval = await commands.plan_unattended(body, actor=actor)
        elif body.op == "budget":
            event, approval = await commands.change_unattended_budget(body, actor=actor)
        elif body.op == "start":
            event, approval = await commands.start_unattended(actor=actor)
        else:
            event, approval = await commands.end_unattended(actor=actor)
        run = kernel.state.unattended
        if run is None:
            raise RuntimeError("an unattended change left no run record")
        return UnattendedReceipt(
            seq=event.seq,
            id=event.id,
            type=event.type,
            approval=approval,
            status=run.status,
            kernel_now=kernel.clock.now(),
            ends_at=run.ends_at,
        )

    @app.get(f"{prefix}/project/reserve")
    async def get_reserve() -> ReserveView:
        return reserve_view()

    @app.put(f"{prefix}/project/reserve")
    async def set_reserve(body: ReserveBody, caller: CallerDep) -> Receipt:
        actor = await actor_for(caller, None, "project.reserve_set", prove=False)
        return receipt(await commands.set_reserve(body.five_hour, body.weekly, actor=actor))

    @app.put(f"{prefix}/project/presence")
    async def set_presence(body: PresenceBody, caller: CallerDep) -> Receipt:
        """The user says they are away or back (T-079)."""
        actor = await actor_for(caller, None, "project.presence", prove=False)
        return receipt(await commands.set_presence(away=body.away, actor=actor))

    @app.post(f"{prefix}/permissions/ask")
    async def ask_permission(body: PermissionAskBody, caller: CallerDep) -> PermissionAskResult:
        """A hosted Claude's permission-prompt tool asks what its CLI may do (T-079). The call
        returns when the user has answered, or when the wait ran out."""
        actor = await actor_for(caller, None, "permissions.ask", prove=False)
        if permissions is None or not isinstance(actor, BrainActor):
            return PermissionAskResult(
                behavior="deny",
                message="Orchestra 不能向用户确认这一步: 它不是内核托管的大脑会话。",
            )
        answer = await permissions.ask_claude(actor, body.tool_name, body.input)
        if not answer.allow:
            return PermissionAskResult(behavior="deny", message=answer.message)
        return PermissionAskResult(behavior="allow", updated_input=body.input)

    @app.get(f"{prefix}/project/models")
    async def get_models() -> ModelCatalog:
        return model_catalog(configs, directory) if configs is not None else ModelCatalog()

    @app.post(f"{prefix}/project/models:refresh")
    async def refresh_models() -> ModelCatalog:
        """Read the vendors' model lists again (T-076); a list that cannot be read keeps the
        configured one and says why."""
        if configs is None or directory is None:
            return ModelCatalog()
        await directory.refresh()
        return model_catalog(configs, directory)

    @app.get(f"{prefix}/quota")
    async def get_quota() -> QuotaView:
        return quota_view(kernel.state, quota, opened_seq=kernel.restored.seq)

    @app.get(f"{prefix}/usage")
    async def get_usage(
        mission: str | None = None,
        range_: Annotated[UsageRange, Query(alias="range")] = UsageRange.WEEK,
    ) -> UsageView:
        """What the project's work used (QTA-09): all missions, or one."""
        if mission is not None:
            require_mission(kernel.state, mission)
        await ledger.sync()
        return aggregate_usage(
            ledger.entries,
            kernel.state,
            mission=mission,
            key=range_,
            now=kernel.clock.now(),
            config=quota,
            chat_measured_from=ledger.first_usage,
            first_brain_message=ledger.first_brain_message,
        )

    @app.post(f"{prefix}/quota:refresh")
    async def refresh_quota_endpoint() -> QuotaView:
        if refresh_quota is not None:
            await refresh_quota()
        return quota_view(kernel.state, quota, opened_seq=kernel.restored.seq)

    @app.get(f"{prefix}/status")
    async def status(
        caller: CallerDep, mission: str | None = None, scope: str | None = None
    ) -> StatusView:
        state = kernel.state
        if mission is not None:
            require_mission(state, mission)
        view = status_view(state, mission, everything=scope == "all", now=kernel.clock.now())
        if caller.entry == "mcp":
            # A model cannot answer a chat brain's tool question (T-082): do not show it one.
            shown = tuple(
                a for a in view.pending_approvals if a.kind != ApprovalKind.TOOL_PERMISSION.value
            )
            view = view.model_copy(update={"pending_approvals": shown})
        return view.model_copy(update={"project": project.name})

    @app.get(f"{prefix}/stats/tasks", response_model=None)
    async def get_task_stats(
        mission: str | None = None,
        format_: Annotated[Literal["json", "csv"], Query(alias="format")] = "json",
    ) -> list[TaskStatRow] | Response:
        """One row per work order (RTE-06): read-only, as JSON or as CSV text."""
        state = kernel.state
        if mission is not None:
            require_mission(state, mission)
        rows = task_stats(state, mission=mission)
        if format_ == "csv":
            return Response(
                content=stats_csv(rows).encode("utf-8"), media_type="text/csv; charset=utf-8"
            )
        return list(rows)

    @app.get(f"{prefix}/tasks/{{task_id}}")
    async def get_task(task_id: str) -> TaskDetail:
        state = kernel.state
        require_task(state, task_id)
        return task_detail(state.tasks[task_id])

    _register_raw_route(app, kernel, prefix)

    @app.get(f"{prefix}/events")
    async def get_events(
        after: Annotated[int, Query(ge=0)] = 0,
        limit: Annotated[int, Query(ge=1, le=MAX_EVENT_LIMIT)] = DEFAULT_EVENT_LIMIT,
    ) -> list[Event]:
        return await asyncio.to_thread(lambda: list(kernel.events(after, limit)))

    # ------------------------------------------------------------------ missions

    @app.post(f"{prefix}/missions", status_code=201)
    async def create_mission(
        spec: MissionSpec, caller: CallerDep, *, activate: bool = False
    ) -> Receipt:
        """Create a mission; with ``?activate=true`` it starts active, with no draft step."""
        actor = await actor_for(caller, spec.id, "missions.create")
        return receipt(await commands.create_mission(spec, actor=actor, active=activate))

    @app.patch(f"{prefix}/missions/{{mission_id}}", response_model=None)
    async def update_mission(
        mission_id: str, spec: MissionSpec, caller: CallerDep
    ) -> Receipt | JSONResponse:
        """Change the description. A change of the metrics is not applied: it becomes an
        approval (202) that applies it once the user agrees (DEC-03)."""
        require_mission(kernel.state, mission_id)
        actor = await actor_for(caller, mission_id, "missions.update")
        change = await commands.update_mission(mission_id, spec, actor=actor)
        if change.deferred:
            return deferred_answer(change.event)
        if change.approval is None:
            return receipt(change.event)
        body = ApprovalCreated(receipt=receipt(change.event), approval=change.approval)
        return JSONResponse(status_code=202, content=body.model_dump(mode="json"))

    @app.post(f"{prefix}/missions/{{mission_id}}/branches", status_code=201)
    async def create_branch(mission_id: str, body: BranchBody, caller: CallerDep) -> Receipt:
        actor = await actor_for(caller, mission_id, "missions.branches.create")
        return receipt(await commands.create_branch(mission_id, body, actor=actor))

    def seat_entry_of(actor: Actor, caller: Caller) -> str | None:
        if not isinstance(actor, BrainActor):
            return None
        return chat_entry_for(kernel.state, actor.vendor, actor.session, caller.brain_entry)

    @app.post(f"{prefix}/missions/{{mission_id}}:activate", response_model=None)
    async def activate_mission(
        mission_id: str, caller: CallerDep, body: ExpectBody | None = None
    ) -> LifecycleReceipt | JSONResponse:
        actor = await actor_for(caller, mission_id, "missions.activate")
        expected = body.expected_status if body is not None else None
        change = await commands.mission_lifecycle(
            mission_id,
            "activate",
            actor=actor,
            expected=expected,
            seat_entry=seat_entry_of(actor, caller),
        )
        if change.deferred:
            return deferred_answer(change.event)
        if change.approval is None:
            return lifecycle_receipt(change)
        res = ApprovalCreated(receipt=receipt(change.event), approval=change.approval)
        return JSONResponse(status_code=202, content=res.model_dump(mode="json"))

    @app.get(f"{prefix}/missions/{{mission_id}}/completion-preview")
    async def completion_preview(mission_id: str, caller: CallerDep) -> CompletionPreview:
        """What completing the mission would do now; changes nothing (T-047). It also says
        whether the caller confirms with the user in the chat first: only the mission's
        commander in ``auto`` mode does (T-051); everyone else goes straight to the card."""
        state = kernel.state
        require_mission(state, mission_id)
        impact = mission_completion_impact(state, mission_id)
        actor = await actor_for(caller, mission_id, "missions.completion_preview", prove=False)
        seat = state.missions[mission_id].seat
        confirm_in_chat = (
            state.autonomy is AutonomyLevel.AUTO
            and isinstance(actor, BrainActor)
            and seat is not None
            and same_session(actor, seat.holder)
        )

        def task(tid: str) -> PreviewTask:
            record = state.tasks[tid]
            return PreviewTask(id=tid, title=record.spec.title, status=record.status.value)

        return CompletionPreview(
            mission=mission_id,
            confirm_in_chat=confirm_in_chat,
            blocking=tuple(task(t) for t in impact.blocking),
            withdrawn=tuple(task(t) for t in impact.withdrawn),
            closed_approvals=tuple(
                PreviewApproval(
                    id=a, kind=state.approvals[a].kind.value, question=state.approvals[a].question
                )
                for a in impact.closed_approvals
            ),
        )

    @app.post(f"{prefix}/missions/{{mission_id}}:complete", response_model=None)
    async def complete_mission(
        mission_id: str, caller: CallerDep, body: CompleteBody | None = None
    ) -> CompletionReceipt | JSONResponse:
        actor = await actor_for(caller, mission_id, "missions.complete")
        change = await commands.mission_lifecycle(
            mission_id,
            "complete",
            actor=actor,
            expected=body.expected_status if body is not None else None,
            expected_impact=body.expected_impact if body is not None else None,
        )
        if change.deferred:
            return deferred_answer(change.event)
        if change.approval is not None:
            res = ApprovalCreated(receipt=receipt(change.event), approval=change.approval)
            return JSONResponse(status_code=202, content=res.model_dump(mode="json"))
        done = MissionCompleted.model_validate(change.event.payload)
        return CompletionReceipt(
            **receipt(change.event).model_dump(),
            withdrawn_tasks=done.withdrawn,
            closed_approvals=done.closed_approvals,
        )

    @app.post(f"{prefix}/missions/{{mission_id}}:reopen", response_model=None)
    async def reopen_mission(
        mission_id: str, caller: CallerDep, body: ExpectBody | None = None
    ) -> LifecycleReceipt | JSONResponse:
        actor = await actor_for(caller, mission_id, "missions.reopen")
        expected = body.expected_status if body is not None else None
        change = await commands.mission_lifecycle(
            mission_id,
            "reopen",
            actor=actor,
            expected=expected,
            seat_entry=seat_entry_of(actor, caller),
        )
        if change.deferred:
            return deferred_answer(change.event)
        if change.approval is None:
            return lifecycle_receipt(change)
        res = ApprovalCreated(receipt=receipt(change.event), approval=change.approval)
        return JSONResponse(status_code=202, content=res.model_dump(mode="json"))

    @app.post(f"{prefix}/missions/{{mission_id}}/branches/{{branch_id}}:complete")
    async def complete_branch(mission_id: str, branch_id: str, caller: CallerDep) -> Receipt:
        actor = await actor_for(caller, mission_id, "missions.branches.complete")
        return receipt(await commands.complete_branch(mission_id, branch_id, actor=actor))

    @app.post(f"{prefix}/missions/{{mission_id}}/branches/{{branch_id}}:reopen")
    async def reopen_branch(mission_id: str, branch_id: str, caller: CallerDep) -> Receipt:
        actor = await actor_for(caller, mission_id, "missions.branches.reopen")
        return receipt(await commands.reopen_branch(mission_id, branch_id, actor=actor))

    # ------------------------------------------------------------------ seats, branches

    @app.post(f"{prefix}/missions/{{mission_id}}/seat:claim")
    async def claim_seat(mission_id: str, caller: CallerDep) -> SeatGrant:
        require_mission(kernel.state, mission_id)
        actor = await actor_for(caller, mission_id, "seat.claim", prove=False)
        entry = None
        if isinstance(actor, BrainActor):
            entry = chat_entry_for(kernel.state, actor.vendor, actor.session, caller.brain_entry)
        if isinstance(actor, BrainActor) and actor.seat == mission_id:
            # It holds the seat and proved it: a new claim would only write a log line and
            # replace a token that still works.
            return SeatGrant(already_held=True)
        issued = await commands.claim_seat(mission_id, actor=actor, entry=entry)
        return SeatGrant(
            receipt=receipt(issued.event),
            token=issued.token,
            pending_approval=issued.pending_approval,
            deferred=issued.deferred,
        )

    @app.post(f"{prefix}/missions/{{mission_id}}/seat:release")
    async def release_seat(mission_id: str, body: SeatReleaseBody, caller: CallerDep) -> Receipt:
        require_mission(kernel.state, mission_id)
        actor = await actor_for(caller, mission_id, "seat.release")
        return receipt(await commands.release_seat(mission_id, body.reason, actor=actor))

    @app.post(f"{prefix}/missions/{{mission_id}}/seat:transfer")
    async def transfer_seat(mission_id: str, body: SeatTransferBody, caller: CallerDep) -> Receipt:
        require_mission(kernel.state, mission_id)
        actor = await actor_for(caller, mission_id, "seat.transfer")
        return receipt(
            await commands.transfer_seat(
                mission_id, body, actor=actor, seat_entry=seat_entry_of(actor, caller)
            )
        )

    @app.post(f"{prefix}/missions/{{mission_id}}/branches/{{branch_id}}:handover")
    async def hand_over_branch(
        mission_id: str, branch_id: str, body: HandoverBody, caller: CallerDep
    ) -> Receipt:
        require_mission(kernel.state, mission_id)
        actor = await actor_for(caller, mission_id, "branches.handover")
        return receipt(await commands.hand_over_branch(mission_id, branch_id, body, actor=actor))

    @app.post(f"{prefix}/missions/{{mission_id}}/relay")
    async def relay(mission_id: str, body: RelayBody, caller: CallerDep) -> Receipt:
        require_mission(kernel.state, mission_id)
        actor = await actor_for(caller, mission_id, "relay")
        return receipt(await commands.relay(mission_id, body, actor=actor))

    # ------------------------------------------------------------------ tasks

    async def settled(event: Event) -> TaskOutcome:
        """Where the submitted work order stands now. The scheduler runs on its own; give it a
        moment to place or defer the order so the caller learns the result at once (T-047)."""
        spec = TaskSubmitted.model_validate(event.payload).spec
        task_id = spec.id
        self_run = spec.routing.self_run
        unsettled = _SELF_UNSETTLED if self_run else _UNSETTLED
        for _ in range(SELF_SETTLE_POLLS if self_run else SETTLE_POLLS):
            record = kernel.state.tasks[task_id]
            if record.status not in unsettled or record.deferred_reason is not None:
                break
            await asyncio.sleep(SETTLE_STEP)
        record = kernel.state.tasks[task_id]
        return TaskOutcome(
            task=task_id,
            status=record.status.value,
            deferred_reason=record.deferred_reason,
            vendor=record.vendor if record.status is not TaskStatus.READY else None,
            model=record.model if record.status is not TaskStatus.READY else None,
            worktree=record.worktree if record.status is TaskStatus.RUNNING else None,
        )

    @app.post(f"{prefix}/tasks", status_code=201)
    async def submit_task(spec: TaskSubmission, caller: CallerDep) -> TaskReceipt:
        actor = await actor_for(caller, spec.mission, "tasks.submit")
        event = await commands.submit_task(spec, actor=actor)
        outcome = await settled(event)
        return TaskReceipt(**receipt(event).model_dump(), **outcome.model_dump())

    def failed_item(key: str, exc: CommandError) -> BatchItemResult:
        error = ApiError(code=exc.code, reason=exc.reason, hint=exc.hint)
        return BatchItemResult(key=key, ok=False, error=error)

    @app.post(f"{prefix}/tasks:dispatch_batch", status_code=200)
    async def dispatch_batch(body: DispatchBatchBody, caller: CallerDep) -> BatchResult:
        """Several work orders in one call: each is its own command and event, in order. An item
        that fails (bad spec, refused by the rules) is reported and the rest still run."""
        results: list[BatchItemResult] = []
        refused: dict[str, CommandError] = {}
        for index, raw in enumerate(body.tasks, start=1):
            key = str(raw.get("id") or f"#{index}")
            try:
                spec = TaskSubmission.model_validate(raw)
            except ValidationError as exc:
                problems = "; ".join(
                    f"{'.'.join(str(p) for p in err['loc'])}: {err['msg']}" for err in exc.errors()
                )
                error = ApiError(
                    code="invalid_request",
                    reason=f"the work order is not valid ({problems})",
                    hint="Fix the listed fields; the fields are those of task_dispatch",
                )
                results.append(BatchItemResult(key=key, ok=False, error=error))
                continue
            if spec.mission in refused:  # the same refusal: do not log it again for every item
                results.append(failed_item(key, refused[spec.mission]))
                continue
            try:
                actor = await actor_for(caller, spec.mission, "tasks.submit")
            except CommandError as exc:
                refused[spec.mission] = exc
                results.append(failed_item(key, exc))
                continue
            try:
                event = await commands.submit_task(spec, actor=actor)
            except CommandError as exc:
                results.append(failed_item(key, exc))
                continue
            outcome = await settled(event)
            results.append(
                BatchItemResult(key=outcome.task, ok=True, receipt=receipt(event), outcome=outcome)
            )
        return BatchResult(items=tuple(results))

    @app.post(f"{prefix}/tasks:cancel_batch", status_code=200)
    async def cancel_batch(body: CancelBatchBody, caller: CallerDep) -> BatchResult:
        """Cancel several work orders in one call, one ``task.cancelled`` each (T-045)."""
        results: list[BatchItemResult] = []
        refused: dict[str, CommandError] = {}
        for task_id in body.task_ids:
            try:
                mission = mission_of_task(task_id)
                if mission in refused:
                    raise refused[mission]
                try:
                    actor = await actor_for(caller, mission, "tasks.cancel")
                except CommandError as exc:
                    refused[mission] = exc
                    raise
                event = await commands.cancel_task(task_id, body.reason, actor=actor)
            except CommandError as exc:
                results.append(failed_item(task_id, exc))
                continue
            results.append(BatchItemResult(key=task_id, ok=True, receipt=receipt(event)))
        return BatchResult(items=tuple(results))

    @app.post(f"{prefix}/tasks/{{task_id}}:cancel")
    async def cancel_task(task_id: str, body: ReasonBody, caller: CallerDep) -> Receipt:
        actor = await actor_for(caller, mission_of_task(task_id), "tasks.cancel")
        return receipt(await commands.cancel_task(task_id, body.reason, actor=actor))

    @app.post(f"{prefix}/tasks/{{task_id}}:deliver")
    async def deliver_task(task_id: str, body: DeliverBody, caller: CallerDep) -> Receipt:
        actor = await actor_for(caller, mission_of_task(task_id), "tasks.deliver")
        return receipt(await commands.deliver_task(task_id, body, actor=actor))

    @app.post(f"{prefix}/tasks/{{task_id}}:retry")
    async def retry_task(task_id: str, body: RetryBody, caller: CallerDep) -> RetryReceipt:
        actor = await actor_for(caller, mission_of_task(task_id), "tasks.retry")
        event, expected, escalated = await commands.retry_task(
            task_id, body.reason, actor=actor, escalate=body.escalate, max_tier=body.max_tier
        )
        return RetryReceipt(
            seq=event.seq,
            id=event.id,
            type=event.type,
            next_route=expected,
            escalated=escalated,
        )

    @app.post(f"{prefix}/tasks/{{task_id}}:review")
    async def review_task(
        task_id: str, caller: CallerDep, body: ReviewBody | None = None
    ) -> Receipt:
        actor = await actor_for(caller, mission_of_task(task_id), "tasks.review")
        vendor = body.vendor if body is not None else None
        return receipt(await commands.review_task(task_id, actor=actor, vendor=vendor))

    @app.post(f"{prefix}/tasks/{{task_id}}:answer")
    async def answer_task(task_id: str, body: AnswerBody, caller: CallerDep) -> Receipt:
        actor = await actor_for(caller, mission_of_task(task_id), "tasks.answer")
        return receipt(await commands.answer_task(task_id, body.answer, actor=actor))

    @app.post(f"{prefix}/tasks/{{task_id}}:steer")
    async def steer_task(task_id: str, body: SteerBody, caller: CallerDep) -> Receipt:
        actor = await actor_for(caller, mission_of_task(task_id), "tasks.steer")
        return receipt(await commands.steer_task(task_id, body.text, actor=actor))

    @app.get(f"{prefix}/tasks/{{task_id}}/diff", response_model=None)
    async def task_diff(task_id: str) -> TaskDiffResponse | JSONResponse:
        state = kernel.state
        require_task(state, task_id)
        record = state.tasks[task_id]
        if git is None:
            return error_response(
                503,
                "unavailable",
                "this kernel was started without git access, so it cannot show diffs",
                "Start the kernel with 'orchestra serve'",
            )
        if record.attempts == 0:
            raise NotFoundError(
                f"task {task_id} has not been dispatched, so it has no changes yet",
                "Wait until the task runs; GET /api/v1/tasks/{id} shows its status",
            )
        try:
            patch = await git.task_diff(record.spec.mission, task_id)
        except GitOpsError as exc:
            return error_response(
                409,
                "git_unavailable",
                f"the task's checkout cannot be read ({exc})",
                "The worktree may have been cleaned up; read the report or the task branch",
            )
        return TaskDiffResponse(task=task_id, patch=patch)

    # ------------------------------------------------------------------ decisions, approvals

    @app.post(f"{prefix}/missions/{{mission_id}}/decisions", status_code=201)
    async def record_decision(
        mission_id: str, body: DecisionDraft, caller: CallerDep
    ) -> DecisionCreated:
        require_mission(kernel.state, mission_id)
        actor = await actor_for(caller, mission_id, "decisions.record")
        event, ref = await commands.record_decision(mission_id, body, actor=actor)
        return DecisionCreated(receipt=receipt(event), decision=ref)

    @app.post(f"{prefix}/decisions/{{decision_id}}:supersede")
    async def supersede_decision(
        decision_id: str, body: SupersedeBody, caller: CallerDep
    ) -> DecisionCreated:
        found = kernel.state.decisions.get(decision_id)
        mission = found.versions[-1].record.mission if found is not None else None
        actor = await actor_for(caller, mission, "decisions.supersede")
        event, ref = await commands.supersede_decision(decision_id, body, actor=actor)
        return DecisionCreated(receipt=receipt(event), decision=ref)

    @app.post(f"{prefix}/mission-proposals", status_code=201, response_model=None)
    async def propose_mission(
        body: MissionProposalSpec, caller: CallerDep
    ) -> ApprovalCreated | MissionProposalResponse:
        actor = await actor_for(caller, None, "approvals.propose_mission", prove=False)
        seat_entry = None
        if isinstance(actor, BrainActor):
            seat_entry = chat_entry_for(
                kernel.state, actor.vendor, actor.session, caller.brain_entry
            )
        outcome = await commands.propose_mission(body, actor=actor, seat_entry=seat_entry)
        if outcome.deferred:
            return MissionProposalResponse(
                receipt=receipt(outcome.event), deferred=True, note=DEFERRED_NOTE
            )
        if outcome.approval is not None:
            return ApprovalCreated(receipt=receipt(outcome.event), approval=outcome.approval)
        return MissionProposalResponse(
            receipt=receipt(outcome.event),
            mission=outcome.mission,
            activated=outcome.activated,
            seat_held=outcome.seat_held,
            seat_token=outcome.seat_token,
            note=outcome.note,
        )

    @app.post(f"{prefix}/missions/{{mission_id}}/approvals", status_code=201, response_model=None)
    async def request_approval(
        mission_id: str, body: ApprovalBody, caller: CallerDep
    ) -> ApprovalCreated | JSONResponse:
        require_mission(kernel.state, mission_id)
        actor = await actor_for(caller, mission_id, "approvals.request")
        event, approval = await commands.request_approval(mission_id, body, actor=actor)
        if approval is None:
            return deferred_answer(event)
        return ApprovalCreated(receipt=receipt(event), approval=approval)

    @app.post(f"{prefix}/missions/{{mission_id}}/repo-init", status_code=201, response_model=None)
    async def request_repo_init(
        mission_id: str, body: RepoInitRequestBody, caller: CallerDep
    ) -> ApprovalCreated | JSONResponse:
        require_mission(kernel.state, mission_id)
        actor = await actor_for(caller, mission_id, "approvals.repo_init")
        event, approval = await commands.request_repo_init(
            mission_id, commit_message=body.commit_message, actor=actor
        )
        if approval is None:
            return deferred_answer(event)
        return ApprovalCreated(receipt=receipt(event), approval=approval)

    @app.get(f"{prefix}/approvals/{{approval_id}}")
    async def get_approval(approval_id: str) -> ApprovalDetail:
        approval = kernel.state.approvals.get(approval_id)
        if approval is None:
            raise NotFoundError(
                f"approval {approval_id} does not exist",
                "Check the approval id; GET /api/v1/status lists the pending approvals",
            )
        evidence = None
        seq = approval.utterance_seq
        if seq is not None:
            event = await asyncio.to_thread(lambda: next(kernel.events(seq - 1, limit=1), None))
            if event is not None and event.seq == seq and event.type is EventType.USER_UTTERANCE:
                p = UserUtterance.model_validate(event.payload)
                evidence = UtteranceEvidence(
                    seq=event.seq,
                    at=event.ts,
                    harness=p.harness,
                    session_key=p.session_key,
                    text=p.text,
                )
        text = None
        if approval.requirements_sha256 is not None and approval.mission is not None:
            text = await requirements_text(
                kernel.paths.events.parent, approval.mission, approval.requirements_sha256
            )
        return ApprovalDetail(
            summary=approval_summary(approval_id, approval, kernel.state),
            status=approval.status.value,
            consent=approval.consent,
            requirements_sha256=approval.requirements_sha256,
            requirements_text=text,
            evidence=evidence,
        )

    @app.post(f"{prefix}/approvals/{{approval_id}}:resolve")
    async def resolve_approval(
        approval_id: str, body: ApprovalResolveBody, caller: CallerDep
    ) -> Receipt:
        found = kernel.state.approvals.get(approval_id)
        mission_scope = found.mission if found is not None else None
        actor = await actor_for(
            caller, mission_scope, "approvals.resolve", prove=mission_scope is not None
        )
        return receipt(await commands.resolve_approval(approval_id, body, actor=actor))

    @app.post(f"{prefix}/missions/{{mission_id}}/proposals", status_code=201)
    async def propose(mission_id: str, body: ProposalBody, caller: CallerDep) -> Receipt:
        actor = await actor_for(caller, mission_id, "proposals.make", prove=False)
        return receipt(await commands.propose(mission_id, body, actor=actor))

    @app.post(f"{prefix}/utterances", status_code=201)
    async def record_utterance(
        body: UtteranceBody, caller: CallerDep, response: Response
    ) -> Receipt | UtteranceIgnored:
        actor = await actor_for(caller, body.mission, "utterances.record", prove=False)
        if isinstance(actor, BrainActor) and (
            actor.vendor is not body.harness
            or (caller.session is not None and caller.session != body.session_key)
        ):
            raise await commands.refuse(
                "utterances.record",
                actor,
                body.mission,
                "the hook identity differs from the request",
                "Send the same harness and session id in the utterance and identity headers.",
            )
        event = await commands.record_utterance(body)
        if event is None:
            response.status_code = 200
            return UtteranceIgnored(
                reason="this session is a chat brain the kernel hosts; its messages are not "
                "the user's words, so none was recorded"
            )
        return receipt(event)

    # ------------------------------------------------------------------ knowledge, plans

    @app.post(f"{prefix}/missions/{{mission_id}}/knowledge", status_code=201)
    async def write_knowledge(mission_id: str, body: KnowledgeBody, caller: CallerDep) -> Receipt:
        require_mission(kernel.state, mission_id)
        actor = await actor_for(caller, mission_id, "knowledge.write")
        return receipt(await commands.write_knowledge(mission_id, body, actor=actor))

    @app.get(f"{prefix}/missions/{{mission_id}}/docs")
    async def list_docs(mission_id: str) -> DocList:
        return await commands.list_docs(mission_id)

    @app.get(f"{prefix}/missions/{{mission_id}}/docs/{{name:path}}")
    async def read_doc(mission_id: str, name: str) -> DocView:
        return await commands.read_doc(mission_id, name)

    @app.put(f"{prefix}/missions/{{mission_id}}/docs/{{name:path}}", status_code=201)
    async def write_doc(mission_id: str, name: str, body: DocBody, caller: CallerDep) -> DocWritten:
        require_mission(kernel.state, mission_id)
        actor = await actor_for(caller, mission_id, "docs.write")
        event, digest, approval = await commands.write_doc(mission_id, name, body, actor=actor)
        return DocWritten(receipt=receipt(event), sha256=digest, approval=approval)

    @app.post(f"{prefix}/missions/{{mission_id}}/plans")
    async def update_plan(mission_id: str, body: PlanBody, caller: CallerDep) -> Receipt:
        require_mission(kernel.state, mission_id)
        actor = await actor_for(caller, mission_id, "plans.update")
        return receipt(await commands.update_plan(mission_id, body, actor=actor))

    @app.post(f"{prefix}/missions/{{mission_id}}/scoreboard")
    async def change_scoreboard(
        mission_id: str, body: ScoreboardBody, caller: CallerDep
    ) -> ScoreboardReceipt:
        require_mission(kernel.state, mission_id)
        actor = await actor_for(caller, mission_id, "scoreboard.change")
        event, item = await commands.change_scoreboard(mission_id, body, actor=actor)
        return ScoreboardReceipt(seq=event.seq, id=event.id, type=event.type, item=item)

    # ------------------------------------------------------------------ integrations

    @app.post(f"{prefix}/integrations", status_code=201)
    async def request_integration(
        body: IntegrationBody, caller: CallerDep
    ) -> Receipt | MainlineMergeReceipt:
        if body.approval is not None:
            found = kernel.state.approvals.get(body.approval)
            scope = found.mission if found is not None else None
            actor = await actor_for(caller, scope, "mainline.merge", prove=scope is not None)
            outcome = await commands.merge_main(body.approval, actor=actor)
            merge = outcome.merge
            return MainlineMergeReceipt(
                **receipt(outcome.event).model_dump(),
                mainline=merge.mainline,
                branch=merge.branch,
                commit=merge.commit or "",
                fast_forward=merge.fast_forward,
                already_merged=merge.already_merged,
                skills_committed=merge.skills_committed,
            )
        assert body.task is not None  # noqa: S101 - IntegrationBody names a task or an approval
        actor = await actor_for(caller, mission_of_task(body.task), "integrations.request")
        return receipt(await commands.integrate_task(body.task, actor=actor))

    # ------------------------------------------------------------------ pending, wake-up

    async def pending(
        after: int, mission: str | None, caller: Caller, *, wait_s: float | None
    ) -> PendingSummary:
        """What the caller has not seen. With ``wait_s``: wait for it (CHT-10)."""
        if mission is not None:
            require_mission(kernel.state, mission)
        viewer = viewer_of(caller)
        loop = asyncio.get_running_loop()
        deadline = None if wait_s is None else loop.time() + wait_s
        while True:
            changed = hub.current()
            state = kernel.state
            latest = state.seq
            events = await asyncio.to_thread(lambda: list(kernel.events(after)))
            if deadline is None:
                return summarize(
                    after, latest, relevant_events(events, state, viewer, mission), state
                )
            # A long poll returns only on what would wake a hosted commander (T-061); the
            # informational events it has seen ride along.
            relevant = native_relevant_events(events, state, viewer, mission)
            wakers = [e for e in relevant if is_wake_event(e)]
            quiet = is_quiet(state, mission)
            decision = decide_wake(wakers, kernel.clock.now(), wake_window, quiet=quiet)
            if decision.ready:
                return summarize(after, latest, relevant, state)
            remaining = deadline - loop.time()
            if remaining <= 0:
                return summarize(after, after, [])
            pause = remaining
            if decision.wait is not None:
                pause = min(remaining, decision.wait.total_seconds())
            with suppress(TimeoutError):
                await asyncio.wait_for(changed.wait(), pause)

    @app.get(f"{prefix}/pending")
    async def get_pending(
        caller: CallerDep, after: Annotated[int, Query(ge=0)] = 0, mission: str | None = None
    ) -> PendingSummary:
        return await pending(after, mission, caller, wait_s=None)

    @app.get(f"{prefix}/events/wait-estimate")
    async def wait_estimate(mission: str | None = None) -> WaitEstimate:
        if mission is not None:
            require_mission(kernel.state, mission)
        return estimate_wait(kernel.state, kernel.clock.now(), mission)

    @app.get(f"{prefix}/events/wait")
    async def wait_events(
        caller: CallerDep,
        after: Annotated[int, Query(ge=0)] = 0,
        mission: str | None = None,
        wait_s: Annotated[
            float, Query(alias="timeout", ge=0, le=MAX_WAIT_SECONDS)
        ] = DEFAULT_WAIT_SECONDS,
    ) -> PendingSummary:
        return await pending(after, mission, caller, wait_s=wait_s)

    # ------------------------------------------------------------------ console (CON-02/03/09)

    @app.get(f"{prefix}/stream")
    async def stream_events(
        after: Annotated[int, Query(ge=0)] = 0,
        thread: Annotated[str | None, Query()] = None,
        last_event_id: Annotated[str | None, Header(alias="Last-Event-ID")] = None,
    ) -> StreamingResponse:
        cursor = resume_cursor(after, last_event_id)
        return StreamingResponse(
            broadcaster.frames(kernel, cursor, stream_ping, thread=thread),
            media_type="text/event-stream",
            headers={"Cache-Control": "no-cache", "X-Accel-Buffering": "no"},
        )

    @app.get(f"{prefix}/files/{{path:path}}")
    async def get_file(path: str) -> Response:
        target = resolve_readable(project, path)
        if target is None:
            return error_response(
                403,
                "forbidden",
                "only files under .orchestra/ of the project can be read",
                "Ask for a project-relative path that starts with .orchestra/",
            )
        if not target.is_file():
            return error_response(
                404,
                "not_found",
                f"there is no file at {path!r}",
                "Check the path; uploads and render output live under .orchestra/",
            )
        media = mimetypes.guess_type(target.name)[0] or "application/octet-stream"
        return FileResponse(target, media_type=media, headers={"X-Content-Type-Options": "nosniff"})

    @app.post(f"{prefix}/uploads", status_code=201, response_model=UploadReceipt)
    async def upload(
        request: Request,
        filename: Annotated[str | None, Header(alias="X-Filename")] = None,
        content_type: Annotated[str | None, Header(alias="Content-Type")] = None,
    ) -> UploadReceipt | JSONResponse:
        too_big = error_response(
            413,
            "too_large",
            f"the file is larger than the {UPLOAD_MAX_BYTES // (1024 * 1024)} MiB limit",
            "Send a smaller file, or put it in the project folder by hand",
        )
        declared = request.headers.get("content-length", "")
        if declared.isdigit() and int(declared) > UPLOAD_MAX_BYTES:
            return too_big
        chunks: list[bytes] = []
        size = 0
        async for chunk in request.stream():
            size += len(chunk)
            if size > UPLOAD_MAX_BYTES:
                return too_big
            chunks.append(chunk)
        name = sanitize_name(unquote(filename or "", errors="replace"))
        target = upload_target(project, name, kernel.clock.now())
        await asyncio.to_thread(target.write_bytes, b"".join(chunks))
        media = (content_type or "").strip() or "application/octet-stream"
        return UploadReceipt(
            path=target.relative_to(project).as_posix(),
            name=name,
            size=size,
            media_type=media,
            kind=kind_of(name, media),
        )

    # ------------------------------------------------------------------ console preferences
    prefs_store = PrefsStore(project)

    @app.get(f"{prefix}/console/prefs")
    async def get_console_prefs() -> ConsolePrefs:
        saved = await asyncio.to_thread(prefs_store.read)
        return ConsolePrefs(exists=saved is not None, values=saved or {})

    @app.put(f"{prefix}/console/prefs", response_model=None)
    async def put_console_prefs(request: Request) -> ConsolePrefs | JSONResponse:
        too_big = error_response(
            413,
            "too_large",
            f"the preferences are larger than the {PREFS_MAX_BYTES // 1024} KB limit",
            "Send fewer or smaller values; the console keeps its small settings only",
        )
        raw = b""
        async for chunk in request.stream():
            raw += chunk
            if len(raw) > PREFS_MAX_BYTES * 2:
                return too_big
        try:
            update = ConsolePrefsUpdate.model_validate_json(raw)
        except ValidationError:
            return error_response(
                422,
                "invalid_request",
                "the preferences update is not valid",
                'Send JSON like {"values": {"key": ...}, "remove": ["key"]}',
            )
        try:
            saved = await asyncio.to_thread(prefs_store.update, update.values, update.remove)
        except PrefsTooLargeError as exc:
            return error_response(413, "too_large", exc.reason, exc.hint)
        except OSError as exc:
            return error_response(
                500,
                "write_failed",
                f"the preferences could not be saved: {exc}",
                "Check that the project's .orchestra folder is writable",
            )
        return ConsolePrefs(exists=True, values=saved)

    # ------------------------------------------------------------------ skills (T-084)

    @app.get(f"{prefix}/skills/status")
    async def get_skill_status() -> SkillStatusView:
        return await asyncio.to_thread(skill_status, project)

    @app.post(f"{prefix}/skills:install", response_model=None)
    async def install_project_skills(caller: CallerDep) -> SkillStatusView | JSONResponse:
        # A click of the user in the console: it writes files into their repository, so neither
        # a brain (the MCP entry) nor a script's default entry may do it.
        if caller.entry != "console":
            return error_response(
                403,
                "forbidden",
                "the skills are installed by the user from the console, not by this caller",
                "Click the install button in the console, or run `orchestra plugin install`",
            )
        try:
            return await asyncio.to_thread(install_skills, project)
        except OSError as exc:
            return error_response(
                500,
                "write_failed",
                f"the skill files could not be written: {exc}",
                "Check that the project folder is writable, then try again",
            )

    # ------------------------------------------------------------------ jobs
    if personal:
        _register_personal_routes(
            app,
            kernel,
            prefix,
            directory=directory,
            quota=quota,
            request_stop=request_stop or interrupt_this_process,
            asks=asks,
            autostart=autostart,
            console=console,
        )
        _register_session_routes(app, prefix, session_value(token), cookie_name)
        _restrict_to_personal(app, prefix)
        # Console V2 (T-136): its page, or why it is missing; plain routes, kept by the filter.
        register_v2_page(app, STATIC_DIR)
        # The personal console (T-095): its page and assets, after the API routes.
        app.mount("/", _PersonalConsoleFiles(directory=STATIC_DIR, html=True), name="console")
        return app
    if job_mgr is not None:
        _register_job_routes(app, kernel, job_mgr, prefix)
    register_chat_routes(app, chat, brains)
    if brains is not None:
        register_brain_routes(app, brains)

    # Last, so every API route above wins over the static files.
    app.mount("/", _ConsoleFiles(directory=STATIC_DIR, html=True), name="console")
    return app


PERSONAL_ROUTES: frozenset[tuple[str, str]] = frozenset(
    {
        ("GET", "/health"),
        ("GET", "/status"),
        ("GET", "/quota"),
        ("POST", "/quota:refresh"),
        ("GET", "/usage"),
        ("GET", "/events"),
        ("GET", "/stream"),
        ("GET", "/project/models"),
        ("POST", "/project/models:refresh"),
        ("GET", "/service"),
        ("GET", "/service/status"),
        ("POST", "/service:stop"),
        ("GET", SESSION_PATH),
        ("POST", SESSION_PATH),
        ("GET", "/models"),
        ("PUT", "/models/defaults/{vendor}"),
        ("DELETE", "/models/defaults/{vendor}"),
        *ASK_ROUTES,
        *CONSOLE_ROUTES,
    }
)
"""The (method, path below ``/api/v1``) pairs the personal kernel serves (COOP-10). A route not
listed here is removed, so a new project route never reaches the personal service by default."""


PERSONAL_CAPABILITIES: tuple[str, ...] = ("models", "stop", "ask", "delivery", "console")
"""What the personal service serves (``GET /service``); ``ask`` only with a request queue,
``console`` only with Console V2 switched on (T-136)."""

STOP_DELAY_SECONDS = 0.2
"""How long the service waits after answering ``POST /service:stop`` before it stops."""


def interrupt_this_process() -> None:
    """Stop this process the way Ctrl+C does: the server's signal handler starts the normal
    shutdown (connections drained, ``kernel.json`` removed, drivers closed)."""
    signal.raise_signal(signal.SIGINT)


def running_asks(state: KernelState) -> tuple[RunningAsk, ...]:
    """The personal requests not finished yet (queued or running); the service lists these
    before it stops (T-093)."""
    return unfinished_asks(state)


def _register_personal_routes(
    app: FastAPI,
    kernel: Kernel,
    prefix: str,
    *,
    directory: ModelDirectory | None,
    quota: QuotaConfig,
    request_stop: Callable[[], None],
    asks: AskService | None = None,
    autostart: AutostartStore | None = None,
    console: ConsoleService | None = None,
) -> None:
    """The routes only the personal service has (T-092): itself, its stop, the model
    directory, and (T-093) its personal requests when it runs a request queue; (T-095) what the
    personal console adds: the service's status and setting each vendor's default model;
    (T-136) Console V2, whose routes answer 404 with the reason while it is switched off."""
    state_dir = kernel.paths.events.parent.parent
    capabilities = tuple(
        c
        for c in PERSONAL_CAPABILITIES
        if (c not in ("ask", "delivery") or asks is not None)
        and (c != "console" or console is not None)
    )
    register_console_routes(app, prefix, console)
    started_at = kernel.clock.now()
    defaults_lock = asyncio.Lock()
    if asks is not None:
        register_ask_routes(
            app,
            prefix,
            asks,
            state=lambda: kernel.state,
            state_dir=state_dir,
            now=kernel.clock.now,
        )

    def info() -> ServiceInfo:
        return ServiceInfo(
            pid=os.getpid(),
            state_dir=str(state_dir),
            version=__version__,
            capabilities=capabilities,
            running=running_asks(kernel.state),
        )

    @app.get(f"{prefix}/service")
    async def get_service() -> ServiceInfo:
        return info()

    @app.post(f"{prefix}/service:stop")
    async def stop_service(body: ServiceStopBody) -> ServiceStopResult:
        """Stop after answering. With requests still running and no confirmation it only
        lists them (``stopping: false``) and keeps running."""
        running = running_asks(kernel.state)
        if running and not body.confirm_running:
            return ServiceStopResult(
                stopping=False,
                running=running,
                reason=(
                    f"{len(running)} 项个人请求仍在运行; 停止后它们会结束, "
                    "下次启动时记为 interrupted, 不会重新派发"
                ),
            )
        asyncio.get_running_loop().call_later(STOP_DELAY_SECONDS, request_stop)
        return ServiceStopResult(stopping=True, running=running)

    @app.get(f"{prefix}/models")
    async def get_model_directory(vendor: str | None = None) -> ModelDirectoryView:
        """The models, defaults and quota pools (COOP-20); reading it starts no model."""
        only: Vendor | None = None
        if vendor is not None:
            try:
                only = parse_target(vendor)
            except ValueError as exc:
                raise InvalidInputError(str(exc), "Use claude, codex, agy or gemini") from exc
        try:
            defaults = await asyncio.to_thread(load_ask_defaults, state_dir)
        except AskDefaultsError as exc:
            raise InvalidInputError(exc.reason, exc.hint) from exc
        return personal_model_directory(
            directory,
            kernel.state,
            quota,
            defaults,
            now=kernel.clock.now(),
            only=only,
        )

    @app.get(f"{prefix}/service/status")
    async def get_service_status() -> PersonalServiceView:
        """What the personal console shows about the service (T-095): version, uptime,
        unfinished requests and whether login autostart is installed (read only)."""
        store = autostart if autostart is not None else _run_key_store()
        installed = await asyncio.to_thread(read_autostart, store)
        now = kernel.clock.now()
        return PersonalServiceView(
            pid=os.getpid(),
            version=__version__,
            state_dir=str(state_dir),
            started_at=started_at,
            uptime_seconds=max(0.0, (now - started_at).total_seconds()),
            running=running_asks(kernel.state),
            autostart=installed,
            autostart_location=f"{store.location}\\{AUTOSTART_NAME}",
        )

    async def change_default(vendor: str, change: Callable[[AskDefaults], AskDefaults]) -> None:
        async with defaults_lock:
            try:
                defaults = await asyncio.to_thread(load_ask_defaults, state_dir)
                await asyncio.to_thread(save_ask_defaults, state_dir, change(defaults))
            except AskDefaultsError as exc:
                raise InvalidInputError(exc.reason, exc.hint) from exc
        log.info("personal default model of %s changed over HTTP", vendor)

    @app.put(f"{prefix}/models/defaults/{{vendor}}")
    async def set_default_model(vendor: str, body: DefaultModelBody) -> ModelDirectoryView:
        """Set one vendor's default model in ``ask-defaults.json``, the file ``orchestra models
        set-default`` writes (COOP-19); other vendors are unchanged. A cautious model needs
        ``confirm_cautious``."""
        target = _vendor_of(vendor)
        view = await get_model_directory(target.value)
        choice = choose_default(view, target, body, now=kernel.clock.now())
        await change_default(
            target.value,
            lambda d: d.model_copy(update={"default_models": {**d.default_models, target: choice}}),
        )
        return await get_model_directory(target.value)

    @app.delete(f"{prefix}/models/defaults/{{vendor}}")
    async def reset_default_model(vendor: str) -> ModelDirectoryView:
        """Forget one vendor's default (like ``orchestra models reset-default``): it then uses
        the vendor's own default. Other vendors are unchanged."""
        target = _vendor_of(vendor)
        await change_default(
            target.value,
            lambda d: d.model_copy(
                update={
                    "default_models": {v: c for v, c in d.default_models.items() if v is not target}
                }
            ),
        )
        return await get_model_directory(target.value)


def _run_key_store() -> AutostartStore:
    from orchestra.autostart import RunKeyStore  # noqa: PLC0415 - read only when asked

    return RunKeyStore()


def read_autostart(store: AutostartStore) -> bool | None:
    """Whether the personal service's login autostart is installed; ``None`` when unreadable."""
    try:
        return store.read(AUTOSTART_NAME) is not None
    except AutostartError:
        return None


def _vendor_of(text: str) -> Vendor:
    try:
        return parse_target(text)
    except ValueError as exc:
        raise InvalidInputError(str(exc), "Use claude, codex, agy or gemini") from exc


def choose_default(
    view: ModelDirectoryView, vendor: Vendor, body: DefaultModelBody, *, now: datetime
) -> DefaultModelChoice:
    """The default ``body`` asks for, checked as ``orchestra models set-default`` checks it: the
    model must be listed for ``vendor``, and a cautious one needs the user's confirmation
    (COOP-19, ACC-10). Pure; raises :class:`InvalidInputError` with the reason."""
    listed = next((v for v in view.vendors if v.vendor is vendor), None)
    models = listed.models if listed is not None else ()
    found = next((m for m in models if body.model in {m.key, m.id}), None)
    if found is None:
        known = ", ".join(m.key for m in models) or "none"
        raise InvalidInputError(
            f"{vendor.value} has no model '{body.model}'",
            f"Choose one of: {known} (see GET /api/v1/models?vendor={vendor.value})",
        )
    if found.cautious and not body.confirm_cautious:
        raise InvalidInputError(
            f"'{found.key}' is a cautious (costly) model and is not set as a default without "
            "the user's confirmation",
            "Confirm it explicitly (confirm_cautious: true) or choose another model",
        )
    if body.effort is not None and body.effort not in found.efforts:
        known = ", ".join(found.efforts) or "none"
        raise InvalidInputError(
            f"'{found.key}' of {vendor.value} has no thinking effort '{body.effort}'",
            f"Choose one of: {known}, or leave effort out for the CLI's own default",
        )
    return DefaultModelChoice(
        model=found.key, cautious_confirmed=found.cautious, effort=body.effort, set_at=now
    )


def pool_state(pool: VendorState, quota: QuotaConfig, now: datetime) -> PoolState:
    """How far a vendor's quota reading can be trusted (COOP-20). Pure."""
    if pool.paused_until is not None and pool.paused_until > now:
        return "paused"
    if pool.read_at is None and not pool.windows:
        return "unknown"
    if any(window.used_percent >= 100 for window in pool.windows):
        return "exhausted"
    limit = timedelta(minutes=2 * quota.read_interval_minutes)
    if pool.read_at is None or now - pool.read_at > limit:
        return "stale"
    return "fresh"


def _pool_view(vendor: Vendor, pool: VendorState, quota: QuotaConfig, now: datetime) -> QuotaPool:
    state = pool_state(pool, quota, now)
    if pool.read_at is None and not pool.windows:
        source = "never read since the service has its log; unknown, not 0 or 100%"
    elif pool.estimated:
        source = "estimate from tokens booked since the vendor's last reading"
    else:
        source = "the vendor's own quota reading"
    return QuotaPool(
        id=vendor.value,
        vendor=vendor,
        state=state,
        windows=tuple(
            PoolWindow(
                name=w.name,
                used_percent=w.used_percent,
                remaining_percent=max(0.0, 100.0 - w.used_percent),
                resets_at=w.resets_at,
            )
            for w in pool.windows
        ),
        sampled_at=pool.read_at,
        estimated=pool.estimated,
        paused_until=pool.paused_until,
        source=source,
    )


def personal_model_directory(
    directory: ModelDirectory | None,
    state: KernelState,
    quota: QuotaConfig,
    defaults: AskDefaults,
    *,
    now: datetime,
    only: Vendor | None = None,
) -> ModelDirectoryView:
    """The model directory of the personal service (COOP-19/20). Pure: it reads the in-memory
    model lists and the quota state, never a CLI, so it starts no model and uses no quota. Every
    vendor has one pool, listed once; its models refer to it."""
    vendors: list[VendorDirectory] = []
    pools: list[QuotaPool] = []
    for vendor in Vendor:
        if only is not None and vendor is not only:
            continue
        pool = _pool_view(vendor, state.vendors.get(vendor, VendorState()), quota, now)
        pools.append(pool)
        choice = defaults.default_models.get(vendor)
        notes = defaults.notes.get(vendor, {})
        listing = directory.listing(vendor) if directory is not None else None
        options = listing.models if listing is not None else ()
        default_option = (
            directory.option(vendor, choice.model)
            if directory is not None and choice is not None
            else None
        )
        paused = pool.paused_until.isoformat(timespec="minutes") if pool.paused_until else None
        usable: CapabilityValue = "unknown"
        why: str | None = "no configuration available"
        current: tuple[CapabilityItem, ...] = ()
        if directory is not None:
            usable, why = usable_now(directory.config, vendor, pool.state, paused)
            current = current_capabilities(directory.config, vendor, pool.state, paused)
        delegate_items = delegate_capabilities(vendor)
        models: list[DirectoryModel] = []
        for option in options:
            items = model_capabilities(option)
            known = tuple(i.name for i in (*items, *delegate_items) if i.value == "yes")
            models.append(
                DirectoryModel(
                    key=option.key,
                    id=option.id,
                    name=option.name,
                    traits=notes.get(option.key) or notes.get(option.id),
                    traits_source="user"
                    if (notes.get(option.key) or notes.get(option.id))
                    else None,
                    capabilities=known,
                    capability_items=items,
                    usable_now=usable,
                    usable_reason=why,
                    efforts=option.efforts,
                    default_effort=option.default_effort,
                    tier=option.tier,
                    is_default=default_option is not None and option.key == default_option.key,
                    cautious=option.cautious,
                    availability=pool.state,
                    pool=pool.id,
                    source=option.source,
                )
            )
        problem: str | None = None
        if choice is not None and default_option is None:
            problem = (
                f"saved default '{choice.model}' is not among {vendor.value}'s models now; a "
                "request that relies on it fails with this reason instead of using another model. "
                f"Set another with `orchestra models set-default {vendor.value} <model>`"
            )
        elif (
            choice is not None
            and default_option is not None
            and default_option.cautious
            and not choice.cautious_confirmed
        ):
            problem = (
                f"saved default '{choice.model}' is a cautious model without the user's "
                "confirmation, so it is not used automatically. Set it again with "
                "`--confirm-cautious` or choose another"
            )
        vendors.append(
            VendorDirectory(
                vendor=vendor,
                default_model=choice.model if choice is not None else None,
                default_effort=choice.effort if choice is not None else None,
                default_set_at=choice.set_at if choice is not None else None,
                default_problem=problem,
                list_source=listing.source if listing is not None else "config",
                list_error=listing.error if listing is not None else "no model list available",
                pool=pool.id,
                models=tuple(models),
                delegate_capabilities=delegate_items,
                current=current,
            )
        )
    return ModelDirectoryView(generated_at=now, vendors=tuple(vendors), pools=tuple(pools))


def _register_session_routes(
    app: FastAPI, prefix: str, cookie_value: str, cookie_name: str
) -> None:
    """The Console login cookie (T-160): ``POST`` trades the bearer token for it, ``GET`` tells
    the page whether its current credentials are accepted."""

    @app.get(f"{prefix}{SESSION_PATH}")
    async def session_status() -> dict[str, bool]:
        return {"ok": True}

    @app.post(f"{prefix}{SESSION_PATH}")
    async def open_session(request: Request) -> JSONResponse:
        # The middleware let a cookie-only request through too; renewing needs the token itself.
        if "authorization" not in request.headers:
            return error_response(
                401,
                "unauthorized",
                "a login cookie cannot renew itself",
                "Send 'Authorization: Bearer <token>' once, for example by opening the page "
                "with `orchestra chat`",
            )
        response = JSONResponse({"ok": True})
        response.set_cookie(
            cookie_name,
            cookie_value,
            max_age=SESSION_MAX_AGE,
            path=prefix,
            httponly=True,
            samesite="strict",
        )
        return response


def _restrict_to_personal(app: FastAPI, prefix: str) -> None:
    """Keep only :data:`PERSONAL_ROUTES` among the API routes and answer every other API path
    with a 404 that says why; the console files are not mounted."""
    allowed = {(method, prefix + path) for method, path in PERSONAL_ROUTES}
    kept: list[BaseRoute] = []
    for route in app.router.routes:
        if isinstance(route, APIRoute):
            methods = route.methods or set()
            if not all((method, route.path) in allowed for method in methods):
                continue
        kept.append(route)
    app.router.routes[:] = kept

    @app.api_route(
        prefix + "/{rest:path}",
        methods=["GET", "POST", "PUT", "PATCH", "DELETE"],
        response_model=None,
    )
    async def not_in_personal(rest: str) -> JSONResponse:
        return error_response(
            404,
            "not_in_personal_kernel",
            f"the personal kernel has no endpoint {prefix}/{rest}: project work (missions, "
            "work orders, seats, approvals, jobs, chat) is not part of it",
            "Start a project kernel with `orchestra serve` in the project folder and connect "
            "to that one",
        )


def _register_raw_route(app: FastAPI, kernel: Kernel, prefix: str) -> None:
    @app.get(f"{prefix}/tasks/{{task_id}}/raw")
    async def get_task_raw(
        task_id: str,
        attempt: Annotated[int | None, Query(ge=1)] = None,
    ) -> TaskRawResponse:
        state = kernel.state
        require_task(state, task_id)
        project = kernel.paths.events.parent.parent
        return await asyncio.to_thread(task_raw, state.tasks[task_id], project, attempt=attempt)


def _register_job_routes(app: FastAPI, kernel: Kernel, job_mgr: JobManager, prefix: str) -> None:
    @app.post(f"{prefix}/jobs", status_code=201, response_model=None)
    async def start_job(body: JobStartBody, task_token: TaskToken = None) -> Receipt | JSONResponse:
        task_id = job_mgr.verify_token(task_token, kernel.state)
        if task_id is None:
            return error_response(
                403,
                "invalid_task_token",
                "ORCHESTRA_TASK_TOKEN is missing, invalid, or belongs to a task that is no "
                "longer running",
                "Run `orchestra job start` from an active task worker environment where "
                "ORCHESTRA_TASK_TOKEN is set by the kernel",
            )
        cwd = Path(body.cwd)
        if not await asyncio.to_thread(cwd.is_dir):
            return error_response(
                422,
                "invalid_request",
                f"the job working directory {body.cwd!r} does not exist",
                "Run `orchestra job start` from the task worktree or pass an existing --cwd",
            )
        return receipt(
            await job_mgr.start_job(kernel, task_id=task_id, name=body.name, cmd=body.cmd, cwd=cwd)
        )

    @app.get(f"{prefix}/jobs")
    async def list_jobs(mission: str | None = None, task: str | None = None) -> list[JobSummary]:
        state = kernel.state
        if mission is not None:
            require_mission(state, mission)
        if task is not None:
            require_task(state, task)
        return [
            job_summary(state, jid, job)
            for jid, job in state.jobs.items()
            if (mission is None or job.mission == mission) and (task is None or job.task == task)
        ]

    @app.get(f"{prefix}/jobs/{{job_id}}")
    async def get_job(job_id: str) -> JobSummary:
        state = kernel.state
        job = state.jobs.get(job_id)
        if job is None:
            raise NotFoundError(f"job {job_id} does not exist", "Check GET /api/v1/jobs")
        return job_summary(state, job_id, job)
