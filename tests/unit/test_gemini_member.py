"""The group-chat member Hydrogen is Gemini now (T-076); the old name is still read.

"Hydrogen" is a model name (Gemini 4 Hydrogen). Logs, configuration files and API arguments
written before the rename say ``hydrogen`` for the member: they map to ``gemini`` on read and
nothing rewrites them.
"""

import json
from datetime import timedelta
from pathlib import Path

import httpx
import pytest
from pydantic import BaseModel

from orchestra.kernel.chat import ChatCommands
from orchestra.kernel.clock import ManualClock
from orchestra.kernel.commands import Commands
from orchestra.kernel.core import Kernel
from orchestra.kernel.usage import UsageLedger
from orchestra.schemas.chat import BrainTurnOutput, ChatMessageBody
from orchestra.schemas.payloads import (
    LEGACY_GEMINI,
    ChatAuthor,
    ChatMember,
    current_member_value,
)


class Holder(BaseModel):
    member: ChatMember
    author: ChatAuthor | None = None
    members: tuple[ChatMember, ...] = ()


def test_the_member_is_gemini_and_the_old_name_reads_as_it() -> None:
    assert ChatMember.GEMINI.value == "gemini" and ChatAuthor.GEMINI.value == "gemini"
    assert ChatMember("hydrogen") is ChatMember.GEMINI
    assert ChatAuthor("hydrogen") is ChatAuthor.GEMINI
    assert ChatMember(" Hydrogen ") is ChatMember.GEMINI  # tolerant of how it was typed
    with pytest.raises(ValueError, match="is not a valid ChatMember"):
        ChatMember("neon")


def test_validation_of_python_and_json_input_goes_through_the_old_name_mapping() -> None:
    data = {"member": "hydrogen", "author": "hydrogen", "members": ["claude", "hydrogen"]}
    expected = Holder(
        member=ChatMember.GEMINI,
        author=ChatAuthor.GEMINI,
        members=(ChatMember.CLAUDE, ChatMember.GEMINI),
    )
    assert Holder.model_validate(data) == expected
    assert Holder.model_validate_json(json.dumps(data)) == expected
    assert json.loads(expected.model_dump_json())["member"] == "gemini"  # new data says gemini


def test_plain_payload_readers_map_the_old_name_too() -> None:
    assert current_member_value(LEGACY_GEMINI) == "gemini"
    assert current_member_value("claude") == "claude"
    assert current_member_value(None) is None


async def test_the_usage_ledger_counts_an_old_gemini_message_as_a_brain_speaking(
    tmp_path: Path,
) -> None:
    """``usage.py`` reads the raw payload of ``chat.message``: an old log says "hydrogen"."""
    clock = ManualClock()
    async with Kernel.open(tmp_path / "new", clock=clock) as first:
        chat = ChatCommands(Commands(first))
        sent = await chat.send_user_message(
            ChatMessageBody(text="hi", mentions=(ChatMember.GEMINI,))
        )
        package = await chat.next_delivery(ChatMember.GEMINI)
        assert package is not None
        await chat.confirm_delivery(package)
        clock.advance(timedelta(minutes=1))
        await chat.submit_turn(
            BrainTurnOutput(
                member=ChatMember.GEMINI,
                session="s",
                round=sent.round,
                notes="",
                final_text="hello",
            )
        )
        log = first.paths.events.read_text(encoding="utf-8")

    old = tmp_path / "old" / ".orchestra" / "events.jsonl"
    old.parent.mkdir(parents=True)
    old.write_text(log.replace('"gemini"', '"hydrogen"'), encoding="utf-8", newline="\n")
    async with Kernel.open(tmp_path / "old", clock=clock) as second:
        ledger = UsageLedger(second)
        await ledger.sync()
        assert ledger.first_brain_message is not None


async def test_the_api_takes_the_old_name_as_an_argument_and_writes_the_new_one(
    tmp_path: Path,
) -> None:
    from orchestra.kernel.api import create_app  # noqa: PLC0415

    clock = ManualClock()
    async with Kernel.open(tmp_path, clock=clock) as kernel:
        app = create_app(kernel, "t" * 32, 1)
        transport = httpx.ASGITransport(app=app)
        headers = {"Authorization": f"Bearer {'t' * 32}", "X-Orchestra-Entry": "console"}
        async with httpx.AsyncClient(
            transport=transport, base_url="http://127.0.0.1:1/api/v1", headers=headers
        ) as client:
            old = await client.post("/chat/messages", json={"text": "a", "mentions": ["hydrogen"]})
            new = await client.post("/chat/messages", json={"text": "b", "mentions": ["gemini"]})
            assert old.status_code == 201 and new.status_code == 201, (old.text, new.text)
            assert old.json()["to"] == ["gemini"] == new.json()["to"]
        written = kernel.paths.events.read_text(encoding="utf-8")
    assert '"hydrogen"' not in written


async def test_a_snapshot_written_before_the_rename_still_restores(tmp_path: Path) -> None:
    """The brains' record is keyed by member: an old snapshot has the key "hydrogen"."""
    from orchestra.kernel.core import SNAPSHOT_FILE  # noqa: PLC0415
    from orchestra.kernel.store import SnapshotPolicy  # noqa: PLC0415
    from orchestra.schemas.events import UserActor  # noqa: PLC0415
    from orchestra.schemas.payloads import BrainConfigured, typed_draft  # noqa: PLC0415

    clock = ManualClock()
    policy = SnapshotPolicy(every_events=1)
    async with Kernel.open(tmp_path, clock=clock, snapshot_policy=policy) as first:
        await first.emit(
            typed_draft(
                BrainConfigured(member=ChatMember.GEMINI, model="hydrogen", effort="low"),
                actor=UserActor(entry="console"),
            )
        )
        state = first.state
    snapshot = tmp_path / ".orchestra" / SNAPSHOT_FILE
    text = snapshot.read_text(encoding="utf-8")
    assert '"gemini"' in text
    snapshot.write_text(text.replace('"gemini"', '"hydrogen"'), encoding="utf-8", newline="\n")
    async with Kernel.open(tmp_path, clock=clock, snapshot_policy=policy) as second:
        assert second.restored.from_snapshot
        assert second.state.chat.brains == state.chat.brains
        assert ChatMember.GEMINI in second.state.chat.brains
