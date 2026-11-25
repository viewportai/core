/**
 * `@viewportai/core/vitest` adds `toMatchSpec` to vitest's `expect`.
 *
 * vitest is not a dependency of the examples, so this calls the matcher directly instead of through
 * `expect.extend(matchers)` and `expect(value).toMatchSpec(spec)`; the result is the same `pass` flag.
 * Python twin: examples/python/testing_matchers/main.py (a plain `assert match(spec, value)` under pytest).
 */
// #region vitest-matcher
import { matchers } from "@viewportai/core/vitest";

// In a vitest file: expect.extend(matchers); expect({ amount: 42.5 }).toMatchSpec({ amount: { lte: 100 } });
const result = matchers.toMatchSpec.call({ isNot: false }, { amount: 42.5 }, { amount: { lte: 100 } });
console.log(result.pass); // true
// #endregion vitest-matcher
