/**
 * RE2 regular expressions: linear time, no lookaround or backreferences, identical semantics to
 * Python's google-re2. Flags: i (case-insensitive), m (multi-line), s (dot matches newline).
 */

import { RE2JS } from "re2js";

export interface CompiledRegex {
  readonly pattern: string;
  readonly flags: string;
  /** Unanchored search. */
  test(input: string): boolean;
}

/** Compile or return an error message. Flags are applied as an inline group so both engines see one pattern. */
const QUOTED = "invalid RE2 pattern: \\Q...\\E quoting is not supported; escape each character instead";

export function tryCompileRegex(pattern: string, flags = ""): CompiledRegex | string {
  if (!/^[ims]*$/.test(flags)) return `invalid flags ${JSON.stringify(flags)}: use i, m, s`;
  // re2js and C++ RE2 disagree inside \Q...\E quoting, so both languages refuse it.
  if (/(?<!\\)(?:\\\\)*\\Q/.test(pattern)) return QUOTED;
  const unique = [...new Set(flags)].sort().join("");
  try {
    const re = RE2JS.compile(unique ? `(?${unique})${pattern}` : pattern);
    return { pattern, flags, test: (input) => re.test(input) };
  } catch (err) {
    return `invalid RE2 pattern: ${err instanceof Error ? err.message.replace(/^error parsing regexp: /, "") : String(err)}`;
  }
}
