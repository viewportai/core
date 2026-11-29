import { readFileSync } from "node:fs";
import { afterAll, beforeAll, describe, expect, it } from "vitest";
import type { Event } from "../src/generated/types.js";
import { withSink } from "../src/sink.js";
import { defineTool, toolMiddleware, wrapTool } from "../src/tool.js";

const v = JSON.parse(readFileSync(new URL("../../spec/conformance/tool-args/mask.json", import.meta.url), "utf8")) as {
  key: string;
  cases: Array<{
    name: string;
    args: unknown;
    mask: string[];
    substitute?: unknown;
    late?: boolean;
    code?: string;
    expect?: unknown;
    expect_start?: unknown;
  }>;
};

describe("call.mask (shared with Python)", () => {
  let saved: string | undefined;
  beforeAll(() => {
    saved = process.env.VIEWPORT_REDACT_KEY;
    process.env.VIEWPORT_REDACT_KEY = v.key;
  });
  afterAll(() => {
    if (saved === undefined) delete process.env.VIEWPORT_REDACT_KEY;
    else process.env.VIEWPORT_REDACT_KEY = saved;
  });
  for (const c of v.cases)
    it(c.name, async () => {
      const t = defineTool({ name: "t", input_schema: { type: "object" } as Record<string, unknown>, execute: async () => "ok" });
      const mw = toolMiddleware(async function m(call, next) {
        if (c.late) {
          const out = await next();
          call.mask(c.mask);
          return out;
        }
        call.mask(c.mask);
        return c.substitute !== undefined ? next(c.substitute) : next();
      });
      const finals: Event[] = [];
      const starts: Event[] = [];
      let code: string | undefined;
      await withSink({ emit: (e: Event) => finals.push(e), start: (e: Event) => starts.push(e) }, () =>
        wrapTool(t, mw)
          .execute(c.args)
          .catch((e: { code?: string }) => {
            code = e.code;
          }),
      );
      if (c.code !== undefined) {
        expect(code).toBe(c.code);
        return;
      }
      expect((finals[0] as { args?: unknown }).args).toEqual(c.expect);
      expect((starts[0] as { args?: unknown }).args).toEqual(c.expect_start);
    });
});
