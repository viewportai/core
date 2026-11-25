/**
 * Simple case folding from a pinned Unicode table (16.0.0, CaseFolding.txt statuses C and S), so `icontains` gives
 * the same answer in every language and runtime. Not `toLowerCase()` (locale and full-folding differences) and
 * not Python's `casefold()` (full folding: "ß" becomes "ss").
 */

import { CASEFOLD_TABLE } from "./generated/casefold.js";

let table: Map<number, number> | undefined;

function load(): Map<number, number> {
  const m = new Map<number, number>();
  for (const run of CASEFOLD_TABLE.split(";")) {
    const [start, count, step, delta] = run.split(",").map((x) => Number.parseInt(x, 36)) as [number, number, number, number];
    for (let i = 0; i < count; i++) m.set(start + i * step, start + i * step + delta);
  }
  return m;
}

/** Map every code point through Unicode simple case folding. */
export function foldCase(s: string): string {
  table ??= load();
  let out = "";
  for (const ch of s) {
    const cp = ch.codePointAt(0) as number;
    const f = table.get(cp);
    out += f === undefined ? ch : String.fromCodePoint(f);
  }
  return out;
}
