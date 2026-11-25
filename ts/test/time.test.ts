import { describe, expect, it } from "vitest";
import { FAKE_EPOCH, FakeClock } from "../src/testing/index.js";
import { isoTimestamp, newId, roundMs, systemClock, UlidIds } from "../src/time.js";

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
