/**
 * `@viewportai/core/store`: durable trajectories (FOUNDATIONS 12.1). One logical run, executed many times across
 * threads, processes and episodes, recorded as an append-only log of records and stitched into one trajectory with
 * no duplicates. Identical to Python's `viewportai.core.store`; the stitching rules are pinned by
 * spec/conformance/stitch/ and documented in core DESIGN.md, "Durable trajectories and tenants".
 */

import { ViewportError } from "../errors.js";
import type { ErrorInfo, Event, Trajectory } from "../generated/types.js";
import { hasLoneSurrogate, isPlainObject, stableJson } from "../json.js";
import { type Traced, traceSettled } from "../recorder.js";
import { sha256Hex } from "../sha256.js";
import { _scope, type Sink, withSink } from "../sink.js";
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
      /** How many segments the log held when this one opened. */
      ordinal?: number;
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

/**
 * Run `fn` with `ids` making every id in the scope. A durable host seeds each step with its execution identity,
 * `withIds(new SeededIds(`${workflowId}:${stepId}`), step)` (or uses `durableStep`), so a step that re-executes
 * emits the same ids and readers dedupe it (FOUNDATIONS 12.1). Python: `viewportai.core.with_ids`.
 */
export function withIds<T>(ids: IdGenerator, fn: () => T): T {
  return _scope.run({ sinks: [], ..._scope.get(), ids }, fn);
}

// ---------------------------------------------------------------- ordering, shared by every store

/** Milliseconds of an RFC 3339 timestamp, or undefined (mixed `...00Z` / `...00.500Z` compare correctly). */
/** Strict RFC 3339 with an offset (what core writes); anything else is treated as having no time, in both languages. */
const RFC3339 = /^(\d{4})-(\d{2})-(\d{2})T(\d{2}):(\d{2}):(\d{2})(?:\.\d{1,9})?(?:Z|[+-](\d{2}):(\d{2}))$/;
const msOf = (iso: string | undefined): number | undefined => {
  const m = iso === undefined ? null : RFC3339.exec(iso);
  if (!m) return undefined;
  const [y = 0, mo = 0, d = 0, h = 0, mi = 0, se = 0, oh = 0, om = 0] = m.slice(1).map((x) => (x === undefined ? 0 : Number(x)));
  // A real calendar instant only: no Feb 30, no hour 24, no year 0, no leap seconds (both languages agree).
  const days = [31, y % 4 === 0 && (y % 100 !== 0 || y % 400 === 0) ? 29 : 28, 31, 30, 31, 30, 31, 31, 30, 31, 30, 31][mo - 1];
  if (y < 1 || days === undefined || d < 1 || d > days || h > 23 || mi > 59 || se > 59 || oh > 23 || om > 59) return undefined;
  const n = Date.parse(iso as string);
  return Number.isFinite(n) ? n : undefined;
};

/**
 * Log order: segments by `ordinal` (how many segments the log held when each opened, so a recovery sorts after the
 * execution it recovers even when its clock is behind), then `started_at`, then id; records by `seq`. Every store
 * returns records in this order.
 */
export function logOrder(records: readonly TrajectoryRecord[]): TrajectoryRecord[] {
  const opened = new Map<string, [number, number]>();
  for (const r of records) if (r.kind === "segment") opened.set(r.segment_id, [r.ordinal ?? 0, msOf(r.started_at) ?? 0]);
  const key = (r: TrajectoryRecord) => opened.get(r.segment_id) ?? [Number.MAX_SAFE_INTEGER, Number.MAX_SAFE_INTEGER];
  return [...records].sort((a, b) => {
    const [ka, kb] = [key(a), key(b)];
    if (ka[0] !== kb[0]) return ka[0] - kb[0];
    if (ka[1] !== kb[1]) return ka[1] - kb[1];
    if (a.segment_id !== b.segment_id) return a.segment_id < b.segment_id ? -1 : 1;
    return a.seq - b.seq;
  });
}

/** `{ segment_id: last seq }` as an opaque cursor; records at or before it are skipped. */
const cursorOf = (records: readonly TrajectoryRecord[], from: Map<string, number>) => {
  const c = new Map(from);
  for (const r of records) c.set(r.segment_id, Math.max(c.get(r.segment_id) ?? -1, r.seq));
  return JSON.stringify(Object.fromEntries(c));
};
function parseCursor(after: string | undefined): Map<string, number> {
  if (after === undefined) return new Map();
  let v: unknown;
  try {
    v = JSON.parse(after);
  } catch {
    v = undefined;
  }
  if (typeof v !== "object" || v === null || Array.isArray(v) || !Object.values(v).every((n) => Number.isInteger(n)))
    throw new ViewportError("core.store_invalid", "not a cursor from this store");
  return new Map(Object.entries(v as Record<string, number>));
}
const afterCursor = (records: TrajectoryRecord[], after: Map<string, number>) =>
  records.filter((r) => r.seq > (after.get(r.segment_id) ?? -1));

function checkKey(key: TrajectoryKey, records: readonly TrajectoryRecord[] = []): void {
  if (key.tenant === "") throw new ViewportError("core.store_invalid", "tenant must be a non-empty string or absent");
  if (typeof key.trajectory_id !== "string" || key.trajectory_id === "")
    throw new ViewportError("core.store_invalid", "trajectory_id must be a non-empty string");
  for (const r of records)
    if (r.trajectory_id !== key.trajectory_id || (r.kind === "segment" && r.tenant !== key.tenant))
      throw new ViewportError(
        "core.tenant_mismatch",
        `a record of another trajectory or tenant cannot be appended to ${key.trajectory_id}`,
      );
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

function finishList(out: StoredTrajectory[], filter: { before?: string; limit?: number }): StoredTrajectory[] {
  const kept = out
    .filter((s) => filter.before === undefined || s.last_at < filter.before)
    .sort((a, b) => (a.last_at !== b.last_at ? (a.last_at < b.last_at ? 1 : -1) : a.trajectory_id < b.trajectory_id ? -1 : 1));
  return filter.limit === undefined ? kept : kept.slice(0, filter.limit);
}

// ---------------------------------------------------------------- memory

/** An in-memory store, for tests and single-process tools. */
export function memory(): TrajectoryStore {
  // Keyed by [tenant, trajectory_id]: no tenant and every tenant name stay distinct.
  const data = new Map<string, { key: TrajectoryKey; records: TrajectoryRecord[]; seen: Set<string> }>();
  const keyText = (k: TrajectoryKey) => JSON.stringify([k.tenant ?? null, k.trajectory_id]);
  return {
    append(key, records) {
      checkKey(key, records);
      let entry = data.get(keyText(key));
      if (!entry) {
        for (const other of data.values())
          if (other.key.trajectory_id === key.trajectory_id && other.key.tenant !== key.tenant)
            throw new ViewportError("core.tenant_mismatch", `trajectory ${key.trajectory_id} belongs to another tenant`);
        entry = { key: { ...key }, records: [], seen: new Set() };
        data.set(keyText(key), entry);
      }
      for (const r of records) {
        const id = JSON.stringify([r.segment_id, r.seq]);
        if (entry.seen.has(id)) continue;
        entry.seen.add(id);
        entry.records.push(structuredClone(r));
      }
    },
    read(key, options = {}) {
      checkKey(key);
      const records = logOrder(structuredClone(data.get(keyText(key))?.records ?? []));
      const after = parseCursor(options.after);
      return { records: afterCursor(records, after), cursor: cursorOf(records, after) };
    },
    list(filter = {}) {
      const out = [...data.values()]
        .filter((e) => e.records.length > 0 && (filter.tenant === undefined || e.key.tenant === filter.tenant))
        .map((e) => summary(e.key, logOrder(e.records)));
      return finishList(out, filter);
    },
    delete(key) {
      checkKey(key);
      data.delete(keyText(key));
    },
  };
}

// ---------------------------------------------------------------- jsonl

interface Fs {
  mkdirSync(p: string, o: { recursive: true }): void;
  existsSync(p: string): boolean;
  statSync(p: string): { isDirectory(): boolean; size: number };
  readdirSync(p: string): string[];
  readFileSync(p: string, enc: "utf8"): string;
  openSync(p: string, flags: string): number;
  writeSync(fd: number, b: Uint8Array, offset: number, length: number): number;
  fsyncSync(fd: number): void;
  closeSync(fd: number): void;
  rmSync(p: string, o: { recursive: true; force: true }): void;
}

/** File-name-safe on every filesystem, including case-insensitive ones: lowercase hex of the UTF-8 bytes. */
function hexName(s: string, what: string): string {
  if (typeof s !== "string" || s === "" || hasLoneSurrogate(s))
    throw new ViewportError("core.store_invalid", `${what} must be a non-empty, well-formed string`);
  const bytes = new TextEncoder().encode(s);
  if (bytes.length > 100) throw new ViewportError("core.store_invalid", `${what} is longer than 100 bytes`);
  return Array.from(bytes, (b) => b.toString(16).padStart(2, "0")).join("");
}
const unhex = (h: string) =>
  new TextDecoder("utf-8", { ignoreBOM: true }).decode(new Uint8Array((h.match(/../g) ?? []).map((x) => Number.parseInt(x, 16))));
const HEX = /^(?:[0-9a-f]{2})+$/;
const optString = (v: unknown) => v === undefined || typeof v === "string";
/** Only numbers JSON can carry exactly in both languages (a 5,000-digit integer is Infinity in JS, exact in Python). */
/** Records nested deeper than this are skipped in both languages (each parser's own limit differs). */
const MAX_RECORD_DEPTH = 256;
/** Finite numbers only (an integer too big for a double is Infinity here) and bounded nesting, checked without recursion. */
const finiteNumbers = (root: unknown): boolean => {
  const stack: Array<[unknown, number]> = [[root, 0]];
  for (let item = stack.pop(); item !== undefined; item = stack.pop()) {
    const [v, depth] = item;
    if (typeof v === "number") {
      if (!Number.isFinite(v)) return false;
    } else if (typeof v === "object" && v !== null) {
      if (depth >= MAX_RECORD_DEPTH) return false;
      for (const x of Array.isArray(v) ? v : Object.values(v)) stack.push([x, depth + 1]);
    }
  }
  return true;
};
/** The fields stitching reads, with the right types; anything else is skipped identically in both languages. */
function wellFormed(r: Partial<TrajectoryRecord>): boolean {
  const x = r as Record<string, unknown>;
  if (r.kind === "segment") return typeof x.started_at === "string" && optString(x.episode_id) && optString(x.tenant) && finiteNumbers(r);
  if (r.kind === "end") return typeof x.ended_at === "string" && finiteNumbers(r);
  if (r.kind !== "start" && r.kind !== "event") return false;
  const e = x.event as Record<string, unknown> | undefined;
  return (
    isPlainObject(e) &&
    typeof e.type === "string" &&
    optString(e.id) &&
    optString(e.started_at) &&
    optString(e.episode_id) &&
    optString(e.wait_id) &&
    optString(e.tool_name) &&
    optString(e.call_id) &&
    finiteNumbers(r)
  );
}

/** A name this store wrote: lowercase hex of well-formed UTF-8 (so `ff` and its U+FFFD twin never both list). */
const ours = (name: string) =>
  HEX.test(name) &&
  name.length <= 200 &&
  Array.from(new TextEncoder().encode(unhex(name)), (b) => b.toString(16).padStart(2, "0")).join("") === name;

/**
 * Append-only JSONL files: `<dir>/<tenant>/<trajectory>/<segment>.records.jsonl`, each name the lowercase hex of
 * its id (tenant directories `t<hex>`, `_` for none), so ids that differ only in case or contain any character stay
 * apart on every filesystem. One file per segment, so every file has exactly one writer and recovery never
 * interleaves with a slow old process. A line that does not parse (a torn write) is skipped; a write always starts
 * on a new line and is retried until every byte is written. `fsync: true` syncs every record.
 */
export function jsonl(dir: string, options: { fsync?: boolean } = {}): TrajectoryStore {
  const fs = (globalThis as { process?: { getBuiltinModule?: (m: string) => unknown } }).process?.getBuiltinModule?.("node:fs") as
    | Fs
    | undefined;
  if (!fs) throw new ViewportError("core.store_invalid", "jsonl() needs Node.js 22.3 or later");
  const tenantName = (tenant: string | undefined) => (tenant === undefined ? "_" : `t${hexName(tenant, "tenant")}`);
  const trajDir = (k: TrajectoryKey) => `${dir}/${tenantName(k.tenant)}/${hexName(k.trajectory_id, "trajectory id")}`;
  const isDir = (p: string) => fs.existsSync(p) && fs.statSync(p).isDirectory();
  const files = new Map<string, { last: number; newline: boolean }>();
  const readSegment = (file: string): TrajectoryRecord[] => {
    const out: TrajectoryRecord[] = [];
    const seen = new Set<string>();
    for (const line of fs.readFileSync(file, "utf8").split("\n")) {
      if (line === "") continue;
      try {
        const r = JSON.parse(line) as Partial<TrajectoryRecord> | null;
        // Only a record this store wrote counts; a duplicate (segment_id, seq), e.g. from a write retried after a
        // failed fsync, is read once.
        if (
          typeof r === "object" &&
          r !== null &&
          !Array.isArray(r) &&
          typeof r.kind === "string" &&
          typeof r.segment_id === "string" &&
          Number.isSafeInteger(r.seq) &&
          wellFormed(r) &&
          !seen.has(`${r.segment_id}\u0000${r.seq}`)
        ) {
          seen.add(`${r.segment_id}\u0000${r.seq}`);
          out.push(r as TrajectoryRecord);
        }
      } catch {
        // A torn write (crash or full disk mid-record): the record never committed.
      }
    }
    return out;
  };
  const readAll = (k: TrajectoryKey): TrajectoryRecord[] => {
    const d = trajDir(k);
    if (!isDir(d)) return [];
    return logOrder(
      fs
        .readdirSync(d)
        .filter((f) => f.endsWith(".records.jsonl") && !isDir(`${d}/${f}`))
        .flatMap((f) => readSegment(`${d}/${f}`)),
    );
  };
  const writeAll = (fd: number, text: string) => {
    const bytes = new TextEncoder().encode(text);
    for (let off = 0; off < bytes.length; ) off += fs.writeSync(fd, bytes, off, bytes.length - off);
  };
  return {
    append(key, records) {
      checkKey(key, records);
      const d = trajDir(key);
      if (!isDir(d)) {
        const own = tenantName(key.tenant);
        const traj = hexName(key.trajectory_id, "trajectory id");
        if (isDir(dir))
          for (const t of fs.readdirSync(dir))
            if (t !== own && isDir(`${dir}/${t}/${traj}`))
              throw new ViewportError("core.tenant_mismatch", `trajectory ${key.trajectory_id} belongs to another tenant`);
        fs.mkdirSync(d, { recursive: true });
      }
      for (const r of records) {
        const file = `${d}/${hexName(r.segment_id, "segment id")}.records.jsonl`;
        let state = files.get(file);
        if (!state) {
          const exists = fs.existsSync(file);
          const text = exists ? fs.readFileSync(file, "utf8") : "";
          const seqs = exists ? readSegment(file).map((x) => x.seq) : [];
          state = { last: Math.max(-1, ...seqs), newline: text === "" || text.endsWith("\n") };
          files.set(file, state);
        }
        if (r.seq <= state.last) continue; // at-least-once: already written
        const fd = fs.openSync(file, "a");
        try {
          writeAll(fd, `${state.newline ? "" : "\n"}${JSON.stringify(r)}\n`);
          if (options.fsync) fs.fsyncSync(fd);
        } catch (err) {
          state.newline = false; // the write may have left torn bytes: the next one starts a new line
          throw err;
        } finally {
          fs.closeSync(fd);
        }
        state.last = r.seq;
        state.newline = true;
      }
    },
    read(key, opts = {}) {
      checkKey(key);
      const records = readAll(key);
      const after = parseCursor(opts.after);
      return { records: afterCursor(records, after), cursor: cursorOf(records, after) };
    },
    list(filter = {}) {
      if (!isDir(dir)) return [];
      const tenants = filter.tenant !== undefined ? [tenantName(filter.tenant)] : fs.readdirSync(dir);
      const out: StoredTrajectory[] = [];
      for (const t of tenants) {
        const td = `${dir}/${t}`;
        if (!isDir(td) || !(t === "_" || (t.startsWith("t") && ours(t.slice(1))))) continue;
        for (const name of fs.readdirSync(td)) {
          if (!ours(name) || !isDir(`${td}/${name}`)) continue; // not one of ours
          const key = { ...(t === "_" ? {} : { tenant: unhex(t.slice(1)) }), trajectory_id: unhex(name) };
          const records = readAll(key);
          if (records.length > 0) out.push(summary(key, records));
        }
      }
      return finishList(out, filter);
    },
    delete(key) {
      checkKey(key);
      const d = trajDir(key);
      for (const f of [...files.keys()]) if (f.startsWith(`${d}/`)) files.delete(f);
      fs.rmSync(d, { recursive: true, force: true });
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
  /** How many segments the trajectory already had when this one opened; orders recoveries despite clock skew. */
  ordinal?: number;
}

/** A Sink that writes one segment of a trajectory to a store. */
export interface StoreSink extends Sink {
  readonly segmentId: string;
  /** Resolves when every record so far is in the store; rejects with the first write failure. */
  flush(): Promise<void>;
  /** Writes the segment's `end` record and flushes. */
  close(result?: { output?: unknown; error?: unknown }): Promise<void>;
}

/**
 * Open a segment of `trajectoryId` in `store` and return the sink that records into it. Writes are in order: a
 * sync store writes through; an async store's appends are chained one after another, and after the first failure
 * nothing more is written (a log with a hole is worse than a short one) and `flush` rejects.
 */
export function storeSink(store: TrajectoryStore, options: StoreSinkOptions): StoreSink {
  const clock = options.clock ?? systemClock;
  const key: TrajectoryKey = { trajectory_id: options.trajectoryId, ...(options.tenant !== undefined ? { tenant: options.tenant } : {}) };
  checkKey(key);
  const segmentId = new UlidIds({ clock }).next("seg");
  let seq = 0;
  let chain: Promise<void> | undefined;
  let failure: unknown;
  const write = (r: TrajectoryRecord) => {
    if (failure !== undefined) return;
    const record = options.redact ? options.redact(r) : r;
    if (chain === undefined) {
      try {
        const done = store.append(key, [record]);
        if (done instanceof Promise) chain = done.catch((e) => void (failure ??= e));
      } catch (e) {
        failure ??= e;
      }
      return;
    }
    chain = chain.then(async () => {
      if (failure !== undefined) return;
      try {
        await store.append(key, [record]);
      } catch (e) {
        failure ??= e;
      }
    });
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
    ...(options.ordinal !== undefined ? { ordinal: options.ordinal } : {}),
    ...(options.episodeId !== undefined ? { episode_id: options.episodeId } : {}),
    ...(options.tenant !== undefined ? { tenant: options.tenant } : {}),
    ...(options.input !== undefined ? { input: options.input } : {}),
    ...(options.attributes !== undefined ? { attributes: options.attributes } : {}),
  });
  const flush = async () => {
    await chain;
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

/**
 * Pinned attribute keys for where an episode ran, identical in Python (`SEGMENT_ATTRIBUTES`), so stored runs, daemon
 * sessions and eval runs read the same in every viewer. `durableTrace` sets `recovery` (true on a segment that
 * re-executes an episode already recorded); hosts and runtime adapters set the others on `attributes`.
 */
export const SEGMENT_ATTRIBUTES = {
  host_name: "host.name",
  process_pid: "process.pid",
  workflow_id: "viewport.durable.workflow_id",
  step_id: "viewport.durable.step_id",
  recovery: "viewport.durable.recovery",
} as const;

export interface DurableTraceOptions<T> extends Omit<StoreSinkOptions, "trajectoryId" | "episodeId" | "ordinal"> {
  store: TrajectoryStore;
  trajectoryId: string;
  /**
   * Required: every execution of the same episode (first run and recoveries) passes the same id, and different
   * episodes different ids. It seeds the body's ids, so two episodes can never reuse each other's.
   */
  episodeId: string;
  /** Raise `core.trajectory_exists` when the trajectory already has records. Default: append (a recovery). */
  exclusive?: boolean;
  /** Default: `SeededIds(jcs([tenant, trajectoryId, episodeId]))`, so a deterministic body emits the same ids on recovery. */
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
  if (typeof options.episodeId !== "string" || options.episodeId === "")
    throw new ViewportError("core.store_invalid", "durableTrace needs an episodeId (the same for every execution of one episode)");
  const key: TrajectoryKey = { trajectory_id: options.trajectoryId, ...(options.tenant !== undefined ? { tenant: options.tenant } : {}) };
  const { records } = await store.read(key);
  if (exclusive && records.length > 0)
    throw new ViewportError("core.trajectory_exists", `trajectory ${options.trajectoryId} already has records`);
  const ordinal = records.filter((r) => r.kind === "segment").length;
  const recovery = records.some((r) => r.kind === "segment" && r.episode_id === options.episodeId);
  const attributes = recovery ? { ...(options.attributes ?? {}), [SEGMENT_ATTRIBUTES.recovery]: true } : options.attributes;
  const sink = storeSink(store, { ...sinkOptions, ordinal, ...(attributes !== undefined ? { attributes } : {}) });
  const seeded = ids ?? new SeededIds(JSON.stringify([options.tenant ?? null, options.trajectoryId, options.episodeId]));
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
 * Run one durable step: ids seeded by the scope's tenant and `key` (the host's execution identity, e.g.
 * `${workflowId}:${stepId}`), so a re-executed step emits the same ids and two tenants never share them, and every
 * store sink in scope flushed before it returns, so the step's records are durable before the runtime checkpoints it.
 */
export async function durableStep<T>(key: string, fn: () => T | Promise<T>): Promise<T> {
  const scope = _scope.get();
  const result = await withIds(new SeededIds(JSON.stringify([scope?.tenant ?? null, key])), fn);
  for (const s of scope?.sinks ?? []) if (typeof (s as Partial<StoreSink>).flush === "function") await (s as StoreSink).flush();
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

/** The same event emitted again by a re-run (only timing differs): it keeps its first position. */
const replay = (a: Event, b: Event) => {
  const strip = ({ started_at: _s, latency_ms: _l, episode_id: _e, ...rest }: Event & { episode_id?: string }) => rest;
  return stableJson(strip(a)) === stableJson(strip(b));
};
interface Seg {
  id: string;
  episode: string;
  started_at: string;
  ended_at?: string;
  first: number | undefined;
  last: number | undefined;
  last_at: string;
  end?: Extract<TrajectoryRecord, { kind: "end" }>;
  open?: Extract<TrajectoryRecord, { kind: "segment" }>;
}

interface Placed {
  event: Event;
  order: number;
  attempts: number;
  seg: Seg;
}

/**
 * Stitch records into one trajectory. Pure and O(n log n) (O(n * open spans per id) when ids are reused while open); the rules are DESIGN.md's and the vectors in
 * spec/conformance/stitch/ pin them in both languages.
 */
export function stitch(input: readonly TrajectoryRecord[]): Trajectory {
  if (input.length === 0) throw new ViewportError("core.trajectory_not_found", "no records to stitch");
  const records = logOrder(input);
  const segs = new Map<string, Seg>();
  const ordered: Seg[] = [];
  const touch = (s: Seg, iso: string | undefined) => {
    const t = msOf(iso);
    if (t === undefined) return;
    if (s.first === undefined || t < s.first) s.first = t;
    if (s.last === undefined || t > s.last) {
      s.last = t;
      s.last_at = iso as string;
    }
  };
  for (const r of records) {
    let s = segs.get(r.segment_id);
    if (!s) {
      s = { id: r.segment_id, episode: r.segment_id, started_at: "", first: undefined, last: undefined, last_at: "" };
      segs.set(r.segment_id, s);
      ordered.push(s);
    }
    if (r.kind === "segment") {
      s.open = r;
      s.started_at = r.started_at;
      s.episode = r.episode_id ?? r.segment_id;
      touch(s, r.started_at);
    } else if (r.kind === "end") {
      s.end = r;
      s.ended_at = r.ended_at;
      touch(s, r.ended_at);
    } else touch(s, r.event.started_at);
  }
  // A segment without its opening record (a failed first write) starts at its earliest timestamp.
  for (const s of ordered)
    if (s.started_at === "")
      s.started_at =
        s.first !== undefined
          ? isoTimestamp(s.first)
          : (ordered.find((x) => x.started_at !== "")?.started_at ?? "1970-01-01T00:00:00.000Z");
  // Log order (ordinal first) decides the newest segment of each episode, never the wall clock.
  const newest = new Map<string, Seg>();
  for (const s of ordered) newest.set(s.episode, s);
  const live = (s: Seg) => newest.get(s.episode) === s && s.end === undefined;

  // Keyed by (id, type, tool, call): a retry of the same operation replaces its earlier finish, a different event that
  // reuses the id is its own entry (reported once), and every lookup is O(1).
  const opKey = (e: Event) => {
    const f = e as { tool_name?: string; call_id?: string };
    return JSON.stringify([e.id, e.type, f.tool_name ?? null, f.call_id ?? null]);
  };
  const finished = new Map<string, Placed>();
  const opsPerId = new Map<string, number>();
  const extra: Placed[] = [];
  const started = new Map<string, Map<string, Placed>>(); // open spans per id, keyed by operation, in start order
  const diagnostics: Array<{ code: string; id: string }> = [];
  records.forEach((r, order) => {
    if (r.kind !== "start" && r.kind !== "event") return;
    const seg = segs.get(r.segment_id) as Seg;
    const e = { ...r.event, episode_id: r.event.episode_id ?? seg.episode } as Event;
    const id = e.id;
    if (id === undefined) {
      if (r.kind === "event") extra.push({ event: e, order, attempts: 1, seg });
      return;
    }
    const k = opKey(e);
    // Every open span is kept. A finish closes the open start of its own operation, or else the earliest open start of
    // its id (`set()` may have added call_id or changed fields before it closed). A replayed start of an operation
    // that already finished is not a new span; a start that reuses a finished id for another operation is reported.
    let open = started.get(id);
    if (r.kind === "start") {
      if (finished.has(k) || open?.has(k)) return;
      // Another span already finished or still open on this id: a reused id, reported once per start.
      if (opsPerId.has(id) || (open?.size ?? 0) > 0) diagnostics.push({ code: "core.id_conflict", id });
      if (!open) started.set(id, (open = new Map()));
      open.set(k, { event: e, order, attempts: 1, seg });
      return;
    }
    if (open && open.size > 0) {
      // Close the open span of this operation; else the one of the same type and tool (set() added a call_id); else
      // the earliest open one (set() changed more).
      const f = e as { tool_name?: string };
      let close: string | undefined = open.has(k) ? k : undefined;
      if (close === undefined)
        for (const [key, p] of open)
          if (p.event.type === e.type && (p.event as { tool_name?: string }).tool_name === f.tool_name) {
            close = key;
            break;
          }
      open.delete(close ?? (open.keys().next().value as string));
    }
    const prev = finished.get(k);
    if (prev === undefined) {
      const ops = opsPerId.get(id) ?? 0;
      if (ops > 0) diagnostics.push({ code: "core.id_conflict", id }); // a different event reusing an id: both kept
      opsPerId.set(id, ops + 1);
      finished.set(k, { event: e, order, attempts: 1, seg });
    } else if (!replay(prev.event, e)) {
      // The same operation finished again with another outcome (a retry): the last wins at its own place, counted,
      // and named, so a step that forgot durableStep can never replace another step's event silently. An identical
      // re-run (a deterministic replay) keeps the first.
      finished.set(k, { event: e, order, attempts: prev.attempts + 1, seg });
      diagnostics.push({ code: "core.id_replaced", id });
    }
  });
  const placed: Placed[] = [...finished.values(), ...extra];
  for (const p of [...started.values()].flatMap((m) => [...m.values()]))
    placed.push(
      live(p.seg)
        ? p
        : {
            ...p,
            event: { ...p.event, error: { type: "core.interrupted", message: "the process stopped before this span finished" } } as Event,
          },
    );
  placed.sort((a, b) => a.order - b.order);
  const events = placed.map((p) =>
    p.attempts > 1 ? ({ ...p.event, attributes: { ...(p.event.attributes ?? {}), attempts: p.attempts } } as Event) : p.event,
  );

  // Waits pair by wait_id in any order; a resume without waited_ms gets it from its suspend (never negative).
  const suspends = new Map<string, Event>();
  const resumed = new Set<string>();
  for (const e of events) {
    const w = (e as { wait_id?: string }).wait_id;
    if (w === undefined) continue;
    if (e.type === "suspend" && !suspends.has(w)) suspends.set(w, e);
    if (e.type === "resume") resumed.add(w);
  }
  for (const e of events) {
    const r = e as { type: string; wait_id?: string; waited_ms?: number; started_at?: string };
    if (r.type !== "resume" || r.wait_id === undefined || r.waited_ms !== undefined) continue;
    const from = msOf(suspends.get(r.wait_id)?.started_at);
    const to = msOf(r.started_at);
    if (from !== undefined && to !== undefined) r.waited_ms = roundMs(Math.max(0, to - from));
  }
  const waiting = [...suspends.keys()].some((w) => !resumed.has(w));

  const first = ordered[0] as Seg;
  const last = ordered[ordered.length - 1] as Seg;
  const lastSeg = ordered.reduce((m, s) => ((s.last ?? -Infinity) > (m.last ?? -Infinity) ? s : m), first);
  const lastAt = lastSeg.last_at || first.started_at;
  const segStatus = (s: Seg) => (s.end ? "ended" : live(s) ? "open" : "interrupted");
  const activeMs = (s: Seg) => Math.max(0, (msOf(s.ended_at) ?? s.last ?? 0) - (msOf(s.started_at) ?? 0));
  const episodes: Array<Record<string, unknown>> = [];
  const byEpisode = new Map<string, Record<string, unknown>>();
  for (const s of ordered) {
    let ep = byEpisode.get(s.episode);
    if (!ep) {
      ep = { id: s.episode, started_at: s.started_at, segments: [] as unknown[] };
      byEpisode.set(s.episode, ep);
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
  const status: RunStatus = waiting
    ? "suspended"
    : last.end
      ? last.end.error
        ? "failed"
        : "completed"
      : live(last)
        ? "running"
        : "interrupted";

  const t: Trajectory = {
    $schema: TRAJECTORY_SCHEMA_URL,
    id: (records[0] as TrajectoryRecord).trajectory_id,
    started_at: first.started_at,
  } as Trajectory;
  t.latency_ms = roundMs(Math.max(0, (msOf(lastAt) ?? 0) - (msOf(first.started_at) ?? 0)));
  const tenant = ordered.find((s) => s.open?.tenant !== undefined)?.open?.tenant;
  if (tenant !== undefined) t.tenant = tenant;
  if (first.open?.input !== undefined) t.input = first.open.input;
  if (last.end?.output !== undefined) t.output = last.end.output;
  if (last.end?.error !== undefined) t.error = last.end.error;
  t.attributes = {
    status,
    active_ms: roundMs(ordered.reduce((n, s) => n + activeMs(s), 0)),
    last_at: lastAt,
    episodes,
    ...(diagnostics.length > 0 ? { diagnostics } : {}),
  };
  t.events = events;
  return t;
}
