import { describe, expect, it } from "vitest";
import { SpecError } from "../src/errors.js";
import { parseInvariants } from "../src/invariants/index.js";
import { loadYaml } from "../src/yaml/index.js";

const issuesOf = (raw: unknown) => {
  try {
    parseInvariants(raw);
  } catch (e) {
    expect(e).toBeInstanceOf(SpecError);
    return (e as SpecError).issues.map((i) => `${i.path} ${i.code}`);
  }
  return [];
};

describe("parseInvariants", () => {
  it("normalizes every operator: defaults, durations in ms, correlation pairs", () => {
    const [after, limit, followed, never, notAfter] = parseInvariants([
      {
        name: "approval before send",
        each: { tool: "send_*" },
        after: { approval: { tool: "send_*", status: ["approved"] } },
        same: "$.call_id",
      },
      { name: "one charge", each: { tool: "charge" }, limit: { max: 1, by: "$.args.booking", per: "24h" }, scope: "tenant", effect: "ask" },
      {
        name: "receipt",
        each: { tool: "charge", ok: true },
        followed_by: { tool: "send_receipt", within: "5m" },
        same: { "$.args.id": "$.args.charge_id" },
      },
      { name: "never delete", never: { tool: "delete", args: { hard: true } } },
      {
        name: "no charge after cancel",
        each: { tool: "charge" },
        not_after: { event: "cancelled", where: { reason: { exists: true } } },
        same: ["$.args.booking"],
      },
    ]);
    expect(after).toMatchObject({
      kind: "after",
      scope: "thread",
      effect: "deny",
      same: [{ guarded: "$.call_id", other: "$.call_id" }],
      warnings: [],
    });
    expect(limit).toMatchObject({
      kind: "limit",
      limit: { max: 1, by: "$.args.booking", perMs: 86_400_000 },
      scope: "tenant",
      effect: "ask",
    });
    expect(limit?.target).toBeUndefined();
    expect(followed).toMatchObject({
      kind: "followed_by",
      target: { tool: "send_receipt" },
      withinMs: 300_000,
      same: [{ guarded: "$.args.id", other: "$.args.charge_id" }],
    });
    expect(followed?.target).not.toHaveProperty("within");
    expect(never).toMatchObject({ kind: "never", target: { tool: "delete" }, same: [] });
    expect(never?.each).toBeUndefined();
    expect(notAfter?.same).toEqual([{ guarded: "$.args.booking", other: "$.args.booking" }]);
  });

  it("warns, never fails, when after or not_after has no same", () => {
    const [inv] = parseInvariants([{ name: "x", each: { tool: "a" }, after: { tool: "b" } }], { at: ["invariants"] });
    expect(inv?.warnings.map((w) => [w.path, w.code])).toEqual([["invariants[0]", "invariant.uncorrelated"]]);
  });

  it("reports every problem at once, with file and position from a YAML document", () => {
    const text = "invariants:\n  - name: x\n    never: { tool: '[z-a]' }\n  - name: y\n    each: { tool: a }\n    limit: { max: 1.5 }\n";
    const doc = loadYaml(text);
    let err: unknown;
    try {
      parseInvariants((doc.value as { invariants: unknown }).invariants, {
        at: ["invariants"],
        file: "policy.yaml",
        locate: (p) => doc.locate(p),
      });
    } catch (e) {
      err = e;
    }
    const issues = (err as SpecError).issues;
    expect(issues.map((i) => [i.path, i.code, i.file, i.line])).toEqual([
      ["invariants[0].never.tool", "glob_invalid", "policy.yaml", 3],
      ["invariants[1].limit.max", "type", "policy.yaml", 6],
    ]);
  });

  it("rejects judge inside selectors (invariants must decide without a model) and bad shapes", () => {
    expect(issuesOf([{ name: "x", never: { tool: "a", args: { judge: { rubric: "r" } } } }])).toEqual([
      "[0].never.args.judge operator_not_allowed",
    ]);
    expect(issuesOf({ name: "x" })).toEqual([" type"]);
    expect(issuesOf([1])).toEqual(["[0] type"]);
    expect(issuesOf([{ name: "", never: 1 }])).toEqual(["[0].name required", "[0].never type"]);
    expect(issuesOf([{ name: "x", never: { nothing: 1 } }])).toEqual(["[0].never selector_invalid"]);
    expect(issuesOf([{ name: "x", never: { tool: "a" }, same: "$.id", each: { tool: "b" } }])).toEqual([
      "[0].each unexpected",
      "[0].same unexpected",
    ]);
    expect(issuesOf([{ name: "x", each: { tool: "a" }, limit: { max: 1, sum: "x", extra: 1 } }])).toEqual([
      "[0].limit.extra unknown_key",
      "[0].limit.sum path_invalid",
    ]);
    expect(issuesOf([{ name: "x", each: { tool: "a" }, followed_by: { tool: "b", within: "soon" }, same: {} }])).toEqual([
      "[0].followed_by.within duration_invalid",
      "[0].same type",
    ]);
    expect(issuesOf([{ name: "x", each: { event: "" }, after: { approval: 1 }, effect: "maybe" }])).toEqual([
      "[0].each.event type",
      "[0].after.approval type",
      "[0].effect enum",
    ]);
  });
});

describe("invariant/v1 schema", () => {
  it("rejects what parseInvariants rejects structurally: never with each, operators without each, same on limit or never, a fractional count", async () => {
    const { validate } = await import("../src/schema/index.js");
    for (const doc of [
      { name: "x", never: { tool: "a" }, each: { tool: "b" } },
      { name: "x", after: { tool: "a" } },
      { name: "x", each: { tool: "a" }, limit: { max: 1 }, same: "$.id" },
      { name: "x", never: { tool: "a" }, same: "$.id" },
      { name: "x", each: { tool: "a" }, limit: { max: 1.5 } },
    ])
      expect(validate("invariant/v1", doc), JSON.stringify(doc)).not.toEqual([]);
    expect(validate("invariant/v1", { name: "x", each: { tool: "a" }, limit: { max: 1.5, sum: "$.args.amount" } })).toEqual([]);
  });
});
