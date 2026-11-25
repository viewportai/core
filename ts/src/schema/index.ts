/**
 * `@viewportai/core/schema`: validation of spec values against JSON Schema, with issues normalized identically in both languages:
 * one issue per unknown key (with did-you-mean), `required` points at the missing key, issues sorted by path then
 * code, messages written by core (not by the validator). TS validators are ajv standalone (compiled at build
 * time: no runtime code generation, edge safe); Python uses `jsonschema`.
 */

import type { AjvError, AjvValidateFunction } from "../ajv-runtime.js";
import { SpecError, type SpecIssue } from "../errors.js";
import { type SchemaId, schemas } from "../generated/schemas.js";
import type { Budget, ToolDescriptor, Trajectory } from "../generated/types.js";
import * as compiled from "../generated/validators.js";
import type { Invariant } from "../invariants/index.js";
import { compareCodePoints, formatNumber, formatValue, isPlainObject, jsonType } from "../json.js";
import { compileMatcher, type Matcher } from "../matcher.js";
import { formatPath, type PathSegment } from "../path.js";
import type { Range } from "../range.js";
import { didYouMean } from "../suggest.js";

export type { AjvValidateFunction };
export { type SchemaId, schemas };

/** Where a value came from, so issues can carry file, line and column (see `loadYaml`). */
export interface SpecSource {
  file?: string;
  locate(path: readonly PathSegment[], part?: "key" | "value"): { line: number; column: number } | undefined;
}

export interface ValidateOptions {
  /** Issue path prefix when the value is embedded in a larger document, e.g. `expect.budget`. */
  at?: readonly PathSegment[];
  /** Adds file, line and column to issues. Locations are looked up at `at` + issue path. */
  source?: SpecSource;
  /** File name to report when there is no `source`. */
  file?: string;
}

export interface Validator<T> {
  readonly id: string;
  readonly schema: Record<string, unknown>;
  /** Every issue, sorted. Empty means valid. */
  validate(value: unknown, options?: ValidateOptions): SpecIssue[];
  /** The value, typed, or a `SpecError` listing every issue. */
  parse(value: unknown, options?: ValidateOptions): T;
  is(value: unknown): value is T;
}

export interface DefineValidatorOptions {
  /** Schema id used in messages, e.g. `evals/case/v1`. */
  id: string;
  /** The JSON Schema the function was compiled from (for did-you-mean). */
  schema: Record<string, unknown>;
  /** An ajv standalone validate function compiled with `allErrors: true`. */
  check: AjvValidateFunction;
  /** Semantic checks JSON Schema cannot express, run when the schema passes. Paths are relative. */
  refine?: (value: unknown) => SpecIssue[];
}

/** Build a validator from an ajv standalone function. Packages use this for their own schemas. */
export function defineValidator<T>(options: DefineValidatorOptions): Validator<T> {
  const { id, schema, check, refine } = options;
  const validate = (value: unknown, opts: ValidateOptions = {}): SpecIssue[] => {
    let issues: SpecIssue[];
    if (check(value)) issues = refine ? refine(value) : [];
    else issues = normalizeAjvErrors(check.errors ?? [], value, schema);
    return finish(issues, opts);
  };
  return {
    id,
    schema,
    validate,
    parse(value, opts) {
      const issues = validate(value, opts);
      if (issues.length > 0) throw new SpecError(issues, { subject: opts?.source?.file ?? opts?.file ?? id });
      return value as T;
    },
    is: (value): value is never => validate(value).length === 0,
  };
}

/** Prefix, locate and sort issues. Shared by every validator. */
export function finish(issues: SpecIssue[], opts: ValidateOptions = {}): SpecIssue[] {
  const at = opts.at ?? [];
  const out = issues.map((i) => {
    const segs = [...at, ...parseIssuePath(i.path)];
    const issue: SpecIssue = { ...i, path: formatPath(segs) };
    const file = opts.source?.file ?? opts.file;
    if (file !== undefined) issue.file = file;
    if (opts.source) {
      const part = i.code === "unknown_key" || i.code === "mixed_keys" || i.code === "suspicious_key" ? "key" : "value";
      let loc = opts.source.locate(segs, part);
      for (let n = segs.length - 1; !loc && n >= 0; n--) loc = opts.source.locate(segs.slice(0, n), "value");
      if (loc) {
        issue.line = loc.line;
        issue.column = loc.column;
      }
    }
    return issue;
  });
  return out.sort(
    (a, b) => compareCodePoints(a.path, b.path) || compareCodePoints(a.code, b.code) || compareCodePoints(a.message, b.message),
  );
}

/** Parse an issue path (`a.b[0]["c d"]`) back to segments. */
export function parseIssuePath(path: string): PathSegment[] {
  const segs: PathSegment[] = [];
  const re = /\.?([A-Za-z_][A-Za-z0-9_]*)|\[(\d+)\]|\[("(?:[^"\\]|\\.)*")\]/gy;
  let m: RegExpExecArray | null;
  let last = 0;
  while ((m = re.exec(path)) !== null) {
    if (m[1] !== undefined) segs.push(m[1]);
    else if (m[2] !== undefined) segs.push(Number(m[2]));
    else segs.push(JSON.parse(m[3] as string) as string);
    last = re.lastIndex;
  }
  if (last !== path.length) throw new Error(`invalid issue path ${path}`);
  return segs;
}

function pointerSegments(pointer: string, root: unknown): PathSegment[] {
  if (pointer === "") return [];
  const segs: PathSegment[] = [];
  let node: unknown = root;
  for (const raw of pointer.slice(1).split("/")) {
    const token = raw.replace(/~1/g, "/").replace(/~0/g, "~");
    if (Array.isArray(node)) {
      segs.push(Number(token));
      node = node[Number(token)];
    } else {
      segs.push(token);
      node = isPlainObject(node) ? node[token] : undefined;
    }
  }
  return segs;
}

function at(root: unknown, segs: readonly PathSegment[]): unknown {
  let node = root;
  for (const s of segs) node = (node as Record<string | number, unknown> | undefined)?.[s];
  return node;
}

function resolveSchemaPath(schema: Record<string, unknown>, schemaPath: string): Record<string, unknown> | undefined {
  let node: unknown = schema;
  for (const raw of schemaPath.replace(/^#\/?/, "").split("/").filter(Boolean)) {
    node = isPlainObject(node) ? node[decodeURIComponent(raw).replace(/~1/g, "/").replace(/~0/g, "~")] : undefined;
  }
  return isPlainObject(node) ? node : undefined;
}

/** The single message table. Python's `_issue_from_error` produces the same text. */
export function issueMessage(keyword: string, params: Record<string, unknown>, value: unknown): { code: string; message: string } {
  const n = (k: string) => formatNumber(params[k] as number);
  switch (keyword) {
    case "type": {
      const t = params.type;
      return { code: "type", message: `expected ${Array.isArray(t) ? t.join(" or ") : String(t)}, got ${jsonType(value)}` };
    }
    case "enum":
      return { code: "enum", message: `expected one of ${(params.allowedValues as unknown[]).map(formatValue).join(", ")}` };
    case "const":
      return { code: "const", message: `expected ${formatValue(params.allowedValue)}` };
    case "minimum":
      return { code: "minimum", message: `expected >= ${n("limit")}` };
    case "maximum":
      return { code: "maximum", message: `expected <= ${n("limit")}` };
    case "exclusiveMinimum":
      return { code: "exclusive_minimum", message: `expected > ${n("limit")}` };
    case "exclusiveMaximum":
      return { code: "exclusive_maximum", message: `expected < ${n("limit")}` };
    case "minLength":
      return { code: "min_length", message: `expected at least ${n("limit")} character${params.limit === 1 ? "" : "s"}` };
    case "minItems":
      return { code: "min_items", message: `expected at least ${n("limit")} item${params.limit === 1 ? "" : "s"}` };
    case "minProperties":
      return { code: "min_properties", message: `expected at least ${n("limit")} key${params.limit === 1 ? "" : "s"}` };
    case "pattern":
      return { code: "pattern", message: `expected to match /${String(params.pattern)}/` };
    default:
      return { code: keyword.replace(/[A-Z]/g, (c) => `_${c.toLowerCase()}`), message: `failed ${keyword}` };
  }
}

/** ajv errors to issues. Exported for packages that run ajv themselves. */
export function normalizeAjvErrors(errors: readonly AjvError[], value: unknown, schema: Record<string, unknown>): SpecIssue[] {
  const out: SpecIssue[] = [];
  const seen = new Set<string>();
  for (const e of errors) {
    if (e.keyword === "if") continue;
    const segs = pointerSegments(e.instancePath, value);
    let issue: SpecIssue;
    if (e.keyword === "required") {
      issue = { path: formatPath([...segs, e.params.missingProperty as string]), code: "required", message: "missing" };
    } else if (e.keyword === "additionalProperties") {
      const key = e.params.additionalProperty as string;
      const parent = resolveSchemaPath(schema, e.schemaPath.replace(/\/additionalProperties$/, ""));
      const suggestion = isPlainObject(parent?.properties) ? didYouMean(key, Object.keys(parent.properties)) : undefined;
      issue = { path: formatPath([...segs, key]), code: "unknown_key", message: "unknown key", ...(suggestion ? { suggestion } : {}) };
    } else {
      issue = { path: formatPath(segs), ...issueMessage(e.keyword, e.params, at(value, segs)) };
    }
    const key = `${issue.path}\u0000${issue.code}`;
    if (!seen.has(key)) {
      seen.add(key);
      out.push(issue);
    }
  }
  return out;
}

// ---------------------------------------------------------------- core validators

const rangeRefine = (v: unknown): SpecIssue[] =>
  isPlainObject(v) && typeof v.min === "number" && typeof v.max === "number" && v.min > v.max
    ? [{ path: "", code: "range_order", message: "min must be <= max" }]
    : [];

const matcherValidator: Validator<Matcher> = {
  id: "matcher/v1",
  schema: schemas["matcher/v1"],
  validate(value, opts = {}) {
    try {
      compileMatcher(value);
      return [];
    } catch (err) {
      if (err instanceof SpecError) return finish([...err.issues], opts);
      throw err;
    }
  },
  parse(value, opts) {
    const issues = this.validate(value, opts);
    if (issues.length > 0)
      throw new SpecError(issues, { code: "core.matcher_invalid", subject: opts?.source?.file ?? opts?.file ?? "matcher/v1" });
    return value as Matcher;
  },
  is(value): value is Matcher {
    return this.validate(value).length === 0;
  },
};

/** The value type of each core schema. */
export interface SchemaTypes {
  "trajectory/v1": Trajectory;
  "invariant/v1": Invariant;
  "matcher/v1": Matcher;
  "range/v1": Range;
  "budget/v1": Budget;
  "tool/v1": ToolDescriptor;
}

/** Core's validators by schema id. */
export const validators: { readonly [K in SchemaId]: Validator<SchemaTypes[K]> } = {
  "budget/v1": defineValidator<Budget>({ id: "budget/v1", schema: schemas["budget/v1"], check: compiled.budget_v1 }),
  // Structure only; parseInvariants (@viewportai/core/invariants) adds names, paths, globs and durations.
  "invariant/v1": defineValidator<Invariant>({ id: "invariant/v1", schema: schemas["invariant/v1"], check: compiled.invariant_v1 }),
  "matcher/v1": matcherValidator,
  "range/v1": defineValidator<Range>({ id: "range/v1", schema: schemas["range/v1"], check: compiled.range_v1, refine: rangeRefine }),
  "tool/v1": defineValidator<ToolDescriptor>({ id: "tool/v1", schema: schemas["tool/v1"], check: compiled.tool_v1 }),
  "trajectory/v1": defineValidator<Trajectory>({ id: "trajectory/v1", schema: schemas["trajectory/v1"], check: compiled.trajectory_v1 }),
};

/** Validate a value against a core schema. Returns every issue, sorted; empty means valid. */
export function validate(id: SchemaId, value: unknown, options?: ValidateOptions): SpecIssue[] {
  return validators[id].validate(value, options);
}

/** Validate and return the value typed, or throw `SpecError`. */
export function parse<K extends SchemaId>(id: K, value: unknown, options?: ValidateOptions): SchemaTypes[K] {
  return validators[id].parse(value, options) as SchemaTypes[K];
}
