import { describe, expect, it, vi } from "vitest";
import { FAKE_EPOCH, FakeClock } from "../src/testing/index.js";
import { isoTimestamp, newId, roundMs, systemClock, UlidIds, wallClock } from "../src/time.js";

const CROCKFORD = /^[0-9A-HJKMNP-TV-Z]{26}$/;

/** A deterministic random source: fills every byte with `byte`. */
const fill = (byte: number) => (b: Uint8Array) => void b.fill(byte);

describe("systemClock", () => {
  it("is epoch milliseconds near Date.now() and never goes backwards", () => {
    const a = systemClock.now();
    const b = systemClock.now();
    expect(Math.abs(a - Date.now())).toBeLessThan(1000);
    expect(b).toBeGreaterThanOrEqual(a);
    expect(Object.isFrozen(systemClock)).toBe(true);
  });
});

describe("isoTimestamp", () => {
  it("writes RFC 3339 UTC with milliseconds, flooring sub-millisecond time", () => {
    expect(isoTimestamp(FAKE_EPOCH)).toBe("2026-01-01T00:00:00.000Z");
    expect(isoTimestamp(FAKE_EPOCH + 123.999)).toBe("2026-01-01T00:00:00.123Z");
    expect(isoTimestamp(0)).toBe("1970-01-01T00:00:00.000Z");
  });
});

describe("roundMs", () => {
  it("rounds to microseconds, half up", () => {
    expect(roundMs(1.2344)).toBe(1.234);
    expect(roundMs(1.2346)).toBe(1.235);
    expect(roundMs(0.0005)).toBe(0.001);
    expect(roundMs(42)).toBe(42);
  });
});

describe("UlidIds", () => {
  it("makes <prefix>_<ULID> ids: 10 time characters then 16 random ones", () => {
    const ids = new UlidIds({ clock: new FakeClock(1469918176385), random: fill(0) });
    // Time part from the ULID spec's example timestamp.
    expect(ids.next("trj")).toBe("trj_01ARYZ6S410000000000000000");
  });

  it("encodes all-ones random bytes as Z", () => {
    const ids = new UlidIds({ clock: new FakeClock(0), random: fill(0xff) });
    expect(ids.next("evt")).toBe("evt_0000000000ZZZZZZZZZZZZZZZZ");
  });

  it("is monotonic within one millisecond by incrementing the random part", () => {
    const ids = new UlidIds({ clock: new FakeClock(FAKE_EPOCH), random: fill(0) });
    const made = [ids.next("evt"), ids.next("evt"), ids.next("evt")];
    expect(made.map((id) => id.slice(-3))).toEqual(["000", "001", "002"]);
    expect([...made].sort()).toEqual(made);
  });

  it("carries the increment across bytes", () => {
    let calls = 0;
    const random = (b: Uint8Array) => {
      calls++;
      b.fill(0);
      b[9] = 0xff;
    };
    const ids = new UlidIds({ clock: new FakeClock(FAKE_EPOCH), random });
    const a = ids.next("x");
    const b = ids.next("x");
    expect(b > a).toBe(true);
    expect(calls).toBe(1);
  });

  it("starts a fresh random run when the 80-bit part overflows", () => {
    let calls = 0;
    const ids = new UlidIds({
      clock: new FakeClock(FAKE_EPOCH),
      random: (b) => {
        calls++;
        b.fill(0xff);
      },
    });
    ids.next("x");
    expect(ids.next("x")).toMatch(/Z{16}$/);
    expect(calls).toBe(2);
  });

  it("draws new randomness each new millisecond", () => {
    let seed = 0;
    const clock = new FakeClock(FAKE_EPOCH);
    const ids = new UlidIds({ clock, random: (b) => void b.fill(++seed) });
    const a = ids.next("x");
    clock.advance(1);
    const b = ids.next("x");
    expect(a.slice(2, 12)).not.toBe(b.slice(2, 12));
    expect(seed).toBe(2);
    expect(b > a).toBe(true);
  });

  it("stays monotonic when the clock goes backwards", () => {
    const clock = new FakeClock(FAKE_EPOCH);
    const ids = new UlidIds({ clock, random: fill(0) });
    const a = ids.next("x");
    clock.set(FAKE_EPOCH - 60_000);
    const b = ids.next("x");
    expect(b.slice(2, 12)).toBe(a.slice(2, 12));
    expect(b > a).toBe(true);
  });

  it("clamps negative and fractional clock readings", () => {
    expect(new UlidIds({ clock: new FakeClock(-5), random: fill(0) }).next("x")).toBe(`x_${"0".repeat(26)}`);
    expect(new UlidIds({ clock: new FakeClock(31.9), random: fill(0) }).next("x").slice(2, 12)).toBe("000000000Z");
  });

  it("uses the system clock and crypto randomness by default", () => {
    const id = new UlidIds().next("apr");
    expect(id).toMatch(/^apr_/);
    expect(id.slice(4)).toMatch(CROCKFORD);
  });
});

describe("newId", () => {
  it("makes unique, sortable ULID ids", () => {
    const made = Array.from({ length: 50 }, () => newId("trj"));
    expect(new Set(made).size).toBe(50);
    expect([...made].sort()).toEqual(made);
    for (const id of made) expect(id.slice(4)).toMatch(CROCKFORD);
  });
});

describe("Clock.sleep", () => {
  it("systemClock.sleep waits on a real timer", async () => {
    const t0 = performance.now();
    await systemClock.sleep(20);
    expect(performance.now() - t0).toBeGreaterThanOrEqual(19);
    await systemClock.sleep(0);
  });

  it("systemClock.sleep rejects with the abort reason, at once when already aborted", async () => {
    const c = new AbortController();
    const p = systemClock.sleep(60_000, c.signal);
    c.abort(new Error("stop"));
    await expect(p).rejects.toThrow("stop");
    await expect(systemClock.sleep(10, AbortSignal.abort("gone"))).rejects.toBe("gone");
    const forever = new AbortController();
    const q = systemClock.sleep(Number.POSITIVE_INFINITY, forever.signal);
    forever.abort("done");
    await expect(q).rejects.toBe("done");
  });

  it("rejects a negative or NaN duration", () => {
    expect(() => systemClock.sleep(-1)).toThrow(RangeError);
    expect(() => systemClock.sleep(Number.NaN)).toThrow(RangeError);
  });

  it("chains past setTimeout's 2^31 - 1 ceiling instead of firing early", async () => {
    vi.useFakeTimers({ toFake: ["setTimeout", "clearTimeout", "performance"] });
    try {
      let done = false;
      void systemClock.sleep(2 ** 31 + 10).then(() => {
        done = true;
      });
      await vi.advanceTimersByTimeAsync(2 ** 31 - 1);
      expect(done).toBe(false);
      await vi.advanceTimersByTimeAsync(20);
      expect(done).toBe(true);
    } finally {
      vi.useRealTimers();
    }
  });
});

describe("FakeClock.sleep", () => {
  it("resolves sleepers when advance reaches them, in due order, ties in start order", async () => {
    const clock = new FakeClock();
    const woke: string[] = [];
    const nap = (ms: number, name: string) => clock.sleep(ms).then(() => woke.push(`${name}@${clock.now() - FAKE_EPOCH}`));
    const all = [nap(30, "c"), nap(10, "a"), nap(20, "b1"), nap(20, "b2"), nap(50, "late")];
    expect(clock.pending).toBe(5);
    clock.advance(9);
    await Promise.resolve();
    expect(woke).toEqual([]);
    clock.advance(21);
    await Promise.all(all.slice(0, 4));
    expect(woke).toEqual(["a@30", "b1@30", "b2@30", "c@30"]);
    expect(clock.pending).toBe(1);
    clock.set(FAKE_EPOCH + 10); // back in time wakes nothing
    expect(clock.pending).toBe(1);
    clock.set(FAKE_EPOCH + 60);
    await all[4];
    expect(woke.at(-1)).toBe("late@60");
  });

  it("sleep(0) resolves at once; Infinity only ends on abort", async () => {
    const clock = new FakeClock();
    await clock.sleep(0);
    const c = new AbortController();
    const p = clock.sleep(Number.POSITIVE_INFINITY, c.signal);
    clock.advance(1e15);
    expect(clock.pending).toBe(1);
    c.abort("stop");
    await expect(p).rejects.toBe("stop");
    expect(clock.pending).toBe(0);
  });

  it("an aborted sleeper is dropped and rejects with the reason; an already aborted one rejects at once", async () => {
    const clock = new FakeClock();
    const c = new AbortController();
    const p = clock.sleep(100, c.signal);
    const other = clock.sleep(100);
    c.abort(new Error("cancelled"));
    await expect(p).rejects.toThrow("cancelled");
    expect(clock.pending).toBe(1);
    clock.advance(100);
    await other;
    await expect(clock.sleep(5, AbortSignal.abort("no"))).rejects.toBe("no");
    expect(clock.pending).toBe(0);
    expect(() => clock.sleep(-1)).toThrow(RangeError);
  });
});

describe("wallClock", () => {
  it("keeps wall time across a system sleep, and never goes back", () => {
    let wall = 1_000;
    let mono = 0;
    const clock = wallClock(
      () => wall,
      () => mono,
    );
    expect(clock.now()).toBe(1_000);
    wall += 3_600_000; // an hour asleep: the wall clock moved, the monotonic counter did not
    mono += 5;
    expect(clock.now()).toBe(3_601_000);
    mono += 10_000; // a monotonic jump alone never runs ahead of the wall by more than 1 ms
    expect(clock.now()).toBe(3_601_001);
    wall -= 60_000; // a wall step back never moves the reading back
    mono += 7;
    expect(clock.now()).toBe(3_601_008);
  });
});
