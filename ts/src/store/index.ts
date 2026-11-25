/**
 * `@viewportai/core/store`: durable trajectories (FOUNDATIONS 12.1). One logical run, executed many times across
 * threads, processes and episodes, recorded as an append-only log of records and stitched into one trajectory with
 * no duplicates. Identical to Python's `viewportai.core.store`; the stitching rules are pinned by
 * spec/conformance/stitch/ and documented in core DESIGN.md, "Durable trajectories and tenants".
 */

import { ViewportError } from "../errors.js";
import type { ErrorInfo, Event, Trajectory } from "../generated/types.js";
import { stableJson } from "../json.js";
import { type Traced, traceSettled } from "../recorder.js";
import { sha256Hex } from "../sha256.js";
import { _scope, type Sink, withIds, withSink } from "../sink.js";
import { type Clock, type IdGenerator, isoTimestamp, roundMs, systemClock, UlidIds } from "../time.js";
import { TRAJECTORY_SCHEMA_URL, toErrorInfo } from "../trajectory.js";

/** Where a trajectory lives: its id, qualified by tenant so two tenants never stitch together. */
export interface TrajectoryKey {
  tenant?: string;
  trajectory_id: string;
}

interface RecordBase {
  trajectory_id: string;
  segment_id: string;
  /** Per segment, from 0. `(segment_id, seq)` makes `append` idempotent. */
  seq: number;
}
/** One line of the log (`trajectory-record/v1`). */
export type TrajectoryRecord =
  | (RecordBase & {
      kind: "segment";
      started_at: string;
      episode_id?: string;
      tenant?: string;
      input?: unknown;
      attributes?: Record<string, unknown>;
    })
  | (RecordBase & { kind: "start" | "event"; event: Event })
  | (RecordBase & { kind: "end"; ended_at: string; output?: unknown; error?: ErrorInfo });

/** What `list` returns per trajectory. */
export interface StoredTrajectory {
  trajectory_id: string;
  tenant?: string;
  started_at: string;
  last_at: string;
  status: RunStatus;
  episode_count: number;
}

export type RunStatus = "running" | "suspended" | "completed" | "failed" | "interrupted";
type MaybePromise<T> = T | Promise<T>;

/** A place to keep trajectory records. Methods may be sync (memory, files) or async (databases). */
export interface TrajectoryStore {
  append(key: TrajectoryKey, records: readonly TrajectoryRecord[]): MaybePromise<void>;
  /** Records in log order (segment `started_at`, then `seq`); `after` is a cursor from an earlier read. */
  read(key: TrajectoryKey, options?: { after?: string }): MaybePromise<{ records: TrajectoryRecord[]; cursor: string }>;
  list(filter?: { tenant?: string; before?: string; limit?: number }): MaybePromise<StoredTrajectory[]>;
  delete(key: TrajectoryKey): MaybePromise<void>;
}

// ---------------------------------------------------------------- ids

const CROCKFORD = "0123456789ABCDEFGHJKMNPQRSTVWXYZ";

/**
 * Deterministic ids for durable runs (FOUNDATIONS 12.1): `<prefix>_` plus 26 Crockford characters of
 * `sha256(jcs([seed, prefix, n]))`, with a counter per prefix. Seed it with the host's execution identity
 * (`${tenant}:${workflowId}:${stepId}`) through `withIds` or `durableStep`, and a step that re-executes emits the
 * same ids, which recorders and `readTrajectory` dedupe. They look like ULIDs but do not sort by time. Identical in
 * Python (`SeededIds`); pinned by spec/conformance/semantics/seeded_ids.json.
 */
export class SeededIds implements IdGenerator {
  private readonly counters = new Map<string, number>();
  constructor(private readonly seed: string) {}
  next(prefix: string): string {
    const n = this.counters.get(prefix) ?? 0;
    this.counters.set(prefix, n + 1);
    let bits = BigInt(`0x${sha256Hex(JSON.stringify([this.seed, prefix, n])).slice(0, 33)}`) >> 2n; // 130 bits
    let out = "";
    for (let i = 0; i < 26; i++, bits >>= 5n) out = CROCKFORD[Number(bits & 31n)] + out;
    return `${prefix}_${out}`;
  }
}

// ---------------------------------------------------------------- ordering, shared by every store

/** Log order: segments by `started_at` (then id), records by `seq`. Every store returns records in this order. */
export function logOrder(records: readonly TrajectoryRecord[]): TrajectoryRecord[] {
  const opened = new Map<string, string>();
  for (const r of records) if (r.kind === "segment") opened.set(r.segment_id, r.started_at);
  const key = (r: TrajectoryRecord) => opened.get(r.segment_id) ?? "￿";
  return [...records].sort((a, b) =>
    key(a) !== key(b) ? (key(a) < key(b) ? -1 : 1) : a.segment_id !== b.segment_id ? (a.segment_id < b.segment_id ? -1 : 1) : a.seq - b.seq,
  );
}

/** `{ segment_id: last seq }` as an opaque cursor; records at or before it are skipped. */
const cursorOf = (records: readonly TrajectoryRecord[], from: Record<string, number> = {}) => {
  const c = { ...from };
  for (const r of records) c[r.segment_id] = Math.max(c[r.segment_id] ?? -1, r.seq);
  return JSON.stringify(c);
};
const parseCursor = (after: string | undefined): Record<string, number> => (after ? (JSON.parse(after) as Record<string, number>) : {});
const afterCursor = (records: TrajectoryRecord[], after: Record<string, number>) =>
  records.filter((r) => r.seq > (after[r.segment_id] ?? -1));

const keyText = (k: TrajectoryKey) => `${k.tenant ?? ""}\u0000${k.trajectory_id}`;

function checkTenant(key: TrajectoryKey, existing: readonly TrajectoryRecord[]) {
  for (const r of existing)
    if (r.kind === "segment" && (r.tenant ?? undefined) !== key.tenant)
      throw new ViewportError("core.tenant_mismatch", `trajectory ${key.trajectory_id} belongs to another tenant`);
}

function summary(key: TrajectoryKey, records: readonly TrajectoryRecord[]): StoredTrajectory {
  const t = stitch(records);
  const attrs = (t.attributes ?? {}) as { status: RunStatus; episodes: unknown[]; last_at: string };
  return {
    trajectory_id: key.trajectory_id,
    ...(key.tenant !== undefined ? { tenant: key.tenant } : {}),
    started_at: t.started_at as string,
    last_at: attrs.last_at,
    status: attrs.status,
    episode_count: attrs.episodes.length,
  };
}

// ---------------------------------------------------------------- memory

/** An in-memory store, for tests and single-process tools. */
export function memory(): TrajectoryStore {
  const data = new Map<string, { key: TrajectoryKey; records: TrajectoryRecord[]; seen: Set<string> }>();
  return {
    append(key, records) {
      const k = keyText(key);
      let entry = data.get(k);
      if (!entry) {
        for (const other of data.values())
          if (other.key.trajectory_id === key.trajectory_id && other.key.tenant !== key.tenant)
            throw new ViewportError("core.tenant_mismatch", `trajectory ${key.trajectory_id} belongs to another tenant`);
        entry = { key: { ...key }, records: [], seen: new Set() };
        data.set(k, entry);
      }
      for (const r of records) {
        const id = `${r.segment_id}\u0000${r.seq}`;
        if (entry.seen.has(id)) continue;
        entry.seen.add(id);
        entry.records.push(structuredClone(r));
      }
    },
    read(key, options = {}) {
      const records = logOrder(data.get(keyText(key))?.records ?? []);
      const after = parseCursor(options.after);
      return { records: afterCursor(records, after), cursor: cursorOf(records, after) };
    },
    list(filter = {}) {
      const out = [...data.values()]
        .filter((e) => filter.tenant === undefined || e.key.tenant === filter.tenant)
        .map((e) => summary(e.key, logOrder(e.records)))
        .filter((s) => filter.before === undefined || s.last_at < filter.before)
        .sort((a, b) => (a.last_at < b.last_at ? 1 : -1));
      return filter.limit === undefined ? out : out.slice(0, filter.limit);
    },
    delete(key) {
      data.delete(keyText(key));
    },
  };
}

// ---------------------------------------------------------------- jsonl

interface Fs {
  mkdirSync(p: string, o: { recursive: true }): void;
  existsSync(p: string): boolean;
  readdirSync(p: string): string[];
  readFileSync(p: string, enc: "utf8"): string;
  openSync(p: string, flags: string): number;
  writeSync(fd: number, s: string): number;
  fsyncSync(fd: number): void;
  closeSync(fd: number): void;
  rmSync(p: string, o: { recursive: true; force: true }): void;
}

const SAFE = /^[A-Za-z0-9_.:@-]{1,200}$/;
const part = (s: string, what: string) => {
  if (!SAFE.test(s) || s === "." || s === "..")
    throw new ViewportError("core.store_invalid", `${what} ${JSON.stringify(s)} cannot be a file name`);
  return s;
};

/**
 * Append-only JSONL files: `<dir>/<tenant or _>/<trajectory_id>/<segment_id>.records.jsonl`. One file per segment,
 * so every file has exactly one writer and recovery never interleaves with a slow old process. A torn final line
 * (a crash mid-write) is ignored; a bad line anywhere else raises. `fsync: true` syncs every record.
 */
export function jsonl(dir: string, options: { fsync?: boolean } = {}): TrajectoryStore {
  const fs = (globalThis as { process?: { getBuiltinModule?: (m: string) => unknown } }).process?.getBuiltinModule?.("node:fs") as
    | Fs
    | undefined;
  if (!fs) throw new ViewportError("core.store_invalid", "jsonl() needs Node.js 22.3 or later");
  const tenantDir = (tenant: string | undefined) => `${dir}/${tenant === undefined ? "_" : part(tenant, "tenant")}`;
  const trajDir = (k: TrajectoryKey) => `${tenantDir(k.tenant)}/${part(k.trajectory_id, "trajectory id")}`;
  const lastSeq = new Map<string, number>();
  const readSegment = (file: string): TrajectoryRecord[] => {
    const text = fs.readFileSync(file, "utf8");
    const lines = text.split("\n");
    const out: TrajectoryRecord[] = [];
    lines.forEach((line, i) => {
      if (line === "") return;
      try {
        out.push(JSON.parse(line) as TrajectoryRecord);
      } catch {
        if (i === lines.length - 1) return; // torn final line of a crashed writer
        throw new ViewportError("core.store_invalid", `${file}:${i + 1}: not a JSON record`);
      }
    });
    return out;
  };
  const readAll = (k: TrajectoryKey): TrajectoryRecord[] => {
    const d = trajDir(k);
    if (!fs.existsSync(d)) return [];
    return logOrder(
      fs
        .readdirSync(d)
        .filter((f) => f.endsWith(".records.jsonl"))
        .flatMap((f) => readSegment(`${d}/${f}`)),
    );
  };
  return {
    append(key, records) {
      const d = trajDir(key);
      if (!fs.existsSync(d)) {
        // The same trajectory id under another tenant is refused.
        if (fs.existsSync(dir))
          for (const t of fs.readdirSync(dir))
            if (fs.existsSync(`${dir}/${t}/${key.trajectory_id}`) && `${dir}/${t}` !== tenantDir(key.tenant))
              throw new ViewportError("core.tenant_mismatch", `trajectory ${key.trajectory_id} belongs to another tenant`);
        fs.mkdirSync(d, { recursive: true });
      }
      for (const r of records) {
        const file = `${d}/${part(r.segment_id, "segment id")}.records.jsonl`;
        if (!lastSeq.has(file)) lastSeq.set(file, fs.existsSync(file) ? Math.max(-1, ...readSegment(file).map((x) => x.seq)) : -1);
        if (r.seq <= (lastSeq.get(file) as number)) continue; // at-least-once: already written
        const fd = fs.openSync(file, "a");
        try {
          fs.writeSync(fd, `${JSON.stringify(r)}\n`); // one write per record
          if (options.fsync) fs.fsyncSync(fd);
        } finally {
          fs.closeSync(fd);
        }
        lastSeq.set(file, r.seq);
      }
    },
    read(key, opts = {}) {
      const records = readAll(key);
      const after = parseCursor(opts.after);
      return { records: afterCursor(records, after), cursor: cursorOf(records, after) };
    },
    list(filter = {}) {
      if (!fs.existsSync(dir)) return [];
      const tenants = filter.tenant !== undefined ? [part(filter.tenant, "tenant")] : fs.readdirSync(dir);
      const out: StoredTrajectory[] = [];
      for (const t of tenants) {
        const td = `${dir}/${t}`;
        if (!fs.existsSync(td)) continue;
        for (const id of fs.readdirSync(td)) {
          const key = { ...(t === "_" ? {} : { tenant: t }), trajectory_id: id };
          const records = readAll(key);
          if (records.length > 0) out.push(summary(key, records));
        }
      }
      const kept = out
        .filter((s) => filter.before === undefined || s.last_at < filter.before)
        .sort((a, b) => (a.last_at < b.last_at ? 1 : -1));
      return filter.limit === undefined ? kept : kept.slice(0, filter.limit);
    },
    delete(key) {
      fs.rmSync(trajDir(key), { recursive: true, force: true });
    },
  };
}

// ---------------------------------------------------------------- writing

export interface StoreSinkOptions {
  trajectoryId: string;
  episodeId?: string;
  tenant?: string;
  input?: unknown;
  attributes?: Record<string, unknown>;
  /** Runs on every record before it is written (FOUNDATIONS 8.3): drop or mask personal data here. */
  redact?: (record: TrajectoryRecord) => TrajectoryRecord;
  clock?: Clock;
}

/** A Sink that writes one segment of a trajectory to a store. */
export interface StoreSink extends Sink {
  readonly segmentId: string;
  /** Resolves when every record so far is in the store (async stores). */
  flush(): Promise<void>;
  /** Writes the segment's `end` record and flushes. */
  close(result?: { output?: unknown; error?: unknown }): Promise<void>;
}

/** Open a segment of `trajectoryId` in `store` and return the sink that records into it. */
export function storeSink(store: TrajectoryStore, options: StoreSinkOptions): StoreSink {
  const clock = options.clock ?? systemClock;
  const key: TrajectoryKey = { trajectory_id: options.trajectoryId, ...(options.tenant !== undefined ? { tenant: options.tenant } : {}) };
  const segmentId = new UlidIds({ clock }).next("seg");
  let seq = 0;
  let pending: Promise<void> = Promise.resolve();
  let failure: unknown;
  const write = (r: TrajectoryRecord) => {
    const record = options.redact ? options.redact(r) : r;
    const done = store.append(key, [record]);
    if (done instanceof Promise) pending = pending.then(() => done).catch((e) => void (failure ??= e));
  };
  const base = () => ({ trajectory_id: options.trajectoryId, segment_id: segmentId, seq: seq++ });
  const record = (kind: "start" | "event", event: Event) => {
    // An event of another tenant never lands in this tenant's log (report it, do not write it).
    if (event.tenant !== undefined && event.tenant !== options.tenant) {
      const g = globalThis as { reportError?: (e: unknown) => void };
      const err = new ViewportError(
        "core.tenant_mismatch",
        `event ${event.id ?? ""} of tenant ${event.tenant} not written to ${options.tenant ?? "no tenant"}`,
      );
      if (typeof g.reportError === "function") g.reportError(err);
      else console.error(err);
      return;
    }
    // Emitted events carry no time; the log stamps when it recorded them, so waits and gaps can be measured.
    const stamped = event.started_at === undefined ? { started_at: isoTimestamp(clock.now()) } : {};
    write({
      ...base(),
      kind,
      event: { ...event, ...stamped, ...(options.episodeId !== undefined ? { episode_id: options.episodeId } : {}) },
    });
  };
  write({
    ...base(),
    kind: "segment",
    started_at: isoTimestamp(clock.now()),
    ...(options.episodeId !== undefined ? { episode_id: options.episodeId } : {}),
    ...(options.tenant !== undefined ? { tenant: options.tenant } : {}),
    ...(options.input !== undefined ? { input: options.input } : {}),
    ...(options.attributes !== undefined ? { attributes: options.attributes } : {}),
  });
  const flush = async () => {
    await pending;
    if (failure !== undefined) throw failure;
  };
  return {
    segmentId,
    emit: (e) => record("event", e),
    start: (e) => record("start", e),
    flush,
    async close(result = {}) {
      write({
        ...base(),
        kind: "end",
        ended_at: isoTimestamp(clock.now()),
        ...(result.output !== undefined ? { output: result.output } : {}),
        ...(result.error !== undefined ? { error: toErrorInfo(result.error) } : {}),
      });
      await flush();
    },
  };
}

export interface DurableTraceOptions<T> extends Omit<StoreSinkOptions, "trajectoryId"> {
  store: TrajectoryStore;
  trajectoryId: string;
  /** Raise `core.trajectory_exists` when the trajectory already has records. Default: append (a recovery). */
  exclusive?: boolean;
  /** Default: `SeededIds(tenant:trajectoryId:episodeId)`, so the (deterministic) body emits the same ids on recovery. */
  ids?: IdGenerator;
  output?: (result: T) => unknown;
}

/**
 * Record one execution of a durable run as a segment of `trajectoryId`. Open it inside the workflow body: the same
 * code runs on first execution and on recovery. Returns this execution's trajectory; `readTrajectory` gives the
 * whole run. Errors from `fn` are recorded and rethrown unchanged.
 */
export async function durableTrace<T>(fn: () => T | Promise<T>, options: DurableTraceOptions<T>): Promise<Traced<T>> {
  const { store, exclusive, ids, output, ...sinkOptions } = options;
  const key: TrajectoryKey = { trajectory_id: options.trajectoryId, ...(options.tenant !== undefined ? { tenant: options.tenant } : {}) };
  if (exclusive && (await store.read(key)).records.length > 0)
    throw new ViewportError("core.trajectory_exists", `trajectory ${options.trajectoryId} already has records`);
  const sink = storeSink(store, sinkOptions);
  const seeded = ids ?? new SeededIds(`${options.tenant ?? ""}:${options.trajectoryId}:${options.episodeId ?? ""}`);
  const outcome = await withSink(sink, () =>
    traceSettled(fn, {
      id: options.trajectoryId,
      ids: seeded,
      ...(options.tenant !== undefined ? { tenant: options.tenant } : {}),
      ...(options.clock !== undefined ? { clock: options.clock } : {}),
      ...(options.input !== undefined ? { input: options.input } : {}),
      ...(options.attributes !== undefined ? { attributes: options.attributes } : {}),
      ...(output !== undefined ? { output } : {}),
    }),
  );
  await sink.close(outcome.ok ? { output: outcome.trajectory.output } : { error: outcome.error });
  if (!outcome.ok) throw outcome.error;
  return { result: outcome.result, events: outcome.events, trajectory: outcome.trajectory };
}

/**
 * Run one durable step: ids seeded by `key` (the host's execution identity, e.g. `${workflowId}:${stepId}`), so a
 * re-executed step emits the same ids, and every store sink in scope flushed before it returns, so the step's
 * records are durable before the runtime checkpoints it.
 */
export async function durableStep<T>(key: string, fn: () => T | Promise<T>): Promise<T> {
  const result = await withIds(new SeededIds(key), fn);
  for (const s of _scope.get()?.sinks ?? []) if (typeof (s as Partial<StoreSink>).flush === "function") await (s as StoreSink).flush();
  return result;
}

// ---------------------------------------------------------------- reading

/** The whole run: every segment and episode stitched into one trajectory. */
export async function readTrajectory(store: TrajectoryStore, trajectoryId: string, options: { tenant?: string } = {}): Promise<Trajectory> {
  const { records } = await store.read({
    trajectory_id: trajectoryId,
    ...(options.tenant !== undefined ? { tenant: options.tenant } : {}),
  });
  if (records.length === 0) throw new ViewportError("core.trajectory_not_found", `no records for trajectory ${trajectoryId}`);
  return stitch(records);
}

const ms = (iso: string) => Date.parse(iso);
/** The same event emitted again by a re-run (only timing differs): it keeps its first position. */
const replay = (a: Event, b: Event) => {
  const strip = ({ started_at: _s, latency_ms: _l, episode_id: _e, ...rest }: Event & { episode_id?: string }) => rest;
  return stableJson(strip(a)) === stableJson(strip(b));
};
const sameEvent = (a: Event, b: Event) =>
  a.type === b.type &&
  (a as { tool_name?: string }).tool_name === (b as { tool_name?: string }).tool_name &&
  (a as { call_id?: string }).call_id === (b as { call_id?: string }).call_id;

interface Seg {
  id: string;
  episode: string;
  started_at: string;
  ended_at?: string;
  last_at: string;
  end?: Extract<TrajectoryRecord, { kind: "end" }>;
  open?: Extract<TrajectoryRecord, { kind: "segment" }>;
}

/**
 * Stitch records (in log order) into one trajectory. Pure; the rules are DESIGN.md's and the vectors in
 * spec/conformance/stitch/ pin them in both languages.
 */
export function stitch(input: readonly TrajectoryRecord[]): Trajectory {
  const records = logOrder(input);
  const segs = new Map<string, Seg>();
  for (const r of records) {
    let s = segs.get(r.segment_id);
    if (!s) {
      s = { id: r.segment_id, episode: r.segment_id, started_at: "", last_at: "" };
      segs.set(r.segment_id, s);
    }
    if (r.kind === "segment") {
      s.open = r;
      s.started_at = r.started_at;
      s.episode = r.episode_id ?? r.segment_id;
    }
    if (r.kind === "end") {
      s.end = r;
      s.ended_at = r.ended_at;
    }
    const at = r.kind === "segment" ? r.started_at : r.kind === "end" ? r.ended_at : (r.event.started_at ?? "");
    if (at > s.last_at) s.last_at = at;
  }
  // The newest segment of each episode decides whether an unfinished span is still open or was interrupted.
  const newest = new Map<string, Seg>();
  for (const s of segs.values()) {
    const n = newest.get(s.episode);
    if (!n || s.started_at >= n.started_at) newest.set(s.episode, s);
  }
  const live = (s: Seg) => newest.get(s.episode) === s && s.end === undefined;

  const events: Event[] = [];
  const finished = new Map<string, number>(); // id -> index in events
  const started = new Map<string, { event: Event; seg: Seg }>();
  const attempts = new Map<string, number>();
  const conflicts: string[] = [];
  for (const r of records) {
    if (r.kind !== "start" && r.kind !== "event") continue;
    const seg = segs.get(r.segment_id) as Seg;
    const e = { ...r.event, episode_id: r.event.episode_id ?? seg.episode } as Event;
    const id = e.id as string;
    if (r.kind === "start") {
      if (!finished.has(id)) started.set(id, { event: e, seg });
      continue;
    }
    started.delete(id);
    const i = finished.get(id);
    if (i !== undefined && !sameEvent(events[i] as Event, e)) {
      conflicts.push(id);
      finished.set(`${id}\u0000${conflicts.length}`, events.push(e) - 1);
      continue;
    }
    if (i !== undefined && replay(events[i] as Event, e)) continue; // a deterministic re-run: keep the first
    if (i !== undefined) {
      events.splice(i, 1);
      for (const [k, v] of finished) if (v > i) finished.set(k, v - 1);
      attempts.set(id, (attempts.get(id) ?? 1) + 1);
    }
    finished.set(id, events.push(e) - 1);
  }
  for (const [id, n] of attempts) {
    const e = events[finished.get(id) as number] as Event;
    e.attributes = { ...(e.attributes ?? {}), attempts: n };
  }
  for (const { event, seg } of started.values())
    events.push(
      live(seg)
        ? event
        : ({ ...event, error: { type: "core.interrupted", message: "the process stopped before this span finished" } } as Event),
    );

  // Waits: a resume without waited_ms gets it from its suspend.
  const suspended = new Map<string, string>();
  for (const e of events) {
    const w = (e as { wait_id?: string }).wait_id;
    if (e.type === "suspend" && w !== undefined) suspended.set(w, e.started_at ?? "");
    if (e.type === "resume" && w !== undefined) {
      const from = suspended.get(w);
      suspended.delete(w);
      const r = e as { waited_ms?: number; started_at?: string };
      if (r.waited_ms === undefined && from && r.started_at) r.waited_ms = roundMs(ms(r.started_at) - ms(from));
    }
  }

  const ordered = [...segs.values()].sort((a, b) =>
    a.started_at < b.started_at ? -1 : a.started_at > b.started_at ? 1 : a.id < b.id ? -1 : 1,
  );
  const first = ordered[0] as Seg;
  const last = ordered[ordered.length - 1] as Seg;
  const lastAt = ordered.reduce((m, s) => (s.last_at > m ? s.last_at : m), "");
  const segStatus = (s: Seg) => (s.end ? "ended" : live(s) ? "open" : "interrupted");
  const activeMs = (s: Seg) => (s.ended_at ? ms(s.ended_at) - ms(s.started_at) : ms(s.last_at) - ms(s.started_at));
  const episodes: Array<Record<string, unknown>> = [];
  for (const s of ordered) {
    let ep = episodes.find((e) => e.id === s.episode);
    if (!ep) {
      ep = { id: s.episode, started_at: s.started_at, segments: [] as unknown[] };
      episodes.push(ep);
    }
    const segments = ep.segments as Array<Record<string, unknown>>;
    segments.push({
      id: s.id,
      started_at: s.started_at,
      ...(s.ended_at !== undefined ? { ended_at: s.ended_at } : {}),
      status: segStatus(s),
      ...(segments.length > 0 ? { recovery_of: (segments[segments.length - 1] as { id: string }).id } : {}),
      ...(s.open?.attributes !== undefined ? { attributes: s.open.attributes } : {}),
    });
  }
  for (const ep of episodes) {
    const ss = (ep.segments as Array<{ id: string }>).map((x) => segs.get(x.id) as Seg);
    const tail = ss[ss.length - 1] as Seg;
    if (tail.ended_at !== undefined) ep.ended_at = tail.ended_at;
    ep.active_ms = roundMs(ss.reduce((n, s) => n + activeMs(s), 0));
    ep.status = tail.end ? (tail.end.error ? "failed" : "completed") : live(tail) ? "running" : "interrupted";
  }
  const status: RunStatus =
    suspended.size > 0 ? "suspended" : last.end ? (last.end.error ? "failed" : "completed") : live(last) ? "running" : "interrupted";

  const t: Trajectory = {
    $schema: TRAJECTORY_SCHEMA_URL,
    id: first.open?.trajectory_id ?? (records[0] as TrajectoryRecord).trajectory_id,
    started_at: first.started_at,
  } as Trajectory;
  t.latency_ms = roundMs(ms(lastAt) - ms(first.started_at));
  if (first.open?.tenant !== undefined) t.tenant = first.open.tenant;
  if (first.open?.input !== undefined) t.input = first.open.input;
  if (last.end?.output !== undefined) t.output = last.end.output;
  if (last.end?.error !== undefined) t.error = last.end.error;
  t.attributes = {
    status,
    active_ms: roundMs(ordered.reduce((n, s) => n + activeMs(s), 0)),
    last_at: lastAt,
    episodes,
    ...(conflicts.length > 0 ? { diagnostics: conflicts.map((id) => ({ code: "core.id_conflict", id })) } : {}),
  };
  t.events = events;
  return t;
}
