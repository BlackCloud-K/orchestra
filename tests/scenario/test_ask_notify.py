"""T-121 scenario: a Codex session delegates two requests that finish one after the other. Its
notify hook (``orchestra.hooknotify``, run as the harness runs it, against the personal
service) notices each once while it works and hands both over once at the end of the turn; a
later ``ask_get`` brings no notice back, and a restart keeps what was delivered."""

import asyncio
import json
from pathlib import Path

from ask_support import ServedAsks, mcp_headers, served_asks
from orchestra import hooknotify
from orchestra.drivers.base import Driver
from orchestra.drivers.fake import FakeDriver, Hang, Reply
from orchestra.kernel.personal_asks import NOTICE_SOURCE
from orchestra.schemas.common import Vendor

from support import poll_until

SESSION = mcp_headers("019b-codex-session", vendor="codex")
HOOK_INPUT = json.dumps({"session_id": "019b-codex-session", "cwd": "C:/work"}).encode()


async def hook(s: ServedAsks, event: str) -> dict[str, object] | None:
    """Run the Codex hook for ``event`` in a thread, its claim answered by ``s``."""
    loop = asyncio.get_running_loop()

    def claim(harness: str, session: str, phase: str, _timeout: float) -> str | None:
        headers = mcp_headers(session, vendor=harness)
        answer = asyncio.run_coroutine_threadsafe(s.claim(phase, headers), loop).result(10)
        return answer.text

    line = await asyncio.to_thread(
        hooknotify.run,
        ["--harness", "codex", "--event", event],
        HOOK_INPUT,
        {},
        claim=claim,
        budget=10.0,
    )
    return None if line is None else json.loads(line)


async def finish(driver: FakeDriver, answer: str) -> None:
    """End the turn ``driver`` hangs in, once its reader has started (it starts after accept)."""
    await poll_until(lambda: any(c.method == "events" for c in driver.calls))
    assert await driver.complete(Reply(answer)) == 1


def _drivers() -> dict[Vendor, Driver]:
    return {
        Vendor.CLAUDE: FakeDriver((Hang(),), vendor=Vendor.CLAUDE),
        Vendor.AGY: FakeDriver((Hang(),), vendor=Vendor.AGY),
    }


async def test_two_results_notice_once_each_and_end_the_turn_once(tmp_path: Path) -> None:
    drivers = _drivers()
    claude, agy = drivers[Vendor.CLAUDE], drivers[Vendor.AGY]
    assert isinstance(claude, FakeDriver)
    assert isinstance(agy, FakeDriver)
    async with served_asks(tmp_path, drivers) as s:
        (first,) = await s.ask(SESSION, prompt="review the parser", target="claude")
        (second,) = await s.ask(SESSION, prompt="write the tests", target="agy")
        assert await hook(s, "PostToolUse") is None
        assert await hook(s, "Stop") is None  # running requests never keep the turn open

        await finish(claude, "parser looks fine\nno blocking issues")
        await s.finished([first])
        notice = await hook(s, "PostToolUse")
        assert notice is not None
        context = notice["hookSpecificOutput"]
        assert isinstance(context, dict)
        text = str(context["additionalContext"])  # pyright: ignore[reportUnknownArgumentType] - parsed JSON
        assert text.startswith(NOTICE_SOURCE)
        assert first in text
        assert second not in text
        assert await hook(s, "PostToolUse") is None

        await finish(agy, "tests written\nall pass")
        await s.finished([second])
        notice = await hook(s, "UserPromptSubmit")
        assert notice is not None
        assert second in json.dumps(notice)
        assert first not in json.dumps(notice)

        stop = await hook(s, "Stop")
        assert stop is not None
        assert stop["decision"] == "block"
        reason = str(stop["reason"])
        assert reason.count(NOTICE_SOURCE) == 1
        assert "parser looks fine" in reason
        assert "tests written" in reason
        assert await hook(s, "Stop") is None  # the same batch never continues twice

        got = await s.get([first, second], SESSION)
        assert got.status_code == 200
        assert await hook(s, "PostToolUse") is None
        assert await hook(s, "Stop") is None
        assert s.deliveries() == [
            ("notified", (first,)),
            ("notified", (second,)),
            ("delivered", (first, second)),
        ]

    async with served_asks(tmp_path, _drivers()) as s:
        records = s.kernel.state.asks
        assert records[first].delivered_at is not None
        assert records[second].notified_at is not None
        assert await hook(s, "PostToolUse") is None
        assert await hook(s, "Stop") is None


async def test_a_result_waited_for_is_never_noticed_and_one_left_survives_a_restart(
    tmp_path: Path,
) -> None:
    replies = {
        Vendor.CLAUDE: FakeDriver((), vendor=Vendor.CLAUDE, default=lambda _s: Reply("quick")),
        Vendor.AGY: FakeDriver((), vendor=Vendor.AGY, default=lambda _s: Reply("left over")),
    }
    async with served_asks(tmp_path, replies) as s:
        (waited,) = await s.ask(SESSION, wait=5, target="claude")
        assert s.kernel.state.asks[waited].delivered_at is not None
        (left,) = await s.ask(SESSION, target="agy")
        await s.finished([left])
    async with served_asks(tmp_path, _drivers()) as s:
        stop = await hook(s, "Stop")
        assert stop is not None
        reason = str(stop["reason"])
        assert "left over" in reason
        assert "quick" not in reason
        assert await hook(s, "Stop") is None
