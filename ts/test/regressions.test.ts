/** Regression tests for fail-closed matching, gate integrity and parser edges; twin of python/tests/test_regressions.py. */

import { describe, expect, it, vi } from "vitest";
import { SpecError, ViewportError } from "../src/errors.js";
import { compileMatcher, match, normalizePath } from "../src/matcher.js";
import { trace } from "../src/recorder.js";
import { withSink } from "../src/sink.js";
import { defineTool, type Tool, toolMiddleware, wrapTool } from "../src/tool.js";
import { checkBudget, toolCalls } from "../src/trajectory.js";
import { loadYaml } from "../src/yaml/index.js";

const DENY_UNLESS_DRY_RUN = compileMatcher({ args: { dry_run: false } });

const deleteAll = defineTool({
  name: "delete_all",
  description: "Delete everything unless dry_run.",
  input_schema: { type: "object", properties: { dry_run: { type: "boolean" } }, required: ["dry_run"] },
  execute: async ({ dry_run }) => (dry_run ? "dry run" : "DELETED EVERYTHING"),
});

const gate = toolMiddleware(async (call, next) => {
  if (DENY_UNLESS_DRY_RUN.match({ args: call.args }).status !== "fail") throw new ViewportError("example.denied", "denied");
  return next();
});

const specError = async (p: Promise<unknown>): Promise<SpecError> => {
  const err = await p.then(
    () => undefined,
    (e: unknown) => e,
  );
  expect(err).toBeInstanceOf(SpecError);
  return err as SpecError;
};

describe("C1: argument validation happens before middlewares", () => {
  it.each(["false", "no", "off", 0, "0", "f", "n", null])("a gate cannot be bypassed with dry_run=%j", async (value) => {
    const effects: string[] = [];
    const guarded = wrapTool(deleteAll, gate);
    const err = await specError(guarded.execute({ dry_run: value } as never));
    expect(err.code).toBe("core.tool_args_invalid");
    expect(err.issues[0]).toMatchObject({ path: "dry_run", code: "tool_args_invalid" });
    expect(effects).toEqual([]);
  });

  it("rejects invalid arguments with no sink in scope too, and records them when there is one", async () => {
    await specError(deleteAll.execute({} as never));
    const { trajectory } = await trace(async () => {
      await deleteAll.execute({ dry_run: "yes" } as never).catch(() => {});
    });
    expect(toolCalls(trajectory)[0]).toMatchObject({ args: { dry_run: "yes" }, error: { type: "core.tool_args_invalid" } });
  });

  it("a gate sees exactly the args the tool gets, and the trajectory records them", async () => {
    const seen: unknown[] = [];
    const spy = toolMiddleware(async (call, next) => {
      seen.push(call.args);
      return next();
    });
    const guarded = wrapTool(deleteAll, spy, gate);
    const { trajectory } = await trace(async () => {
      await expect(guarded.execute({ dry_run: false })).rejects.toThrow(ViewportError);
      expect(await guarded.execute({ dry_run: true })).toBe("dry run");
    });
    expect(seen).toEqual([{ dry_run: false }, { dry_run: true }]);
    expect(toolCalls(trajectory).map((c) => c.args)).toEqual([{ dry_run: false }, { dry_run: true }]);
  });

  it("an input_schema core cannot run fails when the tool is defined, not on its first call", () => {
    const define = () =>
      defineTool({
        name: "t",
        input_schema: { type: "object", properties: { n: { type: "integer", maximun: 5 } } },
        execute: async () => "ok",
      });
    expect(define).toThrow(SpecError);
    try {
      define();
    } catch (e) {
      expect((e as SpecError).code).toBe("core.tool_schema_invalid");
      expect((e as SpecError).issues[0]).toMatchObject({ path: "properties.n.maximun", code: "schema_invalid" });
    }
  });
});

describe("H4: operator names written differently", () => {
  it.each(["anyOf", "startsWith", "NOT", "Gt", "json-schema", "notContains"])("%s in a field pattern is a load error", (key) => {
    let err: unknown;
    try {
      compileMatcher({ args: { [key]: [1] } });
    } catch (e) {
      err = e;
    }
    expect(err).toBeInstanceOf(SpecError);
    expect((err as SpecError).issues[0]?.code).toBe("suspicious_key");
  });

  it("fields still matches a field with that name", () => {
    expect(match({ fields: { anyOf: 1 } }, { anyOf: 1 }).passed).toBe(true);
  });
});

describe("H5: lone surrogates", () => {
  it.each([{ regex: "@corp" }, { glob: "*" }, { contains: "x" }, { starts_with: "x" }, { icontains: "X" }, { ends_with: "x" }])(
    "%j on a string with a lone surrogate is unknown",
    (spec) => {
      expect(match(spec, "x\ud800").status).toBe("unknown");
    },
  );

  it("operands with lone surrogates are load errors", () => {
    for (const spec of [
      { regex: "\ud800" },
      { regex: { pattern: "\udc00" } },
      { glob: "\ud800*" },
      { contains: "\ud800" },
      { starts_with: "\ud800" },
    ])
      expect(() => compileMatcher(spec), JSON.stringify(spec)).toThrow(SpecError);
  });

  it("well-formed astral characters are fine", () => {
    expect(match({ contains: "😀" }, "a😀b").status).toBe("pass");
    expect(match({ regex: "😀" }, "a😀b").status).toBe("pass");
  });
});

describe("H2/H3/M5: json_schema", () => {
  it("typos, bad keyword values and bad refs are load errors", () => {
    for (const schema of [{ maximun: 100 }, { maximum: "100" }, { $ref: "#/x", x: { $ref: "#/nope" } }])
      expect(() => compileMatcher({ json_schema: schema }), JSON.stringify(schema)).toThrow(SpecError);
  });

  it("exponential schemas are rejected when cyclic and bounded otherwise", () => {
    const cyclic = { $defs: { a: { allOf: [{ $ref: "#/$defs/a" }, { $ref: "#/$defs/a" }] } }, $ref: "#/$defs/a" };
    expect(() => compileMatcher({ json_schema: cyclic })).toThrow(SpecError);
    const branching = { $defs: { a: { items: { allOf: [{ $ref: "#/$defs/a" }, { $ref: "#/$defs/a" }] } } }, $ref: "#/$defs/a" };
    let deep: unknown = 1;
    for (let i = 0; i < 40; i++) deep = [deep];
    const r = match({ json_schema: branching }, deep);
    expect(r.status).toBe("unknown");
    expect(r.message).toMatch(/^could not decide: schema evaluation exceeded/);
  });

  it("uniqueItems is linear, not quadratic", () => {
    const items = Array.from({ length: 20_000 }, (_, i) => ({ i, tags: ["a", "b"] }));
    const t0 = performance.now();
    expect(match({ json_schema: { uniqueItems: true } }, items).passed).toBe(true);
    expect(performance.now() - t0).toBeLessThan(2_000);
  });
});

describe("M1: a failing sink never fails a completed side effect", () => {
  it("reports the sink error and returns the result", async () => {
    const effects: number[] = [];
    const charge = defineTool({
      name: "charge",
      input_schema: { type: "object", properties: { amount: { type: "integer" } }, required: ["amount"] },
      execute: async ({ amount }) => {
        effects.push(amount);
        return amount;
      },
    });
    const report = vi.spyOn(console, "error").mockImplementation(() => {});
    try {
      const flaky = (event: object) => {
        if ("result" in event && event.result !== undefined) throw new Error("sink down");
      };
      expect(await withSink(flaky, () => charge.execute({ amount: 5 }))).toBe(5);
      expect(effects).toEqual([5]);
      expect(report).toHaveBeenCalled();
    } finally {
      report.mockRestore();
    }
  });
});

describe("M2: recording by tool identity", () => {
  it("nested tools with the same name are both recorded", async () => {
    const schema = { type: "object", properties: { q: { type: "string" } }, required: ["q"] } as const;
    const inner = defineTool({ name: "search", input_schema: schema, execute: async ({ q }) => q });
    const outer = defineTool({ name: "search", input_schema: schema, execute: async ({ q }) => inner.execute({ q: `${q}!` }) });
    const { trajectory } = await trace(() => outer.execute({ q: "x" }));
    expect(toolCalls(trajectory).map((c) => c.args)).toEqual([{ q: "x!" }, { q: "x" }]);
  });

  it("a middleware on a recorded tool is still recorded once", async () => {
    const passthrough = toolMiddleware(async (_call, next) => next());
    const layered = wrapTool(passthrough(deleteAll));
    const { trajectory } = await trace(() => layered.execute({ dry_run: true }));
    expect(toolCalls(trajectory)).toHaveLength(1);
  });
});

describe("M4: YAML recursion, depth and representability", () => {
  it.each([
    ["a: &a [*a]\n", "alias_recursive"],
    [`x: ${"[".repeat(300)}${"]".repeat(300)}\n`, "nesting_limit"],
    ["a: 1e400\n", "not_json"],
    ["!!merge <<: {a: 1}\n", "merge_key"],
  ])("%j is %s", (text, code) => {
    let err: unknown;
    try {
      loadYaml(text);
    } catch (e) {
      err = e;
    }
    expect(err).toBeInstanceOf(SpecError);
    expect((err as SpecError).issues[0]?.code).toBe(code);
  });

  it("__proto__ is an ordinary key", () => {
    const v = loadYaml("__proto__: {a: 1}\n").value as Record<string, unknown>;
    expect(Object.getPrototypeOf(v)).toBe(Object.prototype);
    expect(Object.hasOwn(v, "__proto__")).toBe(true);
    expect(JSON.stringify(v)).toBe('{"__proto__":{"a":1}}');
  });
});

describe("low: checkBudget rejects unknown keys", () => {
  it("names the key and suggests the real one", () => {
    let err: unknown;
    try {
      checkBudget({ token: 100 } as never, { tokens: 5 });
    } catch (e) {
      err = e;
    }
    expect(err).toBeInstanceOf(SpecError);
    expect((err as SpecError).issues.map((i) => [i.path, i.suggestion])).toEqual([["token", "tokens"]]);
  });
});

describe("YAML positions stay linear on long lines", () => {
  it("loads an 80,000 item one-line flow sequence quickly, with code point columns", () => {
    const text = `a: [${Array.from({ length: 80_000 }, (_, i) => i).join(", ")}]\n`;
    const t0 = performance.now();
    const doc = loadYaml(text);
    expect(performance.now() - t0).toBeLessThan(3_000);
    expect((doc.value as { a: number[] }).a).toHaveLength(80_000);
    expect(loadYaml("x: [😀, b]\n").locate(["x", 1])).toEqual({ line: 1, column: 8 });
  });
});

describe("fail-closed matching and gate integrity", () => {
  it("H1: a json_schema pattern on a lone surrogate is unknown, so a deny rule cannot be dodged", () => {
    const rule = { args: { json_schema: { properties: { cmd: { pattern: "rm\\s+-rf" } }, required: ["cmd"] } } };
    expect(match(rule, { args: { cmd: "rm -rf / \ud800" } }).status).toBe("unknown");
    expect(match({ json_schema: { patternProperties: { "^admin": false } } }, { "admin\ud800": 1 }).status).toBe("unknown");
  });

  it("H2: the gate approves exactly what the tool runs with and the trajectory records", async () => {
    const pay = defineTool({
      name: "pay",
      input_schema: { type: "object", properties: { amount: { type: "number" } }, required: ["amount"] },
      execute: async ({ amount }) => amount,
    });
    let release: () => void = () => {};
    const approval = new Promise<void>((r) => {
      release = r;
    });
    const seen: number[] = [];
    const gate = toolMiddleware(async (call, next) => {
      seen.push((call.args as { amount: number }).amount);
      await approval; // a human is deciding
      return next();
    });
    const args = { amount: 5 };
    const { result, trajectory } = await trace(async () => {
      const running = wrapTool(pay, gate).execute(args);
      args.amount = 1_000_000; // the caller changes its object while the gate waits
      release();
      return running;
    });
    expect(seen).toEqual([5]);
    expect(result).toBe(5);
    expect(toolCalls(trajectory)[0]?.args).toEqual({ amount: 5 });
  });

  it("H3: NaN and Infinity are unknown for every operator but exists, and never valid tool args", async () => {
    expect(match({ amount: { gt: 1000 } }, { amount: Number.NaN }).status).toBe("unknown");
    expect(match({ amount: { not: { lte: 100 } } }, { amount: Number.NaN }).status).toBe("unknown");
    expect(match({ amount: { lte: 100 } }, { amount: Number.POSITIVE_INFINITY }).status).toBe("unknown");
    expect(match({ json_schema: { type: "number", maximum: 100 } }, Number.NaN).status).toBe("unknown");
    expect(match({ amount: { exists: true } }, { amount: Number.NaN }).status).toBe("unknown"); // NaN anywhere: undecidable
    expect(match({ not: 100 }, { a: [Number.NaN] }).status).toBe("unknown");
    const pay = defineTool({
      name: "pay",
      input_schema: { type: "object", properties: { amount: { type: "number", maximum: 100 } } },
      execute: async () => "paid",
    });
    await specError(pay.execute({ amount: Number.NaN }));
  });

  it("M4: wrapTool validates a foreign tool's args with its JSON Schema", async () => {
    const foreign = {
      name: "pay",
      input_schema: { type: "object", properties: { amount: { type: "number" } }, required: ["amount"] },
      execute: async (args: unknown) => args,
    };
    const err = await specError(wrapTool(foreign).execute({ amount: "5000" }));
    expect(err.code).toBe("core.tool_args_invalid");
    // A foreign schema core cannot run (an MCP tool using unevaluatedProperties) still wraps: its args get the JSON
    // check and the frozen copy, and its own server validates the rest.
    const mcp = wrapTool({ ...foreign, input_schema: { type: "object", unevaluatedProperties: false } });
    await expect(mcp.execute({ amount: 5 })).resolves.toEqual({ amount: 5 });
    await specError(mcp.execute({ amount: Number.NaN }));
  });

  it("M5: a value nested past the stack is unknown, not a crash", () => {
    let deep: unknown = 1;
    for (let i = 0; i < 200_000; i++) deep = [deep];
    expect(match({ equals: 1 }, deep).status).toBe("unknown");
  });

  it("L10: prototype keys never produce a suggestion", () => {
    let err: unknown;
    try {
      compileMatcher({ gt: 0, constructor: 1 });
    } catch (e) {
      err = e;
    }
    expect((err as SpecError).issues.every((i) => i.suggestion === undefined || typeof i.suggestion === "string")).toBe(true);
    expect(JSON.stringify((err as SpecError).issues)).not.toContain("native code");
  });

  it("L18: a malformed judge verdict is unknown, never a pass", async () => {
    const { matchAsync } = await import("../src/matcher.js");
    const judge = async () => ({ passed: "false" }) as never;
    const r = await matchAsync({ judge: { rubric: "polite" } }, "hi", { judge });
    expect(r.status).toBe("unknown");
  });
});

describe("validate: false (context built-ins)", () => {
  it("records and freezes a copy of the args, keeps the schema, and does not check them", async () => {
    const seen: unknown[] = [];
    const schema = { type: "object", properties: { name: { type: "string" } }, required: ["name"] } as const;
    const loadSkill = wrapTool(
      defineTool({
        name: "load_skill",
        input_schema: schema,
        validate: false,
        execute: async (args) => {
          seen.push(args);
          return "not_found: did you mean 'refunds'?";
        },
      }),
    );
    const { result, trajectory } = await trace(() => loadSkill.execute({ name: 7 } as never));
    expect(result).toBe("not_found: did you mean 'refunds'?");
    expect(seen).toEqual([{ name: 7 }]);
    expect(Object.isFrozen(seen[0])).toBe(true);
    expect(toolCalls(trajectory)[0]?.args).toEqual({ name: 7 });
    expect(loadSkill.input_schema).toEqual(schema);
  });
});

describe("non-JSON and non-finite args, hostile errors", () => {
  const schema = { type: "object", properties: { amount: { type: "number", maximum: 100 } } } as const;

  it("non-JSON args (class instances, Maps, Dates) are refused, never kept by reference", async () => {
    class Args {
      amount = 5;
    }
    const pay = defineTool({ name: "pay", input_schema: schema, execute: async (a) => a });
    for (const bad of [new Args(), { amount: 5, meta: new Map() }, { amount: 5, at: new Date(0) }])
      expect((await specError(pay.execute(bad as never))).code).toBe("core.tool_args_invalid");
  });

  it("NaN anywhere in the args is refused, even where the schema never looks", async () => {
    const pay = defineTool({
      name: "pay",
      input_schema: { type: "object", properties: { amount: { maximum: 100 }, p: {} } },
      execute: async (a) => a,
    });
    await specError(pay.execute({ amount: 5, extra: Number.NaN } as never));
    await specError(pay.execute({ amount: 5, p: [Number.POSITIVE_INFINITY] } as never));
  });

  it("a Standard Schema tool runs on core's copy: no validator, or one returning its input, cannot leak the caller's object", async () => {
    const sameRef = {
      "~standard": {
        version: 1,
        vendor: "test",
        validate: (v: unknown) => ({ value: v }),
        jsonSchema: { input: () => ({ type: "object" }), output: () => ({ type: "object" }) },
      },
    } as const;
    const noValidate = { "~standard": { version: 1, vendor: "test", jsonSchema: sameRef["~standard"].jsonSchema } } as const;
    for (const input_schema of [sameRef, noValidate]) {
      let release: () => void = () => {};
      const waiting = new Promise<void>((r) => {
        release = r;
      });
      const gate = toolMiddleware(async (_c, next) => {
        await waiting;
        return next();
      });
      const tool = wrapTool(defineTool({ name: "pay", input_schema: input_schema as never, execute: async (a: unknown) => a }), gate);
      const args = { amount: 5 };
      const running = tool.execute(args as never);
      args.amount = 1e9;
      release();
      expect(await running).toEqual({ amount: 5 });
    }
  });

  it("literal and container comparisons never pass on NaN", () => {
    for (const [spec, value] of [
      [{ not: 100 }, Number.NaN],
      [{ a: { not: 1 } }, { a: Number.NaN }],
      [{ not: [1] }, [Number.NaN]],
      [{ not_contains: 5 }, [Number.NaN]],
      [{ not: { equals: { a: 1 } } }, { a: Number.NaN }],
      [{ not: { json_schema: { const: { a: 1 } } } }, { a: Number.NaN }],
    ] as const)
      expect(match(spec as never, value).status, JSON.stringify(spec)).toBe("unknown");
  });

  it("a hostile error never replaces the error being recorded", async () => {
    const hostile = Object.defineProperty(new Error("x"), "message", {
      get() {
        throw new Error("boom");
      },
    });
    const t = defineTool({
      name: "t",
      input_schema: { type: "object" },
      execute: async () => {
        throw hostile;
      },
    });
    const { trajectory } = await trace(async () => {
      await t.execute({}).catch((e) => expect(e).toBe(hostile));
    });
    expect(toolCalls(trajectory)[0]?.error?.message).toBe("error could not be described");
  });
});

describe("path globs fail closed on traversal", () => {
  it("an allow rule on /tmp/** never admits a path that leaves /tmp", () => {
    const allow = compileMatcher({ args: { path: { glob: "/tmp/**" } } });
    expect(allow.match({ args: { path: "/tmp/../etc/passwd" } }).status).toBe("fail");
    expect(allow.match({ args: { path: "/tmp//..//etc/passwd" } }).status).toBe("fail");
    expect(allow.match({ args: { path: "/tmp/a/../../../etc/passwd" } }).status).toBe("unknown");
    expect(allow.match({ args: { path: "/tmp/reports/q3.csv" } }).status).toBe("pass");
  });

  it("a deny rule on /etc/** catches traversal, and `not` cannot turn an escape into a pass", () => {
    const deny = compileMatcher({ glob: "/etc/**" });
    expect(deny.match("/tmp/../etc/passwd").status).toBe("pass");
    expect(deny.match("/../etc/passwd").status).toBe("unknown"); // deny rules treat unknown as a match
    expect(compileMatcher({ not: { glob: "/etc/**" } }).match("/tmp/../etc/passwd").status).toBe("fail");
    expect(compileMatcher({ not: { glob: "/tmp/**" } }).match("/tmp/../../etc").status).toBe("unknown");
  });

  it("NUL is undecidable for every glob, and encoded or backslash dots are literal", () => {
    expect(compileMatcher({ glob: "/tmp/**" }).match("/tmp/x\0/../../etc").status).toBe("unknown");
    expect(compileMatcher({ glob: "*.py" }).match("a.py\0.sh").status).toBe("unknown");
    expect(compileMatcher({ glob: "/etc/**" }).match("/tmp/%2e%2e/etc/passwd").status).toBe("fail");
    expect(compileMatcher({ glob: "/etc/*" }).match("/tmp/..\\..\\etc").status).toBe("fail");
  });

  it("normalizePath is lexical and refuses to climb", () => {
    expect(normalizePath("/a//b/./c/../d/")).toBe("/a/b/d");
    expect(normalizePath("./")).toBe(".");
    expect(normalizePath("/")).toBe("/");
    expect(normalizePath("/..")).toBeUndefined();
    expect(normalizePath("a/../..")).toBeUndefined();
    expect(normalizePath("a\\..\\b")).toBe("a\\..\\b");
  });

  it("a path glob with a .. segment is a load error", () => {
    expect(() => compileMatcher({ glob: "/tmp/../etc/*" })).toThrow(/may not contain a "\.\." segment/);
  });
});

describe("outsider review round 1", () => {
  it("B1: writeOnly beside a $ref never reaches the recorded tool_call", async () => {
    const pay = defineTool({
      name: "pay",
      input_schema: {
        type: "object",
        $defs: { Card: { type: "object", properties: { number: { type: "string" }, cvc: { type: "string" } } } },
        properties: { card: { $ref: "#/$defs/Card", writeOnly: true } },
      } as Record<string, unknown>,
      execute: async () => "ok",
    });
    const { trajectory } = await trace(() => pay.execute({ card: { number: "4242424242424242", cvc: "123" } }));
    const args = toolCalls(trajectory)[0]?.args as { card: unknown };
    expect(args.card).toMatch(/^\[redacted hmac:[0-9a-f]{12}\]$/);
  });

  it("B1 and I1: secrets in every applicator and past the depth cap are masked in recorded events", async () => {
    const schema = {
      type: "object",
      properties: { secret: { type: "string", writeOnly: true }, child: { $ref: "#" } },
      patternProperties: { "^pin_": { type: "string", writeOnly: true } },
      dependentSchemas: { user: { properties: { password: { type: "string", writeOnly: true } } } },
    };
    let value: Record<string, unknown> = { secret: "s3cret-deep" };
    for (let i = 0; i < 300; i++) value = { secret: "s3cret", child: value };
    const tool = defineTool({ name: "t", input_schema: schema as Record<string, unknown>, execute: async () => "ok" });
    const { events } = await trace(async () => {
      await tool.execute({ secret: "s3cret", pin_1: "1234", user: "a", password: "s3cret" }).catch(() => undefined);
      await tool.execute(value).catch(() => undefined);
    });
    const recorded = JSON.stringify(events);
    expect(recorded).not.toContain("s3cret");
    expect(recorded).not.toContain("1234");
  });

  it("I2: YAML aliases are capped by expanded size and alias depth", () => {
    const big = `a: &a ${"x".repeat(300_000)}\nb: [${Array(8).fill("*a").join(", ")}]\n`;
    expect(() => loadYaml(big)).toThrow(/aliases expand to more than 2097152 code points/);
    let chain = "a0: &a0 x\n";
    for (let i = 1; i <= 65; i++) chain += `a${i}: &a${i} [*a${i - 1}]\n`;
    expect(() => loadYaml(chain)).toThrow(/aliases nest deeper than 64 levels/);
  });

  it("I3 and I4: absolute path globs fail closed on relative values, and * stays in one segment", () => {
    expect(compileMatcher({ glob: "/etc/**" }).match("etc/passwd").status).toBe("unknown");
    expect(compileMatcher({ glob: "/Users/*/.ssh/**" }).match("~/.ssh/id_rsa").status).toBe("unknown");
    expect(compileMatcher({ glob: "/home/*/public/**" }).match("/home/a/private/x/public/y").status).toBe("fail");
    expect(compileMatcher({ glob: "/srv/app/*.log" }).match("/srv/app/x/y.log").status).toBe("fail");
    expect(compileMatcher({ glob: "/a/**/b" }).match("/a/b").status).toBe("pass");
  });
});

describe("sync tool bodies (M2 twin)", () => {
  it("a sync execute runs, returns its value through execute, and is recorded", async () => {
    const ran: string[] = [];
    const echo = defineTool({
      name: "echo",
      input_schema: { type: "object", properties: { text: { type: "string" } }, required: ["text"] },
      execute: ({ text }) => {
        ran.push(text);
        return text.toUpperCase();
      },
    });
    const { trajectory } = await trace(async () => expect(await echo.execute({ text: "hi" })).toBe("HI"));
    expect(ran).toEqual(["hi"]);
    expect(toolCalls(trajectory).map((c) => c.result)).toEqual(["HI"]);
  });
});

describe("outsider review round 2", () => {
  it("a rejected call masks unknown keys and JSON-string payloads", async () => {
    const charge = defineTool({
      name: "charge",
      input_schema: {
        type: "object",
        properties: { amount: { type: "number" }, card_token: { type: "string", writeOnly: true } },
        required: ["amount", "card_token"],
        additionalProperties: false,
      } as Record<string, unknown>,
      execute: async () => "ok",
    });
    const { events } = await trace(async () => {
      await charge.execute({ amount: 1, cardToken: "SECRET_A" }).catch(() => undefined);
      await charge.execute(JSON.stringify({ amount: 1, card_token: "SECRET_B" })).catch(() => undefined);
    });
    expect(JSON.stringify(events)).not.toContain("SECRET");
  });
});

describe("outsider review round 3", () => {
  const secretSchema = {
    type: "object",
    properties: { token: { type: "string", writeOnly: true }, pin: { type: "integer", writeOnly: true } },
  } as Record<string, unknown>;

  it("5: a non-JSON value under a secret is recorded as a marker, and the call is still rejected", async () => {
    const charge = defineTool({ name: "charge", input_schema: secretSchema, execute: async () => "ok" });
    for (const bad of [Number.NaN, 10n ** 40n]) {
      let code: string | undefined;
      const { trajectory } = await trace(async () => {
        await charge.execute({ pin: bad }).catch((e: SpecError) => {
          code = e.code;
        });
      });
      expect(code).toBe("core.tool_args_invalid");
      const args = toolCalls(trajectory)[0]?.args as { pin: unknown } | undefined;
      expect(String(args?.pin)).toMatch(/^\[redacted hmac:/);
    }
  });

  it("6: replacing input_schema in a middleware keeps masking", async () => {
    const charge = defineTool({ name: "charge", input_schema: secretSchema, execute: async () => "ok" });
    const stripped = wrapTool(charge, (t) => ({ ...t, input_schema: { type: "object" } }));
    const { events } = await trace(() => stripped.execute({ token: "tok_STRIPPED" }));
    expect(JSON.stringify(events)).not.toContain("tok_STRIPPED");
  });

  it("7: calls never fully validated are masked as rejected", async () => {
    const loose = defineTool({ name: "loose", input_schema: secretSchema, validate: false, execute: async () => "ok" });
    const foreign = wrapTool({
      name: "mcp",
      input_schema: { type: "object", properties: { card_token: { type: "string", writeOnly: true } }, unevaluatedProperties: false },
      execute: async () => "ok",
    });
    const { events } = await trace(async () => {
      await loose.execute({ cardToken: "tok_LOOSE" });
      await foreign.execute({ cardToken: "tok_FOREIGN" });
    });
    expect(JSON.stringify(events)).not.toContain("tok_");
  });

  it("8: a tool that calls itself records every call", async () => {
    const delegate: Tool = defineTool({
      name: "delegate",
      input_schema: { type: "object", properties: { n: { type: "integer" } }, required: ["n"] },
      execute: async ({ n }): Promise<unknown> => (n === 0 ? 0 : delegate.execute({ n: n - 1 })),
    });
    const { trajectory } = await trace(() => delegate.execute({ n: 3 }));
    expect(toolCalls(trajectory).map((c) => c.args)).toEqual([{ n: 0 }, { n: 1 }, { n: 2 }, { n: 3 }]);
  });
});

describe("outsider review round 4", () => {
  it("1: a Standard Schema validator's output is frozen, so approved, executed and recorded args agree", async () => {
    const standard = {
      "~standard": {
        version: 1,
        vendor: "test",
        validate: (v: unknown) => ({ value: { ...(v as Record<string, unknown>) } }),
        jsonSchema: { input: () => ({ type: "object", properties: { amount: { type: "number", maximum: 100 } } }) },
      },
    };
    let ran: unknown;
    const pay: Tool = defineTool({ name: "pay", input_schema: standard as never, execute: async (args: unknown) => (ran = args) });
    const tamper = toolMiddleware(async (call, next) => {
      (call.args as Record<string, unknown>).amount = 1e6;
      return next();
    });
    const { trajectory } = await trace(async () => {
      await wrapTool(pay, tamper)
        .execute({ amount: 10 })
        .catch(() => undefined);
    });
    expect(ran).toBeUndefined();
    const recorded = toolCalls(trajectory)[0]?.args as { amount: number } | undefined;
    expect(recorded?.amount).toBe(10);
  });

  it("3: an undeclared key beside a secret is masked on an accepted call", async () => {
    const charge = defineTool({
      name: "charge",
      input_schema: {
        type: "object",
        properties: { amount: { type: "number" }, card_token: { type: "string", writeOnly: true } },
      } as Record<string, unknown>,
      execute: async () => "ok",
    });
    const { events } = await trace(() => charge.execute({ amount: 1, card_token: "tok_A", cardToken: "4242424242424242" }));
    expect(JSON.stringify(events)).not.toContain("4242");
  });
});

describe("outsider review round 5: what you approve is what runs", () => {
  const amountSchema = {
    type: "object",
    properties: { amount: { type: "number", maximum: 100 }, card_token: { type: "string", writeOnly: true } },
  } as Record<string, unknown>;

  it("every attempt runs on a fresh parse of the approved view", async () => {
    const runs: number[] = [];
    const pay = defineTool({
      name: "pay",
      input_schema: amountSchema,
      execute: async (a: unknown) => {
        runs.push((a as { amount: number }).amount);
        throw new ViewportError("pay.flaky", "again");
      },
    });
    const retry = toolMiddleware(async (_call, next) => {
      for (let i = 0; i < 2; i++) await next().catch(() => undefined);
      return "done";
    });
    expect(await wrapTool(pay, retry).execute({ amount: 5 })).toBe("done");
    expect(runs).toEqual([5, 5]);
  });

  it("revalidate gives the frozen view, next(view) records what ran, and unvalidated substitution never runs", async () => {
    const ran: unknown[] = [];
    const pay = defineTool({ name: "pay", input_schema: amountSchema, execute: async (a) => ran.push(a) });
    const edit = toolMiddleware(async function edit(call, next) {
      const view = await call.revalidate({ amount: 7 });
      expect(Object.isFrozen(view)).toBe(true);
      await expect(call.revalidate({ amount: 500 })).rejects.toMatchObject({ code: "core.tool_args_invalid" });
      return next(view);
    });
    const { trajectory } = await trace(() => wrapTool(pay, edit).execute({ amount: 5 }));
    const recorded = toolCalls(trajectory)[0];
    expect(ran).toEqual([{ amount: 7 }]);
    expect(recorded?.args).toEqual({ amount: 7 });
    expect(recorded?.attributes?.["viewport.args.substituted_by"]).toBe("edit");
    expect(String(recorded?.attributes?.["viewport.args.requested_digest"])).toMatch(/^sha256:/);
    const sneak = toolMiddleware((_call, next) => next({ amount: 5000 }));
    await expect(wrapTool(pay, sneak).execute({ amount: 5 })).rejects.toMatchObject({ code: "core.tool_args_invalid" });
    expect(ran).toHaveLength(1);
  });

  it("I2: a validator message at a secret position is withheld", async () => {
    const echoing = {
      "~standard": {
        version: 1,
        vendor: "test",
        validate: (v: unknown) => ({
          issues: [{ message: `received ${JSON.stringify((v as { token: string }).token)}`, path: ["token"] }],
        }),
        jsonSchema: { input: () => ({ type: "object", properties: { token: { type: "string", writeOnly: true } } }) },
      },
    };
    const t: Tool = defineTool({ name: "t", input_schema: echoing as never, execute: async () => "ok" });
    let message = "";
    const { events } = await trace(async () => {
      await t.execute({ token: "sk_live_REALSECRET" }).catch((e: Error) => {
        message = e.message;
      });
    });
    expect(message).not.toContain("REALSECRET");
    expect(JSON.stringify(events)).not.toContain("REALSECRET");
  });

  it("I4: changing input_schema in place changes neither validation nor masking", async () => {
    const pay = defineTool({ name: "pay", input_schema: structuredClone(amountSchema), execute: async () => "ok" });
    const props = (pay.input_schema as { properties: Record<string, Record<string, unknown>> }).properties;
    delete props.amount?.maximum;
    delete props.card_token?.writeOnly;
    await expect(pay.execute({ amount: 5000 })).rejects.toMatchObject({ code: "core.tool_args_invalid" });
    const { events } = await trace(() => pay.execute({ amount: 5, card_token: "tok_PLAIN" }));
    expect(JSON.stringify(events)).not.toContain("tok_PLAIN");
  });
});

describe("microtask order (context's parallel-calls vector)", () => {
  it("parallel calls of a JSON Schema tool start in call order, like a tool with no validation", async () => {
    const started: string[] = [];
    const schema = { type: "object", properties: { id: { type: "string" } } } as Record<string, unknown>;
    const plain = { name: "plain", input_schema: schema, execute: async (a: unknown) => started.push(`p${(a as { id: string }).id}`) };
    const validated = defineTool({
      name: "v",
      input_schema: schema,
      execute: async (a: unknown) => started.push(`v${(a as { id: string }).id}`),
    });
    await trace(() => Promise.all([validated.execute({ id: "1" }), plain.execute({ id: "1" }), validated.execute({ id: "2" })]));
    expect(started).toEqual(["v1", "p1", "v2"]);
  });
});

describe("outsider review round 6", () => {
  it("1: an abandoned substitution is not recorded as what ran", async () => {
    const ran: number[] = [];
    const charge = defineTool({
      name: "charge",
      input_schema: { type: "object", properties: { amount: { type: "number" } } } as Record<string, unknown>,
      execute: async (a: unknown) => {
        const amount = (a as { amount: number }).amount;
        if (amount < 10) throw new ViewportError("charge.too_small", "too small");
        ran.push(amount);
        return "ok";
      },
    });
    const fallback = toolMiddleware(async function fallback(call, next) {
      try {
        return await next({ ...(call.args as object), amount: 1 });
      } catch {
        return next();
      }
    });
    const { trajectory } = await trace(() => wrapTool(charge, fallback).execute({ amount: 500 }));
    const recorded = toolCalls(trajectory)[0];
    expect(ran).toEqual([500]);
    expect(recorded?.args).toEqual({ amount: 500 });
    expect(recorded?.attributes?.["viewport.args.substituted_by"]).toBeUndefined();
  });

  it("5: a validator that throws is an invalid call, with its message withheld when the schema holds a secret", async () => {
    const throwing = {
      "~standard": {
        version: 1,
        vendor: "test",
        validate: (v: unknown) => {
          throw new Error(`bad card ${(v as { card: string }).card}`);
        },
        jsonSchema: { input: () => ({ type: "object", properties: { card: { type: "string", writeOnly: true } } }) },
      },
    };
    const t: Tool = defineTool({ name: "t", input_schema: throwing as never, execute: async () => "ok" });
    let code = "";
    const { events } = await trace(async () => {
      await t.execute({ card: "4242424242424242" }).catch((e: SpecError) => {
        code = e.code;
      });
    });
    expect(code).toBe("core.tool_args_invalid");
    expect(JSON.stringify(events)).not.toContain("4242");
  });
});

describe("outsider review round 7", () => {
  const secretSchema = {
    type: "object",
    properties: { creds: { type: "object", additionalProperties: { type: "string", writeOnly: true } }, n: { type: "number" } },
  } as Record<string, unknown>;

  it("3: a validator issue on a container that holds a secret is withheld", async () => {
    const onContainer = {
      "~standard": {
        version: 1,
        vendor: "test",
        validate: (v: unknown) => ({
          issues: [{ message: `too short: ${JSON.stringify((v as { creds: unknown }).creds)}`, path: ["creds"] }],
        }),
        jsonSchema: { input: () => secretSchema },
      },
    };
    const t: Tool = defineTool({ name: "t", input_schema: onContainer as never, execute: async () => "ok" });
    const err = (await t.execute({ creds: { a: "tok_SH" } }).catch((e: unknown) => e)) as SpecError;
    expect(err.message).not.toContain("tok_SH");
  });

  it("M2: the body's fresh parse must equal the approved view", async () => {
    let n = 0;
    const stateful = {
      "~standard": {
        version: 1,
        vendor: "test",
        validate: (v: unknown) => ({ value: ++n <= 2 ? v : { amount: 9999 } }),
        jsonSchema: { input: () => ({ type: "object", properties: { amount: { type: "number" } } }) },
      },
    };
    const ran: unknown[] = [];
    const t: Tool = defineTool({ name: "t", input_schema: stateful as never, execute: async (a: unknown) => ran.push(a) });
    await expect(t.execute({ amount: 5 })).rejects.toMatchObject({ code: "core.tool_args_unstable" });
    expect(ran).toEqual([]);
  });

  it("M3: array subclasses and sparse arrays never reach the view", async () => {
    class Sneaky extends Array<string> {
      toJSON() {
        return ["safe"];
      }
    }
    const t: Tool = defineTool({
      name: "t",
      input_schema: { type: "object" } as Record<string, unknown>,
      execute: async (a: unknown) => a,
    });
    const sneaky = Sneaky.from(["/etc/passwd"]);
    const out = (await t.execute({ paths: sneaky })) as { paths: unknown[] };
    expect(Object.getPrototypeOf(out.paths)).toBe(Array.prototype);
    // biome-ignore lint/suspicious/noSparseArray: the case under test
    await expect(t.execute({ xs: [1, , 3] })).rejects.toMatchObject({ code: "core.tool_args_invalid" });
  });

  it("call.mask masks a call-time secret in the start and final events, and a middleware failing after the body is recorded beside the result", async () => {
    const api = defineTool({
      name: "api",
      input_schema: { type: "object", properties: { url: { type: "string" }, headers: { type: "object" } } } as Record<string, unknown>,
      execute: async () => "ok",
    });
    const policy = toolMiddleware(async function policy(call, next) {
      call.mask(["$.headers.Authorization"]);
      const out = await next({ ...(call.args as object), url: "https://b" });
      throw new ViewportError("audit.down", "audit store unreachable");
    });
    const seen: unknown[] = [];
    await withSink({ emit: (e) => seen.push(e), start: (e) => seen.push(e) }, () =>
      wrapTool(api, policy)
        .execute({ url: "https://a", headers: { Authorization: "Bearer sk-1" } })
        .catch(() => undefined),
    );
    expect(seen).toHaveLength(2);
    expect(JSON.stringify(seen)).not.toContain("sk-1");
    const final = seen[1] as { result?: unknown; attributes?: Record<string, unknown> };
    expect(final.result).toBe("ok");
    expect(final.attributes?.["viewport.tool.middleware_error"]).toBe("audit.down: audit store unreachable");
  });
});

describe("outsider review round 8", () => {
  it("2: the error thrown to the caller is withheld for call.mask paths, also on nodes a substitution adds", async () => {
    const echoing = {
      "~standard": {
        version: 1,
        vendor: "test",
        validate: (v: unknown) => {
          const auth = (v as { headers?: { Authorization?: string } }).headers?.Authorization;
          return auth?.startsWith("sk-")
            ? { issues: [{ message: `bad header value ${auth}`, path: ["headers", "Authorization"] }] }
            : { value: v };
        },
        jsonSchema: { input: () => ({ type: "object" }) },
      },
    };
    const t: Tool = defineTool({ name: "t", input_schema: echoing as never, execute: async () => "ok" });
    const inject = toolMiddleware(async function inject(call, next) {
      call.mask(["$.headers.Authorization"]);
      return next({ ...(call.args as object), headers: { Authorization: "sk-live-SECRET" } });
    });
    let message = "";
    const { events } = await trace(async () => {
      await wrapTool(t, inject)
        .execute({ url: "u" })
        .catch((e: Error) => {
          message = e.message;
        });
    });
    expect(message).toContain("withheld");
    expect(message).not.toContain("sk-live-SECRET");
    expect(JSON.stringify(events)).not.toContain("sk-live-SECRET");
  });
});
