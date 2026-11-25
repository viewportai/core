import { describe, expect, it } from "vitest";
import { type CompiledJsonSchema, compileJsonSchema, type JsonSchemaError } from "../src/jsonschema.js";

function compile(schema: unknown): CompiledJsonSchema {
  const c = compileJsonSchema(schema);
  if (Array.isArray(c)) throw new Error(`schema did not compile: ${JSON.stringify(c)}`);
  return c;
}

/** The errors for `value`, as `path keyword: message` lines, for compact expectations. */
const errors = (schema: unknown, value: unknown): string[] =>
  compile(schema)
    .validate(value)
    .map((e: JsonSchemaError) => `${e.path === "" ? "(root)" : e.path} ${e.keyword}: ${e.message}`);

const problems = (schema: unknown) => {
  const c = compileJsonSchema(schema);
  return Array.isArray(c) ? c : [];
};

describe("compileJsonSchema: load-time checks", () => {
  it("accepts boolean schemas, annotations, formats and x- extensions", () => {
    expect(problems(true)).toEqual([]);
    expect(problems({ "x-anything": 1, format: "email", title: "t", $comment: "c", examples: [1], deprecated: true })).toEqual([]);
  });

  it("rejects unknown keywords, with a hint for a typo, because ignoring one fails open", () => {
    expect(problems({ maximun: 1, properties: { a: { foo: 1 } } })).toEqual([
      { path: "maximun", message: 'unknown keyword maximun. Did you mean "maximum"?' },
      { path: "properties.a.foo", message: "unknown keyword foo" },
    ]);
  });

  it("rejects malformed keyword values", () => {
    expect(
      problems({
        type: [],
        enum: 1,
        multipleOf: 0,
        minimum: "1",
        minLength: 1.5,
        maxItems: -1,
        dependentRequired: { a: [1] },
      }).map((p) => p.message),
    ).toEqual([
      "type must be a JSON type or a list of JSON types",
      "enum must be an array",
      "multipleOf must be a number greater than 0",
      "minimum must be a number",
      "minLength must be a non-negative integer",
      "maxItems must be a non-negative integer",
      "dependentRequired must be an object of string arrays",
    ]);
    expect(problems({ type: ["string", "integer"], minLength: 1.0 })).toEqual([]);
  });

  it("rejects a schema that is neither an object nor a boolean, wherever it is nested", () => {
    expect(problems(null)).toEqual([{ path: "", message: "a schema must be an object or a boolean, got null" }]);
    expect(problems({ items: [{ type: "string" }] })).toEqual([
      { path: "items", message: "a schema must be an object or a boolean, got array" },
    ]);
    expect(problems({ properties: { a: 1 } })).toEqual([
      { path: "properties.a", message: "a schema must be an object or a boolean, got number" },
    ]);
  });

  it("rejects the unsupported dynamic and unevaluated keywords", () => {
    expect(
      problems({
        unevaluatedProperties: false,
        properties: { a: { unevaluatedItems: false, $dynamicRef: "#x", $dynamicAnchor: "x" } },
        allOf: [{ $recursiveRef: "#", $recursiveAnchor: true }],
      }).map((p) => p.message),
    ).toEqual([
      "unsupported keyword unevaluatedProperties",
      "unsupported keyword unevaluatedItems",
      "unsupported keyword $dynamicRef",
      "unsupported keyword $dynamicAnchor",
      "unsupported keyword $recursiveRef",
      "unsupported keyword $recursiveAnchor",
    ]);
  });

  it("compiles patterns as RE2 and rejects what RE2 cannot run", () => {
    expect(problems({ pattern: "(?=x)" })).toEqual([{ path: "pattern", message: expect.stringMatching(/^invalid RE2 pattern: /) }]);
    expect(problems({ pattern: 5 })).toEqual([{ path: "pattern", message: "a pattern must be a string" }]);
    expect(problems({ patternProperties: { "(a": {} } })).toEqual([
      { path: 'patternProperties["(a"]', message: expect.stringMatching(/^invalid RE2 pattern: /) },
    ]);
  });

  it("checks the shape of schema maps and lists", () => {
    expect(problems({ properties: [], $defs: 1, allOf: [], anyOf: {}, prefixItems: [] })).toEqual([
      { path: "properties", message: "properties must be an object" },
      { path: '["$defs"]', message: "$defs must be an object" },
      { path: "allOf", message: "allOf must be a non-empty array" },
      { path: "anyOf", message: "anyOf must be a non-empty array" },
      { path: "prefixItems", message: "prefixItems must be a non-empty array" },
    ]);
  });

  it("resolves only local refs", () => {
    expect(problems({ type: "object", properties: { self: { $ref: "#" } } })).toEqual([]);
    expect(problems({ $defs: { a: true }, $ref: "#/$defs/a" })).toEqual([]);
    for (const ref of ["other.json", "#/$defs/missing", "#anchor", "#/$defs/%E0%A4%A", "#/type/x"]) {
      expect(problems({ $defs: {}, type: "object", $ref: ref })).toEqual([
        { path: '["$ref"]', message: `unresolvable $ref ${JSON.stringify(ref)} (only local refs are supported)` },
      ]);
    }
    expect(problems({ $ref: 7 })).toEqual([{ path: '["$ref"]', message: "unresolvable $ref 7 (only local refs are supported)" }]);
  });

  it("rejects a ref that lands on something that is not a schema", () => {
    expect(problems({ $defs: { n: 1 }, $ref: "#/$defs/n" })).toHaveLength(2);
  });
});

describe("validate: type, enum and const", () => {
  it("checks one type or a list of types; integer accepts 1.0", () => {
    expect(errors({ type: "integer" }, 1.0)).toEqual([]);
    expect(errors({ type: "integer" }, 1.5)).toEqual(["(root) type: expected integer, got number"]);
    expect(errors({ type: "number" }, true)).toEqual(["(root) type: expected number, got boolean"]);
    expect(errors({ type: ["string", "null"] }, null)).toEqual([]);
    expect(errors({ type: ["string", "null"] }, 1)).toEqual(["(root) type: expected string or null, got number"]);
  });

  it("stops at a type error instead of repeating it", () => {
    expect(errors({ type: "string", minLength: 3, enum: ["abc"] }, 1)).toEqual(["(root) type: expected string, got number"]);
  });

  it("uses core deep equality for enum and const", () => {
    expect(errors({ enum: [1, { a: [true] }] }, { a: [true] })).toEqual([]);
    expect(errors({ enum: [1, "x"] }, true)).toEqual(['(root) enum: expected one of 1, "x"']);
    expect(errors({ const: 1 }, 1.0)).toEqual([]);
    expect(errors({ const: null }, false)).toEqual(["(root) const: expected null"]);
  });
});

describe("validate: numbers", () => {
  it("checks bounds, exclusive bounds and multipleOf", () => {
    const s = { minimum: 1, maximum: 10, exclusiveMinimum: 0, exclusiveMaximum: 10, multipleOf: 0.5 };
    expect(errors(s, 2.5)).toEqual([]);
    expect(errors(s, 10)).toEqual(["(root) exclusiveMaximum: expected < 10"]);
    expect(errors(s, 0)).toEqual(["(root) minimum: expected >= 1", "(root) exclusiveMinimum: expected > 0"]);
    expect(errors({ maximum: 3 }, 4)).toEqual(["(root) maximum: expected <= 3"]);
    expect(errors(s, 1.25)).toEqual(["(root) multipleOf: expected a multiple of 0.5"]);
  });

  it("does not treat an overflowing quotient as a multiple", () => {
    expect(errors({ multipleOf: 1e-308 }, 1e308)).toEqual(["(root) multipleOf: expected a multiple of 1e-308"]);
  });

  it("ignores number keywords for other types", () => {
    expect(errors({ minimum: 5 }, "1")).toEqual([]);
  });
});

describe("validate: strings", () => {
  it("counts length in code points", () => {
    expect(errors({ maxLength: 2 }, "\u{1F600}\u{1F600}")).toEqual([]);
    expect(errors({ minLength: 3 }, "\u{1F600}\u{1F600}")).toEqual(["(root) minLength: expected at least 3 characters"]);
    expect(errors({ maxLength: 1 }, "ab")).toEqual(["(root) maxLength: expected at most 1 character"]);
  });

  it("searches patterns unanchored with RE2", () => {
    expect(errors({ pattern: "^R-[0-9]+$" }, "R-42")).toEqual([]);
    expect(errors({ pattern: "[0-9]" }, "abc1")).toEqual([]);
    expect(errors({ pattern: "^R-" }, "X-1")).toEqual(["(root) pattern: expected to match /^R-/"]);
  });
});

describe("validate: arrays", () => {
  it("applies prefixItems by position and items to the rest", () => {
    const s = { prefixItems: [{ type: "string" }, { type: "number" }], items: { type: "boolean" } };
    expect(errors(s, ["a", 1, true, false])).toEqual([]);
    expect(errors(s, ["a"])).toEqual([]);
    expect(errors(s, [1, "b", null])).toEqual([
      "[0] type: expected string, got number",
      "[1] type: expected number, got string",
      "[2] type: expected boolean, got null",
    ]);
    expect(errors({ prefixItems: [true], items: false }, [1, 2])).toEqual(["[1] false: not allowed"]);
  });

  it("counts contains matches against minContains and maxContains", () => {
    const s = { contains: { type: "integer" }, minContains: 2, maxContains: 3 };
    expect(errors(s, [1, "x", 2])).toEqual([]);
    expect(errors(s, [1, "x"])).toEqual(["(root) contains: expected at least 2 items matching contains"]);
    expect(errors(s, [1, 2, 3, 4])).toEqual(["(root) maxContains: expected at most 3 items matching contains"]);
    expect(errors({ contains: { const: 1 } }, [])).toEqual(["(root) contains: expected at least 1 item matching contains"]);
    expect(errors({ contains: { const: 1 }, minContains: 0 }, [])).toEqual([]);
  });

  it("checks item counts and uniqueness by deep equality", () => {
    expect(errors({ minItems: 2, maxItems: 3 }, [1])).toEqual(["(root) minItems: expected at least 2 items"]);
    expect(errors({ maxItems: 1 }, [1, 2])).toEqual(["(root) maxItems: expected at most 1 item"]);
    expect(errors({ uniqueItems: true }, [{ a: 1 }, { a: 1.0 }])).toEqual(["(root) uniqueItems: expected unique items"]);
    expect(errors({ uniqueItems: true }, [1, true, "1"])).toEqual([]);
    expect(errors({ uniqueItems: false }, [1, 1])).toEqual([]);
  });
});

describe("validate: objects", () => {
  it("points required and dependentRequired at the missing key", () => {
    const s = { required: ["id"], dependentRequired: { card: ["cvv", "exp"] } };
    expect(errors(s, { id: 1, card: "4242", exp: "12/30" })).toEqual(['cvv dependentRequired: missing (required by "card")']);
    expect(errors(s, { gone: undefined })).toEqual(["id required: missing"]);
  });

  it("validates properties, patternProperties and additionalProperties together", () => {
    const s = {
      properties: { id: { type: "string" } },
      patternProperties: { "^x-": { type: "number" }, "^x-n": { minimum: 10 } },
      additionalProperties: false,
    };
    expect(errors(s, { id: "a", "x-n": 12 })).toEqual([]);
    expect(errors(s, { id: 1, "x-n": 5, other: true })).toEqual([
      "id type: expected string, got number",
      "other additionalProperties: unknown key",
      '["x-n"] minimum: expected >= 10',
    ]);
  });

  it("applies an additionalProperties schema only to keys nothing else covered", () => {
    expect(errors({ properties: { a: true }, additionalProperties: { type: "integer" } }, { a: "x", b: 1, c: "y" })).toEqual([
      "c type: expected integer, got string",
    ]);
  });

  it("checks propertyNames and key counts", () => {
    expect(errors({ propertyNames: { pattern: "^[a-z]+$" } }, { ok: 1, Bad: 2 })).toEqual([
      "Bad propertyNames: key does not match propertyNames",
    ]);
    expect(errors({ minProperties: 2 }, { a: 1 })).toEqual(["(root) minProperties: expected at least 2 keys"]);
    expect(errors({ maxProperties: 1 }, { a: 1, b: 2 })).toEqual(["(root) maxProperties: expected at most 1 key"]);
  });

  it("applies dependentSchemas when the key is present", () => {
    const s = { dependentSchemas: { refund: { required: ["amount"] } } };
    expect(errors(s, { refund: true })).toEqual(["amount required: missing"]);
    expect(errors(s, { other: true })).toEqual([]);
  });

  it("reports object members in code point order so error lists are stable", () => {
    const s = { additionalProperties: false };
    expect(errors(s, { b: 1, "\u{1F600}": 1, "\u{FFFF}": 1, a: 1 }).map((e) => e.split(" ")[0])).toEqual([
      "a",
      "b",
      '["\u{FFFF}"]',
      '["\u{1F600}"]',
    ]);
  });
});

describe("validate: combinators", () => {
  it("allOf reports every branch's errors", () => {
    expect(errors({ allOf: [{ minimum: 5 }, { multipleOf: 2 }] }, 3)).toEqual([
      "(root) minimum: expected >= 5",
      "(root) multipleOf: expected a multiple of 2",
    ]);
  });

  it("anyOf and oneOf count matching branches", () => {
    const branches = [{ type: "string" }, { type: "string", minLength: 2 }, { type: "number" }];
    expect(errors({ anyOf: branches }, true)).toEqual(["(root) anyOf: expected to match at least one of 3 schemas in anyOf"]);
    expect(errors({ anyOf: branches }, 1)).toEqual([]);
    expect(errors({ oneOf: branches }, "x")).toEqual([]);
    expect(errors({ oneOf: branches }, "xy")).toEqual(["(root) oneOf: expected to match exactly one schema in oneOf, matched 2"]);
    expect(errors({ oneOf: branches }, null)).toEqual(["(root) oneOf: expected to match exactly one schema in oneOf, matched 0"]);
    expect(errors({ anyOf: [{ const: 1 }] }, 2)).toEqual(["(root) anyOf: expected to match at least one of 1 schema in anyOf"]);
  });

  it("not inverts its schema", () => {
    expect(errors({ not: { type: "null" } }, null)).toEqual(["(root) not: expected not to match the schema in not"]);
    expect(errors({ not: { type: "null" } }, 0)).toEqual([]);
  });

  it("if picks then or else, and either may be absent", () => {
    // biome-ignore lint/suspicious/noThenProperty: JSON Schema keyword
    const s = { if: { properties: { kind: { const: "refund" } } }, then: { required: ["amount"] }, else: { required: ["reason"] } };
    expect(errors(s, { kind: "refund" })).toEqual(["amount required: missing"]);
    expect(errors(s, { kind: "note" })).toEqual(["reason required: missing"]);
    // biome-ignore lint/suspicious/noThenProperty: JSON Schema keyword
    expect(errors({ if: { type: "string" }, then: { minLength: 2 } }, 5)).toEqual([]);
    expect(errors({ if: { type: "string" }, else: { minimum: 9 } }, "s")).toEqual([]);
  });

  it("false rejects everything and true accepts everything", () => {
    expect(errors(false, 1)).toEqual(["(root) false: not allowed"]);
    expect(errors(true, { anything: [1] })).toEqual([]);
  });
});

describe("validate: $ref", () => {
  it("resolves $defs, definitions, escaped and percent-encoded pointers, and array indexes", () => {
    const s = {
      $defs: { "a/b": { type: "string" }, "c~d": { type: "number" }, "e f": { minimum: 3 } },
      definitions: { legacy: { const: true } },
      prefixItems: [{ type: "null" }],
      properties: {
        slash: { $ref: "#/$defs/a~1b" },
        tilde: { $ref: "#/$defs/c~0d" },
        space: { $ref: "#/$defs/e%20f" },
        legacy: { $ref: "#/definitions/legacy" },
        first: { $ref: "#/prefixItems/0" },
      },
    };
    expect(errors(s, { slash: "x", tilde: 1, space: 4, legacy: true, first: null })).toEqual([]);
    expect(errors(s, { slash: 1, tilde: "x", space: 1, legacy: false, first: 0 })).toEqual([
      "first type: expected null, got number",
      "legacy const: expected true",
      "slash type: expected string, got number",
      "space minimum: expected >= 3",
      "tilde type: expected number, got string",
    ]);
  });

  it("validates recursive schemas", () => {
    const tree = { type: "object", required: ["v"], properties: { v: { type: "integer" }, kids: { type: "array", items: { $ref: "#" } } } };
    expect(errors(tree, { v: 1, kids: [{ v: 2, kids: [{ v: 3 }] }] })).toEqual([]);
    expect(errors(tree, { v: 1, kids: [{ v: 2, kids: [{ v: "3" }] }] })).toEqual(["kids[0].kids[0].v type: expected integer, got string"]);
  });

  it("evaluates keywords beside $ref too (2020-12)", () => {
    expect(errors({ $defs: { n: { type: "number" } }, $ref: "#/$defs/n", minimum: 5 }, 1)).toEqual(["(root) minimum: expected >= 5"]);
  });

  it("rejects a ref cycle that never consumes input when the schema is compiled", () => {
    expect(problems({ $defs: { loop: { $ref: "#/$defs/loop" } }, $ref: "#/$defs/loop" })).toEqual([
      { path: '["$defs"].loop["$ref"]', message: "$ref cycle that never reaches a value" },
    ]);
    expect(problems({ $ref: "#" })).toEqual([{ path: '["$ref"]', message: "$ref cycle that never reaches a value" }]);
    // Through in-place applicators too: allOf, anyOf, oneOf, not, if/then/else and dependentSchemas.
    for (const via of [
      { allOf: [{ $ref: "#" }] },
      { anyOf: [true, { $ref: "#" }] },
      { oneOf: [{ $ref: "#" }] },
      { not: { $ref: "#" } },
      { if: { $ref: "#" } },
      // biome-ignore lint/suspicious/noThenProperty: JSON Schema keyword
      { if: true, then: { $ref: "#" } },
      { if: false, else: { $ref: "#" } },
      { dependentSchemas: { a: { $ref: "#" } } },
    ])
      expect(problems(via), JSON.stringify(via)).toHaveLength(1);
    // An exponential self-reference is caught before it can run.
    expect(problems({ $defs: { a: { allOf: [{ $ref: "#/$defs/a" }, { $ref: "#/$defs/a" }] } }, $ref: "#/$defs/a" })).not.toEqual([]);
  });

  it("allows recursion that consumes input (items, properties, prefixItems, contains, additionalProperties)", () => {
    for (const via of [
      { items: { $ref: "#" } },
      { prefixItems: [{ $ref: "#" }] },
      { contains: { $ref: "#" } },
      { properties: { a: { $ref: "#" } } },
      { patternProperties: { a: { $ref: "#" } } },
      { additionalProperties: { $ref: "#" } },
      { propertyNames: { $ref: "#" } },
    ])
      expect(problems(via), JSON.stringify(via)).toEqual([]);
  });

  it("reports one limit error past the evaluation budget instead of hanging", () => {
    // 2^17 evaluations through a $ref chain: each anyOf branch fails late, so all are tried.
    const $defs: Record<string, unknown> = { l0: { type: "string" } };
    for (let i = 1; i <= 17; i++) $defs[`l${i}`] = { items: { anyOf: [{ $ref: `#/$defs/l${i - 1}` }, { $ref: `#/$defs/l${i - 1}` }] } };
    const deep = (n: number): unknown => (n === 0 ? 1 : [deep(n - 1)]);
    expect(errors({ $defs, $ref: "#/$defs/l17" }, deep(17))).toEqual(["(root) limit: schema evaluation exceeded 100000 steps"]);
  });

  it("reports one limit error past 256 levels", () => {
    const deep = (n: number): unknown => (n === 0 ? 1 : [deep(n - 1)]);
    expect(errors({ items: { $ref: "#" } }, deep(300))).toEqual(["(root) limit: schema evaluation exceeded 256 levels"]);
    expect(errors({ items: { $ref: "#" } }, deep(100))).toEqual([]);
  });
});
