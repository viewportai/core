import { describe, expect, it } from "vitest";
import { didYouMean, editDistance } from "../src/suggest.js";

describe("editDistance", () => {
  it("counts insertions, deletions and substitutions", () => {
    expect(editDistance("", "")).toBe(0);
    expect(editDistance("", "abc")).toBe(3);
    expect(editDistance("abc", "")).toBe(3);
    expect(editDistance("kitten", "sitting")).toBe(3);
  });

  it("counts an adjacent transposition as one edit", () => {
    expect(editDistance("contians", "contains")).toBe(1);
    expect(editDistance("ab", "ba")).toBe(1);
  });

  it("measures by code point", () => {
    expect(editDistance("\u{1F600}a", "\u{1F601}a")).toBe(1);
    expect(editDistance("\u{1F600}", "")).toBe(1);
  });
});

describe("didYouMean", () => {
  const ops = ["contains", "not_contains", "starts_with", "equals", "exists"];

  it("suggests the closest candidate within reach", () => {
    expect(didYouMean("contans", ops)).toBe("contains");
    expect(didYouMean("equls", ops)).toBe("equals");
    expect(didYouMean("not_called", ["not_called", "called"])).toBe("not_called");
  });

  it("allows at most 2 edits, and fewer than half the key's length", () => {
    expect(didYouMean("exsts", ops)).toBe("exists");
    expect(didYouMean("exzzs", ops)).toBeUndefined(); // 3 edits from "exists"
    expect(didYouMean("mx", ["max", "min"])).toBeUndefined(); // 2 letters: limit 0
    expect(didYouMean("mn", ["min"])).toBeUndefined();
    expect(didYouMean("mni", ["max", "min"])).toBe("min"); // 3 letters: limit 1
    expect(didYouMean("zzz", ["max", "min"])).toBeUndefined();
  });

  it("breaks ties by sort order so the answer is stable", () => {
    expect(didYouMean("cat", ["cot", "bat"])).toBe("bat");
    expect(didYouMean("cat", new Set(["bat", "cot"]))).toBe("bat");
  });
});
