"""An approval that expires: wait for a human decision, give up after 15 minutes. Every wait goes through
``clock.sleep``, so a test drives hours of waiting with FakeClock in microseconds, and production passes
``SYSTEM_CLOCK`` (real timers) with no code change.

Twin: examples/ts/timed-wait/main.ts (prints the same lines).
"""

from __future__ import annotations

import asyncio
from collections.abc import Awaitable

from viewportai.core import SYSTEM_CLOCK, Clock
from viewportai.core.testing import FakeClock

MIN = 60_000


# region wait
async def await_approval(decision: Awaitable[str], clock: Clock, timeout_ms: float) -> str:
    """The decision, or "expired" when ``timeout_ms`` of the clock's time passes first. The loser is cancelled."""
    answer = asyncio.ensure_future(decision)
    expiry = asyncio.ensure_future(clock.sleep(timeout_ms))
    done, pending = await asyncio.wait({answer, expiry}, return_when=asyncio.FIRST_COMPLETED)
    for task in pending:
        task.cancel()  # no timer outlives the wait
    await asyncio.gather(*pending, return_exceptions=True)
    return answer.result() if answer in done else "expired"


# endregion


# region drive
async def armed(clock: FakeClock, n: int) -> None:
    """Let pending work arm its timers before the test moves time (FakeClock.pending counts them)."""
    while clock.pending < n:  # noqa: ASYNC110 - yields so other tasks run and arm their sleeps; no event to await
        await asyncio.sleep(0)


async def reviewer(clock: FakeClock, after_ms: float) -> str:
    await clock.sleep(after_ms)
    return "approved"


async def drive() -> None:
    # A reviewer who answers after 5 minutes.
    clock = FakeClock()
    start = clock.now()
    answer = asyncio.ensure_future(await_approval(reviewer(clock, 5 * MIN), clock, 15 * MIN))
    await armed(clock, 2)
    clock.advance(5 * MIN)
    result = await answer
    print(f"{result} after {(clock.now() - start) / MIN:g} min, timers left: {clock.pending}")

    # A reviewer who never answers.
    clock = FakeClock()
    start = clock.now()
    never: asyncio.Future[str] = asyncio.get_running_loop().create_future()
    answer = asyncio.ensure_future(await_approval(never, clock, 15 * MIN))
    await armed(clock, 1)
    clock.advance(14 * MIN)
    await asyncio.sleep(0)
    print(f"still waiting after {(clock.now() - start) / MIN:g} min: {str(clock.pending == 1).lower()}")
    clock.advance(1 * MIN)
    print(f"{await answer} after {(clock.now() - start) / MIN:g} min")


# endregion


async def main() -> None:
    await drive()
    # region production
    # The same function on the real clock: a 20 ms timeout really waits about 20 ms.
    never: asyncio.Future[str] = asyncio.get_running_loop().create_future()
    real = await await_approval(never, SYSTEM_CLOCK, 20)
    print(f"real clock: {real}")
    # endregion


asyncio.run(main())
