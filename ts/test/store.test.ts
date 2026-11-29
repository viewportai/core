import { spawnSync } from "node:child_process";
import { mkdirSync, mkdtempSync, readdirSync, readFileSync, rmSync, writeFileSync } from "node:fs";
import { tmpdir } from "node:os";
import { join } from "node:path";
import { pathToFileURL } from "node:url";
import { afterAll, describe, expect, it } from "vitest";
import { ViewportError } from "../src/errors.js";
import { emit, span } from "../src/sink.js";
import {
  durableStep,
  durableTrace,
  jsonl,
  memory,
  readTrajectory,
  SEGMENT_ATTRIBUTES,
  stitch,
  storeSink,
  type TrajectoryRecord,
  type TrajectoryStore,
} from "../src/store/index.js";
import { FakeClock } from "../src/testing/index.js";

const dirs: string[] = [];
const tmp = () => {
  const d = mkdtempSync(join(tmpdir(), "vp-store-"));
  dirs.push(d);
  return d;
};
afterAll(() => {
  for (const d of dirs) rmSync(d, { recursive: true, force: true });
});
const say = (content: string) => emit({ type: "message", role: "assistant", content } as never);
const contents = (events: readonly unknown[]) =>
  events.map((e) => (e as { content?: string; tool_name?: string }).content ?? (e as { tool_name?: string }).tool_name);

for (const [name, make] of [
  ["memory", () => memory()],
  ["jsonl", () => jsonl(tmp())],
] as Array<[string, () => TrajectoryStore]>) {
  describe(`store contract: ${name}`, () => {
    it("appends idempotently per (segment_id, seq), reads in log order, resumes from a cursor", async () => {
      const store = make();
      const key = { tenant: "acme", trajectory_id: "trj_1" };
      const seg = (segment_id: string, started_at: string): TrajectoryRecord => ({
        trajectory_id: "trj_1",
        segment_id,
        seq: 0,
        kind: "segment",
        started_at,
        tenant: "acme",
      });
      const ev = (segment_id: string, seq: number, id: string): TrajectoryRecord => ({
        trajectory_id: "trj_1",
        segment_id,
        seq,
        kind: "event",
        event: { type: "message", id } as never,
      });
      await store.append(key, [seg("seg_b", "2026-01-01T00:00:01.000Z"), ev("seg_b", 1, "evt_b")]);
      await store.append(key, [seg("seg_a", "2026-01-01T00:00:00.000Z"), ev("seg_a", 1, "evt_a"), ev("seg_a", 1, "evt_a")]);
      const first = await store.read(key);
      expect(first.records.map((r) => `${r.segment_id}:${r.seq}`)).toEqual(["seg_a:0", "seg_a:1", "seg_b:0", "seg_b:1"]);
      await store.append(key, [ev("seg_b", 2, "evt_c")]);
      const next = await store.read(key, { after: first.cursor });
      expect(next.records.map((r) => `${r.segment_id}:${r.seq}`)).toEqual(["seg_b:2"]);
      expect((await store.list({ tenant: "acme" })).map((s) => s.trajectory_id)).toEqual(["trj_1"]);
      expect(await store.list({ tenant: "globex" })).toEqual([]);
      await expect(async () =>
        store.append({ tenant: "globex", trajectory_id: "trj_1" }, [seg("seg_x", "2026-01-01T00:00:02.000Z")]),
      ).rejects.toThrow(ViewportError);
      await store.delete(key);
      expect((await store.read(key)).records).toEqual([]);
    });
  });
}

const hex = (x: string) => Buffer.from(x, "utf8").toString("hex");

describe("jsonl files", () => {
  it("skips a torn line, starts the next write on a new line, and keeps every later record", async () => {
    const dir = tmp();
    const store = jsonl(dir);
    const key = { trajectory_id: "trj_1" };
    const rec = (seq: number): TrajectoryRecord =>
      seq === 0
        ? { trajectory_id: "trj_1", segment_id: "seg_a", seq, kind: "segment", started_at: "2026-01-01T00:00:00.000Z" }
        : { trajectory_id: "trj_1", segment_id: "seg_a", seq, kind: "event", event: { type: "message", id: `e${seq}` } as never };
    await store.append(key, [rec(0)]);
    const file = join(dir, "_", hex("trj_1"), `${hex("seg_a")}.records.jsonl`);
    writeFileSync(file, `${readFileSync(file, "utf8")}{"trajectory_id":"trj_1","seg`); // a crash mid-write
    await jsonl(dir).append(key, [rec(1), rec(2)]);
    expect((await store.read(key)).records.map((r) => r.seq)).toEqual([0, 1, 2]);
    expect(() => jsonl(dir).append({ trajectory_id: "" }, [])).toThrow(ViewportError);
    expect(() => jsonl(dir).append({ tenant: "", trajectory_id: "x" }, [])).toThrow(ViewportError);
  });

  it("skips records nested deeper than 256 or holding an integer past the largest double, and still lists", async () => {
    const dir = tmp();
    const deep = (n: number) => "[".repeat(n) + "]".repeat(n);
    const line = (seq: number, payload: string) =>
      `{"trajectory_id":"trj_1","segment_id":"seg_a","seq":${seq},"kind":"event","event":{"type":"x","id":"e${seq}","n":${payload}}}`;
    const lines = [
      '{"trajectory_id":"trj_1","segment_id":"seg_a","seq":0,"kind":"segment","started_at":"2026-01-01T00:00:00.000Z"}',
      line(1, deep(254)),
      line(2, deep(255)),
      line(3, deep(600)),
      line(4, `1${"0".repeat(308)}`),
      line(5, `1${"0".repeat(309)}`),
    ];
    const folder = join(dir, "_", hex("trj_1"));
    mkdirSync(folder, { recursive: true });
    writeFileSync(join(folder, `${hex("seg_a")}.records.jsonl`), `${lines.join("\n")}\n`);
    expect((await jsonl(dir).read({ trajectory_id: "trj_1" })).records.map((r) => r.seq)).toEqual([0, 1, 4]);
    expect((await jsonl(dir).list()).map((s) => s.trajectory_id)).toEqual(["trj_1"]);
  });

  it("keeps tenants and ids apart on a case-insensitive filesystem, and '_' is just another tenant", async () => {
    const dir = tmp();
    const store = jsonl(dir);
    const seg = (tenant: string | undefined, segment_id: string): TrajectoryRecord => ({
      trajectory_id: "trj_1",
      segment_id,
      seq: 0,
      kind: "segment",
      started_at: "2026-01-01T00:00:00.000Z",
      ...(tenant !== undefined ? { tenant } : {}),
    });
    await store.append({ tenant: "acme", trajectory_id: "trj_1" }, [seg("acme", "seg_a")]);
    expect((await store.read({ tenant: "ACME", trajectory_id: "trj_1" })).records).toEqual([]);
    expect(() => store.append({ tenant: "ACME", trajectory_id: "trj_1" }, [seg("ACME", "seg_x")])).toThrow(/another tenant/);
    expect(() => store.append({ tenant: "_", trajectory_id: "trj_1" }, [seg("_", "seg_y")])).toThrow(/another tenant/);
    expect(() => store.append({ trajectory_id: "trj_1" }, [seg(undefined, "seg_z")])).toThrow(/another tenant/);
    expect(() => store.append({ tenant: "acme", trajectory_id: "trj_1" }, [seg("globex", "seg_w")])).toThrow(
      /another trajectory or tenant/,
    );
    writeFileSync(join(dir, ".DS_Store"), "");
    expect((await store.list()).map((x) => [x.tenant, x.trajectory_id])).toEqual([["acme", "trj_1"]]);
  });
});

describe("durableTrace, durableStep and readTrajectory", () => {
  it("stitches episodes, marks interrupted spans and keeps the last finish of a re-executed step", async () => {
    const store = memory();
    const clock = new FakeClock();
    const opts = { store, trajectoryId: "trj_1", tenant: "acme", clock } as const;
    await durableTrace(
      async () => {
        say("hi");
        clock.advance(1000);
        return "asked";
      },
      { ...opts, episodeId: "ep_1", input: "book a cut" },
    );
    // Episode 2 crashes mid-step: its tool span never finishes and its segment never ends.
    const crashed = storeSink(store, { trajectoryId: "trj_1", episodeId: "ep_2", tenant: "acme", clock });
    crashed.start?.({ type: "tool_call", id: "evt_x", tool_name: "charge", started_at: "2026-01-01T00:00:01.000Z" } as never);
    clock.advance(5000);
    await durableTrace(
      async () => {
        await durableStep("wf:charge", () => span({ type: "tool_call", tool_name: "charge" } as never, async () => "ok"));
        return "booked";
      },
      { ...opts, episodeId: "ep_2" },
    );
    const t = await readTrajectory(store, "trj_1", { tenant: "acme" });
    expect(t.input).toBe("book a cut");
    expect(t.output).toBe("booked");
    expect(t.tenant).toBe("acme");
    const attrs = t.attributes as {
      status: string;
      episodes: Array<{ id: string; status: string; segments: Array<{ status: string; recovery_of?: string }> }>;
    };
    expect(attrs.status).toBe("completed");
    expect(attrs.episodes.map((e) => [e.id, e.status, e.segments.map((s) => s.status)])).toEqual([
      ["ep_1", "completed", ["ended"]],
      ["ep_2", "completed", ["interrupted", "ended"]],
    ]);
    expect(attrs.episodes[1]?.segments[1]?.recovery_of).toBeDefined();
    expect(t.events.map((e) => [e.type, e.episode_id, (e as { error?: { type: string } }).error?.type])).toEqual([
      ["message", "ep_1", undefined],
      ["tool_call", "ep_2", "core.interrupted"],
      ["tool_call", "ep_2", undefined],
    ]);
  });

  it("exclusive refuses an existing trajectory", async () => {
    const store = memory();
    await durableTrace(() => 1, { store, trajectoryId: "trj_1", episodeId: "ep_1" });
    await expect(durableTrace(() => 1, { store, trajectoryId: "trj_1", episodeId: "ep_2", exclusive: true })).rejects.toThrow(
      /already has records/,
    );
    await expect(durableTrace(() => 1, { store, trajectoryId: "trj_1" } as never)).rejects.toThrow(/episodeId/);
  });

  it("a crash mid-step in one process and recovery in another give one trajectory with no duplicates", () => {
    const dir = tmp();
    const checkpoints = join(tmp(), "checkpoints.json");
    const run = (env: Record<string, string>) =>
      spawnSync(
        process.execPath,
        [
          // Newer Node strips types by default and may no longer accept the flag (exit code 9 is a bad option).
          ...(process.allowedNodeEnvironmentFlags.has("--experimental-transform-types") ? ["--experimental-transform-types"] : []),
          "--no-warnings",
          "--import",
          pathToFileURL(join(import.meta.dirname, "fixtures", "ts-resolve.mjs")).href,
          join(import.meta.dirname, "fixtures", "durable-workflow.ts"),
          dir,
          checkpoints,
        ],
        {
          // A clean environment: the test runner's own NODE_OPTIONS (loaders, coverage) must not reach the child.
          env: { PATH: process.env.PATH ?? "", HOME: process.env.HOME ?? "", ...env },
          encoding: "utf8",
        },
      );
    const crashed = run({ CRASH_AT: "step2" });
    expect(crashed.stderr).not.toMatch(/bad option/);
    expect(crashed.status, crashed.stderr).toBe(9);
    expect(run({}).status).toBe(0);
    expect(readdirSync(join(dir, `t${hex("acme")}`, hex("trj_booking_1")))).toHaveLength(2);
    return readTrajectory(jsonl(dir), "trj_booking_1", { tenant: "acme" }).then((t) => {
      const ids = t.events.map((e) => e.id);
      expect(new Set(ids).size).toBe(ids.length);
      expect(contents(t.events)).toEqual(["hello", "lookup", "step 2 working", "charge", "done"]);
      expect(t.output).toBe("booked");
      expect((t.attributes as { status: string }).status).toBe("completed");
    });
  });
});

describe("stitch rules", () => {
  it("an id finished twice with different content is a conflict, both kept", () => {
    const base = { trajectory_id: "t", segment_id: "s" };
    const t = stitch([
      { ...base, seq: 0, kind: "segment", started_at: "2026-01-01T00:00:00.000Z" },
      { ...base, seq: 1, kind: "event", event: { type: "tool_call", id: "evt_1", tool_name: "a" } as never },
      { ...base, seq: 2, kind: "event", event: { type: "message", id: "evt_1" } as never },
      { ...base, seq: 3, kind: "end", ended_at: "2026-01-01T00:00:01.000Z" },
    ]);
    expect(t.events).toHaveLength(2);
    expect((t.attributes as { diagnostics: unknown[] }).diagnostics).toEqual([{ code: "core.id_conflict", id: "evt_1" }]);
  });

  it("a suspend without its resume leaves the run suspended; a resume gets waited_ms", () => {
    const base = { trajectory_id: "t", segment_id: "s" };
    const seg = { ...base, seq: 0, kind: "segment" as const, started_at: "2026-01-01T00:00:00.000Z" };
    const suspend = {
      ...base,
      seq: 1,
      kind: "event" as const,
      event: { type: "suspend", id: "e1", wait_id: "apr_1", started_at: "2026-01-01T00:00:00.000Z" } as never,
    };
    expect((stitch([seg, suspend]).attributes as { status: string }).status).toBe("suspended");
    const t = stitch([
      seg,
      suspend,
      {
        ...base,
        seq: 2,
        kind: "event",
        event: { type: "resume", id: "e2", wait_id: "apr_1", started_at: "2026-01-02T00:00:00.000Z" } as never,
      },
    ]);
    expect((t.events[1] as { waited_ms?: number }).waited_ms).toBe(86_400_000);
  });
});

describe("segment attributes", () => {
  it("marks a recovery segment, and the attribute keys are pinned", async () => {
    expect(SEGMENT_ATTRIBUTES).toEqual({
      host_name: "host.name",
      process_pid: "process.pid",
      workflow_id: "viewport.durable.workflow_id",
      step_id: "viewport.durable.step_id",
      recovery: "viewport.durable.recovery",
    });
    const store = memory();
    for (const episodeId of ["ep_1", "ep_1", "ep_2"])
      await durableTrace(() => 1, { store, trajectoryId: "trj_r", episodeId, attributes: { "host.name": "h" } });
    const { records } = await store.read({ trajectory_id: "trj_r" });
    expect(records.filter((r) => r.kind === "segment").map((r) => (r as { attributes?: unknown }).attributes)).toEqual([
      { "host.name": "h" },
      { "host.name": "h", "viewport.durable.recovery": true },
      { "host.name": "h" },
    ]);
  });
});
