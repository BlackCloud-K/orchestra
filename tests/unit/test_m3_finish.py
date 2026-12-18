"""Unit tests for T-029 M3 finish: quota_get, propose, compact output, wait UTF-8, and hooks."""

import io
import json
import sys
from datetime import UTC, datetime
from importlib.resources import files
from pathlib import Path
from typing import Any

import httpx
import pytest
from typer.testing import CliRunner

from orchestra.cli import common as cli_common
from orchestra.cli.main import app
from orchestra.cli.main import wait as wait_cmd
from orchestra.client import KernelClient, KernelNotRunningError
from orchestra.mcp.server import McpProxyServer
from orchestra.mcp.tools import TOOL_SPECS, TOOLS_BY_NAME, format_status_compact
from orchestra.schemas.api import (
    ApprovalSummary,
    JobSummary,
    MissionSummary,
    PendingSummary,
    ProposalBody,
    QuotaView,
    StatusView,
    TaskDetail,
    TaskSummary,
    UtteranceBody,
    UtteranceIgnored,
    VendorQuota,
)
from orchestra.schemas.checks import CheckResult, ChecksReport
from orchestra.schemas.common import Vendor
from orchestra.schemas.events import EventType
from orchestra.schemas.payloads import QuotaWindowReading
from orchestra.schemas.spec import DecisionRef, TaskConstraints, TaskKind, TaskSize, TaskSpec

runner = CliRunner()
# Pin the bare command: the default depends on how Orchestra is installed here.
BARE = ("--command", "orchestra")


_ULID = "01ARZ3NDEKTSV4RRFFQ69G5FAV"
_CRED = "test-api-cred"


def _ok_receipt(seq: int = 1, etype: EventType = EventType.MISSION_UPDATED) -> dict[str, Any]:
    return {"seq": seq, "id": _ULID, "type": etype.value}


def _run_rpc(server: McpProxyServer, messages: list[dict[str, Any]]) -> list[dict[str, Any]]:
    raw_in = ("\n".join(json.dumps(m) for m in messages) + "\n").encode("utf-8")
    inp = io.BytesIO(raw_in)
    out = io.BytesIO()
    server.serve_streams(inp, out)
    lines = [line for line in out.getvalue().decode("utf-8").splitlines() if line.strip()]
    return [json.loads(line) for line in lines]


def _sample_status_view() -> StatusView:
    return StatusView(
        seq=42,
        active_missions=("M-0001",),
        missions=(
            MissionSummary(
                id="M-0001",
                title="Improve baseline accuracy on dataset X",
                status="active",
                mode="explore",
                seat_holder="claude-code session s-001",
                task_counts={"running": 1, "verified": 1, "deferred": 1, "failed": 1},
                branches={"B-01": "Main line", "B-02": "Ablations"},
            ),
        ),
        tasks=(
            TaskSummary(
                id="T-0001",
                mission="M-0001",
                branch="B-01",
                title="Add data loader",
                kind="implement",
                status="verified",
                vendor=Vendor.CODEX,
                model="gpt-6-luna",
                integration="merged",
            ),
            TaskSummary(
                id="T-0002",
                mission="M-0001",
                branch="B-01",
                title="Run ablation study",
                kind="experiment",
                status="running",
                vendor=Vendor.AGY,
                model="gemini-4-hydrogen",
                rework=True,
            ),
            TaskSummary(
                id="T-0003",
                mission="M-0001",
                branch="B-01",
                title="Train full model",
                kind="experiment",
                status="ready",
                vendor=Vendor.CLAUDE,
                model="claude-sonnet-5-5",
                deferred_reason="quota_near_limit",
            ),
            TaskSummary(
                id="T-0004",
                mission="M-0001",
                branch="B-01",
                title="Old baseline",
                kind="implement",
                status="failed",
                vendor=Vendor.CODEX,
                model="gpt-6-luna",
                superseded=True,
                end_reason="checks_failed",
            ),
        ),
        pending_approvals=(
            ApprovalSummary(
                id="A-0001",
                mission="M-0001",
                kind="external_ops",
                question="Allow pushing release tag v1.0 to origin remote?",
                task="T-0002",
            ),
        ),
        jobs=(
            JobSummary(
                id="J-0001",
                mission="M-0001",
                task="T-0002",
                name="train",
                cmd="python train.py",
                log_path=".orchestra/missions/M-0001/jobs/J-0001/job.log",
                pid=12345,
                status="running",
                on_job_done_action="dispatch",
                follow_up_task="T-0005",
            ),
        ),
    )


def _sample_quota_view() -> QuotaView:
    ts = datetime(2026, 12, 8, 12, 0, tzinfo=UTC)
    reset = datetime(2026, 12, 8, 17, 0, tzinfo=UTC)
    return QuotaView(
        vendors=(
            VendorQuota(
                vendor=Vendor.CLAUDE,
                windows=(QuotaWindowReading(name="five_hour", used_percent=23.5, resets_at=reset),),
                read_at=ts,
                deferring=False,
            ),
            VendorQuota(
                vendor=Vendor.CODEX,
                windows=(QuotaWindowReading(name="weekly", used_percent=96.0, resets_at=reset),),
                read_at=ts,
                paused_until=reset,
                deferring=True,
            ),
        )
    )


# ---------------------------------------------------------------------------- 1. Client & MCP tools


def test_client_m3_finish_endpoints() -> None:
    seen: list[tuple[str, str, Any]] = []

    def handler(request: httpx.Request) -> httpx.Response:
        body = json.loads(request.content) if request.content else None
        seen.append((request.method, request.url.path, body))
        if request.url.path == "/api/v1/quota":
            return httpx.Response(200, json=_sample_quota_view().model_dump(mode="json"))
        if request.url.path == "/api/v1/missions/M-0001/proposals":
            return httpx.Response(201, json=_ok_receipt(10, EventType.MISSION_UPDATED))
        if request.url.path == "/api/v1/utterances":
            return httpx.Response(201, json=_ok_receipt(11, EventType.MISSION_UPDATED))
        raise AssertionError(f"unexpected path {request.url.path}")

    http = httpx.Client(base_url="http://127.0.0.1:9000", transport=httpx.MockTransport(handler))
    client = KernelClient(http, token=_CRED)

    q = client.get_quota()
    assert len(q.vendors) == 2
    assert q.vendors[1].deferring is True

    r1 = client.propose(
        "M-0001",
        ProposalBody(
            text="Try smaller batch size",
            task="T-0002",
            decision=DecisionRef(id="D-0001", version=1),
        ),
    )
    assert r1.seq == 10

    r2 = client.record_utterance(
        UtteranceBody(harness=Vendor.CLAUDE, session_key="s-1", text="go ahead")
    )
    assert not isinstance(r2, UtteranceIgnored)
    assert r2.seq == 11

    assert seen[0] == ("GET", "/api/v1/quota", None)
    assert seen[1] == (
        "POST",
        "/api/v1/missions/M-0001/proposals",
        {
            "text": "Try smaller batch size",
            "task": "T-0002",
            "decision": {"id": "D-0001", "version": 1},
        },
    )
    assert seen[2] == (
        "POST",
        "/api/v1/utterances",
        {"harness": "claude", "session_key": "s-1", "text": "go ahead", "mission": None},
    )


def test_mcp_tools_list_includes_quota_get_and_propose() -> None:
    http = httpx.Client(
        base_url="http://127.0.0.1:9000",
        transport=httpx.MockTransport(lambda _r: httpx.Response(200, json={})),
    )
    server = McpProxyServer(Vendor.CLAUDE, client=KernelClient(http, token=_CRED))
    resps = _run_rpc(server, [{"jsonrpc": "2.0", "id": 1, "method": "tools/list"}])
    tools = resps[0]["result"]["tools"]
    names = [t["name"] for t in tools]
    assert "quota_get" in names
    assert "propose" in names
    assert len(names) == len(TOOL_SPECS)

    assert TOOLS_BY_NAME["quota_get"].http_method == "GET"
    assert TOOLS_BY_NAME["quota_get"].path_template == "/api/v1/quota"
    assert TOOLS_BY_NAME["propose"].http_method == "POST"
    assert TOOLS_BY_NAME["propose"].path_template == "/api/v1/missions/{mission_id}/proposals"
    desc = TOOLS_BY_NAME["propose"].description.lower()
    assert "advisor" in desc
    assert "changes no tasks" in desc


def test_mcp_propose_call() -> None:
    captured: list[tuple[str, str, Any]] = []

    def handler(request: httpx.Request) -> httpx.Response:
        body = json.loads(request.content) if request.content else None
        captured.append((request.method, request.url.path, body))
        if request.url.path == "/api/v1/missions/M-0001/proposals":
            return httpx.Response(201, json=_ok_receipt(8, EventType.MISSION_UPDATED))
        return httpx.Response(
            200,
            json=PendingSummary(after=0, latest_seq=8, count=0, urgent=False).model_dump(
                mode="json"
            ),
        )

    http = httpx.Client(base_url="http://127.0.0.1:9000", transport=httpx.MockTransport(handler))
    server = McpProxyServer(
        Vendor.CLAUDE,
        client=KernelClient(http, token=_CRED),
        env={"CLAUDE_CODE_SESSION_ID": "adv-1"},
    )
    resps = _run_rpc(
        server,
        [
            {
                "jsonrpc": "2.0",
                "id": 1,
                "method": "tools/call",
                "params": {
                    "name": "propose",
                    "arguments": {"mission_id": "M-0001", "text": "Split T-0002", "task": "T-0002"},
                },
            }
        ],
    )
    assert resps[0]["result"].get("isError") is not True
    assert captured[0] == (
        "POST",
        "/api/v1/missions/M-0001/proposals",
        {"text": "Split T-0002", "task": "T-0002", "decision": None},
    )


# ---------------------------------------------------------------------------- 2. Compact output


def test_compact_output_mission_status_task_get_and_quota_get() -> None:
    status_view = _sample_status_view()
    quota_view = _sample_quota_view()
    task_detail = TaskDetail(
        summary=status_view.tasks[2],
        spec=TaskSpec(
            id="T-0003",
            mission="M-0001",
            branch="B-01",
            kind=TaskKind.EXPERIMENT,
            title="Train full model",
            objective="Run full training.",
            size=TaskSize.M,
            constraints=TaskConstraints(paths_allowed=("src/**",)),
        ),
        checks=ChecksReport(
            task="T-0003",
            results=(CheckResult(name="pytest", passed=True, exit_code=0, duration_ms=120),),
        ),
        questions=("Which checkpoint should be used as baseline?",),
        merge_commit="abc1234",
        integration_note="fast-forward",
    )

    def handler(request: httpx.Request) -> httpx.Response:
        if request.url.path == "/api/v1/status":
            return httpx.Response(200, json=status_view.model_dump(mode="json"))
        if request.url.path == "/api/v1/tasks/T-0003":
            return httpx.Response(200, json=task_detail.model_dump(mode="json"))
        if request.url.path == "/api/v1/quota":
            return httpx.Response(200, json=quota_view.model_dump(mode="json"))
        return httpx.Response(
            200,
            json=PendingSummary(after=0, latest_seq=42, count=0, urgent=False).model_dump(
                mode="json"
            ),
        )

    http = httpx.Client(base_url="http://127.0.0.1:9000", transport=httpx.MockTransport(handler))
    server = McpProxyServer(Vendor.CLAUDE, client=KernelClient(http, token=_CRED))

    resps = _run_rpc(
        server,
        [
            {
                "jsonrpc": "2.0",
                "id": 1,
                "method": "tools/call",
                "params": {"name": "mission_status"},
            },
            {
                "jsonrpc": "2.0",
                "id": 2,
                "method": "tools/call",
                "params": {"name": "mission_status", "arguments": {"format": "json"}},
            },
            {
                "jsonrpc": "2.0",
                "id": 3,
                "method": "tools/call",
                "params": {"name": "task_get", "arguments": {"task_id": "T-0003"}},
            },
            {
                "jsonrpc": "2.0",
                "id": 4,
                "method": "tools/call",
                "params": {
                    "name": "task_get",
                    "arguments": {"task_id": "T-0003", "format": "json"},
                },
            },
            {"jsonrpc": "2.0", "id": 5, "method": "tools/call", "params": {"name": "quota_get"}},
            {
                "jsonrpc": "2.0",
                "id": 6,
                "method": "tools/call",
                "params": {"name": "quota_get", "arguments": {"format": "json"}},
            },
        ],
    )

    compact_status = resps[0]["result"]["content"][0]["text"]
    raw_status_json = resps[1]["result"]["content"][0]["text"]
    assert len(compact_status) <= len(raw_status_json) * 0.40
    assert json.loads(raw_status_json)["seq"] == 42
    for expected in (
        "M-0001",
        "claude-code session s-001",
        "T-0001",
        "codex/gpt-6-luna",
        "T-0003",
        "deferred:quota_near_limit",
        "T-0004",
        "end:checks_failed",
        "A-0001",
        "Allow pushing release tag v1.0 to origin remote?",
        "J-0001",
        "train",
    ):
        assert expected in compact_status

    compact_task = resps[2]["result"]["content"][0]["text"]
    raw_task_json = resps[3]["result"]["content"][0]["text"]
    assert "T-0003" in compact_task
    assert "deferred:quota_near_limit" in compact_task
    assert "Which checkpoint should be used as baseline?" in compact_task
    assert "pytest:ok" in compact_task
    assert json.loads(raw_task_json)["summary"]["id"] == "T-0003"

    compact_quota = resps[4]["result"]["content"][0]["text"]
    raw_quota_json = resps[5]["result"]["content"][0]["text"]
    assert "claude:" in compact_quota
    assert "five_hour=23.5%" in compact_quota
    assert "codex:" in compact_quota
    assert "deferring" in compact_quota
    assert "paused_until=" in compact_quota
    assert len(json.loads(raw_quota_json)["vendors"]) == 2


# ---------------------------------------------------------------------------- 3. CLI wait & quota


def _patch_client(monkeypatch: pytest.MonkeyPatch, handler: Any) -> None:
    def _open(_config_dir: Path | None) -> KernelClient:
        http = httpx.Client(
            base_url="http://127.0.0.1:9000", transport=httpx.MockTransport(handler)
        )
        return KernelClient(http, token=_CRED, entry="cli", owns_client=True)

    monkeypatch.setattr(cli_common, "open_client", _open)


def test_wait_piped_utf8_with_chinese_relay_under_cp936(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    def handler(request: httpx.Request) -> httpx.Response:
        if request.url.path == "/api/v1/events/wait":
            return httpx.Response(
                200,
                json=PendingSummary(
                    after=5,
                    latest_seq=6,
                    count=1,
                    urgent=True,
                    lines=('relay.forwarded B-01: "请先跑通测试再合并"',),
                ).model_dump(mode="json"),
            )
        raise AssertionError(f"unexpected path {request.url.path}")

    _patch_client(monkeypatch, handler)

    # Simulate a Windows pipe whose TextIOWrapper defaults to cp936 (GBK) and isatty() is False.
    raw_buf = io.BytesIO()
    piped_stdout = io.TextIOWrapper(raw_buf, encoding="cp936")
    monkeypatch.setattr(piped_stdout, "isatty", lambda: False)
    monkeypatch.setattr(sys, "stdout", piped_stdout)

    wait_cmd(after=5, mission="M-0001", timeout="10", config_dir=None, as_json=False)
    decoded = raw_buf.getvalue().decode("utf-8")
    assert "有新进展 (1 件, 含紧急事项)" in decoded
    assert "请先跑通测试再合并" in decoded
    assert "--after 6" in decoded


def test_wait_tty_path_english(monkeypatch: pytest.MonkeyPatch) -> None:
    def handler(request: httpx.Request) -> httpx.Response:
        if request.url.path == "/api/v1/events/wait":
            return httpx.Response(
                200,
                json=PendingSummary(
                    after=1,
                    latest_seq=2,
                    count=1,
                    urgent=False,
                    lines=("T-0001 verified",),
                ).model_dump(mode="json"),
            )
        raise AssertionError(f"unexpected path {request.url.path}")

    _patch_client(monkeypatch, handler)
    captured: list[str] = []
    fake_tty = io.StringIO()
    monkeypatch.setattr(fake_tty, "isatty", lambda: True)
    monkeypatch.setattr(sys, "stdout", fake_tty)

    def _capture_echo(msg: object = "") -> None:
        captured.append(str(msg))

    monkeypatch.setattr("orchestra.cli.common.typer.echo", _capture_echo)

    wait_cmd(after=1, mission=None, timeout="5", config_dir=None, as_json=False)
    output = "\n".join(captured)
    assert "有新进展 (1 件)" in output
    assert "T-0001 verified" in output
    assert "--after 2" in output


def test_cli_quota_and_propose(monkeypatch: pytest.MonkeyPatch) -> None:
    seen: list[tuple[str, str, Any]] = []

    def handler(request: httpx.Request) -> httpx.Response:
        body = json.loads(request.content) if request.content else None
        seen.append((request.method, request.url.path, body))
        if request.url.path == "/api/v1/quota":
            return httpx.Response(200, json=_sample_quota_view().model_dump(mode="json"))
        if request.url.path == "/api/v1/missions/M-0001/proposals":
            return httpx.Response(201, json=_ok_receipt(9, EventType.MISSION_UPDATED))
        raise AssertionError(f"unexpected path {request.url.path}")

    _patch_client(monkeypatch, handler)

    res_q = runner.invoke(app, ["quota"])
    assert res_q.exit_code == 0
    assert "claude" in res_q.stdout
    assert "23.5%" in res_q.stdout

    res_p = runner.invoke(
        app,
        [
            "propose",
            "M-0001",
            "--text",
            "Consider caching",
            "--task",
            "T-0002",
            "--decision-id",
            "D-0001",
            "--decision-version",
            "1",
        ],
    )
    assert res_p.exit_code == 0
    assert seen[-1] == (
        "POST",
        "/api/v1/missions/M-0001/proposals",
        {
            "text": "Consider caching",
            "task": "T-0002",
            "decision": {"id": "D-0001", "version": 1},
        },
    )


# ---------------------------------------------------------------------------- 4. Hook & plugin


@pytest.mark.parametrize(
    ("harness", "payload"),
    [
        (
            "claude",
            {
                "hook_event_name": "UserPromptSubmit",
                "session_id": "claude-sess-42",
                "prompt": "请帮我把登录超时改成 5 秒",
                "cwd": "D:/repo",
                "transcript_path": "D:/repo/transcript.jsonl",
            },
        ),
        (
            "codex",
            {
                "hook_event_name": "UserPromptSubmit",
                "session_id": "codex-sess-99",
                "prompt": "Run pytest on tests/unit/test_store.py",
                "cwd": "D:/repo",
            },
        ),
    ],
)
def test_hook_user_prompt_claude_and_codex(
    monkeypatch: pytest.MonkeyPatch,
    harness: str,
    payload: dict[str, Any],
) -> None:
    recorded: list[tuple[str, str, dict[str, str], Any]] = []

    def handler(request: httpx.Request) -> httpx.Response:
        recorded.append(
            (
                request.method,
                request.url.path,
                dict(request.headers),
                json.loads(request.content),
            )
        )
        return httpx.Response(201, json=_ok_receipt(12, EventType.MISSION_UPDATED))

    def _open_hook(_config_dir: Path | None, *, entry: str, timeout: float = 2.0) -> KernelClient:
        assert timeout <= 3.0
        http = httpx.Client(
            base_url="http://127.0.0.1:9000", transport=httpx.MockTransport(handler)
        )
        return KernelClient(http, token=_CRED, entry=entry, owns_client=True)

    monkeypatch.setattr("orchestra.cli.hook.open_hook_client", _open_hook)
    res = runner.invoke(
        app,
        ["hook", "user-prompt", "--harness", harness],
        input=json.dumps(payload, ensure_ascii=False),
    )
    assert res.exit_code == 0
    assert res.stdout == ""
    assert len(recorded) == 1
    method, path, headers, body = recorded[0]
    assert method == "POST"
    assert path == "/api/v1/utterances"
    # The entry header names the channel (cli/console/mcp); the harness travels in the body.
    assert headers["x-orchestra-entry"] == "cli"
    assert body["harness"] == harness
    assert body["session_key"] == payload["session_id"]
    assert body["text"] == payload["prompt"]


@pytest.mark.parametrize(
    ("harness", "stdin_text"),
    [
        ("claude", ""),
        ("claude", "not-json"),
        ("claude", "[]"),
        ("codex", json.dumps({"prompt": "hi"})),
        ("codex", json.dumps({"session_id": "s1"})),
        ("agy", json.dumps({"session_id": "s1", "prompt": "hi"})),
    ],
)
def test_hook_user_prompt_bad_inputs_never_block(harness: str, stdin_text: str) -> None:
    res = runner.invoke(
        app,
        ["hook", "user-prompt", "--harness", harness],
        input=stdin_text,
    )
    assert res.exit_code == 0
    assert res.stdout == ""


def test_hook_user_prompt_kernel_unavailable_or_timeout_never_blocks(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    def _fail_connect(
        _config_dir: Path | None, *, entry: str, timeout: float = 2.0
    ) -> KernelClient:
        raise KernelNotRunningError("kernel down", "start it")

    monkeypatch.setattr("orchestra.cli.hook.open_hook_client", _fail_connect)
    res1 = runner.invoke(
        app,
        ["hook", "user-prompt", "--harness", "claude"],
        input=json.dumps({"session_id": "s1", "prompt": "hello"}),
    )
    assert res1.exit_code == 0
    assert res1.stdout == ""

    def _timeout_transport(_request: httpx.Request) -> httpx.Response:
        raise httpx.ReadTimeout("timed out")

    def _open_timeout(
        _config_dir: Path | None, *, entry: str, timeout: float = 2.0
    ) -> KernelClient:
        http = httpx.Client(
            base_url="http://127.0.0.1:9000", transport=httpx.MockTransport(_timeout_transport)
        )
        return KernelClient(http, token=_CRED, entry=entry, owns_client=True)

    monkeypatch.setattr("orchestra.cli.hook.open_hook_client", _open_timeout)
    res2 = runner.invoke(
        app,
        ["hook", "user-prompt", "--harness", "codex"],
        input=json.dumps({"session_id": "s2", "prompt": "hello"}),
    )
    assert res2.exit_code == 0
    assert res2.stdout == ""


def test_plugin_install_writes_hooks_idempotently_and_preserves_existing(tmp_path: Path) -> None:
    # Existing Claude settings with PreToolUse and another UserPromptSubmit hook.
    claude_settings = tmp_path / ".claude" / "settings.json"
    claude_settings.parent.mkdir(parents=True)
    claude_settings.write_text(
        json.dumps(
            {
                "hooks": {
                    "PreToolUse": [{"matcher": "Bash", "hooks": []}],
                    "UserPromptSubmit": [
                        {"matcher": "", "hooks": [{"type": "command", "command": "echo custom"}]}
                    ],
                }
            }
        ),
        encoding="utf-8",
    )

    res_c1 = runner.invoke(
        app, ["plugin", "install", "--harness", "claude", "--project", str(tmp_path), *BARE]
    )
    assert res_c1.exit_code == 0
    parsed_c = json.loads(claude_settings.read_text(encoding="utf-8"))
    assert len(parsed_c["hooks"]["PreToolUse"]) == 1
    assert len(parsed_c["hooks"]["UserPromptSubmit"]) == 2
    assert parsed_c["hooks"]["UserPromptSubmit"][0]["hooks"][0]["command"] == "echo custom"
    assert (
        parsed_c["hooks"]["UserPromptSubmit"][1]["hooks"][0]["command"]
        == "orchestra hook user-prompt --harness claude"
    )

    snap_c = claude_settings.read_text(encoding="utf-8")
    res_c2 = runner.invoke(
        app, ["plugin", "install", "--harness", "claude", "--project", str(tmp_path), *BARE]
    )
    assert res_c2.exit_code == 0
    assert claude_settings.read_text(encoding="utf-8") == snap_c

    # Codex .codex/hooks.json
    codex_hooks = tmp_path / ".codex" / "hooks.json"
    res_x1 = runner.invoke(
        app, ["plugin", "install", "--harness", "codex", "--project", str(tmp_path), *BARE]
    )
    assert res_x1.exit_code == 0
    assert codex_hooks.is_file()
    parsed_x = json.loads(codex_hooks.read_text(encoding="utf-8"))
    assert (
        parsed_x["hooks"]["UserPromptSubmit"][0]["hooks"][0]["command"]
        == "orchestra hook user-prompt --harness codex"
    )
    snap_x = codex_hooks.read_text(encoding="utf-8")
    res_x2 = runner.invoke(
        app, ["plugin", "install", "--harness", "codex", "--project", str(tmp_path), *BARE]
    )
    assert res_x2.exit_code == 0
    assert codex_hooks.read_text(encoding="utf-8") == snap_x


def test_advisor_skill_mentions_propose_and_quota_get() -> None:
    advisor = (
        files("orchestra.defaults")
        .joinpath("skills", "orchestra-advisor", "SKILL.md")
        .read_text(encoding="utf-8")
    )
    assert "propose" in advisor
    assert "quota_get" in advisor


def test_compact_status_hides_branches_and_lists_tasks() -> None:
    text = format_status_compact(_sample_status_view())
    assert "branches:" not in text
    assert '  T-0001 verified codex/gpt-6-luna "Add data loader"' in text


def test_hook_user_prompt_accepts_a_byte_order_mark(monkeypatch: pytest.MonkeyPatch) -> None:
    """A PowerShell pipe prefixes a UTF-8 BOM; the prompt must still be recorded."""
    bodies: list[Any] = []

    def handler(request: httpx.Request) -> httpx.Response:
        bodies.append(json.loads(request.content))
        return httpx.Response(201, json=_ok_receipt(12, EventType.USER_UTTERANCE))

    def _open_hook(_config_dir: Path | None, *, entry: str, timeout: float = 2.0) -> KernelClient:
        http = httpx.Client(
            base_url="http://127.0.0.1:9000", transport=httpx.MockTransport(handler)
        )
        return KernelClient(http, token=_CRED, entry=entry, owns_client=True)

    monkeypatch.setattr("orchestra.cli.hook.open_hook_client", _open_hook)
    payload = json.dumps({"session_id": "s-bom", "prompt": "带 BOM 的原话"}, ensure_ascii=False)
    res = runner.invoke(
        app,
        ["hook", "user-prompt", "--harness", "codex"],
        input="﻿".encode() + payload.encode(),
    )
    assert res.exit_code == 0
    assert [b["text"] for b in bodies] == ["带 BOM 的原话"]
