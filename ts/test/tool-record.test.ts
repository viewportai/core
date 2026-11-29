import { readFileSync } from "node:fs";
import { afterAll, beforeAll, describe, expect, it } from "vitest";
import type { Event } from "../src/generated/types.js";
import { withSink } from "../src/sink.js";
import { defineTool, type Tool, type ToolMiddleware, toolMiddleware, wrapTool } from "../src/tool.js";

type Case = {
  name: string;
  args: Record<string, unknown>;
  schema?: Record<string, unknown>;
  outer_next?: unknown;
  mask?: string[];
  plain_set?: Record<string, unknown>;
  body_throws?: string;
  body_returns?: string;
  expect: { args: unknown; substituted_by?: string; error?: string; result?: unknown; thrown?: string };
};
const v = JSON.parse(readFileSync(new URL("../../spec/conformance/tool-args/record.json", import.meta.url), "utf8")) as {
  key: string;
  cases: Case[];
};
const fill = (t: string, a: Record<string, unknown>) => t.replace(/\{(\w+)\}/g, (_, k: string) => String(a[k]));

describe("what a tool_call records (shared with Python)", () => {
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
      const t = defineTool({
        name: "t",
        input_schema: c.schema ?? ({ type: "object" } as Record<string, unknown>),
        execute: async (a: unknown) => {
          const args = a as Record<string, unknown>;
          if (c.body_throws !== undefined) throw new Error(fill(c.body_throws, args));
          return c.body_returns !== undefined ? fill(c.body_returns, args) : "ok";
        },
      });
      const mws: ToolMiddleware[] = [];
      if (c.outer_next !== undefined || c.mask !== undefined)
        mws.push(
          toolMiddleware(async function outer(call, next) {
            if (c.mask !== undefined) call.mask(c.mask);
            return c.outer_next !== undefined ? next(c.outer_next) : next();
          }),
        );
      if (c.plain_set !== undefined)
        mws.push((inner: Tool) => ({ ...inner, execute: (a, ctx) => inner.execute({ ...(a as object), ...c.plain_set }, ctx) }));
      const events: Event[] = [];
      let thrown: string | undefined;
      await withSink(
        (e: Event) => events.push(e),
        () =>
          wrapTool(t, ...mws)
            .execute(c.args)
            .catch((e: Error) => {
              thrown = e.message;
            }),
      );
      const e = events[0] as { args?: unknown; attributes?: Record<string, unknown>; error?: { message: string }; result?: unknown };
      expect(e.args).toEqual(c.expect.args);
      expect(e.attributes?.["viewport.args.substituted_by"]).toEqual(c.expect.substituted_by);
      expect(e.error?.message).toEqual(c.expect.error);
      expect(e.result).toEqual(c.expect.result);
      expect(thrown).toEqual(c.expect.thrown);
    });
});
