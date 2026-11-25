/**
 * JSON semantics shared by Python and TypeScript (FOUNDATIONS 2.5): deep equality, JSON types, number printing,
 * value formatting for messages, and a stable serializer. Conformance vectors pin every function here.
 */

import { ViewportError } from "./errors.js";

/** Any JSON value. */
export type JsonValue = null | boolean | number | string | JsonValue[] | { [key: string]: JsonValue };

/** A JSON type name as used by `is` and JSON Schema. `integer` is reported as `number`. */
export type JsonType = "null" | "boolean" | "number" | "string" | "array" | "object";

/** Largest integer both languages represent exactly: 2^53 - 1. */
export const MAX_SAFE_INTEGER = 9007199254740991;

export const isPlainObject = (v: unknown): v is Record<string, unknown> => typeof v === "object" && v !== null && !Array.isArray(v);

/** The JSON type of a value. Anything that is not JSON reports `typeof`. */
export function jsonType(v: unknown): JsonType | string {
  if (v === null) return "null";
  if (Array.isArray(v)) return "array";
  return typeof v;
}

/** A plain object that holds JSON members: an object literal or a null-prototype object, not a Date, Map or class instance. */
export const isJsonObject = (v: unknown): v is Record<string, unknown> => {
  if (!isPlainObject(v)) return false;
  const p = Object.getPrototypeOf(v);
  return p === Object.prototype || p === null;
};

/** The name of a value's type for messages: the class name for objects (`Date`), else `typeof`. */
export const typeName = (v: unknown): string =>
  typeof v === "object" && v !== null ? ((v.constructor as { name?: string } | undefined)?.name ?? "object") : typeof v;

/** Finite with no fractional part. Booleans are never numbers. */
export const isInteger = (v: unknown): v is number => typeof v === "number" && Number.isInteger(v);

/** An integral number outside +/-(2^53 - 1): a load error in authored documents. */
export const isUnsafeInteger = (v: unknown): boolean => typeof v === "number" && Number.isInteger(v) && Math.abs(v) > MAX_SAFE_INTEGER;

/**
 * Deep equality: key order is irrelevant, array order matters, `null` is not missing, `1 == 1.0`, and booleans
 * never equal numbers. Object keys holding `undefined` count as missing (as in JSON).
 */
export function deepEqual(a: unknown, b: unknown): boolean {
  if (a === b) return true;
  if (Array.isArray(a)) {
    if (!Array.isArray(b) || a.length !== b.length) return false;
    for (let i = 0; i < a.length; i++) if (!deepEqual(a[i], b[i])) return false;
    return true;
  }
  if (isPlainObject(a) && isPlainObject(b)) {
    const ka = Object.keys(a).filter((k) => a[k] !== undefined);
    const kb = Object.keys(b).filter((k) => b[k] !== undefined);
    if (ka.length !== kb.length) return false;
    for (const k of ka) if (!Object.hasOwn(b, k) || !deepEqual(a[k], b[k])) return false;
    return true;
  }
  return false;
}

/** ECMAScript `Number::toString`, in both languages: `1e-7`, `42.5`, `1e+21`, `-0` prints `0`. */
export const formatNumber = (n: number): string => String(n);

/** Compare strings by Unicode code point (which equals UTF-8 byte order), not UTF-16 code unit. */
export function compareCodePoints(a: string, b: string): number {
  const n = Math.min(a.length, b.length);
  for (let i = 0; i < n; i++) {
    const x = a.charCodeAt(i);
    const y = b.charCodeAt(i);
    if (x !== y) return remap(x) - remap(y);
  }
  return a.length - b.length;
}
// Surrogates (D800-DFFF) encode code points above FFFF, so they must sort after E000-FFFF.
const remap = (u: number) => (u >= 0xd800 ? (u < 0xe000 ? u + 0x2000 : u - 0x800) : u);

/** Object keys sorted by code point. */
export const sortedKeys = (o: Record<string, unknown>): string[] => Object.keys(o).sort(compareCodePoints);

/** JSON string literal with minimal escaping (`JSON.stringify` rules, lone surrogates escaped). */
export const quote = (s: string): string => JSON.stringify(s);

const LONE_SURROGATE = /[\uD800-\uDBFF](?![\uDC00-\uDFFF])|(?<![\uD800-\uDBFF])[\uDC00-\uDFFF]/;

/** True when `s` has an unpaired UTF-16 surrogate, so it is not valid Unicode text (and not valid UTF-8). */
export const hasLoneSurrogate = (s: string): boolean => LONE_SURROGATE.test(s);

/** Length in Unicode code points. */
export function codePointLength(s: string): number {
  let n = 0;
  for (let i = 0; i < s.length; i++) {
    const c = s.charCodeAt(i);
    if (c >= 0xd800 && c <= 0xdbff && i + 1 < s.length) {
      const d = s.charCodeAt(i + 1);
      if (d >= 0xdc00 && d <= 0xdfff) i++;
    }
    n++;
  }
  return n;
}

function truncateCodePoints(s: string, max: number): string {
  if (s.length <= max) return s; // fast path: UTF-16 length bounds code point length from above
  const cps = Array.from(s);
  return cps.length <= max ? s : `${cps.slice(0, max - 3).join("")}...`;
}

/** Maximum length of a value rendered in a message, in code points. */
export const FORMAT_VALUE_MAX = 80;

/**
 * Render a value for a human message, identically in both languages: compact JSON with keys sorted by code point,
 * numbers printed per `formatNumber`, truncated to 80 code points with `...`.
 */
export function formatValue(v: unknown): string {
  return truncateCodePoints(render(v), FORMAT_VALUE_MAX);
}

function render(v: unknown): string {
  if (v === undefined) return "undefined";
  if (v === null) return "null";
  if (typeof v === "number") return formatNumber(v);
  if (typeof v === "string") return quote(v);
  if (typeof v === "boolean") return v ? "true" : "false";
  if (Array.isArray(v)) return `[${v.map(render).join(",")}]`;
  if (isPlainObject(v)) {
    return `{${sortedKeys(v)
      .filter((k) => v[k] !== undefined)
      .map((k) => `${quote(k)}:${render(v[k])}`)
      .join(",")}}`;
  }
  return String(v);
}

export interface StableJsonOptions {
  /** Spaces per level. Default: none (one line). Newlines are LF. */
  indent?: number;
}

/**
 * Deterministic JSON: keys sorted by code point, numbers per `formatNumber`, no insignificant whitespace (or
 * `indent` spaces per level). Floats are allowed; use `canonicalJson` for receipt hashing. Throws
 * `core.json_invalid` for values JSON cannot represent (NaN, Infinity, functions, class instances).
 */
export function stableJson(value: unknown, options: StableJsonOptions = {}): string {
  const indent = options.indent ?? 0;
  const out = stringify(value, "", indent, "");
  if (out === undefined) throw jsonInvalid("", "undefined is not JSON");
  return out;
}

function stringify(v: unknown, path: string, indent: number, pad: string): string | undefined {
  if (v === null) return "null";
  if (v === undefined) return undefined;
  switch (typeof v) {
    case "boolean":
      return v ? "true" : "false";
    case "string":
      return quote(v);
    case "number":
      if (!Number.isFinite(v)) throw jsonInvalid(path, `${formatNumber(v)} is not JSON`);
      return formatNumber(v);
  }
  const inner = indent > 0 ? pad + " ".repeat(indent) : "";
  const nl = indent > 0 ? "\n" : "";
  const sep = indent > 0 ? ": " : ":";
  if (Array.isArray(v)) {
    if (v.length === 0) return "[]";
    const items = v.map((x, i) => `${inner}${stringify(x, `${path}[${i}]`, indent, inner) ?? "null"}`);
    return `[${nl}${items.join(`,${nl}`)}${nl}${pad}]`;
  }
  if (isJsonObject(v)) {
    const parts: string[] = [];
    for (const k of sortedKeys(v)) {
      const s = stringify(v[k], `${path}.${k}`, indent, inner);
      if (s !== undefined) parts.push(`${inner}${quote(k)}${sep}${s}`);
    }
    if (parts.length === 0) return "{}";
    return `{${nl}${parts.join(`,${nl}`)}${nl}${pad}}`;
  }
  throw jsonInvalid(path, `a ${typeName(v)} is not JSON`);
}

const jsonInvalid = (path: string, message: string) =>
  new ViewportError("core.json_invalid", `${path === "" ? "value" : path.replace(/^\./, "")}: ${message}`, {
    details: { path },
  });

/**
 * Parse JSON the same way in both languages. Returns `undefined` for invalid JSON (callers report it), never
 * NaN or Infinity.
 */
export function parseJson(text: string): { ok: true; value: unknown } | { ok: false } {
  try {
    return { ok: true, value: JSON.parse(text) };
  } catch {
    return { ok: false };
  }
}
