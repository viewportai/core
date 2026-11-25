/** Building trajectories: the recorder sink adapters use, and the `trace()` scope that most code uses. */

import type { ErrorInfo, Event, Trajectory } from "./generated/types.js";
import { _scope, type Sink } from "./sink.js";
import { type Clock, type IdGenerator, isoTimestamp, roundMs, systemClock, UlidIds } from "./time.js";
import { TRAJECTORY_SCHEMA_URL, toErrorInfo } from "./trajectory.js";

export interface RecorderOptions {
  /** What the run was invoked with. Any JSON value. */
  input?: unknown;
  attributes?: Record<string, unknown>;
  clock?: Clock;
  ids?: IdGenerator;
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
  private readonly list: Event[] = [];
  private readonly clock: Clock;
  private readonly ids: IdGenerator;
  private readonly input: unknown;
  private readonly attributes?: Record<string, unknown>;

  constructor(options: RecorderOptions = {}) {
    this.clock = options.clock ?? systemClock;
    this.ids = options.ids ?? new UlidIds({ clock: this.clock });
    this.id = this.ids.next("trj");
    this.startedAt = this.clock.now();
    this.input = options.input;
    if (options.attributes !== undefined) this.attributes = options.attributes;
    this.emit = this.emit.bind(this);
  }

  emit(event: Event): void {
    this.list.push(event.id === undefined ? { ...event, id: this.ids.next("evt") } : event);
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
    t.events = [...this.list];
    return t;
  }
}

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
  const recorder = new TrajectoryRecorder({ ...options, ...(clock ? { clock } : {}), ...(ids ? { ids } : {}) });
  // A new recording scope with the recorder innermost; an enclosing span is not a parent of what happens inside.
  const scope = { sinks: [recorder, ...(outer?.sinks ?? [])], ...(clock ? { clock } : {}), ...(ids ? { ids } : {}) };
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
