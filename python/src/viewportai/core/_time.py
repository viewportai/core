"""Injectable time and ids (deterministic by default).

Byte-identical to ``time.ts``: the same timestamp format, the same duration rounding and the same ULID encoding, so
a trajectory recorded in Python and one recorded in TypeScript with the same fake clock and random bytes are equal.
"""

from __future__ import annotations

import asyncio
import math
import os
import threading
import time
from datetime import UTC, datetime, timedelta
from typing import TYPE_CHECKING, Final, Protocol, runtime_checkable

if TYPE_CHECKING:
    from collections.abc import Callable

__all__ = [
    "SYSTEM_CLOCK",
    "Clock",
    "IdGenerator",
    "UlidIds",
    "iso_timestamp",
    "new_id",
    "round_ms",
]


@runtime_checkable
class Clock(Protocol):
    """A source of time. ``now()`` is epoch milliseconds, monotonic within a process, with sub-millisecond
    precision. Every wait in Viewport goes through ``sleep``, so a fake clock can run timeouts and expiries without
    real waiting."""

    def now(self) -> float:
        """Epoch milliseconds."""
        ...

    async def sleep(self, ms: float) -> None:
        """Return after ``ms`` milliseconds of this clock's time. Cancel it by cancelling its task. ``ms`` must be a
        non-negative number; ``math.inf`` waits until cancelled."""
        ...


class _HasNow(Protocol):
    """What ``UlidIds`` needs from a clock: only ``now()``."""

    def now(self) -> float: ...


def check_sleep_ms(ms: float) -> None:
    """Internal to core: the ``ValueError`` both clocks raise for a bad ``ms`` (TypeScript: ``RangeError``)."""
    if not ms >= 0:
        raise ValueError(f"sleep: ms must be non-negative, got {ms!r}")


def _wall_ms() -> float:
    return time.time() * 1000


def _monotonic_ms() -> float:
    return time.perf_counter() * 1000


class _SystemClock:
    """The wall clock, never going backwards. A reading is the wall time (``time.time``), refined by the monotonic
    time elapsed since the last reading but never more than 1 ms ahead of the wall clock (the resolution of
    TypeScript's ``Date.now``). If the wall clock stepped back, readings advance by monotonic time alone until it
    catches up. A monotonic counter alone drifts behind wall time across system sleep (macOS does not advance
    ``perf_counter`` while asleep), so it only measures the time between readings, and waits."""

    __slots__ = ("_last", "_lock", "_monotonic", "_wall")

    def __init__(self, wall: Callable[[], float] = _wall_ms, monotonic: Callable[[], float] = _monotonic_ms) -> None:
        self._wall = wall
        self._monotonic = monotonic
        self._last: tuple[float, float] | None = None
        self._lock = threading.Lock()  # never backwards across threads too

    def now(self) -> float:
        with self._lock:
            return self._now()

    def _now(self) -> float:
        wall, mono = self._wall(), self._monotonic()
        if self._last is None:
            out = wall
        else:
            ahead = self._last[0] + max(0.0, mono - self._last[1])
            out = min(max(wall, ahead), wall + 1) if wall >= self._last[0] else ahead
        self._last = (out, mono)
        return out

    async def sleep(self, ms: float) -> None:
        check_sleep_ms(ms)
        if math.isinf(ms):
            await asyncio.get_running_loop().create_future()  # only cancellation ends it
        await asyncio.sleep(ms / 1000)

    def __repr__(self) -> str:
        return "SYSTEM_CLOCK"


SYSTEM_CLOCK: Final[Clock] = _SystemClock()
"""The real clock: wall time (``time.time``) that never goes backwards, with waits on the event loop's monotonic
timer. The twin of TypeScript's ``systemClock``."""

_EPOCH: Final = datetime(1970, 1, 1, tzinfo=UTC)


def iso_timestamp(ms: float) -> str:
    """RFC 3339 UTC with millisecond precision, ``2026-11-25T10:37:00.123Z``, identical to JavaScript's
    ``Date.prototype.toISOString``. Sub-millisecond time is floored. Raises ``ValueError`` for NaN, infinities and
    instants outside years 0001 to 9999."""
    if not math.isfinite(ms):
        raise ValueError(f"iso_timestamp needs a finite number of milliseconds, got {ms!r}")
    whole = math.floor(ms)
    try:
        dt = _EPOCH + timedelta(milliseconds=whole)
    except OverflowError:
        raise ValueError(f"{ms!r} ms is outside the years 0001 to 9999") from None
    return (
        f"{dt.year:04d}-{dt.month:02d}-{dt.day:02d}T{dt.hour:02d}:{dt.minute:02d}:{dt.second:02d}.{whole % 1000:03d}Z"
    )


def round_ms(ms: float) -> float:
    """Round a duration to microseconds, half up (toward +infinity), exactly like ``Math.round(ms * 1000) / 1000``."""
    x = ms * 1000
    if not math.isfinite(x):
        return x
    floor = math.floor(x)
    # x - floor(x) is exact for doubles, so ties are detected without the x + 0.5 rounding trap.
    return (floor + 1 if x - floor >= 0.5 else floor) / 1000


@runtime_checkable
class IdGenerator(Protocol):
    """Makes ids of the form ``<prefix>_<suffix>``."""

    def next(self, prefix: str) -> str:
        """A new id with this prefix, e.g. ``evt_01J...``."""
        ...


_CROCKFORD: Final = "0123456789ABCDEFGHJKMNPQRSTVWXYZ"
_RANDOM_BYTES: Final = 10


class UlidIds:
    """``<prefix>_<ULID>`` ids: 48-bit millisecond time plus 80 random bits, Crockford base32. Monotonic: ids made in
    the same millisecond increment the random part, so they sort in creation order.

    ``random(n)`` returns ``n`` random bytes (default ``os.urandom``). Thread-safe: ``next`` holds a lock, so one
    generator can be shared (``new_id`` uses one for the whole process).
    """

    __slots__ = ("_clock", "_last", "_last_time", "_lock", "_random")

    def __init__(self, *, clock: _HasNow | None = None, random: Callable[[int], bytes] | None = None) -> None:
        self._clock: _HasNow = clock if clock is not None else SYSTEM_CLOCK
        self._random: Callable[[int], bytes] = random if random is not None else os.urandom
        self._last_time = -1
        self._last = bytearray(_RANDOM_BYTES)
        self._lock = threading.Lock()

    def _refill(self) -> None:
        fresh = self._random(_RANDOM_BYTES)
        if len(fresh) < _RANDOM_BYTES:
            raise ValueError(f"UlidIds random source returned {len(fresh)} bytes, expected {_RANDOM_BYTES}")
        self._last[:] = fresh[:_RANDOM_BYTES]

    def next(self, prefix: str) -> str:
        """A new id. Same (or an earlier) millisecond as the last id: the 80-bit random part is incremented."""
        with self._lock:
            return self._next(prefix)

    def _next(self, prefix: str) -> str:
        now = max(0, math.floor(self._clock.now()))
        if now <= self._last_time:
            i = _RANDOM_BYTES - 1
            while i >= 0 and self._last[i] == 0xFF:
                self._last[i] = 0
                i -= 1
            if i < 0:
                self._refill()  # 2^80 ids in one millisecond: start a new random run
            else:
                self._last[i] += 1
        else:
            self._last_time = now
            self._refill()
        return f"{prefix}_{_encode_time(max(now, self._last_time))}{_encode_random(self._last)}"


def _encode_time(ms: int) -> str:
    out: list[str] = []
    for _ in range(10):
        out.append(_CROCKFORD[ms % 32])
        ms //= 32
    return "".join(reversed(out))


def _encode_random(data: bytearray) -> str:
    n = int.from_bytes(data, "big")
    return "".join(_CROCKFORD[(n >> shift) & 31] for shift in range(75, -1, -5))


DEFAULT_IDS: Final = UlidIds()
"""The process-wide generator behind ``new_id`` and every scope that sets no ``ids``. Internal to core."""


def new_id(prefix: str) -> str:
    """A new ``<prefix>_<ulid>`` id, e.g. ``new_id("trj")``."""
    return DEFAULT_IDS.next(prefix)
