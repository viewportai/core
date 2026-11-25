/**
 * Paths in two notations:
 * - Issue and failure paths (`expect.tools.calls[0].args`, `["odd key"]`), identical in both languages.
 * - JSONPath queries, a strict subset of RFC 9535: `$`, `.name`, `.*`, `['name']`, `["name"]`, `[n]`, `[-n]`,
 *   `[*]`. No filters, slices, unions or descendant segments.
 */

import { SpecError } from "./errors.js";
import { isPlainObject, MAX_SAFE_INTEGER, quote } from "./json.js";

/** A step into a JSON value: an object key or an array index. */
export type PathSegment = string | number;

const IDENT = /^[A-Za-z_][A-Za-z0-9_]*$/;

/** Format segments as `a.b[0]["odd key"]`. The root is the empty string. */
export function formatPath(segments: readonly PathSegment[]): string {
  let out = "";
  for (const s of segments) {
    if (typeof s === "number") out += `[${s}]`;
    else if (IDENT.test(s)) out += out === "" ? s : `.${s}`;
    else out += `[${quote(s)}]`;
  }
  return out;
}

/** Join a prefix like `expect.output` with a relative path. */
export function joinPath(prefix: string, rel: string): string {
  if (prefix === "") return rel;
  if (rel === "") return prefix;
  return rel.startsWith("[") ? `${prefix}${rel}` : `${prefix}.${rel}`;
}

// ---------------------------------------------------------------- JSONPath

export type JsonPathSelector = { kind: "name"; name: string } | { kind: "index"; index: number } | { kind: "wildcard" };

/** A node selected by a JSONPath query: its concrete location and value. */
export interface PathNode {
  path: string;
  segments: PathSegment[];
  value: unknown;
}

/** Parse result used internally so callers can turn errors into issues at their own location. */
export type ParsedPath = { ok: true; selectors: JsonPathSelector[] } | { ok: false; message: string };

const isBlank = (c: string | undefined) => c === " " || c === "\t" || c === "\n" || c === "\r";
const isAlpha = (c: number) => (c >= 0x41 && c <= 0x5a) || (c >= 0x61 && c <= 0x7a);
const isDigit = (c: number) => c >= 0x30 && c <= 0x39;
const isNameFirst = (c: number) => isAlpha(c) || c === 0x5f || (c >= 0x80 && (c < 0xd800 || c > 0xdfff));

export function tryParsePath(expr: string): ParsedPath {
  const fail = (pos: number, what: string): ParsedPath => ({
    ok: false,
    message: `invalid JSONPath ${quote(expr)} at position ${pos}: ${what}`,
  });
  if (expr[0] !== "$") return fail(0, 'must start with "$"');
  const selectors: JsonPathSelector[] = [];
  let i = 1;
  while (i < expr.length) {
    while (isBlank(expr[i])) i++;
    if (i >= expr.length) break;
    const c = expr[i];
    if (c === ".") {
      i++;
      if (expr[i] === "*") {
        selectors.push({ kind: "wildcard" });
        i++;
        continue;
      }
      const start = i;
      const first = expr.codePointAt(i);
      if (first === undefined || !isNameFirst(first)) return fail(i, "expected a member name or * after .");
      while (i < expr.length) {
        const cp = expr.codePointAt(i) as number;
        if (!(isNameFirst(cp) || isDigit(cp))) break;
        i += cp > 0xffff ? 2 : 1;
      }
      selectors.push({ kind: "name", name: expr.slice(start, i) });
    } else if (c === "[") {
      i++;
      while (isBlank(expr[i])) i++;
      const d = expr[i];
      if (d === "*") {
        selectors.push({ kind: "wildcard" });
        i++;
      } else if (d === "'" || d === '"') {
        const r = readString(expr, i);
        if (typeof r === "string") return fail(i, r);
        selectors.push({ kind: "name", name: r.value });
        i = r.end;
      } else {
        const m = /^-?(?:0|[1-9][0-9]*)/.exec(expr.slice(i));
        if (!m || m[0] === "-0") return fail(i, "expected an index, a quoted name or *");
        const n = Number(m[0]);
        if (Math.abs(n) > MAX_SAFE_INTEGER) return fail(i, "index out of range");
        selectors.push({ kind: "index", index: n });
        i += m[0].length;
      }
      while (isBlank(expr[i])) i++;
      if (expr[i] === ",") return fail(i, "unions are not supported");
      if (expr[i] === ":") return fail(i, "slices are not supported");
      if (expr[i] !== "]") return fail(i, 'expected "]"');
      i++;
    } else {
      return fail(i, `unexpected ${quote(c as string)}`);
    }
  }
  return { ok: true, selectors };
}

const ESCAPES: Record<string, string> = { b: "\b", f: "\f", n: "\n", r: "\r", t: "\t", "/": "/", "\\": "\\" };

function readString(s: string, start: number): { value: string; end: number } | string {
  const q = s[start];
  let out = "";
  let i = start + 1;
  while (i < s.length) {
    const c = s[i] as string;
    if (c === q) return { value: out, end: i + 1 };
    if (c === "\\") {
      const e = s[i + 1];
      if (e === undefined) break;
      if (e === q) out += q;
      else if (e in ESCAPES) out += ESCAPES[e];
      else if (e === "u") {
        const hex = s.slice(i + 2, i + 6);
        if (!/^[0-9A-Fa-f]{4}$/.test(hex)) return "invalid \\u escape";
        const unit = Number.parseInt(hex, 16);
        if (unit >= 0xdc00 && unit <= 0xdfff) return "unpaired surrogate escape";
        if (unit >= 0xd800 && unit <= 0xdbff) {
          const low = /^\\u([Dd][C-Fc-f][0-9A-Fa-f]{2})/.exec(s.slice(i + 6));
          if (!low) return "unpaired surrogate escape";
          out += String.fromCharCode(unit, Number.parseInt(low[1] as string, 16));
          i += 12;
          continue;
        }
        out += String.fromCharCode(unit);
        i += 6;
        continue;
      } else return `invalid escape \\${e}`;
      i += 2;
      continue;
    }
    if (c.charCodeAt(0) < 0x20) return "control character in string";
    out += c;
    i++;
  }
  return "unterminated string";
}

/** Parse a JSONPath expression. Throws `SpecError` (`core.path_invalid`). */
export function parsePath(expr: string): JsonPathSelector[] {
  const r = tryParsePath(expr);
  if (!r.ok) throw new SpecError([{ path: "", code: "path_invalid", message: r.message }], { code: "core.path_invalid" });
  return r.selectors;
}

/** Every node a parsed JSONPath selects, in document order (object members in key order). */
export function selectNodes(root: unknown, selectors: readonly JsonPathSelector[]): PathNode[] {
  let current: Array<{ segments: PathSegment[]; value: unknown }> = [{ segments: [], value: root }];
  for (const sel of selectors) {
    const next: typeof current = [];
    for (const { segments, value } of current) {
      if (sel.kind === "name") {
        if (isPlainObject(value) && Object.hasOwn(value, sel.name) && value[sel.name] !== undefined)
          next.push({ segments: [...segments, sel.name], value: value[sel.name] });
      } else if (sel.kind === "index") {
        if (Array.isArray(value)) {
          const idx = sel.index < 0 ? value.length + sel.index : sel.index;
          if (idx >= 0 && idx < value.length) next.push({ segments: [...segments, idx], value: value[idx] });
        }
      } else if (Array.isArray(value)) {
        for (let idx = 0; idx < value.length; idx++) next.push({ segments: [...segments, idx], value: value[idx] });
      } else if (isPlainObject(value)) {
        for (const k of Object.keys(value)) if (value[k] !== undefined) next.push({ segments: [...segments, k], value: value[k] });
      }
    }
    current = next;
  }
  return current.map((n) => ({ path: formatPath(n.segments), segments: n.segments, value: n.value }));
}

/** Values selected by a JSONPath expression. Throws `SpecError` for an invalid path. */
export const queryPath = (root: unknown, expr: string): unknown[] => selectNodes(root, parsePath(expr)).map((n) => n.value);

/** Nodes (concrete path plus value) selected by a JSONPath expression. */
export const queryPathNodes = (root: unknown, expr: string): PathNode[] => selectNodes(root, parsePath(expr));

/** The segments of a query up to its first wildcard: where a missing value is reported. */
export function staticPrefix(selectors: readonly JsonPathSelector[]): PathSegment[] {
  const out: PathSegment[] = [];
  for (const s of selectors) {
    if (s.kind === "wildcard") break;
    out.push(s.kind === "name" ? s.name : s.index);
  }
  return out;
}
