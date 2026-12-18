"""T-130 (W2): the Console V2 commands over the real reducer, the file store and a scripted
session host. Nothing here starts a driver."""

import asyncio
import hashlib
import random
from collections.abc import MutableSequence
from dataclasses import dataclass
from pathlib import Path
from typing import Any

import pytest

from console_support import AT, KERNEL, ConsoleRun
from orchestra.kernel.clock import ManualClock
from orchestra.kernel.console.commands import CONSOLE_USER, ConsoleCommandService
from orchestra.kernel.console.store import FileConsoleStore, StoredMember
from orchestra.kernel.console.views import ConsoleViews
from orchestra.kernel.reducers.errors import InvalidEventError, RejectCode
from orchestra.kernel.reducers.state import KernelState
from orchestra.schemas.common import Vendor
from orchestra.schemas.console import (
    ConversationBody,
    ConversationPatch,
    MemberBody,
    MemberPatch,
    MessageBody,
    ProjectBody,
    Quote,
    ReleaseReason,
    RoundMode,
    SteerResult,
    StoredConversation,
    StoredMessage,
    TurnId,
)
from orchestra.schemas.events import Event, EventDraft, EventType
from orchestra.schemas.payloads import ConsoleInterjected, ConsoleProjectSaved, typed_draft

SECRET = "只在私有存储里的正文 secret-text"  # noqa: S105 - a message text, not a password


class RunSink:
    """An :class:`orchestra.kernel.ports.EventSink` over :class:`ConsoleRun` (check, commit,
    reduce). ``fail`` makes the next emits fail as a crash between body and event would."""

    def __init__(self) -> None:
        self.console = ConsoleRun()
        self.fail = 0

    @property
    def state(self) -> KernelState:
        return self.console.state

    @property
    def events(self) -> list[Event]:
        return self.console.run.events

    async def emit(self, draft: EventDraft) -> Event:
        await asyncio.sleep(0)  # a real kernel awaits its lock and the disk here
        if self.fail:
            self.fail -= 1
            raise OSError("the disk is full")
        self.console.run.do_draft(draft)
        return self.console.run.events[-1]


class ScriptedHost:
    """A :class:`SessionHost` stand-in that records calls; ``steer`` writes the interjection
    result the way W3 does. ``gate`` holds ``steer`` and ``deliver`` until it is set."""

    def __init__(self, sink: RunSink, result: SteerResult = SteerResult.INJECTED) -> None:
        self.sink = sink
        self.result = result
        self.gate: asyncio.Event | None = None
        self.broken = False
        self.calls: list[tuple[str, str]] = []

    async def _wait(self) -> None:
        if self.gate is not None:
            await self.gate.wait()

    async def deliver(self, member: str, round_number: int) -> TurnId | None:
        self.calls.append(("deliver", f"{member}@{round_number}"))
        if self.broken:
            raise RuntimeError(f"no slot for {member}@{round_number}")
        await self._wait()
        return None

    async def steer(self, turn: TurnId, message: str) -> SteerResult:
        self.calls.append(("steer", f"{turn}<-{message}"))
        await self._wait()
        seq = self.sink.state.console.messages[message].seq
        upto = seq if self.result is SteerResult.INJECTED else None
        await self.sink.emit(
            typed_draft(
                ConsoleInterjected(turn=turn, message=message, result=self.result, upto_seq=upto),
                actor=KERNEL,
            )
        )
        return self.result

    async def stop(self, turn: TurnId) -> None:
        self.calls.append(("stop", turn))

    async def release(self, member: str, reason: ReleaseReason) -> None:
        self.calls.append(("release", member))

    async def recover(self) -> None:
        self.calls.append(("recover", ""))

    async def close(self) -> None:
        self.calls.append(("close", ""))


@dataclass
class Env:
    sink: RunSink
    store: FileConsoleStore
    views: ConsoleViews
    commands: ConsoleCommandService
    host: ScriptedHost
    chats: Path


def make(
    tmp_path: Path,
    *,
    rng: random.Random | None = None,
    steer: SteerResult = SteerResult.INJECTED,
    steer_wait: float = 5.0,
    with_host: bool = True,
) -> Env:
    sink = RunSink()
    store = FileConsoleStore(tmp_path / "state" / "console")
    clock = ManualClock(AT)
    views = ConsoleViews(sink, store, clock)
    host = ScriptedHost(sink, steer)
    commands = ConsoleCommandService(
        sink,
        store,
        clock,
        views=views,
        chats_root=tmp_path / "chats",
        host=host if with_host else None,
        rng=rng,
        steer_wait_seconds=steer_wait,
    )
    return Env(sink, store, views, commands, host, tmp_path / "chats")


async def conversation_with(env: Env, *vendors: Vendor) -> tuple[str, list[str]]:
    summary = await env.commands.create_conversation(ConversationBody(title="讨论"))
    members = [
        (await env.commands.add_member(summary.id, MemberBody(vendor=v))).id for v in vendors
    ]
    return summary.id, members


def body(text: str, *recipients: str, mode: RoundMode | None = None, key: str = "") -> MessageBody:
    if mode is None:
        mode = RoundMode.SINGLE if len(recipients) == 1 else RoundMode.ORDERED
    return MessageBody(
        client_key=key or "key-" + hashlib.sha256(text.encode()).hexdigest()[:12],
        text=text,
        recipients=recipients,
        mode=mode,
    )


def running(env: Env, member: str, round_number: int) -> TurnId:
    """Bind, dispatch and confirm a turn of ``member`` as the session host would."""
    run = env.sink.console
    run.bind(member, session=f"s-{member}")
    turn = run.dispatch(member, round_number)
    run.start(turn)
    return turn


def event_text(env: Env) -> str:
    return "\n".join(e.model_dump_json() for e in env.sink.events)


# ---------------------------------------------------------------------------- projects


async def test_a_directory_is_registered_once_and_can_be_renamed(tmp_path: Path) -> None:
    env = make(tmp_path)
    work = tmp_path / "工程"
    work.mkdir()
    first = await env.commands.save_project(ProjectBody(path=str(work)))
    assert first.id == "P-0001"
    assert first.title == "工程"
    assert Path(first.path) == work.resolve()
    again = await env.commands.save_project(ProjectBody(path=str(work) + "/"))
    assert again == first
    renamed = await env.commands.save_project(ProjectBody(path=str(work), title="主仓库"))
    assert renamed.title == "主仓库"
    assert env.views.projects() == (renamed,)
    types = [e.type for e in env.sink.events]
    assert types == [EventType.CONSOLE_PROJECT_SAVED, EventType.CONSOLE_PROJECT_SAVED]
    assert str(work.resolve()) not in event_text(env)
    assert "主仓库" not in event_text(env)


@pytest.mark.parametrize("path", ["relative/dir", "Z:/no/such/dir/at/all"])
async def test_a_project_must_be_an_existing_absolute_directory(tmp_path: Path, path: str) -> None:
    env = make(tmp_path)
    with pytest.raises(InvalidEventError) as info:
        await env.commands.save_project(ProjectBody(path=path))
    assert info.value.code is RejectCode.INVALID_PAYLOAD
    assert env.sink.events == []


async def test_a_failed_rename_puts_the_old_title_back(tmp_path: Path) -> None:
    env = make(tmp_path)
    work = tmp_path / "w"
    work.mkdir()
    await env.commands.save_project(ProjectBody(path=str(work), title="旧"))
    env.sink.fail = 1
    with pytest.raises(OSError, match="disk is full"):
        await env.commands.save_project(ProjectBody(path=str(work), title="新"))
    assert env.views.project("P-0001").title == "旧"


# ---------------------------------------------------------------------------- conversations


async def test_a_conversation_without_project_works_in_its_own_chat_folder(tmp_path: Path) -> None:
    env = make(tmp_path)
    summary = await env.commands.create_conversation(ConversationBody())
    assert summary.id == "C-0001"
    assert summary.title == "新对话"
    stored = env.store.read_conversation("C-0001")
    assert stored is not None
    assert Path(stored.cwd) == env.chats / "C-0001"
    assert (env.chats / "C-0001").is_dir()


async def test_a_conversation_in_a_project_works_in_its_directory(tmp_path: Path) -> None:
    env = make(tmp_path)
    work = tmp_path / "w"
    work.mkdir()
    project = await env.commands.save_project(ProjectBody(path=str(work)))
    summary = await env.commands.create_conversation(
        ConversationBody(title="  ", project=project.id)
    )
    stored = env.store.read_conversation(summary.id)
    assert stored == StoredConversation(title="新对话", cwd=project.path)
    with pytest.raises(InvalidEventError) as info:
        await env.commands.create_conversation(ConversationBody(project="P-0009"))
    assert info.value.code is RejectCode.UNKNOWN_OBJECT


async def test_rename_and_hide_write_one_event_each(tmp_path: Path) -> None:
    env = make(tmp_path)
    c, _ = await conversation_with(env)
    renamed = await env.commands.patch_conversation(c, ConversationPatch(title="新名字"))
    assert renamed.title == "新名字"
    same = await env.commands.patch_conversation(c, ConversationPatch(title="新名字"))
    assert same == renamed
    hidden = await env.commands.patch_conversation(c, ConversationPatch(hidden=True))
    assert hidden.hidden
    assert env.views.conversations() == ()
    assert [s.id for s in env.views.conversations(include_hidden=True)] == [c]
    saved = [e for e in env.sink.events if e.type is EventType.CONSOLE_CONVERSATION_SAVED]
    assert len(saved) == 3
    assert "新名字" not in event_text(env)
    with pytest.raises(InvalidEventError) as info:
        await env.commands.patch_conversation("C-0009", ConversationPatch(title="x"))
    assert info.value.code is RejectCode.UNKNOWN_OBJECT


async def test_a_busy_conversation_does_not_move(tmp_path: Path) -> None:
    env = make(tmp_path)
    work = tmp_path / "w"
    work.mkdir()
    project = await env.commands.save_project(ProjectBody(path=str(work)))
    c, (m1,) = await conversation_with(env, Vendor.CLAUDE)
    await env.commands.post(c, body("hi", m1))
    running(env, m1, 1)
    before = env.store.read_conversation(c)
    with pytest.raises(InvalidEventError) as info:
        await env.commands.patch_conversation(c, ConversationPatch(project=project.id))
    assert info.value.code is RejectCode.CONFLICT
    assert "answering" in info.value.reason
    assert env.store.read_conversation(c) == before
    await env.commands.settle()


async def test_moving_to_another_directory_after_a_session_is_refused(tmp_path: Path) -> None:
    env = make(tmp_path)
    work = tmp_path / "w"
    work.mkdir()
    project = await env.commands.save_project(ProjectBody(path=str(work)))
    c, (m1,) = await conversation_with(env, Vendor.CODEX)
    await env.commands.post(c, body("hi", m1))
    turn = running(env, m1, 1)
    env.sink.console.end(turn)
    with pytest.raises(InvalidEventError) as info:
        await env.commands.patch_conversation(c, ConversationPatch(project=project.id))
    assert info.value.code is RejectCode.CONFLICT
    assert "new conversation" in info.value.hint
    stored = env.store.read_conversation(c)
    assert stored is not None
    assert Path(stored.cwd) == env.chats / c
    await env.commands.settle()


async def test_a_move_without_sessions_takes_the_new_directory(tmp_path: Path) -> None:
    env = make(tmp_path)
    work = tmp_path / "w"
    work.mkdir()
    project = await env.commands.save_project(ProjectBody(path=str(work)))
    c, _ = await conversation_with(env, Vendor.CLAUDE)
    moved = await env.commands.patch_conversation(c, ConversationPatch(project=project.id))
    assert moved.project == project.id
    stored = env.store.read_conversation(c)
    assert stored is not None
    assert stored.cwd == project.path
    back = await env.commands.patch_conversation(c, ConversationPatch(project="none"))
    assert back.project is None
    stored = env.store.read_conversation(c)
    assert stored is not None
    assert Path(stored.cwd) == env.chats / c


async def test_a_move_that_keeps_the_directory_only_regroups(tmp_path: Path) -> None:
    env = make(tmp_path)
    work = tmp_path / "w"
    work.mkdir()
    one = await env.commands.save_project(ProjectBody(path=str(work)))
    c, (m1,) = await conversation_with(env, Vendor.CLAUDE)
    await env.commands.patch_conversation(c, ConversationPatch(project=one.id))
    await env.commands.post(c, body("hi", m1))
    env.sink.console.end(running(env, m1, 1))
    # The same directory registered again under a second project (a link or another case).
    stored = env.store.read_project(one.id)
    assert stored is not None
    env.store.write_project("P-0002", stored.model_copy(update={"title": "别名"}))
    env.sink.console.do(ConsoleProjectSaved(project="P-0002"), CONSOLE_USER)
    moved = await env.commands.patch_conversation(c, ConversationPatch(project="P-0002"))
    assert moved.project == "P-0002"
    await env.commands.settle()


# ---------------------------------------------------------------------------- members


async def test_members_keep_their_name_private_and_change_model_from_next_turn(
    tmp_path: Path,
) -> None:
    env = make(tmp_path)
    c, _ = await conversation_with(env)
    member = await env.commands.add_member(
        c, MemberBody(vendor=Vendor.CODEX, model="gpt-x", name="审稿人")
    )
    assert member.id == f"{c}.m1"
    assert member.name == "审稿人"
    assert member.model == "gpt-x"
    count = len(env.sink.events)
    renamed = await env.commands.patch_member(member.id, MemberPatch(name="二号"))
    assert renamed.name == "二号"
    assert len(env.sink.events) == count  # a name alone writes no event
    changed = await env.commands.patch_member(member.id, MemberPatch(effort="high"))
    assert changed.model == "gpt-x"
    assert changed.effort == "high"
    cleared = await env.commands.patch_member(member.id, MemberPatch(model=None))
    assert cleared.model is None
    assert cleared.effort == "high"
    assert len(env.sink.events) == count + 2
    assert "审稿人" not in event_text(env)
    assert "二号" not in event_text(env)
    with pytest.raises(InvalidEventError) as info:
        await env.commands.patch_member(f"{c}.m9", MemberPatch(name="x"))
    assert info.value.code is RejectCode.UNKNOWN_OBJECT
    with pytest.raises(InvalidEventError):
        await env.commands.add_member("C-0009", MemberBody(vendor=Vendor.AGY))


async def test_a_failed_member_change_puts_the_old_name_back(tmp_path: Path) -> None:
    env = make(tmp_path)
    c, _ = await conversation_with(env)
    member = await env.commands.add_member(c, MemberBody(vendor=Vendor.CLAUDE, name="甲"))
    env.sink.fail = 1
    with pytest.raises(OSError, match="disk is full"):
        await env.commands.patch_member(member.id, MemberPatch(name="乙", model="m"))
    assert env.store.read_member(member.id) == StoredMember(name="甲")
    assert env.views.member(member.id).model is None


# ---------------------------------------------------------------------------- posting


async def test_a_message_is_private_and_handed_to_the_host_without_waiting(
    tmp_path: Path,
) -> None:
    env = make(tmp_path)
    c, (m1, m2) = await conversation_with(env, Vendor.CLAUDE, Vendor.CODEX)
    env.host.gate = asyncio.Event()  # the host never returns until released
    result = await asyncio.wait_for(env.commands.post(c, body(SECRET, m1, m2)), timeout=5)
    assert result.message == f"{c}.n1"
    assert result.round == 1
    assert result.order == (m1, m2)
    assert result.steer is None
    assert not result.duplicate
    assert SECRET not in event_text(env)
    stored = env.store.read_message(result.message)
    assert stored == StoredMessage(text=SECRET)
    posted = [e for e in env.sink.events if e.type is EventType.CONSOLE_MESSAGE_POSTED]
    assert posted[0].payload["chars"] == len(SECRET)
    assert posted[0].actor == CONSOLE_USER
    # Another conversation is not held up by the first one's blocked hand-off.
    c2, (n1,) = await conversation_with(env, Vendor.AGY)
    other = await asyncio.wait_for(env.commands.post(c2, body("x", n1)), timeout=5)
    assert other.message == f"{c2}.n1"
    await asyncio.sleep(0)
    assert ("deliver", f"{m1}@1") in env.host.calls
    assert ("deliver", f"{m2}@1") in env.host.calls
    assert ("deliver", f"{n1}@1") in env.host.calls
    env.host.gate.set()
    await env.commands.settle()


async def test_a_repeated_client_key_returns_the_first_result(tmp_path: Path) -> None:
    env = make(tmp_path)
    c, (m1, m2) = await conversation_with(env, Vendor.CLAUDE, Vendor.CODEX)
    first, second = await asyncio.gather(
        env.commands.post(c, body("a", m1, m2, key="same")),
        env.commands.post(c, body("a", m1, m2, key="same")),
    )
    assert first.message == second.message
    assert {first.duplicate, second.duplicate} == {False, True}
    third = await env.commands.post(c, body("changed text", m2, key="same"))
    assert third == first.model_copy(update={"duplicate": True})
    posted = [e for e in env.sink.events if e.type is EventType.CONSOLE_MESSAGE_POSTED]
    assert len(posted) == 1
    await env.commands.settle()
    assert [call for call in env.host.calls if call[0] == "deliver"] == [
        ("deliver", f"{m1}@1"),
        ("deliver", f"{m2}@1"),
    ]


async def test_a_random_round_is_shuffled_once_at_acceptance(tmp_path: Path) -> None:
    class Reverse(random.Random):
        def __init__(self) -> None:
            super().__init__(0)
            self.shuffles = 0

        def shuffle(self, x: MutableSequence[Any]) -> None:
            self.shuffles += 1
            x.reverse()

    rng = Reverse()
    env = make(tmp_path, rng=rng)
    c, (m1, m2, m3) = await conversation_with(env, Vendor.CLAUDE, Vendor.CODEX, Vendor.AGY)
    result = await env.commands.post(c, body("r", m1, m2, m3, mode=RoundMode.RANDOM))
    assert result.order == (m3, m2, m1)
    again = await env.commands.post(c, body("r", m1, m2, m3, mode=RoundMode.RANDOM))
    assert again.duplicate
    assert again.order == (m3, m2, m1)
    assert rng.shuffles == 1
    round_ = env.sink.state.console.conversations[c].rounds[1]
    assert round_.order == (m3, m2, m1)
    assert round_.mode is RoundMode.RANDOM
    await env.commands.settle()


async def test_a_crash_between_body_and_event_can_be_retried(tmp_path: Path) -> None:
    env = make(tmp_path)
    c, (m1,) = await conversation_with(env, Vendor.CLAUDE)
    env.sink.fail = 1
    with pytest.raises(OSError, match="disk is full"):
        await env.commands.post(c, body("first try", m1, key="k"))
    assert env.sink.state.console.messages == {}
    result = await env.commands.post(c, body("second try", m1, key="k"))
    assert result.message == f"{c}.n1"
    assert not result.duplicate
    stored = env.store.read_message(result.message)
    assert stored is not None
    assert stored.text == "second try"
    await env.commands.settle()


async def test_a_refused_message_writes_no_body(tmp_path: Path) -> None:
    env = make(tmp_path)
    c, (m1,) = await conversation_with(env, Vendor.CLAUDE)
    await env.commands.patch_conversation(c, ConversationPatch(hidden=True))
    with pytest.raises(InvalidEventError) as info:
        await env.commands.post(c, body("late", m1))
    assert info.value.code is RejectCode.ILLEGAL_TRANSITION
    assert env.store.read_message(f"{c}.n1") is None
    with pytest.raises(InvalidEventError) as info:
        await env.commands.post("C-0042", body("x", m1))
    assert info.value.code is RejectCode.UNKNOWN_OBJECT
    assert [call for call in env.host.calls if call[0] != "release"] == []  # hiding releases


async def test_quotes_point_at_public_messages_only(tmp_path: Path) -> None:
    env = make(tmp_path)
    c, (m1, m2) = await conversation_with(env, Vendor.CLAUDE, Vendor.CODEX)
    first = await env.commands.post(c, body("open", m1, m2, mode=RoundMode.BLIND))
    run = env.sink.console
    run.bind(m1)
    t1 = run.dispatch(m1, 1)
    run.start(t1)
    sealed = run.end(t1, chars=None)
    assert sealed is not None

    def quoting(message: str, author: str, round_number: int, key: str) -> MessageBody:
        quote = Quote(message=message, author=author, round=round_number, excerpt="…")
        return MessageBody(
            client_key=key, text="q", recipients=(m2,), mode=RoundMode.SINGLE, quotes=(quote,)
        )

    with pytest.raises(InvalidEventError) as info:
        await env.commands.post(c, quoting(sealed, m1, 1, "q1"))
    assert info.value.code is RejectCode.ILLEGAL_TRANSITION
    with pytest.raises(InvalidEventError) as info:
        await env.commands.post(c, quoting("C-0001.n99", "user", 1, "q2"))
    assert info.value.code is RejectCode.UNKNOWN_OBJECT
    with pytest.raises(InvalidEventError) as info:
        await env.commands.post(c, quoting(first.message, m1, 1, "q3"))
    assert info.value.code is RejectCode.INVALID_PAYLOAD
    ok = await env.commands.post(c, quoting(first.message, "user", 1, "q4"))
    posted = env.sink.events[-1]
    assert posted.payload["quotes"] == 1
    stored = env.store.read_message(ok.message)
    assert stored is not None
    assert stored.quotes[0].message == first.message
    await env.commands.settle()


async def test_attachments_must_be_uploaded_first(tmp_path: Path) -> None:
    env = make(tmp_path)
    c, (m1,) = await conversation_with(env, Vendor.CLAUDE)
    upload = env.store.save_upload("notes.md", b"# notes")

    def attaching(*uploads: str, key: str) -> MessageBody:
        return MessageBody(
            client_key=key, text="see", recipients=(m1,), mode=RoundMode.SINGLE, attachments=uploads
        )

    with pytest.raises(InvalidEventError) as info:
        await env.commands.post(c, attaching("U-00000000000000ff", key="a"))
    assert info.value.code is RejectCode.UNKNOWN_OBJECT
    with pytest.raises(InvalidEventError) as info:
        await env.commands.post(c, attaching(upload, upload, key="b"))
    assert info.value.code is RejectCode.INVALID_PAYLOAD
    result = await env.commands.post(c, attaching(upload, key="c"))
    assert env.sink.events[-1].payload["attachments"] == 1
    assert "notes.md" not in event_text(env)
    stored = env.store.read_message(result.message)
    assert stored is not None
    assert stored.attachments == (upload,)
    await env.commands.settle()


# ---------------------------------------------------------------------------- interjections


@pytest.mark.parametrize(
    ("result", "round_number"),
    [(SteerResult.INJECTED, 1), (SteerResult.QUEUED, 2), (SteerResult.UNKNOWN, 1)],
)
async def test_a_message_to_an_answering_member_joins_its_turn(
    tmp_path: Path, result: SteerResult, round_number: int
) -> None:
    env = make(tmp_path, steer=result)
    c, (m1,) = await conversation_with(env, Vendor.CODEX)
    await env.commands.post(c, body("start", m1))
    turn = running(env, m1, 1)
    posted = await env.commands.post(c, body("also this", m1))
    assert posted.steer is result
    assert posted.round == round_number
    assert posted.order == (m1,)
    assert ("steer", f"{turn}<-{posted.message}") in env.host.calls
    assert env.sink.state.console.messages[posted.message].joins_turn == turn
    repeat = await env.commands.post(c, body("also this", m1))
    assert repeat == posted.model_copy(update={"duplicate": True})
    await env.commands.settle()


async def test_a_slow_steer_answers_later_without_holding_the_request(tmp_path: Path) -> None:
    env = make(tmp_path, steer=SteerResult.INJECTED, steer_wait=0.01)
    c, (m1,) = await conversation_with(env, Vendor.CODEX)
    await env.commands.post(c, body("start", m1))
    running(env, m1, 1)
    env.host.gate = asyncio.Event()
    posted = await env.commands.post(c, body("more", m1))
    assert posted.steer is None
    env.host.gate.set()
    await env.commands.settle()
    repeat = await env.commands.post(c, body("more", m1))
    assert repeat.steer is SteerResult.INJECTED
    assert repeat.duplicate


async def test_a_blind_or_stopping_turn_is_not_joined(tmp_path: Path) -> None:
    env = make(tmp_path)
    c, (m1, m2) = await conversation_with(env, Vendor.CLAUDE, Vendor.CODEX)
    await env.commands.post(c, body("blind", m1, m2, mode=RoundMode.BLIND))
    running(env, m1, 1)
    to_blind = await env.commands.post(c, body("to m1", m1))
    assert to_blind.round == 2
    assert env.sink.state.console.messages[to_blind.message].joins_turn is None
    turn = running(env, m2, 1)
    await env.commands.stop(turn)
    to_stopping = await env.commands.post(c, body("to m2", m2))
    assert to_stopping.round == 3
    await env.commands.settle()
    assert ("stop", turn) in env.host.calls


async def test_without_a_host_nothing_is_handed_off(tmp_path: Path) -> None:
    env = make(tmp_path, with_host=False)
    c, (m1,) = await conversation_with(env, Vendor.CLAUDE)
    await env.commands.post(c, body("start", m1))
    turn = running(env, m1, 1)
    joined = await env.commands.post(c, body("more", m1))
    assert joined.steer is None
    await env.commands.stop(turn)
    await env.commands.settle()
    assert env.host.calls == []


# ---------------------------------------------------------------------------- stop and resend


async def test_stop_is_recorded_once_and_handed_off(tmp_path: Path) -> None:
    env = make(tmp_path)
    c, (m1,) = await conversation_with(env, Vendor.CLAUDE)
    await env.commands.post(c, body("go", m1))
    turn = running(env, m1, 1)
    await env.commands.stop(turn)
    assert env.sink.state.console.turns[turn].stopping
    with pytest.raises(InvalidEventError) as info:
        await env.commands.stop(turn)
    assert info.value.code is RejectCode.DUPLICATE
    await env.commands.settle()
    assert env.host.calls.count(("stop", turn)) == 1


async def test_resend_history_resets_the_cursor_of_an_idle_member(tmp_path: Path) -> None:
    env = make(tmp_path)
    c, (m1,) = await conversation_with(env, Vendor.CLAUDE)
    await env.commands.post(c, body("go", m1))
    turn = running(env, m1, 1)
    with pytest.raises(InvalidEventError) as info:
        await env.commands.resend_history(m1)
    assert info.value.code is RejectCode.ILLEGAL_TRANSITION
    env.sink.console.end(turn)
    assert env.sink.state.console.members[m1].cursor > 0
    await env.commands.resend_history(m1)
    assert env.sink.state.console.members[m1].cursor == 0
    await env.commands.settle()


async def test_a_failing_hand_off_is_logged_and_closed(
    tmp_path: Path, caplog: pytest.LogCaptureFixture
) -> None:
    env = make(tmp_path)
    env.host.broken = True
    c, (m1,) = await conversation_with(env, Vendor.CLAUDE)
    await env.commands.post(c, body("go", m1))
    await env.commands.settle()
    assert "no slot for" in caplog.text
    env.host.broken = False
    env.host.gate = asyncio.Event()  # never set: aclose cancels the waiting hand-off
    await env.commands.post(c, body("again", m1))
    await asyncio.sleep(0)  # the hand-off starts and waits on the gate
    await env.commands.aclose()
    assert env.host.calls[-1] == ("deliver", f"{m1}@2")
