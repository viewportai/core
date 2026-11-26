import { describe, expect, it } from "vitest";
import { ViewportError } from "../src/errors.js";
import { TrajectoryRecorder, trace, traceSettled } from "../src/recorder.js";
import { emit, span, withSink } from "../src/sink.js";
import { collect, FakeClock, fakeTool, SequentialIds } from "../src/testing/index.js";
import { TRAJECTORY_SCHEMA_URL, toolCalls } from "../src/trajectory.js";

const deterministic = () => ({ clock: new FakeClock(), ids: new SequentialIds() });

describe("TrajectoryRecorder", () => {
  it("builds a trajectory with schema, id, start time and latency", () => {
    const { clock, ids } = deterministic();
    const recorder = new TrajectoryRecorder({ clock, ids, input: "refund A-1001", attributes: { "app.user": "u1" } });
    recorder.emit({ type: "skill_load", skill: "refunds" });
    clock.advance(250);
    expect(recorder.finish({ output: { ok: true } })).toEqual({
      $schema: TRAJECTORY_SCHEMA_URL,
      id: "trj_1",
      started_at: "2026-01-01T00:00:00.000Z",
      latency_ms: 250,
      input: "refund A-1001",
      output: { ok: true },
      attributes: { "app.user": "u1" },
      events: [{ type: "skill_load", skill: "refunds", id: "evt_1" }],
    });
  });

  it("keeps ids events already have", () => {
    const recorder = new TrajectoryRecorder(deterministic());
    recorder.emit({ type: "skill_load", skill: "a", id: "custom" });
    recorder.emit({ type: "skill_load", skill: "b" });
    expect(recorder.events.map((e) => e.id)).toEqual(["custom", "evt_1"]);
  });

  it("is usable as a bare function sink", () => {
    const recorder = new TrajectoryRecorder(deterministic());
    const { emit: asFunction } = recorder;
    withSink(asFunction, () => emit({ type: "skill_load", skill: "a" }));
    expect(recorder.events).toHaveLength(1);
  });

  it("normalizes a thrown error and passes an ErrorInfo through", () => {
    const recorder = new TrajectoryRecorder(deterministic());
    expect(recorder.finish({ error: new RangeError("too big") }).error).toEqual({ type: "RangeError", message: "too big" });
    expect(recorder.finish({ error: { type: "evals.timeout", message: "30s" } }).error).toEqual({ type: "evals.timeout", message: "30s" });
    expect(recorder.finish({ error: "plain" }).error).toEqual({ type: "Error", message: "plain" });
  });

  it("omits what was not given, and records null output as null", () => {
    const t = new TrajectoryRecorder(deterministic()).finish();
    expect(Object.keys(t).sort()).toEqual(["$schema", "events", "id", "latency_ms", "started_at"]);
    expect(new TrajectoryRecorder(deterministic()).finish({ output: null }).output).toBeNull();
  });

  it("can finish more than once, each time with a snapshot of the events", () => {
    const recorder = new TrajectoryRecorder(deterministic());
    const first = recorder.finish();
    recorder.emit({ type: "skill_load", skill: "late" });
    expect(first.events).toEqual([]);
    expect(recorder.finish().events).toHaveLength(1);
  });

  it("defaults to the system clock and ULID ids", () => {
    const recorder = new TrajectoryRecorder();
    expect(recorder.id).toMatch(/^trj_[0-9A-Z]{26}$/);
    expect(Math.abs(recorder.startedAt - Date.now())).toBeLessThan(1000);
  });
});

describe("trace", () => {
  it("returns the result, the events and the trajectory", async () => {
    const lookup = fakeTool("lookup_order", [{ status: "shipped" }]);
    const { result, events, trajectory } = await trace(
      async () => {
        await lookup.execute({ order_id: "A-1" });
        return "shipped";
      },
      { ...deterministic(), input: "where is A-1?" },
    );
    expect(result).toBe("shipped");
    expect(events).toBe(trajectory.events);
    expect(trajectory).toMatchObject({ id: "trj_1", input: "where is A-1?", output: "shipped" });
    expect(toolCalls(trajectory)).toEqual([
      {
        type: "tool_call",
        id: "evt_1",
        started_at: "2026-01-01T00:00:00.000Z",
        tool_name: "lookup_order",
        args: { order_id: "A-1" },
        result: { status: "shipped" },
        latency_ms: 0,
      },
    ]);
  });

  it("works with a synchronous body and maps the output", async () => {
    const { result, trajectory } = await trace(() => ({ answer: 42, debug: "x" }), { output: (r) => r.answer });
    expect(result).toEqual({ answer: 42, debug: "x" });
    expect(trajectory.output).toBe(42);
  });

  it("lets events also reach enclosing sinks", async () => {
    const outer = collect();
    await withSink(outer, () => trace(() => emit({ type: "skill_load", skill: "a" })));
    expect(outer.events).toHaveLength(1);
  });

  it("nests: an inner trace inherits clock and ids and its events reach the outer trace", async () => {
    const options = deterministic();
    const { trajectory: outer } = await trace(async () => {
      const { trajectory: inner } = await trace(() => emit({ type: "skill_load", skill: "a" }));
      expect(inner.id).toBe("trj_2");
      expect(inner.started_at).toBe("2026-01-01T00:00:00.000Z");
      expect(inner.events.map((e) => e.id)).toEqual(["evt_1"]);
    }, options);
    expect(outer.events.map((e) => e.id)).toEqual(["evt_1"]);
  });

  it("starts a fresh scope: an enclosing span is not the parent of events inside the trace", async () => {
    const outer = collect();
    let inner: readonly unknown[] = [];
    await withSink(outer, () =>
      span({ type: "agent", name: "a", id: "agent_1" }, async () => {
        inner = (await trace(() => emit({ type: "skill_load", skill: "x" }))).events;
      }),
    );
    expect(inner).toEqual([expect.not.objectContaining({ parent_id: expect.anything() })]);
  });

  it("rethrows the body's error unchanged", async () => {
    const boom = new ViewportError("hitl.action_denied", "denied");
    await expect(
      trace(() => {
        throw boom;
      }),
    ).rejects.toBe(boom);
  });
});

describe("traceSettled", () => {
  it("keeps the trajectory of a failed run, with the error recorded and the events so far", async () => {
    const boom = new ViewportError("hitl.action_denied", "refund needs approval");
    const refund = fakeTool("issue_refund", [boom]);
    const run = await traceSettled(
      async () => {
        emit({ type: "skill_load", skill: "refunds" });
        await refund.execute({ order_id: "A-1" });
        return "unreachable";
      },
      { ...deterministic(), input: "refund A-1" },
    );
    expect(run.ok).toBe(false);
    if (run.ok) return;
    expect(run.error).toBe(boom);
    expect(run.events).toBe(run.trajectory.events);
    expect(run.trajectory).toMatchObject({
      id: "trj_1",
      input: "refund A-1",
      error: { type: "hitl.action_denied", message: "refund needs approval" },
    });
    expect(run.trajectory).not.toHaveProperty("output");
    expect(run.events.map((e) => e.type)).toEqual(["skill_load", "tool_call"]);
    expect(toolCalls(run.trajectory)[0]?.error).toEqual({ type: "hitl.action_denied", message: "refund needs approval" });
  });

  it("captures synchronous throws and non-Error values", async () => {
    const run = await traceSettled(() => {
      throw "plain string";
    });
    expect(run).toMatchObject({ ok: false, error: "plain string", trajectory: { error: { type: "Error", message: "plain string" } } });
  });

  it("settles successful runs like trace()", async () => {
    const run = await traceSettled(() => 7, { output: (n) => n * 2 });
    expect(run).toMatchObject({ ok: true, result: 7, trajectory: { output: 14 } });
  });

  it("still rejects when the output mapper throws", async () => {
    await expect(
      traceSettled(() => 1, {
        output: () => {
          throw new Error("bad mapper");
        },
      }),
    ).rejects.toThrow("bad mapper");
  });
});

describe("durable re-execution", () => {
  it("a step re-executed with seeded ids records each event once, the last version in place", async () => {
    const { SeededIds } = await import("../src/store/index.js");
    const { emit: send } = await import("../src/sink.js");
    const { withIds } = await import("../src/store/index.js");
    const step = (content: string) =>
      withIds(new SeededIds("wf_1:step_2"), () => send({ type: "message", role: "assistant", content } as never));
    const { trajectory } = await trace(() => {
      step("first try");
      send({ type: "message", role: "user", content: "between" } as never);
      step("retried");
    });
    expect(trajectory.events.map((e) => (e as { content: string }).content)).toEqual(["between", "retried"]);
  });
});
