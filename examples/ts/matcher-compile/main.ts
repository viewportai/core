/**
 * Compile a matcher once, with checks. Both regions exist in both languages; each docs tab shows one of them.
 * Python twin: examples/python/matcher_compile/main.py.
 */
// #region compile-typo
try {
  compileMatcher({ args: { amount: { lte: 100, contans: "x" } } }, { at: "rules[0].when", file: "policy.yaml" });
} catch (err) {
  console.log((err as SpecError).message);
}

// #endregion compile-typo

// #region compile-allowlist
import { compileMatcher, type SpecError } from "@viewportai/core";

try {
  compileMatcher({ judge: { rubric: "polite" } }, { operators: ["equals", "regex"], at: "rules[0].when" });
} catch (err) {
  console.log((err as SpecError).issues[0]?.code); // operator_not_allowed
}
// #endregion compile-allowlist
