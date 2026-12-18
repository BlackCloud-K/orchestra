"""The personal ask service stops promptly however the stop lands (M2 integration review, item 0).

The scheduler is stopped by cancelling ``run()``, which cancels every running request. A stop
that arrives while a request is cancelling one of its own helper tasks (the start or send it
raced against the caller's cancel, or the stopper) must not be swallowed there: before the fix
the request went on, sent its turn to a session the service was closing, and waited for the
model forever, so the service never finished stopping.
"""

import asyncio
from collections.abc import Callable
from pathlib import Path
from typing import Any

import pytest

from ask_support import CLI, ask, fake, service
from orchestra.drivers.fake import FakeDriver, Hang
from orchestra.schemas.common import Vendor

STOP_LIMIT = 5.0
"""A bound on how long stopping may take, never waited out when stopping works: it is the
cancel grace (2 s) of :func:`ask_support.service` plus a margin."""


def _stop_after(driver: FakeDriver, stage: str, ticks: int, stop: Callable[[], None]) -> None:
    """Wrap ``driver.<stage>`` so that ``ticks`` event-loop turns after it returns, ``stop``
    runs: the stop lands at a chosen point of the code that follows the driver call."""
    original = getattr(driver, stage)
    loop = asyncio.get_running_loop()

    def later(left: int) -> None:
        if left:
            loop.call_soon(later, left - 1)
        else:
            stop()

    async def wrapped(*args: Any, **kwargs: Any) -> Any:
        value = await original(*args, **kwargs)
        loop.call_soon(later, ticks)
        return value

    setattr(driver, stage, wrapped)


@pytest.mark.parametrize("ticks", range(6))
@pytest.mark.parametrize("stage", ["open", "send"])
async def test_stopping_the_service_ends_a_request_wherever_the_stop_lands(
    tmp_path: Path, stage: str, ticks: int
) -> None:
    driver = fake(Vendor.CLAUDE, Hang())
    stopped_at: list[int] = []
    async with service(tmp_path, {Vendor.CLAUDE: driver}, run=False) as (svc, _kernel):
        runner = asyncio.create_task(svc.run())

        def stop() -> None:
            stopped_at.append(len(driver.calls))
            runner.cancel()

        _stop_after(driver, stage, ticks, stop)
        await svc.submit(ask("claude"), CLI)

        done, _ = await asyncio.wait([runner], timeout=STOP_LIMIT)
        assert done, f"the service did not stop: {[c.method for c in driver.calls]}"
    after = [c.method for c in driver.calls[stopped_at[0] :]]
    assert "send" not in after, f"a turn was sent after the stop: {after}"
    assert "close" in after, f"the session was not closed: {after}"
