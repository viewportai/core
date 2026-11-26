/**
 * `@viewportai/core/testing`: deterministic fakes and builders for tests (FOUNDATIONS 9). Public API, semver
 * covered, used by core's own tests.
 */

import { ViewportError } from "../errors.js";
import type {
  ApprovalEvent,
  ErrorInfo,
  Event,
  ModelCallEvent,
  SkillLoadEvent,
  ToolCallEvent,
  Trajectory,
  Usage,
} from "../generated/types.js";
import { isPlainObject } from "../json.js";
import type { Sink } from "../sink.js";
import type { Clock, IdGenerator } from "../time.js";
import { checkSleepMs, isoTimestamp } from "../time.js";
import { defineTool, type Tool, type ToolContext } from "../tool.js";
import { TRAJECTORY_SCHEMA_URL } from "../trajectory.js";

/** The instant fakes start at: 2026-01-01T00:00:00.000Z. */
export const FAKE_EPOCH = Date.UTC(2026, 0, 1);

interface Sleeper {
  due: number;
  seq: number;
  resolve: () => void;
}

/**
 * A clock that only moves when told to. `sleep` waits for `advance()` or `set()` to reach its due time; due
 * sleepers resolve in due-time order (ties in the order they started). `sleep(0)` resolves at once.
 */
export class FakeClock implements Clock {
  private ms: number;
  private seq = 0;
  private sleepers: Sleeper[] = [];
  constructor(start: number | string | Date = FAKE_EPOCH) {
    this.ms = toMs(start);
  }
  now(): number {
    return this.ms;
  }
  /** Sleepers still waiting, so a test can check a timer is armed before it advances. */
  get pending(): number {
    return this.sleepers.length;
  }
  sleep(ms: number, signal?: AbortSignal): Promise<void> {
    checkSleepMs(ms);
    return new Promise<void>((resolve, reject) => {
      if (signal?.aborted) return reject(signal.reason);
      if (ms === 0) return resolve();
      const sleeper: Sleeper = {
        due: this.ms + ms,
        seq: this.seq++,
        resolve: () => {
          signal?.removeEventListener("abort", onAbort);
          resolve();
        },
      };
      const onAbort = () => {
        this.sleepers = this.sleepers.filter((s) => s !== sleeper);
        reject(signal?.reason);
      };
      signal?.addEventListener("abort", onAbort, { once: true });
      this.sleepers.push(sleeper);
    });
  }
  /** Move forward by `ms` milliseconds, waking every sleeper now due. */
  advance(ms: number): this {
    if (!(ms >= 0)) throw new RangeError("FakeClock.advance needs a non-negative number");
    this.ms += ms;
    return this.wake();
  }
  /** Jump to an instant, waking every sleeper now due (a jump back wakes nothing). */
  set(to: number | string | Date): this {
    this.ms = toMs(to);
    return this.wake();
  }
  private wake(): this {
    const due = this.sleepers.filter((s) => s.due <= this.ms).sort((a, b) => a.due - b.due || a.seq - b.seq);
    if (due.length === 0) return this;
    this.sleepers = this.sleepers.filter((s) => s.due > this.ms);
    for (const s of due) s.resolve();
    return this;
  }
}

const toMs = (t: number | string | Date) => (typeof t === "number" ? t : typeof t === "string" ? Date.parse(t) : t.getTime());

/** Readable ids with a counter per prefix: `evt_1`, `evt_2`, `trj_1`. */
export class SequentialIds implements IdGenerator {
  private readonly counters = new Map<string, number>();
  next(prefix: string): string {
    const n = (this.counters.get(prefix) ?? 0) + 1;
    this.counters.set(prefix, n);
    return `${prefix}_${n}`;
  }
}

/** A sink that keeps every event; also usable as a bare function. */
export interface CollectingSink extends Sink {
  readonly events: Event[];
  /** Events opened by spans (`start`), in order. */
  readonly started: Event[];
  clear(): void;
}

export function collect(): CollectingSink {
  const events: Event[] = [];
  const started: Event[] = [];
  return {
    events,
    started,
    emit: (e) => void events.push(e),
    start: (e) => void started.push(e),
    clear() {
      events.length = 0;
      started.length = 0;
    },
  };
}

// ---------------------------------------------------------------- trajectory builder

type Fields<E> = Partial<Omit<E, "type">>;

/** Fluent, deterministic trajectories for tests: ids `evt_1...`, a fixed `started_at`, no latency unless set. */
export class TrajectoryBuilder {
  private readonly t: Trajectory = { $schema: TRAJECTORY_SCHEMA_URL, id: "trj_1", started_at: isoTimestamp(FAKE_EPOCH), events: [] };
  private n = 0;
  private lastAgent: string | undefined;

  input(value: unknown): this {
    this.t.input = value;
    return this;
  }
  output(value: unknown): this {
    this.t.output = value;
    return this;
  }
  error(error: string | ErrorInfo): this {
    this.t.error = typeof error === "string" ? { type: "Error", message: error } : error;
    return this;
  }
  latency(ms: number): this {
    this.t.latency_ms = ms;
    return this;
  }
  attributes(attributes: Record<string, unknown>): this {
    this.t.attributes = attributes;
    return this;
  }
  /** Add any event. Gets the next `evt_` id unless it has one. */
  event(event: Event): this {
    this.t.events.push({ ...event, id: event.id ?? `evt_${++this.n}` } as Event);
    return this;
  }
  /** An agent span. Later events get it as `parent_id` until the next `agent()`. */
  agent(name: string, fields: Record<string, unknown> = {}): this {
    this.event({ type: "agent", name, ...fields } as Event);
    this.lastAgent = this.t.events[this.t.events.length - 1]?.id;
    return this;
  }
  /** A model call. `usage` may be given inline. */
  model(model: string, fields: Fields<ModelCallEvent> & { usage?: Usage } = {}): this {
    return this.child({ type: "model_call", model, ...fields });
  }
  /** A tool call. `error` may be a message string. */
  tool(name: string, fields: Omit<Fields<ToolCallEvent>, "error"> & { error?: string | ErrorInfo | null } = {}): this {
    const { error, ...rest } = fields;
    const e: ToolCallEvent = { type: "tool_call", tool_name: name, ...rest };
    if (error !== undefined) e.error = typeof error === "string" ? { type: "Error", message: error } : error;
    return this.child(e);
  }
  message(role: "system" | "user" | "assistant" | "tool", content: unknown, fields: Record<string, unknown> = {}): this {
    return this.child({ type: "message", role, content, ...fields } as Event);
  }
  approval(decision: ApprovalEvent["decision"], fields: Fields<ApprovalEvent> = {}): this {
    return this.child({ type: "approval", decision, ...fields });
  }
  skillLoad(skill: string, fields: Fields<SkillLoadEvent> = {}): this {
    return this.child({ type: "skill_load", skill, ...fields });
  }
  handoff(toAgent: string, fields: { from_agent?: string } & Record<string, unknown> = {}): this {
    return this.child({ type: "handoff", to_agent: toAgent, ...fields } as Event);
  }
  build(): Trajectory {
    return structuredClone(this.t);
  }
  private child(e: Event): this {
    return this.event(this.lastAgent !== undefined && e.parent_id === undefined ? ({ ...e, parent_id: this.lastAgent } as Event) : e);
  }
}

/** Start a trajectory builder: `trajectory().tool("issue_refund", { args, result }).build()`. */
export const trajectory = (): TrajectoryBuilder => new TrajectoryBuilder();

/**
 * Strip what varies between runs so trajectories can be snapshotted: drops `started_at` and `latency_ms`,
 * renumbers ids in order (`trj_1`, `evt_1`...) and remaps `parent_id` and `tool_call_id` to match.
 */
export function normalize(t: Trajectory): Trajectory {
  const ids = new Map<string, string>();
  for (const [i, e] of t.events.entries()) if (e.id !== undefined) ids.set(e.id, `evt_${i + 1}`);
  const remap = (v: unknown) => (typeof v === "string" ? (ids.get(v) ?? v) : v);
  const out = structuredClone(t) as Trajectory & Record<string, unknown>;
  delete out.started_at;
  delete out.latency_ms;
  if (out.id !== undefined) out.id = "trj_1";
  out.events = out.events.map((e) => {
    const c = { ...e } as Record<string, unknown>;
    delete c.started_at;
    delete c.latency_ms;
    if (c.id !== undefined) c.id = remap(c.id);
    if (c.parent_id !== undefined) c.parent_id = remap(c.parent_id);
    if (c.tool_call_id !== undefined) c.tool_call_id = remap(c.tool_call_id);
    return c as unknown as Event;
  });
  return out;
}

// ---------------------------------------------------------------- fake tools

export interface FakeToolCall {
  args: unknown;
  context: ToolContext;
}

/** A recorded tool whose behavior is scripted. Inspect `.calls` afterwards. */
export interface FakeTool<R = unknown> extends Tool<Record<string, unknown>, R> {
  readonly calls: readonly FakeToolCall[];
}

export interface FakeToolOptions {
  description?: string;
  input_schema?: Record<string, unknown>;
}

/**
 * A fake tool. `behavior` is a function of the args, or a list of responses returned in order (an `Error` in the
 * list is thrown). Running past the list throws `core.fake_exhausted`.
 */
export function fakeTool<R = unknown>(
  name: string,
  behavior: ((args: Record<string, unknown>, context: ToolContext) => R | Promise<R>) | ReadonlyArray<R | Error> = [],
  options: FakeToolOptions = {},
): FakeTool<R> {
  const calls: FakeToolCall[] = [];
  let i = 0;
  const tool = defineTool({
    name,
    ...(options.description !== undefined ? { description: options.description } : {}),
    input_schema: (options.input_schema ?? { type: "object" }) as { type: "object" },
    execute: async (args: Record<string, unknown>, context: ToolContext): Promise<R> => {
      calls.push({ args, context });
      if (typeof behavior === "function") return behavior(args, context);
      if (i >= behavior.length) throw new ViewportError("core.fake_exhausted", `fake tool "${name}" has no response for call ${i + 1}`);
      const r = behavior[i++] as R | Error;
      if (r instanceof Error) throw r;
      return isPlainObject(r) || Array.isArray(r) ? structuredClone(r) : r;
    },
  });
  return Object.defineProperty(tool, "calls", { value: calls, enumerable: false }) as unknown as FakeTool<R>;
}
export { type CrashAdapter, type CrashCase, type CrashResult, type CrashScenarios, type CrashStep, runCrashScenarios } from "./crash.js";
