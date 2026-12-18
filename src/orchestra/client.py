"""Local HTTP client for talking to a running Orchestra kernel (architecture.md 6.1)."""

import json
import os
from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass
from pathlib import Path
from types import TracebackType
from typing import Literal, Self
from urllib.parse import quote

import httpx
from pydantic import BaseModel, JsonValue, TypeAdapter, ValidationError

from orchestra.desktop.instance import is_pid_alive
from orchestra.kernel.config import (
    PROJECT_ENV,
    default_config_dir,
    find_cwd_project,
    kernel_info_path,
    personal_state_dir,
)
from orchestra.schemas.api import (
    API_PREFIX,
    HEADER_BRAIN_ENTRY,
    HEADER_ENTRY,
    HEADER_SEAT_TOKEN,
    HEADER_SESSION,
    HEADER_VENDOR,
    MAX_WAIT_SECONDS,
    AnswerBody,
    ApiError,
    ApprovalBody,
    ApprovalCreated,
    ApprovalDeferred,
    ApprovalDetail,
    ApprovalResolveBody,
    AutonomyBody,
    AutonomyView,
    BatchResult,
    BranchBody,
    CancelBatchBody,
    CompleteBody,
    CompletionPreview,
    CompletionReceipt,
    DecisionCreated,
    DecisionDraft,
    DeliverBody,
    DispatchBatchBody,
    DocBody,
    DocList,
    DocView,
    DocWritten,
    ExpectBody,
    ExpectedImpact,
    HandoverBody,
    IntegrationBody,
    JobStartBody,
    JobSummary,
    KernelInfo,
    KnowledgeBody,
    LifecycleReceipt,
    MainlineMergeReceipt,
    MissionProposalResponse,
    MissionStatusName,
    ModelCatalog,
    PendingSummary,
    PermissionAskBody,
    PermissionAskResult,
    PlanBody,
    PresenceBody,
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
    StatusView,
    SteerBody,
    SupersedeBody,
    TaskDetail,
    TaskDiffResponse,
    TaskRawResponse,
    TaskReceipt,
    TaskStatRow,
    UnattendedBody,
    UnattendedReceipt,
    UtteranceBody,
    UtteranceIgnored,
    WaitEstimate,
)
from orchestra.schemas.chat import ChatStopBody, ChatStopped
from orchestra.schemas.common import FrozenModel, Vendor
from orchestra.schemas.events import Event
from orchestra.schemas.mission import MissionProposalSpec, MissionSpec
from orchestra.schemas.payloads import AutonomyLevel
from orchestra.schemas.personal import (
    AskCancelRequest,
    AskCancelResponse,
    AskDeliveredRequest,
    AskGetRequest,
    AskGetResponse,
    AskGetSubmission,
    AskListResponse,
    AskRequest,
    AskResponse,
    AskSubmission,
    ModelDirectoryView,
    ServiceInfo,
    ServiceStopBody,
    ServiceStopResult,
)
from orchestra.schemas.spec import TaskSubmission, Tier
from orchestra.schemas.usage import UsageRange, UsageView

_EVENT_LIST_ADAPTER = TypeAdapter(list[Event])
_JOB_LIST_ADAPTER = TypeAdapter(list[JobSummary])


def _load_kernel_entries(target_dir: Path, project: Path | None) -> list[KernelInfo]:
    candidates: list[Path] = []
    kernels_dir = target_dir / "kernels"
    if kernels_dir.is_dir():
        candidates.extend(sorted(kernels_dir.glob("*.json")))
    legacy_file = target_dir / "kernel.json"
    if legacy_file.is_file():
        candidates.append(legacy_file)

    if not candidates:
        expected = kernel_info_path(target_dir, project) if project is not None else legacy_file
        raise KernelNotRunningError(
            f"未找到内核运行信息 ({expected}), 内核可能尚未启动",
            "请先运行 `orchestra serve` 启动内核.",
        )

    entries: list[KernelInfo] = []
    parse_errors: list[tuple[Path, Exception]] = []
    for path in candidates:
        try:
            entries.append(KernelInfo.model_validate_json(path.read_text(encoding="utf-8")))
        except (OSError, ValidationError, ValueError) as exc:
            parse_errors.append((path, exc))

    if not entries:
        bad_path, exc = parse_errors[0]
        raise KernelNotRunningError(
            f"无法读取或解析内核运行信息 ({bad_path}): {exc}",
            "请确认内核是否正常运行, 必要时重启 `orchestra serve`.",
        ) from exc
    return entries


def _same_project(entry: KernelInfo, project: Path) -> bool:
    return Path(entry.project).resolve() == project.resolve()


def _resolve_kernel_info(
    target_dir: Path, *, project: Path | None = None, cwd: Path | None = None
) -> KernelInfo:
    """Resolve which running kernel to connect to (CON-11): explicit ``project`` -> the project
    named by ``ORCHESTRA_PROJECT`` -> cwd project (nearest ``.orchestra``) -> sole running kernel
    -> error. A registration whose process no longer exists is skipped, not deleted."""
    registered = _load_kernel_entries(target_dir, project)
    entries = [entry for entry in registered if is_pid_alive(entry.pid)]

    if not entries:
        listed = "; ".join(f"{e.project} (pid={e.pid})" for e in registered)
        raise KernelNotRunningError(
            f"登记的内核进程已退出, 没有可连接的内核 (登记: {listed})",
            "请在项目目录重新运行 `orchestra serve`; 旧的登记文件会被忽略, 不必手动删除.",
        )

    if project is not None:
        for entry in entries:
            if _same_project(entry, project):
                return entry
        listed = "; ".join(f"{e.project} (port={e.port})" for e in entries)
        raise KernelNotRunningError(
            f"项目 {project.resolve()} 没有正在运行的内核 (当前运行中: {listed})",
            "请在该项目目录运行 `orchestra serve`, 或使用 `--project` 选择运行中的项目.",
        )

    env_project = os.environ.get(PROJECT_ENV, "").strip()
    if env_project:
        for entry in entries:
            if _same_project(entry, Path(env_project)):
                return entry

    cwd_project = find_cwd_project(cwd)
    if cwd_project is not None:
        for entry in entries:
            if _same_project(entry, cwd_project):
                return entry

    if len(entries) == 1:
        return entries[0]

    listed = "; ".join(f"{e.project} (port={e.port})" for e in entries)
    raise KernelNotRunningError(
        f"有多个内核正在运行, 无法确定连接哪一个: {listed}",
        "请使用 `--project <路径>` 指定要连接的项目.",
    )


class HealthResponse(FrozenModel):
    """Response of ``GET /api/v1/health``."""

    ok: bool
    seq: int


class ClientError(Exception):
    """Base exception for kernel client failures (NFR-20)."""

    def __init__(self, reason: str, hint: str) -> None:
        self.reason = reason
        self.hint = hint
        super().__init__(f"{reason}. 建议: {hint}")


class KernelNotRunningError(ClientError):
    """Raised when ``kernel.json`` / ``token`` is missing or the kernel port is unreachable."""


class KernelApiError(ClientError):
    """Raised when the kernel returns a 4xx/5xx :class:`ApiError` response."""

    def __init__(self, status_code: int, error: ApiError) -> None:
        self.status_code = status_code
        self.error = error
        super().__init__(error.reason, error.hint)


def _approval_answer(content: bytes) -> ApprovalCreated | ApprovalDeferred:
    """The body of a 202: a card was made, or an unattended run put the request off (T-059)."""
    if b'"deferred"' in content:
        return ApprovalDeferred.model_validate_json(content)
    return ApprovalCreated.model_validate_json(content)


PERMISSION_TIMEOUT = 86_400.0
"""How long a permission question may stay open on the client side: the kernel ends it itself
(``chat.permissions.wait_minutes``, at most a day)."""


PERSONAL_START_HINT = (
    "运行 `orchestra service start` 在后台启动个人服务, 或在终端里前台运行 "
    "`orchestra serve --personal`; Orchestra 不会替你自动拉起它"
)
"""How to start the personal service; every "not running" message ends with it (COOP-22)."""


class PersonalServiceNotRunningError(KernelNotRunningError):
    """No personal service answers. ``stale`` when a registration (``kernel.json``) was found
    but does not belong to a running personal service: it is ignored, never connected to."""

    def __init__(self, reason: str, *, stale: bool = False) -> None:
        self.stale = stale
        super().__init__(reason, PERSONAL_START_HINT)


def read_personal_registration(state_dir: Path) -> KernelInfo | None:
    """The personal service's ``kernel.json``, or ``None`` when there is none or it cannot be
    read. A registration alone proves nothing: see :func:`connect_personal`."""
    try:
        return KernelInfo.model_validate_json(
            (state_dir / "kernel.json").read_text(encoding="utf-8")
        )
    except (OSError, ValidationError, ValueError):
        return None


@dataclass(frozen=True, slots=True)
class PersonalConnection:
    """A verified connection to the running personal service."""

    client: "KernelClient"
    registration: KernelInfo
    info: ServiceInfo


def connect_personal(
    config_dir: Path | None = None,
    *,
    state_dir: Path | None = None,
    entry: str = "cli",
    vendor: Vendor | None = None,
    session_id: str | None = None,
    transport: httpx.BaseTransport | None = None,
    timeout: float = 30.0,
    pid_alive: Callable[[int], bool] = is_pid_alive,
) -> PersonalConnection:
    """Find and verify the personal service (COOP-22): its ``kernel.json`` names a live process,
    ``/health`` answers on that port, and the authenticated ``/service`` reports the same process
    and state directory. Anything else is a stale registration and raises
    :class:`PersonalServiceNotRunningError`; nothing is started.
    """
    state = (state_dir if state_dir is not None else personal_state_dir(config_dir)).resolve()
    info_file = state / "kernel.json"
    if not info_file.is_file():
        raise PersonalServiceNotRunningError(f"个人服务没有运行 (未找到 {info_file})")
    registration = read_personal_registration(state)
    if registration is None:
        raise PersonalServiceNotRunningError(
            f"个人服务登记 {info_file} 无法读取, 已忽略", stale=True
        )
    if not pid_alive(registration.pid):
        raise PersonalServiceNotRunningError(
            f"个人服务没有运行: 登记里的进程 {registration.pid} 已退出 (残留登记, 已忽略)",
            stale=True,
        )
    token_file = state / "token"
    token = token_file.read_text(encoding="utf-8").strip() if token_file.is_file() else ""
    if not token:
        raise PersonalServiceNotRunningError(
            f"个人服务的访问令牌 {token_file} 不存在或为空, 登记已忽略", stale=True
        )
    http = httpx.Client(
        base_url=f"http://127.0.0.1:{registration.port}", transport=transport, timeout=timeout
    )
    client = KernelClient(
        http, token=token, entry=entry, vendor=vendor, session_id=session_id, owns_client=True
    )
    try:
        client.health()
        info = client.service_info()
    except ClientError as exc:
        client.close()
        raise PersonalServiceNotRunningError(
            f"个人服务登记的端口 {registration.port} 上没有可用的个人服务 ({exc.reason}), "
            "登记已忽略",
            stale=True,
        ) from exc
    if info.pid != registration.pid or Path(info.state_dir).resolve() != state:
        client.close()
        raise PersonalServiceNotRunningError(
            f"端口 {registration.port} 上的服务不是登记的个人服务 "
            f"(进程 {info.pid}, 登记 {registration.pid}), 登记已忽略",
            stale=True,
        )
    return PersonalConnection(client=client, registration=registration, info=info)


ASK_HTTP_MARGIN_SECONDS = 10.0
"""How much longer the HTTP request of a waiting ask call may take than the wait itself."""


def _unsent(body: BaseModel) -> set[str] | None:
    """``delivery`` goes out only when deferred: a service from before it refuses the field,
    and ``now`` is what it does anyway (COOP-26)."""
    if isinstance(body, AskSubmission | AskGetSubmission) and body.delivery == "now":
        return {"delivery"}
    return None


class KernelClient:
    """Synchronous HTTP client for the kernel's ``/api/v1`` endpoints."""

    def __init__(
        self,
        http: httpx.Client,
        *,
        token: str | None = None,
        entry: str = "cli",
        vendor: Vendor | None = None,
        session_id: str | None = None,
        seat_token: str | None = None,
        brain_entry: str | None = None,
        owns_client: bool = False,
    ) -> None:
        self._http = http
        self._token = token
        self._entry = entry
        self._vendor = vendor
        self._session_id = session_id
        self._seat_token = seat_token
        self._brain_entry = brain_entry
        self._owns_client = owns_client

    def for_brain(
        self,
        *,
        vendor: Vendor,
        session_id: str | None = None,
        seat_token: str | None = None,
        brain_entry: str | None = None,
    ) -> "KernelClient":
        """Return a lightweight view sharing this transport with MCP brain identity headers.

        ``brain_entry="chat"`` says the session is a brain hosted for the group chat."""
        return KernelClient(
            self._http,
            token=self._token,
            entry="mcp",
            vendor=vendor,
            session_id=session_id,
            seat_token=seat_token,
            brain_entry=brain_entry,
            owns_client=False,
        )

    @classmethod
    def from_config_dir(
        cls,
        config_dir: Path | None = None,
        *,
        project: Path | None = None,
        cwd: Path | None = None,
        entry: str = "cli",
        transport: httpx.BaseTransport | None = None,
        timeout: float = 30.0,
    ) -> Self:
        """Create a client from running kernel info and ``token`` in ``config_dir``."""
        target_dir = config_dir if config_dir is not None else default_config_dir()
        info = _resolve_kernel_info(target_dir, project=project, cwd=cwd)

        token_file = target_dir / "token"
        if not token_file.is_file():
            raise KernelNotRunningError(
                f"未找到内核访问令牌 ({token_file})",
                "请先运行 `orchestra serve` 启动内核以生成访问令牌.",
            )
        token = token_file.read_text(encoding="utf-8").strip()
        if not token:
            raise KernelNotRunningError(
                f"内核访问令牌文件为空 ({token_file})",
                "请重启 `orchestra serve` 重新生成访问令牌.",
            )

        base_url = f"http://127.0.0.1:{info.port}"
        http = httpx.Client(base_url=base_url, transport=transport, timeout=timeout)
        return cls(http, token=token, entry=entry, owns_client=True)

    @classmethod
    def for_personal(
        cls,
        config_dir: Path | None = None,
        *,
        state_dir: Path | None = None,
        entry: str = "cli",
        transport: httpx.BaseTransport | None = None,
        timeout: float = 30.0,
    ) -> Self:
        """Create a client of the personal kernel (COOP-10) from its own state directory.

        It reads ``kernel.json`` and ``token`` in ``state_dir`` (default
        ``<config_dir>/personal``) only; project kernels are never considered, and the project
        clients never see the personal one.
        """
        target = state_dir if state_dir is not None else personal_state_dir(config_dir)
        try:
            return cls.from_config_dir(
                target, project=None, cwd=target, entry=entry, transport=transport, timeout=timeout
            )
        except KernelNotRunningError as exc:
            raise KernelNotRunningError(
                f"没有运行中的个人内核 ({exc.reason})",
                "请先运行 `orchestra serve --personal` 启动个人内核.",
            ) from exc

    # ------------------------------------------------------------------ personal service

    def service_info(self) -> ServiceInfo:
        """``GET /api/v1/service`` of the personal service (T-092)."""
        resp = self._request("GET", f"{API_PREFIX}/service")
        return ServiceInfo.model_validate_json(resp.content)

    def stop_service(self, *, confirm_running: bool = False) -> ServiceStopResult:
        """``POST /api/v1/service:stop``; a 409 lists the requests still running."""
        resp = self._request(
            "POST",
            f"{API_PREFIX}/service:stop",
            json_body=ServiceStopBody(confirm_running=confirm_running),
        )
        return ServiceStopResult.model_validate_json(resp.content)

    def model_directory(self, vendor: Vendor | None = None) -> ModelDirectoryView:
        """``GET /api/v1/models``: models, defaults and quota pools; starts no model."""
        params = {"vendor": vendor.value} if vendor is not None else None
        resp = self._request("GET", f"{API_PREFIX}/models", params=params)
        return ModelDirectoryView.model_validate_json(resp.content)

    def ask(self, body: AskRequest) -> AskResponse:
        """``POST /api/v1/asks`` (D1); the HTTP timeout covers the wait."""
        resp = self._request(
            "POST",
            f"{API_PREFIX}/asks",
            json_body=body,
            json_exclude=_unsent(body),
            timeout=body.wait_seconds + ASK_HTTP_MARGIN_SECONDS,
        )
        return AskResponse.model_validate_json(resp.content)

    def ask_get(self, body: AskGetRequest) -> AskGetResponse:
        """``POST /api/v1/asks:get`` (D1)."""
        resp = self._request(
            "POST",
            f"{API_PREFIX}/asks:get",
            json_body=body,
            json_exclude=_unsent(body),
            timeout=body.wait_seconds + ASK_HTTP_MARGIN_SECONDS,
        )
        return AskGetResponse.model_validate_json(resp.content)

    def ask_delivered(self, ids: Sequence[str]) -> None:
        """``POST /api/v1/asks:delivered`` (COOP-26): the final results of ``ids`` reached this
        MCP session's host."""
        body = AskDeliveredRequest(ids=tuple(ids))
        self._request("POST", f"{API_PREFIX}/asks:delivered", json_body=body)

    def ask_cancel(self, body: AskCancelRequest) -> AskCancelResponse:
        """``POST /api/v1/asks/{id}:cancel`` (D1)."""
        resp = self._request("POST", f"{API_PREFIX}/asks/{quote(body.id, safe='')}:cancel")
        return AskCancelResponse.model_validate_json(resp.content)

    def ask_list(self) -> AskListResponse:
        """``GET /api/v1/asks`` (T-093): the requests this caller may see, newest first."""
        resp = self._request("GET", f"{API_PREFIX}/asks")
        return AskListResponse.model_validate_json(resp.content)

    @classmethod
    def for_health(
        cls,
        config_dir: Path | None = None,
        *,
        project: Path | None = None,
        cwd: Path | None = None,
        entry: str = "cli",
        transport: httpx.BaseTransport | None = None,
        timeout: float = 5.0,
    ) -> Self:
        """Create an unauthenticated client from running kernel info for ``/health`` checks."""
        target_dir = config_dir if config_dir is not None else default_config_dir()
        info = _resolve_kernel_info(target_dir, project=project, cwd=cwd)

        base_url = f"http://127.0.0.1:{info.port}"
        http = httpx.Client(base_url=base_url, transport=transport, timeout=timeout)
        return cls(http, token=None, entry=entry, owns_client=True)

    @property
    def base_url(self) -> str:
        """The kernel's base URL (e.g. ``http://127.0.0.1:42001``)."""
        return str(self._http.base_url)

    def close(self) -> None:
        """Close the underlying ``httpx.Client`` if this instance owns it."""
        if self._owns_client:
            self._http.close()

    def __enter__(self) -> Self:
        return self

    def __exit__(
        self,
        exc_type: type[BaseException] | None,
        exc: BaseException | None,
        tb: TracebackType | None,
    ) -> None:
        self.close()

    # ------------------------------------------------------------------------ endpoints

    def health(self) -> HealthResponse:
        """``GET /api/v1/health`` (no authentication required)."""
        resp = self._request("GET", f"{API_PREFIX}/health", auth=False)
        return HealthResponse.model_validate_json(resp.content)

    def get_autonomy(self) -> AutonomyView:
        """``GET /api/v1/project/autonomy``."""
        resp = self._request("GET", f"{API_PREFIX}/project/autonomy")
        return AutonomyView.model_validate_json(resp.content)

    def set_autonomy(self, autonomy: AutonomyLevel | Literal["auto", "ask"]) -> Receipt:
        """``PUT /api/v1/project/autonomy``."""
        level = autonomy if isinstance(autonomy, AutonomyLevel) else AutonomyLevel(autonomy)
        resp = self._request(
            "PUT", f"{API_PREFIX}/project/autonomy", json_body=AutonomyBody(autonomy=level)
        )
        return Receipt.model_validate_json(resp.content)

    def get_models(self) -> ModelCatalog:
        """``GET /api/v1/project/models`` (T-069)."""
        resp = self._request("GET", f"{API_PREFIX}/project/models")
        return ModelCatalog.model_validate_json(resp.content)

    def get_reserve(self) -> ReserveView:
        """``GET /api/v1/project/reserve``."""
        resp = self._request("GET", f"{API_PREFIX}/project/reserve")
        return ReserveView.model_validate_json(resp.content)

    def set_presence(self, *, away: bool) -> Receipt:
        """``PUT /api/v1/project/presence``: the user is away, or back (T-079)."""
        resp = self._request(
            "PUT", f"{API_PREFIX}/project/presence", json_body=PresenceBody(away=away)
        )
        return Receipt.model_validate_json(resp.content)

    def ask_permission(self, body: PermissionAskBody) -> PermissionAskResult:
        """``POST /api/v1/permissions/ask``: what a hosted Claude's CLI may do (T-079). The
        kernel answers once the user has, so the request may take minutes."""
        resp = self._request(
            "POST", f"{API_PREFIX}/permissions/ask", json_body=body, timeout=PERMISSION_TIMEOUT
        )
        return PermissionAskResult.model_validate_json(resp.content)

    def set_reserve(self, five_hour: float, weekly: float) -> Receipt:
        """``PUT /api/v1/project/reserve``."""
        resp = self._request(
            "PUT",
            f"{API_PREFIX}/project/reserve",
            json_body=ReserveBody(five_hour=five_hour, weekly=weekly),
        )
        return Receipt.model_validate_json(resp.content)

    def get_approval(self, approval_id: str) -> ApprovalDetail:
        """``GET /api/v1/approvals/{id}``: the card with its requirements text and evidence."""
        resp = self._request("GET", f"{API_PREFIX}/approvals/{quote(approval_id, safe='')}")
        return ApprovalDetail.model_validate_json(resp.content)

    def get_usage(
        self, *, mission: str | None = None, range_: UsageRange = UsageRange.WEEK
    ) -> UsageView:
        """``GET /api/v1/usage``: what the project's work used, all missions or one."""
        params: dict[str, str] = {"range": range_.value}
        if mission is not None:
            params["mission"] = mission
        resp = self._request("GET", f"{API_PREFIX}/usage", params=params)
        return UsageView.model_validate_json(resp.content)

    def status(self, mission: str | None = None) -> StatusView:
        """``GET /api/v1/status``."""
        params: dict[str, str] | None = {"mission": mission} if mission is not None else None
        resp = self._request("GET", f"{API_PREFIX}/status", params=params)
        return StatusView.model_validate_json(resp.content)

    def create_mission(self, spec: MissionSpec, *, activate: bool = False) -> Receipt:
        """``POST /api/v1/missions``; with ``activate`` the mission starts active (no draft)."""
        params = {"activate": "true"} if activate else None
        resp = self._request("POST", f"{API_PREFIX}/missions", json_body=spec, params=params)
        return Receipt.model_validate_json(resp.content)

    def create_branch(self, mission_id: str, body: BranchBody) -> Receipt:
        """``POST /api/v1/missions/{id}/branches``."""
        resp = self._request("POST", f"{API_PREFIX}/missions/{mission_id}/branches", json_body=body)
        return Receipt.model_validate_json(resp.content)

    def activate_mission(
        self, mission_id: str, expected: MissionStatusName | None = None
    ) -> LifecycleReceipt:
        """``POST /api/v1/missions/{id}:activate``; ``expected`` is the status the caller saw."""
        resp = self._request(
            "POST",
            f"{API_PREFIX}/missions/{mission_id}:activate",
            json_body=ExpectBody(expected_status=expected) if expected else None,
        )
        return LifecycleReceipt.model_validate_json(resp.content)

    def complete_mission(
        self,
        mission_id: str,
        expected: MissionStatusName | None = None,
        expected_impact: ExpectedImpact | None = None,
    ) -> CompletionReceipt:
        """``POST /api/v1/missions/{id}:complete``; ``expected_impact`` is what the caller saw
        in :meth:`completion_preview` (T-047)."""
        body: ExpectBody | CompleteBody | None = None
        if expected_impact is not None:
            body = CompleteBody(expected_status=expected, expected_impact=expected_impact)
        elif expected:
            body = ExpectBody(expected_status=expected)
        resp = self._request("POST", f"{API_PREFIX}/missions/{mission_id}:complete", json_body=body)
        return CompletionReceipt.model_validate_json(resp.content)

    def stop_turns(self, thread: str, members: Sequence[str] = ()) -> ChatStopped:
        """``POST /api/v1/chat/threads/{id}:stop``: end the turns the brains are answering."""
        resp = self._request(
            "POST",
            f"{API_PREFIX}/chat/threads/{thread}:stop",
            json_body=ChatStopBody.model_validate({"members": list(members)}),
        )
        return ChatStopped.model_validate_json(resp.content)

    def completion_preview(self, mission_id: str) -> CompletionPreview:
        """``GET /api/v1/missions/{id}/completion-preview``: what completing would do now."""
        resp = self._request("GET", f"{API_PREFIX}/missions/{mission_id}/completion-preview")
        return CompletionPreview.model_validate_json(resp.content)

    def reopen_mission(
        self, mission_id: str, expected: MissionStatusName | None = None
    ) -> LifecycleReceipt:
        """``POST /api/v1/missions/{id}:reopen``."""
        resp = self._request(
            "POST",
            f"{API_PREFIX}/missions/{mission_id}:reopen",
            json_body=ExpectBody(expected_status=expected) if expected else None,
        )
        return LifecycleReceipt.model_validate_json(resp.content)

    def lifecycle_mission(
        self,
        mission_id: str,
        action: Literal["activate", "complete", "reopen"],
        *,
        expected: MissionStatusName | None = None,
        expected_impact: ExpectedImpact | None = None,
    ) -> LifecycleReceipt | CompletionReceipt | ApprovalCreated | ApprovalDeferred:
        """Call a mission lifecycle endpoint; returns ``ApprovalCreated`` when 202 (an approval
        card), ``ApprovalDeferred`` when 202 and an unattended run put the request off (T-059),
        and ``CompletionReceipt`` for a completion (T-047, T-049); an activation or reopening
        answers with a ``LifecycleReceipt`` (whether the caller commands the mission, T-075)."""
        body: BaseModel | None = None
        if action == "complete" and expected_impact is not None:
            body = CompleteBody(expected_status=expected, expected_impact=expected_impact)
        elif expected:
            body = ExpectBody(expected_status=expected)
        resp = self._request("POST", f"{API_PREFIX}/missions/{mission_id}:{action}", json_body=body)
        if resp.status_code == 202:
            return _approval_answer(resp.content)
        if action == "complete":
            return CompletionReceipt.model_validate_json(resp.content)
        return LifecycleReceipt.model_validate_json(resp.content)

    def complete_branch(self, mission_id: str, branch_id: str) -> Receipt:
        """``POST /api/v1/missions/{id}/branches/{branch_id}:complete``."""
        resp = self._request(
            "POST", f"{API_PREFIX}/missions/{mission_id}/branches/{branch_id}:complete"
        )
        return Receipt.model_validate_json(resp.content)

    def reopen_branch(self, mission_id: str, branch_id: str) -> Receipt:
        """``POST /api/v1/missions/{id}/branches/{branch_id}:reopen``."""
        resp = self._request(
            "POST", f"{API_PREFIX}/missions/{mission_id}/branches/{branch_id}:reopen"
        )
        return Receipt.model_validate_json(resp.content)

    def dispatch_task(self, spec: TaskSubmission) -> TaskReceipt:
        """``POST /api/v1/tasks``: the receipt carries the assigned id and the status (T-047)."""
        resp = self._request("POST", f"{API_PREFIX}/tasks", json_body=spec)
        return TaskReceipt.model_validate_json(resp.content)

    def dispatch_tasks(self, specs: Sequence[Mapping[str, JsonValue]]) -> BatchResult:
        """``POST /api/v1/tasks:dispatch_batch``: one result per spec, in order (T-045)."""
        body = DispatchBatchBody(tasks=[dict(spec) for spec in specs])
        resp = self._request("POST", f"{API_PREFIX}/tasks:dispatch_batch", json_body=body)
        return BatchResult.model_validate_json(resp.content)

    def cancel_tasks(self, task_ids: Sequence[str], reason: str) -> BatchResult:
        """``POST /api/v1/tasks:cancel_batch``: one result per work order (T-045)."""
        body = CancelBatchBody(task_ids=list(task_ids), reason=reason)
        resp = self._request("POST", f"{API_PREFIX}/tasks:cancel_batch", json_body=body)
        return BatchResult.model_validate_json(resp.content)

    def get_task(self, task_id: str) -> TaskDetail:
        """``GET /api/v1/tasks/{id}``."""
        resp = self._request("GET", f"{API_PREFIX}/tasks/{task_id}")
        return TaskDetail.model_validate_json(resp.content)

    def get_task_stats(self, *, mission: str | None = None) -> tuple[TaskStatRow, ...]:
        """``GET /api/v1/stats/tasks``: one row per work order (T-058)."""
        params = {"mission": mission} if mission is not None else None
        resp = self._request("GET", f"{API_PREFIX}/stats/tasks", params=params)
        return tuple(TaskStatRow.model_validate(row) for row in resp.json())

    def get_task_stats_csv(self, *, mission: str | None = None) -> str:
        """``GET /api/v1/stats/tasks?format=csv``: the same rows as CSV text."""
        params = {"format": "csv"}
        if mission is not None:
            params["mission"] = mission
        resp = self._request("GET", f"{API_PREFIX}/stats/tasks", params=params)
        return resp.content.decode("utf-8")

    def get_task_raw(self, task_id: str, *, attempt: int | None = None) -> TaskRawResponse:
        """``GET /api/v1/tasks/{id}/raw``."""
        params: dict[str, str] | None = {"attempt": str(attempt)} if attempt is not None else None
        resp = self._request("GET", f"{API_PREFIX}/tasks/{task_id}/raw", params=params)
        return TaskRawResponse.model_validate_json(resp.content)

    def cancel_task(self, task_id: str, reason: str) -> Receipt:
        """``POST /api/v1/tasks/{id}:cancel``."""
        resp = self._request(
            "POST",
            f"{API_PREFIX}/tasks/{task_id}:cancel",
            json_body=ReasonBody(reason=reason),
        )
        return Receipt.model_validate_json(resp.content)

    def retry_task(
        self,
        task_id: str,
        reason: str = "",
        *,
        escalate: bool = False,
        max_tier: Tier | None = None,
    ) -> RetryReceipt:
        """``POST /api/v1/tasks/{id}:retry``; ``escalate`` asks for one rung up (T-072)."""
        resp = self._request(
            "POST",
            f"{API_PREFIX}/tasks/{task_id}:retry",
            json_body=RetryBody(reason=reason, escalate=escalate, max_tier=max_tier),
        )
        return RetryReceipt.model_validate_json(resp.content)

    def review_task(self, task_id: str, vendor: Vendor | None = None) -> Receipt:
        """``POST /api/v1/tasks/{id}:review``: an advisory review, by ``vendor`` if given."""
        resp = self._request(
            "POST",
            f"{API_PREFIX}/tasks/{task_id}:review",
            json_body=ReviewBody(vendor=vendor) if vendor is not None else None,
        )
        return Receipt.model_validate_json(resp.content)

    def integrate_task(self, task_id: str) -> Receipt:
        """``POST /api/v1/integrations``."""
        resp = self._request(
            "POST", f"{API_PREFIX}/integrations", json_body=IntegrationBody(task=task_id)
        )
        return Receipt.model_validate_json(resp.content)

    def merge_main(self, approval_id: str) -> MainlineMergeReceipt:
        """``POST /api/v1/integrations`` with an approved ``merge_main`` approval (T-069)."""
        resp = self._request(
            "POST", f"{API_PREFIX}/integrations", json_body=IntegrationBody(approval=approval_id)
        )
        return MainlineMergeReceipt.model_validate_json(resp.content)

    def list_events(self, *, after: int = 0, limit: int = 100) -> list[Event]:
        """``GET /api/v1/events``."""
        resp = self._request(
            "GET",
            f"{API_PREFIX}/events",
            params={"after": str(after), "limit": str(limit)},
        )
        return _EVENT_LIST_ADAPTER.validate_json(resp.content)

    def start_job(self, name: str, cmd: Sequence[str], *, cwd: Path, task_token: str) -> Receipt:
        """``POST /api/v1/jobs``."""
        body = JobStartBody(name=name, cmd=tuple(cmd), cwd=str(cwd))
        resp = self._request(
            "POST",
            f"{API_PREFIX}/jobs",
            json_body=body,
            extra_headers={"X-Orchestra-Task-Token": task_token},
        )
        return Receipt.model_validate_json(resp.content)

    def list_jobs(self, *, mission: str | None = None, task: str | None = None) -> list[JobSummary]:
        """``GET /api/v1/jobs``."""
        params: dict[str, str] = {}
        if mission is not None:
            params["mission"] = mission
        if task is not None:
            params["task"] = task
        resp = self._request("GET", f"{API_PREFIX}/jobs", params=params or None)
        return _JOB_LIST_ADAPTER.validate_json(resp.content)

    def get_job(self, job_id: str) -> JobSummary:
        """``GET /api/v1/jobs/{id}``."""
        resp = self._request("GET", f"{API_PREFIX}/jobs/{job_id}")
        return JobSummary.model_validate_json(resp.content)

    # ------------------------------------------------------------------------ M3 commander API

    def claim_seat(self, mission_id: str) -> SeatGrant:
        """``POST /api/v1/missions/{id}/seat:claim``."""
        resp = self._request("POST", f"{API_PREFIX}/missions/{mission_id}/seat:claim")
        return SeatGrant.model_validate_json(resp.content)

    def release_seat(self, mission_id: str, reason: str = "") -> Receipt:
        """``POST /api/v1/missions/{id}/seat:release``."""
        resp = self._request(
            "POST",
            f"{API_PREFIX}/missions/{mission_id}/seat:release",
            json_body=SeatReleaseBody(reason=reason),
        )
        return Receipt.model_validate_json(resp.content)

    def transfer_seat(self, mission_id: str, body: SeatTransferBody) -> Receipt:
        """``POST /api/v1/missions/{id}/seat:transfer``."""
        resp = self._request(
            "POST",
            f"{API_PREFIX}/missions/{mission_id}/seat:transfer",
            json_body=body,
        )
        return Receipt.model_validate_json(resp.content)

    def handover_branch(self, mission_id: str, branch_id: str, body: HandoverBody) -> Receipt:
        """``POST /api/v1/missions/{id}/branches/{b}:handover``."""
        resp = self._request(
            "POST",
            f"{API_PREFIX}/missions/{mission_id}/branches/{branch_id}:handover",
            json_body=body,
        )
        return Receipt.model_validate_json(resp.content)

    def relay_to_holder(self, mission_id: str, body: RelayBody) -> Receipt:
        """``POST /api/v1/missions/{id}/relay``."""
        resp = self._request(
            "POST",
            f"{API_PREFIX}/missions/{mission_id}/relay",
            json_body=body,
        )
        return Receipt.model_validate_json(resp.content)

    def answer_task(self, task_id: str, answer: str) -> Receipt:
        """``POST /api/v1/tasks/{id}:answer``."""
        resp = self._request(
            "POST",
            f"{API_PREFIX}/tasks/{task_id}:answer",
            json_body=AnswerBody(answer=answer),
        )
        return Receipt.model_validate_json(resp.content)

    def steer_task(self, task_id: str, text: str) -> Receipt:
        """``POST /api/v1/tasks/{id}:steer``."""
        resp = self._request(
            "POST",
            f"{API_PREFIX}/tasks/{task_id}:steer",
            json_body=SteerBody(text=text),
        )
        return Receipt.model_validate_json(resp.content)

    def get_task_diff(self, task_id: str) -> TaskDiffResponse:
        """``GET /api/v1/tasks/{id}/diff``."""
        resp = self._request("GET", f"{API_PREFIX}/tasks/{task_id}/diff")
        return TaskDiffResponse.model_validate_json(resp.content)

    def record_decision(self, mission_id: str, draft: DecisionDraft) -> DecisionCreated:
        """``POST /api/v1/missions/{id}/decisions``."""
        resp = self._request(
            "POST",
            f"{API_PREFIX}/missions/{mission_id}/decisions",
            json_body=draft,
        )
        return DecisionCreated.model_validate_json(resp.content)

    def supersede_decision(self, decision_id: str, body: SupersedeBody) -> DecisionCreated:
        """``POST /api/v1/decisions/{id}:supersede``."""
        resp = self._request(
            "POST",
            f"{API_PREFIX}/decisions/{decision_id}:supersede",
            json_body=body,
        )
        return DecisionCreated.model_validate_json(resp.content)

    def propose_mission(self, spec: MissionProposalSpec) -> MissionProposalResponse:
        """``POST /api/v1/mission-proposals``."""
        resp = self._request("POST", f"{API_PREFIX}/mission-proposals", json_body=spec)
        return MissionProposalResponse.model_validate_json(resp.content)

    def request_approval(
        self, mission_id: str, body: ApprovalBody
    ) -> ApprovalCreated | ApprovalDeferred:
        """``POST /api/v1/missions/{id}/approvals`` (201 ``ApprovalCreated``, or 202
        ``ApprovalDeferred`` when an unattended run put the request off until morning)."""
        resp = self._request(
            "POST",
            f"{API_PREFIX}/missions/{mission_id}/approvals",
            json_body=body,
        )
        if resp.status_code == 202:
            return ApprovalDeferred.model_validate_json(resp.content)
        return ApprovalCreated.model_validate_json(resp.content)

    def request_repo_init(
        self, mission_id: str, commit_message: str | None = None
    ) -> ApprovalCreated | ApprovalDeferred:
        """``POST /api/v1/missions/{id}/repo-init`` (201 ``ApprovalCreated``, or 202
        ``ApprovalDeferred`` when an unattended run put the request off until morning)."""
        resp = self._request(
            "POST",
            f"{API_PREFIX}/missions/{mission_id}/repo-init",
            json_body=RepoInitRequestBody(commit_message=commit_message),
        )
        if resp.status_code == 202:
            return ApprovalDeferred.model_validate_json(resp.content)
        return ApprovalCreated.model_validate_json(resp.content)

    def resolve_approval(self, approval_id: str, body: ApprovalResolveBody) -> Receipt:
        """``POST /api/v1/approvals/{id}:resolve``."""
        resp = self._request(
            "POST",
            f"{API_PREFIX}/approvals/{approval_id}:resolve",
            json_body=body,
        )
        return Receipt.model_validate_json(resp.content)

    def patch_mission(
        self, mission_id: str, spec: MissionSpec
    ) -> Receipt | ApprovalCreated | ApprovalDeferred:
        """``PATCH /api/v1/missions/{id}`` (200 ``Receipt``, or 202 ``ApprovalCreated`` /
        ``ApprovalDeferred``)."""
        resp = self._request("PATCH", f"{API_PREFIX}/missions/{mission_id}", json_body=spec)
        if resp.status_code == 202:
            return _approval_answer(resp.content)
        return Receipt.model_validate_json(resp.content)

    def write_knowledge(self, mission_id: str, body: KnowledgeBody) -> Receipt:
        """``POST /api/v1/missions/{id}/knowledge``."""
        resp = self._request(
            "POST",
            f"{API_PREFIX}/missions/{mission_id}/knowledge",
            json_body=body,
        )
        return Receipt.model_validate_json(resp.content)

    def list_docs(self, mission_id: str) -> DocList:
        """``GET /api/v1/missions/{id}/docs``."""
        resp = self._request("GET", f"{API_PREFIX}/missions/{mission_id}/docs")
        return DocList.model_validate_json(resp.content)

    def read_doc(self, mission_id: str, name: str) -> DocView:
        """``GET /api/v1/missions/{id}/docs/{name}``."""
        resp = self._request(
            "GET", f"{API_PREFIX}/missions/{mission_id}/docs/{quote(name, safe='')}"
        )
        return DocView.model_validate_json(resp.content)

    def write_doc(self, mission_id: str, name: str, text: str) -> DocWritten:
        """``PUT /api/v1/missions/{id}/docs/{name}``."""
        resp = self._request(
            "PUT",
            f"{API_PREFIX}/missions/{mission_id}/docs/{quote(name, safe='')}",
            json_body=DocBody(text=text),
        )
        return DocWritten.model_validate_json(resp.content)

    def deliver_task(self, task_id: str, body: DeliverBody) -> Receipt:
        """``POST /api/v1/tasks/{id}:deliver``."""
        resp = self._request("POST", f"{API_PREFIX}/tasks/{task_id}:deliver", json_body=body)
        return Receipt.model_validate_json(resp.content)

    def update_plan(self, mission_id: str, body: PlanBody) -> Receipt:
        """``POST /api/v1/missions/{id}/plans``."""
        resp = self._request(
            "POST",
            f"{API_PREFIX}/missions/{mission_id}/plans",
            json_body=body,
        )
        return Receipt.model_validate_json(resp.content)

    def change_scoreboard(self, mission_id: str, body: ScoreboardBody) -> ScoreboardReceipt:
        """``POST /api/v1/missions/{id}/scoreboard``."""
        resp = self._request(
            "POST",
            f"{API_PREFIX}/missions/{mission_id}/scoreboard",
            json_body=body,
        )
        return ScoreboardReceipt.model_validate_json(resp.content)

    def change_unattended(self, body: UnattendedBody) -> UnattendedReceipt:
        """``POST /api/v1/project/unattended``."""
        resp = self._request("POST", f"{API_PREFIX}/project/unattended", json_body=body)
        return UnattendedReceipt.model_validate_json(resp.content)

    def get_pending(self, *, after: int = 0, mission: str | None = None) -> PendingSummary:
        """``GET /api/v1/pending``."""
        params: dict[str, str] = {"after": str(after)}
        if mission is not None:
            params["mission"] = mission
        resp = self._request("GET", f"{API_PREFIX}/pending", params=params)
        return PendingSummary.model_validate_json(resp.content)

    def wait_events(
        self,
        *,
        after: int = 0,
        mission: str | None = None,
        timeout: int | None = None,
    ) -> PendingSummary:
        """``GET /api/v1/events/wait`` (long poll). A ``timeout`` above the kernel's limit
        (:data:`MAX_WAIT_SECONDS`) is waited out in consecutive polls."""
        remaining = timeout
        while True:
            segment = None if remaining is None else min(remaining, MAX_WAIT_SECONDS)
            found = self._wait_once(after=after, mission=mission, timeout=segment)
            if found.count or found.lines or remaining is None or segment is None:
                return found
            remaining -= segment
            if remaining <= 0:
                return found

    def get_wait_estimate(self, *, mission: str | None = None) -> WaitEstimate:
        """``GET /api/v1/events/wait-estimate``: how long a wait should last (T-061)."""
        params = {} if mission is None else {"mission": mission}
        resp = self._request("GET", f"{API_PREFIX}/events/wait-estimate", params=params)
        return WaitEstimate.model_validate_json(resp.content)

    def _wait_once(self, *, after: int, mission: str | None, timeout: int | None) -> PendingSummary:
        params: dict[str, str] = {"after": str(after)}
        if mission is not None:
            params["mission"] = mission
        if timeout is not None:
            params["timeout"] = str(timeout)
        http_timeout = float(timeout) + 15.0 if timeout is not None else None
        resp = self._request(
            "GET",
            f"{API_PREFIX}/events/wait",
            params=params,
            timeout=http_timeout,
        )
        return PendingSummary.model_validate_json(resp.content)

    # ------------------------------------------------------------------------ M3 round 8

    def get_quota(self) -> QuotaView:
        """``GET /api/v1/quota``."""
        resp = self._request("GET", f"{API_PREFIX}/quota")
        return QuotaView.model_validate_json(resp.content)

    def refresh_quota(self) -> QuotaView:
        """``POST /api/v1/quota:refresh``: read the vendors' windows now."""
        resp = self._request("POST", f"{API_PREFIX}/quota:refresh")
        return QuotaView.model_validate_json(resp.content)

    def propose(self, mission_id: str, body: ProposalBody) -> Receipt:
        """``POST /api/v1/missions/{id}/proposals``."""
        resp = self._request(
            "POST",
            f"{API_PREFIX}/missions/{mission_id}/proposals",
            json_body=body,
        )
        return Receipt.model_validate_json(resp.content)

    def record_utterance(self, body: UtteranceBody) -> Receipt | UtteranceIgnored:
        """``POST /api/v1/utterances``: a receipt, or ``UtteranceIgnored`` for a chat brain."""
        resp = self._request(
            "POST",
            f"{API_PREFIX}/utterances",
            json_body=body,
        )
        if resp.status_code == 200:
            return UtteranceIgnored.model_validate_json(resp.content)
        return Receipt.model_validate_json(resp.content)

    # ------------------------------------------------------------------------ transport

    def _request(
        self,
        method: str,
        path: str,
        *,
        params: Mapping[str, str] | None = None,
        json_body: BaseModel | None = None,
        json_exclude: set[str] | None = None,
        auth: bool = True,
        extra_headers: Mapping[str, str] | None = None,
        timeout: float | None = None,
    ) -> httpx.Response:
        headers: dict[str, str] = {HEADER_ENTRY: self._entry}
        if self._vendor is not None:
            headers[HEADER_VENDOR] = self._vendor.value
        if self._session_id:
            headers[HEADER_SESSION] = self._session_id
        if self._seat_token:
            headers[HEADER_SEAT_TOKEN] = self._seat_token
        if self._brain_entry:
            headers[HEADER_BRAIN_ENTRY] = self._brain_entry
        if auth and self._token is not None:
            headers["Authorization"] = f"Bearer {self._token}"
        if extra_headers:
            headers.update(extra_headers)

        payload: object = (
            json_body.model_dump(mode="json", exclude=json_exclude)
            if json_body is not None
            else None
        )
        try:
            if timeout is not None:
                resp = self._http.request(
                    method,
                    path,
                    params=params,
                    json=payload,
                    headers=headers,
                    timeout=timeout,
                )
            else:
                resp = self._http.request(
                    method,
                    path,
                    params=params,
                    json=payload,
                    headers=headers,
                )
        except (httpx.ConnectError, httpx.TimeoutException, httpx.NetworkError) as exc:
            raise KernelNotRunningError(
                f"无法连接到内核 ({self._http.base_url})",
                "内核可能尚未启动或已退出, 请先运行 `orchestra serve`.",
            ) from exc

        if resp.status_code >= 400:
            raise KernelApiError(resp.status_code, _parse_api_error(resp))
        return resp


def _parse_api_error(resp: httpx.Response) -> ApiError:
    try:
        return ApiError.model_validate_json(resp.content)
    except (ValidationError, json.JSONDecodeError, ValueError):
        return ApiError(
            code="internal",
            reason=f"内核返回 HTTP {resp.status_code} 错误",
            hint="请检查内核日志或确认请求参数后重试.",
        )
