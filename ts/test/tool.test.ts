import { describe, expect, expectTypeOf, it, vi } from "vitest";
import { SpecError, ViewportError } from "../src/errors.js";
import { trace } from "../src/recorder.js";
import { emit, span, withSink } from "../src/sink.js";
import { collect, FakeClock, fakeTool, SequentialIds } from "../src/testing/index.js";
import {
  _isRecorded,
  compose,
  defineTool,
  type FromJsonSchema,
  type StandardJsonSchema,
  type Tool,
  type ToolContext,
  type ToolMiddleware,
  toolMiddleware,
  wrapTool,
} from "../src/tool.js";
import { toolCalls } from "../src/trajectory.js";

const deterministic = () => ({ clock: new FakeClock(), ids: new SequentialIds() });

const refundSchema = {
  type: "object",
  properties: { order_id: { type: "string" }, amount: { type: "number" } },
  required: ["order_id", "amount"],
} as const;

const issueRefund = defineTool({
  name: "issue_refund",
  description: "Refund an order.",
  input_schema: refundSchema,
  execute: async ({ order_id }) => ({ refund_id: `R-${order_id.slice(2)}` }),
});

/** A middleware that appends `name` to `log` on the way in and out. */
const tracing =
  (log: string[], name: string): ToolMiddleware =>
  (tool) => ({
    ...tool,
    execute: async (args, ctx) => {
      log.push(`${name}>`);
      const r = await tool.execute(args, ctx);
      log.push(`<${name}`);
      return r;
    },
  });

/** A minimal Standard Schema (what zod, valibot and arktype expose) with Standard JSON Schema support. */
function standard<O>(
  jsonSchema: Record<string, unknown>,
  validate?: (value: unknown) => { value: O } | { issues: Array<{ message: string; path?: Array<PropertyKey | { key: PropertyKey }> }> },
): StandardJsonSchema<unknown, O> & { targets: string[] } {
  const targets: string[] = [];
  return {
    targets,
    "~standard": {
      version: 1,
      vendor: "test",
      jsonSchema: {
        input: ({ target }) => {
          targets.push(target);
          return jsonSchema;
        },
      },
      ...(validate ? { validate } : {}),
    },
  };
}

describe("defineTool with a JSON Schema", () => {
  it("keeps the descriptor and copies the schema", () => {
    const schema = { type: "object", properties: {} } as const;
    const tool = defineTool({
      name: "noop",
      input_schema: schema,
      provider_options: { anthropic: { defer_loading: true } },
      execute: () => 1,
    });
    expect(tool.name).toBe("noop");
    expect(tool.input_schema).toEqual(schema);
    expect(tool.input_schema).not.toBe(schema);
    expect(tool.provider_options).toEqual({ anthropic: { defer_loading: true } });
    expect(issueRefund.description).toBe("Refund an order.");
  });

  it("runs execute with the args and a context (empty by default)", async () => {
    const execute = vi.fn((_args: unknown, _ctx: ToolContext) => "ok");
    const tool = defineTool({ name: "t", input_schema: { type: "object" }, execute });
    await expect(tool.execute({ a: 1 })).resolves.toBe("ok");
    const ctx = { callId: "toolu_1", attributes: { k: 1 } };
    await tool.execute({ a: 2 }, ctx);
    expect(execute.mock.calls).toEqual([
      [{ a: 1 }, {}],
      [{ a: 2 }, ctx],
    ]);
  });

  it("turns a synchronous throw in execute into a rejection", async () => {
    const tool = defineTool({
      name: "t",
      input_schema: { type: "object" },
      execute: () => {
        throw new Error("sync");
      },
    });
    await expect(tool.execute({})).rejects.toThrow("sync");
  });

  it("types execute's arguments from the schema", () => {
    expectTypeOf(issueRefund.execute).parameter(0).toEqualTypeOf<{ order_id: string; amount: number }>();
    expectTypeOf<
      FromJsonSchema<{ type: "object"; properties: { a: { type: "string" }; b: { type: "integer" } }; required: ["a"] }>
    >().toEqualTypeOf<{
      a: string;
      b?: number;
    }>();
    expectTypeOf<FromJsonSchema<{ type: "array"; items: { enum: ["x", "y"] } }>>().toEqualTypeOf<("x" | "y")[]>();
    expectTypeOf<FromJsonSchema<{ const: 3 }>>().toEqualTypeOf<3>();
    expectTypeOf<FromJsonSchema<{ type: "boolean" }>>().toEqualTypeOf<boolean>();
    expectTypeOf<FromJsonSchema<{ type: "null" }>>().toEqualTypeOf<null>();
    expectTypeOf<FromJsonSchema<{ type: "array" }>>().toEqualTypeOf<unknown[]>();
    expectTypeOf<FromJsonSchema<{ type: "object" }>>().toEqualTypeOf<Record<string, unknown>>();
    expectTypeOf<FromJsonSchema<{ anyOf: [] }>>().toEqualTypeOf<unknown>();
  });
});

describe("defineTool with a Standard Schema", () => {
  type Args = { order_id: string; amount: number };
  const validate = (v: unknown) => {
    const a = v as Partial<Args>;
    if (typeof a.order_id !== "string")
      return {
        issues: [
          { message: "expected string", path: ["order_id"] },
          { message: "bad item", path: ["items", { key: 0 }, "sku"] },
        ],
      };
    return { value: { order_id: a.order_id.toUpperCase(), amount: Number(a.amount) } };
  };

  it("converts the schema to JSON Schema 2020-12 for the descriptor", () => {
    const schema = standard<Args>({ type: "object", properties: { order_id: { type: "string" } } }, validate);
    const tool = defineTool({ name: "t", input_schema: schema, execute: (args) => args });
    expect(schema.targets).toEqual(["draft-2020-12"]);
    expect(tool.input_schema).toEqual({ type: "object", properties: { order_id: { type: "string" } } });
  });

  it("validates and transforms the arguments before execute runs", async () => {
    const tool = defineTool({ name: "t", input_schema: standard<Args>({ type: "object" }, validate), execute: (args) => args });
    await expect(tool.execute({ order_id: "a-1", amount: "42.5" })).resolves.toEqual({ order_id: "A-1", amount: 42.5 });
    expectTypeOf(tool.execute).returns.resolves.toEqualTypeOf<Args>();
  });

  it("rejects invalid arguments with core.tool_args_invalid, in core path notation", async () => {
    const execute = vi.fn();
    const tool = defineTool({ name: "issue_refund", input_schema: standard<Args>({ type: "object" }, validate), execute });
    const err = await tool.execute({ order_id: 1 }).catch((e: unknown) => e);
    expect(err).toBeInstanceOf(SpecError);
    expect((err as SpecError).code).toBe("core.tool_args_invalid");
    expect((err as SpecError).issues).toEqual([
      { path: "order_id", code: "tool_args_invalid", message: "expected string" },
      { path: "items[0].sku", code: "tool_args_invalid", message: "bad item" },
    ]);
    expect((err as SpecError).message.split("\n")[0]).toBe("issue_refund arguments is invalid (2 issues)");
    expect(execute).not.toHaveBeenCalled();
  });

  it("supports async validators and issues without a path", async () => {
    const schema = standard<never>({}, () => ({ issues: [{ message: "nope" }] }));
    const asyncSchema: StandardJsonSchema<unknown, string> = {
      "~standard": { ...schema["~standard"], validate: async () => ({ value: "parsed" }) } as StandardJsonSchema<
        unknown,
        string
      >["~standard"],
    };
    await expect(defineTool({ name: "t", input_schema: asyncSchema, execute: (a) => a }).execute({})).resolves.toBe("parsed");
    const err = (await defineTool({ name: "t", input_schema: schema, execute: () => 1 })
      .execute({})
      .catch((e: unknown) => e)) as SpecError;
    expect(err.issues).toEqual([{ path: "", code: "tool_args_invalid", message: "nope" }]);
  });

  it("passes arguments through when the schema cannot validate", async () => {
    const tool = defineTool({ name: "t", input_schema: standard<{ x: number }>({ type: "object" }), execute: (a) => a });
    await expect(tool.execute({ x: 1, extra: true } as never)).resolves.toEqual({ x: 1, extra: true });
  });

  it("records a validation failure as the tool call's error", async () => {
    const tool = defineTool({ name: "issue_refund", input_schema: standard<Args>({}, validate), execute: () => 1 });
    const { trajectory } = await trace(() => tool.execute({}).catch(() => undefined));
    expect(toolCalls(trajectory)[0]?.error?.type).toBe("core.tool_args_invalid");
  });
});

describe("argument validation and middlewares", () => {
  type Args = { order_id: string };
  const upper = standard<Args>({ type: "object" }, (v) => {
    const a = v as Partial<Args>;
    return typeof a.order_id === "string"
      ? { value: { order_id: a.order_id.toUpperCase() } }
      : { issues: [{ message: "required", path: ["order_id"] }] };
  });

  it("validates before middlewares run, so middlewares, the record and execute see the validated value", async () => {
    const seen: unknown[] = [];
    const tool = defineTool({ name: "refund", input_schema: upper, execute: (args) => args });
    const spy = toolMiddleware((call, next) => {
      seen.push(call.args);
      return next();
    });
    const { result, trajectory } = await trace(() => wrapTool(tool, spy).execute({ order_id: "a-1" }));
    expect(seen).toEqual([{ order_id: "A-1" }]);
    expect(result).toEqual({ order_id: "A-1" });
    expect(toolCalls(trajectory)[0]?.args).toEqual({ order_id: "A-1" });
  });

  it("refuses invalid arguments before any middleware, and records the refusal", async () => {
    const gate = vi.fn(toolMiddleware((_, next) => next()));
    const tool = wrapTool(defineTool({ name: "refund", input_schema: upper, execute: () => 1 }), gate);
    const run = await trace(() => tool.execute({}).catch((e: unknown) => e));
    expect(run.result).toBeInstanceOf(SpecError);
    expect(toolCalls(run.trajectory)).toMatchObject([{ args: {}, error: { type: "core.tool_args_invalid" } }]);
    await expect(tool.execute({})).rejects.toMatchObject({ code: "core.tool_args_invalid" });
  });

  it("validates args a middleware substitutes through next(), so the tool never runs unchecked args", async () => {
    const tool = defineTool({ name: "refund", input_schema: upper, execute: (args) => args });
    const rewrite = toolMiddleware((_, next) => next({ order_id: "rewritten" }));
    await expect(wrapTool(tool, rewrite).execute({ order_id: "a" })).resolves.toEqual({ order_id: "REWRITTEN" });
    const smuggle = toolMiddleware((_, next) => next({ order_id: Number.NaN }));
    await expect(wrapTool(tool, smuggle).execute({ order_id: "a" })).rejects.toThrow(SpecError);
  });

  it("validates once without a sink, even with a plain middleware between two recorded layers", async () => {
    let validations = 0;
    const counted = standard<Args>({}, (v) => {
      validations++;
      return { value: { order_id: `${(v as Args).order_id}!` } };
    });
    const tool = defineTool({ name: "t", input_schema: counted, execute: (args) => args });
    const layered = wrapTool(tracing([], "plain")(tool));
    await expect(layered.execute({ order_id: "x" })).resolves.toEqual({ order_id: "x!" });
    expect(validations).toBe(1);
  });
});

describe("recording", () => {
  it("costs nothing and records nothing without a sink in scope", async () => {
    await expect(issueRefund.execute({ order_id: "A-1001", amount: 1 })).resolves.toEqual({ refund_id: "R-1001" });
  });

  it("records one tool_call per call with args, result, call_id, start time and latency", async () => {
    const clock = new FakeClock();
    const slow = defineTool({
      name: "slow",
      input_schema: { type: "object" },
      execute: async () => {
        clock.advance(40);
        return [1];
      },
    });
    const sink = collect();
    const { trajectory } = await trace(() => withSink(sink, () => slow.execute({ q: 1 }, { callId: "toolu_9" })), {
      clock,
      ids: new SequentialIds(),
    });
    const expected = {
      type: "tool_call",
      id: "evt_1",
      started_at: "2026-01-01T00:00:00.000Z",
      tool_name: "slow",
      call_id: "toolu_9",
      args: { q: 1 },
      result: [1],
      latency_ms: 40,
    };
    expect(trajectory.events).toEqual([expected]);
    expect(sink.started).toEqual([
      { type: "tool_call", id: "evt_1", started_at: "2026-01-01T00:00:00.000Z", tool_name: "slow", call_id: "toolu_9", args: { q: 1 } },
    ]);
  });

  it("records a failure as error and rethrows it unchanged", async () => {
    const boom = new RangeError("amount too large");
    const tool = fakeTool("issue_refund", [boom]);
    const sink = collect();
    await expect(withSink(sink, () => tool.execute({ amount: 1e6 }))).rejects.toBe(boom);
    expect(sink.events[0]).toMatchObject({ tool_name: "issue_refund", error: { type: "RangeError", message: "amount too large" } });
    expect(sink.events[0]).not.toHaveProperty("result");
  });

  it("records to the context's sink instead of the ambient scope", async () => {
    const ambient = collect();
    const explicit = collect();
    await withSink(ambient, () => issueRefund.execute({ order_id: "A-1", amount: 1 }, { sink: explicit }));
    expect(explicit.events.map((e) => e.type)).toEqual(["tool_call"]);
    expect(ambient.events).toEqual([]);
    await issueRefund.execute({ order_id: "A-1", amount: 1 }, { sink: (e) => explicit.emit(e) });
    expect(explicit.events).toHaveLength(2);
  });

  it("parents a tool call on the enclosing span, and nested tool calls on the outer call", async () => {
    const lookup = fakeTool("lookup_order", [{ amount: 5 }]);
    const refundOrder = defineTool({
      name: "refund_order",
      input_schema: { type: "object" },
      execute: async () => lookup.execute({ order_id: "A-1" }),
    });
    const { trajectory } = await trace(() => span({ type: "agent", name: "support" }, () => refundOrder.execute({})), deterministic());
    expect(trajectory.events.map((e) => [e.type, e.id, e.parent_id])).toEqual([
      ["tool_call", "evt_3", "evt_2"],
      ["tool_call", "evt_2", "evt_1"],
      ["agent", "evt_1", undefined],
    ]);
  });
});

describe("wrapTool", () => {
  it("runs middlewares inside the recording span, so events they emit get the call as parent", async () => {
    const gate = toolMiddleware(async (call, next) => {
      emit({ type: "approval", decision: "allow", tool_name: call.tool.name });
      return next();
    });
    const { trajectory } = await trace(() => wrapTool(issueRefund, gate).execute({ order_id: "A-1", amount: 1 }), deterministic());
    expect(trajectory.events.map((e) => [e.type, e.id, e.parent_id])).toEqual([
      ["approval", "evt_2", "evt_1"],
      ["tool_call", "evt_1", undefined],
    ]);
  });

  it("still records a tool_call with an error when a gate refuses the call, and parents what the gate emitted", async () => {
    const execute = vi.fn();
    const tool = defineTool({ name: "issue_refund", input_schema: { type: "object" }, execute });
    const denied = new ViewportError("hitl.action_denied", "refunds over $100 need a human");
    const gate = toolMiddleware(async (call) => {
      emit({ type: "approval", decision: "deny", tool_name: call.tool.name, reason: "over limit" });
      throw denied;
    });
    let thrown: unknown;
    const { trajectory } = await trace(async () => {
      thrown = await wrapTool(tool, gate)
        .execute({ amount: 500 })
        .catch((e: unknown) => e);
    }, deterministic());
    expect(thrown).toBe(denied);
    expect(execute).not.toHaveBeenCalled();
    expect(trajectory.events).toEqual([
      { type: "approval", decision: "deny", tool_name: "issue_refund", reason: "over limit", id: "evt_2", parent_id: "evt_1" },
      {
        type: "tool_call",
        id: "evt_1",
        started_at: "2026-01-01T00:00:00.000Z",
        tool_name: "issue_refund",
        args: { amount: 500 },
        error: { type: "hitl.action_denied", message: "refunds over $100 need a human" },
        latency_ms: 0,
      },
    ]);
  });

  it("applies middlewares first-outermost and records once however many times it is wrapped", async () => {
    const log: string[] = [];
    const once = wrapTool(issueRefund, tracing(log, "a"), tracing(log, "b"));
    const twice = wrapTool(once, tracing(log, "c"));
    const { trajectory } = await trace(() => twice.execute({ order_id: "A-1", amount: 1 }));
    expect(log).toEqual(["c>", "a>", "b>", "<b", "<a", "<c"]);
    expect(toolCalls(trajectory)).toHaveLength(1);
  });

  it("records a foreign tool that does no recording of its own", async () => {
    const foreign: Tool = { name: "search", input_schema: { type: "object" }, execute: async (args) => ({ hits: [args] }) };
    expect(_isRecorded(foreign)).toBe(false);
    const wrapped = wrapTool(foreign);
    expect(_isRecorded(wrapped)).toBe(true);
    const { trajectory } = await trace(() => wrapped.execute({ q: "x" }));
    expect(toolCalls(trajectory)).toMatchObject([{ tool_name: "search", args: { q: "x" }, result: { hits: [{ q: "x" }] } }]);
  });

  it("does not record twice when a plain middleware sits between two recorded layers", async () => {
    const log: string[] = [];
    const inner = tracing(log, "plain")(issueRefund); // the spread drops the recorded marker
    expect(_isRecorded(inner)).toBe(false);
    const { trajectory } = await trace(() => wrapTool(inner).execute({ order_id: "A-1", amount: 1 }));
    expect(toolCalls(trajectory)).toHaveLength(1);
  });

  it("records a different tool with the same name nested inside", async () => {
    const inner = fakeTool("search", ["inner"]);
    const outer = defineTool({ name: "search", input_schema: { type: "object" }, execute: () => inner.execute({}) });
    const { trajectory } = await trace(() => outer.execute({}), deterministic());
    expect(trajectory.events.map((e) => [e.id, e.parent_id])).toEqual([
      ["evt_2", "evt_1"],
      ["evt_1", undefined],
    ]);
  });

  it("records a foreign tool's synchronous throw", async () => {
    const foreign = {
      name: "sync",
      input_schema: {},
      execute: () => {
        throw new Error("sync boom");
      },
    } as unknown as Tool;
    const sink = collect();
    await expect(withSink(sink, () => wrapTool(foreign).execute({}))).rejects.toThrow("sync boom");
    expect(sink.events[0]).toMatchObject({ error: { type: "Error", message: "sync boom" } });
  });
});

describe("compose", () => {
  it("applies the first middleware outermost: compose(a, b)(t) is a(b(t))", async () => {
    const log: string[] = [];
    await compose(tracing(log, "a"), tracing(log, "b"))(issueRefund).execute({ order_id: "A-1", amount: 1 });
    expect(log).toEqual(["a>", "b>", "<b", "<a"]);
  });

  it("is the identity with no middlewares", () => {
    expect(compose()(issueRefund)).toBe(issueRefund);
  });
});

describe("toolMiddleware", () => {
  it("sees the tool, args and context, and continues with next()", async () => {
    const seen: unknown[] = [];
    const mw = toolMiddleware(async (call, next) => {
      seen.push(call.tool.name, call.args, call.context);
      return next();
    });
    await expect(mw(issueRefund).execute({ order_id: "A-7", amount: 1 })).resolves.toEqual({ refund_id: "R-7" });
    expect(seen).toEqual(["issue_refund", { order_id: "A-7", amount: 1 }, {}]);
  });

  it("can rewrite args and context, or answer without calling the tool", async () => {
    const tool = fakeTool("echo", (args, ctx) => ({ args, callId: ctx.callId }));
    const rewrite = toolMiddleware((call, next) => next({ ...(call.args as object), redacted: true }, { ...call.context, callId: "c2" }));
    await expect(rewrite(tool).execute({ a: 1 }, { callId: "c1" })).resolves.toEqual({ args: { a: 1, redacted: true }, callId: "c2" });
    const cached = toolMiddleware(async () => "from cache");
    await expect(cached(tool).execute({})).resolves.toBe("from cache");
    expect(tool.calls).toHaveLength(1);
  });

  it("keeps the descriptor", () => {
    const mw = toolMiddleware((_, next) => next());
    expect(mw(issueRefund)).toMatchObject({ name: "issue_refund", description: "Refund an order.", input_schema: refundSchema });
  });
});

describe("sinks that throw", () => {
  const brokenOnFinish = () => ({
    emit: () => {
      throw new Error("sink down");
    },
  });

  it("never turn a successful call into a failure; the sink error is reported", async () => {
    const reportError = vi.fn();
    vi.stubGlobal("reportError", reportError);
    try {
      await expect(withSink(brokenOnFinish(), () => issueRefund.execute({ order_id: "A-1", amount: 1 }))).resolves.toEqual({
        refund_id: "R-1",
      });
      expect(reportError).toHaveBeenCalledWith(new Error("sink down"));
    } finally {
      vi.unstubAllGlobals();
    }
  });

  it("never replace the tool's own error", async () => {
    const boom = new Error("tool failed");
    const errors = vi.spyOn(console, "error").mockImplementation(() => {});
    try {
      await expect(withSink(brokenOnFinish(), () => fakeTool("t", [boom]).execute({}))).rejects.toBe(boom);
      expect(errors).toHaveBeenCalledWith(new Error("sink down"));
    } finally {
      errors.mockRestore();
    }
  });

  it("still fail the call when they throw as the call starts", async () => {
    const execute = vi.fn();
    const tool = defineTool({ name: "t", input_schema: { type: "object" }, execute });
    const brokenOnStart = {
      emit: () => {},
      start: () => {
        throw new Error("cannot start");
      },
    };
    await expect(withSink(brokenOnStart, () => tool.execute({}))).rejects.toThrow("cannot start");
    expect(execute).not.toHaveBeenCalled();
  });
});

describe("a transforming validator runs once per call", () => {
  it("passes the call's validated args, or a canonically equal copy, straight through; new args are validated", async () => {
    let runs = 0;
    const schema = standard<{ n: string }>({ type: "object", properties: { n: { type: "string" } } }, (v) => {
      runs++;
      return { value: { n: `${(v as { n: string }).n}!` } };
    });
    const seen: unknown[] = [];
    const shout = defineTool({ name: "shout", input_schema: schema, execute: (a: { n: string }) => a.n });
    const replay = (pick: (args: { n: string }) => unknown) =>
      wrapTool(
        shout,
        toolMiddleware(async (call, next) => {
          seen.push(call.args);
          return next(pick(call.args as { n: string }));
        }),
      );
    // The very object, then a JSON copy of it (a gate re-reading its stored grant): one validation each.
    expect(await replay((a) => a).execute({ n: "a" })).toBe("a!");
    expect(await replay((a) => JSON.parse(JSON.stringify(a))).execute({ n: "a" })).toBe("a!");
    expect(runs).toBe(2);
    // Different args are input: validated (and transformed) once.
    expect(await replay(() => ({ n: "b" })).execute({ n: "a" })).toBe("b!");
    expect(runs).toBe(4);
    expect(seen).toEqual([{ n: "a!" }, { n: "a!" }, { n: "a!" }]);
  });
});
