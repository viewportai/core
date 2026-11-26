/** Building trajectories: the recorder sink adapters use, and the `trace()` scope that most code uses. */

import { ViewportError } from "./errors.js";
import type { ErrorInfo, Event, Trajectory } from "./generated/types.js";
import { stableJson } from "./json.js";
import { _scope, type Sink } from "./sink.js";
import { type Clock, type IdGenerator, isoTimestamp, roundMs, systemClock, UlidIds } from "./time.js";
import { TRAJECTORY_SCHEMA_URL, toErrorInfo } from "./trajectory.js";

export interface RecorderOptions {
  /** The trajectory id. Default: a new `trj_` id. A durable run passes its own, stable across executions. */
  id?: string;
  /** What the run was invoked with. Any JSON value. */
  input?: unknown;
  attributes?: Record<string, unknown>;
  clock?: Clock;
  ids?: IdGenerator;
  /** The tenant this run belongs to: on the trajectory, and on every event emitted in a `trace` (FOUNDATIONS 12.2). */
  tenant?: string;
}

export interface FinishOptions {
  output?: unknown;
  /** Anything thrown, or an ErrorInfo. */
  error?: unknown;
}

/**
 * A Sink that collects events into a Trajectory. Assigns `evt_` ids to events without one. Use it directly when
 * translating a framework's callbacks or stream; otherwise prefer `trace()`.
 */
export class TrajectoryRecorder implements Sink {
  readonly id: string;
  readonly startedAt: number;
  private list: Event[] = [];
  private readonly seen = new Set<string>();
  private readonly clock: Clock;
  private readonly ids: IdGenerator;
  private readonly input: unknown;
  private readonly attributes?: Record<string, unknown>;
  private readonly tenant?: string;

  constructor(options: RecorderOptions = {}) {
    this.clock = options.clock ?? systemClock;
    this.ids = options.ids ?? new UlidIds({ clock: this.clock });
    this.id = options.id ?? this.ids.next("trj");
    this.startedAt = this.clock.now();
    this.input = options.input;
    if (options.attributes !== undefined) this.attributes = options.attributes;
    if (options.tenant !== undefined) this.tenant = options.tenant;
    this.emit = this.emit.bind(this);
  }

  /**
   * Record a finished event, giving it an `evt_` id (from the ids in scope) when it has none. A repeated id (a step
   * that re-executed with seeded ids) is recorded once: an identical re-run (only timing differs) keeps its first
   * place, a different outcome of the same operation (a retry) replaces it at the new place, and a different event
   * reusing the id is kept alongside. `readTrajectory` uses the same rule.
   */
  emit(event: Event): void {
    const e = event.id === undefined ? { ...event, id: (_scope.get()?.ids ?? this.ids).next("evt") } : event;
    const id = e.id as string;
    if (this.seen.has(id)) {
      const same = this.list.filter((x) => x.id === id);
      if (same.some((x) => replay(x, e))) return; // identical re-run keeps its place
      // A retry of the same operation replaces it at the new place; a different event reusing the id is kept too.
      this.list = this.list.filter((x) => !same.includes(x) || !sameOperation(x, e));
    }
    this.seen.add(id);
    this.list.push(e);
  }

  /** Events so far, in completion order. */
  get events(): readonly Event[] {
    return this.list;
  }

  /** The trajectory so far. Can be called more than once. */
  finish(options: FinishOptions = {}): Trajectory {
    const t: Trajectory = {
      $schema: TRAJECTORY_SCHEMA_URL,
      id: this.id,
      started_at: isoTimestamp(this.startedAt),
      latency_ms: roundMs(this.clock.now() - this.startedAt),
    } as Trajectory;
    if (this.input !== undefined) t.input = this.input;
    if (options.output !== undefined) t.output = options.output;
    if (options.error !== undefined) t.error = isErrorInfo(options.error) ? options.error : toErrorInfo(options.error);
    if (this.attributes !== undefined) t.attributes = this.attributes;
    if (this.tenant !== undefined) t.tenant = this.tenant;
    t.events = [...this.list];
    return t;
  }
}

/** The same event emitted again by a re-run (only timing differs). */
const replay = (a: Event, b: Event) => {
  const strip = ({ started_at: _s, latency_ms: _l, ...rest }: Event) => rest;
  return stableJson(strip(a)) === stableJson(strip(b));
};

/** The same operation (type, tool, call) finishing again, as opposed to a different event reusing an id. */
const sameOperation = (a: Event, b: Event) => {
  const f = (e: Event) => e as { tool_name?: string; call_id?: string };
  return a.type === b.type && f(a).tool_name === f(b).tool_name && f(a).call_id === f(b).call_id;
};

const isErrorInfo = (e: unknown): e is ErrorInfo =>
  typeof e === "object" &&
  e !== null &&
  !(e instanceof Error) &&
  typeof (e as ErrorInfo).type === "string" &&
  typeof (e as ErrorInfo).message === "string";

export interface TraceOptions<T> extends RecorderOptions {
  /** Maps the result to `trajectory.output`. Default: the result itself. */
  output?: (result: T) => unknown;
}

export interface Traced<T> {
  result: T;
  /** Every event recorded in the scope, in completion order (the same list as `trajectory.events`). */
  events: Event[];
  trajectory: Trajectory;
}

/**
 * How a traced run ended, as a value. `trajectory` is always there; on failure it carries `error` (an `ErrorInfo`)
 * and every event recorded before the throw, and `error` here is the thrown value itself, unchanged.
 */
export type TraceOutcome<T> =
  | { ok: true; result: T; events: Event[]; trajectory: Trajectory }
  | { ok: false; error: unknown; events: Event[]; trajectory: Trajectory };

/**
 * Run `fn` and record every event emitted inside it into a trajectory. Events also reach enclosing sinks. The
 * scope carries `clock` and `ids`, so spans and tools inside use them (pass `FakeClock` / `SequentialIds` for
 * deterministic snapshots). Errors are rethrown unchanged; use `traceSettled` to keep the trajectory of a failed
 * run.
 */
export async function trace<T>(fn: () => T | Promise<T>, options: TraceOptions<T> = {}): Promise<Traced<T>> {
  const outcome = await traceSettled(fn, options);
  if (!outcome.ok) throw outcome.error;
  return { result: outcome.result, events: outcome.events, trajectory: outcome.trajectory };
}

/**
 * `trace()` that settles instead of rejecting: a throw inside `fn` becomes `{ ok: false, error, trajectory }`,
 * with the error recorded on `trajectory.error`. The TypeScript form of Python's `t.trajectory` after a raise:
 *
 *   const run = await traceSettled(() => agent.run("refund A-1001"));
 *   if (!run.ok) console.log(run.trajectory.error, toolCalls(run.trajectory));
 *
 * Only errors from `fn` are captured; a throwing `output` mapper still rejects.
 */
export async function traceSettled<T>(fn: () => T | Promise<T>, options: TraceOptions<T> = {}): Promise<TraceOutcome<T>> {
  const outer = _scope.get();
  // The recorder uses the effective clock and ids, so a trace nested in a deterministic one stays deterministic.
  const clock = options.clock ?? outer?.clock;
  const ids = options.ids ?? outer?.ids;
  if (options.tenant !== undefined && outer?.tenant !== undefined && options.tenant !== outer.tenant)
    throw new ViewportError("core.tenant_mismatch", `a trace for tenant "${options.tenant}" inside tenant "${outer.tenant}"`);
  const tenant = options.tenant ?? outer?.tenant;
  const inherited = { ...(clock ? { clock } : {}), ...(ids ? { ids } : {}), ...(tenant !== undefined ? { tenant } : {}) };
  const recorder = new TrajectoryRecorder({ ...options, ...inherited });
  // A new recording scope with the recorder innermost; an enclosing span is not a parent of what happens inside.
  const scope = { sinks: [recorder, ...(outer?.sinks ?? [])], ...inherited };
  let result: T;
  try {
    result = await _scope.run(scope, fn);
  } catch (error) {
    const trajectory = recorder.finish({ error });
    return { ok: false, error, events: trajectory.events, trajectory };
  }
  const trajectory = recorder.finish({ output: options.output ? options.output(result) : result });
  return { ok: true, result, events: trajectory.events, trajectory };
}
