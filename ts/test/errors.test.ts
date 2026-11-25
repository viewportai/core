import { describe, expect, it, vi } from "vitest";
import { formatIssue, SpecError, type SpecIssue, ViewportError } from "../src/errors.js";

/** A second, independent copy of the errors module, as when a process loads two copies of core. */
async function secondCopy(): Promise<typeof import("../src/errors.js")> {
  vi.resetModules();
  const copy = await import("../src/errors.js");
  expect(copy.ViewportError).not.toBe(ViewportError);
  return copy;
}

describe("ViewportError", () => {
  it("carries a stable code, a docs URL and optional details", () => {
    const err = new ViewportError("core.thing_broke", "the thing broke", { details: { thing: 1 } });
    expect(err).toBeInstanceOf(Error);
    expect(err.code).toBe("core.thing_broke");
    expect(err.message).toBe("the thing broke");
    expect(err.details).toEqual({ thing: 1 });
    expect(err.docsUrl).toBe("https://docs.getviewport.com/errors/core.thing_broke");
    expect(err.name).toBe("ViewportError");
  });

  it("wraps a cause and leaves details and cause unset when not given", () => {
    const cause = new TypeError("root");
    expect(new ViewportError("core.x", "wrapped", { cause }).cause).toBe(cause);
    const bare = new ViewportError("core.x", "bare");
    expect("cause" in bare).toBe(false);
    expect(bare.details).toBeUndefined();
  });

  it("names subclasses after themselves and keeps prototype instanceof for them", () => {
    class CaseLoadError extends ViewportError {}
    const err = new CaseLoadError("evals.case_invalid", "bad case");
    expect(err.name).toBe("CaseLoadError");
    expect(err).toBeInstanceOf(CaseLoadError);
    expect(err).toBeInstanceOf(ViewportError);
    expect(new ViewportError("core.x", "plain")).not.toBeInstanceOf(CaseLoadError);
  });

  it("is not matched by values that are not branded errors", () => {
    for (const v of [null, undefined, "core.x", 42, {}, new Error("plain")]) expect(v instanceof ViewportError).toBe(false);
    expect(new Error("plain") instanceof SpecError).toBe(false);
  });

  it("keeps the brand out of enumerable keys and JSON", () => {
    const err = new ViewportError("core.x", "m");
    expect(Object.keys(err)).not.toContain(Symbol.for("viewportai.error").toString());
    expect(Object.getOwnPropertySymbols(err).map((s) => Object.getOwnPropertyDescriptor(err, s)?.enumerable)).toEqual([false]);
  });
});

describe("instanceof across two copies of core", () => {
  it("recognizes errors made by the other copy, in both directions", async () => {
    const other = await secondCopy();
    const theirs = new other.ViewportError("core.x", "from the other copy");
    const theirSpec = new other.SpecError([{ path: "a", code: "type", message: "bad" }]);
    expect(theirs).toBeInstanceOf(ViewportError);
    expect(theirSpec).toBeInstanceOf(ViewportError);
    expect(theirSpec).toBeInstanceOf(SpecError);
    expect(theirs).not.toBeInstanceOf(SpecError);
    expect(new SpecError([])).toBeInstanceOf(other.SpecError);
    expect(new ViewportError("core.x", "mine")).toBeInstanceOf(other.ViewportError);
  });

  it("recognizes package subclasses from the other copy as core errors", async () => {
    const other = await secondCopy();
    class ActionDenied extends other.SpecError {}
    const err = new ActionDenied([{ path: "", code: "denied", message: "no" }], { code: "hitl.action_denied" });
    expect(err).toBeInstanceOf(SpecError);
    expect(err).toBeInstanceOf(ViewportError);
    expect(err.code).toBe("hitl.action_denied");
  });
});

describe("SpecError", () => {
  const issue: SpecIssue = { path: "expect.tools.not_caled", code: "unknown_key", message: "unknown key", suggestion: "not_called" };

  it("defaults to core.spec_invalid and uses a single issue as the whole message", () => {
    const err = new SpecError([issue]);
    expect(err.code).toBe("core.spec_invalid");
    expect(err.issues).toEqual([issue]);
    expect(err.message).toBe('expect.tools.not_caled: unknown key. Did you mean "not_called"?');
    expect(err.name).toBe("SpecError");
  });

  it("lists several issues under a counted heading naming the subject", () => {
    const err = new SpecError(
      [
        { path: "a", code: "type", message: "expected string, got number" },
        { path: "", code: "required", message: "missing" },
      ],
      { code: "evals.case_invalid", subject: "evals/refund.yaml" },
    );
    expect(err.code).toBe("evals.case_invalid");
    expect(err.message).toBe(
      ["evals/refund.yaml is invalid (2 issues)", "  a: expected string, got number", "  (root): missing"].join("\n"),
    );
  });

  it("uses a heading for one issue when a subject is given, and 'document' when it is not", () => {
    expect(new SpecError([issue], { subject: "matcher" }).message).toBe(
      'matcher is invalid (1 issue)\n  expect.tools.not_caled: unknown key. Did you mean "not_called"?',
    );
    expect(new SpecError([]).message).toBe("document is invalid (0 issues)");
  });

  it("passes cause and details through to ViewportError", () => {
    const cause = new Error("parse");
    const err = new SpecError([issue], { cause, details: { n: 1 } });
    expect(err.cause).toBe(cause);
    expect(err.details).toEqual({ n: 1 });
  });
});

describe("formatIssue", () => {
  const base = { path: "rules[0].when", code: "type", message: "expected object, got string" };

  it("prefixes file, line and column when present", () => {
    expect(formatIssue({ ...base, file: "policy.yaml", line: 12, column: 5 })).toBe(
      "policy.yaml:12:5 rules[0].when: expected object, got string",
    );
    expect(formatIssue({ ...base, file: "policy.yaml", line: 12 })).toBe("policy.yaml:12 rules[0].when: expected object, got string");
    expect(formatIssue({ ...base, file: "policy.yaml" })).toBe("policy.yaml rules[0].when: expected object, got string");
  });

  it("ignores a line without a file, and writes the root as (root)", () => {
    expect(formatIssue({ ...base, line: 3, column: 1 })).toBe("rules[0].when: expected object, got string");
    expect(formatIssue({ ...base, path: "" })).toBe("(root): expected object, got string");
  });

  it("appends a did-you-mean hint", () => {
    expect(formatIssue({ path: "x.contans", code: "suspicious_key", message: "typo", suggestion: "contains" })).toBe(
      'x.contans: typo. Did you mean "contains"?',
    );
  });
});
