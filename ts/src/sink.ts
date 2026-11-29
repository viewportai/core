/**
 * The ambient sink. Events emitted anywhere inside a `trace()` or `withSink()` scope reach every
 * enclosing sink, so HITL `approval` and Context `skill_load` events show up in an Evals trajectory with zero
 * config. Every API that reads the ambient scope also accepts an explicit sink.
 *
 * The scope lives in an `AsyncLocalStorage` kept on `globalThis[Symbol.for("viewportai.sink")]`, so two copies of
 * core in one process share it. It is found through `process.getBuiltinModule("node:async_hooks")` (Node, Bun,
 * Deno) or a global `AsyncLocalStorage` (Cloudflare Workers with `nodejs_als`, Vercel Edge). Without either, a
 * synchronous fallback keeps scopes correct for synchronous code only.
 */

import type { Event } from "./generated/types.js";
import { type Clock, type IdGenerator, isoTimestamp, roundMs, systemClock, UlidIds } from "./time.js";
import { toErrorInfo } from "./trajectory.js";

/** Receives events. `emit` is synchronous and never awaited: sinks that do IO buffer and expose `flush`. */
export interface Sink {
  emit(event: Event): void;
  /** Called when a span opens (the event has `id` and `started_at`, no outcome yet). For live views. */
  start?(event: Event): void;
  flush?(): void | Promise<void>;
}

/** A Sink, or a bare function that receives each event. */
export type SinkLike = Sink | ((event: Event) => void);

const toSink = (s: SinkLike): Sink => (typeof s === "function" ? { emit: s } : s);

/** One recorded call's mutable state, shared by its middlewares and its body (see tool.ts). */
export interface CallState {
  readonly parse: object;
  args: unknown;
  by?: string;
  ran?: { view: unknown; by?: string };
  body?: { result: unknown };
  /** JSONPath selectors over the arguments a middleware marked secret for this call (`call.mask`). */
  masks?: unknown[][];
  start?: () => void;
  /** Set once the start event was delivered: `call.mask` after that is too late. */
  started?: boolean;
}

interface Scope {
  readonly sinks: readonly Sink[];
  readonly parentId?: string;
  readonly clock?: Clock;
  readonly ids?: IdGenerator;
  /** Filled into events that have no `tenant`. */
  readonly tenant?: string;
  /** Identity of the tool whose call is being recorded, so stacked layers of one tool record a call once. */
  readonly recording?: object;
  /**
   * This call's approved view (the frozen, validated arguments gates approve and the trajectory records), the
   * validator that produced it, and the view a middleware substituted through `next(args)`, with its name.
   */
  readonly validated?: CallState;
  /** The innermost tool server (`withToolServer`), consulted where a tool body would run. */
  readonly toolServer?: unknown;
  /** Set by the tool body when a server answered, so the recorded `tool_call` says the call never ran for real. */
  readonly served?: { served: boolean };
}

interface Storage {
  run<T>(store: Scope, fn: () => T): T;
  getStore(): Scope | undefined;
}

interface Shared {
  readonly version: 1;
  readonly storage: Storage;
  readonly ids: IdGenerator;
}

const KEY = Symbol.for("viewportai.sink");

function createStorage(): Storage {
  type AlsCtor = new () => Storage;
  const g = globalThis as {
    AsyncLocalStorage?: AlsCtor;
    process?: { getBuiltinModule?: (id: string) => { AsyncLocalStorage?: AlsCtor } | undefined };
  };
  const Als = g.process?.getBuiltinModule?.("node:async_hooks")?.AsyncLocalStorage ?? g.AsyncLocalStorage;
  if (Als) return new Als();
  let current: Scope | undefined;
  return {
    run(store, fn) {
      const prev = current;
      current = store;
      try {
        return fn();
      } finally {
        current = prev;
      }
    },
    getStore: () => current,
  };
}

function shared(): Shared {
  const g = globalThis as { [KEY]?: Shared };
  let s = g[KEY];
  if (s?.version !== 1) {
    s = Object.freeze({ version: 1 as const, storage: createStorage(), ids: new UlidIds() });
    Object.defineProperty(globalThis, KEY, { value: s, configurable: true, enumerable: false, writable: false });
  }
  return s;
}

const scope = (): Scope | undefined => shared().storage.getStore();
const runIn = <T>(s: Scope, fn: () => T): T => shared().storage.run(s, fn);

/** The clock of the innermost `trace()` that set one, else the system clock. */
export const currentClock = (): Clock => scope()?.clock ?? systemClock;

/** The id generator of the innermost `trace()` that set one, else ULIDs. */
export const currentIds = (): IdGenerator => scope()?.ids ?? shared().ids;

/** True when an emitted event would reach at least one sink. Cheap; lets emitters skip building events. */
/**
 * The id of the innermost open span (a `span()` or a recorded tool call), else `undefined`. Events emitted now get
 * it as `parent_id`; HITL uses it to name the `tool_call` an approval is about.
 */
export const currentSpanId = (): string | undefined => scope()?.parentId;

export const hasSink = (): boolean => (scope()?.sinks.length ?? 0) > 0;

export interface EmitOptions {
  /** Deliver only here instead of to the ambient scope. */
  sink?: SinkLike;
}

function deliver(sinks: readonly Sink[], event: Event, hook: "emit" | "start"): void {
  let failure: unknown;
  let failed = false;
  for (const s of sinks) {
    try {
      if (hook === "emit") s.emit(event);
      else s.start?.(event);
    } catch (err) {
      if (!failed) failure = err;
      failed = true;
    }
  }
  // Every sink sees the event; then the first sink error surfaces to the emitter. Never swallowed.
  if (failed) throw failure;
}

/** Report an error that must not change the caller's outcome: the host's `reportError` (browsers, Deno, Workers), else the console. */
function report(err: unknown): void {
  const g = globalThis as { reportError?: (err: unknown) => void };
  if (typeof g.reportError === "function") g.reportError(err);
  else console.error(err);
}

/**
 * Final delivery of a span whose body already settled: every sink sees the event, and a sink error is reported
 * instead of thrown, so a broken sink never turns a finished run into a failure or replaces the run's own error.
 */
function deliverFinal(sinks: readonly Sink[], event: Event): void {
  try {
    deliver(sinks, event, "emit");
  } catch (err) {
    report(err);
  }
}

/**
 * Emit an event to the explicit sink, or to every sink in the ambient scope (innermost first). Gives the event an
 * `evt_` id when it has none (one id, so every sink and every nested trace agrees on it), and fills `parent_id`
 * from the innermost open span when the event has none.
 */
/** The scope's tenant on an event that has none. */
const inScope = <E extends { tenant?: string }>(event: E, s: Scope | undefined): E =>
  s?.tenant !== undefined && event.tenant === undefined ? { ...event, tenant: s.tenant } : event;

export function emit(event: Event, options: EmitOptions = {}): void {
  const s = scope();
  const sinks = options.sink ? [toSink(options.sink)] : s?.sinks;
  if (!sinks || sinks.length === 0) return;
  const id = event.id ?? (s?.ids ?? shared().ids).next("evt");
  // An explicit `parent_id: null` is kept (null is not missing).
  const parent = event.parent_id !== undefined ? event.parent_id : s?.parentId;
  deliver(sinks, { ...inScope(event, s), id, ...(parent !== undefined ? { parent_id: parent } : {}) }, "emit");
}

/** Run `fn` with `sink` added to the ambient scope. Events still reach enclosing sinks too. */
export function withSink<T>(sink: SinkLike, fn: () => T): T {
  const s = scope();
  return runIn({ ...s, sinks: [toSink(sink), ...(s?.sinks ?? [])] }, fn);
}

/** Handle passed to a span body: the span's id and a way to add fields to the final event (e.g. `output`). */
export interface SpanHandle {
  readonly id: string;
  set(fields: Record<string, unknown>): void;
}

export interface SpanOptions extends EmitOptions {}

type EventInput = Event extends infer E ? (E extends Event ? Omit<E, "id"> & { id?: string } : never) : never;

/**
 * Run `fn` as a span: the event gets `id` and `started_at` now, events emitted inside get it as `parent_id`, and it
 * is emitted when `fn` settles with `latency_ms` and, on a throw, `error`. Errors are rethrown unchanged. With no
 * sink in scope, `fn` just runs.
 */
export async function span<T>(event: EventInput, fn: (span: SpanHandle) => T | Promise<T>, options: SpanOptions = {}): Promise<T> {
  const s = scope();
  const sinks = options.sink ? [toSink(options.sink)] : (s?.sinks ?? []);
  if (sinks.length === 0) return fn({ id: event.id ?? "", set: () => {} });
  const clock = s?.clock ?? systemClock;
  const id = event.id ?? (s?.ids ?? shared().ids).next("evt");
  const t0 = clock.now();
  const extra: Record<string, unknown> = {};
  const parent = event.parent_id !== undefined ? event.parent_id : s?.parentId;
  const opened = {
    ...inScope(event, s),
    id,
    started_at: isoTimestamp(t0),
    ...(parent !== undefined ? { parent_id: parent } : {}),
  } as Event;
  deliver(sinks, opened, "start");
  const finish = (error?: unknown) => {
    const done = { ...opened, ...extra, latency_ms: roundMs(clock.now() - t0) } as Event & { error?: unknown };
    if (error !== undefined && done.error === undefined) done.error = toErrorInfo(error);
    deliverFinal(sinks, done);
  };
  const handle: SpanHandle = { id, set: (fields) => Object.assign(extra, fields) };
  const inner: Scope = { ...s, sinks, parentId: id };
  let result: T;
  try {
    result = await runIn(inner, () => fn(handle));
  } catch (err) {
    finish(err);
    throw err;
  }
  finish();
  return result;
}

/** @internal Used by tool recording. */
export const _scope = { get: scope, run: runIn, toSink, deliver, deliverFinal, shared };
