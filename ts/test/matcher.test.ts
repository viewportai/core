import { describe, expect, it, vi } from "vitest";
import { SpecError, type SpecIssue, ViewportError } from "../src/errors.js";
import {
  type CompileOptions,
  compileMatcher,
  globToRegex,
  type Judge,
  type JudgeRequest,
  MATCHER_OPERATORS,
  type Matcher,
  type MatchStatus,
  match,
  matchAsync,
} from "../src/matcher.js";

/** Failures as `path operator status: message` lines. */
const failures = (spec: Matcher, value: unknown): string[] =>
  match(spec, value).failures.map((f) => `${f.path === "" ? "(root)" : f.path} ${f.operator} ${f.status}: ${f.message}`);

const status = (spec: Matcher, value: unknown): MatchStatus => match(spec, value).status;

/** The issues compileMatcher reports for `spec`. */
function issues(spec: unknown, options?: CompileOptions): SpecIssue[] {
  try {
    compileMatcher(spec, options);
  } catch (err) {
    expect(err).toBeInstanceOf(SpecError);
    expect((err as SpecError).code).toBe("core.matcher_invalid");
    return [...(err as SpecError).issues];
  }
  throw new Error("expected compileMatcher to throw");
}

/** Run `f` and return the ViewportError it throws or rejects with. */
async function thrown(f: () => unknown): Promise<ViewportError> {
  try {
    await f();
  } catch (err) {
    expect(err).toBeInstanceOf(ViewportError);
    return err as ViewportError;
  }
  throw new Error("expected a throw");
}

describe("literals and arrays", () => {
  it("matches literals by deep equality: 1 equals 1.0, booleans never equal numbers", () => {
    expect(status(1, 1.0)).toBe("pass");
    expect(status(null, null)).toBe("pass");
    expect(failures(true, 1)).toEqual(["(root) equals fail: expected true, got 1"]);
    expect(failures("refund", "Refund")).toEqual(['(root) equals fail: expected "refund", got "Refund"']);
  });

  it("matches arrays element by element, with the same length", () => {
    expect(status([1, { id: "a" }], [1, { id: "a", extra: true }])).toBe("pass");
    expect(failures([1, 2], [1, 3])).toEqual(["[1] equals fail: expected 2, got 3"]);
    expect(failures([1], [1, 2])).toEqual(["(root) array fail: expected 1 item, got 2"]);
    expect(failures([1, 2], [])).toEqual(["(root) array fail: expected 2 items, got 0"]);
  });

  it("cannot decide an array pattern against a non-array", () => {
    expect(failures([1], { 0: 1 })).toEqual(['(root) array unknown: expected an array, got {"0":1}']);
  });
});

describe("field patterns", () => {
  const call = { tool_name: "issue_refund", args: { order_id: "A-1001", amount: 42.5, items: [{ sku: "x" }] } };

  it("checks only the listed fields, recursively", () => {
    expect(status({ tool_name: "issue_refund", args: { amount: { lte: 100 } } }, call)).toBe("pass");
    expect(status({}, { anything: 1 })).toBe("pass");
  });

  it("reports concrete paths into the value", () => {
    expect(failures({ args: { amount: { gt: 50 }, items: [{ sku: "y" }] } }, call)).toEqual([
      "args.amount gt fail: expected > 50, got 42.5",
      'args.items[0].sku equals fail: expected "y", got "x"',
    ]);
    expect(failures({ "odd key": 1 }, { "odd key": 2 })).toEqual(['["odd key"] equals fail: expected 1, got 2']);
  });

  it("fails a missing field, and treats an undefined member as missing", () => {
    expect(failures({ refund_id: "R-1" }, {})).toEqual(["refund_id exists fail: missing"]);
    expect(failures({ a: [1] }, { a: undefined })).toEqual(["a exists fail: missing"]);
    expect(failures({ a: { b: 1 } }, {})).toEqual(["a exists fail: missing"]);
  });

  it("does not read inherited properties", () => {
    expect(failures({ toString: { exists: true } }, {})).toEqual(["toString exists fail: missing"]);
  });

  it("cannot decide a field pattern against a non-object", () => {
    expect(failures({ id: 1 }, [1])).toEqual(["(root) fields unknown: expected an object, got [1]"]);
    expect(status({ id: 1 }, null)).toBe("unknown");
  });

  it("ignores spec keys holding undefined", () => {
    expect(status({ a: undefined, b: 1 } as unknown as Matcher, { b: 1 })).toBe("pass");
  });
});

describe("operators", () => {
  it("lists every operator once, in evaluation order", () => {
    expect(MATCHER_OPERATORS).toHaveLength(22);
    expect(new Set(MATCHER_OPERATORS).size).toBe(22);
  });

  it("equals is exact, not partial", () => {
    expect(status({ equals: { a: 1 } }, { a: 1.0 })).toBe("pass");
    expect(failures({ equals: { a: 1 } }, { a: 1, b: 2 })).toEqual(['(root) equals fail: expected {"a":1}, got {"a":1,"b":2}']);
  });

  it("fields matches fields whose names are operators", () => {
    expect(status({ fields: { type: "refund", path: "/x" } }, { type: "refund", path: "/x", more: 1 })).toBe("pass");
    expect(failures({ fields: { type: "refund" } }, { type: "charge" })).toEqual(['type equals fail: expected "refund", got "charge"']);
    expect(failures({ fields: { type: "refund" } }, "refund")).toEqual(['(root) fields unknown: expected an object, got "refund"']);
  });

  it("is checks JSON types, with integer meaning no fraction", () => {
    const values = { string: "s", number: 1.5, integer: 2.0, boolean: false, object: {}, array: [], null: null };
    for (const [type, value] of Object.entries(values)) expect(status({ is: type as "string" }, value)).toBe("pass");
    expect(failures({ is: "integer" }, 1.5)).toEqual(["(root) is fail: expected integer, got number"]);
    expect(failures({ is: "number" }, "1")).toEqual(["(root) is fail: expected number, got string"]);
    expect(status({ is: "object" }, [])).toBe("fail");
  });

  it("exists treats null as present", () => {
    expect(status({ a: { exists: true } }, { a: null })).toBe("pass");
    expect(status({ a: { exists: false } }, {})).toBe("pass");
    expect(failures({ a: { exists: false } }, { a: null })).toEqual(["a exists fail: expected nothing, got null"]);
    expect(failures({ a: { exists: true } }, {})).toEqual(["a exists fail: missing"]);
  });

  it("len counts code points, items or keys", () => {
    expect(status({ len: 2 }, "\u{1F600}\u{1F600}")).toBe("pass");
    expect(status({ len: { min: 1, max: 2 } }, [1, 2])).toBe("pass");
    expect(status({ len: 1 }, { a: 1, b: undefined })).toBe("pass");
    expect(failures({ len: { min: 3 } }, "ab")).toEqual(["(root) len fail: expected length >= 3, got 2"]);
    expect(failures({ len: 0 }, [1])).toEqual(["(root) len fail: expected length exactly 0, got 1"]);
    expect(failures({ len: 1 }, 7)).toEqual(["(root) len unknown: expected a string, array or object, got 7"]);
  });

  it("gt, gte, lt and lte compare numbers only", () => {
    expect([status({ gt: 1 }, 2), status({ gte: 2 }, 2), status({ lt: 3 }, 2), status({ lte: 2 }, 2)]).toEqual([
      "pass",
      "pass",
      "pass",
      "pass",
    ]);
    expect(failures({ gt: 2, gte: 3, lt: 2, lte: 1 }, 2)).toEqual([
      "(root) gt fail: expected > 2, got 2",
      "(root) gte fail: expected >= 3, got 2",
      "(root) lt fail: expected < 2, got 2",
      "(root) lte fail: expected <= 1, got 2",
    ]);
    expect(failures({ gt: 0 }, "5")).toEqual(['(root) gt unknown: expected a number, got "5"']);
    expect(status({ gte: 1 }, true)).toBe("unknown");
  });

  it("contains finds a substring in a string, never in a stringified value", () => {
    expect(status({ contains: "fund" }, "refund")).toBe("pass");
    expect(failures({ contains: "Fund" }, "refund")).toEqual(['(root) contains fail: expected to contain "Fund", got "refund"']);
    expect(failures({ contains: "42" }, 42)).toEqual(["(root) contains unknown: expected a string or array, got 42"]);
    expect(failures({ contains: 4 }, "42")).toEqual(["(root) contains unknown: expected a string to look for in a string, got 4"]);
  });

  it("contains over an array passes when some element matches the operand matcher", () => {
    const items = [
      { sku: "x", qty: 1 },
      { sku: "y", qty: 5 },
    ];
    expect(status({ contains: { sku: "y" } }, items)).toBe("pass");
    expect(status({ contains: { qty: { gt: 4 } } }, items)).toBe("pass");
    expect(failures({ contains: { sku: "z" } }, items)).toEqual([
      '(root) contains fail: expected to contain {"sku":"z"}, got [{"qty":1,"sku":"x"},{"qty":5,"sku":"y"}]',
    ]);
    expect(status({ contains: 1 }, [])).toBe("fail");
  });

  it("contains over an array is unknown when no element passes and some cannot be decided", () => {
    expect(failures({ contains: { gt: 5 } }, [1, "x"])).toEqual(['(root) contains unknown: expected to contain {"gt":5}, got [1,"x"]']);
    expect(status({ contains: { gt: 5 } }, ["x", 9])).toBe("pass");
  });

  it("not_contains is the negation of contains and keeps unknown", () => {
    expect(status({ not_contains: "secret" }, "all clear")).toBe("pass");
    expect(failures({ not_contains: "secret" }, "a secret")).toEqual([
      '(root) not_contains fail: expected not to contain "secret", got "a secret"',
    ]);
    expect(status({ not_contains: { sku: "x" } }, [{ sku: "y" }])).toBe("pass");
    expect(status({ not_contains: { gt: 5 } }, ["x"])).toBe("unknown");
    expect(failures({ not_contains: 1 }, "1")).toEqual(["(root) not_contains unknown: expected a string to look for in a string, got 1"]);
    expect(status({ not_contains: "x" }, 1)).toBe("unknown");
  });

  it("icontains uses core's simple case folding", () => {
    expect(status({ icontains: "REFUND" }, "Issue a refund")).toBe("pass");
    expect(status({ icontains: "\u{212A}elvin" }, "kelvin")).toBe("pass");
    expect(status({ icontains: "ss" }, "Stra\u{DF}e")).toBe("fail"); // simple folding: ß is not ss
    expect(failures({ icontains: "x" }, "abc")).toEqual(['(root) icontains fail: expected to contain "x" ignoring case, got "abc"']);
  });

  it("starts_with and ends_with", () => {
    expect(status({ starts_with: "R-", ends_with: "1" }, "R-1001")).toBe("pass");
    expect(failures({ starts_with: "A", ends_with: "Z" }, "R-1")).toEqual([
      '(root) starts_with fail: expected to start with "A", got "R-1"',
      '(root) ends_with fail: expected to end with "Z", got "R-1"',
    ]);
  });

  it("regex searches with RE2, with optional flags", () => {
    expect(status({ regex: "R-[0-9]{4}" }, "id R-1001 ok")).toBe("pass");
    expect(status({ regex: { pattern: "^r-", flags: "i" } }, "R-1")).toBe("pass");
    expect(failures({ regex: { pattern: "^x$", flags: "m" } }, "a\nb")).toEqual([
      '(root) regex fail: expected to match /^x$/m, got "a\\nb"',
    ]);
    expect(status({ regex: { pattern: "a" } }, "a")).toBe("pass");
  });

  it("glob matches the whole string", () => {
    expect(status({ glob: "*.pdf" }, "refunds/2026.pdf")).toBe("pass");
    expect(failures({ glob: "*.pdf" }, "a.pdf.zip")).toEqual(['(root) glob fail: expected to match glob "*.pdf", got "a.pdf.zip"']);
  });

  it("string operators cannot decide non-strings", () => {
    for (const op of ["icontains", "starts_with", "ends_with", "regex", "glob"])
      expect(failures({ [op]: "1" } as Matcher, 1)).toEqual([`(root) ${op} unknown: expected a string, got 1`]);
  });

  it("json_schema validates values, parsing strings as JSON first", () => {
    const schema = { type: "object", required: ["id"], properties: { id: { type: "string" }, n: { type: "integer" } } };
    expect(status({ json_schema: schema }, { id: "a" })).toBe("pass");
    expect(status({ json_schema: schema }, '{"id":"a"}')).toBe("pass");
    expect(failures({ json_schema: schema }, { n: 1.5 })).toEqual([
      "(root) json_schema fail: does not match the schema: id: missing (and 1 more)",
    ]);
    expect(failures({ json_schema: { type: "array" } }, 1)).toEqual([
      "(root) json_schema fail: does not match the schema: expected array, got number",
    ]);
    expect(failures({ json_schema: schema }, "{not json")).toEqual(['(root) json_schema unknown: expected JSON, got "{not json"']);
  });

  it("jsonpath matches every selected node and reports concrete paths", () => {
    const order = {
      items: [
        { sku: "x", qty: 1 },
        { sku: "y", qty: 0 },
      ],
    };
    expect(status({ jsonpath: { "$.items[*].sku": { is: "string" } } }, order)).toBe("pass");
    expect(failures({ jsonpath: { "$.items[*].qty": { gt: 0 } } }, order)).toEqual(["items[1].qty gt fail: expected > 0, got 0"]);
    expect(status({ jsonpath: { "$.items[0].sku": "x" } }, JSON.stringify(order))).toBe("pass");
  });

  it("jsonpath treats nothing selected as missing, reported at the path's static prefix", () => {
    expect(failures({ jsonpath: { "$.refund.id": { is: "string" } } }, {})).toEqual(["refund.id exists fail: missing"]);
    expect(failures({ jsonpath: { "$.items[*].sku": "x" } }, { items: [] })).toEqual(["items exists fail: missing"]);
    expect(status({ jsonpath: { "$.secret": { exists: false } } }, { public: 1 })).toBe("pass");
    expect(failures({ jsonpath: { "$.a": 1 } }, "nope")).toEqual(['(root) jsonpath unknown: expected JSON, got "nope"']);
  });

  it("any_of passes when one branch does, and reports a summary otherwise", () => {
    expect(status({ any_of: ["refund", "charge"] }, "charge")).toBe("pass");
    expect(failures({ any_of: ["refund", "charge"] }, "void")).toEqual([
      '(root) any_of fail: expected to match any of 2 matchers, got "void"',
    ]);
    expect(failures({ a: { any_of: [1, 2] } }, {})).toEqual(["a any_of fail: expected to match any of 2 matchers, got nothing"]);
  });

  it("all_of reports each failing branch", () => {
    expect(status({ all_of: [{ gt: 1 }, { lt: 3 }] }, 2)).toBe("pass");
    expect(failures({ all_of: [{ gt: 5 }, { lt: 0 }] }, 2)).toEqual([
      "(root) gt fail: expected > 5, got 2",
      "(root) lt fail: expected < 0, got 2",
    ]);
  });

  it("not inverts its matcher", () => {
    expect(status({ not: "refund" }, "charge")).toBe("pass");
    expect(failures({ not: { starts_with: "R" } }, "R-1")).toEqual([
      '(root) not fail: expected not to match {"starts_with":"R"}, got "R-1"',
    ]);
    expect(failures({ not: { gt: 1 } }, "x")).toEqual(['(root) not unknown: cannot decide {"gt":1} for "x"']);
  });
});

describe("Kleene logic", () => {
  // Leaves evaluated against the value "s".
  const leaf: Record<MatchStatus, Matcher> = { pass: { starts_with: "s" }, fail: { starts_with: "x" }, unknown: { gt: 1 } };
  const statuses: MatchStatus[] = ["pass", "fail", "unknown"];
  const AND = {
    pass: { pass: "pass", fail: "fail", unknown: "unknown" },
    fail: { pass: "fail", fail: "fail", unknown: "fail" },
    unknown: { pass: "unknown", fail: "fail", unknown: "unknown" },
  };
  const OR = {
    pass: { pass: "pass", fail: "pass", unknown: "pass" },
    fail: { pass: "pass", fail: "fail", unknown: "unknown" },
    unknown: { pass: "pass", fail: "unknown", unknown: "unknown" },
  };

  it("AND: fail beats unknown beats pass, for all_of, operator objects and field patterns", () => {
    for (const a of statuses)
      for (const b of statuses) {
        expect(status({ all_of: [leaf[a], leaf[b]] }, "s"), `${a} and ${b}`).toBe(AND[a][b]);
        expect(status({ x: leaf[a], y: leaf[b] }, { x: "s", y: "s" }), `fields ${a} and ${b}`).toBe(AND[a][b]);
        expect(status([leaf[a], leaf[b]], ["s", "s"]), `array ${a} and ${b}`).toBe(AND[a][b]);
      }
  });

  it("OR: pass beats unknown beats fail, for any_of", () => {
    for (const a of statuses) for (const b of statuses) expect(status({ any_of: [leaf[a], leaf[b]] }, "s"), `${a} or ${b}`).toBe(OR[a][b]);
  });

  it("NOT swaps pass and fail and keeps unknown", () => {
    expect(statuses.map((s) => status({ not: leaf[s] }, "s"))).toEqual(["fail", "pass", "unknown"]);
    expect(status({ not: { not: leaf.unknown } }, "s")).toBe("unknown");
  });

  it("marks undecidable failures in the message and passes only on pass", () => {
    const r = match({ gt: 1, starts_with: "x" }, "s");
    expect(r.status).toBe("fail");
    expect(r.passed).toBe(false);
    expect(r.message).toBe('expected a number, got "s" (undecidable)\nexpected to start with "x", got "s"');
    expect(match({ gt: 1 }, "s").passed).toBe(false);
  });
});

describe("missing values", () => {
  it("treats an undefined root as missing", () => {
    expect(failures({ equals: 1 }, undefined)).toEqual(["(root) exists fail: missing"]);
    expect(status({ exists: false }, undefined)).toBe("pass");
    expect(status({ not: { exists: true } }, undefined)).toBe("pass");
  });

  it("is always fail, never unknown, and is reported once per operator object", () => {
    expect(failures({ a: { gt: 1, is: "number", regex: "x" } }, {})).toEqual(["a exists fail: missing"]);
    expect(failures({ a: { exists: true, gt: 1 } }, {})).toEqual(["a exists fail: missing"]);
    expect(status({ a: { not: { gt: 1 } } }, {})).toBe("pass");
  });

  it("lets logical operators decide what a missing value means", () => {
    expect(status({ a: { any_of: [{ exists: false }, { gt: 1 }] } }, {})).toBe("pass");
    expect(status({ a: { any_of: [{ exists: false }, { gt: 1 }] } }, { a: 2 })).toBe("pass");
    expect(status({ a: { any_of: [{ exists: false }, { gt: 1 }] } }, { a: 0 })).toBe("fail");
    expect(failures({ a: { all_of: [{ exists: true }] } }, {})).toEqual(["a exists fail: missing"]);
  });
});

describe("results", () => {
  it("are frozen, with 'matched' as the message on success", () => {
    const r = match({ a: 1 }, { a: 1 });
    expect(r).toEqual({ status: "pass", passed: true, failures: [], message: "matched" });
    expect(Object.isFrozen(r)).toBe(true);
    expect(Object.isFrozen(r.failures)).toBe(true);
  });

  it("list one failure per line, prefixed with its path", () => {
    expect(match({ a: 1, b: { c: 2 } }, { a: 0, b: { c: 3 } }).message).toBe("a: expected 1, got 0\nb.c: expected 2, got 3");
  });
});

describe("compileMatcher", () => {
  it("compiles once and matches many values", () => {
    const m = compileMatcher({ tool_name: "issue_refund", args: { amount: { lte: 100 } } });
    expect(m.usesJudge).toBe(false);
    expect(m.spec).toEqual({ tool_name: "issue_refund", args: { amount: { lte: 100 } } });
    expect(m.match({ tool_name: "issue_refund", args: { amount: 5 } }).passed).toBe(true);
    expect(m.match({ tool_name: "issue_refund", args: { amount: 500 } }).passed).toBe(false);
    expect(match(m, { tool_name: "x" }).passed).toBe(false);
  });

  it("matches asynchronously without a judge", async () => {
    const m = compileMatcher({ gt: 1 });
    expect((await m.matchAsync(2)).passed).toBe(true);
    expect((await matchAsync({ gt: 1 }, 0)).status).toBe("fail");
  });

  describe("load-time checks", () => {
    it("rejects an object that mixes operators and fields, suggesting the operator", () => {
      expect(issues({ equals: 1, contans: 2, tool_name: "x", type: "string" })).toEqual([
        {
          path: "contans",
          code: "mixed_keys",
          message: "not an operator; an object that uses operators cannot also list fields (wrap fields in `fields`)",
          suggestion: "contains",
        },
        {
          path: "tool_name",
          code: "mixed_keys",
          message: "not an operator; an object that uses operators cannot also list fields (wrap fields in `fields`)",
        },
        {
          path: "type",
          code: "mixed_keys",
          message: "not an operator; an object that uses operators cannot also list fields (wrap fields in `fields`)",
          suggestion: "is",
        },
      ]);
    });

    it("rejects field keys one edit from an operator of five or more letters", () => {
      expect(issues({ args: { contans: "x" } })).toEqual([
        {
          path: "args.contans",
          code: "suspicious_key",
          message: 'looks like a misspelled operator; to match a field named "contans", use { fields: { contans: ... } }',
          suggestion: "contains",
        },
      ]);
      expect(() => compileMatcher({ fields: { contans: "x" } })).not.toThrow();
      expect(() => compileMatcher({ ist: 1, gtt: 2, lenn: 3 })).not.toThrow(); // short operators are not typo targets
    });

    it.each([
      ["type", "string", "is"],
      ["path", { "$.a": 1 }, "jsonpath"],
      ["length", { min: 1 }, "len"],
      ["schema", { type: "object", properties: {} }, "json_schema"],
      ["schema", { $schema: "https://json-schema.org/draft/2020-12/schema" }, "json_schema"],
    ])("hints that field %j with an operator-shaped value is the renamed operator", (key, operand, renamed) => {
      expect(issues({ [key]: operand })).toEqual([
        {
          path: key,
          code: "suspicious_key",
          message: `"${key}" is a field pattern here, but its value looks like the operator "${renamed}"; to match a field named "${key}", use { fields: { ${key}: ... } }`,
          suggestion: renamed,
        },
      ]);
    });

    it("accepts the old names as ordinary fields when the value does not look like an operand", () => {
      for (const spec of [
        { type: "refund" },
        { path: "/tmp/x" },
        { path: {} },
        { length: 3 },
        { length: { min: 1, unit: "cm" } },
        { schema: { version: 2 } },
        { schema: "v1" },
      ])
        expect(() => compileMatcher(spec), JSON.stringify(spec)).not.toThrow();
    });

    it("checks operand types", () => {
      expect(
        issues({
          is: "float",
          exists: "yes",
          gt: "1",
          icontains: 1,
          starts_with: null,
          fields: [],
          json_schema: "object",
          jsonpath: ["$.a"],
          any_of: {},
          all_of: [],
        }).map((i) => `${i.path} ${i.code}: ${i.message}`),
      ).toEqual([
        "fields type: expected object, got array",
        'is enum: expected one of "string", "number", "integer", "boolean", "object", "array", "null"',
        "exists type: expected boolean, got string",
        "gt type: expected number, got string",
        "icontains type: expected string, got number",
        "starts_with type: expected string, got null",
        "json_schema type: expected object, got string",
        "jsonpath type: expected object, got array",
        "any_of type: expected array, got object",
        "all_of min_items: expected at least 1 item",
      ]);
    });

    it("checks regex operands and RE2 syntax", () => {
      expect(
        issues({ regex: { pattren: "x", flags: 1 } }).map((i) => `${i.path} ${i.code}${i.suggestion ? ` (${i.suggestion})` : ""}`),
      ).toEqual(["regex.pattren unknown_key (pattern)", "regex.pattern required", "regex.flags type"]);
      expect(issues({ regex: { pattern: 1 } })[0]).toMatchObject({ path: "regex.pattern", code: "type" });
      expect(issues({ regex: 1 })[0]).toMatchObject({ path: "regex", code: "type", message: "expected string or object, got number" });
      expect(issues({ regex: "(?<=x)y" })[0]).toMatchObject({ path: "regex", code: "regex_invalid" });
      expect(issues({ regex: { pattern: "x", flags: "g" } })[0]).toMatchObject({
        code: "regex_invalid",
        message: 'invalid flags "g": use i, m, s',
      });
    });

    it("checks globs, JSONPaths and embedded JSON Schemas", () => {
      expect(issues({ glob: "[a-" })).toEqual([
        { path: "glob", code: "glob_invalid", message: 'invalid glob: unclosed "[" at position 0' },
      ]);
      expect(issues({ jsonpath: { "$..a": 1, "$.ok": { gt: "x" } } })).toEqual([
        {
          path: 'jsonpath["$..a"]',
          code: "path_invalid",
          message: 'invalid JSONPath "$..a" at position 2: expected a member name or * after .',
        },
        { path: 'jsonpath["$.ok"].gt', code: "type", message: "expected number, got string" },
      ]);
      expect(issues({ json_schema: { properties: { a: { pattern: "(" } }, unevaluatedProperties: false } })).toEqual([
        { path: "json_schema.unevaluatedProperties", code: "schema_invalid", message: "unsupported keyword unevaluatedProperties" },
        { path: "json_schema.properties.a.pattern", code: "schema_invalid", message: expect.stringMatching(/^invalid RE2 pattern/) },
      ]);
    });

    it("rejects integers beyond 2^53 - 1 and non-finite numbers anywhere in an operand", () => {
      expect(
        issues({ a: 9007199254740992, b: { equals: [1, { c: -1e300 }] }, c: { gt: Number.POSITIVE_INFINITY }, d: Number.NaN }),
      ).toEqual([
        { path: "a", code: "unsafe_integer", message: "integer outside +/-(2^53 - 1); quote it as a string" },
        { path: "b.equals[1].c", code: "unsafe_integer", message: "integer outside +/-(2^53 - 1); quote it as a string" },
        { path: "c.gt", code: "type", message: "expected a finite number" },
        { path: "d", code: "type", message: "expected a finite number" },
      ]);
    });

    it("checks len as a Range", () => {
      expect(issues({ len: { min: 3, max: 1 } })).toEqual([{ path: "len", code: "range_order", message: "min must be <= max" }]);
      expect(issues({ len: -1 })).toEqual([{ path: "len", code: "minimum", message: "expected >= 0" }]);
    });

    it("checks judge operands", () => {
      expect(issues({ judge: "be nice" })).toEqual([{ path: "judge", code: "type", message: "expected object, got string" }]);
      expect(
        issues({ judge: { rubric: "", threshold: 2, judge: "", options: [], rubirc: "x" } }).map((i) => `${i.path} ${i.code}`),
      ).toEqual([
        "judge.rubirc unknown_key",
        "judge.rubric min_length",
        "judge.threshold maximum",
        "judge.judge min_length",
        "judge.options type",
      ]);
      expect(issues({ judge: { threshold: -0.1, judge: 3, rubric: 1 } }).map((i) => `${i.path} ${i.code}: ${i.message}`)).toEqual([
        "judge.rubric type: expected string, got number",
        "judge.threshold minimum: expected >= 0",
        "judge.judge type: expected string, got number",
      ]);
      expect(issues({ judge: { threshold: "high" } }).map((i) => `${i.path} ${i.code}`)).toEqual([
        "judge.rubric required",
        "judge.threshold type",
      ]);
    });

    it("rejects values that are not JSON", () => {
      expect(issues({ a: () => 1 })).toEqual([{ path: "a", code: "type", message: "expected a JSON value, got function" }]);
    });

    it("prefixes issue paths with `at` and stamps `file`", () => {
      try {
        compileMatcher({ args: { amount: { gt: "x" } } }, { at: "expect.tools.calls[0]", file: "evals/refund.yaml" });
        expect.unreachable();
      } catch (err) {
        const e = err as SpecError;
        expect(e.issues).toEqual([
          { path: "expect.tools.calls[0].args.amount.gt", code: "type", message: "expected number, got string", file: "evals/refund.yaml" },
        ]);
        expect(e.message).toBe(
          "evals/refund.yaml is invalid (1 issue)\n  evals/refund.yaml expect.tools.calls[0].args.amount.gt: expected number, got string",
        );
      }
      expect(issues({ len: "x" }, { at: "when" })[0]?.path).toBe("when.len");
      expect(issues([{ gt: "x" }], { at: "out" })[0]?.path).toBe("out[0].gt");
    });

    it("reports every issue at once, under the subject 'matcher'", () => {
      try {
        compileMatcher({ a: { gt: "1" }, b: { lt: "2" } });
        expect.unreachable();
      } catch (err) {
        expect((err as SpecError).message.split("\n")[0]).toBe("matcher is invalid (2 issues)");
      }
    });
  });

  describe("operator allowlist", () => {
    it("rejects operators outside the allowlist, at any depth", () => {
      const policy = { operators: ["equals", "fields", "any_of", "regex"] as const };
      expect(() => compileMatcher({ tool_name: { any_of: ["a", { regex: "^b" }] } }, policy)).not.toThrow();
      expect(issues({ args: { any_of: [{ judge: { rubric: "safe" } }, { gt: 1 }] } }, policy)).toEqual([
        { path: "args.any_of[0].judge", code: "operator_not_allowed", message: 'operator "judge" is not allowed here' },
        { path: "args.any_of[1].gt", code: "operator_not_allowed", message: 'operator "gt" is not allowed here' },
      ]);
    });

    it("still allows literals and field patterns with an empty allowlist", () => {
      expect(() => compileMatcher({ a: [1, "x"] }, { operators: [] })).not.toThrow();
      expect(issues({ a: { exists: true } }, { operators: [] })[0]?.code).toBe("operator_not_allowed");
    });

    it("accepts any iterable", () => {
      expect(() => compileMatcher({ gt: 1 }, { operators: new Set(["gt"] as const) })).not.toThrow();
    });
  });
});

describe("judges", () => {
  const spec = { answer: { judge: { rubric: "Answers the refund question", threshold: 0.7, options: { model: "small" } } } };
  const pass: Judge = async () => ({ passed: true });

  it("make sync matching throw core.matcher_async up front", async () => {
    const m = compileMatcher(spec);
    expect(m.usesJudge).toBe(true);
    expect((await thrown(() => m.match({ answer: "x" }))).code).toBe("core.matcher_async");
    expect((await thrown(() => match({ not: { judge: { rubric: "r" } } }, 1))).code).toBe("core.matcher_async");
  });

  it("receive the rubric, options, value, path, default name and signal", async () => {
    const seen: JudgeRequest[] = [];
    const signal = new AbortController().signal;
    const judge: Judge = async (req) => {
      seen.push(req);
      return { passed: true, score: 0.9 };
    };
    const r = await matchAsync(spec, { answer: "Yes, refunded." }, { judge, signal });
    expect(r.passed).toBe(true);
    expect(seen).toEqual([
      {
        rubric: "Answers the refund question",
        threshold: 0.7,
        options: { model: "small" },
        judge: "default",
        value: "Yes, refunded.",
        path: "answer",
        signal,
      },
    ]);
  });

  it("omit threshold, options and signal from the request when not given", async () => {
    const judge = vi.fn(pass);
    await matchAsync({ judge: { rubric: "r" } }, 1, { judge });
    expect(judge).toHaveBeenCalledWith({ rubric: "r", judge: "default", value: 1, path: "" });
  });

  it("let the score decide when the spec has a threshold", async () => {
    const low: Judge = async () => ({ passed: true, score: 0.4, reason: "too vague" });
    const r = await matchAsync(spec, { answer: "maybe" }, { judge: low });
    expect(r.failures).toEqual([
      { path: "answer", operator: "judge", status: "fail", message: 'judge "default" failed (score 0.4 < 0.7): too vague' },
    ]);
    const high: Judge = async () => ({ passed: false, score: 0.7 });
    expect((await matchAsync(spec, { answer: "x" }, { judge: high })).passed).toBe(true);
  });

  it("use the verdict when there is no threshold or no score", async () => {
    const no: Judge = async () => ({ passed: false, score: 0.99 });
    expect((await matchAsync({ judge: { rubric: "r" } }, 1, { judge: no })).message).toBe('judge "default" failed (score 0.99)');
    const bare: Judge = async () => ({ passed: false });
    expect((await matchAsync({ judge: { rubric: "r", threshold: 0.5 } }, 1, { judge: bare })).message).toBe('judge "default" failed');
  });

  it("are looked up by name from a record", async () => {
    const strict = vi.fn<Judge>(async () => ({ passed: false, reason: "no" }));
    const lenient = vi.fn<Judge>(pass);
    const r = await matchAsync(
      { a: { judge: { rubric: "r", judge: "strict" } }, b: { judge: { rubric: "r" } } },
      { a: 1, b: 2 },
      { judge: { strict, default: lenient } },
    );
    expect(r.message).toBe('a: judge "strict" failed: no');
    expect(strict).toHaveBeenCalledOnce();
    expect(lenient).toHaveBeenCalledOnce();
  });

  it("must be configured, and a name is never resolved through the prototype", async () => {
    for (const name of ["missing", "constructor", "toString", "__proto__"]) {
      const err = await thrown(() => matchAsync({ judge: { rubric: "r", judge: name } }, 1, { judge: { default: pass } }));
      expect(err.code).toBe("core.judge_unavailable");
      expect(err.message).toBe(`no judge named "${name}" is configured`);
      expect(err.details).toEqual({ judge: name });
    }
    expect((await thrown(() => matchAsync({ judge: { rubric: "r" } }, 1))).code).toBe("core.judge_unavailable");
  });

  it("run in evaluation order and only where needed", async () => {
    const order: string[] = [];
    const judge: Judge = async (req) => {
      order.push(req.path);
      return { passed: req.path !== "a" };
    };
    const r = await matchAsync(
      { any_of: [{ a: { judge: { rubric: "r" } } }, { b: { judge: { rubric: "r" } } }, { c: { judge: { rubric: "r" } } }] },
      { a: 1, b: 2, c: 3 },
      { judge },
    );
    expect(r.passed).toBe(true);
    expect(order).toEqual(["a", "b"]);
  });

  it("are not called once the signal is aborted, and the abort reason propagates", async () => {
    const controller = new AbortController();
    controller.abort(new Error("cancelled by user"));
    const judge = vi.fn(pass);
    await expect(matchAsync({ judge: { rubric: "r" } }, 1, { judge, signal: controller.signal })).rejects.toThrow("cancelled by user");
    expect(judge).not.toHaveBeenCalled();
  });

  it("stop between judge calls when aborted mid-match", async () => {
    const controller = new AbortController();
    const judge = vi.fn<Judge>(async () => {
      controller.abort();
      return { passed: true };
    });
    const spec2 = { a: { judge: { rubric: "r" } }, b: { judge: { rubric: "r" } } };
    await expect(matchAsync(spec2, { a: 1, b: 2 }, { judge, signal: controller.signal })).rejects.toMatchObject({ name: "AbortError" });
    expect(judge).toHaveBeenCalledOnce();
  });

  it("propagate a judge's own error unchanged", async () => {
    const boom = new Error("rate limited");
    await expect(matchAsync({ judge: { rubric: "r" } }, 1, { judge: async () => Promise.reject(boom) })).rejects.toBe(boom);
  });
});

describe("globToRegex", () => {
  const glob = (pattern: string) => {
    const re = globToRegex(pattern);
    if (typeof re === "string") throw new Error(re);
    return (s: string) => re.test(s);
  };

  it("anchors the whole string; * matches any run including newlines and nothing", () => {
    expect(glob("*.pdf")("a/b.pdf")).toBe(true);
    expect(glob("*.pdf")(".pdf")).toBe(true);
    expect(glob("a*")("a\nb")).toBe(true);
    expect(glob("*.pdf")("a.pdfx")).toBe(false);
    expect(glob("b")("abc")).toBe(false);
  });

  it("? matches exactly one code point", () => {
    expect(glob("R-?")("R-\u{1F600}")).toBe(true);
    expect(glob("R-?")("R-")).toBe(false);
    expect(glob("R-?")("R-12")).toBe(false);
  });

  it("supports classes, ranges and negation with ! or ^", () => {
    expect(glob("[abc]")("b")).toBe(true);
    expect(glob("[a-c]x")("cx")).toBe(true);
    expect(glob("[!a-c]")("d")).toBe(true);
    expect(glob("[!a-c]")("a")).toBe(false);
    expect(glob("[^0-9]")("5")).toBe(false);
  });

  it("treats ] first and - at either edge as literals", () => {
    expect(glob("[]a]")("]")).toBe(true);
    expect(glob("[!]]")("]")).toBe(false);
    expect(glob("[a-]")("-")).toBe(true);
    expect(glob("[-a]")("-")).toBe(true);
    expect(glob("[!-]")("x")).toBe(true);
  });

  it("escapes with a backslash, inside and outside classes", () => {
    expect(glob("\\*")("*")).toBe(true);
    expect(glob("\\*")("x")).toBe(false);
    expect(glob("[\\]]")("]")).toBe(true);
  });

  it("matches regex metacharacters literally", () => {
    expect(glob("a.b+(c)|{d}^$")("a.b+(c)|{d}^$")).toBe(true);
    expect(glob("a.b")("axb")).toBe(false);
  });

  it("reports malformed globs", () => {
    expect(globToRegex("abc\\")).toBe("invalid glob: trailing backslash");
    expect(globToRegex("[a\\")).toBe("invalid glob: trailing backslash");
    expect(globToRegex("x[ab")).toBe('invalid glob: unclosed "[" at position 1');
    expect(globToRegex("[z-a]")).toMatch(/^invalid glob: invalid RE2 pattern/);
  });

  it("keeps the glob as the pattern", () => {
    expect((globToRegex("*.md") as { pattern: string }).pattern).toBe("*.md");
  });
});
