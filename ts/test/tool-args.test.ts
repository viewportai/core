import { readFileSync } from "node:fs";
import { describe, expect, it } from "vitest";
import { SpecError } from "../src/errors.js";
import { defineTool } from "../src/tool.js";

const v = JSON.parse(readFileSync(new URL("../../spec/conformance/tool-args/exact.json", import.meta.url), "utf8")) as {
  cases: Array<{ name: string; args: unknown; issues?: unknown[]; returns?: unknown }>;
};

describe("exact tool arguments (shared with Python)", () => {
  for (const c of v.cases)
    it(c.name, async () => {
      const t = defineTool({ name: "t", input_schema: { type: "object" } as Record<string, unknown>, execute: async (a: unknown) => a });
      if (c.issues === undefined) {
        await expect(t.execute(c.args)).resolves.toEqual(c.returns ?? c.args);
        return;
      }
      const err = (await t.execute(c.args).catch((e: unknown) => e)) as SpecError;
      expect(err).toBeInstanceOf(SpecError);
      expect(err.code).toBe("core.tool_args_invalid");
      expect(err.issues.map((i) => ({ path: i.path, code: i.code, message: i.message }))).toEqual(c.issues);
    });
});
