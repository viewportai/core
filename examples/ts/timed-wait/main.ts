// An approval that expires: wait for a human decision, give up after 15 minutes. Every wait goes through
// `clock.sleep`, so a test drives hours of waiting with FakeClock in microseconds, and production passes
// `systemClock` (real timers) with no code change.
// Twin: examples/python/timed_wait/main.py (prints the same lines).
import { type Clock, systemClock } from "@viewportai/core";
import { FakeClock } from "@viewportai/core/testing";

const MIN = 60_000;

// #region wait
/** The decision, or "expired" when `timeoutMs` of the clock's time passes first. The losing timer is cancelled. */
async function awaitApproval(decision: Promise<string>, clock: Clock, timeoutMs: number): Promise<string> {
  const cancel = new AbortController();
  const expiry = clock.sleep(timeoutMs, cancel.signal).then(
    () => "expired",
    () => "cancelled",
  );
  try {
    return await Promise.race([decision, expiry]);
  } finally {
    cancel.abort(); // no timer outlives the wait
  }
}
// #endregion

// #region drive
/** Let pending work arm its timers before the test moves time (FakeClock.pending counts them). */
async function armed(clock: FakeClock, n: number): Promise<void> {
  while (clock.pending < n) await Promise.resolve();
}

// A reviewer who answers after 5 minutes.
let clock = new FakeClock();
let start = clock.now();
let answer = awaitApproval(
  clock.sleep(5 * MIN).then(() => "approved"),
  clock,
  15 * MIN,
);
await armed(clock, 2);
clock.advance(5 * MIN);
console.log(`${await answer} after ${(clock.now() - start) / MIN} min, timers left: ${clock.pending}`);

// A reviewer who never answers.
clock = new FakeClock();
start = clock.now();
answer = awaitApproval(new Promise<string>(() => {}), clock, 15 * MIN);
await armed(clock, 1);
clock.advance(14 * MIN);
await Promise.resolve();
console.log(`still waiting after ${(clock.now() - start) / MIN} min: ${clock.pending === 1}`);
clock.advance(1 * MIN);
console.log(`${await answer} after ${(clock.now() - start) / MIN} min`);
// #endregion

// #region production
// The same function on the real clock: a 20 ms timeout really waits about 20 ms.
const real = await awaitApproval(new Promise<string>(() => {}), systemClock, 20);
console.log(`real clock: ${real}`);
// #endregion
