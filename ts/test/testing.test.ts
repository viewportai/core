import { describe, expect, it } from "vitest";
import { ViewportError } from "../src/errors.js";
import { trace } from "../src/recorder.js";
import { validate } from "../src/schema/index.js";
import { emit, withSink } from "../src/sink.js";
import { collect, FAKE_EPOCH, FakeClock, fakeTool, normalize, SequentialIds, trajectory } from "../src/testing/index.js";
import { TRAJECTORY_SCHEMA_URL, toolCalls } from "../src/trajectory.js";

describe("FakeClock", () => {
  it("starts at 2026-01-01 and moves only when told", () => {
    const clock = new FakeClock();
    expect(clock.now()).toBe(FAKE_EPOCH);
    expect(new Date(FAKE_EPOCH).toISOString()).toBe("2026-01-01T00:00:00.000Z");
    expect(clock.advance(1500).advance(0.5).now()).toBe(FAKE_EPOCH + 1500.5);
  });

  it("starts at or jumps to a number, an ISO string or a Date", () => {
    expect(new FakeClock(42).now()).toBe(42);
    expect(new FakeClock("2026-11-25T10:00:00Z").now()).toBe(Date.UTC(2026, 10, 25, 10));
    expect(new FakeClock(new Date(7)).now()).toBe(7);
    expect(new FakeClock().set("1970-01-01T00:00:01Z").now()).toBe(1000);
  });

  it("refuses to go backwards or by a non-number", () => {
    const clock = new FakeClock();
    expect(() => clock.advance(-1)).toThrow(RangeError);
    expect(() => clock.advance(Number.NaN)).toThrow("FakeClock.advance needs a non-negative number");
    expect(clock.now()).toBe(FAKE_EPOCH);
  });
});

describe("SequentialIds", () => {
  it("counts per prefix", () => {
    const ids = new SequentialIds();
    expect([ids.next("evt"), ids.next("trj"), ids.next("evt"), ids.next("apr")]).toEqual(["evt_1", "trj_1", "evt_2", "apr_1"]);
  });
});

describe("collect", () => {
  it("keeps emitted and started events, and clears both", async () => {
    const sink = collect();
    await withSink(sink, () => fakeTool("t", ["ok"]).execute({}));
    expect(sink.started.map((e) => e.type)).toEqual(["tool_call"]);
    expect(sink.events.map((e) => e.type)).toEqual(["tool_call"]);
    sink.clear();
    expect(sink.events).toEqual([]);
    expect(sink.started).toEqual([]);
  });
});

describe("trajectory builder", () => {
  it("builds a schema-valid trajectory with sequential ids, a fixed start and agent parenting", () => {
    const t = trajectory()
      .input("refund A-1")
      .agent("support", { input: "hi" })
      .message("user", "refund A-1")
      .model("claude-x", { usage: { input_tokens: 10 } })
      .tool("issue_refund", { args: { order_id: "A-1" }, result: { ok: true } })
      .approval("allow", { status: "allowed" })
      .skillLoad("refunds", { tokens: 120 })
      .handoff("billing", { from_agent: "support" })
      .agent("billing")
      .tool("charge", { error: { type: "Declined", message: "card" } })
      .output("done")
      .latency(900)
      .attributes({ "app.env": "test" })
      .error("late failure")
      .build();
    expect(validate("trajectory/v1", t)).toEqual([]);
    expect(t).toMatchObject({
      $schema: TRAJECTORY_SCHEMA_URL,
      id: "trj_1",
      started_at: "2026-01-01T00:00:00.000Z",
      input: "refund A-1",
      output: "done",
      latency_ms: 900,
      attributes: { "app.env": "test" },
      error: { type: "Error", message: "late failure" },
    });
    expect(t.events.map((e) => [e.id, e.type, e.parent_id])).toEqual([
      ["evt_1", "agent", undefined],
      ["evt_2", "message", "evt_1"],
      ["evt_3", "model_call", "evt_1"],
      ["evt_4", "tool_call", "evt_1"],
      ["evt_5", "approval", "evt_1"],
      ["evt_6", "skill_load", "evt_1"],
      ["evt_7", "handoff", "evt_1"],
      ["evt_8", "agent", undefined],
      ["evt_9", "tool_call", "evt_8"],
    ]);
  });

  it("turns string errors into ErrorInfo and keeps explicit ids and parents", () => {
    const t = trajectory()
      .agent("a")
      .tool("t", { error: "boom", parent_id: "custom_parent" })
      .event({ type: "skill_unload", skill: "s", id: "mine" })
      .error({ type: "Timeout", message: "30s" })
      .build();
    expect(toolCalls(t)[0]).toMatchObject({ error: { type: "Error", message: "boom" }, parent_id: "custom_parent" });
    expect(t.events[2]?.id).toBe("mine");
    expect(t.error).toEqual({ type: "Timeout", message: "30s" });
  });

  it("returns an independent copy on each build", () => {
    const b = trajectory().tool("t", { args: { a: 1 } });
    const first = b.build();
    (first.events[0] as { args: { a: number } }).args.a = 2;
    expect((b.build().events[0] as { args: { a: number } }).args.a).toBe(1);
  });
});

describe("normalize", () => {
  it("drops timing and renumbers ids, remapping parent_id and tool_call_id", async () => {
    const gate = fakeTool("issue_refund", () => {
      emit({ type: "approval", decision: "allow", tool_call_id: "will be remapped" });
      return "ok";
    });
    const { trajectory: t } = await trace(() => gate.execute({ amount: 1 }));
    const approval = t.events[0] as { tool_call_id?: string; parent_id?: string };
    approval.tool_call_id = approval.parent_id;
    const n = normalize(t);
    expect(n).toEqual({
      $schema: TRAJECTORY_SCHEMA_URL,
      id: "trj_1",
      output: "ok",
      events: [
        { type: "approval", decision: "allow", id: "evt_1", parent_id: "evt_2", tool_call_id: "evt_2" },
        { type: "tool_call", id: "evt_2", tool_name: "issue_refund", args: { amount: 1 }, result: "ok" },
      ],
    });
    expect(t.events[0]?.id).not.toBe("evt_1"); // the input is not modified
  });

  it("leaves references to unknown ids and id-less events alone", () => {
    const t = normalize({ events: [{ type: "approval", decision: "deny", parent_id: "outside" }] });
    expect(t).toEqual({ events: [{ type: "approval", decision: "deny", parent_id: "outside" }] });
  });
});

describe("fakeTool", () => {
  it("returns scripted responses in order, throws scripted errors, and records calls", async () => {
    const declined = new Error("declined");
    const tool = fakeTool("charge", [{ id: "ch_1" }, declined, "third"]);
    await expect(tool.execute({ amount: 1 })).resolves.toEqual({ id: "ch_1" });
    await expect(tool.execute({ amount: 2 })).rejects.toBe(declined);
    await expect(tool.execute({ amount: 3 }, { callId: "c3" })).resolves.toBe("third");
    expect(tool.calls).toEqual([
      { args: { amount: 1 }, context: {} },
      { args: { amount: 2 }, context: {} },
      { args: { amount: 3 }, context: { callId: "c3" } },
    ]);
  });

  it("throws core.fake_exhausted past the end of the script", async () => {
    const tool = fakeTool("t");
    const err = await tool.execute({}).catch((e: unknown) => e);
    expect(err).toBeInstanceOf(ViewportError);
    expect(err).toMatchObject({ code: "core.fake_exhausted", message: 'fake tool "t" has no response for call 1' });
  });

  it("returns a fresh copy of scripted objects, so callers cannot mutate the script", async () => {
    const tool = fakeTool("t", [{ n: 1 }, [1]]);
    const first = (await tool.execute({})) as { n: number };
    first.n = 99;
    expect(await tool.execute({})).toEqual([1]);
    const again = fakeTool("t", [{ n: 1 }]);
    expect(await again.execute({})).toEqual({ n: 1 });
  });

  it("runs a behavior function with args and context", async () => {
    const tool = fakeTool(
      "add",
      (args: Record<string, unknown>, ctx) => (args.a as number) + (args.b as number) + (ctx.attributes?.bonus as number),
    );
    await expect(tool.execute({ a: 1, b: 2 }, { attributes: { bonus: 10 } })).resolves.toBe(13);
  });

  it("carries a description and schema, and records like any tool", async () => {
    const tool = fakeTool("search", ["hit"], { description: "Search.", input_schema: { type: "object", required: ["q"] } });
    expect(tool).toMatchObject({ name: "search", description: "Search.", input_schema: { type: "object", required: ["q"] } });
    expect(fakeTool("bare").input_schema).toEqual({ type: "object" });
    expect(Object.keys(tool)).not.toContain("calls");
    const { trajectory: t } = await trace(() => tool.execute({ q: "x" }));
    expect(toolCalls(t)).toMatchObject([{ tool_name: "search", args: { q: "x" }, result: "hit" }]);
  });
});
