import { readFileSync } from "node:fs";
import { join } from "node:path";
import { describe, expect, it } from "vitest";
import { memory, readTrajectory, type StoreSink, storeSink, type TrajectoryStore } from "../src/store/index.js";
import { type CrashAdapter, type CrashScenarios, FakeClock, runCrashScenarios } from "../src/testing/index.js";
import { loadYaml } from "../src/yaml/index.js";

/** Core's adapter for its own scenarios: the store is the durable state; sinks live and die with their process. */
function storeAdapter(): CrashAdapter<{ sink?: StoreSink }> {
  let store: TrajectoryStore = memory();
  let clock = new FakeClock();
  const tool = (s: Record<string, unknown>) => ({
    type: "tool_call" as const,
    id: s.id as string,
    tool_name: s.tool as string,
    ...(s.error !== undefined ? { error: { type: s.error as string, message: "failed" } } : {}),
  });
  return {
    reset() {
      store = memory();
      clock = new FakeClock();
    },
    process: () => ({}),
    ops: {
      open: async (p, s) => {
        const { records } = await store.read({ trajectory_id: "trj_1" });
        p.sink = storeSink(store, {
          trajectoryId: "trj_1",
          episodeId: s.episode as string,
          clock,
          ordinal: records.filter((r) => r.kind === "segment").length,
        });
        clock.advance(1);
        return { segment_id: p.sink.segmentId };
      },
      start: (p, s) => p.sink?.start?.(tool(s)),
      event: (p, s) => {
        p.sink?.emit(tool(s));
        clock.advance(1);
      },
      suspend: (p, s) => p.sink?.emit({ type: "suspend", id: s.id as string, wait_id: s.wait as string }),
      resume: (p, s) => p.sink?.emit({ type: "resume", id: s.id as string, wait_id: s.wait as string }),
      end: (p, s) => p.sink?.close(s.output !== undefined ? { output: s.output } : {}),
      advance: (_p, s) => void clock.advance(s.ms as number),
    },
    final: async () => JSON.parse(JSON.stringify(await readTrajectory(store, "trj_1"))),
  };
}

describe("crash conformance: spec/conformance/crash/store.yaml", async () => {
  const doc = loadYaml(readFileSync(join(import.meta.dirname, "..", "..", "spec", "conformance", "crash", "store.yaml"), "utf8"))
    .value as CrashScenarios;
  const results = await runCrashScenarios(doc, storeAdapter());
  for (const r of results) it(r.name, () => expect(r.failures).toEqual([]));
});

describe("runCrashScenarios", () => {
  it("reports unknown operations, thrown errors and expectation failures without throwing", async () => {
    const results = await runCrashScenarios(
      {
        cases: [
          { name: "unknown", steps: [{ do: "nope" }] },
          { name: "throws", steps: [{ do: "boom", expect: { error: "x.code" } }] },
          { name: "mismatch", steps: [{ do: "one", expect: 2 }], expect: { n: 1 } },
        ],
      },
      {
        reset: () => {},
        process: () => ({}),
        ops: {
          boom: () => {
            throw Object.assign(new Error("b"), { code: "x.code" });
          },
          one: () => 1,
        },
        final: () => ({ n: 2 }),
      },
    );
    expect(results.map((r) => [r.name, r.passed, r.failures.length])).toEqual([
      ["unknown", false, 1],
      ["throws", true, 0],
      ["mismatch", false, 2],
    ]);
  });
});
