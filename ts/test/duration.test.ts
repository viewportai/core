import { describe, expect, it } from "vitest";
import { formatDuration, parseDuration } from "../src/duration.js";
import { SpecError } from "../src/errors.js";

describe("parseDuration", () => {
  it.each([
    ["0ms", 0],
    ["500ms", 500],
    ["30s", 30_000],
    ["5m", 300_000],
    ["4h", 14_400_000],
    ["7d", 604_800_000],
  ])("reads %s as %d ms", (text, ms) => {
    expect(parseDuration(text)).toBe(ms);
  });

  it.each(["", "5", "1.5s", "-1s", "05s", "5 s", "5S", "5w", "ms", "1e3ms"])("rejects %j", (text) => {
    expect(() => parseDuration(text)).toThrow(SpecError);
  });

  it("rejects durations beyond 2^53 - 1 milliseconds", () => {
    expect(parseDuration("104249991d")).toBe(104249991 * 86_400_000);
    expect(() => parseDuration("104249992d")).toThrow(SpecError);
  });

  it("rejects non-strings that slip past the type checker", () => {
    expect(() => parseDuration(30 as unknown as string)).toThrow(/got 30$/);
  });

  it("reports where the bad duration is, with code core.duration_invalid", () => {
    try {
      parseDuration("soon", { at: "rules[2].timeout", file: "policy.yaml" });
      expect.unreachable();
    } catch (err) {
      const e = err as SpecError;
      expect(e.code).toBe("core.duration_invalid");
      expect(e.issues).toEqual([
        {
          path: "rules[2].timeout",
          code: "duration_invalid",
          message: 'expected a duration like 500ms, 30s, 5m, 4h or 7d, got "soon"',
          file: "policy.yaml",
        },
      ]);
    }
  });

  it("omits file when not given", () => {
    try {
      parseDuration("x");
      expect.unreachable();
    } catch (err) {
      expect((err as SpecError).issues[0]).not.toHaveProperty("file");
      expect((err as SpecError).issues[0]?.path).toBe("");
    }
  });
});

describe("formatDuration", () => {
  it("uses the largest exact unit", () => {
    expect([0, 1500, 1000, 90_000, 5_400_000, 3_600_000, 86_400_000, 90_000_000].map(formatDuration)).toEqual([
      "0ms",
      "1500ms",
      "1s",
      "90s",
      "90m",
      "1h",
      "1d",
      "25h",
    ]);
  });

  it("round-trips through parseDuration", () => {
    for (const text of ["250ms", "45s", "15m", "36h", "2d"]) expect(formatDuration(parseDuration(text))).toBe(text);
  });

  it("prints fractional milliseconds as milliseconds", () => {
    expect(formatDuration(1.5)).toBe("1.5ms");
  });
});
