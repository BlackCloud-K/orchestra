"""The pieces of the brain host that need no running host: the recorded state, the whitelist,
the wake rule, the driver set-up and the chat entry of ``orchestra mcp``."""

import io
import json
from collections.abc import AsyncIterator
from datetime import timedelta
from pathlib import Path
from typing import Any

import httpx
import pytest
import yaml
from pydantic import ValidationError
from typer.testing import CliRunner

from orchestra.cli.main import app
from orchestra.client import KernelClient
from orchestra.drivers.agy import mcp_servers_config
from orchestra.drivers.claude import LeanMode
from orchestra.drivers.claude.launch import mcp_config_text
from orchestra.kernel.brain_drivers import (
    build_brain_drivers,
    claude_lean,
    fake_brain_drivers,
    kernel_mcp_for,
    state_root,
)
from orchestra.kernel.brain_wake import held_missions, plan_wake, wake_text
from orchestra.kernel.clock import ManualClock
from orchestra.kernel.config import (
    ConfigError,
    allowed_models,
    ensure_default_configs,
    load_configs,
)
from orchestra.kernel.core import Kernel
from orchestra.kernel.identity import chat_entry_for, is_hosted_brain, session_identity
from orchestra.kernel.reducers import InvalidEventError, replay
from orchestra.kernel.reducers.state import TaskStatus
from orchestra.mcp.server import McpProxyServer
from orchestra.schemas.api import HEADER_BRAIN_ENTRY, PendingSummary
from orchestra.schemas.common import Vendor
from orchestra.schemas.config import ModelEntry, VendorConfig
from orchestra.schemas.events import BrainActor, EventType, KernelActor, UserActor
from orchestra.schemas.payloads import (
    BrainConfigured,
    BrainSessionStarted,
    BrainWakeMoved,
    BranchCreated,
    ChatMember,
    MissionActivated,
    MissionCreated,
    SeatClaimed,
    SessionIdentity,
    TaskSubmitted,
    typed_draft,
)

from support import TOKEN, USER, drive_kernel, mission_spec, task_spec

CLAUDE, GEMINI = ChatMember.CLAUDE, ChatMember.GEMINI
runner = CliRunner()
CRED = "test-api-cred"


@pytest.fixture
async def kernel(tmp_path: Path, clock: ManualClock) -> AsyncIterator[Kernel]:
    async with Kernel.open(tmp_path, clock=clock) as k:
        yield k


def configured(member: ChatMember = CLAUDE, model: str = "sonnet", effort: str = "low") -> Any:
    return typed_draft(BrainConfigured(member=member, model=model, effort=effort), actor=USER)


def started(member: ChatMember = CLAUDE, session: str = "s-1", model: str = "opus") -> Any:
    payload = BrainSessionStarted(member=member, session_id=session, model=model, effort="high")
    return typed_draft(payload, actor=KernelActor())


# ---------------------------------------------------------------------------- recorded state


async def test_the_state_follows_the_choice_and_the_session(kernel: Kernel) -> None:
    await kernel.emit(configured())
    await kernel.emit(started(session="s-1", model="sonnet"))
    record = kernel.state.chat.brains[CLAUDE]
    assert (record.model, record.effort) == ("sonnet", "low")
    assert (record.session_id, record.session_model, record.session_effort) == (
        "s-1",
        "sonnet",
        "high",
    )
    assert GEMINI not in kernel.state.chat.brains


async def test_a_new_choice_keeps_the_session_and_a_new_session_keeps_the_choice(
    kernel: Kernel,
) -> None:
    await kernel.emit(started(session="s-1"))
    await kernel.emit(configured(model="haiku", effort="medium"))
    await kernel.emit(started(session="s-2", model="haiku"))
    record = kernel.state.chat.brains[CLAUDE]
    assert (record.model, record.effort, record.session_id) == ("haiku", "medium", "s-2")


async def test_replaying_the_log_gives_the_same_brain_state(
    kernel: Kernel, tmp_path: Path, clock: ManualClock
) -> None:
    await kernel.emit(configured())
    await kernel.emit(started(model="sonnet"))
    await kernel.emit(configured(GEMINI, "hydrogen", "high"))
    rebuilt = replay(kernel.events())
    assert rebuilt.chat.brains == kernel.state.chat.brains


async def test_only_the_user_can_choose_and_only_the_kernel_starts_a_session(
    kernel: Kernel,
) -> None:
    brain = BrainActor(vendor=Vendor.CLAUDE, session="x")
    wrong = typed_draft(BrainConfigured(member=CLAUDE, model="opus", effort="high"), actor=brain)
    with pytest.raises(InvalidEventError) as chosen:
        await kernel.emit(wrong)
    assert chosen.value.hint
    wrong = typed_draft(
        BrainSessionStarted(member=CLAUDE, session_id="s", model="opus", effort="high"),
        actor=UserActor(entry="console"),
    )
    with pytest.raises(InvalidEventError) as opened:
        await kernel.emit(wrong)
    assert opened.value.hint
    assert kernel.state.chat.brains == {}


def test_only_a_brain_has_a_model_or_a_session() -> None:
    with pytest.raises(ValidationError):
        BrainConfigured(member=ChatMember.USER, model="opus", effort="high")
    with pytest.raises(ValidationError):
        BrainSessionStarted(member=ChatMember.USER, session_id="s", model="opus", effort="high")


# ---------------------------------------------------------------------------- the whitelist


def vendor_block(**overrides: Any) -> VendorConfig:
    data: dict[str, Any] = {
        "models": {
            "big": ModelEntry(id="m-big", tier=3),
            "mid": ModelEntry(id="m-mid", tier=2),
            "small": ModelEntry(id="m-small", tier=1),
        },
        "efforts": ("low", "high"),
    }
    data.update(overrides)
    return VendorConfig.model_validate(data)


def test_every_configured_model_is_allowed_without_restrictions() -> None:
    assert allowed_models(vendor_block()) == ("big", "mid", "small")


def test_allow_only_and_deny_narrow_the_list_but_the_ceiling_does_not() -> None:
    assert allowed_models(vendor_block(allow_only=("mid", "small"))) == ("mid", "small")
    assert allowed_models(vendor_block(deny=("*-big",))) == ("mid", "small")
    # T-076: a model the user picks by hand is not held back by the executors' tier ceiling.
    assert allowed_models(vendor_block(ceiling="mid")) == ("big", "mid", "small")
    astra = vendor_block(
        models={"x": ModelEntry(id="Astra-1", tier=1), "y": ModelEntry(id="ok", tier=1)}
    )
    assert allowed_models(astra) == ("x", "y")  # the kernel bans no model (12-11)


def test_the_default_configuration_lists_the_expected_choices(tmp_path: Path) -> None:
    config = load_configs(_defaults(tmp_path)).global_config
    assert allowed_models(config.vendors[Vendor.CLAUDE]) == ("opus", "sonnet", "haiku", "fable")
    assert allowed_models(config.vendors[Vendor.AGY]) == ("hydrogen",)
    chat = config.chat
    assert chat.enabled
    assert (chat.claude.model, chat.claude.effort) == ("opus", "high")
    assert (chat.gemini.model, chat.gemini.effort) == ("hydrogen", "medium")


def _defaults(tmp_path: Path) -> Path:
    config_dir = tmp_path / "cfg"
    ensure_default_configs(config_dir)
    return config_dir


@pytest.mark.parametrize(
    ("edit", "path"),
    [
        ({"claude": {"model": "gpt-9", "effort": "high"}}, "chat.claude.model"),
        ({"claude": {"model": "opus", "effort": "ultra"}}, "chat.claude.effort"),
        ({"gemini": {"model": "sonnet", "effort": "low"}}, "chat.gemini.model"),
    ],
)
def test_a_default_outside_the_whitelist_is_a_configuration_error(
    tmp_path: Path, edit: dict[str, Any], path: str
) -> None:
    config_dir = _defaults(tmp_path)
    file = config_dir / "config.yaml"
    data = yaml.safe_load(file.read_text(encoding="utf-8"))
    data["chat"].update(edit)
    file.write_text(json.dumps(data), encoding="utf-8")  # JSON is YAML
    with pytest.raises(ConfigError) as caught:
        load_configs(config_dir)
    assert any(issue.path == path and issue.suggestion for issue in caught.value.issues)


# ---------------------------------------------------------------------------- wake rule


M = "M-0001"


async def seated(kernel: Kernel, *, session: str = "s-1", entry: str = "chat") -> None:
    await kernel.emit(started(session=session))
    await kernel.emit(typed_draft(MissionCreated(spec=mission_spec()), actor=USER, mission=M))
    await kernel.emit(typed_draft(BranchCreated(title="m"), actor=USER, mission=M, branch="B-01"))
    await kernel.emit(typed_draft(MissionActivated(), actor=USER, mission=M))
    holder = SessionIdentity(entry=entry, harness=Vendor.CLAUDE, session_key=session)
    brain = BrainActor(vendor=Vendor.CLAUDE, session=session)
    await kernel.emit(
        typed_draft(SeatClaimed(holder=holder, token_sha256=TOKEN), actor=brain, mission=M)
    )


def plan(kernel: Kernel, cursors: dict[str, int], *, now_after: int = 10) -> Any:
    return plan_wake(
        kernel.state,
        list(kernel.events()),
        vendor=Vendor.CLAUDE,
        session_id="s-1",
        now=kernel.clock.now() + timedelta(seconds=now_after),
        settle=timedelta(seconds=5),
        max_hold=timedelta(seconds=30),
        cursors=cursors,
        floor=0,
    )


async def test_held_missions_are_those_held_as_a_chat_session(kernel: Kernel) -> None:
    await seated(kernel)
    assert held_missions(kernel.state, Vendor.CLAUDE, "s-1") == (M,)
    assert held_missions(kernel.state, Vendor.CLAUDE, "other") == ()
    assert held_missions(kernel.state, Vendor.AGY, "s-1") == ()


async def test_a_seat_held_natively_is_not_the_chats(kernel: Kernel) -> None:
    await seated(kernel, entry="claude-code")
    assert held_missions(kernel.state, Vendor.CLAUDE, "s-1") == ()


async def test_a_first_look_starts_at_the_seat_claim_and_wakes_for_what_follows(
    kernel: Kernel,
) -> None:
    await seated(kernel)
    claim_seq = kernel.state.seq
    batch, cursors = plan(kernel, {})
    assert batch is None and cursors == {M: claim_seq}

    await kernel.emit(typed_draft(TaskSubmitted(spec=task_spec("T-0001")), actor=USER, mission=M))
    await drive_kernel(kernel, "T-0001", TaskStatus.FAILED)
    batch, cursors = plan(kernel, cursors)
    assert batch is not None and batch.missions == (M,)
    assert [e.type for e in batch.events] == [EventType.TASK_FAILED]
    assert cursors == {M: kernel.state.seq}
    again, _ = plan(kernel, cursors)
    assert again is None  # told once


async def test_the_floor_hides_what_happened_before_the_host_started(kernel: Kernel) -> None:
    await seated(kernel)
    await kernel.emit(typed_draft(TaskSubmitted(spec=task_spec("T-0001")), actor=USER, mission=M))
    await drive_kernel(kernel, "T-0001", TaskStatus.FAILED)
    batch, cursors = plan_wake(
        kernel.state,
        list(kernel.events()),
        vendor=Vendor.CLAUDE,
        session_id="s-1",
        now=kernel.clock.now() + timedelta(seconds=10),
        settle=timedelta(seconds=5),
        max_hold=timedelta(seconds=30),
        cursors={},
        floor=kernel.state.seq,
    )
    assert batch is None and cursors == {M: kernel.state.seq}


async def test_a_wake_moves_the_cursor_past_every_event_it_read(kernel: Kernel) -> None:
    """The log can grow past the state the host looked at while it reads: whatever the batch
    was built from must not come again in the next one (review item 12)."""
    await seated(kernel)
    _, cursors = plan(kernel, {})
    await kernel.emit(typed_draft(TaskSubmitted(spec=task_spec("T-0001")), actor=USER, mission=M))
    await drive_kernel(kernel, "T-0001", TaskStatus.FAILED)
    older = kernel.state  # the state the host held ...
    await kernel.emit(typed_draft(TaskSubmitted(spec=task_spec("T-0002")), actor=USER, mission=M))
    await drive_kernel(kernel, "T-0002", TaskStatus.FAILED)
    events = list(kernel.events())  # ... and the log it then read
    batch, moved = plan_wake(
        older,
        events,
        vendor=Vendor.CLAUDE,
        session_id="s-1",
        now=kernel.clock.now() + timedelta(seconds=10),
        settle=timedelta(seconds=5),
        max_hold=timedelta(seconds=30),
        cursors=cursors,
    )
    assert batch is not None and [e.type for e in batch.events].count(EventType.TASK_FAILED) == 2
    assert moved == {M: kernel.state.seq}
    again, _ = plan(kernel, dict(moved))
    assert again is None


async def test_a_new_session_that_replaces_the_old_one_takes_its_seats(kernel: Kernel) -> None:
    await seated(kernel)
    await kernel.emit(started(session="s-2"))
    seat = kernel.state.missions[M].seat
    assert seat is not None
    assert seat.holder == SessionIdentity(entry="chat", harness=Vendor.CLAUDE, session_key="s-2")
    assert held_missions(kernel.state, Vendor.CLAUDE, "s-2") == (M,)
    # the new session claims again to fetch its own token: a reissue, not a conflict
    brain = BrainActor(vendor=Vendor.CLAUDE, session="s-2")
    await kernel.emit(
        typed_draft(SeatClaimed(holder=seat.holder, token_sha256="b" * 64), actor=brain, mission=M)
    )
    assert replay(kernel.events()).missions[M].seat == kernel.state.missions[M].seat


async def test_a_seat_held_another_way_stays_when_the_brain_changes_session(
    kernel: Kernel,
) -> None:
    await seated(kernel, entry="claude-code")
    await kernel.emit(started(session="s-2"))
    seat = kernel.state.missions[M].seat
    assert seat is not None and seat.holder.session_key == "s-1"


async def test_where_the_wakes_stand_is_kept_and_replayed(kernel: Kernel) -> None:
    await seated(kernel)
    moved = typed_draft(BrainWakeMoved(member=CLAUDE, cursors={M: 3}), actor=KernelActor())
    await kernel.emit(moved)
    assert kernel.state.chat.brains[CLAUDE].wake_cursors == {M: 3}
    assert replay(kernel.events()).chat.brains[CLAUDE].wake_cursors == {M: 3}
    with pytest.raises(InvalidEventError, match="only the kernel"):
        await kernel.emit(typed_draft(BrainWakeMoved(member=CLAUDE, cursors={}), actor=USER))
    with pytest.raises(InvalidEventError, match="cannot stop"):
        await kernel.emit(
            typed_draft(BrainWakeMoved(member=CLAUDE, cursors={M: 999}), actor=KernelActor())
        )
    with pytest.raises(InvalidEventError, match="cannot stop"):
        await kernel.emit(
            typed_draft(BrainWakeMoved(member=CLAUDE, cursors={"M-0009": 1}), actor=KernelActor())
        )
    with pytest.raises(ValidationError):
        BrainWakeMoved(member=ChatMember.USER, cursors={})


async def test_the_wake_text_marks_the_turn_as_a_system_event(kernel: Kernel) -> None:
    await seated(kernel)
    _, cursors = plan(kernel, {})
    await kernel.emit(typed_draft(TaskSubmitted(spec=task_spec("T-0001")), actor=USER, mission=M))
    await drive_kernel(kernel, "T-0001", TaskStatus.FAILED)
    batch, _ = plan(kernel, cursors)
    assert batch is not None
    text = wake_text(batch)
    assert text.startswith("[系统事件") and "T-0001" in text and M in text


# ---------------------------------------------------------------------------- identity


async def test_only_the_session_the_kernel_started_counts_as_a_hosted_brain(
    kernel: Kernel,
) -> None:
    assert not is_hosted_brain(kernel.state, Vendor.CLAUDE, "s-1")
    await kernel.emit(started(session="s-1"))
    assert is_hosted_brain(kernel.state, Vendor.CLAUDE, "s-1")
    assert not is_hosted_brain(kernel.state, Vendor.CLAUDE, "s-2")
    assert not is_hosted_brain(kernel.state, Vendor.CLAUDE, None)
    assert not is_hosted_brain(kernel.state, Vendor.AGY, "s-1")  # Gemini has no session yet
    assert not is_hosted_brain(kernel.state, Vendor.CODEX, "s-1")  # Codex is not in the chat
    assert chat_entry_for(kernel.state, Vendor.CLAUDE, "s-1", "chat") == "chat"
    assert chat_entry_for(kernel.state, Vendor.CLAUDE, "s-1", None) is None
    assert chat_entry_for(kernel.state, Vendor.CLAUDE, "s-2", "chat") is None


def test_a_session_identity_defaults_to_the_harness_entry() -> None:
    assert session_identity(Vendor.CLAUDE, "a").entry == "claude-code"
    assert session_identity(Vendor.AGY, "a").entry == "agy"
    assert session_identity(Vendor.CLAUDE, "a", "chat").entry == "chat"


# ---------------------------------------------------------------------------- drivers


def test_the_brains_mcp_server_starts_as_a_chat_session() -> None:
    server = kernel_mcp_for(Vendor.CLAUDE, "orchestra", Path("C:/cfg"))
    assert server.command == "orchestra"
    assert server.args[:6] == ("mcp", "--harness", "claude", "--entry", "chat", "--config-dir")
    assert server.args[6].endswith("cfg")


def _brain_lean() -> LeanMode:
    return claude_lean(
        kernel_mcp_for(Vendor.CLAUDE, "orchestra", Path("cfg")),
        project_root=Path("D:/proj"),
        worktree_root=Path("D:/state/wt"),
        state_dir=Path("D:/state"),
    )


def test_claudes_flags_load_the_users_setup_and_let_it_work_without_questions() -> None:
    lean = _brain_lean()
    extra = lean.extra_args
    assert extra[extra.index("--setting-sources") + 1] == "user,project,local"
    assert "--disable-slash-commands" not in extra
    assert lean.strict_mcp is False  # the user's own MCP servers load next to the kernel's
    assert extra[extra.index("--permission-mode") + 1] == "acceptEdits"
    allowed = extra[extra.index("--allowedTools") + 1 : extra.index("--disallowedTools")]
    denied = extra[extra.index("--disallowedTools") + 1 :]
    assert {"Bash", "PowerShell", "WebSearch", "WebFetch", "Read", "mcp__orchestra"} <= set(allowed)
    assert not set(allowed) & set(denied)
    text = json.loads(mcp_config_text(lean.kernel_mcp))
    assert text["mcpServers"]["orchestra"]["args"][3:5] == ["--entry", "chat"]


def test_a_question_goes_to_the_kernels_permission_tool() -> None:
    extra = _brain_lean().extra_args
    assert extra[extra.index("--permission-prompts") + 1] == "host"
    assert extra[extra.index("--permission-prompt-tool") + 1] == "mcp__orchestra__permission_prompt"


def test_claude_may_not_read_or_search_the_kernels_state_directory() -> None:
    """The event log under .orchestra/ holds sealed blind answers (review item 8)."""
    denied = _brain_lean().extra_args
    for tool in ("Read", "Grep", "Glob", "Edit"):
        assert f"{tool}(./.orchestra/**)" in denied
        assert f"{tool}(//d/proj/.orchestra/**)" in denied


def test_geminis_mcp_config_goes_with_the_session_not_into_the_users_config() -> None:
    config = mcp_servers_config(kernel_mcp_for(Vendor.AGY, "orchestra", Path("cfg")))
    assert len(config) == 1
    entry = config[0]
    assert isinstance(entry, dict) and entry["name"] == "orchestra"
    args = entry["args"]
    assert isinstance(args, list) and args[:5] == ["mcp", "--harness", "agy", "--entry", "chat"]


def test_the_real_brain_drivers_are_built_without_starting_anything(
    tmp_path: Path, clock: ManualClock
) -> None:
    drivers = build_brain_drivers(
        tmp_path / "state",
        tmp_path / "cfg",
        clock,
        project_root=tmp_path / "p",
        command="orchestra",
    )
    codex = ChatMember.CODEX
    assert set(drivers) == {CLAUDE, GEMINI, codex}
    assert drivers[CLAUDE].vendor is Vendor.CLAUDE and drivers[GEMINI].vendor is Vendor.AGY
    assert drivers[codex].vendor is Vendor.CODEX
    assert drivers[CLAUDE].caps.steer and not drivers[GEMINI].caps.steer
    assert drivers[codex].caps.steer
    assert not (tmp_path / "state").exists()  # nothing is created until a session opens


def test_the_scripted_brains_cover_every_vendor() -> None:
    drivers = fake_brain_drivers()
    assert drivers[ChatMember.CODEX].vendor is Vendor.CODEX
    assert drivers[CLAUDE].vendor is Vendor.CLAUDE and drivers[GEMINI].vendor is Vendor.AGY


def test_the_state_root_is_under_the_config_dir_off_windows_or_without_localappdata(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.delenv("LOCALAPPDATA", raising=False)
    assert state_root(tmp_path) == tmp_path
    monkeypatch.setenv("LOCALAPPDATA", str(tmp_path / "local"))
    root = state_root(tmp_path)
    assert root in (tmp_path, tmp_path / "local" / "Orchestra")


# ---------------------------------------------------------------------------- orchestra mcp


def test_the_proxy_tells_the_kernel_it_is_a_chat_brain() -> None:
    seen: list[dict[str, str]] = []

    def handler(request: httpx.Request) -> httpx.Response:
        seen.append(dict(request.headers))
        if request.url.path == "/api/v1/pending":
            body = PendingSummary(after=0, latest_seq=0, count=0, urgent=False, lines=())
            return httpx.Response(200, json=body.model_dump(mode="json"))
        return httpx.Response(200, json={"seq": 1, "missions": [], "tasks": []})

    def call(entry: str | None) -> None:
        http = httpx.Client(
            base_url="http://127.0.0.1:9000", transport=httpx.MockTransport(handler)
        )
        server = McpProxyServer(
            Vendor.CLAUDE,
            client=KernelClient(http, token=CRED),
            env={"CLAUDE_CODE_SESSION_ID": "sess-9"},
            brain_entry=entry,
        )
        message = {
            "jsonrpc": "2.0",
            "id": 1,
            "method": "tools/call",
            "params": {"name": "mission_status"},
        }
        out = io.BytesIO()
        server.serve_streams(io.BytesIO((json.dumps(message) + "\n").encode()), out)

    call("chat")
    assert seen and all(h.get(HEADER_BRAIN_ENTRY.lower()) == "chat" for h in seen)
    seen.clear()
    call(None)
    assert seen and all(HEADER_BRAIN_ENTRY.lower() not in h for h in seen)


def test_the_mcp_command_takes_a_chat_entry(monkeypatch: pytest.MonkeyPatch) -> None:
    called: list[tuple[Vendor, Path | None, str | None]] = []

    def fake_serve(
        harness: Vendor, *, config_dir: Path | None = None, brain_entry: str | None = None
    ) -> None:
        called.append((harness, config_dir, brain_entry))

    monkeypatch.setattr("orchestra.cli.main.serve_stdio", fake_serve)
    assert runner.invoke(app, ["mcp", "--harness", "claude", "--entry", "chat"]).exit_code == 0
    assert called == [(Vendor.CLAUDE, None, "chat")]
    assert runner.invoke(app, ["mcp", "--harness", "claude", "--entry", "native"]).exit_code == 0
    assert called[-1] == (Vendor.CLAUDE, None, None)
    bad = runner.invoke(app, ["mcp", "--harness", "claude", "--entry", "elsewhere"])
    assert bad.exit_code != 0
