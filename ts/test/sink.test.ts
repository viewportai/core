import { AsyncLocalStorage } from "node:async_hooks";
import { afterEach, describe, expect, it, vi } from "vitest";
import type { Event } from "../src/generated/types.js";
import { trace } from "../src/recorder.js";
import { currentClock, currentIds, currentSpanId, emit, hasSink, type Sink, span, withSink } from "../src/sink.js";
import { collect, FakeClock, SequentialIds } from "../src/testing/index.js";
import { systemClock } from "../src/time.js";
import { defineTool } from "../src/tool.js";

const KEY = Symbol.for("viewportai.sink");
const approval = (fields: Partial<Event> = {}): Event => ({ type: "approval", decision: "allow", ...fields }) as Event;

/** A sink that appends `name:<event type>` to a shared log, to observe delivery order across sinks. */
const logging = (log: string[], name: string): Sink => ({ emit: (e) => void log.push(`${name}:${e.type}`) });

const tick = () => new Promise<void>((r) => setTimeout(r, 0));

describe("emit", () => {
  it("does nothing with no sink in scope", () => {
    expect(hasSink()).toBe(false);
    expect(() => emit(approval())).not.toThrow();
  });

  it("delivers to every enclosing sink, innermost first", () => {
    const log: string[] = [];
    withSink(logging(log, "outer"), () => {
      withSink(logging(log, "inner"), () => emit(approval()));
      emit({ type: "skill_load", skill: "refunds" });
    });
    expect(log).toEqual(["inner:approval", "outer:approval", "outer:skill_load"]);
  });

  it("accepts a bare function as a sink", () => {
    const seen: Event[] = [];
    withSink(
      (e) => seen.push(e),
      () => emit(approval()),
    );
    expect(seen).toEqual([{ ...approval(), id: expect.stringMatching(/^evt_/) }]);
  });

  it("gives an event without an id one id that every sink and every nested trace sees", async () => {
    const outer = collect();
    let inner: readonly Event[] = [];
    await trace(
      () =>
        withSink(outer, async () => {
          inner = (await trace(() => emit(approval()))).events;
          emit(approval({ id: "kept" }));
        }),
      { ids: new SequentialIds() },
    );
    expect(inner.map((e) => e.id)).toEqual(["evt_1"]);
    expect(outer.events.map((e) => e.id)).toEqual(["evt_1", "kept"]);
  });

  it("sends only to an explicit sink, bypassing the ambient chain", () => {
    const ambient = collect();
    const explicit = collect();
    withSink(ambient, () => emit(approval(), { sink: explicit }));
    expect(explicit.events).toHaveLength(1);
    expect(ambient.events).toEqual([]);
    emit(approval(), { sink: explicit });
    expect(explicit.events).toHaveLength(2);
  });

  it("gives every sink the event, then throws the first sink error to the emitter", () => {
    const first = new Error("first");
    const log: string[] = [];
    const throwing = (err: Error): Sink => ({
      emit: () => {
        log.push(err.message);
        throw err;
      },
    });
    expect(() =>
      withSink(logging(log, "outer"), () =>
        withSink(throwing(new Error("second")), () => withSink(throwing(first), () => emit(approval()))),
      ),
    ).toThrow(first);
    expect(log).toEqual(["first", "second", "outer:approval"]);
  });

  it("ends the scope when an async body settles", async () => {
    const a = collect();
    await withSink(a, async () => {
      await tick();
      emit(approval());
    });
    emit(approval());
    expect(a.events).toHaveLength(1);
  });
});

describe("withSink", () => {
  it("returns what the body returns, sync or async", async () => {
    expect(withSink(collect(), () => 42)).toBe(42);
    await expect(withSink(collect(), async () => "later")).resolves.toBe("later");
  });

  it("reports hasSink only inside the scope", () => {
    expect(withSink(collect(), hasSink)).toBe(true);
    expect(hasSink()).toBe(false);
  });

  it("keeps concurrent tasks isolated across interleaved awaits", async () => {
    const a = collect();
    const b = collect();
    const task = (sink: Sink, skill: string, delays: number[]) =>
      withSink(sink, async () => {
        for (const ms of delays) {
          await new Promise((r) => setTimeout(r, ms));
          emit({ type: "skill_load", skill });
        }
      });
    await Promise.all([task(a, "a", [3, 0, 2]), task(b, "b", [0, 2, 1])]);
    expect(a.events.map((e) => (e as { skill: string }).skill)).toEqual(["a", "a", "a"]);
    expect(b.events.map((e) => (e as { skill: string }).skill)).toEqual(["b", "b", "b"]);
  });
});

describe("currentClock and currentIds", () => {
  it("default to the system clock and ULIDs", () => {
    expect(currentClock()).toBe(systemClock);
    expect(currentIds().next("evt")).toMatch(/^evt_[0-9A-Z]{26}$/);
  });

  it("come from the innermost trace that set them", async () => {
    const clock = new FakeClock();
    const ids = new SequentialIds();
    await trace(
      () => {
        expect(currentClock()).toBe(clock);
        expect(currentIds()).toBe(ids);
        withSink(collect(), () => expect(currentClock()).toBe(clock)); // withSink keeps them
      },
      { clock, ids },
    );
  });
});

describe("span", () => {
  it("opens with id and started_at, then emits with latency_ms when the body settles", async () => {
    const clock = new FakeClock();
    const sink = collect();
    const { result } = await trace(
      () =>
        withSink(sink, () =>
          span({ type: "agent", name: "support" }, async (s) => {
            expect(sink.started).toEqual([{ type: "agent", name: "support", id: "evt_1", started_at: "2026-01-01T00:00:00.000Z" }]);
            clock.advance(12.3456);
            s.set({ output: "done" });
            return "result";
          }),
        ),
      { clock, ids: new SequentialIds() },
    );
    expect(result).toBe("result");
    expect(sink.events).toEqual([
      { type: "agent", name: "support", id: "evt_1", started_at: "2026-01-01T00:00:00.000Z", output: "done", latency_ms: 12.346 },
    ]);
  });

  it("parents events emitted inside it, without overriding an explicit parent_id", async () => {
    const sink = collect();
    await withSink(sink, () =>
      span({ type: "agent", name: "outer", id: "agent_1" }, async () => {
        emit(approval());
        emit(approval({ parent_id: "elsewhere" }));
        await span({ type: "agent", name: "inner", id: "agent_2" }, () => emit(approval()));
      }),
    );
    expect(sink.events.map((e) => [e.type, e.parent_id])).toEqual([
      ["approval", "agent_1"],
      ["approval", "elsewhere"],
      ["approval", "agent_2"],
      ["agent", "agent_1"],
      ["agent", undefined],
    ]);
  });

  it("keeps an explicit parent_id on the span itself", async () => {
    const sink = collect();
    await withSink(sink, () => span({ type: "agent", name: "a", parent_id: "trj_root" }, () => undefined));
    expect(sink.events[0]?.parent_id).toBe("trj_root");
  });

  it("keeps an explicit null parent_id, on spans and on emitted events", async () => {
    const sink = collect();
    await withSink(sink, () =>
      span({ type: "agent", name: "outer", id: "a1" }, async () => {
        emit(approval({ parent_id: null as unknown as string }));
        await span({ type: "agent", name: "root", parent_id: null as unknown as string }, () => undefined);
      }),
    );
    expect(sink.events.map((e) => e.parent_id)).toEqual([null, null, undefined]);
  });

  it("returns the body's result even when a sink throws on the final event, reporting the sink error", async () => {
    const errors = vi.spyOn(console, "error").mockImplementation(() => {});
    const broken = {
      emit: () => {
        throw new Error("sink down");
      },
    };
    try {
      await expect(withSink(broken, () => span({ type: "agent", name: "a" }, () => "done"))).resolves.toBe("done");
      const boom = new Error("body failed");
      await expect(
        withSink(broken, () =>
          span({ type: "agent", name: "a" }, () => {
            throw boom;
          }),
        ),
      ).rejects.toBe(boom);
      expect(errors).toHaveBeenCalledTimes(2);
    } finally {
      errors.mockRestore();
    }
  });

  it("records a throw as error and rethrows it unchanged", async () => {
    const sink = collect();
    const boom = new TypeError("bad input");
    await expect(
      withSink(sink, () =>
        span({ type: "agent", name: "a" }, () => {
          throw boom;
        }),
      ),
    ).rejects.toBe(boom);
    expect(sink.events[0]).toMatchObject({ type: "agent", error: { type: "TypeError", message: "bad input" } });
  });

  it("keeps an error the body set itself", async () => {
    const sink = collect();
    await expect(
      withSink(sink, () =>
        span({ type: "agent", name: "a" }, (s) => {
          s.set({ error: { type: "Refused", message: "policy" } });
          throw new Error("ignored");
        }),
      ),
    ).rejects.toThrow("ignored");
    expect(sink.events[0]).toMatchObject({ error: { type: "Refused", message: "policy" } });
  });

  it("just runs the body when no sink is in scope", async () => {
    const seen: string[] = [];
    const result = await span({ type: "agent", name: "a" }, (s) => {
      seen.push(s.id);
      s.set({ output: 1 });
      return 7;
    });
    expect(result).toBe(7);
    expect(seen).toEqual([""]);
    await span({ type: "agent", name: "a", id: "given" }, (s) => void seen.push(s.id));
    expect(seen).toEqual(["", "given"]);
  });

  it("records to an explicit sink, which also receives events emitted inside", async () => {
    const ambient = collect();
    const explicit = collect();
    await withSink(ambient, () => span({ type: "agent", name: "a" }, () => emit(approval()), { sink: explicit }));
    expect(explicit.events.map((e) => e.type)).toEqual(["approval", "agent"]);
    expect(explicit.started.map((e) => e.type)).toEqual(["agent"]);
    expect(ambient.events).toEqual([]);
  });

  it("calls start only on sinks that implement it", async () => {
    const plain: Event[] = [];
    const full = collect();
    await withSink(full, () =>
      withSink(
        (e) => plain.push(e),
        () => span({ type: "agent", name: "a" }, () => 1),
      ),
    );
    expect(full.started).toHaveLength(1);
    expect(plain).toHaveLength(1);
  });
});

describe("scope storage", () => {
  afterEach(() => {
    vi.restoreAllMocks();
    // Drop whatever storage a test installed; the next call recreates the default AsyncLocalStorage one.
    delete (globalThis as Record<symbol, unknown>)[KEY];
    delete (globalThis as { AsyncLocalStorage?: unknown }).AsyncLocalStorage;
  });

  it("lives on a Symbol.for global, so two copies of core share one scope", async () => {
    vi.resetModules();
    const copy = await import("../src/sink.js");
    expect(copy.emit).not.toBe(emit);
    const sink = collect();
    withSink(sink, () => copy.emit(approval()));
    copy.withSink(sink, () => emit(approval({ reason: "b" })));
    expect(sink.events).toHaveLength(2);
    expect(Object.getOwnPropertyDescriptor(globalThis, KEY)).toMatchObject({ enumerable: false, writable: false });
  });

  it("replaces a shared scope left by an incompatible version", () => {
    Object.defineProperty(globalThis, KEY, { value: { version: 0 }, configurable: true });
    const sink = collect();
    withSink(sink, () => emit(approval()));
    expect(sink.events).toHaveLength(1);
    expect((globalThis as Record<symbol, { version: number }>)[KEY]?.version).toBe(1);
  });

  it("uses a global AsyncLocalStorage when node:async_hooks is not reachable (Workers, Edge)", async () => {
    delete (globalThis as Record<symbol, unknown>)[KEY];
    vi.spyOn(process, "getBuiltinModule").mockReturnValue(undefined as never);
    (globalThis as { AsyncLocalStorage?: unknown }).AsyncLocalStorage = AsyncLocalStorage;
    const sink = collect();
    await withSink(sink, async () => {
      await tick();
      emit(approval());
    });
    expect(sink.events).toHaveLength(1);
  });

  it("falls back to a synchronous stack without any AsyncLocalStorage", async () => {
    delete (globalThis as Record<symbol, unknown>)[KEY];
    vi.spyOn(process, "getBuiltinModule").mockReturnValue(undefined as never);
    const outer = collect();
    const inner = collect();
    withSink(outer, () => {
      withSink(inner, () => emit(approval()));
      emit(approval());
    });
    expect(inner.events).toHaveLength(1);
    expect(outer.events).toHaveLength(2);

    // The scope is restored even when the body throws.
    expect(() =>
      withSink(outer, () => {
        throw new Error("x");
      }),
    ).toThrow("x");
    expect(hasSink()).toBe(false);

    // Documented limit: the scope does not survive an await.
    const late = collect();
    await withSink(late, async () => {
      await tick();
      emit(approval());
    });
    expect(late.events).toEqual([]);
  });
});

describe("currentSpanId", () => {
  it("is the innermost open span, then the tool call, and undefined outside", async () => {
    const seen: Array<string | undefined> = [currentSpanId()];
    const probe = defineTool({
      name: "probe",
      input_schema: { type: "object" },
      execute: async () => {
        seen.push(currentSpanId());
        return "ok";
      },
    });
    const { trajectory } = await trace(() =>
      span({ type: "agent", name: "a" }, async () => {
        seen.push(currentSpanId());
        await probe.execute({});
        seen.push(currentSpanId());
      }),
    );
    const [call, agent] = trajectory.events;
    expect(seen).toEqual([undefined, agent?.id, call?.id, agent?.id]);
  });
});

describe("tenant and withIds", () => {
  it("trace(tenant) marks the trajectory and fills every event that has none", async () => {
    const { withIds } = await import("../src/store/index.js");
    const { SeededIds } = await import("../src/store/index.js");
    const { defineTool } = await import("../src/tool.js");
    const probe = defineTool({ name: "probe", input_schema: { type: "object" }, execute: async () => "ok" });
    const { trajectory } = await trace(
      async () => {
        emit({ type: "message", role: "user", content: "hi" } as Event);
        emit({ type: "message", role: "user", content: "other", tenant: "globex" } as Event);
        await span({ type: "agent", name: "a" }, () => probe.execute({}));
        await trace(() => emit({ type: "message", role: "assistant", content: "nested" } as Event));
        withIds(new SeededIds("step"), () => emit({ type: "message", role: "assistant", content: "seeded" } as Event));
      },
      { tenant: "acme", ids: new SequentialIds() },
    );
    expect(trajectory.tenant).toBe("acme");
    expect(trajectory.events.map((e) => e.tenant)).toEqual(["acme", "globex", "acme", "acme", "acme", "acme"]);
    expect(trajectory.events.at(-1)?.id).toBe(new SeededIds("step").next("evt"));
  });
});

it("a trace for another tenant inside a tenant is refused", async () => {
  await expect(trace(() => trace(() => 1, { tenant: "globex" }), { tenant: "acme" })).rejects.toThrow(/tenant/);
  await expect(trace(() => trace(() => 1, { tenant: "acme" }), { tenant: "acme" })).resolves.toBeDefined();
});
