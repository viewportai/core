import { describe, expect, it } from "vitest";
import * as root from "../src/index.js";
import * as matcher from "../src/matcher-entry/index.js";

describe("@viewportai/core/matcher", () => {
  it("exports the same matcher values as the root entry", () => {
    expect(Object.keys(matcher).sort()).toEqual(["MATCHER_OPERATORS", "compileMatcher", "globToRegex", "match", "matchAsync"]);
    for (const [name, value] of Object.entries(matcher)) expect(value).toBe((root as Record<string, unknown>)[name]);
  });
});
