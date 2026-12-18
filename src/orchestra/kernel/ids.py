"""ULID generation: 48-bit millisecond time + 80 random bits, Crockford base32, 26 chars.

IDs from one factory are strictly increasing, even within the same millisecond or if the clock
steps backwards, so sorting event IDs gives creation order.
"""

import os
from collections.abc import Callable

from orchestra.kernel.clock import Clock

_ALPHABET = "0123456789ABCDEFGHJKMNPQRSTVWXYZ"
_RANDOM_BITS = 80
_RANDOM_MAX = (1 << _RANDOM_BITS) - 1
_TIME_MAX = (1 << 48) - 1


class UlidOverflowError(RuntimeError):
    """More than 2**80 IDs were requested within one millisecond."""


def encode_ulid(value: int) -> str:
    """Encode a 128-bit integer as 26 Crockford base32 characters."""
    if not 0 <= value < (1 << 128):
        raise ValueError("ULID value must fit in 128 bits")
    chars = [""] * 26
    for i in range(25, -1, -1):
        chars[i] = _ALPHABET[value & 0x1F]
        value >>= 5
    return "".join(chars)


class UlidFactory:
    """Callable that returns a new ULID string each time."""

    def __init__(self, clock: Clock, random_bytes: Callable[[int], bytes] = os.urandom) -> None:
        self._clock = clock
        self._random_bytes = random_bytes
        self._last_ms = -1
        self._last_random = 0

    def __call__(self) -> str:
        ms = int(self._clock.now().timestamp() * 1000)
        if not 0 <= ms <= _TIME_MAX:
            raise ValueError(f"clock time {ms} ms is outside the ULID range")
        if ms <= self._last_ms:
            # Same millisecond, or the clock stepped back: keep the old time, count up.
            if self._last_random == _RANDOM_MAX:
                raise UlidOverflowError("ULID random part exhausted within one millisecond")
            ms = self._last_ms
            rand = self._last_random + 1
        else:
            rand = int.from_bytes(self._random_bytes(_RANDOM_BITS // 8), "big")
        self._last_ms = ms
        self._last_random = rand
        return encode_ulid((ms << _RANDOM_BITS) | rand)
