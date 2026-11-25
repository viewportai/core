/**
 * A small JSON Schema 2020-12 interpreter for the `json_schema` matcher operator, where user schemas arrive at
 * runtime. It is an interpreter (no `new Function`), so it runs on edge runtimes, and Python has a line-for-line
 * twin, so both languages accept, reject and explain identically:
 *
 * - `pattern` and `patternProperties` use RE2 (FOUNDATIONS 2.5), string lengths count code points, equality is
 *   core's `deepEqual` (1 == 1.0, booleans are not numbers).
 * - `format` is an annotation only. Only local `$ref` (`#`, `#/json/pointer`) is resolved.
 * - Unsupported keywords are rejected when the schema is compiled: `unevaluatedProperties`, `unevaluatedItems`,
 *   `$dynamicRef`, `$dynamicAnchor`, `$recursiveRef`, `$recursiveAnchor`. Unknown keywords are ignored.
 *
 * Keywords are evaluated in a fixed order and object members in code point order, so error lists are stable.
 */

import { codePointLength, deepEqual, formatNumber, formatValue, isInteger, isPlainObject, jsonType, sortedKeys } from "./json.js";
import { formatPath, type PathSegment } from "./path.js";
import { type CompiledRegex, tryCompileRegex } from "./regex.js";

export interface JsonSchemaError {
  /** Location in the instance, in issue notation. */
  path: string;
  keyword: string;
  message: string;
}

export interface CompiledJsonSchema {
  validate(value: unknown): JsonSchemaError[];
}

const UNSUPPORTED = ["unevaluatedProperties", "unevaluatedItems", "$dynamicRef", "$dynamicAnchor", "$recursiveRef", "$recursiveAnchor"];
const SCHEMA_MAPS = ["properties", "patternProperties", "$defs", "definitions", "dependentSchemas"];
const SCHEMA_LISTS = ["allOf", "anyOf", "oneOf", "prefixItems"];
const SCHEMA_ONE = ["not", "if", "then", "else", "items", "contains", "additionalProperties", "propertyNames"];
const MAX_DEPTH = 256;

type Schema = boolean | Record<string, unknown>;

/** Compile a schema, or return problems as `{ path, message }` where `path` locates them inside the schema. */
export function compileJsonSchema(schema: unknown): CompiledJsonSchema | Array<{ path: string; message: string }> {
  const problems: Array<{ path: string; message: string }> = [];
  const regexes = new Map<string, CompiledRegex>();
  const check = (node: unknown, at: PathSegment[]) => {
    if (typeof node === "boolean") return;
    if (!isPlainObject(node)) {
      problems.push({ path: formatPath(at), message: `a schema must be an object or a boolean, got ${jsonType(node)}` });
      return;
    }
    for (const k of UNSUPPORTED) if (k in node) problems.push({ path: formatPath([...at, k]), message: `unsupported keyword ${k}` });
    const addRegex = (p: unknown, where: PathSegment[]) => {
      if (typeof p !== "string") return problems.push({ path: formatPath(where), message: "a pattern must be a string" });
      const r = tryCompileRegex(p);
      if (typeof r === "string") problems.push({ path: formatPath(where), message: r });
      else regexes.set(p, r);
    };
    if ("pattern" in node) addRegex(node.pattern, [...at, "pattern"]);
    if (isPlainObject(node.patternProperties))
      for (const p of Object.keys(node.patternProperties)) addRegex(p, [...at, "patternProperties", p]);
    if ("$ref" in node) {
      const ref = node.$ref;
      if (typeof ref !== "string" || resolvePointer(schema, ref) === undefined)
        problems.push({
          path: formatPath([...at, "$ref"]),
          message: `unresolvable $ref ${formatValue(ref)} (only local refs are supported)`,
        });
    }
    for (const k of SCHEMA_MAPS) {
      const m = node[k];
      if (m === undefined) continue;
      if (!isPlainObject(m)) problems.push({ path: formatPath([...at, k]), message: `${k} must be an object` });
      else for (const [pk, pv] of Object.entries(m)) check(pv, [...at, k, pk]);
    }
    for (const k of SCHEMA_LISTS) {
      const l = node[k];
      if (l === undefined) continue;
      if (!Array.isArray(l) || l.length === 0) problems.push({ path: formatPath([...at, k]), message: `${k} must be a non-empty array` });
      else for (let i = 0; i < l.length; i++) check(l[i], [...at, k, i]);
    }
    for (const k of SCHEMA_ONE) if (k in node) check(node[k], [...at, k]);
  };
  check(schema, []);
  if (problems.length > 0) return problems;
  return { validate: (value) => new Run(schema as Schema, regexes).run(value) };
}

function resolvePointer(root: unknown, ref: string): Schema | undefined {
  if (ref === "#") return root as Schema;
  if (!ref.startsWith("#/")) return undefined;
  let node: unknown = root;
  for (const raw of ref.slice(2).split("/")) {
    let token: string;
    try {
      token = decodeURIComponent(raw).replace(/~1/g, "/").replace(/~0/g, "~");
    } catch {
      return undefined;
    }
    if (Array.isArray(node)) node = /^(0|[1-9][0-9]*)$/.test(token) ? node[Number(token)] : undefined;
    else if (isPlainObject(node)) node = Object.hasOwn(node, token) ? node[token] : undefined;
    else return undefined;
  }
  return typeof node === "boolean" || isPlainObject(node) ? node : undefined;
}

const plural = (n: number, word: string) => `${formatNumber(n)} ${word}${n === 1 ? "" : "s"}`;

function typeMatches(t: unknown, v: unknown): boolean {
  switch (t) {
    case "integer":
      return isInteger(v);
    case "number":
      return typeof v === "number";
    default:
      return jsonType(v) === t;
  }
}

class Run {
  constructor(
    private readonly root: Schema,
    private readonly regexes: Map<string, CompiledRegex>,
  ) {}

  run(value: unknown): JsonSchemaError[] {
    const out: JsonSchemaError[] = [];
    this.eval(this.root, value, [], out, 0);
    return out;
  }

  private test(s: Schema, v: unknown, depth: number): boolean {
    const scratch: JsonSchemaError[] = [];
    this.eval(s, v, [], scratch, depth);
    return scratch.length === 0;
  }

  private eval(s: Schema, v: unknown, at: PathSegment[], out: JsonSchemaError[], depth: number): void {
    const err = (keyword: string, message: string, where: PathSegment[] = at) => out.push({ path: formatPath(where), keyword, message });
    if (depth > MAX_DEPTH) return void err("$ref", "schema recursion too deep");
    if (s === true) return;
    if (s === false) return void err("false", "not allowed");

    if (typeof s.$ref === "string") this.eval(resolvePointer(this.root, s.$ref) as Schema, v, at, out, depth + 1);

    if (s.type !== undefined) {
      const types = Array.isArray(s.type) ? s.type : [s.type];
      if (!types.some((t) => typeMatches(t, v))) {
        err("type", `expected ${types.join(" or ")}, got ${jsonType(v)}`);
        return; // the remaining keywords would only repeat the type error
      }
    }
    if (Array.isArray(s.enum) && !s.enum.some((e) => deepEqual(e, v))) err("enum", `expected one of ${s.enum.map(formatValue).join(", ")}`);
    if ("const" in s && !deepEqual(s.const, v)) err("const", `expected ${formatValue(s.const)}`);

    if (typeof v === "number") {
      if (typeof s.multipleOf === "number") {
        const q = v / s.multipleOf;
        if (!Number.isFinite(q) || q !== Math.trunc(q)) err("multipleOf", `expected a multiple of ${formatNumber(s.multipleOf)}`);
      }
      if (typeof s.maximum === "number" && v > s.maximum) err("maximum", `expected <= ${formatNumber(s.maximum)}`);
      if (typeof s.exclusiveMaximum === "number" && v >= s.exclusiveMaximum)
        err("exclusiveMaximum", `expected < ${formatNumber(s.exclusiveMaximum)}`);
      if (typeof s.minimum === "number" && v < s.minimum) err("minimum", `expected >= ${formatNumber(s.minimum)}`);
      if (typeof s.exclusiveMinimum === "number" && v <= s.exclusiveMinimum)
        err("exclusiveMinimum", `expected > ${formatNumber(s.exclusiveMinimum)}`);
    }

    if (typeof v === "string") {
      const len = typeof s.maxLength === "number" || typeof s.minLength === "number" ? codePointLength(v) : 0;
      if (typeof s.maxLength === "number" && len > s.maxLength) err("maxLength", `expected at most ${plural(s.maxLength, "character")}`);
      if (typeof s.minLength === "number" && len < s.minLength) err("minLength", `expected at least ${plural(s.minLength, "character")}`);
      if (typeof s.pattern === "string" && !(this.regexes.get(s.pattern) as CompiledRegex).test(v))
        err("pattern", `expected to match /${s.pattern}/`);
    }

    if (Array.isArray(v)) {
      let prefix = 0;
      if (Array.isArray(s.prefixItems)) {
        prefix = s.prefixItems.length;
        for (let i = 0; i < Math.min(prefix, v.length); i++) this.eval(s.prefixItems[i] as Schema, v[i], [...at, i], out, depth + 1);
      }
      if (s.items !== undefined) for (let i = prefix; i < v.length; i++) this.eval(s.items as Schema, v[i], [...at, i], out, depth + 1);
      if (s.contains !== undefined) {
        const hits = v.filter((x) => this.test(s.contains as Schema, x, depth + 1)).length;
        const min = typeof s.minContains === "number" ? s.minContains : 1;
        if (hits < min) err("contains", `expected at least ${plural(min, "item")} matching contains`);
        if (typeof s.maxContains === "number" && hits > s.maxContains)
          err("maxContains", `expected at most ${plural(s.maxContains, "item")} matching contains`);
      }
      if (typeof s.maxItems === "number" && v.length > s.maxItems) err("maxItems", `expected at most ${plural(s.maxItems, "item")}`);
      if (typeof s.minItems === "number" && v.length < s.minItems) err("minItems", `expected at least ${plural(s.minItems, "item")}`);
      if (s.uniqueItems === true && v.some((x, i) => v.findIndex((y) => deepEqual(x, y)) !== i))
        err("uniqueItems", "expected unique items");
    }

    if (isPlainObject(v)) {
      const keys = sortedKeys(v).filter((k) => v[k] !== undefined);
      if (Array.isArray(s.required))
        for (const r of s.required) if (typeof r === "string" && !keys.includes(r)) err("required", "missing", [...at, r]);
      if (isPlainObject(s.dependentRequired)) {
        for (const k of sortedKeys(s.dependentRequired)) {
          const deps = s.dependentRequired[k];
          if (keys.includes(k) && Array.isArray(deps))
            for (const d of deps)
              if (typeof d === "string" && !keys.includes(d))
                err("dependentRequired", `missing (required by ${JSON.stringify(k)})`, [...at, d]);
        }
      }
      const props = isPlainObject(s.properties) ? s.properties : {};
      const patterns = isPlainObject(s.patternProperties) ? sortedKeys(s.patternProperties) : [];
      for (const k of keys) {
        let covered = false;
        if (Object.hasOwn(props, k)) {
          covered = true;
          this.eval(props[k] as Schema, v[k], [...at, k], out, depth + 1);
        }
        for (const p of patterns) {
          if ((this.regexes.get(p) as CompiledRegex).test(k)) {
            covered = true;
            this.eval((s.patternProperties as Record<string, Schema>)[p] as Schema, v[k], [...at, k], out, depth + 1);
          }
        }
        if (!covered && s.additionalProperties !== undefined) {
          if (s.additionalProperties === false) err("additionalProperties", "unknown key", [...at, k]);
          else this.eval(s.additionalProperties as Schema, v[k], [...at, k], out, depth + 1);
        }
        if (s.propertyNames !== undefined && !this.test(s.propertyNames as Schema, k, depth + 1))
          err("propertyNames", "key does not match propertyNames", [...at, k]);
      }
      if (isPlainObject(s.dependentSchemas))
        for (const k of sortedKeys(s.dependentSchemas))
          if (keys.includes(k)) this.eval(s.dependentSchemas[k] as Schema, v, at, out, depth + 1);
      if (typeof s.maxProperties === "number" && keys.length > s.maxProperties)
        err("maxProperties", `expected at most ${plural(s.maxProperties, "key")}`);
      if (typeof s.minProperties === "number" && keys.length < s.minProperties)
        err("minProperties", `expected at least ${plural(s.minProperties, "key")}`);
    }

    if (Array.isArray(s.allOf)) for (const sub of s.allOf) this.eval(sub as Schema, v, at, out, depth + 1);
    if (Array.isArray(s.anyOf) && !s.anyOf.some((sub) => this.test(sub as Schema, v, depth + 1)))
      err("anyOf", `expected to match at least one of ${plural(s.anyOf.length, "schema")} in anyOf`);
    if (Array.isArray(s.oneOf)) {
      const n = s.oneOf.filter((sub) => this.test(sub as Schema, v, depth + 1)).length;
      if (n !== 1) err("oneOf", `expected to match exactly one schema in oneOf, matched ${formatNumber(n)}`);
    }
    if (s.not !== undefined && this.test(s.not as Schema, v, depth + 1)) err("not", "expected not to match the schema in not");
    if (s.if !== undefined) {
      const branch = this.test(s.if as Schema, v, depth + 1) ? s.then : s.else;
      if (branch !== undefined) this.eval(branch as Schema, v, at, out, depth + 1);
    }
  }
}
