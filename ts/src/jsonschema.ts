/**
 * A small JSON Schema 2020-12 interpreter for the `json_schema` matcher operator, where user schemas arrive at
 * runtime. It is an interpreter (no `new Function`), so it runs on edge runtimes, and Python has a line-for-line
 * twin, so both languages accept, reject and explain identically:
 *
 * - `pattern` and `patternProperties` use RE2, string lengths count code points, equality is
 *   core's `deepEqual` (1 == 1.0, booleans are not numbers).
 * - `format` is an annotation only. Only local `$ref` (`#`, `#/json/pointer`) is resolved.
 * - Unsupported keywords are rejected when the schema is compiled: `unevaluatedProperties`, `unevaluatedItems`,
 *   `$dynamicRef`, `$dynamicAnchor`, `$recursiveRef`, `$recursiveAnchor`. So are unknown keywords (annotations
 *   and `x-` extensions are allowed), malformed keyword values and `$ref` cycles that never consume input.
 * - Evaluation is bounded: past 100000 steps or 256 levels `validate` returns one `limit` error (undecidable).
 *
 * Keywords are evaluated in a fixed order and object members in code point order, so error lists are stable.
 */

import {
  codePointLength,
  deepEqual,
  formatNumber,
  formatValue,
  hasLoneSurrogate,
  isInteger,
  isPlainObject,
  jsonType,
  sortedKeys,
  stableJson,
} from "./json.js";
import { formatPath, type PathSegment } from "./path.js";
import { type CompiledRegex, tryCompileRegex } from "./regex.js";
import { didYouMean } from "./suggest.js";

export interface JsonSchemaError {
  /** Location in the instance, in issue notation. */
  path: string;
  /** The failing keyword, or `limit` when evaluation ran out of budget (then it is the only error). */
  keyword: string;
  message: string;
}

export interface CompiledJsonSchema {
  validate(value: unknown): JsonSchemaError[];
}

// Keyword tables are space-separated strings: they are the bulk of this module and the main bundle has a budget.
const UNSUPPORTED = "unevaluatedProperties unevaluatedItems $dynamicRef $dynamicAnchor $recursiveRef $recursiveAnchor".split(" ");
const SCHEMA_MAPS = "properties patternProperties $defs definitions dependentSchemas".split(" ");
const SCHEMA_LISTS = "allOf anyOf oneOf prefixItems".split(" ");
const SCHEMA_ONE = "not if then else items contains additionalProperties propertyNames".split(" ");
const MAX_DEPTH = 256;
/** Evaluation budget per value. Beyond it the result is undecidable, never a silent pass or fail. */
const MAX_STEPS = 100_000;
export const LIMIT_MESSAGE = `schema evaluation exceeded ${MAX_STEPS} steps`;
const DEPTH_MESSAGE = `schema evaluation exceeded ${MAX_DEPTH} levels`;
/** RE2 cannot search text that is not well-formed Unicode, so a pattern over it is undecidable, never a pass or fail. */
const SURROGATE_MESSAGE = "a pattern cannot test a string with a lone surrogate";
const nonFinite = (n: number) => `${formatNumber(n)} is not a JSON number`;

const NUMBERS = "maximum minimum exclusiveMaximum exclusiveMinimum".split(" ");
const COUNTS = "maxLength minLength maxItems minItems maxProperties minProperties minContains maxContains".split(" ");
/** Keywords the evaluator reads (with SCHEMA_MAPS, SCHEMA_LISTS, SCHEMA_ONE, NUMBERS and COUNTS). */
const EVALUATED = "$ref type enum const multipleOf pattern uniqueItems required dependentRequired".split(" ");
const ANNOTATIONS =
  "$schema $id $anchor $comment title description default examples deprecated readOnly writeOnly format contentEncoding contentMediaType contentSchema".split(
    " ",
  );
const KNOWN: ReadonlySet<string> = new Set([
  ...EVALUATED,
  ...ANNOTATIONS,
  ...UNSUPPORTED,
  ...SCHEMA_MAPS,
  ...SCHEMA_LISTS,
  ...SCHEMA_ONE,
  ...NUMBERS,
  ...COUNTS,
]);
const TYPE_NAMES: ReadonlySet<unknown> = new Set("null boolean object array number string integer".split(" "));
/** Applicators that evaluate the same instance (consume no input): a loop through them never terminates. */
const IN_PLACE: ReadonlySet<string> = new Set(["allOf", "anyOf", "oneOf", "not", "if", "then", "else", "dependentSchemas"]);

type Schema = boolean | Record<string, unknown>;
type Problem = { path: string; message: string };

const isFiniteNumber = (v: unknown): v is number => typeof v === "number" && Number.isFinite(v);
const isStringArray = (v: unknown): boolean => Array.isArray(v) && v.every((x) => typeof x === "string");

/** Why a keyword's value is malformed, or undefined. Schemas inside keywords are checked separately. */
function keywordProblem(key: string, v: unknown): string | undefined {
  if (key === "type") {
    const names = Array.isArray(v) ? v : [v];
    return names.length > 0 && names.every((t) => TYPE_NAMES.has(t)) ? undefined : "type must be a JSON type or a list of JSON types";
  }
  if (key === "enum") return Array.isArray(v) ? undefined : "enum must be an array";
  if (key === "required") return isStringArray(v) ? undefined : "required must be an array of strings";
  if (key === "multipleOf") return isFiniteNumber(v) && v > 0 ? undefined : "multipleOf must be a number greater than 0";
  if (NUMBERS.includes(key)) return isFiniteNumber(v) ? undefined : `${key} must be a number`;
  if (COUNTS.includes(key)) return isInteger(v) && v >= 0 ? undefined : `${key} must be a non-negative integer`;
  if (key === "uniqueItems") return typeof v === "boolean" ? undefined : "uniqueItems must be a boolean";
  if (key === "dependentRequired")
    return isPlainObject(v) && Object.values(v).every(isStringArray) ? undefined : "dependentRequired must be an object of string arrays";
  return undefined;
}

const pointer = (at: readonly PathSegment[]): string =>
  `#${at.map((s) => `/${String(s).replace(/~/g, "~0").replace(/\//g, "~1")}`).join("")}`;

/**
 * Compile a schema, or return problems as `{ path, message }` where `path` locates them inside the schema.
 *
 * Strict on purpose, because a schema inside a policy condition that silently ignores a typo fails open: unknown
 * keywords (other than annotations and `x-` extensions), malformed keyword values, unresolvable or cyclic `$ref`
 * are all problems. Every `$ref` target is checked as a schema too.
 */
export function compileJsonSchema(schema: unknown): CompiledJsonSchema | Problem[] {
  const problems: Problem[] = [];
  const regexes = new Map<string, CompiledRegex>();
  const checked = new Set<string>();
  // In-place edges (no input consumed): pointer -> [target pointer, path segments of the edge].
  const edges = new Map<string, Array<[string, PathSegment[]]>>();
  const paths = new Map<string, PathSegment[]>();
  const addRegex = (p: unknown, where: PathSegment[]) => {
    if (typeof p !== "string") return void problems.push({ path: formatPath(where), message: "a pattern must be a string" });
    const r = tryCompileRegex(p);
    if (typeof r === "string") problems.push({ path: formatPath(where), message: r });
    else regexes.set(p, r);
  };
  const check = (node: unknown, at: PathSegment[]): void => {
    const here = pointer(at);
    if (checked.has(here)) return;
    checked.add(here);
    paths.set(here, at);
    const out: Array<[string, PathSegment[]]> = [];
    edges.set(here, out);
    if (typeof node === "boolean") return;
    if (!isPlainObject(node)) {
      problems.push({ path: formatPath(at), message: `a schema must be an object or a boolean, got ${jsonType(node)}` });
      return;
    }
    for (const k of Object.keys(node)) {
      if (UNSUPPORTED.includes(k)) problems.push({ path: formatPath([...at, k]), message: `unsupported keyword ${k}` });
      else if (!KNOWN.has(k) && !k.startsWith("x-")) {
        const hint = didYouMean(k, KNOWN);
        problems.push({ path: formatPath([...at, k]), message: `unknown keyword ${k}${hint ? `. Did you mean "${hint}"?` : ""}` });
      } else {
        const bad = keywordProblem(k, node[k]);
        if (bad !== undefined) problems.push({ path: formatPath([...at, k]), message: bad });
      }
    }
    if ("pattern" in node) addRegex(node.pattern, [...at, "pattern"]);
    if (isPlainObject(node.patternProperties))
      for (const p of Object.keys(node.patternProperties)) addRegex(p, [...at, "patternProperties", p]);
    let targetAt: PathSegment[] | undefined;
    if ("$ref" in node) {
      const ref = node.$ref;
      const target = typeof ref === "string" ? resolveRef(schema, ref) : undefined;
      if (target === undefined)
        problems.push({
          path: formatPath([...at, "$ref"]),
          message: `unresolvable $ref ${formatValue(ref)} (only local refs are supported)`,
        });
      else {
        targetAt = target.at;
        out.push([pointer(targetAt), ["$ref"]]);
      }
    }
    for (const k of SCHEMA_MAPS) {
      if (!(k in node)) continue;
      const m = node[k];
      if (!isPlainObject(m)) problems.push({ path: formatPath([...at, k]), message: `${k} must be an object` });
      else
        for (const [pk, pv] of Object.entries(m)) {
          if (k === "dependentSchemas") out.push([pointer([...at, k, pk]), [k, pk]]);
          check(pv, [...at, k, pk]);
        }
    }
    for (const k of SCHEMA_LISTS) {
      if (!(k in node)) continue;
      const l = node[k];
      if (!Array.isArray(l) || l.length === 0) problems.push({ path: formatPath([...at, k]), message: `${k} must be a non-empty array` });
      else
        for (let i = 0; i < l.length; i++) {
          if (IN_PLACE.has(k)) out.push([pointer([...at, k, i]), [k, i]]);
          check(l[i], [...at, k, i]);
        }
    }
    for (const k of SCHEMA_ONE)
      if (k in node) {
        if (IN_PLACE.has(k)) out.push([pointer([...at, k]), [k]]);
        check(node[k], [...at, k]);
      }
    if (targetAt !== undefined) check(resolvePointer(schema, node.$ref as string), targetAt);
  };
  check(schema, []);
  problems.push(...refCycles(edges, paths));
  if (problems.length > 0) return problems;
  return { validate: (value) => new Run(schema as Schema, regexes).run(value) };
}

/**
 * A loop of in-place applicators and `$ref` never consumes input, so it never terminates. Depth-first from the
 * root, edges in insertion order; the edge that closes a loop is reported.
 */
function refCycles(edges: Map<string, Array<[string, PathSegment[]]>>, paths: Map<string, PathSegment[]>): Problem[] {
  const state = new Map<string, 1 | 2>();
  const found: Problem[] = [];
  const visit = (node: string): void => {
    state.set(node, 1);
    for (const [target, segs] of edges.get(node) ?? []) {
      if (state.get(target) === 1)
        found.push({ path: formatPath([...(paths.get(node) ?? []), ...segs]), message: "$ref cycle that never reaches a value" });
      else if (!state.has(target)) visit(target);
    }
    state.set(node, 2);
  };
  visit("#");
  return found;
}

/** The schema a local `$ref` points at, with its path (array indexes as numbers), or undefined. */
function resolveRef(root: unknown, ref: string): { node: Schema; at: PathSegment[] } | undefined {
  if (ref !== "#" && !ref.startsWith("#/")) return undefined;
  let node: unknown = root;
  const at: PathSegment[] = [];
  for (const raw of ref === "#" ? [] : ref.slice(2).split("/")) {
    let token: string;
    try {
      token = decodeURIComponent(raw).replace(/~1/g, "/").replace(/~0/g, "~");
    } catch {
      return undefined;
    }
    if (Array.isArray(node) && /^(0|[1-9][0-9]*)$/.test(token)) at.push(Number(token));
    else if (isPlainObject(node) && Object.hasOwn(node, token)) at.push(token);
    else return undefined;
    node = (node as Record<string, unknown>)[token];
  }
  return typeof node === "boolean" || isPlainObject(node) ? { node, at } : undefined;
}

/** The schema a local `$ref` (`#` or a JSON pointer) resolves to, as the validator resolves it, or undefined. */
export const resolvePointer = (root: unknown, ref: string): Schema | undefined => resolveRef(root, ref)?.node;

const plural = (n: number, word: string) => `${formatNumber(n)} ${word}${n === 1 ? "" : "s"}`;

/** Whether `v` has JSON Schema type `t` (`integer` is an integral number). */
export function typeMatches(t: unknown, v: unknown): boolean {
  switch (t) {
    case "integer":
      return isInteger(v);
    case "number":
      return typeof v === "number";
    default:
      return jsonType(v) === t;
  }
}

/** Thrown inside a run when the evaluation budget is spent; never escapes `validate`. */
class Limit {
  readonly message: string;
  constructor(message: string) {
    this.message = message;
  }
}

/** Every unique item, by canonical text (1 and 1.0 agree); falls back to pairwise deepEqual for non-JSON input. */
function allUnique(v: unknown[]): boolean {
  try {
    return new Set(v.map((x) => stableJson(x))).size === v.length;
  } catch {
    return !v.some((x, i) => v.findIndex((y) => deepEqual(x, y)) !== i);
  }
}

class Run {
  private steps = 0;

  constructor(
    private readonly root: Schema,
    private readonly regexes: Map<string, CompiledRegex>,
  ) {}

  run(value: unknown): JsonSchemaError[] {
    const out: JsonSchemaError[] = [];
    try {
      this.eval(this.root, value, [], out, 0);
    } catch (e) {
      if (e instanceof Limit) return [{ path: "", keyword: "limit", message: e.message }];
      throw e;
    }
    return out;
  }

  private test(s: Schema, v: unknown, depth: number): boolean {
    const scratch: JsonSchemaError[] = [];
    this.eval(s, v, [], scratch, depth);
    return scratch.length === 0;
  }

  private eval(s: Schema, v: unknown, at: PathSegment[], out: JsonSchemaError[], depth: number): void {
    const err = (keyword: string, message: string, where: PathSegment[] = at) => out.push({ path: formatPath(where), keyword, message });
    if (++this.steps > MAX_STEPS) throw new Limit(LIMIT_MESSAGE);
    if (depth > MAX_DEPTH) throw new Limit(DEPTH_MESSAGE);
    if (s === true) return;
    if (s === false) return void err("false", "not allowed");
    // NaN and Infinity compare false against every bound, which would pass `not`/`maximum` checks: undecidable.
    if (typeof v === "number" && !Number.isFinite(v)) throw new Limit(nonFinite(v));
    if (typeof v === "string" && "pattern" in s && hasLoneSurrogate(v)) throw new Limit(SURROGATE_MESSAGE);

    if (typeof s.$ref === "string") {
      const target = resolvePointer(this.root, s.$ref);
      if (target !== undefined) this.eval(target, v, at, out, depth + 1);
    }

    if ("type" in s) {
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
      if ("items" in s) for (let i = prefix; i < v.length; i++) this.eval(s.items as Schema, v[i], [...at, i], out, depth + 1);
      if ("contains" in s) {
        const hits = v.filter((x) => this.test(s.contains as Schema, x, depth + 1)).length;
        const min = typeof s.minContains === "number" ? s.minContains : 1;
        if (hits < min) err("contains", `expected at least ${plural(min, "item")} matching contains`);
        if (typeof s.maxContains === "number" && hits > s.maxContains)
          err("maxContains", `expected at most ${plural(s.maxContains, "item")} matching contains`);
      }
      if (typeof s.maxItems === "number" && v.length > s.maxItems) err("maxItems", `expected at most ${plural(s.maxItems, "item")}`);
      if (typeof s.minItems === "number" && v.length < s.minItems) err("minItems", `expected at least ${plural(s.minItems, "item")}`);
      if (s.uniqueItems === true && !allUnique(v)) err("uniqueItems", "expected unique items");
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
        if (patterns.length > 0 && hasLoneSurrogate(k)) throw new Limit(SURROGATE_MESSAGE);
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
        if (!covered && "additionalProperties" in s) {
          if (s.additionalProperties === false) err("additionalProperties", "unknown key", [...at, k]);
          else this.eval(s.additionalProperties as Schema, v[k], [...at, k], out, depth + 1);
        }
        if ("propertyNames" in s && !this.test(s.propertyNames as Schema, k, depth + 1))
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
    if ("not" in s && this.test(s.not as Schema, v, depth + 1)) err("not", "expected not to match the schema in not");
    if ("if" in s) {
      const branch = this.test(s.if as Schema, v, depth + 1) ? "then" : "else";
      if (branch in s) this.eval(s[branch] as Schema, v, at, out, depth + 1);
    }
  }
}
