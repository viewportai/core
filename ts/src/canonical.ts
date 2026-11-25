/**
 * Two deterministic encodings for hashing:
 *
 * - `canonicalJson`: Viewport canonical JSON v1, the `viewport.run_receipt/v1` receipt rules. Strict on purpose:
 *   floats are banned (money is integer micro-USD), integers stay within +/-(2^53 - 1), keys are ASCII snake_case
 *   sorted byte-wise, strings must be well-formed. Use it for receipts and other Viewport-shaped records.
 * - `jcs`: RFC 8785 JSON Canonicalization Scheme, for user data (tool args, skill content) with floats and any
 *   keys. Keys sort by UTF-16 code units and numbers print per ECMAScript, exactly as the RFC specifies, so any
 *   JCS implementation can verify the digests.
 *
 * Both digests are `"sha256:" + hex` and synchronous on every runtime.
 */

import { ViewportError } from "./errors.js";
import { formatNumber, isJsonObject, MAX_SAFE_INTEGER, quote, typeName } from "./json.js";
import { sha256Hex } from "./sha256.js";

const CANONICAL_KEY = /^[a-z][a-z0-9_]*$/;
const LONE_SURROGATE = /[\uD800-\uDBFF](?![\uDC00-\uDFFF])|(?<![\uD800-\uDBFF])[\uDC00-\uDFFF]/;

function invalid(code: string, path: string, message: string): ViewportError {
  return new ViewportError(code, `${path === "" ? "value" : path}: ${message}`, { details: { path } });
}

const child = (path: string, key: string | number) => (typeof key === "number" ? `${path}[${key}]` : path === "" ? key : `${path}.${key}`);

/** Viewport canonical JSON v1. Throws `core.canonical_json_invalid` for anything the rules do not allow. */
export function canonicalJson(value: unknown): string {
  return canon(value, "");
}

function canon(v: unknown, path: string): string {
  const bad = (m: string) => invalid("core.canonical_json_invalid", path, m);
  if (v === null) return "null";
  if (typeof v === "boolean") return v ? "true" : "false";
  if (typeof v === "number") {
    if (!Number.isInteger(v)) throw bad("floats are not allowed in canonical JSON; use scaled integers (e.g. micro-USD)");
    if (Math.abs(v) > MAX_SAFE_INTEGER) throw bad("integer outside +/-(2^53 - 1)");
    return formatNumber(v);
  }
  if (typeof v === "string") {
    if (LONE_SURROGATE.test(v)) throw bad("string contains a lone surrogate");
    return quote(v);
  }
  if (Array.isArray(v)) return `[${v.map((x, i) => canon(x, child(path, i))).join(",")}]`;
  if (isJsonObject(v)) {
    const keys = Object.keys(v)
      .filter((k) => v[k] !== undefined)
      .sort();
    for (const k of keys) if (!CANONICAL_KEY.test(k)) throw bad(`key ${quote(k)} is not ASCII snake_case`);
    return `{${keys.map((k) => `${quote(k)}:${canon(v[k], child(path, k))}`).join(",")}}`;
  }
  throw bad(`${typeName(v)} is not allowed in canonical JSON`);
}

/** `"sha256:" + hex(sha256(canonicalJson(value) + (prev ?? "")))`: the receipt hash chain step. */
export function canonicalDigest(value: unknown, prev?: string | null): string {
  return `sha256:${sha256Hex(canonicalJson(value) + (prev ?? ""))}`;
}

/** RFC 8785 JSON Canonicalization Scheme. Throws `core.jcs_invalid` for NaN, Infinity, lone surrogates, non-JSON. */
export function jcs(value: unknown): string {
  return jcsEncode(value, "");
}

function jcsEncode(v: unknown, path: string): string {
  const bad = (m: string) => invalid("core.jcs_invalid", path, m);
  if (v === null) return "null";
  if (typeof v === "boolean") return v ? "true" : "false";
  if (typeof v === "number") {
    if (!Number.isFinite(v)) throw bad(`${formatNumber(v)} is not JSON`);
    return formatNumber(v);
  }
  if (typeof v === "string") {
    if (LONE_SURROGATE.test(v)) throw bad("string contains a lone surrogate");
    return quote(v);
  }
  if (Array.isArray(v)) return `[${v.map((x, i) => jcsEncode(x, child(path, i))).join(",")}]`;
  if (isJsonObject(v)) {
    // Default sort compares UTF-16 code units, which is exactly what RFC 8785 section 3.2.3 requires.
    const keys = Object.keys(v)
      .filter((k) => v[k] !== undefined)
      .sort();
    for (const k of keys) if (LONE_SURROGATE.test(k)) throw bad(`key ${quote(k)} contains a lone surrogate`);
    return `{${keys.map((k) => `${quote(k)}:${jcsEncode(v[k], child(path, k))}`).join(",")}}`;
  }
  throw bad(`${typeName(v)} is not JSON`);
}

/** `"sha256:" + hex(sha256(jcs(value)))`: the digest for user data. */
export function jcsDigest(value: unknown): string {
  return `sha256:${sha256Hex(jcs(value))}`;
}
