import { describe, expect, it } from "vitest";
import type { AjvError, AjvValidateFunction } from "../src/ajv-runtime.js";
import { SpecError, type SpecIssue } from "../src/errors.js";
import {
  defineValidator,
  finish,
  issueMessage,
  normalizeAjvErrors,
  parse,
  parseIssuePath,
  schemas,
  validate,
  validators,
} from "../src/schema/index.js";
import { trajectory } from "../src/testing/index.js";
import { loadYaml } from "../src/yaml/index.js";

const short = (issues: readonly SpecIssue[]) =>
  issues.map((i) => `${i.path === "" ? "(root)" : i.path} ${i.code}: ${i.message}${i.suggestion ? ` (${i.suggestion}?)` : ""}`);

function specError(f: () => unknown): SpecError {
  try {
    f();
  } catch (err) {
    expect(err).toBeInstanceOf(SpecError);
    return err as SpecError;
  }
  throw new Error("expected a SpecError");
}

describe("core validators", () => {
  it("cover every core schema", () => {
    expect(Object.keys(validators).sort()).toEqual(["budget/v1", "invariant/v1", "matcher/v1", "range/v1", "tool/v1", "trajectory/v1"]);
    expect(Object.keys(schemas).sort()).toEqual(Object.keys(validators).sort());
    for (const [id, v] of Object.entries(validators)) {
      expect(v.id).toBe(id);
      expect(v.schema.$id).toBe(`https://getviewport.com/schemas/${id}.json`);
    }
  });

  it("accept valid documents", () => {
    expect(validate("trajectory/v1", trajectory().agent("a").tool("t", { args: {} }).build())).toEqual([]);
    expect(validate("trajectory/v1", { events: [{ type: "custom_event", anything: 1 }], extra_field: true })).toEqual([]);
    expect(validate("budget/v1", { tokens: 1000, cost_usd: 0.5 })).toEqual([]);
    expect(validate("range/v1", { min: 1, max: 3 })).toEqual([]);
    expect(validate("tool/v1", { name: "t", input_schema: { type: "object" } })).toEqual([]);
    expect(validate("matcher/v1", { args: { amount: { lte: 100 } } })).toEqual([]);
  });

  it("report one unknown_key issue per key, with a did-you-mean from the schema's properties", () => {
    expect(short(validate("tool/v1", { name: "t", input_schema: {}, descripton: "x", zzz: 1 }))).toEqual([
      "descripton unknown_key: unknown key (description?)",
      "zzz unknown_key: unknown key",
    ]);
  });

  it("point required issues at the missing key", () => {
    expect(short(validate("trajectory/v1", { events: [{ type: "tool_call" }, { type: "model_call", model: "m" }] }))).toEqual([
      "events[0].tool_name required: missing",
    ]);
  });

  it("dispatch on event type and drop the if-wrapper errors", () => {
    const issues = validate("trajectory/v1", { events: [{ type: "approval", decision: "maybe", risk: 101 }] });
    expect(short(issues)).toEqual([
      'events[0].decision enum: expected one of "allow", "deny", "ask"',
      "events[0].risk maximum: expected <= 100",
    ]);
    expect(issues.some((i) => i.code === "if")).toBe(false);
  });

  it("write type, pattern and bound messages", () => {
    expect(
      short(
        validate("trajectory/v1", {
          started_at: "yesterday",
          latency_ms: -1,
          events: [{ type: "model_call", model: 1, usage: { input_tokens: 1.5 } }],
        }),
      ),
    ).toEqual([
      "events[0].model type: expected string, got number",
      "events[0].usage.input_tokens type: expected integer, got number",
      "latency_ms minimum: expected >= 0",
      "started_at pattern: expected to match /^[0-9]{4}-[0-9]{2}-[0-9]{2}T[0-9]{2}:[0-9]{2}:[0-9]{2}(\\.[0-9]+)?(Z|[+-][0-9]{2}:[0-9]{2})$/",
    ]);
    expect(short(validate("trajectory/v1", []))).toEqual(["(root) type: expected object, got array"]);
    expect(short(validate("range/v1", "3"))).toEqual(["(root) type: expected integer or object, got string"]);
  });

  it("sort issues by path, then code, then message, by code point", () => {
    const issues = validate("budget/v1", { tokens: -1, cost_usd: "x", zeta: 1, alpha: 2 });
    expect(issues.map((i) => i.path)).toEqual(["alpha", "cost_usd", "tokens", "zeta"]);
  });

  it("check range order after the schema passes", () => {
    expect(short(validate("range/v1", { min: 3, max: 1 }))).toEqual(["(root) range_order: min must be <= max"]);
    expect(short(validate("range/v1", { min: 3, max: "1" }))).toEqual(["max type: expected integer, got string"]);
    expect(short(validate("range/v1", {}))).toEqual(["(root) min_properties: expected at least 1 key"]);
  });

  it("validate matchers with the matcher compiler, so messages match compileMatcher", () => {
    expect(short(validate("matcher/v1", { equals: 1, contans: 2 }))).toEqual([
      "contans mixed_keys: not an operator; an object that uses operators cannot also list fields (wrap fields in `fields`) (contains?)",
    ]);
    expect(validators["matcher/v1"].is({ gt: 1 })).toBe(true);
    expect(validators["matcher/v1"].is({ gt: "1" })).toBe(false);
  });
});

describe("parse", () => {
  it("returns the value typed when valid", () => {
    const budget = parse("budget/v1", { tokens: 10 });
    expect(budget.tokens).toBe(10);
    expect(parse("matcher/v1", { a: 1 })).toEqual({ a: 1 });
  });

  it("throws a SpecError naming the schema, or the file when known", () => {
    const err = specError(() => parse("budget/v1", { tokens: "many" }));
    expect(err.code).toBe("core.spec_invalid");
    expect(err.message).toBe("budget/v1 is invalid (1 issue)\n  tokens: expected number, got string");
    expect(specError(() => parse("budget/v1", { x: 1 }, { file: "evals/case.yaml" })).message.split("\n")[0]).toBe(
      "evals/case.yaml is invalid (1 issue)",
    );
  });

  it("throws core.matcher_invalid for matchers", () => {
    const err = specError(() => parse("matcher/v1", { gt: "x" }, { at: ["expect", "output"], file: "case.yaml" }));
    expect(err.code).toBe("core.matcher_invalid");
    expect(err.issues).toEqual([{ path: "expect.output.gt", code: "type", message: "expected number, got string", file: "case.yaml" }]);
    expect(err.message.split("\n")[0]).toBe("case.yaml is invalid (1 issue)");
    expect(specError(() => parse("matcher/v1", { gt: "x" })).message.split("\n")[0]).toBe("matcher/v1 is invalid (1 issue)");
  });

  it("rethrows unexpected errors from the matcher compiler", () => {
    const hostile = new Proxy(
      {},
      {
        ownKeys() {
          throw new TypeError("hostile");
        },
      },
    );
    expect(() => validate("matcher/v1", hostile)).toThrow(TypeError);
  });

  it("is() narrows without throwing", () => {
    expect(validators["budget/v1"].is({ tokens: 1 })).toBe(true);
    expect(validators["budget/v1"].is({ tokens: -1 })).toBe(false);
  });
});

describe("issue locations", () => {
  const text = ["name: issue_refund", "input_schema:", "  type: object", "descripton: Refund an order.", "attributes: 7", ""].join("\n");
  const source = loadYaml(text, { file: "tools/refund.yaml" });

  it("adds file, line and column, pointing unknown keys at the key", () => {
    expect(validate("tool/v1", source.value, { source })).toEqual([
      { path: "attributes", code: "type", message: "expected object, got number", file: "tools/refund.yaml", line: 5, column: 13 },
      {
        path: "descripton",
        code: "unknown_key",
        message: "unknown key",
        suggestion: "description",
        file: "tools/refund.yaml",
        line: 4,
        column: 1,
      },
    ]);
  });

  it("falls back to the nearest written ancestor for a missing key", () => {
    const doc = loadYaml("events:\n  - type: tool_call\n    args: {}\n");
    expect(validate("trajectory/v1", doc.value, { source: doc })).toEqual([
      { path: "events[0].tool_name", code: "required", message: "missing", line: 2, column: 5 },
    ]);
  });

  it("locates embedded documents with `at`", () => {
    const doc = loadYaml("expect:\n  budget:\n    tokens: lots\n", { file: "case.yaml" });
    const value = (doc.value as { expect: { budget: unknown } }).expect.budget;
    const issues = validate("budget/v1", value, { at: ["expect", "budget"], source: doc });
    expect(issues).toEqual([
      { path: "expect.budget.tokens", code: "type", message: "expected number, got string", file: "case.yaml", line: 3, column: 13 },
    ]);
  });

  it("uses `file` without a source, and leaves positions out", () => {
    expect(validate("budget/v1", { tokens: "x" }, { file: "b.json" })).toEqual([
      { path: "tokens", code: "type", message: "expected number, got string", file: "b.json" },
    ]);
  });

  it("leaves positions out when nothing on the path was located", () => {
    const issues = finish([{ path: "a.b", code: "type", message: "m" }], { source: { locate: () => undefined } });
    expect(issues).toEqual([{ path: "a.b", code: "type", message: "m" }]);
  });
});

describe("defineValidator", () => {
  type Refund = { order_id: string; amount: number };
  const schema = {
    type: "object",
    additionalProperties: false,
    required: ["order_id", "amount"],
    properties: { order_id: { type: "string" }, amount: { type: "number" } },
  };
  /** A hand-written stand-in for an ajv standalone function: same signature, same error shape. */
  const check: AjvValidateFunction = (data) => {
    const errors: AjvError[] = [];
    const d = data as Record<string, unknown>;
    for (const k of Object.keys(d))
      if (!(k in schema.properties))
        errors.push({
          instancePath: "",
          schemaPath: "#/additionalProperties",
          keyword: "additionalProperties",
          params: { additionalProperty: k },
        });
    if (!("order_id" in d))
      errors.push({ instancePath: "", schemaPath: "#/required", keyword: "required", params: { missingProperty: "order_id" } });
    if ("amount" in d && typeof d.amount !== "number")
      errors.push({ instancePath: "/amount", schemaPath: "#/properties/amount/type", keyword: "type", params: { type: "number" } });
    check.errors = errors.length > 0 ? errors : null;
    return errors.length === 0;
  };
  const refunds = defineValidator<Refund>({
    id: "evals/refund/v1",
    schema,
    check,
    refine: (v) => ((v as Refund).amount > 1000 ? [{ path: "amount", code: "maximum", message: "expected <= 1000" }] : []),
  });

  it("normalizes the check function's errors", () => {
    expect(short(refunds.validate({ amout: 1, amount: "x" }))).toEqual([
      "amount type: expected number, got string",
      "amout unknown_key: unknown key (amount?)",
      "order_id required: missing",
    ]);
  });

  it("runs refine only once the schema passes, with paths relative to the value", () => {
    expect(short(refunds.validate({ order_id: "A", amount: 5000 }, { at: ["refund"] }))).toEqual([
      "refund.amount maximum: expected <= 1000",
    ]);
    expect(refunds.validate({ order_id: "A", amount: 5 })).toEqual([]);
    expect(refunds.validate({ amount: 5000 }).map((i) => i.code)).toEqual(["required"]);
  });

  it("parses, names the schema in errors, and narrows with is()", () => {
    expect(refunds.parse({ order_id: "A", amount: 1 }).amount).toBe(1);
    expect(specError(() => refunds.parse({})).message.split("\n")[0]).toBe("evals/refund/v1 is invalid (1 issue)");
    expect(refunds.is({ order_id: "A", amount: 1 })).toBe(true);
    expect(refunds.is({ order_id: "A", amount: "1" })).toBe(false);
  });

  it("works without refine and with a check that leaves errors unset", () => {
    const bare = defineValidator({ id: "x/v1", schema: {}, check: Object.assign(() => false, { errors: undefined }) });
    expect(bare.validate(1)).toEqual([]);
    expect(defineValidator({ id: "y/v1", schema: {}, check: () => true }).validate(1)).toEqual([]);
  });
});

describe("normalizeAjvErrors", () => {
  const err = (e: Partial<AjvError> & { keyword: string }): AjvError => ({ instancePath: "", schemaPath: "#", params: {}, ...e });

  it("decodes JSON pointers into issue paths, using the value to tell indexes from keys", () => {
    const value = { "a/b": [{ "~k": 1 }], "0": { x: 1 } };
    expect(
      normalizeAjvErrors(
        [
          err({ keyword: "type", instancePath: "/a~1b/0/~0k", params: { type: "string" } }),
          err({ keyword: "type", instancePath: "/0/x", params: { type: "string" } }),
        ],
        value,
        {},
      ).map((i) => i.path),
    ).toEqual(['["a/b"][0]["~k"]', '["0"].x']);
  });

  it("drops duplicates of the same path and code", () => {
    const e = err({ keyword: "minimum", instancePath: "/n", params: { limit: 0 } });
    expect(normalizeAjvErrors([e, e, err({ keyword: "if" })], { n: -1 }, {})).toEqual([
      { path: "n", code: "minimum", message: "expected >= 0" },
    ]);
  });

  it("suggests from the properties of the schema the unknown key was found in", () => {
    const schema = { properties: { inner: { type: "object", additionalProperties: false, properties: { amount: {} } } } };
    const issues = normalizeAjvErrors(
      [
        err({
          keyword: "additionalProperties",
          instancePath: "/inner",
          schemaPath: "#/properties/inner/additionalProperties",
          params: { additionalProperty: "amout" },
        }),
      ],
      { inner: { amout: 1 } },
      schema,
    );
    expect(issues).toEqual([{ path: "inner.amout", code: "unknown_key", message: "unknown key", suggestion: "amount" }]);
    const unresolvable = normalizeAjvErrors(
      [err({ keyword: "additionalProperties", schemaPath: "#/nowhere/additionalProperties", params: { additionalProperty: "k" } })],
      { k: 1 },
      schema,
    );
    expect(unresolvable).toEqual([{ path: "k", code: "unknown_key", message: "unknown key" }]);
  });
});

describe("issueMessage", () => {
  it.each([
    ["type", { type: ["string", "null"] }, 1, "type", "expected string or null, got number"],
    ["enum", { allowedValues: ["a", 1] }, "b", "enum", 'expected one of "a", 1'],
    ["const", { allowedValue: { a: 1 } }, 2, "const", 'expected {"a":1}'],
    ["minimum", { limit: 0 }, -1, "minimum", "expected >= 0"],
    ["maximum", { limit: 1e21 }, 2e21, "maximum", "expected <= 1e+21"],
    ["exclusiveMinimum", { limit: 0 }, 0, "exclusive_minimum", "expected > 0"],
    ["exclusiveMaximum", { limit: 1 }, 1, "exclusive_maximum", "expected < 1"],
    ["minLength", { limit: 1 }, "", "min_length", "expected at least 1 character"],
    ["minLength", { limit: 2 }, "", "min_length", "expected at least 2 characters"],
    ["minItems", { limit: 1 }, [], "min_items", "expected at least 1 item"],
    ["minItems", { limit: 3 }, [], "min_items", "expected at least 3 items"],
    ["minProperties", { limit: 1 }, {}, "min_properties", "expected at least 1 key"],
    ["minProperties", { limit: 2 }, {}, "min_properties", "expected at least 2 keys"],
    ["pattern", { pattern: "^a$" }, "b", "pattern", "expected to match /^a$/"],
    ["maxLength", { limit: 1 }, "ab", "max_length", "failed maxLength"],
  ])("%s", (keyword, params, value, code, message) => {
    expect(issueMessage(keyword, params, value)).toEqual({ code, message });
  });
});

describe("parseIssuePath", () => {
  it("is the inverse of formatPath", () => {
    expect(parseIssuePath("")).toEqual([]);
    expect(parseIssuePath('expect.tools.calls[0]["odd key"][12].x_1')).toEqual(["expect", "tools", "calls", 0, "odd key", 12, "x_1"]);
    expect(parseIssuePath('["a\\"b"]')).toEqual(['a"b']);
    expect(parseIssuePath("[0].a")).toEqual([0, "a"]);
  });

  it("rejects text that is not an issue path", () => {
    expect(() => parseIssuePath("a..b")).toThrow("invalid issue path a..b");
    expect(() => parseIssuePath("a[x]")).toThrow(Error);
  });
});
