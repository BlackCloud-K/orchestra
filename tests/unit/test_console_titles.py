"""T-168: conversations are named by a bare one-shot session, and deleting is safe.

FakeDriver only: no real CLI starts. The namer runs the real ``DriverTitleRunner`` on scripted
drivers, so the session spec it opens (bare, empty temporary directory, closed) is checked."""

import asyncio
from collections.abc import Callable
from dataclasses import dataclass, field
from datetime import timedelta
from pathlib import Path

import httpx
from fastapi import FastAPI

from console_support import AT, ConsoleRun, RefusingBroker
from orchestra.drivers.base import Driver, SessionSpec
from orchestra.drivers.fake import Crash, FakeDriver, Hang, Reply, ScriptStep
from orchestra.kernel.brains import LOCAL_TITLE_CHARS, TITLE_INSTRUCTIONS, TITLE_TASK, local_title
from orchestra.kernel.clock import ManualClock
from orchestra.kernel.config import load_configs
from orchestra.kernel.console.api import ConsoleService, ConsoleStreams, register_console_routes
from orchestra.kernel.console.commands import DEFAULT_CONVERSATION_TITLE, ConsoleCommandService
from orchestra.kernel.console.ports import ConsoleParts, MemberLaunch, MemberSession
from orchestra.kernel.console.sessions import ConsoleSessionHost
from orchestra.kernel.console.store import FileConsoleStore
from orchestra.kernel.console.titles import (
    TITLE_PREFERRED,
    DriverTitleRunner,
    TitleError,
    TitleRunner,
    TitleService,
    choose_title_model,
    title_choices,
)
from orchestra.kernel.console.views import ConsoleViews
from orchestra.kernel.core import Kernel
from orchestra.kernel.effects.personal import personal_effects, title_vendor_usable
from orchestra.kernel.model_directory import ModelDirectory, ModelListError
from orchestra.kernel.reducers.errors import InvalidEventError, RejectCode
from orchestra.kernel.reducers.state import KernelState, VendorState
from orchestra.schemas.common import Vendor
from orchestra.schemas.config import GlobalConfig
from orchestra.schemas.console import (
    ConversationBody,
    ConversationPatch,
    MemberBody,
    MessageBody,
    RoundMode,
    TurnPhase,
)
from orchestra.schemas.events import Event, EventDraft
from orchestra.schemas.payloads import EventType

from support import dump_yaml, poll_until, write_default_configs

OPENING = "帮我测试审批功能是否能正常拒绝"
HEADERS = {"X-Orchestra-Entry": "console"}


class RunSink:
    def __init__(self) -> None:
        self.console = ConsoleRun()

    @property
    def state(self) -> KernelState:
        return self.console.state

    async def emit(self, draft: EventDraft) -> Event:
        self.console.run.do_draft(draft)
        return self.console.run.events[-1]


def global_config(tmp_path: Path, **update: object) -> GlobalConfig:
    cfg = tmp_path / "cfg"
    write_default_configs(cfg)
    config = load_configs(cfg).global_config
    return config.model_copy(update=update) if update else config


@dataclass
class Rig:
    sink: RunSink
    store: FileConsoleStore
    clock: ManualClock
    host: ConsoleSessionHost
    cmds: ConsoleCommandService
    titles: TitleService
    namer: dict[Vendor, FakeDriver]
    member: FakeDriver
    seen: list[tuple[SessionSpec, list[str]]] = field(
        default_factory=list[tuple[SessionSpec, list[str]]]
    )

    def title_of(self, conversation: str) -> str | None:
        body = self.store.read_conversation(conversation)
        return body.title if body is not None else None

    def opened(self) -> int:
        return sum(1 for d in self.namer.values() for c in d.calls if c.method == "open")

    async def first_message(self, conversation: str, member: str, key: str = "k1") -> None:
        await self.cmds.post(
            conversation,
            MessageBody(client_key=key, text=OPENING, recipients=(member,), mode=RoundMode.SINGLE),
        )

    async def finish(self) -> None:
        await self.cmds.settle()
        await self.host.settle()
        await self.cmds.aclose()
        await self.host.close()


def build_rig(
    tmp_path: Path,
    *,
    script: list[ScriptStep] | None = None,
    scripts: dict[Vendor, list[ScriptStep]] | None = None,
    runner: Callable[[TitleRunner], TitleRunner] | None = None,
    usable: Callable[[Vendor], bool] | None = None,
    member_script: list[ScriptStep] | None = None,
    timeout: float = 5.0,
) -> Rig:
    sink = RunSink()
    store = FileConsoleStore(tmp_path / "state")
    clock = ManualClock(AT)
    seen: list[tuple[SessionSpec, list[str]]] = []

    def listing(spec: SessionSpec) -> Reply:
        # Looked at while the session is open: the directory must exist and be empty.
        seen.append((spec, [p.name for p in spec.worktree.iterdir()]))
        return Reply("审批功能测试")

    namer = {
        v: FakeDriver(list((scripts or {}).get(v, script or ())), vendor=v, default=listing)
        for v in (Vendor.CLAUDE, Vendor.AGY)
    }
    member = FakeDriver(member_script or [Reply("ok")] * 6, vendor=Vendor.CLAUDE)
    base = DriverTitleRunner(dict[Vendor, Driver](namer))
    directory = ModelDirectory(global_config(tmp_path))
    holder: dict[str, ConsoleCommandService] = {}

    async def rename(conversation: str, title: str, expect: str | None) -> None:
        await holder["cmds"].patch_conversation(
            conversation, ConversationPatch(title=title), expect_title=expect
        )

    titles = TitleService(
        sink,
        store,
        directory,
        runner=runner(base) if runner is not None else base,
        rename=rename,
        usable=usable or (lambda v: v is Vendor.CLAUDE),
        timeout=timeout,
    )

    def factory(launch: MemberLaunch) -> MemberSession:
        member.attach_approval(launch.member, launch.approval)
        spec = SessionSpec(task=launch.member, worktree=launch.cwd, model=launch.model or "")
        return MemberSession(driver=member, spec=spec)

    lock = asyncio.Lock()
    host = ConsoleSessionHost(
        sink,
        store,
        clock,
        driver_factory=factory,
        chats_root=tmp_path / "chats",
        write_lock=lock,
    )
    cmds = ConsoleCommandService(
        sink,
        store,
        clock,
        views=ConsoleViews(sink, store, clock),
        chats_root=tmp_path / "chats",
        host=host,
        write_lock=lock,
        on_first_message=titles.auto,
    )
    holder["cmds"] = cmds
    return Rig(sink, store, clock, host, cmds, titles, namer, member, seen)


def app_for(rig: Rig, *, with_titles: bool = True) -> FastAPI:
    app = FastAPI()
    parts = ConsoleParts(
        commands=rig.cmds,
        queries=ConsoleViews(rig.sink, rig.store, rig.clock),
        bodies=rig.store,
        host=rig.host,
        broker=RefusingBroker(),
        resolve_parent=lambda source: None,
        titles=rig.titles if with_titles else None,
    )
    register_console_routes(
        app,
        "/api/v1",
        ConsoleService(parts=parts, streams=ConsoleStreams(), state=lambda: rig.sink.state),
    )
    return app


def client_for(app: FastAPI) -> httpx.AsyncClient:
    transport = httpx.ASGITransport(app=app, raise_app_exceptions=False)
    return httpx.AsyncClient(transport=transport, base_url="http://t/api/v1", headers=HEADERS)


async def new_member(
    rig: Rig,
    title: str | None = None,
    vendors: tuple[Vendor, ...] = (Vendor.CLAUDE, Vendor.AGY),
) -> tuple[str, str]:
    """A conversation with one member per vendor; returns the conversation and its first
    member."""
    conv = await rig.cmds.create_conversation(ConversationBody(title=title))
    members = [await rig.cmds.add_member(conv.id, MemberBody(vendor=v)) for v in vendors]
    return conv.id, members[0].id


# ---------------------------------------------------------------------------- the choice


def test_the_cheapest_calm_model_of_the_first_usable_vendor(tmp_path: Path) -> None:
    directory = ModelDirectory(global_config(tmp_path))
    pick = choose_title_model(directory, lambda v: True)
    assert pick is not None
    assert (pick.vendor, pick.key, pick.model, pick.effort) == (
        Vendor.CLAUDE,
        "haiku",
        "claude-haiku-5-5",
        "low",
    )
    other = choose_title_model(directory, lambda v: v is Vendor.AGY)
    assert other is not None and other.vendor is Vendor.AGY and other.effort == "low"
    assert choose_title_model(directory, lambda v: False) is None


def test_hydrogen_names_first_and_the_cheapest_claude_is_the_fallback(tmp_path: Path) -> None:
    directory = ModelDirectory(global_config(tmp_path))
    assert TITLE_PREFERRED == (Vendor.AGY, "hydrogen")
    both = title_choices(directory, lambda v: True)
    assert [(c.vendor, c.key, c.effort) for c in both] == [
        (Vendor.AGY, "hydrogen", "low"),
        (Vendor.CLAUDE, "haiku", "low"),
    ]
    assert both[0].model == "gemini-4-hydrogen"
    only_claude = title_choices(directory, lambda v: v is Vendor.CLAUDE)
    assert [c.key for c in only_claude] == ["haiku"]
    # agy alone: hydrogen once, not twice.
    only_agy = title_choices(directory, lambda v: v is Vendor.AGY)
    assert [c.key for c in only_agy] == ["hydrogen"]
    assert title_choices(directory, lambda v: False) == []


async def test_a_directory_without_hydrogen_goes_to_claude(tmp_path: Path) -> None:
    async def runner(vendor: Vendor) -> str:
        if vendor is Vendor.AGY:
            return "gemini-9-neon-low\tNeon (low)\ngemini-9-neon-high\tNeon (high)\n"
        raise ModelListError("not read in this test")

    directory = ModelDirectory(global_config(tmp_path), runner)
    await directory.refresh()
    assert "hydrogen" not in {m.key for m in directory.listing(Vendor.AGY).models}
    picks = title_choices(directory, lambda v: True)
    assert [(c.vendor, c.key) for c in picks] == [(Vendor.CLAUDE, "haiku")]


def test_a_cautious_model_is_never_chosen(tmp_path: Path) -> None:
    directory = ModelDirectory(global_config(tmp_path, cautious_models=("haiku",)))
    pick = choose_title_model(directory, lambda v: True)
    assert pick is not None and pick.key == "sonnet"


def test_a_paused_vendor_is_not_usable(tmp_path: Path) -> None:
    state = RunSink().state.model_copy(
        update={
            "vendors": {
                Vendor.CLAUDE: VendorState(paused_until=AT + timedelta(hours=1)),
                Vendor.AGY: VendorState(),
            }
        }
    )
    usable = title_vendor_usable(lambda: state, ManualClock(AT), {Vendor.CLAUDE, Vendor.AGY})
    assert not usable(Vendor.CLAUDE)
    assert usable(Vendor.AGY)
    assert not usable(Vendor.CODEX)


# ---------------------------------------------------------------------------- automatic title


async def test_the_first_message_names_the_conversation_once(tmp_path: Path) -> None:
    rig = build_rig(tmp_path)
    conv, member = await new_member(rig)
    await rig.first_message(conv, member)
    await rig.cmds.settle()
    assert rig.title_of(conv) == "审批功能测试"
    assert rig.opened() == 1
    # The second message does not name it again, even if the title is the default again.
    await rig.cmds.patch_conversation(conv, ConversationPatch(title=DEFAULT_CONVERSATION_TITLE))
    await rig.first_message(conv, member, "k2")
    await rig.finish()
    assert rig.title_of(conv) == DEFAULT_CONVERSATION_TITLE
    assert rig.opened() == 1


async def test_a_title_the_user_gave_is_kept(tmp_path: Path) -> None:
    rig = build_rig(tmp_path)
    conv, member = await new_member(rig, "My own title")
    await rig.first_message(conv, member)
    await rig.finish()
    assert rig.title_of(conv) == "My own title"
    assert rig.opened() == 0


async def test_a_rename_during_naming_is_not_overwritten(tmp_path: Path) -> None:
    gate = asyncio.Event()

    def slow(inner: TitleRunner) -> TitleRunner:
        async def run(vendor: Vendor, model: str, effort: str | None, prompt: str) -> str:
            answer = await inner(vendor, model, effort, prompt)
            await gate.wait()
            return answer

        return run

    rig = build_rig(tmp_path, runner=slow)
    conv, member = await new_member(rig)
    await rig.first_message(conv, member)
    await poll_until(lambda: rig.opened() == 1)
    await rig.cmds.patch_conversation(conv, ConversationPatch(title="Mine"))
    gate.set()
    await rig.finish()
    assert rig.title_of(conv) == "Mine"


async def test_a_failed_naming_falls_back_to_a_local_title(tmp_path: Path) -> None:
    rig = build_rig(tmp_path, script=[Crash(), Crash()])
    conv, member = await new_member(rig)
    await rig.first_message(conv, member)
    await rig.finish()
    assert rig.opened() == 1
    assert rig.title_of(conv) == OPENING


async def test_hydrogen_names_and_claude_is_not_asked(tmp_path: Path) -> None:
    rig = build_rig(tmp_path, usable=lambda v: True)
    conv, member = await new_member(rig)
    await rig.first_message(conv, member)
    await rig.finish()
    assert rig.title_of(conv) == "审批功能测试"
    assert [c.method for c in rig.namer[Vendor.AGY].calls if c.method == "open"] == ["open"]
    assert not rig.namer[Vendor.CLAUDE].calls
    ((spec, _),) = rig.seen
    assert spec.model == "gemini-4-hydrogen" and spec.effort == "low" and spec.bare is True


async def test_a_failed_hydrogen_falls_back_to_claude_once(tmp_path: Path) -> None:
    rig = build_rig(tmp_path, scripts={Vendor.AGY: [Crash()]}, usable=lambda v: True)
    conv, member = await new_member(rig)
    await rig.first_message(conv, member)
    await rig.finish()
    assert rig.title_of(conv) == "审批功能测试"
    assert sum(1 for c in rig.namer[Vendor.AGY].calls if c.method == "open") == 1
    assert sum(1 for c in rig.namer[Vendor.CLAUDE].calls if c.method == "open") == 1
    assert not rig.sink.state.asks


async def test_both_failing_give_a_local_title_after_two_tries(tmp_path: Path) -> None:
    rig = build_rig(tmp_path, script=[Crash(), Crash()], usable=lambda v: True)
    conv, member = await new_member(rig)
    await rig.first_message(conv, member)
    await rig.finish()
    assert rig.opened() == 2
    assert rig.title_of(conv) == OPENING


async def test_an_answer_that_is_no_title_gives_a_local_title(tmp_path: Path) -> None:
    rig = build_rig(tmp_path, script=[Reply("I am an assistant, how can I help?")])
    conv, member = await new_member(rig)
    await rig.first_message(conv, member)
    await rig.finish()
    assert rig.title_of(conv) == OPENING


async def test_naming_never_blocks_the_message(tmp_path: Path) -> None:
    rig = build_rig(tmp_path, script=[Hang()])
    conv, member = await new_member(rig)
    result = await asyncio.wait_for(rig.first_message(conv, member), 5)
    assert result is None
    assert rig.title_of(conv) == DEFAULT_CONVERSATION_TITLE
    await rig.finish()


# ---------------------------------------------------------------------------- the session


async def test_the_namer_is_a_bare_session_in_an_empty_directory(tmp_path: Path) -> None:
    rig = build_rig(tmp_path)
    conv, member = await new_member(rig)
    before = len(rig.sink.console.run.events)
    await rig.first_message(conv, member)
    await rig.finish()
    ((spec, listing),) = rig.seen
    assert spec.bare is True
    assert spec.instructions == TITLE_INSTRUCTIONS
    assert spec.task == TITLE_TASK
    assert spec.model == "claude-haiku-5-5" and spec.effort == "low"
    assert listing == []  # empty while it ran
    assert not spec.worktree.exists()  # and removed afterwards
    calls = [c.method for c in rig.namer[Vendor.CLAUDE].calls]
    assert calls[0] == "open" and calls[-1] == "close"
    # Not an ask, not a delegation: nothing of it in the event log.
    new = rig.sink.console.run.events[before:]
    assert not [e for e in new if e.type.value.startswith("ask.")]
    assert not rig.sink.state.asks
    # The prompt holds the first message only, cut to 200 characters.
    prompt = next(c.input.text for c in rig.namer[Vendor.CLAUDE].calls if c.input is not None)
    assert OPENING in prompt


async def test_the_prompt_is_cut_to_200_characters(tmp_path: Path) -> None:
    rig = build_rig(tmp_path)
    conv, member = await new_member(rig)
    await rig.cmds.post(
        conv,
        MessageBody(client_key="k", text="长" * 500, recipients=(member,), mode=RoundMode.SINGLE),
    )
    await rig.finish()
    prompt = next(c.input.text for c in rig.namer[Vendor.CLAUDE].calls if c.input is not None)
    assert "长" * 200 in prompt and "长" * 201 not in prompt


async def test_the_session_is_closed_after_a_failure(tmp_path: Path) -> None:
    rig = build_rig(tmp_path, script=[Crash()])
    conv, member = await new_member(rig)
    await rig.first_message(conv, member)
    await rig.finish()
    assert [c.method for c in rig.namer[Vendor.CLAUDE].calls][-1] == "close"


# ---------------------------------------------------------------------------- the route


async def test_suggest_title_route_names_and_writes_the_title(tmp_path: Path) -> None:
    rig = build_rig(tmp_path)
    conv, member = await new_member(rig, "Old")
    await rig.first_message(conv, member)
    await rig.cmds.settle()
    async with client_for(app_for(rig)) as client:
        resp = await client.post(f"/console/conversations/{conv}:suggest-title")
    assert resp.status_code == 200, resp.text
    assert resp.json() == {"title": "审批功能测试", "model": "haiku"}
    assert rig.title_of(conv) == "审批功能测试"
    await rig.finish()


async def test_suggest_title_route_status_codes(tmp_path: Path) -> None:
    rig = build_rig(tmp_path)
    conv, member = await new_member(rig, "Old")
    path = f"/console/conversations/{conv}:suggest-title"
    async with client_for(app_for(rig)) as client:
        missing = await client.post("/console/conversations/C-0099:suggest-title")
        assert missing.status_code == 404 and missing.json()["hint"]
        empty = await client.post(path)
        assert empty.status_code == 409 and empty.json()["code"] == "conflict"
        await rig.first_message(conv, member)
        await rig.cmds.settle()
        await rig.cmds.patch_conversation(conv, ConversationPatch(hidden=True))
        assert (await client.post(path)).status_code == 404
        await rig.cmds.patch_conversation(conv, ConversationPatch(hidden=False))
        bare = await client.post(path, headers={"X-Orchestra-Entry": "cli"})
        assert bare.status_code == 403
    await rig.finish()


async def test_suggest_title_route_failures(tmp_path: Path) -> None:
    rig = build_rig(tmp_path, script=[Crash()])
    conv, member = await new_member(rig, "Old")
    await rig.first_message(conv, member)
    await rig.cmds.settle()
    path = f"/console/conversations/{conv}:suggest-title"
    async with client_for(app_for(rig)) as client:
        failed = await client.post(path)
        assert failed.status_code == 502 and failed.json()["code"] == "title_failed"
        assert rig.title_of(conv) == "Old"
    nobody = build_rig(tmp_path / "n", usable=lambda v: False)
    conv2, member2 = await new_member(nobody, "Old")
    await nobody.first_message(conv2, member2)
    await nobody.cmds.settle()
    async with client_for(app_for(nobody)) as client:
        resp = await client.post(f"/console/conversations/{conv2}:suggest-title")
        assert resp.status_code == 200 and resp.json()["model"] == "local"
    async with client_for(app_for(nobody, with_titles=False)) as client:
        assert (
            await client.post(f"/console/conversations/{conv2}:suggest-title")
        ).status_code == 503
    await rig.finish()
    await nobody.finish()


async def test_a_second_naming_of_the_same_conversation_is_refused(tmp_path: Path) -> None:
    gate = asyncio.Event()

    def slow(inner: TitleRunner) -> TitleRunner:
        async def run(vendor: Vendor, model: str, effort: str | None, prompt: str) -> str:
            answer = await inner(vendor, model, effort, prompt)
            await gate.wait()
            return answer

        return run

    rig = build_rig(tmp_path, runner=slow)
    conv, member = await new_member(rig, "Old")
    await rig.first_message(conv, member)
    await rig.cmds.settle()
    first = asyncio.create_task(rig.titles.suggest(conv))
    await poll_until(lambda: rig.opened() == 1)
    try:
        await rig.titles.suggest(conv)
    except TitleError as exc:
        assert exc.status == 409
    else:
        raise AssertionError("a second naming ran")
    gate.set()
    assert (await first).title == "审批功能测试"
    await rig.finish()


async def test_a_naming_that_takes_too_long_fails(tmp_path: Path) -> None:
    rig = build_rig(tmp_path, script=[Hang()], timeout=0.05)
    conv, member = await new_member(rig, "Old")
    await rig.first_message(conv, member)
    await rig.cmds.settle()
    try:
        await rig.titles.suggest(conv)
    except TitleError as exc:
        assert exc.status == 502 and exc.code == "title_failed"
    else:
        raise AssertionError("no timeout")
    assert [c.method for c in rig.namer[Vendor.CLAUDE].calls][-1] == "close"
    await rig.finish()


# ---------------------------------------------------------------------------- deleting


async def test_a_conversation_whose_member_is_working_cannot_be_deleted(tmp_path: Path) -> None:
    rig = build_rig(tmp_path, member_script=[Hang()])
    conv, member = await new_member(rig, "Work")
    await rig.first_message(conv, member)
    await poll_until(lambda: rig.sink.state.console.members[member].active_turn is not None)
    async with client_for(app_for(rig)) as client:
        resp = await client.patch(f"/console/conversations/{conv}", json={"hidden": True})
    assert resp.status_code == 409, resp.text
    body = resp.json()
    assert body["code"] == "conflict" and "answering" in body["reason"] and body["hint"]
    assert rig.sink.state.console.conversations[conv].hidden is False
    # Renaming a busy conversation stays possible.
    async with client_for(app_for(rig)) as client:
        ok = await client.patch(f"/console/conversations/{conv}", json={"title": "Renamed"})
    assert ok.status_code == 200
    await rig.cmds.aclose()


async def test_deleting_closes_the_members_processes(tmp_path: Path) -> None:
    rig = build_rig(tmp_path)
    conv, member = await new_member(rig, "Done")
    await rig.first_message(conv, member)
    await rig.cmds.settle()
    await rig.host.settle()
    assert rig.sink.state.console.members[member].live
    async with client_for(app_for(rig)) as client:
        resp = await client.patch(f"/console/conversations/{conv}", json={"hidden": True})
    assert resp.status_code == 200 and resp.json()["hidden"] is True
    await rig.cmds.settle()
    assert rig.sink.state.console.members[member].live is False
    assert "close" in [c.method for c in rig.member.calls]
    released = [
        e for e in rig.sink.console.run.events if e.type is EventType.CONSOLE_SESSION_RELEASED
    ]
    assert len(released) == 1
    # Showing it again changes nothing about the processes and is not refused.
    await rig.cmds.patch_conversation(conv, ConversationPatch(hidden=False))
    assert rig.sink.state.console.conversations[conv].hidden is False
    await rig.finish()


async def test_hiding_an_idle_conversation_without_a_process_is_plain(tmp_path: Path) -> None:
    rig = build_rig(tmp_path)
    conv, _ = await new_member(rig)
    summary = await rig.cmds.patch_conversation(conv, ConversationPatch(hidden=True))
    assert summary.hidden
    await rig.finish()


async def test_busy_delete_is_a_conflict_in_the_commands(tmp_path: Path) -> None:
    rig = build_rig(tmp_path, member_script=[Hang()])
    conv, member = await new_member(rig)
    await rig.first_message(conv, member)
    await poll_until(lambda: rig.sink.state.console.members[member].active_turn is not None)
    try:
        await rig.cmds.patch_conversation(conv, ConversationPatch(hidden=True))
    except InvalidEventError as exc:
        assert exc.code is RejectCode.CONFLICT
    else:
        raise AssertionError("a busy conversation was hidden")
    await rig.cmds.aclose()


# ------------------------------------------------- what runs here decides (T-184, T-190)


def vendors_called(rig: Rig) -> set[Vendor]:
    return {v for v, d in rig.namer.items() if any(c.method == "open" for c in d.calls)}


async def test_the_members_do_not_choose_the_namer(tmp_path: Path) -> None:
    rig = build_rig(tmp_path, usable=lambda v: True)
    conv, member = await new_member(rig, vendors=(Vendor.CLAUDE,))
    await rig.first_message(conv, member)
    await rig.finish()
    assert rig.title_of(conv) == "审批功能测试"
    assert vendors_called(rig) == {Vendor.AGY}


async def test_a_codex_only_conversation_is_named_by_a_model(tmp_path: Path) -> None:
    rig = build_rig(tmp_path, usable=lambda v: True)
    conv, member = await new_member(rig, vendors=(Vendor.CODEX,))
    await rig.first_message(conv, member)
    await rig.finish()
    assert rig.title_of(conv) == "审批功能测试"


async def test_nothing_usable_gives_a_local_title_without_a_model(tmp_path: Path) -> None:
    rig = build_rig(tmp_path, usable=lambda v: False)
    conv, member = await new_member(rig)
    await rig.first_message(conv, member)
    await rig.finish()
    assert rig.title_of(conv) == OPENING
    assert rig.opened() == 0


async def test_suggest_title_without_a_usable_model_is_local(tmp_path: Path) -> None:
    rig = build_rig(tmp_path, usable=lambda v: False)
    conv, member = await new_member(rig, "Old", vendors=(Vendor.CODEX,))
    await rig.first_message(conv, member)
    await rig.cmds.settle()
    async with client_for(app_for(rig)) as client:
        resp = await client.post(f"/console/conversations/{conv}:suggest-title")
    assert resp.status_code == 200
    assert resp.json() == {"title": OPENING, "model": "local"}
    assert rig.opened() == 0
    await rig.finish()


def test_a_local_title_is_short_and_clean() -> None:
    assert local_title("# **帮我** 看看\n第二行") == "帮我 看看"
    assert local_title("\n\n- [文档](x) `code` 整理一下") == "文档 code 整理一下"
    assert local_title("see https://example.com/a?b=1 now") == "see now"
    long = local_title("a" * 100)
    assert len(long) <= LOCAL_TITLE_CHARS + 1 and long.endswith("\u2026")
    assert local_title("  \n ***  \n") == ""
    assert "\n" not in local_title("one\ntwo")


# ---------------------------------------------------------------------------- the assembly


async def test_the_personal_service_names_conversations_with_fake_drivers(tmp_path: Path) -> None:
    cfg = tmp_path / "cfg"
    raw, _ = write_default_configs(cfg)
    raw["console"] = {"enabled": True}
    dump_yaml(cfg / "config.yaml", raw)
    configs = load_configs(cfg)
    clock = ManualClock(AT)
    async with (
        Kernel.open(tmp_path / "state", clock=clock) as kernel,
        personal_effects(
            kernel,
            cfg,
            configs,
            clock=clock,
            fake_drivers=True,
            chats_root=tmp_path / "chats",
        ) as services,
    ):
        console = services.console
        assert console is not None
        conv = await console.parts.commands.create_conversation(ConversationBody())
        member = await console.parts.commands.add_member(conv.id, MemberBody(vendor=Vendor.CLAUDE))
        await console.parts.commands.post(
            conv.id,
            MessageBody(
                client_key="k", text=OPENING, recipients=(member.id,), mode=RoundMode.SINGLE
            ),
        )
        await poll_until(lambda: console.parts.queries.conversations()[0].title == "Fake title")
        # Let the member's own turn end before the service stops.
        await poll_until(
            lambda: any(t.phase is TurnPhase.ENDED for t in kernel.state.console.turns.values())
        )
