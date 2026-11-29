/**
 * The Matcher engine (matcher/v1). One engine shared by Test expectations and HITL policy conditions, with a
 * line-for-line Python twin. Conformance vectors pin verdicts, failure paths and messages.
 *
 *   literal               deep equality
 *   [m1, m2]              an array of the same length, element by element
 *   { op: ..., ... }      every operator passes (all keys are operators)
 *   { field: m, ... }     partial field pattern (no key is an operator)
 *
 * Specs are validated once by `compileMatcher` (did-you-mean, RE2, JSONPath, typo detection). A compiled matcher
 * is immutable and safe to share.
 */

import { SpecError, type SpecIssue, ViewportError } from "./errors.js";
import { foldCase } from "./fold.js";
import {
  codePointLength,
  deepEqual,
  formatNumber,
  formatValue,
  hasLoneSurrogate,
  isInteger,
  isPlainObject,
  isUnsafeInteger,
  jsonType,
  parseJson,
} from "./json.js";
import { type CompiledJsonSchema, compileJsonSchema } from "./jsonschema.js";
import { formatPath, type JsonPathSelector, joinPath, type PathSegment, selectNodes, staticPrefix, tryParsePath } from "./path.js";
import { formatRange, inRange, type Range, rangeIssues } from "./range.js";
import { type CompiledRegex, tryCompileRegex } from "./regex.js";
import { didYouMean, editDistance } from "./suggest.js";

// ---------------------------------------------------------------- spec types

/** JSON type names accepted by `is`. */
export type MatcherType = "string" | "number" | "integer" | "boolean" | "object" | "array" | "null";

/** Options for the `judge` operator. */
export interface JudgeSpec {
  /** What a passing value looks like, in plain language. */
  rubric: string;
  /** Minimum score (0 to 1). When both this and the verdict's score exist, the score decides. */
  threshold?: number;
  /** Which judge to use. Default: `default`. */
  judge?: string;
  /** Passed through to the judge. */
  options?: Record<string, unknown>;
}

/** An object whose keys are all operators. */
export interface MatcherOperators {
  /** Deep equality (exact, not partial). */
  equals?: unknown;
  /** The value is an object and each listed field matches. Extra fields are allowed. */
  fields?: Record<string, Matcher>;
  /** JSON type. `integer` is a finite number with no fraction. */
  is?: MatcherType;
  /** `true`: present (null counts as present). `false`: missing. */
  exists?: boolean;
  /** Code points of a string, items of an array, or keys of an object. */
  len?: Range;
  gt?: number;
  gte?: number;
  lt?: number;
  lte?: number;
  /** String value: substring (operand must be a string). Array value: some element matches. */
  contains?: Matcher;
  /** A string or array value that does not satisfy `contains`. */
  not_contains?: Matcher;
  /** Substring under Unicode simple case folding. */
  icontains?: string;
  starts_with?: string;
  ends_with?: string;
  /** RE2 pattern, searched (unanchored). Flags: i, m, s. */
  regex?: string | { pattern: string; flags?: string };
  /** Anchored glob on a string: `*` any run of characters, `?` one code point, `[abc]` `[a-z]` `[!a-z]` classes, `\\` escapes. */
  glob?: string;
  /** JSON Schema 2020-12 (supported subset). A string value is parsed as JSON first. */
  json_schema?: Record<string, unknown>;
  /** JSONPath to matcher. Every selected node must match; nothing selected means the value is missing. */
  jsonpath?: Record<string, Matcher>;
  any_of?: Matcher[];
  all_of?: Matcher[];
  not?: Matcher;
  /** Graded by the Judge you pass to `matchAsync`. */
  judge?: JudgeSpec;
}

/** A matcher spec: plain data, identical in YAML, JSON, TypeScript and Python. */
export type Matcher = string | number | boolean | null | Matcher[] | MatcherOperators | { [field: string]: Matcher };

/** Every operator, in evaluation order. */
export const MATCHER_OPERATORS = [
  "equals",
  "fields",
  "is",
  "exists",
  "len",
  "gt",
  "gte",
  "lt",
  "lte",
  "contains",
  "not_contains",
  "icontains",
  "starts_with",
  "ends_with",
  "regex",
  "glob",
  "json_schema",
  "jsonpath",
  "any_of",
  "all_of",
  "not",
  "judge",
] as const;
export type MatcherOperator = (typeof MATCHER_OPERATORS)[number];

const OPERATORS: ReadonlySet<string> = new Set(MATCHER_OPERATORS);
const TYPES: ReadonlySet<string> = new Set(["string", "number", "integer", "boolean", "object", "array", "null"]);
/** Operator names before matcher/v1 was finalized. Used only for hints. */
const OLD_NAMES: Readonly<Record<string, string>> = { type: "is", path: "jsonpath", length: "len", schema: "json_schema" };
const TYPO_CANDIDATES = MATCHER_OPERATORS.filter((o) => o.length >= 5);
/** Case, `_` and `-` folded away: `anyOf`, `ANY-OF` and `any_of` are one operator written differently. */
const normalizeKey = (k: string) => k.toLowerCase().replace(/[_-]/g, "");
const BY_NORMALIZED: ReadonlyMap<string, MatcherOperator> = new Map(MATCHER_OPERATORS.map((o) => [normalizeKey(o), o]));
const WELL_FORMED = "expected a well-formed string";
const notJson = (v: unknown) => `expected JSON, got ${formatValue(v)}`;
/** The tail of every "looks like an operator" hint. */
const useFields = (key: string) => `; to match a field named "${key}", use { fields: { ${key}: ... } }`;
const NEEDS_ASYNC = "judge needs matchAsync()";

// ---------------------------------------------------------------- results and judges

/** `pass`, `fail`, or `unknown` (undecidable: a typed operator met the wrong JSON type). */
export type MatchStatus = "pass" | "fail" | "unknown";

export interface MatchFailure {
  /** Concrete location inside the value (`items[2].id`), `""` for the value itself. */
  path: string;
  /** `fail` (answered no) or `unknown` (could not be decided). */
  status: "fail" | "unknown";
  /** The operator that failed: `equals` for literals, `exists` for missing values, `fields` / `array` for shapes. */
  operator: string;
  /** What went wrong. Identical across languages. */
  message: string;
}

export interface MatchResult {
  /** Kleene tri-state outcome. HITL treats `unknown` as matching deny and ask rules and not matching allow rules. */
  readonly status: MatchStatus;
  /** `status === "pass"`. */
  readonly passed: boolean;
  readonly failures: readonly MatchFailure[];
  /** Failures, one per line (`path: message`), or `matched`. */
  readonly message: string;
}

export interface JudgeRequest {
  rubric: string;
  threshold?: number;
  /** The judge name the spec asked for (`default` when omitted). */
  judge: string;
  options?: Record<string, unknown>;
  /** The value under judgment. */
  value: unknown;
  /** Where the value is, in failure-path notation. */
  path: string;
  signal?: AbortSignal;
}

export interface JudgeVerdict {
  passed: boolean;
  /** 0 to 1. */
  score?: number;
  reason?: string;
}

/** Grades `judge` operators. Core ships no LLM code; Evals provides LLM judges. */
export type Judge = (request: JudgeRequest) => Promise<JudgeVerdict>;

export interface MatchOptions {
  /** One judge for every name, or judges by name (`default` when a spec names none). */
  judge?: Judge | Readonly<Record<string, Judge>>;
  signal?: AbortSignal;
}

export interface CompileOptions {
  /** Prefix for issue paths, e.g. `expect.output`. */
  at?: string;
  /** Allowed operators (default: all). Others are a load error, e.g. `judge` in a HITL policy. */
  operators?: Iterable<MatcherOperator>;
  /** Reported on issues, e.g. `evals/refund.yaml`. */
  file?: string;
  /**
   * `json_schema` and `jsonpath` read a string value as a JSON document (default `true`, what Evals wants for model
   * output). `false` checks the string itself: the mode for HITL policy conditions, where a tool argument that
   * happens to hold JSON text must not be read as an object. Fixed at compile time, so a policy digest covers it.
   */
  parseJsonStrings?: boolean;
}

export interface CompiledMatcher {
  /** The spec this was compiled from. */
  readonly spec: Matcher;
  /** True when the spec contains a `judge` operator, so only `matchAsync` can evaluate it. */
  readonly usesJudge: boolean;
  /** The compile options that change outcomes (a policy digest covers them). */
  readonly options: { readonly parseJsonStrings: boolean };
  /** Synchronous match. `undefined` is a missing value, as for object keys. Throws `core.matcher_async` when `usesJudge`. */
  match(value: unknown): MatchResult;
  matchAsync(value: unknown, options?: MatchOptions): Promise<MatchResult>;
}

// ---------------------------------------------------------------- compiled form

type Node =
  | { k: "literal"; value: unknown }
  | { k: "array"; items: Node[] }
  | { k: "fields"; fields: Array<[string, Node]> }
  | { k: "ops"; ops: Op[] };

type Op =
  | { op: "equals"; value: unknown }
  | { op: "fields"; node: Node & { k: "fields" } }
  | { op: "is"; type: string }
  | { op: "exists"; value: boolean }
  | { op: "len"; range: Range }
  | { op: "gt" | "gte" | "lt" | "lte"; bound: number }
  | { op: "contains" | "not_contains"; node: Node; raw: unknown }
  | { op: "icontains"; needle: string; folded: string }
  | { op: "starts_with" | "ends_with"; text: string }
  | { op: "regex"; re: CompiledRegex }
  | { op: "glob"; pattern: string; re: CompiledRegex; path: boolean }
  | { op: "json_schema"; schema: CompiledJsonSchema; parse: boolean; text?: boolean }
  | { op: "jsonpath"; paths: Array<{ expr: string; selectors: JsonPathSelector[]; node: Node }>; parse: boolean }
  | { op: "any_of" | "all_of"; nodes: Node[] }
  | { op: "not"; node: Node; raw: unknown }
  | { op: "judge"; spec: JudgeSpec };

class Compiler {
  readonly issues: SpecIssue[] = [];
  usesJudge = false;
  constructor(
    private readonly at: string,
    private readonly allowed: ReadonlySet<string> | undefined,
    readonly parse: boolean,
  ) {}

  private issue(segs: PathSegment[], code: string, message: string, suggestion?: string) {
    this.issues.push({ path: joinPath(this.at, formatPath(segs)), code, message, ...(suggestion ? { suggestion } : {}) });
  }

  private typeIssue(segs: PathSegment[], expected: string, v: unknown) {
    this.issue(segs, "type", `expected ${expected}, got ${jsonType(v)}`);
  }

  /** Walk any JSON operand for integers both languages cannot represent. */
  private checkJson(v: unknown, segs: PathSegment[]): void {
    if (isUnsafeInteger(v)) this.issue(segs, "unsafe_integer", "integer outside +/-(2^53 - 1); quote it as a string");
    else if (typeof v === "number" && !Number.isFinite(v)) this.issue(segs, "type", "expected a finite number");
    else if (Array.isArray(v)) for (let i = 0; i < v.length; i++) this.checkJson(v[i], [...segs, i]);
    else if (isPlainObject(v)) for (const [k, x] of Object.entries(v)) this.checkJson(x, [...segs, k]);
  }

  node(spec: unknown, segs: PathSegment[]): Node {
    if (Array.isArray(spec)) return { k: "array", items: spec.map((s, i) => this.node(s, [...segs, i])) };
    if (isPlainObject(spec)) {
      const keys = Object.keys(spec).filter((k) => spec[k] !== undefined);
      const ops = keys.filter((k) => OPERATORS.has(k));
      if (ops.length === 0) return this.pattern(spec, keys, segs, true);
      const others = keys.filter((k) => !OPERATORS.has(k));
      for (const k of others) {
        this.issue(
          [...segs, k],
          "mixed_keys",
          "not an operator; an object that uses operators cannot also list fields (wrap fields in `fields`)",
          (Object.hasOwn(OLD_NAMES, k) ? OLD_NAMES[k] : undefined) ?? didYouMean(k, MATCHER_OPERATORS),
        );
      }
      if (this.allowed)
        for (const o of ops)
          if (!this.allowed.has(o)) this.issue([...segs, o], "operator_not_allowed", `operator "${o}" is not allowed here`);
      return { k: "ops", ops: MATCHER_OPERATORS.filter((o) => ops.includes(o)).map((o) => this.op(o, spec[o], [...segs, o])) };
    }
    if (typeof spec === "string" || typeof spec === "boolean" || spec === null || typeof spec === "number") {
      this.checkJson(spec, segs);
      return { k: "literal", value: spec };
    }
    this.issue(segs, "type", `expected a JSON value, got ${jsonType(spec)}`);
    return { k: "literal", value: null };
  }

  private pattern(spec: Record<string, unknown>, keys: string[], segs: PathSegment[], lint: boolean): Node & { k: "fields" } {
    const fields: Array<[string, Node]> = [];
    for (const k of keys) {
      if (lint) {
        const hint = this.suspicious(k, spec[k]);
        if (hint) {
          this.issue([...segs, k], "suspicious_key", hint.message, hint.suggestion);
          continue;
        }
      }
      fields.push([k, this.node(spec[k], [...segs, k])]);
    }
    return { k: "fields", fields };
  }

  /** A field-pattern key that is almost certainly a misspelled or renamed operator. `fields` skips this. */
  private suspicious(key: string, operand: unknown): { message: string; suggestion: string } | undefined {
    const renamed = Object.hasOwn(OLD_NAMES, key) ? OLD_NAMES[key] : undefined;
    if (renamed !== undefined && oldNameShape(key, operand)) {
      return {
        message: `"${key}" is a field pattern here, but its value looks like the operator "${renamed}"` + useFields(key),
        suggestion: renamed,
      };
    }
    const spelled = BY_NORMALIZED.get(normalizeKey(key));
    if (spelled !== undefined)
      return {
        message: `looks like the operator "${spelled}" written differently` + useFields(key),
        suggestion: spelled,
      };
    for (const op of TYPO_CANDIDATES) {
      if (editDistance(key, op) === 1)
        return {
          message: `looks like a misspelled operator` + useFields(key),
          suggestion: op,
        };
    }
    return undefined;
  }

  private op(name: MatcherOperator, v: unknown, segs: PathSegment[]): Op {
    const str = (): string => {
      if (typeof v !== "string") this.typeIssue(segs, "string", v);
      else if (hasLoneSurrogate(v)) this.issue(segs, "type", WELL_FORMED);
      return typeof v === "string" ? v : "";
    };
    const num = (): number => {
      if (typeof v !== "number") this.typeIssue(segs, "number", v);
      else this.checkJson(v, segs);
      return typeof v === "number" ? v : 0;
    };
    const list = (): Node[] => {
      if (!Array.isArray(v)) {
        this.typeIssue(segs, "array", v);
        return [];
      }
      if (v.length === 0) this.issue(segs, "min_items", "expected at least 1 item");
      return v.map((m, i) => this.node(m, [...segs, i]));
    };
    switch (name) {
      case "equals":
        this.checkJson(v, segs);
        return { op: name, value: v };
      case "fields":
        if (!isPlainObject(v)) this.typeIssue(segs, "object", v);
        return {
          op: name,
          node: this.pattern(
            isPlainObject(v) ? v : {},
            isPlainObject(v) ? Object.keys(v).filter((k) => v[k] !== undefined) : [],
            segs,
            false,
          ),
        };
      case "is":
        if (typeof v !== "string" || !TYPES.has(v))
          this.issue(segs, "enum", `expected one of ${[...TYPES].map((t) => JSON.stringify(t)).join(", ")}`);
        return { op: name, type: typeof v === "string" ? v : "" };
      case "exists":
        if (typeof v !== "boolean") this.typeIssue(segs, "boolean", v);
        return { op: name, value: v === true };
      case "len": {
        const issues = rangeIssues(v, joinPath(this.at, formatPath(segs)));
        this.issues.push(...issues);
        return { op: name, range: issues.length ? 0 : (v as Range) };
      }
      case "gt":
      case "gte":
      case "lt":
      case "lte":
        return { op: name, bound: num() };
      case "contains":
        if (typeof v === "string" && hasLoneSurrogate(v)) this.issue(segs, "type", WELL_FORMED);
        return { op: name, node: this.node(v, segs), raw: v };
      case "not_contains":
        return { op: name, node: this.node(v, segs), raw: v };
      case "icontains": {
        const needle = str();
        return { op: name, needle, folded: foldCase(needle) };
      }
      case "starts_with":
      case "ends_with":
        return { op: name, text: str() };
      case "regex": {
        let pattern = "";
        let flags = "";
        let at = segs;
        if (typeof v === "string") pattern = v;
        else if (isPlainObject(v)) {
          at = [...segs, "pattern"];
          for (const k of Object.keys(v))
            if (k !== "pattern" && k !== "flags")
              this.issue([...segs, k], "unknown_key", "unknown key", didYouMean(k, ["flags", "pattern"]));
          if (!("pattern" in v)) this.issue([...segs, "pattern"], "required", "missing");
          else if (typeof v.pattern !== "string") this.typeIssue([...segs, "pattern"], "string", v.pattern);
          else pattern = v.pattern;
          if ("flags" in v && typeof v.flags !== "string") this.typeIssue([...segs, "flags"], "string", v.flags);
          else if (typeof v.flags === "string") flags = v.flags;
        } else this.typeIssue(segs, "string or object", v);
        if (hasLoneSurrogate(pattern)) {
          this.issue(at, "type", WELL_FORMED);
          return { op: name, re: { pattern, flags, test: () => false } };
        }
        const re = tryCompileRegex(pattern, flags);
        if (typeof re === "string") {
          this.issue(segs, "regex_invalid", re);
          return { op: name, re: { pattern, flags, test: () => false } };
        }
        return { op: name, re };
      }
      case "glob": {
        const pattern = str();
        // A pattern with a "/" is a path glob: values are normalized lexically before matching (normalizePath).
        const path = pattern.includes("/");
        const never = { op: name, pattern, re: { pattern, flags: "", test: () => false }, path } as const;
        if (path && pattern.split("/").includes("..")) {
          this.issue(segs, "glob_invalid", 'invalid glob: a path glob may not contain a ".." segment');
          return never;
        }
        const source = path ? (normalizePath(pattern) as string) : pattern;
        const re = hasLoneSurrogate(pattern) ? never.re : globToRegex(source, path);
        if (typeof re === "string") {
          this.issue(segs, "glob_invalid", re);
          return never;
        }
        return { op: name, pattern, re, path };
      }
      case "json_schema": {
        if (!isPlainObject(v)) {
          this.typeIssue(segs, "object", v);
          return { op: name, schema: { validate: () => [] }, parse: this.parse };
        }
        const compiled = compileJsonSchema(v);
        if (Array.isArray(compiled)) {
          for (const p of compiled)
            this.issues.push({ path: joinPath(joinPath(this.at, formatPath(segs)), p.path), code: "schema_invalid", message: p.message });
          return { op: name, schema: { validate: () => [] }, parse: this.parse };
        }
        return { op: name, schema: compiled, parse: this.parse, text: v.type === "string" };
      }
      case "jsonpath": {
        if (!isPlainObject(v)) {
          this.typeIssue(segs, "object", v);
          return { op: name, paths: [], parse: this.parse };
        }
        const paths: Array<{ expr: string; selectors: JsonPathSelector[]; node: Node }> = [];
        for (const expr of Object.keys(v)) {
          const parsed = tryParsePath(expr);
          const node = this.node(v[expr], [...segs, expr]);
          if (!parsed.ok) this.issue([...segs, expr], "path_invalid", parsed.message);
          else paths.push({ expr, selectors: parsed.selectors, node });
        }
        return { op: name, paths, parse: this.parse };
      }
      case "any_of":
      case "all_of":
        return { op: name, nodes: list() };
      case "not":
        return { op: name, node: this.node(v, segs), raw: v };
      case "judge": {
        this.usesJudge = true;
        if (!isPlainObject(v)) {
          this.typeIssue(segs, "object", v);
          return { op: name, spec: { rubric: "" } };
        }
        const allowed = ["judge", "options", "rubric", "threshold"];
        for (const k of Object.keys(v))
          if (!allowed.includes(k)) this.issue([...segs, k], "unknown_key", "unknown key", didYouMean(k, allowed));
        if (!("rubric" in v)) this.issue([...segs, "rubric"], "required", "missing");
        else if (typeof v.rubric !== "string") this.typeIssue([...segs, "rubric"], "string", v.rubric);
        else if (v.rubric === "") this.issue([...segs, "rubric"], "min_length", "expected at least 1 character");
        if ("threshold" in v) {
          if (typeof v.threshold !== "number") this.typeIssue([...segs, "threshold"], "number", v.threshold);
          else if (v.threshold < 0) this.issue([...segs, "threshold"], "minimum", "expected >= 0");
          else if (v.threshold > 1) this.issue([...segs, "threshold"], "maximum", "expected <= 1");
        }
        if ("judge" in v && (typeof v.judge !== "string" || v.judge === ""))
          this.issue(
            [...segs, "judge"],
            typeof v.judge === "string" ? "min_length" : "type",
            typeof v.judge === "string" ? "expected at least 1 character" : `expected string, got ${jsonType(v.judge)}`,
          );
        if ("options" in v && !isPlainObject(v.options)) this.typeIssue([...segs, "options"], "object", v.options);
        return { op: name, spec: v as unknown as JudgeSpec };
      }
    }
  }
}

/**
 * Lexical path normalization for path globs, with no filesystem access and no symlink resolution: repeated "/"
 * collapse, "." segments drop, ".." removes the segment before it, and a trailing "/" drops. Returns `undefined`
 * when ".." would climb above the root ("/..") or above the start of a relative path ("a/../.."): the value is
 * outside anything the pattern can name, so the glob is undecidable and fails closed. Only "/" separates segments;
 * a backslash, "%2e%2e" or any other spelling is literal text. An empty relative result is ".".
 */
export function normalizePath(text: string): string | undefined {
  const out: string[] = [];
  for (const seg of text.split("/")) {
    if (seg === "" || seg === ".") continue;
    if (seg !== "..") out.push(seg);
    else if (out.length === 0) return undefined;
    else out.pop();
  }
  const joined = out.join("/");
  return text.startsWith("/") ? `/${joined}` : joined === "" ? "." : joined;
}

/**
 * Translate a glob to an anchored RE2 pattern. `*` matches any run (including none and newlines), `?` one code
 * point, `[...]` a class (`!` or `^` first negates, `a-z` ranges, `]` first is literal), `\\x` the literal x.
 * With `path`, `*`, `?` and negated classes stay inside one segment (never match `/`), a double star matches across
 * segments, and a segment that is only a double star also matches no segment at all, so `/a/`, a double star and
 * `/b` together match `/a/b`. (Written out here, the pattern would close this comment.)
 */
export function globToRegex(glob: string, path = false): CompiledRegex | string {
  const chars = Array.from(glob);
  const lit = (c: string) => (/[\\.+*?()|[\]{}^$-]/.test(c) ? `\\${c}` : c);
  let re = "";
  for (let i = 0; i < chars.length; i++) {
    const c = chars[i] as string;
    if (c === "*" && path) {
      let j = i;
      while (chars[j + 1] === "*") j++;
      if (j === i) re += "[^/]*";
      else if (chars[j + 1] === "/" && (i === 0 || chars[i - 1] === "/")) {
        re += "(?:.*/)?";
        j++;
      } else re += ".*";
      i = j;
    } else if (c === "*") re += ".*";
    else if (c === "?") re += path ? "[^/]" : ".";
    else if (c === "\\") {
      if (i + 1 >= chars.length) return "invalid glob: trailing backslash";
      re += lit(chars[++i] as string);
    } else if (c === "[") {
      let j = i + 1;
      let cls = "";
      if (chars[j] === "!" || chars[j] === "^") {
        cls += "^";
        j++;
      }
      let first = true;
      for (; j < chars.length; j++) {
        const d = chars[j] as string;
        if (d === "]" && !first) break;
        first = false;
        if (d === "\\") {
          if (j + 1 >= chars.length) return "invalid glob: trailing backslash";
          cls += lit(chars[++j] as string);
        } else if (d === "-" && cls !== "" && cls !== "^" && chars[j + 1] !== "]" && j + 1 < chars.length) cls += "-";
        else cls += lit(d);
      }
      if (j >= chars.length) return `invalid glob: unclosed "[" at position ${i}`;
      re += `[${cls}${path && cls.startsWith("^") ? "/" : ""}]`;
      i = j;
    } else re += lit(c);
  }
  const compiled = tryCompileRegex(`^(?:${re})$`, "s");
  if (typeof compiled === "string") return `invalid glob: ${compiled}`;
  return { pattern: glob, flags: "", test: compiled.test };
}

function oldNameShape(key: string, v: unknown): boolean {
  switch (key) {
    case "type":
      return typeof v === "string" && TYPES.has(v);
    case "path":
      return isPlainObject(v) && Object.keys(v).length > 0 && Object.keys(v).every((k) => k.startsWith("$"));
    case "length":
      return isPlainObject(v) && Object.keys(v).length > 0 && Object.keys(v).every((k) => k === "min" || k === "max");
    case "schema":
      return isPlainObject(v) && ("$schema" in v || ("type" in v && ("properties" in v || "items" in v || "required" in v)));
  }
  return false;
}

// ---------------------------------------------------------------- evaluation
//
// Tri-state with Kleene logic. Every node yields pass, fail or unknown:
// - unknown: a typed operator met the wrong JSON type (`gt` on a string, `fields` on an array, `regex` on a number)
//   or a JSON-in-string value did not parse. The question cannot be answered, so negating it stays unknown.
// - fail: the question was answered no, including every check against a missing value.
// AND (operator objects, field patterns, arrays, all_of): fail > unknown > pass. OR (any_of, contains over
// arrays): pass > unknown > fail. not: swaps pass and fail, keeps unknown.

const MISSING: unique symbol = Symbol("missing");
type Value = unknown;

/** A pending judge call, yielded by the evaluator so one implementation serves sync and async matching. */
type Pending = { request: Omit<JudgeRequest, "signal"> };
type Failures = MatchFailure[];
type Eval = Generator<Pending, MatchStatus, JudgeVerdict>;

const and = (a: MatchStatus, b: MatchStatus): MatchStatus =>
  a === "fail" || b === "fail" ? "fail" : a === "unknown" || b === "unknown" ? "unknown" : "pass";
const or = (a: MatchStatus, b: MatchStatus): MatchStatus =>
  a === "pass" || b === "pass" ? "pass" : a === "unknown" || b === "unknown" ? "unknown" : "fail";
const negate = (a: MatchStatus): MatchStatus => (a === "pass" ? "fail" : a === "fail" ? "pass" : "unknown");

const show = (v: Value) => (v === MISSING ? "nothing" : formatValue(v));

function record(out: Failures, at: PathSegment[], operator: string, status: "fail" | "unknown", message: string): MatchStatus {
  out.push({ path: formatPath(at), operator, status, message });
  return status;
}

function* evalNode(node: Node, v: Value, at: PathSegment[], out: Failures): Eval {
  switch (node.k) {
    case "literal":
      if (v === MISSING) return record(out, at, "exists", "fail", "missing");
      return deepEqual(v, node.value)
        ? "pass"
        : record(out, at, "equals", "fail", `expected ${formatValue(node.value)}, got ${formatValue(v)}`);
    case "array": {
      if (v === MISSING) return record(out, at, "exists", "fail", "missing");
      if (!Array.isArray(v)) return record(out, at, "array", "unknown", `expected an array, got ${formatValue(v)}`);
      if (v.length !== node.items.length)
        return record(
          out,
          at,
          "array",
          "fail",
          `expected ${formatNumber(node.items.length)} item${node.items.length === 1 ? "" : "s"}, got ${formatNumber(v.length)}`,
        );
      let status: MatchStatus = "pass";
      for (let i = 0; i < node.items.length; i++) status = and(status, yield* evalNode(node.items[i] as Node, v[i], [...at, i], out));
      return status;
    }
    case "fields":
      if (v === MISSING) return record(out, at, "exists", "fail", "missing");
      return yield* evalFields(node, v, at, out);
    case "ops":
      return yield* evalOps(node.ops, v, at, out);
  }
}

function* evalFields(node: Node & { k: "fields" }, v: Value, at: PathSegment[], out: Failures): Eval {
  if (!isPlainObject(v)) return record(out, at, "fields", "unknown", `expected an object, got ${formatValue(v)}`);
  let status: MatchStatus = "pass";
  for (const [k, sub] of node.fields) {
    const child = Object.hasOwn(v, k) && v[k] !== undefined ? v[k] : MISSING;
    status = and(status, yield* evalNode(sub, child, [...at, k], out));
  }
  return status;
}

/** Evaluate without recording, for `not`, `any_of` and `contains`. */
function* probe(node: Node, v: Value, at: PathSegment[]): Eval {
  return yield* evalNode(node, v, at, []);
}

const LOGICAL = new Set(["exists", "not", "any_of", "all_of"]);

function* evalOps(ops: Op[], v: Value, at: PathSegment[], out: Failures): Eval {
  let status: MatchStatus = "pass";
  const add = (s: MatchStatus) => {
    status = and(status, s);
  };
  const bad = (operator: string, s: "fail" | "unknown", message: string) => add(record(out, at, operator, s, message));
  let reportedMissing = false;
  for (const o of ops) {
    if (v === MISSING && !LOGICAL.has(o.op)) {
      if (!reportedMissing) bad("exists", "fail", "missing");
      reportedMissing = true;
      continue;
    }
    switch (o.op) {
      case "equals":
        if (!deepEqual(v, o.value)) bad("equals", "fail", `expected ${formatValue(o.value)}, got ${formatValue(v)}`);
        break;
      case "fields":
        add(yield* evalFields(o.node, v, at, out));
        break;
      case "is":
        if (!(o.type === "integer" ? isInteger(v) : jsonType(v) === o.type)) bad("is", "fail", `expected ${o.type}, got ${jsonType(v)}`);
        break;
      case "exists":
        if (o.value && v === MISSING) {
          if (!reportedMissing) bad("exists", "fail", "missing");
          reportedMissing = true;
        } else if (!o.value && v !== MISSING) bad("exists", "fail", `expected nothing, got ${formatValue(v)}`);
        break;
      case "len": {
        const len =
          typeof v === "string"
            ? codePointLength(v)
            : Array.isArray(v)
              ? v.length
              : isPlainObject(v)
                ? Object.keys(v).filter((k) => v[k] !== undefined).length
                : undefined;
        if (len === undefined) bad("len", "unknown", `expected a string, array or object, got ${formatValue(v)}`);
        else if (!inRange(len, o.range)) bad("len", "fail", `expected length ${formatRange(o.range)}, got ${formatNumber(len)}`);
        break;
      }
      case "gt":
      case "gte":
      case "lt":
      case "lte": {
        if (typeof v !== "number") {
          bad(o.op, "unknown", `expected a number, got ${formatValue(v)}`);
          break;
        }
        const [ok, sym] =
          o.op === "gt"
            ? [v > o.bound, ">"]
            : o.op === "gte"
              ? [v >= o.bound, ">="]
              : o.op === "lt"
                ? [v < o.bound, "<"]
                : [v <= o.bound, "<="];
        if (!ok) bad(o.op, "fail", `expected ${sym} ${formatNumber(o.bound)}, got ${formatNumber(v)}`);
        break;
      }
      case "contains":
      case "not_contains": {
        if (typeof v === "string" && hasLoneSurrogate(v)) {
          bad(o.op, "unknown", `${WELL_FORMED}, got ${formatValue(v)}`);
          break;
        }
        let found: MatchStatus;
        if (typeof v === "string") found = typeof o.raw === "string" ? (v.includes(o.raw) ? "pass" : "fail") : "unknown";
        else if (Array.isArray(v)) {
          found = "fail";
          for (let i = 0; i < v.length && found !== "pass"; i++) found = or(found, yield* probe(o.node, v[i], [...at, i]));
        } else found = "unknown";
        const s = o.op === "contains" ? found : negate(found);
        if (s === "pass") break;
        if (found === "unknown" && typeof v !== "string" && !Array.isArray(v))
          bad(o.op, "unknown", `expected a string or array, got ${formatValue(v)}`);
        else if (found === "unknown" && typeof v === "string")
          bad(o.op, "unknown", `expected a string to look for in a string, got ${formatValue(o.raw)}`);
        else bad(o.op, s, `expected ${o.op === "contains" ? "" : "not "}to contain ${formatValue(o.raw)}, got ${formatValue(v)}`);
        break;
      }
      case "icontains":
      case "starts_with":
      case "ends_with":
      case "regex":
      case "glob": {
        if (typeof v !== "string") {
          bad(o.op, "unknown", `expected a string, got ${formatValue(v)}`);
          break;
        }
        if (hasLoneSurrogate(v)) {
          bad(o.op, "unknown", `${WELL_FORMED}, got ${formatValue(v)}`);
          break;
        }
        if (o.op === "icontains" && !foldCase(v).includes(o.folded))
          bad(o.op, "fail", `expected to contain ${formatValue(o.needle)} ignoring case, got ${formatValue(v)}`);
        if (o.op === "starts_with" && !v.startsWith(o.text))
          bad(o.op, "fail", `expected to start with ${formatValue(o.text)}, got ${formatValue(v)}`);
        if (o.op === "ends_with" && !v.endsWith(o.text))
          bad(o.op, "fail", `expected to end with ${formatValue(o.text)}, got ${formatValue(v)}`);
        if (o.op === "regex" && !o.re.test(v)) bad(o.op, "fail", `expected to match /${o.re.pattern}/${o.re.flags}, got ${formatValue(v)}`);
        if (o.op === "glob") {
          if (v.includes("\0")) {
            bad(o.op, "unknown", `expected a string without NUL characters, got ${formatValue(v)}`);
            break;
          }
          const subject = o.path ? normalizePath(v) : v;
          if (o.path && o.pattern.startsWith("/") && !v.startsWith("/"))
            bad(o.op, "unknown", `expected an absolute path, got ${formatValue(v)}`);
          else if (subject === undefined) bad(o.op, "unknown", `expected a path that stays inside its root, got ${formatValue(v)}`);
          else if (!o.re.test(subject)) bad(o.op, "fail", `expected to match glob ${formatValue(o.pattern)}, got ${formatValue(v)}`);
        }
        break;
      }
      case "json_schema": {
        const doc = jsonDocument(v, o.parse);
        if (!doc.ok) {
          bad(o.op, "unknown", notJson(v));
          break;
        }
        const errors = o.schema.validate(doc.value);
        // Not parsing a string that holds a JSON object or array: undecidable (both pass and fail), so neither a deny
        // nor an allow rule written for the object can be satisfied by its text. Only `type: string` decides it.
        const hidden = isJsonText(v, o.parse) && !(o.text && errors.length === 0);
        if (hidden && errors.length === 0) bad(o.op, "unknown", JSON_TEXT);
        else if (errors[0]?.keyword === "limit") bad(o.op, "unknown", `could not decide: ${errors[0].message}`);
        else if (errors.length > 0) {
          const e = errors[0] as { path: string; message: string };
          const more = errors.length > 1 ? ` (and ${formatNumber(errors.length - 1)} more)` : "";
          const why = `does not match the schema: ${e.path === "" ? "" : `${e.path}: `}${e.message}${more}`;
          bad(o.op, hidden ? "unknown" : "fail", hidden ? `${why} (${JSON_TEXT})` : why);
        }
        break;
      }
      case "jsonpath": {
        const doc = jsonDocument(v, o.parse);
        if (!doc.ok || isJsonText(v, o.parse)) {
          bad(o.op, "unknown", doc.ok ? JSON_TEXT : notJson(v));
          break;
        }
        for (const p of o.paths) {
          const nodes = selectNodes(doc.value, p.selectors);
          if (nodes.length === 0) add(yield* evalNode(p.node, MISSING, [...at, ...staticPrefix(p.selectors)], out));
          for (const n of nodes) add(yield* evalNode(p.node, n.value, [...at, ...n.segments], out));
        }
        break;
      }
      case "any_of": {
        let s: MatchStatus = "fail";
        for (const n of o.nodes) if ((s = or(s, yield* probe(n, v, at))) === "pass") break;
        if (s !== "pass") bad(o.op, s, `expected to match any of ${formatNumber(o.nodes.length)} matchers, got ${show(v)}`);
        break;
      }
      case "all_of":
        for (const n of o.nodes) add(yield* evalNode(n, v, at, out));
        break;
      case "not": {
        const s = negate(yield* probe(o.node, v, at));
        if (s !== "pass")
          bad(
            o.op,
            s,
            s === "unknown"
              ? `cannot decide ${formatValue(o.raw)} for ${show(v)}`
              : `expected not to match ${formatValue(o.raw)}, got ${show(v)}`,
          );
        break;
      }
      case "judge": {
        const sp = o.spec;
        const request: Omit<JudgeRequest, "signal"> = { rubric: sp.rubric, judge: sp.judge ?? "default", value: v, path: formatPath(at) };
        if (sp.threshold !== undefined) request.threshold = sp.threshold;
        if (sp.options !== undefined) request.options = sp.options;
        const verdict: JudgeVerdict = yield { request };
        // A judge is foreign code (often an LLM wrapper): `{ passed: "false" }` must not read as a pass.
        if (
          !isPlainObject(verdict) ||
          typeof verdict.passed !== "boolean" ||
          (verdict.score !== undefined && (typeof verdict.score !== "number" || !Number.isFinite(verdict.score)))
        ) {
          bad("judge", "unknown", `judge "${request.judge}" returned a malformed verdict`);
          break;
        }
        const ok = sp.threshold !== undefined && verdict.score !== undefined ? verdict.score >= sp.threshold : verdict.passed;
        if (!ok) {
          const score =
            verdict.score === undefined
              ? ""
              : ` (score ${formatNumber(verdict.score)}${sp.threshold !== undefined ? ` < ${formatNumber(sp.threshold)}` : ""})`;
          bad("judge", "fail", `judge "${request.judge}" failed${score}${verdict.reason ? `: ${verdict.reason}` : ""}`);
        }
        break;
      }
    }
  }
  return status;
}

const JSON_TEXT = "JSON text, not parsed here";
/** A string holding a JSON object or array, met by a matcher compiled not to parse strings. */
const isJsonText = (v: Value, parse: boolean) => !parse && typeof v === "string" && /^\s*[[{]/.test(v) && parseJson(v).ok;

/** `json_schema` and `jsonpath` read strings as JSON documents, unless compiled not to. */
function jsonDocument(v: Value, parse: boolean): { ok: true; value: unknown } | { ok: false } {
  if (!parse || typeof v !== "string") return { ok: true, value: v };
  // A JSON string with a duplicate key is undecidable, as the YAML loader refuses one: a parser downstream that keeps
  // the first key would act on a value the policy never saw.
  const doc = parseJson(v);
  return doc.ok && hasDuplicateKeys(v) ? { ok: false } : doc;
}

/** Whether valid JSON text repeats a key inside one object (keys compared after decoding escapes). */
function hasDuplicateKeys(text: string): boolean {
  const stack: Array<Set<string> | null> = [];
  let expectKey = false;
  for (let i = 0; i < text.length; i++) {
    const c = text[i];
    if (c === '"') {
      let j = i + 1;
      while (text[j] !== '"') j += text[j] === "\\" ? 2 : 1;
      const top = stack[stack.length - 1];
      if (expectKey && top) {
        const key = JSON.parse(text.slice(i, j + 1)) as string;
        if (top.has(key)) return true;
        top.add(key);
        expectKey = false;
      }
      i = j;
    } else if (c === "{") {
      stack.push(new Set());
      expectKey = true;
    } else if (c === "[") {
      stack.push(null);
      expectKey = false;
    } else if (c === "}" || c === "]") {
      stack.pop();
      expectKey = false;
    } else if (c === ",") expectKey = stack[stack.length - 1] != null;
    else if (c === ":") expectKey = false;
  }
  return false;
}

// ---------------------------------------------------------------- public API

/**
 * NaN and Infinity are not JSON and compare false against everything, so `not: 100` or `not: { lte: 100 }` would
 * pass on them. A value holding one anywhere is undecidable as a whole. Iterative and cycle-safe.
 */
function nonFinite(value: unknown): MatchResult | undefined {
  // Parent links, not copied paths, so a deep value stays linear; the path is built only for a hit.
  type Item = { v: unknown; k?: PathSegment; up?: Item };
  const seen = new Set<unknown>();
  const stack: Item[] = [{ v: value }];
  while (stack.length > 0) {
    const item = stack.pop() as Item;
    const v = item.v;
    if (typeof v === "number" && !Number.isFinite(v)) {
      const at: PathSegment[] = [];
      for (let i: Item | undefined = item; i?.up; i = i.up) at.unshift(i.k as PathSegment);
      return result("unknown", [
        { path: formatPath(at), operator: "is", status: "unknown", message: `${formatNumber(v)} is not a JSON number` },
      ]);
    }
    if (typeof v !== "object" || v === null || seen.has(v)) continue;
    seen.add(v);
    for (const [k, x] of Array.isArray(v) ? v.entries() : Object.entries(v)) stack.push({ v: x, k, up: item });
  }
}

/** A value nested past the stack is undecidable, never a crash and never a pass. Anything else is rethrown. */
function tooDeep(err: unknown): MatchResult {
  if (!(err instanceof RangeError)) throw err;
  return result("unknown", [{ path: "", operator: "limit", status: "unknown", message: TOO_DEEP }]);
}
const TOO_DEEP = "value nested too deeply";

function result(status: MatchStatus, failures: Failures): MatchResult {
  const message =
    status === "pass"
      ? "matched"
      : failures
          .map((f) => `${f.path === "" ? "" : `${f.path}: `}${f.message}${f.status === "unknown" ? " (undecidable)" : ""}`)
          .join("\n");
  return Object.freeze({ status, passed: status === "pass", failures: Object.freeze(failures), message });
}

class Compiled implements CompiledMatcher {
  constructor(
    readonly spec: Matcher,
    readonly usesJudge: boolean,
    private readonly root: Node,
    readonly options: { readonly parseJsonStrings: boolean },
  ) {}

  match(value: unknown): MatchResult {
    if (this.usesJudge) throw new ViewportError("core.matcher_async", NEEDS_ASYNC);
    const out: Failures = [];
    const undecidable = nonFinite(value);
    if (undecidable) return undecidable;
    let step: IteratorResult<{ request: Omit<JudgeRequest, "signal"> }, MatchStatus>;
    try {
      step = evalNode(this.root, value === undefined ? MISSING : value, [], out).next();
    } catch (err) {
      return tooDeep(err);
    }
    if (!step.done) throw new ViewportError("core.matcher_async", NEEDS_ASYNC);
    return result(step.value, out);
  }

  async matchAsync(value: unknown, options: MatchOptions = {}): Promise<MatchResult> {
    const out: Failures = [];
    const undecidable = nonFinite(value);
    if (undecidable) return undecidable;
    const gen = evalNode(this.root, value === undefined ? MISSING : value, [], out);
    let step: IteratorResult<{ request: Omit<JudgeRequest, "signal"> }, MatchStatus>;
    try {
      step = gen.next();
    } catch (err) {
      return tooDeep(err);
    }
    while (!step.done) {
      const { request } = step.value;
      const judges = options.judge;
      const judge =
        typeof judges === "function"
          ? judges
          : judges !== undefined && Object.hasOwn(judges, request.judge)
            ? judges[request.judge]
            : undefined;
      if (!judge)
        throw new ViewportError("core.judge_unavailable", `no judge named "${request.judge}" is configured`, {
          details: { judge: request.judge },
        });
      options.signal?.throwIfAborted();
      const verdict = await judge(options.signal ? { ...request, signal: options.signal } : request);
      try {
        step = gen.next(verdict);
      } catch (err) {
        return tooDeep(err);
      }
    }
    return result(step.value, out);
  }
}

/** Validate and compile a matcher spec. Throws `SpecError` (`core.matcher_invalid`) listing every issue. */
export function compileMatcher(spec: Matcher | unknown, options: CompileOptions = {}): CompiledMatcher {
  const parse = options.parseJsonStrings === undefined ? true : options.parseJsonStrings;
  if (typeof parse !== "boolean") throw new TypeError("parseJsonStrings must be true or false");
  const c = new Compiler(options.at ?? "", options.operators === undefined ? undefined : new Set(options.operators), parse);
  const root = c.node(spec, []);
  if (c.issues.length > 0) {
    const issues = options.file === undefined ? c.issues : c.issues.map((i) => ({ ...i, file: options.file as string }));
    throw new SpecError(issues, { code: "core.matcher_invalid", subject: options.file ?? "matcher" });
  }
  return new Compiled(spec as Matcher, c.usesJudge, root, Object.freeze({ parseJsonStrings: parse }));
}

const isCompiled = (m: unknown): m is CompiledMatcher => m instanceof Compiled;

/** Match a value against a spec (or a compiled matcher). Synchronous; see `matchAsync` for judges. */
export function match(spec: Matcher | CompiledMatcher, value: unknown): MatchResult {
  return (isCompiled(spec) ? spec : compileMatcher(spec)).match(value);
}

/** Match with support for `judge` operators. */
export function matchAsync(spec: Matcher | CompiledMatcher, value: unknown, options?: MatchOptions): Promise<MatchResult> {
  return (isCompiled(spec) ? spec : compileMatcher(spec)).matchAsync(value, options);
}
