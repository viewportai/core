import { describe, expect, it } from "vitest";
import { formatRange, inRange, rangeIssues } from "../src/range.js";

describe("inRange", () => {
  it("treats a number as exactly N", () => {
    expect(inRange(2, 2)).toBe(true);
    expect(inRange(3, 2)).toBe(false);
  });

  it("treats min and max as inclusive and either as optional", () => {
    expect([0, 1, 3, 4].map((n) => inRange(n, { min: 1, max: 3 }))).toEqual([false, true, true, false]);
    expect(inRange(100, { min: 1 })).toBe(true);
    expect(inRange(0, { max: 0 })).toBe(true);
    expect(inRange(7, {})).toBe(true);
  });
});

describe("formatRange", () => {
  it("describes each shape", () => {
    expect(formatRange(2)).toBe("exactly 2");
    expect(formatRange({ min: 1, max: 3 })).toBe("1..3");
    expect(formatRange({ min: 1 })).toBe(">= 1");
    expect(formatRange({ max: 3 })).toBe("<= 3");
    expect(formatRange({})).toBe("any");
  });
});

describe("rangeIssues", () => {
  it("accepts non-negative integers and well-ordered bounds", () => {
    expect(rangeIssues(0)).toEqual([]);
    expect(rangeIssues({ min: 1, max: 1 })).toEqual([]);
    expect(rangeIssues({ max: 5 })).toEqual([]);
  });

  it("rejects negative, fractional and non-numeric counts", () => {
    expect(rangeIssues(-1)).toEqual([{ path: "", code: "minimum", message: "expected >= 0" }]);
    expect(rangeIssues(1.5, "expect.model_calls")).toEqual([
      { path: "expect.model_calls", code: "type", message: "expected integer, got number" },
    ]);
    expect(rangeIssues("2")).toEqual([{ path: "", code: "type", message: "expected integer or object, got string" }]);
    expect(rangeIssues([1])).toEqual([{ path: "", code: "type", message: "expected integer or object, got array" }]);
  });

  it("checks each bound and points at it", () => {
    expect(rangeIssues({ min: -1, max: "3" }, "calls")).toEqual([
      { path: "calls.min", code: "minimum", message: "expected >= 0" },
      { path: "calls.max", code: "type", message: "expected integer, got string" },
    ]);
  });

  it("requires at least one key and suggests the closest one for typos", () => {
    expect(rangeIssues({})).toEqual([{ path: "", code: "min_properties", message: "expected at least 1 key" }]);
    expect(rangeIssues({ mni: 1, between: 2 })).toEqual([
      { path: "mni", code: "unknown_key", message: "unknown key", suggestion: "min" },
      { path: "between", code: "unknown_key", message: "unknown key" },
    ]);
  });

  it("requires min <= max, only once the bounds themselves are valid", () => {
    expect(rangeIssues({ min: 3, max: 1 }, "len")).toEqual([{ path: "len", code: "range_order", message: "min must be <= max" }]);
    expect(rangeIssues({ min: 3, max: -1 })).toEqual([{ path: "max", code: "minimum", message: "expected >= 0" }]);
  });
});
