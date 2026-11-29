from __future__ import annotations

import math
import re
from collections.abc import Callable
from itertools import pairwise

import pytest

from viewportai.core._time import SYSTEM_CLOCK, Clock, IdGenerator, UlidIds, iso_timestamp, new_id, round_ms

ULID = re.compile(r"[0-9A-HJKMNP-TV-Z]{26}")


class StepClock:
    def __init__(self, *times: float) -> None:
        self.times = list(times)

    def now(self) -> float:
        return self.times.pop(0) if len(self.times) > 1 else self.times[0]


def fixed_random(hex_bytes: str) -> Callable[[int], bytes]:
    data = bytes.fromhex(hex_bytes)

    def rnd(n: int) -> bytes:
        return data[:n]

    return rnd


class TestIsoTimestamp:
    @pytest.mark.parametrize(
        ("ms", "expected"),
        [
            (0, "1970-01-01T00:00:00.000Z"),
            (1767225600000, "2026-01-01T00:00:00.000Z"),
            (1767225600123.999, "2026-01-01T00:00:00.123Z"),
            (-1, "1969-12-31T23:59:59.999Z"),
            (-0.5, "1969-12-31T23:59:59.999Z"),
            (253402300799999, "9999-12-31T23:59:59.999Z"),
            (-62135596800000, "0001-01-01T00:00:00.000Z"),
        ],
    )
    def test_matches_to_iso_string(self, ms: float, expected: str) -> None:
        assert iso_timestamp(ms) == expected

    @pytest.mark.parametrize("ms", [math.nan, math.inf, -math.inf, 253402300800000, -62135596800001])
    def test_rejects_unrepresentable(self, ms: float) -> None:
        with pytest.raises(ValueError, match=r"ms|finite"):
            iso_timestamp(ms)


class TestRoundMs:
    @pytest.mark.parametrize(
        ("ms", "expected"),
        [
            (12, 12),
            (1.2344, 1.234),
            (0.0015, 0.002),
            (-0.0015, -0.001),
            (1.0005, 1.001),  # 1000.5 in doubles: a tie, rounded up
            (0.49999999999999994 / 1000, 0),
            (math.inf, math.inf),
        ],
    )
    def test_half_up(self, ms: float, expected: float) -> None:
        assert round_ms(ms) == expected

    def test_nan_passes_through(self) -> None:
        assert math.isnan(round_ms(math.nan))


class TestSystemClock:
    def test_is_a_clock_near_wall_time_and_monotonic(self) -> None:
        import time

        assert isinstance(SYSTEM_CLOCK, Clock)
        a = SYSTEM_CLOCK.now()
        b = SYSTEM_CLOCK.now()
        assert b >= a
        assert abs(a - time.time() * 1000) < 1000
        assert repr(SYSTEM_CLOCK) == "SYSTEM_CLOCK"


class TestUlidIds:
    def test_encoding_is_fixed(self) -> None:
        ids = UlidIds(clock=StepClock(1767225600000), random=fixed_random("00" * 9 + "01"))
        assert ids.next("evt") == "evt_01KDVDNA000000000000000001"

    def test_same_millisecond_increments_with_carry(self) -> None:
        ids = UlidIds(clock=StepClock(5, 5, 5.9), random=fixed_random("00" * 8 + "fffe"))
        a, b, c = (ids.next("x") for _ in range(3))
        assert a == "x_00000000050000000000001ZZY"
        assert b == "x_00000000050000000000001ZZZ"
        assert c == "x_00000000050000000000002000"
        assert a < b < c

    def test_overflow_starts_a_new_random_run(self) -> None:
        calls: list[int] = []

        def rnd(n: int) -> bytes:
            calls.append(n)
            return b"\xff" * n if len(calls) == 1 else b"\x00" * n

        ids = UlidIds(clock=StepClock(7), random=rnd)
        ids.next("x")
        assert ids.next("x").endswith("0" * 16)
        assert calls == [10, 10]

    def test_clock_going_backwards_keeps_order(self) -> None:
        ids = UlidIds(clock=StepClock(100, 50), random=fixed_random("00" * 10))
        a, b = ids.next("e"), ids.next("e")
        assert a < b
        assert a[2:12] == b[2:12]

    def test_negative_time_clamps_to_zero(self) -> None:
        ids = UlidIds(clock=StepClock(-5), random=fixed_random("00" * 10))
        assert ids.next("e") == "e_" + "0" * 26

    def test_short_random_source_is_an_error(self) -> None:
        with pytest.raises(ValueError, match="returned 3 bytes"):
            UlidIds(random=lambda n: b"abc").next("e")

    def test_defaults_are_random_and_sorted(self) -> None:
        ids = UlidIds()
        assert isinstance(ids, IdGenerator)
        made = [ids.next("evt") for _ in range(50)]
        assert all(ULID.fullmatch(m[4:]) for m in made)
        assert all(x < y for x, y in pairwise(made))

    def test_new_id(self) -> None:
        a = new_id("trj")
        assert a.startswith("trj_")
        assert ULID.fullmatch(a[4:])
        assert new_id("trj") != a


# ---------------------------------------------------------------- Clock.sleep


async def test_system_clock_sleep_waits_on_a_real_timer_and_cancels_with_its_task() -> None:
    import asyncio
    import math
    import time as _t

    from viewportai.core import SYSTEM_CLOCK

    t0 = _t.perf_counter()
    await SYSTEM_CLOCK.sleep(20)
    assert (_t.perf_counter() - t0) * 1000 >= 19
    await SYSTEM_CLOCK.sleep(0)
    for ms in (60_000, math.inf):
        task = asyncio.ensure_future(SYSTEM_CLOCK.sleep(ms))
        await asyncio.sleep(0)
        task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await task
    for bad in (-1, math.nan):
        with pytest.raises(ValueError, match="non-negative"):
            await SYSTEM_CLOCK.sleep(bad)


async def test_fake_clock_wakes_sleepers_in_due_order_ties_in_start_order() -> None:
    import asyncio

    from viewportai.core.testing import FAKE_EPOCH, FakeClock

    clock = FakeClock()
    woke: list[str] = []

    async def nap(ms: float, name: str) -> None:
        await clock.sleep(ms)
        woke.append(f"{name}@{clock.now() - FAKE_EPOCH:g}")

    tasks = [
        asyncio.ensure_future(nap(ms, n)) for ms, n in ((30, "c"), (10, "a"), (20, "b1"), (20, "b2"), (50, "late"))
    ]
    await asyncio.sleep(0)
    assert clock.pending == 5
    clock.advance(9)
    await asyncio.sleep(0)
    assert woke == []
    clock.advance(21)
    await asyncio.gather(*tasks[:4])
    assert woke == ["a@30", "b1@30", "b2@30", "c@30"]
    clock.set(FAKE_EPOCH + 10)  # back in time wakes nothing
    assert clock.pending == 1
    clock.set(FAKE_EPOCH + 60)
    await tasks[4]
    assert woke[-1] == "late@60"


async def test_fake_clock_sleep_zero_returns_and_cancelled_sleepers_are_dropped() -> None:
    import asyncio
    import math

    from viewportai.core.testing import FakeClock

    clock = FakeClock()
    await clock.sleep(0)
    forever = asyncio.ensure_future(clock.sleep(math.inf))
    other = asyncio.ensure_future(clock.sleep(100))
    await asyncio.sleep(0)
    clock.advance(1e15)
    await other
    assert clock.pending == 1
    forever.cancel()
    with pytest.raises(asyncio.CancelledError):
        await forever
    assert clock.pending == 0
    with pytest.raises(ValueError, match="non-negative"):
        await clock.sleep(-1)


def test_system_clock_keeps_wall_time_across_a_system_sleep() -> None:
    from viewportai.core._time import _SystemClock  # pyright: ignore[reportPrivateUsage]

    wall = [1_000.0]
    mono = [0.0]
    clock = _SystemClock(lambda: wall[0], lambda: mono[0])
    assert clock.now() == 1_000
    wall[0] += 3_600_000  # an hour asleep: the wall clock moved, the monotonic counter did not
    mono[0] += 5
    assert clock.now() == 3_601_000
    mono[0] += 10_000  # a monotonic jump alone never runs ahead of the wall by more than 1 ms
    assert clock.now() == 3_601_001
    wall[0] -= 60_000  # a wall step back never moves the reading back
    mono[0] += 7
    assert clock.now() == 3_601_008


def test_system_clock_never_goes_backwards_across_threads() -> None:
    import threading

    from viewportai.core._time import _SystemClock  # pyright: ignore[reportPrivateUsage]

    paused = threading.Event()
    resume = threading.Event()
    walls = iter([1_000.0, 1_001.0])

    def wall() -> float:
        value = next(walls)
        if value == 1_000.0:  # the first reader stops halfway through now()
            paused.set()
            resume.wait(2)
        return value

    clock = _SystemClock(wall, lambda: 0.0)
    out: dict[str, float] = {}
    first = threading.Thread(target=lambda: out.__setitem__("first", clock.now()))
    first.start()
    paused.wait(2)
    second = threading.Thread(target=lambda: out.__setitem__("second", clock.now()))
    second.start()
    second.join(0.2)
    waited = second.is_alive()  # readings are serialized: the second waits while the first is inside now()
    resume.set()
    first.join(2)
    second.join(2)
    assert waited
    assert out["second"] >= out["first"]
