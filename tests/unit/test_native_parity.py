"""T-082: a native session reads and does what the console shows, and two safety fixes.

A1-A3: the MCP pending block, ``mission_status`` and ``orchestra status`` carry the morning
report, the deferred list and the user's presence. A4-A5: the user's own CLI commands (never an
MCP tool). A6: the skill says nothing only the console can do. B8: only the user answers a chat
brain's tool question. B11: a hosted brain's packages are not the user's words. B12: ``plugin
install`` switches off Claude's attribution.
"""

import json
from collections.abc import AsyncIterator, Callable
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

import httpx
import pytest
from typer.testing import CliRunner

from orchestra.cli import common as cli_common
from orchestra.cli.main import app
from orchestra.cli.plugin import install_plugin
from orchestra.client import KernelClient
from orchestra.drivers.base import ToolStep, Turn
from orchestra.kernel import brains
from orchestra.kernel.api import create_app
from orchestra.kernel.clock import ManualClock
from orchestra.kernel.commands import Commands
from orchestra.kernel.core import Kernel
from orchestra.kernel.morning_report import ended_run_report
from orchestra.kernel.pending import Viewer, relevant_events, summarize
from orchestra.kernel.reducers import replay
from orchestra.kernel.reducers.state import STATE_VERSION
from orchestra.kernel.views import status_view
from orchestra.kernel.wait_summary import clip_report
from orchestra.mcp.tools import TOOL_SPECS, format_pending_block, format_status_compact
from orchestra.schemas.api import (
    HEADER_BRAIN_ENTRY,
    HEADER_ENTRY,
    HEADER_SESSION,
    HEADER_VENDOR,
    StatusView,
    UtteranceBody,
)
from orchestra.schemas.common import Vendor
from orchestra.schemas.events import BrainActor, EventType, KernelActor, UserActor
from orchestra.schemas.payloads import (
    ApprovalKind,
    ApprovalRequested,
    ApprovalResolved,
    BrainSessionStarted,
    ChatMember,
    ConsentChannel,
    PresenceSet,
    ToolPermissionRequest,
    UnattendedDeferred,
    UnattendedEnded,
    UnattendedPlanned,
    UnattendedStarted,
    UserConsent,
    UserUtterance,
    typed_draft,
)

from support import COMMANDER, KERNEL, TOKEN, USER, Run, task_spec

runner = CliRunner()
SRC = Path(__file__).resolve().parents[2] / "src" / "orchestra"
ENDS = datetime(2026, 12, 11, 7, 0, tzinfo=UTC)
ULID = "01ARZ3NDEKTSV4RRFFQ69G5FAV"
CRED = "test-api-cred"


# ---------------------------------------------------------------------------- state builders


def planned_run() -> Run:
    run = Run()
    run.mission()
    run.submit(task_spec("T-0001"))
    run.do(
        ApprovalRequested(approval="A-0001", kind=ApprovalKind.NIGHT_PLAN, question="plan"),
        actor=COMMANDER,
        mission=None,
    )
    run.do(
        UnattendedPlanned(approval="A-0001", tickets=("T-0001",), budget_pct=20, ends_at=ENDS),
        actor=COMMANDER,
        mission=None,
    )
    consent = UserConsent(channel=ConsentChannel.CONSOLE)
    run.do(
        ApprovalResolved(approval="A-0001", approved=True, consent=consent),
        actor=USER,
        mission=None,
    )
    run.do(UnattendedStarted(approval="A-0001"), actor=COMMANDER, mission=None)
    return run


def put_off(run: Run) -> None:
    run.do(
        UnattendedDeferred(
            approval="A-0001",
            kind="unplanned_approval",
            at=datetime(2026, 12, 11, 2, 30, tzinfo=UTC),
            subject="integration",
            reason="the mainline merge needs the user",
        ),
        actor=KERNEL,
        mission=None,
    )


def ended_run() -> Run:
    run = planned_run()
    put_off(run)
    run.do(UnattendedEnded(approval="A-0001", reason="requested"), actor=USER, mission=None)
    return run


# ---------------------------------------------------------------------------- A1: pending block


def test_the_pending_block_carries_the_morning_report_it_announces() -> None:
    run = ended_run()
    ended = run.events[-1:]
    pending = summarize(ended[0].seq - 1, ended[0].seq, ended, run.state)
    block = format_pending_block(pending)
    assert block is not None
    assert "早报见下" in block
    assert block.endswith(clip_report(pending.morning_report or ""))
    assert "无人值守运行早报" in block and "结束原因" in block


def test_a_long_report_is_cut_in_the_block_as_it_is_in_a_wait_summary() -> None:
    run = ended_run()
    ended = run.events[-1:]
    pending = summarize(ended[0].seq - 1, ended[0].seq, ended, run.state)
    long = pending.model_copy(update={"morning_report": "早报\n" + "行" * 3000})
    block = format_pending_block(long) or ""
    assert block.endswith("…") and len(block) < 1200
    assert block.endswith(clip_report(long.morning_report or ""))


def test_a_block_without_a_report_is_as_before() -> None:
    run = planned_run()
    pending = summarize(0, run.state.seq, run.events[-1:], run.state)
    assert pending.morning_report is None
    block = format_pending_block(pending)
    assert block is not None and "无人值守运行早报" not in block


# ---------------------------------------------------------------------------- A2, A3: status


def test_status_shows_what_was_put_off_why_it_ended_and_the_whole_report() -> None:
    run = ended_run()
    view = status_view(run.state, None)
    assert view.unattended is not None
    assert view.unattended.end_reason == "requested"
    assert view.unattended.morning_report == ended_run_report(run.state)
    text = format_status_compact(view)
    assert "ended: requested" in text
    assert "Deferred to morning (1)" in text and "the mainline merge needs the user" in text
    assert "Morning report:" in text and "无人值守运行早报" in text
    assert "仍待审批" in text


def test_a_long_report_in_mission_status_says_how_to_read_it_whole() -> None:
    run = ended_run()
    view = status_view(run.state, None)
    assert view.unattended is not None
    cut = view.unattended.model_copy(update={"morning_report": "早报\n" + "行" * 5000})
    text = format_status_compact(view.model_copy(update={"unattended": cut}))
    assert "orchestra status" in text and "(cut;" in text


def test_a_running_plan_has_no_report_yet() -> None:
    run = planned_run()
    assert ended_run_report(run.state) is None
    text = format_status_compact(status_view(run.state, None))
    assert "Morning report" not in text and "Unattended: active" in text


def test_the_report_can_be_written_again_after_a_replay() -> None:
    run = ended_run()
    again = replay(run.events)
    assert ended_run_report(again) == ended_run_report(run.state)
    assert STATE_VERSION >= 38  # UnattendedRun grew end_spent and end_started


def test_status_says_whether_the_user_is_here() -> None:
    run = Run()
    run.mission()
    here = format_status_compact(status_view(run.state, None))
    assert "Presence: user present" in here
    run.do(PresenceSet(away=True), actor=USER, mission=None)
    away = format_status_compact(status_view(run.state, None))
    assert "Presence: user AWAY (我先离开)" in away and "list what you skipped" in away
    run.do(PresenceSet(away=False), actor=USER, mission=None)
    assert "user present" in format_status_compact(status_view(run.state, None))


def test_the_cli_status_prints_presence_deferred_and_the_report(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    run = ended_run()
    run.do(PresenceSet(away=True), actor=USER, mission=None)
    view = status_view(run.state, None)
    patch_client(monkeypatch, answer(200, json_of(view)))
    result = runner.invoke(app, ["status"])
    assert result.exit_code == 0, result.output
    assert "用户: 不在 (我先离开)" in result.stdout
    assert "结束原因: requested" in result.stdout
    assert (
        "搁置到早上的事项" in result.stdout and "the mainline merge needs the user" in result.stdout
    )
    assert "无人值守运行早报" in result.stdout and "仍待审批" in result.stdout  # the whole report


# ---------------------------------------------------------------------------- A4, A5: the CLI


def json_of(model: Any) -> Any:
    return json.loads(model.model_dump_json())


def patch_client(monkeypatch: pytest.MonkeyPatch, handler: Any) -> None:
    def _open(_config_dir: Path | None, **_kw: Any) -> KernelClient:
        http = httpx.Client(
            base_url="http://127.0.0.1:9000", transport=httpx.MockTransport(handler)
        )
        return KernelClient(http, token=CRED, entry="cli", owns_client=True)

    monkeypatch.setattr(cli_common, "open_client", _open)


def answer(status: int, body: Any) -> Callable[[httpx.Request], httpx.Response]:
    def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(status, json=body)

    return handler


def never(request: httpx.Request) -> httpx.Response:
    pytest.fail(f"nothing should be sent, but {request.url} was")


def receipt(kind: EventType = EventType.PRESENCE_SET) -> dict[str, Any]:
    return {"seq": 3, "id": ULID, "type": kind.value}


def test_presence_commands_set_the_switch_as_the_user(monkeypatch: pytest.MonkeyPatch) -> None:
    seen: list[tuple[str, str, Any, str]] = []

    def handler(request: httpx.Request) -> httpx.Response:
        seen.append(
            (
                request.method,
                request.url.path,
                json.loads(request.content),
                request.headers["x-orchestra-entry"],
            )
        )
        return httpx.Response(200, json=receipt())

    patch_client(monkeypatch, handler)
    assert runner.invoke(app, ["presence", "away"]).exit_code == 0
    assert runner.invoke(app, ["presence", "back"]).exit_code == 0
    assert [(m, p, b, e) for m, p, b, e in seen] == [
        ("PUT", "/api/v1/project/presence", {"away": True}, "cli"),
        ("PUT", "/api/v1/project/presence", {"away": False}, "cli"),
    ]


def test_unattended_end_and_budget_send_the_ops_through_the_cli_entry(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    seen: list[tuple[Any, str]] = []

    def handler(request: httpx.Request) -> httpx.Response:
        seen.append((json.loads(request.content), request.headers["x-orchestra-entry"]))
        body = {
            **receipt(EventType.UNATTENDED_ENDED),
            "approval": "A-0001",
            "status": "ended",
        }
        return httpx.Response(200, json=body)

    patch_client(monkeypatch, handler)
    assert runner.invoke(app, ["unattended", "end"]).exit_code == 0
    done = runner.invoke(app, ["unattended", "budget", "25", "--reason", "more room"])
    assert done.exit_code == 0, done.output
    assert seen[0][0]["op"] == "end"
    assert seen[1][0] == {
        "op": "budget",
        "tasks": None,
        "ends_in_minutes": None,
        "ends_at": None,
        "budget_pct": 25.0,
        "reason": "more room",
    }
    assert {entry for _, entry in seen} == {"cli"}


def test_unattended_budget_out_of_range_is_refused_with_a_hint(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    patch_client(monkeypatch, never)
    result = runner.invoke(app, ["unattended", "budget", "80"])
    assert result.exit_code == 1
    assert "0 到 50" in result.output and "建议" in result.output


def test_a_kernel_refusal_of_a_user_command_is_a_clean_failure(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    error = {"code": "illegal_transition", "reason": "there is no run", "hint": "Nothing to end"}
    patch_client(monkeypatch, answer(409, error))
    result = runner.invoke(app, ["unattended", "end"])
    assert result.exit_code == 1 and "there is no run" in result.output


def test_approval_resolve_passes_the_night_plan_changes(monkeypatch: pytest.MonkeyPatch) -> None:
    seen: list[Any] = []

    def handler(request: httpx.Request) -> httpx.Response:
        seen.append(json.loads(request.content))
        return httpx.Response(200, json=receipt(EventType.APPROVAL_RESOLVED))

    patch_client(monkeypatch, handler)
    result = runner.invoke(
        app,
        [
            "approval",
            "resolve",
            "A-0001",
            "--approved",
            "--select",
            "0",
            "--select",
            "2",
            "--ends-in-minutes",
            "90",
            "--budget-pct",
            "15",
        ],
    )
    assert result.exit_code == 0, result.output
    assert seen[0]["selected"] == [0, 2]
    assert seen[0]["ends_in_minutes"] == 90 and seen[0]["budget_pct"] == 15
    assert seen[0]["consent"]["channel"] == "console"
    plain = runner.invoke(app, ["approval", "resolve", "A-0001", "--rejected"])
    assert plain.exit_code == 0 and seen[1]["selected"] is None
    bad = runner.invoke(app, ["approval", "resolve", "A-0001", "--approved", "--budget-pct", "90"])
    assert bad.exit_code != 0 and len(seen) == 2


def test_quota_refresh_reads_the_windows_first(monkeypatch: pytest.MonkeyPatch) -> None:
    paths: list[tuple[str, str]] = []

    def handler(request: httpx.Request) -> httpx.Response:
        paths.append((request.method, request.url.path))
        return httpx.Response(200, json={"vendors": []})

    patch_client(monkeypatch, handler)
    assert runner.invoke(app, ["quota"]).exit_code == 0
    assert runner.invoke(app, ["quota", "--refresh"]).exit_code == 0
    assert paths == [("GET", "/api/v1/quota"), ("POST", "/api/v1/quota:refresh")]


def test_approval_show_prints_requirements_drafts_and_evidence(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    run = planned_run()
    status = status_view(run.state, None)
    detail = {
        "summary": {"id": "A-0001", "mission": "M-0001", "kind": "requirements_review",
                    "question": "Approve the requirements?"},
        "status": "pending",
        "requirements_sha256": "ab12",
        "requirements_text": "# Requirements\nREQ-1: do the thing",
        "evidence": {
            "seq": 7,
            "at": "2026-12-11T01:00:00+00:00",
            "harness": "claude",
            "session_key": "s-1",
            "text": "looks good",
        },
    }  # fmt: skip

    def handler(request: httpx.Request) -> httpx.Response:
        if request.url.path == "/api/v1/approvals/A-0001":
            return httpx.Response(200, json=detail)
        return httpx.Response(200, json=json_of(status))

    patch_client(monkeypatch, handler)
    out = runner.invoke(app, ["approval", "show", "A-0001"])
    assert out.exit_code == 0, out.output
    assert "Approve the requirements?" in out.stdout
    assert "REQ-1: do the thing" in out.stdout and "looks good" in out.stdout


def test_approval_show_lists_the_drafts_of_a_night_plan(monkeypatch: pytest.MonkeyPatch) -> None:
    status = StatusView.model_validate(
        {
            "seq": 5,
            "unattended": {
                "status": "planned",
                "approval": "A-0002",
                "budget_pct": 20,
                "ends_at": "2026-12-11T07:00:00+00:00",
                "drafts": [{"index": 0, "title": "Write the parser"}],
            },
        }
    )
    detail = {
        "summary": {"id": "A-0002", "kind": "night_plan", "question": "Run tonight?"},
        "status": "pending",
    }

    def handler(request: httpx.Request) -> httpx.Response:
        if request.url.path == "/api/v1/approvals/A-0002":
            return httpx.Response(200, json=detail)
        return httpx.Response(200, json=json_of(status))

    patch_client(monkeypatch, handler)
    out = runner.invoke(app, ["approval", "show", "A-0002"])
    assert "[0] Write the parser" in out.stdout and "预算 20%" in out.stdout


def test_usage_prints_per_vendor_and_passes_the_range(monkeypatch: pytest.MonkeyPatch) -> None:
    seen: list[dict[str, str]] = []

    def handler(request: httpx.Request) -> httpx.Response:
        seen.append(dict(request.url.params))
        view = {
            "range": "3d",
            "mission": "M-0001",
            "now": "2026-12-11T09:00:00+00:00",
            "vendors": [
                {
                    "vendor": "claude",
                    "window_source": "fixed",
                    "quota_pct_known": True,
                    "total_tokens": 1200,
                    "total_quota_pct": 3.5,
                    "segments": [
                        {"key": "M-0001", "label": "demo", "kind": "mission", "tokens": 1200}
                    ],
                }
            ],
        }
        return httpx.Response(200, json=view)

    patch_client(monkeypatch, handler)
    out = runner.invoke(app, ["usage", "--mission", "M-0001", "--range", "3d"])
    assert out.exit_code == 0, out.output
    assert seen == [{"range": "3d", "mission": "M-0001"}]
    assert "claude: 1200 tokens" in out.stdout and "3.5%" in out.stdout
    assert runner.invoke(app, ["usage", "--range", "yesterday"]).exit_code != 0


def test_none_of_the_users_commands_is_a_tool_for_a_model() -> None:
    names = {spec.name for spec in TOOL_SPECS}
    assert not any(word in name for name in names for word in ("presence", "usage", "show"))
    assert "unattended" in names  # the commander's own tool; it has no end-by-user twin


# ---------------------------------------------------------------------------- the kernel side


@pytest.fixture
async def api(
    tmp_path: Path, clock: ManualClock
) -> AsyncIterator[tuple[httpx.AsyncClient, Kernel]]:
    async with Kernel.open(tmp_path, clock=clock) as kernel:
        started = BrainSessionStarted(
            member=ChatMember.CLAUDE, session_id="hosted-1", model="m", effort="e"
        )
        await kernel.emit(typed_draft(started, actor=KernelActor()))
        app_ = create_app(kernel, TOKEN, 51377)
        transport = httpx.ASGITransport(app=app_, raise_app_exceptions=False)
        async with httpx.AsyncClient(
            transport=transport,
            base_url="http://127.0.0.1:51377/api/v1",
            headers={"Authorization": f"Bearer {TOKEN}"},
        ) as client:
            yield client, kernel


CLI = {HEADER_ENTRY: "cli"}
CONSOLE = {HEADER_ENTRY: "console"}
NATIVE = {HEADER_ENTRY: "mcp", HEADER_VENDOR: "claude", HEADER_SESSION: "native-1"}
HOSTED = {
    HEADER_ENTRY: "mcp",
    HEADER_VENDOR: "claude",
    HEADER_SESSION: "hosted-1",
    HEADER_BRAIN_ENTRY: "chat",
}


async def test_the_presence_switch_is_the_users_not_a_models(
    api: tuple[httpx.AsyncClient, Kernel],
) -> None:
    client, kernel = api
    refused = await client.put("/project/presence", json={"away": True}, headers=NATIVE)
    assert refused.status_code >= 400 and kernel.state.away is False
    done = await client.put("/project/presence", json={"away": True}, headers=CLI)
    assert done.status_code == 200 and kernel.state.away is True
    event = next(kernel.events(done.json()["seq"] - 1, limit=1))
    assert event.actor == UserActor(entry="cli")  # the user, through the CLI entry


# ---------------------------------------------------------------------------- B11


async def test_a_hosted_brains_packages_are_not_recorded_as_the_users_words(
    api: tuple[httpx.AsyncClient, Kernel],
) -> None:
    client, kernel = api
    before = kernel.state.seq
    body = UtteranceBody(
        harness=Vendor.CLAUDE, session_key="hosted-1", text="[系统事件 #4] task T-0001 verified"
    )
    ignored = await client.post("/utterances", json=body.model_dump(mode="json"), headers=CLI)
    assert ignored.status_code == 200
    assert ignored.json()["ignored"] is True and "hosts" in ignored.json()["reason"]
    assert kernel.state.seq == before  # no event at all
    assert not any(e.type is EventType.USER_UTTERANCE for e in kernel.events(0))


async def test_a_native_sessions_prompt_is_recorded_as_before(
    api: tuple[httpx.AsyncClient, Kernel],
) -> None:
    client, kernel = api
    body = UtteranceBody(harness=Vendor.CLAUDE, session_key="native-1", text="yes, go ahead")
    done = await client.post("/utterances", json=body.model_dump(mode="json"), headers=CLI)
    assert done.status_code == 201 and done.json()["type"] == "user.utterance"
    assert any(e.type is EventType.USER_UTTERANCE for e in kernel.events(0))


def test_the_hook_treats_an_ignored_prompt_as_success(monkeypatch: pytest.MonkeyPatch) -> None:
    def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(200, json={"ignored": True, "reason": "a hosted brain"})

    def _open_hook(_config_dir: Path | None, *, entry: str, timeout: float = 2.0) -> KernelClient:
        http = httpx.Client(
            base_url="http://127.0.0.1:9000", transport=httpx.MockTransport(handler)
        )
        return KernelClient(http, token=CRED, entry=entry, owns_client=True)

    monkeypatch.setattr("orchestra.cli.hook.open_hook_client", _open_hook)
    payload = json.dumps({"session_id": "hosted-1", "prompt": "[系统事件 #1]"})
    result = runner.invoke(app, ["hook", "user-prompt", "--harness", "claude"], input=payload)
    assert result.exit_code == 0 and result.stdout == ""


def test_a_log_that_holds_such_utterances_still_replays_the_same() -> None:
    run = Run()
    run.mission()
    for text in ("[系统事件 #1] a", "[用户: 在场] b"):
        run.do(
            UserUtterance(harness=Vendor.CLAUDE, session_key="hosted-1", text=text), mission=None
        )
    assert replay(run.events) == run.state  # the reducers still take the old events


# ---------------------------------------------------------------------------- B8


def card_request() -> ToolPermissionRequest:
    return ToolPermissionRequest(
        brain=Vendor.CLAUDE, thread="thread-1", tool="Bash", summary="git push origin x"
    )


async def ask_card(kernel: Kernel) -> str:
    brain = BrainActor(vendor=Vendor.CLAUDE, session="hosted-1")
    _event, approval = await Commands(kernel).request_tool_permission(
        card_request(), "允许 Claude 使用 Bash: git push origin x", actor=brain
    )
    return approval


async def test_only_the_user_answers_a_chat_brains_tool_question(
    api: tuple[httpx.AsyncClient, Kernel],
) -> None:
    client, kernel = api
    approval = await ask_card(kernel)
    yes = {"approved": True, "consent": {"channel": "native", "question": "q", "answer": "ok"}}
    chat = {"approved": True, "consent": {"channel": "chat", "question": "q", "answer": "ok"}}
    for headers, body in ((NATIVE, yes), (HOSTED, chat)):
        refused = await client.post(f"/approvals/{approval}:resolve", json=body, headers=headers)
        assert refused.status_code == 409, refused.text
        assert "only the user decides" in refused.json()["reason"]
        assert "Carry on with other work" in refused.json()["hint"]
        assert kernel.state.approvals[approval].status.value == "pending"
    for headers in (CONSOLE, CLI):
        fresh = await ask_card(kernel)
        body = {"approved": False, "consent": {"channel": "console"}}
        done = await client.post(f"/approvals/{fresh}:resolve", json=body, headers=headers)
        assert done.status_code == 200, done.text
        assert kernel.state.approvals[fresh].status.value == "rejected"


async def test_a_native_sessions_view_does_not_show_the_card(
    api: tuple[httpx.AsyncClient, Kernel],
) -> None:
    client, kernel = api
    approval = await ask_card(kernel)
    for headers, shown in ((NATIVE, False), (HOSTED, False), (CLI, True), (CONSOLE, True)):
        view = StatusView.model_validate((await client.get("/status", headers=headers)).json())
        assert (approval in {a.id for a in view.pending_approvals}) is shown, headers
    seen = list(kernel.events(0))
    mine = relevant_events(seen, kernel.state, Viewer(brain=(Vendor.CLAUDE, "native-1")), None)
    assert not any(e.type is EventType.APPROVAL_REQUESTED for e in mine)
    user = relevant_events(seen, kernel.state, Viewer(), None)
    assert any(e.type is EventType.APPROVAL_REQUESTED for e in user)  # the user still hears of it
    pending = summarize(0, kernel.state.seq, mine, kernel.state)
    assert approval not in (format_pending_block(pending) or "")


# ---------------------------------------------------------------------------- B12


def settings_of(project: Path) -> dict[str, Any]:
    return json.loads((project / ".claude" / "settings.json").read_text(encoding="utf-8"))


def test_install_switches_off_claudes_attribution(tmp_path: Path) -> None:
    report = install_plugin(tmp_path, Vendor.CLAUDE, "orchestra")
    data = settings_of(tmp_path)
    assert data["attribution"] == {"commit": "", "pr": ""}
    assert data["includeCoAuthoredBy"] is False
    assert "UserPromptSubmit" in data["hooks"]  # the hook entry is still there
    assert (tmp_path / ".claude" / "settings.json") in report.written_files
    assert not [w for w in report.warnings if "attribution" in w]
    again = install_plugin(tmp_path, Vendor.CLAUDE, "orchestra")
    assert (tmp_path / ".claude" / "settings.json") in again.unchanged_files
    assert settings_of(tmp_path) == data


def test_install_merges_into_existing_settings_and_keeps_the_users_values(tmp_path: Path) -> None:
    path = tmp_path / ".claude" / "settings.json"
    path.parent.mkdir()
    mine = {"model": "opus", "attribution": {"commit": "Made with Claude", "pr": ""}}
    path.write_text(json.dumps(mine), encoding="utf-8")
    report = install_plugin(tmp_path, Vendor.CLAUDE, "orchestra")
    data = settings_of(tmp_path)
    assert data["model"] == "opus"
    assert data["attribution"] == {"commit": "Made with Claude", "pr": ""}  # not overwritten
    assert data["includeCoAuthoredBy"] is False  # the absent key is added
    assert any("attribution" in w and "保留" in w for w in report.warnings)


def test_keep_attribution_writes_neither_key(tmp_path: Path) -> None:
    install_plugin(tmp_path, Vendor.CLAUDE, "orchestra", keep_attribution=True)
    data = settings_of(tmp_path)
    assert "attribution" not in data and "includeCoAuthoredBy" not in data


def test_the_cli_option_and_other_harnesses(tmp_path: Path) -> None:
    base = ["plugin", "install", "--harness", "claude", "--command", "orchestra"]
    kept = tmp_path / "kept"
    out = runner.invoke(app, [*base, "--keep-attribution", "--project", str(kept)])
    assert out.exit_code == 0, out.output
    assert "attribution" not in settings_of(kept)
    plain = tmp_path / "plain"
    out = runner.invoke(app, [*base, "--project", str(plain)])
    assert out.exit_code == 0 and settings_of(plain)["attribution"] == {"commit": "", "pr": ""}
    codex = tmp_path / "codex"
    install_plugin(codex, Vendor.CODEX, "orchestra")
    assert not (codex / ".claude").exists()  # only Claude's project settings are touched


# ---------------------------------------------------------------------------- A6 and wording


COMMANDER_SKILL = SRC / "defaults" / "skills" / "orchestra-commander" / "SKILL.md"
CONSOLE_ONLY = ("the card has", "the card shows", "on the card", "a package that says")


def test_the_skill_says_nothing_only_the_console_can_do() -> None:
    skill = COMMANDER_SKILL.read_text(encoding="utf-8")
    for phrase in CONSOLE_ONLY:
        assert phrase not in skill, phrase
        assert phrase not in brains.INSTRUCTIONS, phrase
    assert 'mission_doc(op="read"' in skill  # the way to show the whole requirements text
    assert "`Presence:`" in skill and "mission_status" in skill
    assert (
        "final\n  report" in skill and "skip" in skill
    )  # a native session handles away like a brain
    assert "orchestra approval show" in skill and "orchestra presence away|back" in skill


def test_codex_command_notes_drop_the_shell_wrapper() -> None:
    exe = "C:\\Windows\\System32\\WindowsPowerShell\\v1.0\\powershell.exe"
    step = ToolStep(
        turn=Turn(id="t"),
        name="command",
        summary=f"completed (exit 0): \"{exe}\" -Command 'git status'",
    )
    assert brains.step_summary(step) == "completed (exit 0): git status"
    other = ToolStep(turn=Turn(id="t"), name="mcp:orchestra/mission_status", summary="started: x")
    assert brains.step_summary(other) == "started: x"
