"""CHT-09: the chat is the log. After a restart, from the log alone or from a snapshot, the
history, the order of its messages and what each brain is sent next come out the same."""

from datetime import timedelta
from pathlib import Path

from orchestra.kernel.chat import ChatCommands
from orchestra.kernel.clock import ManualClock
from orchestra.kernel.commands import Commands
from orchestra.kernel.core import SNAPSHOT_FILE, Kernel
from orchestra.kernel.reducers import KernelState, replay
from orchestra.kernel.store import SnapshotPolicy
from orchestra.schemas.chat import BrainTurnOutput, ChatHistory, ChatMessageBody
from orchestra.schemas.config import ChatConfig
from orchestra.schemas.payloads import BothMode, ChatMember

CLAUDE, GEMINI = ChatMember.CLAUDE, ChatMember.GEMINI
PAIR = ChatConfig(sequential_order=(CLAUDE, GEMINI))


async def converse(chat: ChatCommands, clock: ManualClock) -> None:
    """A varied stretch of chat: an answer with progress, a blind round, a queued message, an
    interjection and a delivery still unconfirmed."""

    async def tick() -> None:
        clock.advance(timedelta(minutes=1))

    async def hand_over(member: ChatMember) -> None:
        package = await chat.next_delivery(member)
        assert package is not None
        await chat.confirm_delivery(package)

    async def finish(member: ChatMember, round_: int, text: str, notes: str = "") -> None:
        await chat.submit_turn(
            BrainTurnOutput(
                member=member,
                session=f"chat-{member.value}",
                round=round_,
                notes=notes,
                final_text=text,
            )
        )

    first = await chat.send_user_message(ChatMessageBody(text="start with the logs"))
    await tick()
    await hand_over(CLAUDE)
    await chat.send_user_message(ChatMessageBody(text="and check the config too"))
    await tick()
    package = await chat.take_interjections(CLAUDE)
    assert package is not None
    await chat.confirm_delivery(package)
    await finish(CLAUDE, first.round, "found it", "looking <progress>logs read</progress> ok")
    await tick()
    blind = await chat.send_user_message(
        ChatMessageBody(text="what next?", both=BothMode.BLIND, mentions=(GEMINI,))
    )
    await hand_over(CLAUDE)
    await hand_over(GEMINI)
    await finish(CLAUDE, blind.round, "Claude would refactor")
    await chat.send_user_message(ChatMessageBody(text="@hydrogen hurry", mentions=(GEMINI,)))
    await tick()
    await finish(GEMINI, blind.round, "Hydrogen would rewrite")
    await hand_over(GEMINI)


async def view(chat: ChatCommands) -> tuple[ChatHistory, dict[str, str | None]]:
    packages: dict[str, str | None] = {}
    for member in (CLAUDE, GEMINI):
        package = await chat.next_delivery(member)
        packages[member.value] = None if package is None else package.model_dump_json()
    return await chat.history(), packages


async def test_the_chat_comes_back_the_same_after_a_restart(tmp_path: Path) -> None:
    clock = ManualClock()
    async with Kernel.open(tmp_path, clock=clock) as first:
        chat = ChatCommands(Commands(first), PAIR)
        await converse(chat, clock)
        history, packages = await view(chat)
        state = first.state
        events = list(first.events())
    assert len(history.messages) >= 8
    assert [m.seq for m in history.messages] == sorted(m.seq for m in history.messages)

    async with Kernel.open(tmp_path, clock=clock) as second:  # no snapshot: a full replay
        again = ChatCommands(Commands(second), PAIR)
        assert second.state == state
        assert second.state.chat == replay(events).chat
        assert await view(again) == (history, packages)


async def test_a_snapshot_gives_the_same_chat_as_the_log(tmp_path: Path) -> None:
    clock = ManualClock()
    policy = SnapshotPolicy(every_events=5)
    async with Kernel.open(tmp_path, clock=clock, snapshot_policy=policy) as first:
        chat = ChatCommands(Commands(first), PAIR)
        await converse(chat, clock)
        history, packages = await view(chat)
        state = first.state
    assert (tmp_path / ".orchestra" / SNAPSHOT_FILE).is_file()

    async with Kernel.open(tmp_path, clock=clock, snapshot_policy=policy) as second:
        assert second.restored.from_snapshot
        assert second.state == state
        assert second.state.chat.rounds == state.chat.rounds  # integer keys survive the file
        assert await view(ChatCommands(Commands(second), PAIR)) == (history, packages)


async def test_the_state_is_rebuilt_from_chat_events_alone(tmp_path: Path) -> None:
    clock = ManualClock()
    async with Kernel.open(tmp_path, clock=clock) as first:
        await converse(ChatCommands(Commands(first), PAIR), clock)
        events = list(first.events())
        state = first.state
    rebuilt: KernelState = replay(events)
    assert rebuilt == state
    assert rebuilt.chat.messages == len([e for e in events if e.type.value == "chat.message"])


async def test_a_log_written_before_the_rename_still_replays_and_is_not_rewritten(
    tmp_path: Path,
) -> None:
    """T-076: Gemini was called "hydrogen" in the log until then. The old value is read as
    "gemini" and the file is left exactly as it was."""
    clock = ManualClock()
    async with Kernel.open(tmp_path / "new", clock=clock) as first:
        chat = ChatCommands(Commands(first), PAIR)
        await converse(chat, clock)
        history, packages = await view(chat)
        state = first.state
        log = first.paths.events.read_text(encoding="utf-8")
    assert '"gemini"' in log and '"hydrogen"' not in log  # new events say "gemini"

    old = tmp_path / "old"
    old_paths = old / ".orchestra" / "events.jsonl"
    old_paths.parent.mkdir(parents=True)
    old_text = log.replace('"gemini"', '"hydrogen"')
    old_paths.write_text(old_text, encoding="utf-8", newline="\n")
    async with Kernel.open(old, clock=clock) as second:
        assert second.state.chat == state.chat
        assert await view(ChatCommands(Commands(second), PAIR)) == (history, packages)
    assert old_paths.read_text(encoding="utf-8") == old_text  # never rewritten
