"""Property tests for the event log (architecture.md 11)."""

import asyncio
import tempfile
from pathlib import Path

from hypothesis import given, settings
from hypothesis import strategies as st

from orchestra.kernel.clock import ManualClock
from orchestra.kernel.store import EventStore

from support import make_draft


async def write_log(path: Path, count: int) -> bytes:
    async with EventStore.open(path, clock=ManualClock()) as s:
        for i in range(count):
            await s.append(make_draft(i))
    return path.read_bytes()


async def payloads_after_reopen(path: Path) -> tuple[list[int], int]:
    async with EventStore.open(path, clock=ManualClock()) as s:
        ns: list[int] = [e.payload["n"] for e in s.iter_events()]  # type: ignore[misc]
        return ns, s.report.truncated_bytes


@settings(max_examples=60, deadline=None)
@given(count=st.integers(min_value=0, max_value=20), data=st.data())
def test_crash_at_any_byte_leaves_a_prefix(count: int, data: st.DataObject) -> None:
    """Cutting the file at any byte (a crash mid-write) loses at most the event being written,
    never an earlier one, and the store always reopens."""
    with tempfile.TemporaryDirectory() as tmp:
        path = Path(tmp) / "events.jsonl"
        full = asyncio.run(write_log(path, count))
        cut = data.draw(st.integers(min_value=0, max_value=len(full)), label="cut")
        path.write_bytes(full[:cut])

        ns, truncated = asyncio.run(payloads_after_reopen(path))

        complete_lines = full[:cut].count(b"\n")
        assert ns == list(range(complete_lines))
        assert truncated == cut - len(b"".join(full.splitlines(keepends=True)[:complete_lines]))


@settings(max_examples=30, deadline=None)
@given(
    payloads=st.lists(
        st.dictionaries(
            st.text(max_size=8), st.text(max_size=20) | st.integers() | st.none(), max_size=4
        ),
        max_size=15,
    )
)
def test_reopen_returns_exactly_what_was_appended(
    payloads: list[dict[str, str | int | None]],
) -> None:
    async def scenario(path: Path) -> None:
        async with EventStore.open(path, clock=ManualClock()) as s:
            written = [
                await s.append(make_draft().model_copy(update={"payload": p})) for p in payloads
            ]
        async with EventStore.open(path, clock=ManualClock()) as s:
            assert list(s.iter_events()) == written

    with tempfile.TemporaryDirectory() as tmp:
        asyncio.run(scenario(Path(tmp) / "events.jsonl"))
