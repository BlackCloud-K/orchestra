import re
from datetime import UTC, datetime, timedelta

import pytest

from orchestra.kernel.clock import ManualClock
from orchestra.kernel.ids import UlidFactory, UlidOverflowError, encode_ulid

ULID_RE = re.compile(r"^[0-9A-HJKMNP-TV-Z]{26}$")


def test_ulid_format(clock: ManualClock) -> None:
    assert ULID_RE.match(UlidFactory(clock)())


def test_ids_increase_within_one_millisecond(clock: ManualClock) -> None:
    ids = UlidFactory(clock)
    generated = [ids() for _ in range(1000)]
    assert generated == sorted(generated)
    assert len(set(generated)) == 1000


def test_ids_increase_across_milliseconds(clock: ManualClock) -> None:
    ids = UlidFactory(clock)
    first = ids()
    clock.advance(timedelta(milliseconds=1))
    assert ids() > first


def test_ids_stay_monotonic_when_clock_steps_back() -> None:
    class SteppingClock:
        def __init__(self) -> None:
            self.times = [
                datetime(2026, 1, 1, 0, 0, 1, tzinfo=UTC),
                datetime(2026, 1, 1, tzinfo=UTC),
            ]

        def now(self) -> datetime:
            return self.times.pop(0)

    ids = UlidFactory(SteppingClock())
    assert ids() < ids()


def test_time_prefix_encodes_milliseconds(clock: ManualClock) -> None:
    ms = int(clock.now().timestamp() * 1000)
    assert UlidFactory(clock)()[:10] == encode_ulid(ms << 80)[:10]


def test_random_part_overflow_raises(clock: ManualClock) -> None:
    ids = UlidFactory(clock, random_bytes=lambda n: b"\xff" * n)
    ids()
    with pytest.raises(UlidOverflowError):
        ids()


def test_encode_rejects_out_of_range() -> None:
    with pytest.raises(ValueError, match="128 bits"):
        encode_ulid(1 << 128)
    with pytest.raises(ValueError, match="128 bits"):
        encode_ulid(-1)


def test_manual_clock_rejects_naive_and_backwards() -> None:
    with pytest.raises(ValueError, match="timezone-aware"):
        ManualClock(datetime(2026, 1, 1))  # noqa: DTZ001
    with pytest.raises(ValueError, match="backwards"):
        ManualClock().advance(timedelta(seconds=-1))
