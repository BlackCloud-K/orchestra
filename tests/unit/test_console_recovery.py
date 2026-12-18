"""T-142 (W2): cancellation, crash recovery, queued-move guard and effective_cwd."""

import asyncio
from dataclasses import dataclass
from pathlib import Path

import pytest

from console_support import AT, ConsoleRun
from orchestra.kernel.clock import ManualClock
from orchestra.kernel.console.commands import ConsoleCommandService, effective_cwd
from orchestra.kernel.console.store import FileConsoleStore
from orchestra.kernel.console.views import ConsoleViews
from orchestra.kernel.core import KernelError
from orchestra.kernel.reducers.console import busy_reason
from orchestra.kernel.reducers.errors import InvalidEventError, RejectCode
from orchestra.kernel.reducers.state import KernelState
from orchestra.schemas.common import Vendor
from orchestra.schemas.console import (
    ConversationBody,
    ConversationPatch,
    MemberBody,
    MemberStatus,
    MessageBody,
    ProjectBody,
    ReleaseReason,
    RoundMode,
    SteerResult,
    StoredConversation,
    TurnId,
)
from orchestra.schemas.events import Event, EventDraft


class GatedSink:
    """EventSink whose ``emit`` can pause after committing or raise a chosen error."""

    def __init__(self) -> None:
        self.console = ConsoleRun()
        self.after_commit_gate: asyncio.Event | None = None
        self.entered_emit = asyncio.Event()
        self.fail_with: Exception | None = None

    @property
    def state(self) -> KernelState:
        return self.console.state

    async def emit(self, draft: EventDraft) -> Event:
        self.entered_emit.set()
        if self.fail_with is not None:
            exc = self.fail_with
            self.fail_with = None
            raise exc
        self.console.run.do_draft(draft)
        event = self.console.run.events[-1]
        if self.after_commit_gate is not None:
            await self.after_commit_gate.wait()
        return event


class RecordingHost:
    def __init__(self) -> None:
        self.delivers: list[tuple[str, int]] = []
        self.steers: list[tuple[TurnId, str]] = []
        self.stops: list[TurnId] = []

    async def deliver(self, member: str, round_number: int) -> TurnId | None:
        self.delivers.append((member, round_number))
        return None

    async def steer(self, turn: TurnId, message: str) -> SteerResult:
        self.steers.append((turn, message))
        return SteerResult.INJECTED

    async def stop(self, turn: TurnId) -> None:
        self.stops.append(turn)

    async def release(self, member: str, reason: ReleaseReason) -> None:
        return None

    async def recover(self) -> None:
        return None

    async def close(self) -> None:
        return None


@dataclass
class Env:
    sink: GatedSink
    store: FileConsoleStore
    clock: ManualClock
    views: ConsoleViews
    host: RecordingHost
    commands: ConsoleCommandService
    chats_root: Path


def make(tmp_path: Path) -> Env:
    sink = GatedSink()
    store = FileConsoleStore(tmp_path / "console")
    clock = ManualClock(AT)
    views = ConsoleViews(sink, store, clock)
    host = RecordingHost()
    chats_root = tmp_path / "chats"
    commands = ConsoleCommandService(
        sink,
        store,
        clock,
        views=views,
        chats_root=chats_root,
        host=host,
        steer_wait_seconds=0.1,
    )
    return Env(sink, store, clock, views, host, commands, chats_root)


@pytest.mark.asyncio
async def test_cancelled_post_still_commits_and_delivers_without_duplicate_handoff(
    tmp_path: Path,
) -> None:
    env = make(tmp_path)
    conv = (await env.commands.create_conversation(ConversationBody(title="chat"))).id
    m1 = (await env.commands.add_member(conv, MemberBody(vendor=Vendor.CLAUDE))).id

    env.sink.entered_emit.clear()
    env.sink.after_commit_gate = asyncio.Event()
    post_task = asyncio.create_task(
        env.commands.post(
            conv,
            MessageBody(text="hello", recipients=(m1,), mode=RoundMode.SINGLE, client_key="k1"),
        )
    )
    await env.sink.entered_emit.wait()
    post_task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await post_task

    env.sink.after_commit_gate.set()
    await env.commands.settle()

    assert len(env.host.delivers) == 1
    assert env.host.delivers[0][0] == m1

    retry = await env.commands.post(
        conv,
        MessageBody(text="hello", recipients=(m1,), mode=RoundMode.SINGLE, client_key="k1"),
    )
    await env.commands.settle()
    assert retry.duplicate is True
    assert len(env.host.delivers) == 1


@pytest.mark.asyncio
async def test_cancelled_steer_post_still_commits_and_steers(tmp_path: Path) -> None:
    env = make(tmp_path)
    conv = (await env.commands.create_conversation(ConversationBody(title="chat"))).id
    m1 = (await env.commands.add_member(conv, MemberBody(vendor=Vendor.CLAUDE))).id
    await env.commands.post(
        conv,
        MessageBody(text="first", recipients=(m1,), mode=RoundMode.SINGLE, client_key="k1"),
    )
    await env.commands.settle()
    env.sink.console.bind(m1, session="s-1")
    turn = env.sink.console.dispatch(m1, 1)
    env.sink.console.start(turn)

    env.sink.entered_emit.clear()
    env.sink.after_commit_gate = asyncio.Event()
    steer_task = asyncio.create_task(
        env.commands.post(
            conv,
            MessageBody(text="follow-up", recipients=(m1,), mode=RoundMode.SINGLE, client_key="k2"),
        )
    )
    await env.sink.entered_emit.wait()
    steer_task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await steer_task

    env.sink.after_commit_gate.set()
    await env.commands.settle()

    assert len(env.host.steers) == 1
    assert env.host.steers[0][0] == turn

    retry = await env.commands.post(
        conv,
        MessageBody(text="follow-up", recipients=(m1,), mode=RoundMode.SINGLE, client_key="k2"),
    )
    await env.commands.settle()
    assert retry.duplicate is True
    assert len(env.host.steers) == 1


@pytest.mark.asyncio
async def test_aclose_does_not_cancel_inflight_commit(tmp_path: Path) -> None:
    env = make(tmp_path)
    conv = (await env.commands.create_conversation(ConversationBody(title="chat"))).id
    m1 = (await env.commands.add_member(conv, MemberBody(vendor=Vendor.CLAUDE))).id

    env.sink.entered_emit.clear()
    env.sink.after_commit_gate = asyncio.Event()
    post_task = asyncio.create_task(
        env.commands.post(
            conv,
            MessageBody(text="hello", recipients=(m1,), mode=RoundMode.SINGLE, client_key="k1"),
        )
    )
    await env.sink.entered_emit.wait()

    close_task = asyncio.create_task(env.commands.aclose())
    await asyncio.sleep(0)
    env.sink.after_commit_gate.set()
    await close_task

    result = await post_task
    assert result.duplicate is False
    assert len(env.host.delivers) == 1


@pytest.mark.asyncio
async def test_commit_only_undoes_when_event_definitely_not_committed(tmp_path: Path) -> None:
    env = make(tmp_path)
    conv = (await env.commands.create_conversation(ConversationBody(title="before"))).id
    before = env.store.read_conversation(conv)
    assert before is not None

    env.sink.fail_with = OSError("disk full")
    with pytest.raises(OSError):
        await env.commands.patch_conversation(conv, ConversationPatch(title="after"))
    restored = env.store.read_conversation(conv)
    assert restored is not None
    assert restored.title == "before"

    env.sink.fail_with = KernelError("seq mismatch after commit")
    with pytest.raises(KernelError):
        await env.commands.patch_conversation(conv, ConversationPatch(title="committed"))
    kept = env.store.read_conversation(conv)
    assert kept is not None
    assert kept.title == "committed"


@pytest.mark.asyncio
async def test_effective_cwd_and_crash_during_move(tmp_path: Path) -> None:
    env = make(tmp_path)
    dir_a = tmp_path / "proj-a"
    dir_b = tmp_path / "proj-b"
    dir_c = tmp_path / "proj-c"
    dir_a.mkdir()
    dir_b.mkdir()
    dir_c.mkdir()

    proj_a = (await env.commands.save_project(ProjectBody(path=str(dir_a), title="A"))).id
    proj_b = (await env.commands.save_project(ProjectBody(path=str(dir_b), title="B"))).id
    proj_c = (await env.commands.save_project(ProjectBody(path=str(dir_c), title="C"))).id

    free_conv = (await env.commands.create_conversation(ConversationBody(title="free"))).id
    assert effective_cwd(env.sink.state, env.store, env.chats_root, free_conv) == (
        env.chats_root / free_conv
    )

    conv = (
        await env.commands.create_conversation(ConversationBody(title="in-a", project=proj_a))
    ).id
    assert effective_cwd(env.sink.state, env.store, env.chats_root, conv) == dir_a.resolve()

    # Simulate process termination right after atomic body write, before conversation_saved event.
    env.store.write_conversation(conv, StoredConversation(title="in-a", cwd=str(dir_b.resolve())))

    assert effective_cwd(env.sink.state, env.store, env.chats_root, conv) == dir_a.resolve()
    view = env.views.conversation(conv)
    assert view.project is not None
    assert view.project.id == proj_a

    # Subsequent move uses effective_cwd (A), not the orphaned cwd (B) on disk.
    moved = await env.commands.patch_conversation(conv, ConversationPatch(project=proj_b))
    assert moved.project == proj_b
    assert effective_cwd(env.sink.state, env.store, env.chats_root, conv) == dir_b.resolve()

    moved_c = await env.commands.patch_conversation(conv, ConversationPatch(project=proj_c))
    assert moved_c.project == proj_c

    with pytest.raises(InvalidEventError) as info:
        effective_cwd(env.sink.state, env.store, env.chats_root, "C-9999")
    assert info.value.code is RejectCode.UNKNOWN_OBJECT


@pytest.mark.asyncio
async def test_queued_conversation_cannot_move(tmp_path: Path) -> None:
    env = make(tmp_path)
    dir_a = tmp_path / "proj-a"
    dir_b = tmp_path / "proj-b"
    dir_a.mkdir()
    dir_b.mkdir()
    proj_a = (await env.commands.save_project(ProjectBody(path=str(dir_a), title="A"))).id
    proj_b = (await env.commands.save_project(ProjectBody(path=str(dir_b), title="B"))).id

    conv = (await env.commands.create_conversation(ConversationBody(title="q", project=proj_a))).id
    m1 = (await env.commands.add_member(conv, MemberBody(vendor=Vendor.CLAUDE))).id

    await env.commands.post(
        conv,
        MessageBody(text="queued", recipients=(m1,), mode=RoundMode.SINGLE, client_key="k1"),
    )
    await env.commands.settle()

    assert env.views.member(m1).status is MemberStatus.QUEUED
    assert busy_reason(env.sink.state, conv) is not None
    assert env.views.summary(conv).busy is True

    with pytest.raises(InvalidEventError) as info:
        await env.commands.patch_conversation(conv, ConversationPatch(project=proj_b))
    assert info.value.code is RejectCode.CONFLICT
