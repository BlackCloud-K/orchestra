"""T-158: console members run with a manual or automatic approval mode.

Pure grants (one grant, three native settings), the reducer events, the commands and routes,
the session host restarting a process for the next turn, and what each vendor's member launch
receives. No real CLI is started and no user file is read."""

import asyncio
import json
from collections.abc import Mapping
from pathlib import Path
from typing import Any, cast

import pytest
from pydantic import JsonValue, ValidationError

from agy_support import FakeAgy
from claude_support import FakeClaude
from console_support import AT, CONSOLE, KERNEL, ConsoleRun
from orchestra.drivers.agy import AgyDriver
from orchestra.drivers.agy.member import create_member as create_agy_member
from orchestra.drivers.base import SessionSpec
from orchestra.drivers.claude import ClaudeDriver
from orchestra.drivers.claude.member import ClaudeMemberConfig
from orchestra.drivers.claude.member import create_member as create_claude_member
from orchestra.drivers.codex import CodexDriver
from orchestra.drivers.codex.member import create_member as create_codex_member
from orchestra.drivers.fake import FakeDriver, Hang, Reply
from orchestra.drivers.preauth import (
    MEMBER_MCP_TOOLS,
    DelegateGrant,
    agy_settings,
    claude_settings,
    codex_thread_grant,
    codex_user_limits,
    delegate_grant,
    member_grant,
)
from orchestra.kernel.clock import ManualClock
from orchestra.kernel.console.commands import ConsoleCommandService
from orchestra.kernel.console.ports import MemberLaunch, MemberSession
from orchestra.kernel.console.sessions import ConsoleSessionHost
from orchestra.kernel.console.store import FileConsoleStore
from orchestra.kernel.console.views import ConsoleViews
from orchestra.kernel.effects.personal import protected_around, real_member_factories
from orchestra.kernel.reducers import replay
from orchestra.kernel.reducers.console import effective_approval
from orchestra.kernel.reducers.errors import InvalidEventError, RejectCode
from orchestra.kernel.reducers.state import KernelState
from orchestra.schemas.common import Vendor
from orchestra.schemas.config import DelegatePermissionsConfig
from orchestra.schemas.console import (
    ApprovalMode,
    ConversationBody,
    MemberBody,
    MessageBody,
    RoundMode,
)
from orchestra.schemas.events import Event, EventDraft
from orchestra.schemas.payloads import ConsoleApprovalModeSet

from support import poll_until

HOME = Path("C:/Users/me")
STATE = Path("C:/Users/me/AppData/Local/Orchestra/personal")
CONFIG = Path("C:/Users/me/AppData/Roaming/Orchestra")
UPLOADS = STATE / "console" / "uploads"
CWD = Path("C:/work/proj")


def grant_for(
    mode: ApprovalMode, *, level: Any = "extended", cwd: Path = CWD, **extra: Any
) -> DelegateGrant:
    config = DelegatePermissionsConfig.model_validate({"level": level, **extra})
    return member_grant(
        mode, config, home=HOME, cwd=cwd, uploads_dir=UPLOADS, orchestra_dirs=(CONFIG, STATE)
    )


def orchestra_tools(config: dict[str, JsonValue]) -> dict[str, JsonValue]:
    servers = cast("dict[str, Any]", config["mcp_servers"])
    return cast("dict[str, JsonValue]", servers["orchestra"]["tools"])


def perms(settings: Mapping[str, JsonValue] | None) -> dict[str, Any]:
    assert settings is not None
    return cast("dict[str, Any]", settings["permissions"])


UPLOAD_RULE = "//c/Users/me/AppData/Local/Orchestra/personal/console/uploads/**"
ORCHESTRA_TOOLS = [f"mcp__orchestra__{t}" for t in ("ask_models", "ask", "ask_get", "ask_cancel")]


# ---------------------------------------------------------------------------- the grants


def test_manual_adds_only_the_read_only_upload_folder() -> None:
    manual = grant_for("manual")
    assert manual.level == "off" and not manual.works and manual.active
    assert manual.read_dirs == (UPLOADS,)
    permissions = perms(claude_settings(manual, CWD))
    assert permissions["allow"] == [f"Read({UPLOAD_RULE})"]
    assert permissions["deny"] == [f"Edit({UPLOAD_RULE})", f"Write({UPLOAD_RULE})"]
    assert permissions["additionalDirectories"] == [str(UPLOADS)]
    assert codex_thread_grant(manual, codex_user_limits({}), ("orchestra",)) is None
    agy = perms(agy_settings(manual, CWD, {}))
    assert agy["allow"] == [f"read_file({UPLOADS.as_posix()})"]
    assert agy["deny"] == [f"write_file({UPLOADS.as_posix()})"]


def test_auto_is_the_extended_delegate_grant_plus_the_four_personal_tools() -> None:
    auto = grant_for("auto")
    assert auto.extended and set(MEMBER_MCP_TOOLS) <= set(auto.mcp_tools)
    permissions = perms(claude_settings(auto, CWD))
    allow, deny = permissions["allow"], permissions["deny"]
    assert set(ORCHESTRA_TOOLS) <= set(allow)
    assert "Bash" in allow and "PowerShell" in allow  # the extended class 2
    assert f"Read({UPLOAD_RULE})" in allow
    assert f"Write({UPLOAD_RULE})" in deny
    assert "Bash(git push:*)" in deny and "Bash(rm -rf:*)" in deny  # class 3 stays denied
    assert "Edit(//c/Users/me/.claude/**)" in deny and "Edit(//c/Users/me/.ssh/**)" in deny
    assert not any("git push" in rule for rule in allow)


@pytest.mark.parametrize(("level", "shell"), [("basic", False), ("extended", True), ("off", False)])
def test_auto_never_goes_above_the_configured_level(level: str, shell: bool) -> None:
    permissions = perms(claude_settings(grant_for("auto", level=level), CWD))
    assert ("Bash" in permissions["allow"]) is shell
    assert set(ORCHESTRA_TOOLS) <= set(permissions["allow"])
    assert (f"Write({UPLOAD_RULE})" in permissions["deny"]) is True
    has_cwd_write = "Write(//c/work/proj/**)" in permissions["allow"]
    assert has_cwd_write is (level != "off")


def test_a_chat_folder_under_orchestras_own_state_stays_writable() -> None:
    chats = Path("C:/Users/me/AppData/Local/Orchestra/personal/chats/C-0001")
    inside = grant_for("auto", cwd=chats)
    assert STATE not in inside.protected_dirs and CONFIG in inside.protected_dirs
    assert grant_for("auto").protected_dirs[-1] == STATE
    # the upload folder is still not writable
    assert f"Write({UPLOAD_RULE})" in perms(claude_settings(inside, chats))["deny"]


def test_agy_auto_allows_the_personal_tools_and_keeps_the_users_deny_and_ask() -> None:
    user: dict[str, JsonValue] = {
        "permissions": {"deny": ["mcp(orchestra/ask_cancel)"], "ask": ["mcp(orchestra/ask)"]}
    }
    permissions = perms(agy_settings(grant_for("auto"), CWD, user))
    assert "mcp(orchestra/ask_get)" in permissions["allow"]
    assert "mcp(orchestra/ask_models)" in permissions["allow"]
    assert "mcp(orchestra/ask)" not in permissions["allow"]  # the user's ask rule wins
    assert "mcp(orchestra/ask_cancel)" not in permissions["allow"]  # the user's deny wins
    assert "mcp(orchestra/*)" not in permissions["deny"]
    assert "command(git push)" in permissions["deny"]
    assert permissions["ask"] == ["mcp(orchestra/ask)"]


def test_a_delegate_grant_is_unchanged_by_the_member_fields() -> None:
    config = DelegatePermissionsConfig()
    plain = delegate_grant(config, home=HOME, orchestra_dirs=(STATE,))
    assert plain.read_dirs == () and not plain.orchestra_tools
    assert "mcp(orchestra/*)" in perms(agy_settings(plain, CWD, {}))["deny"]


def test_codex_auto_approves_the_injected_orchestra_entry_unless_the_user_locked_it() -> None:
    auto = grant_for("auto")
    found = codex_thread_grant(auto, codex_user_limits({}), ("orchestra",))
    assert found is not None
    assert set(orchestra_tools(found.config)) == {"ask_models", "ask", "ask_get", "ask_cancel"}
    assert found.approvals_reviewer == "user"
    locked = codex_user_limits(
        {"mcp_servers": {"orchestra": {"tools": {"ask": {"approval_mode": "prompt"}}}}}
    )
    kept = codex_thread_grant(auto, locked, ("orchestra",))
    assert kept is not None
    assert "ask" not in orchestra_tools(kept.config)


# ---------------------------------------------------------------------------- the reducer


def test_an_old_log_reads_as_auto_and_following_the_global_default() -> None:
    run = ConsoleRun()
    c = run.conversation()
    assert run.state.console.conversations[c].approval is None
    assert run.state.console.approval_default == "auto"
    assert effective_approval(run.state, c) == "auto"


def test_the_choices_are_recorded_and_replayed() -> None:
    run = ConsoleRun()
    c1, c2 = run.conversation(), run.conversation()
    run.do(ConsoleApprovalModeSet(mode="manual"), CONSOLE)
    assert effective_approval(run.state, c1) == "manual" == effective_approval(run.state, c2)
    run.do(ConsoleApprovalModeSet(conversation=c1, mode="auto"), CONSOLE)
    assert effective_approval(run.state, c1) == "auto"
    assert effective_approval(run.state, c2) == "manual"
    run.do(ConsoleApprovalModeSet(conversation=c1, mode=None), CONSOLE)
    assert effective_approval(run.state, c1) == "manual"
    assert replay(list(run.run.events)) == run.state


def test_a_bad_value_or_a_missing_global_value_or_a_foreign_writer_is_refused() -> None:
    run = ConsoleRun()
    c = run.conversation()
    with pytest.raises(ValidationError):
        ConsoleApprovalModeSet.model_validate({"conversation": c, "mode": "yolo"})
    refused = run.reject(ConsoleApprovalModeSet(mode=None), CONSOLE)
    assert refused.code is RejectCode.INVALID_PAYLOAD
    assert "global" in str(refused)
    assert run.reject(ConsoleApprovalModeSet(conversation=c, mode="manual"), KERNEL).code in {
        RejectCode.NOT_AUTHORIZED,
        RejectCode.INVALID_PAYLOAD,
    }
    unknown = run.reject(ConsoleApprovalModeSet(conversation="C-0099", mode="manual"), CONSOLE)
    assert isinstance(unknown, InvalidEventError)
    assert unknown.code is RejectCode.UNKNOWN_OBJECT


# ---------------------------------------------------------------------------- host and commands


class RunSink:
    def __init__(self) -> None:
        self.console = ConsoleRun()

    @property
    def state(self) -> KernelState:
        return self.console.state

    async def emit(self, draft: EventDraft) -> Event:
        self.console.run.do_draft(draft)
        return self.console.run.events[-1]


def post(key: str, member: str) -> MessageBody:
    return MessageBody(client_key=key, text="hi", recipients=(member,), mode=RoundMode.SINGLE)


async def test_a_change_waits_for_the_next_turn_and_resumes_the_session(tmp_path: Path) -> None:
    sink = RunSink()
    store = FileConsoleStore(tmp_path / "state")
    clock = ManualClock(AT)
    driver = FakeDriver([Hang(), Reply("second")], vendor=Vendor.CODEX)
    launches: list[MemberLaunch] = []

    def factory(launch: MemberLaunch) -> MemberSession:
        launches.append(launch)
        driver.attach_approval(launch.member, launch.approval)
        spec = SessionSpec(task=launch.member, worktree=launch.cwd, model="", effort=None)
        return MemberSession(driver=driver, spec=spec)

    lock = asyncio.Lock()
    host = ConsoleSessionHost(
        sink, store, clock, driver_factory=factory, chats_root=tmp_path / "chats", write_lock=lock
    )
    cmds = ConsoleCommandService(
        sink,
        store,
        clock,
        views=ConsoleViews(sink, store, clock),
        chats_root=tmp_path / "chats",
        host=host,
        write_lock=lock,
    )
    conv = await cmds.create_conversation(ConversationBody(title="t"))
    member = await cmds.add_member(conv.id, MemberBody(vendor=Vendor.CODEX))
    await cmds.post(conv.id, post("k1", member.id))
    await poll_until(lambda: sink.state.console.members[member.id].active_turn is not None)
    assert [launch.mode for launch in launches] == ["auto"]
    first = sink.state.console.members[member.id]
    generation, session = first.generation, first.session

    # Mid-turn: the setting is recorded, nothing running is touched.
    await cmds.set_approval_mode(conv.id, "manual")
    assert sink.state.console.members[member.id].live
    assert sink.state.console.members[member.id].active_turn == first.active_turn
    assert len(launches) == 1
    assert cmds_views_summary(sink, conv.id) == ("manual", "manual")

    await driver.complete(Reply("first"))
    await poll_until(lambda: sink.state.console.members[member.id].active_turn is None)

    # Next turn: the process is released and the same native session is resumed with the new mode.
    await cmds.post(conv.id, post("k2", member.id))
    await cmds.settle()
    await host.settle()
    assert [launch.mode for launch in launches] == ["auto", "manual"]
    after = sink.state.console.members[member.id]
    assert (after.generation, after.session) == (generation, session)
    assert any(c.method == "resume" and c.session == session for c in driver.calls)
    await cmds.aclose()
    await host.close()


def cmds_views_summary(sink: RunSink, conversation: str) -> tuple[str | None, str]:
    record = sink.state.console.conversations[conversation]
    return record.approval, effective_approval(sink.state, conversation)


async def test_the_global_default_reaches_a_following_conversation_and_the_view(
    tmp_path: Path,
) -> None:
    sink = RunSink()
    store = FileConsoleStore(tmp_path / "state")
    clock = ManualClock(AT)
    lock = asyncio.Lock()
    views = ConsoleViews(sink, store, clock)
    cmds = ConsoleCommandService(
        sink, store, clock, views=views, chats_root=tmp_path / "chats", host=None, write_lock=lock
    )
    own = await cmds.create_conversation(ConversationBody(title="own"))
    follow = await cmds.create_conversation(ConversationBody(title="follow"))
    assert views.settings().approval_default == "auto"
    await cmds.set_approval_mode(None, "manual")
    await cmds.set_approval_mode(own.id, "auto")
    assert views.settings().approval_default == "manual"
    summaries = {s.id: s for s in views.conversations()}
    assert (summaries[own.id].approval, summaries[own.id].approval_effective) == ("auto", "auto")
    assert (summaries[follow.id].approval, summaries[follow.id].approval_effective) == (
        None,
        "manual",
    )
    await cmds.aclose()


# ---------------------------------------------------------------------------- vendor launches


def launch_for(vendor: Vendor, mode: ApprovalMode, cwd: Path) -> MemberLaunch:
    async def refuse(prompt: Any) -> str:
        return prompt.refusal

    return MemberLaunch(
        vendor=vendor,
        member="C-0001.m1",
        cwd=cwd,
        model=None,
        effort=None,
        approval=refuse,
        mode=mode,
        grant=grant_for(mode, cwd=cwd),
    )


def values(argv: list[str], flag: str) -> list[str]:
    return [argv[i + 1] for i, word in enumerate(argv) if word == flag]


@pytest.mark.parametrize("mode", ["manual", "auto"])
async def test_claude_member_gets_session_settings_and_the_read_only_folder(
    tmp_path: Path, mode: ApprovalMode
) -> None:
    fake = FakeClaude(tmp_path)
    cfg = ClaudeMemberConfig(
        command=fake.command(), runtime_dir=tmp_path / "rt", environ={}, clock=ManualClock()
    )
    made = create_claude_member(launch_for(Vendor.CLAUDE, mode, tmp_path), cfg)
    assert isinstance(made.driver, ClaudeDriver)
    try:
        await made.driver.open(made.spec)
        argv = fake.argvs()[0]
    finally:
        await made.driver.aclose()
    for forbidden in ("--permission-mode", "--dangerously-skip-permissions"):
        assert forbidden not in argv
    assert values(argv, "--add-dir") == [str(UPLOADS)]
    settings = json.loads(Path(values(argv, "--settings")[0]).read_text(encoding="utf-8"))
    allow = settings["permissions"]["allow"]
    assert f"Read({UPLOAD_RULE})" in allow
    assert ("mcp__orchestra__ask_get" in allow) is (mode == "auto")
    assert ("Bash" in allow) is (mode == "auto")
    assert "auto" not in json.dumps(settings.get("defaultMode", ""))
    assert "defaultMode" not in settings["permissions"]


async def test_claude_member_without_a_grant_keeps_the_old_flags(tmp_path: Path) -> None:
    fake = FakeClaude(tmp_path)
    cfg = ClaudeMemberConfig(
        command=fake.command(), runtime_dir=tmp_path / "rt", environ={}, clock=ManualClock()
    )
    plain = MemberLaunch(
        vendor=Vendor.CLAUDE,
        member="C-0001.m1",
        cwd=tmp_path,
        model=None,
        effort=None,
        approval=launch_for(Vendor.CLAUDE, "auto", tmp_path).approval,
    )
    made = create_claude_member(plain, cfg)
    assert isinstance(made.driver, ClaudeDriver)
    try:
        await made.driver.open(made.spec)
        argv = fake.argvs()[0]
    finally:
        await made.driver.aclose()
    assert "--settings" not in argv and "--add-dir" not in argv


def test_codex_member_carries_a_grant_only_when_it_changes_the_thread(tmp_path: Path) -> None:
    manual = create_codex_member(launch_for(Vendor.CODEX, "manual", tmp_path))
    auto = create_codex_member(launch_for(Vendor.CODEX, "auto", tmp_path))
    assert isinstance(manual.driver, CodexDriver) and isinstance(auto.driver, CodexDriver)
    assert manual.driver._grant is None  # pyright: ignore[reportPrivateUsage]
    carried = auto.driver._grant  # pyright: ignore[reportPrivateUsage]
    assert carried is not None and carried.extended and carried.read_dirs == (UPLOADS,)


@pytest.mark.parametrize("mode", ["manual", "auto"])
async def test_agy_member_gets_its_own_settings_and_the_read_only_folder(
    tmp_path: Path, mode: ApprovalMode
) -> None:
    fake = FakeAgy(tmp_path)
    home = tmp_path / "home" / ".gemini"
    user_file = home / "antigravity-cli" / "settings.json"
    user_file.parent.mkdir(parents=True)
    user_file.write_text(
        json.dumps(
            {
                "mcpServers": {"theirs": {"command": "x"}},
                "permissions": {"deny": ["command(curl evil)"]},
            }
        ),
        encoding="utf-8",
    )
    made = create_agy_member(
        launch_for(Vendor.AGY, mode, tmp_path),
        gemini_root=tmp_path / "members",
        command=fake.command(),
        gemini_home=home,
        user_settings_file=user_file,
        base_env={},
    )
    assert isinstance(made.driver, AgyDriver)
    try:
        await made.driver.open(made.spec)
        (argv,) = fake.acp_argvs(expect=1)
    finally:
        await made.driver.aclose()
    assert values(argv, "--add-dir") == [str(UPLOADS)]
    assert values(argv, "--gemini_dir") == [str(tmp_path / "members" / "C-0001.m1")]
    assert values(argv, "--app-data-dir") == ["../_app/C-0001.m1"]
    settings = json.loads(
        (tmp_path / "members" / "_app" / "C-0001.m1" / "settings.json").read_text(encoding="utf-8")
    )
    assert "mcpServers" not in settings  # the user's own servers do not reach a member
    permissions = settings["permissions"]
    assert permissions["deny"][0] == "command(curl evil)"
    assert f"read_file({UPLOADS.as_posix()})" in permissions["allow"]
    assert f"write_file({UPLOADS.as_posix()})" in permissions["deny"]
    assert ("mcp(orchestra/ask_get)" in permissions["allow"]) is (mode == "auto")
    assert "mcp(orchestra/*)" not in permissions["deny"]
    assert ("command(git push)" in permissions["deny"]) is (mode == "auto")


async def test_agy_driver_accepts_a_grant_for_members_only(tmp_path: Path) -> None:
    with pytest.raises(ValueError, match="delegate or member"):
        AgyDriver(gemini_root=tmp_path, grant=grant_for("auto"))


def test_the_factories_build_the_grant_from_the_launch_mode(tmp_path: Path) -> None:
    factories = real_member_factories(
        ManualClock(AT),
        {Vendor.CODEX: None, Vendor.CLAUDE: None, Vendor.AGY: None},
        job=None,
        runtime_dir=tmp_path / "members" / "claude",
        config_dir=tmp_path / "cfg",
        state_dir=tmp_path / "cfg" / "personal",
        orchestra_command="C:/inst/Scripts/orchestra.exe",
        home=tmp_path / "home",
    )
    auto = factories[Vendor.CODEX](launch_for(Vendor.CODEX, "auto", tmp_path))
    manual = factories[Vendor.CODEX](launch_for(Vendor.CODEX, "manual", tmp_path))
    assert isinstance(auto.driver, CodexDriver) and isinstance(manual.driver, CodexDriver)
    granted = auto.driver._grant  # pyright: ignore[reportPrivateUsage]
    assert granted is not None
    console = tmp_path / "cfg" / "personal" / "console"
    assert granted.read_dirs == (console / "uploads", console / "history")
    assert tmp_path / "cfg" in granted.protected_dirs
    assert manual.driver._grant is None  # pyright: ignore[reportPrivateUsage]


def test_a_member_in_a_chat_folder_cannot_write_orchestras_own_files(tmp_path: Path) -> None:
    """The chat folder lies inside Orchestra's own folder: only it is opened, not its parent."""
    root = tmp_path / "Orchestra"
    state = root / "personal"
    (root / "chats" / "C-1").mkdir(parents=True)
    (root / "chats" / "C-2").mkdir()
    state.mkdir()
    (root / "config.yaml").write_text("x", encoding="utf-8")
    cwd = root / "chats" / "C-1"
    protected = protected_around((root, state), cwd)
    assert root not in protected
    assert root / "config.yaml" in protected
    assert root / "token" in protected  # protected before it exists
    assert state in protected
    assert root / "chats" / "C-2" in protected
    assert not any(cwd.is_relative_to(p) for p in protected)
    elsewhere = tmp_path / "project"
    assert protected_around((root, state), elsewhere) == (root, state)
