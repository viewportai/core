/**
 * `@viewportai/core/vitest`: `expect(value).toMatchSpec(spec)` for vitest.
 *
 *   import { expect } from "vitest";
 *   import { matchers } from "@viewportai/core/vitest";
 *   expect.extend(matchers);
 */

import type {} from "vitest";
import { type CompiledMatcher, type Matcher, match } from "../matcher.js";

export const matchers = {
  toMatchSpec(this: { isNot: boolean }, received: unknown, spec: Matcher | CompiledMatcher) {
    const r = match(spec, received);
    return {
      pass: r.passed,
      message: () =>
        this.isNot ? "expected value not to match the spec, but it matched" : `expected value to match the spec:\n${r.message}`,
    };
  },
};

declare module "vitest" {
  interface Matchers<R extends void | Promise<void> = void | Promise<void>, T = unknown> {
    /** The value matches a Viewport matcher spec (sync matchers only; use matchAsync for judges). */
    toMatchSpec(spec: Matcher | CompiledMatcher): R;
  }
}
