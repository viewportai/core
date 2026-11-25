import { describe, expect, it } from "vitest";
import { compileMatcher } from "../src/matcher.js";
import { matchers } from "../src/vitest/index.js";

expect.extend(matchers);

describe("toMatchSpec", () => {
  it("passes when the value matches a spec or a compiled matcher", () => {
    expect({ tool_name: "issue_refund", args: { amount: 42.5 } }).toMatchSpec({ args: { amount: { lte: 100 } } });
    expect("R-1001").toMatchSpec(compileMatcher({ regex: "^R-" }));
  });

  it("fails with the matcher's message", () => {
    expect(() => expect({ amount: 500 }).toMatchSpec({ amount: { lte: 100 } })).toThrow(
      "expected value to match the spec:\namount: expected <= 100, got 500",
    );
  });

  it("supports .not", () => {
    expect({ amount: 500 }).not.toMatchSpec({ amount: { lte: 100 } });
    expect(() => expect(1).not.toMatchSpec(1)).toThrow("expected value not to match the spec, but it matched");
  });

  it("treats unknown as not matching", () => {
    expect("text").not.toMatchSpec({ gt: 1 });
  });
});
