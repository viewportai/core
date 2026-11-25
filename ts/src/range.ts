/** Range: a count constraint. A number means exactly N; `{ min, max }` gives inclusive bounds. */

import type { SpecIssue } from "./errors.js";
import { formatNumber, isInteger, isPlainObject, jsonType } from "./json.js";
import { formatPath, joinPath } from "./path.js";
import { didYouMean } from "./suggest.js";

export type Range = number | { min?: number; max?: number };

/** True when `n` satisfies the range. */
export function inRange(n: number, range: Range): boolean {
  if (typeof range === "number") return n === range;
  return (range.min === undefined || n >= range.min) && (range.max === undefined || n <= range.max);
}

/** `exactly 2`, `1..3`, `>= 1`, `<= 3`. */
export function formatRange(range: Range): string {
  if (typeof range === "number") return `exactly ${formatNumber(range)}`;
  const { min, max } = range;
  if (min !== undefined && max !== undefined) return `${formatNumber(min)}..${formatNumber(max)}`;
  if (min !== undefined) return `>= ${formatNumber(min)}`;
  if (max !== undefined) return `<= ${formatNumber(max)}`;
  return "any";
}

/**
 * Validate an authored Range: a non-negative integer, or `{ min?, max? }` with non-negative integers, at least one
 * key, and `min <= max`. Issue paths are prefixed with `at` (e.g. `expect.model_calls`).
 */
export function rangeIssues(value: unknown, at = ""): SpecIssue[] {
  const path = (seg?: string) => (seg === undefined ? at : joinPath(at, formatPath([seg])));
  const bound = (v: unknown, seg?: string): SpecIssue[] =>
    !isInteger(v)
      ? [{ path: path(seg), code: "type", message: `expected integer, got ${jsonType(v)}` }]
      : v < 0
        ? [{ path: path(seg), code: "minimum", message: "expected >= 0" }]
        : [];
  if (typeof value === "number") return bound(value);
  if (!isPlainObject(value)) return [{ path: path(), code: "type", message: `expected integer or object, got ${jsonType(value)}` }];
  const issues: SpecIssue[] = [];
  const keys = Object.keys(value);
  if (keys.length === 0) issues.push({ path: path(), code: "min_properties", message: "expected at least 1 key" });
  for (const k of keys) {
    if (k === "min" || k === "max") issues.push(...bound(value[k], k));
    else {
      const s = didYouMean(k, ["min", "max"]);
      issues.push({ path: path(k), code: "unknown_key", message: "unknown key", ...(s ? { suggestion: s } : {}) });
    }
  }
  if (issues.length === 0 && isInteger(value.min) && isInteger(value.max) && value.min > value.max)
    issues.push({ path: path(), code: "range_order", message: "min must be <= max" });
  return issues;
}
