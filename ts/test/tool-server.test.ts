import { readFileSync } from "node:fs";
import { describe, expect, it, vi } from "vitest";
import { ViewportError } from "../src/errors.js";
import type { Event } from "../src/generated/types.js";
import { withSink } from "../src/sink.js";
import { defineTool, type ToolServed, toolMiddleware, withToolServer, wrapTool } from "../src/tool.js";

const v = JSON.parse(readFileSync(new URL("../../spec/conformance/tool-server/serve.json", import.meta.url), "utf8")) as {
  input_schema: Record<string, unknown>;
  cases: Array<{
    name: string;
    args: unknown;
    executes: unknown;
    servers: unknown[];
    gate?: string;
    expect: unknown;
    asked: boolean[];
  }>;
};

describe("tool servers (shared with Python)", () => {
  for (const c of v.cases)
    it(c.name, async () => {
      const lookup = defineTool({ name: "lookup", input_schema: v.input_schema, execute: () => c.executes });
      const gate = toolMiddleware(async (_call, next) => {
        if (c.gate === "deny") throw new ViewportError("hitl.denied", "denied");
        return next();
      });
      const asked = c.servers.map(() => false);
      const events: Event[] = [];
      let run = async () => {
        try {
          await wrapTool(gate(lookup)).execute(c.args);
        } catch (err) {
          if (!(err instanceof ViewportError)) throw err;
        }
      };
      for (let i = c.servers.length - 1; i >= 0; i--) {
        const inner = run;
        run = () =>
          withToolServer((call) => {
            asked[i] = true;
            expect(call).toEqual({ tool_name: "lookup", args: c.args });
            return c.servers[i] as ToolServed | null; // null runs the tool, as in Python
          }, inner);
      }
      await withSink((e: Event) => events.push(e), run);
      const final = events.filter((e) => e.type === "tool_call");
      expect(final).toHaveLength(1);
      const { id: _i, started_at: _s, latency_ms: _l, parent_id: _p, ...got } = final[0] as unknown as Record<string, unknown>;
      expect(got).toEqual(c.expect);
      expect(asked).toEqual(c.asked);
    });
});

describe("withToolServer outside a test runner", () => {
  it("warns once, unless acknowledged", () => {
    const saved = { VITEST: process.env.VITEST, NODE_ENV: process.env.NODE_ENV };
    const warn = vi.spyOn(console, "warn").mockImplementation(() => {});
    delete process.env.VITEST;
    delete process.env.NODE_ENV;
    try {
      withToolServer(
        () => undefined,
        () => 1,
        { warn: false },
      );
      withToolServer(
        () => undefined,
        () =>
          withToolServer(
            () => undefined,
            () => 1,
          ),
      );
      expect(warn.mock.calls).toEqual([["viewport: a tool server is answering tool calls instead of running the tools (withToolServer)"]]);
    } finally {
      Object.assign(process.env, saved);
      warn.mockRestore();
    }
  });
});
