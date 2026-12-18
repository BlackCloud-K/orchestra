"""T-093: ``orchestra ask`` and its get, cancel and list subcommands (fake service)."""

import json
from collections.abc import Callable
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

import httpx
from typer.testing import CliRunner

from orchestra.cli.ask import AskDeps
from orchestra.cli.main import app
from orchestra.client import KernelClient, PersonalConnection
from orchestra.drivers.delegate_env import DELEGATED_ENV
from orchestra.schemas.api import KernelInfo
from orchestra.schemas.common import Vendor
from orchestra.schemas.personal import (
    AskCancelResponse,
    AskGetResponse,
    AskItem,
    AskListResponse,
    AskResponse,
    AskStatus,
    AskSummary,
    DeniedAction,
    ModelReport,
    ServiceInfo,
)

NOW = datetime(2026, 12, 1, 9, 0, tzinfo=UTC)
TOKEN = "a" * 32
ITEM = AskItem(
    id="Q-001",
    target=Vendor.CODEX,
    status=AskStatus.SUCCEEDED,
    model=ModelReport(observed="gpt-x"),
    answer="the answer",
    denied_actions=(DeniedAction(action="command: curl"),),
)


class Service:
    """A fake personal service: records each request and answers by path."""

    def __init__(self, capabilities: tuple[str, ...] = ("models", "stop", "ask")) -> None:
        self.capabilities = capabilities
        self.item = ITEM
        self.requests: list[tuple[str, str, dict[str, Any] | None, dict[str, str]]] = []

    def handler(self, request: httpx.Request) -> httpx.Response:
        body = json.loads(request.content) if request.content else None
        self.requests.append((request.method, request.url.path, body, dict(request.headers)))
        path = request.url.path
        if path == "/api/v1/asks" and request.method == "POST":
            wait = body["wait_seconds"] if body else 0
            result = AskResponse(request_key="auto-1", items=(self.item,), wait_seconds=wait)
        elif path == "/api/v1/asks:get":
            result = AskGetResponse(items=(ITEM,), until="any", done=True, wait_seconds=0)
        elif path.endswith(":cancel"):
            result = AskCancelResponse(item=ITEM, cancelled=False, note="already ended")
        else:
            summary = AskSummary(
                id="Q-001",
                target=Vendor.CODEX,
                status=AskStatus.SUCCEEDED,
                entry="mcp",
                accepted_at=NOW,
                answer_chars=10,
            )
            result = AskListResponse(items=(summary,))
        return httpx.Response(200, content=result.model_dump_json())

    def connect(self, state: Path) -> PersonalConnection:
        http = httpx.Client(
            base_url="http://127.0.0.1:9", transport=httpx.MockTransport(self.handler)
        )
        return PersonalConnection(
            client=KernelClient(http, token=TOKEN, owns_client=True),
            registration=KernelInfo(port=9, pid=1, project=str(state), started_at=NOW),
            info=ServiceInfo(
                pid=1, state_dir=str(state), version="t", capabilities=self.capabilities
            ),
        )


def run(
    service: Service,
    *args: str,
    stdin: str | None = None,
    env: dict[str, str] | None = None,
    cwd: Callable[[], Path] = Path.cwd,
) -> tuple[int, str]:
    deps = AskDeps(
        connect=service.connect,
        read_stdin=lambda: stdin or "",
        stdin_is_tty=lambda: stdin is None,
        cwd=cwd,
    )
    result = CliRunner().invoke(app, ["ask", *args], obj=deps, env=env)
    return result.exit_code, result.output


def test_ask_submits_and_prints_the_answer(tmp_path: Path) -> None:
    service = Service()
    code, output = run(service, "--to", "codex", "hello there", "--cwd", str(tmp_path))
    assert code == 0, output
    assert "the answer" in output
    assert "被拒: command: curl" in output
    ((method, path, body, headers),) = service.requests
    assert (method, path) == ("POST", "/api/v1/asks")
    assert body is not None
    assert body["target"] == "codex"
    assert body["prompt"] == "hello there"
    assert body["cwd"] == str(tmp_path.resolve())
    assert body["wait_seconds"] == 50
    assert headers["x-orchestra-entry"] == "cli"


def test_ask_reads_stdin_with_wait_zero_and_two_targets(tmp_path: Path) -> None:
    service = Service()
    code, output = run(
        service,
        "--to",
        "claude",
        "--to",
        "gemini",
        "--wait",
        "0",
        "--json",
        stdin="from stdin",
        cwd=lambda: tmp_path,
    )
    assert code == 0, output
    assert AskResponse.model_validate_json(output).wait_seconds == 0
    body = service.requests[0][2]
    assert body is not None
    assert body["targets"] == ["claude", "agy"]
    assert body["prompt"] == "from stdin"
    assert body["wait_seconds"] == 0


def test_ask_continue_sends_the_earlier_id_and_no_directory(tmp_path: Path) -> None:
    service = Service()
    code, output = run(service, "--continue", "Q-001", "go on", cwd=lambda: tmp_path)
    assert code == 0, output
    body = service.requests[0][2]
    assert body is not None
    assert body["continue_from"] == "Q-001"
    assert body.get("target") is None
    assert body.get("cwd") is None  # the service keeps the earlier request's directory
    code, output = run(Service(), "--continue", "Q-001", "--to", "codex", "--to", "agy", "x")
    assert code == 1
    assert "--continue" in output


def test_refused_actions_show_why_they_were_refused() -> None:
    service = Service()
    denied = (
        DeniedAction(action="command: npm", kind="no_approval"),
        DeniedAction(action="Write: a", kind="policy"),
    )
    service.item = ITEM.model_copy(update={"denied_actions": denied})
    code, output = run(service, "--to", "codex", "hello")
    assert code == 0, output
    assert "被拒: command: npm (后台无人可批准)" in output
    assert "被拒: Write: a (被规则拒绝或原因未报告)" in output


def test_ask_without_a_target_or_message_fails_with_a_hint() -> None:
    code, output = run(Service(), "hello")
    assert code == 1
    assert "--to" in output
    code, output = run(Service(), "--to", "codex")
    assert code == 1
    assert "没有给出消息" in output


def test_get_cancel_and_list() -> None:
    service = Service()
    code, output = run(service, "get", "Q-001", "--wait", "3")
    assert code == 0, output
    assert "the answer" in output
    assert service.requests[-1][2] == {
        "id": None,
        "ids": ["Q-001"],
        "until": "any",
        "wait_seconds": 3.0,
    }
    code, output = run(service, "cancel", "Q-001")
    assert code == 0, output
    assert "already ended" in output
    assert service.requests[-1][1] == "/api/v1/asks/Q-001:cancel"
    code, output = run(service, "list")
    assert code == 0, output
    assert "Q-001" in output
    assert "[mcp]" in output
    code, output = run(service, "list", "--json")
    assert AskListResponse.model_validate_json(output).items[0].id == "Q-001"


def test_an_old_service_without_asks_is_named() -> None:
    code, output = run(Service(capabilities=("models", "stop")), "list")
    assert code == 1
    assert "orchestra service start" in output


def test_a_delegate_may_read_and_cancel_but_not_submit() -> None:
    service = Service()
    marked = {DELEGATED_ENV: "1"}
    code, output = run(service, "--to", "codex", "again", env=marked)
    assert code == 1
    assert DELEGATED_ENV in output
    assert "orchestra ask" in output
    assert service.requests == []
    for args in (("get", "Q-001"), ("cancel", "Q-001"), ("list",)):
        code, output = run(service, *args, env=marked)
        assert code == 0, output
    assert len(service.requests) == 3
