/**
 * `@viewportai/core/invariants`: the `invariant/v1` document (schemas/invariant/v1.json) and `parseInvariants`,
 * identical to Python's `viewportai.core.invariants`. Core validates and normalizes; it does not evaluate. HITL
 * enforces invariants before each action and Evals asserts them over a finished trajectory, both from the same
 * parsed form, so one document gives one verdict at runtime and in tests. Semantics: core DESIGN.md, "Invariants".
 */

import { parseDuration } from "../duration.js";
import { SpecError, type SpecIssue } from "../errors.js";
import { hasLoneSurrogate, isPlainObject } from "../json.js";
import { compileMatcher, globToRegex, MATCHER_OPERATORS, type Matcher, type MatcherOperator } from "../matcher.js";
import { formatPath, type PathSegment, parsePath } from "../path.js";
import { didYouMean } from "../suggest.js";

/** Statuses an `approval` event can carry. */
export const APPROVAL_STATUSES = ["allowed", "approved", "denied", "expired", "cancelled"] as const;
export type ApprovalStatus = (typeof APPROVAL_STATUSES)[number];
/** Where HITL keeps the history an invariant reads. Evals ignores it. */
export const INVARIANT_SCOPES = ["thread", "session", "actor", "tenant"] as const;
export type InvariantScope = (typeof INVARIANT_SCOPES)[number];
/** The operators; an invariant has exactly one. */
export const INVARIANT_KINDS = ["after", "not_after", "followed_by", "limit", "never"] as const;
export type InvariantKind = (typeof INVARIANT_KINDS)[number];

/** Selects `tool_call` events by tool name (exact or core glob), optional args matcher and outcome. */
export interface ToolSelector {
  tool: string | string[];
  args?: Matcher;
  /** `true`: calls that succeeded (no error); `false`: calls that failed. */
  ok?: boolean;
}
/** Selects `approval` events by tool and status. */
export interface ApprovalSelector {
  approval: { tool?: string | string[]; status?: ApprovalStatus | ApprovalStatus[] };
}
/** Selects any event by type, optionally matching the whole event. */
export interface EventSelector {
  event: string;
  where?: Matcher;
}
export type Selector = ToolSelector | ApprovalSelector | EventSelector;

/** One invariant as authored (`invariant/v1`). */
export interface Invariant {
  name: string;
  /** The guarded events (every operator but `never`). */
  each?: Selector;
  /** Each guarded event has an earlier matching event. */
  after?: Selector;
  /** Each guarded event has no earlier matching event. */
  not_after?: Selector;
  /** Each guarded event has a later matching event, optionally `within` a duration (Evals only). */
  followed_by?: Selector & { within?: string };
  /** At most `max` guarded events (or a `sum` of a numeric path) per `by` key, within `per` when set. */
  limit?: { max: number; by?: string; per?: string; sum?: string };
  /** No event matches. */
  never?: Selector;
  /** Correlation: a JSONPath (same on both events), a list of them, or `{ <guarded path>: <other event path> }`. */
  same?: string | string[] | Record<string, string>;
  scope?: InvariantScope;
  effect?: "deny" | "ask";
}

/** An invariant after `parseInvariants`: defaults applied, durations in milliseconds, correlation as pairs. */
export interface ParsedInvariant {
  readonly name: string;
  readonly kind: InvariantKind;
  /** The guarded events; absent for `never`. */
  readonly each?: Selector;
  /** The operator's selector (`after`, `not_after`, `followed_by` without `within`, `never`); absent for `limit`. */
  readonly target?: Selector;
  /** `followed_by.within`, in milliseconds. */
  readonly withinMs?: number;
  readonly limit?: { readonly max: number; readonly by?: string; readonly sum?: string; readonly perMs?: number };
  /** Each pair resolves on the guarded event and on the other event; the two values must be deep-equal. */
  readonly same: readonly { readonly guarded: string; readonly other: string }[];
  readonly scope: InvariantScope;
  readonly effect: "deny" | "ask";
  /** Load-time warnings, e.g. `invariant.uncorrelated`. Never errors. */
  readonly warnings: readonly SpecIssue[];
  /** Where the invariant was written, when `locate` was given. */
  readonly source?: { file?: string; line?: number; column?: number };
  /** The invariant as authored. */
  readonly doc: Invariant;
}

export interface ParseInvariantsOptions {
  /** Reported on issues. */
  file?: string;
  /** Issue path prefix, e.g. `["invariants"]` for a policy's `invariants:` list. */
  at?: readonly PathSegment[];
  /** Maps a path to where it was written (a `YamlDocument.locate`), for issue positions. */
  locate?: (path: readonly PathSegment[]) => { line: number; column: number } | undefined;
}

const KEYS = ["name", "each", ...INVARIANT_KINDS, "same", "scope", "effect"];
/** Selectors may use every matcher operator except `judge`: an invariant must be decidable without a model. */
const OPERATORS: readonly MatcherOperator[] = MATCHER_OPERATORS.filter((o) => o !== "judge");
const SELECTOR_SHAPE = "expected a selector: { tool, args?, ok? }, { approval: { tool?, status? } } or { event, where? }";

/**
 * Validate an `invariants:` list and return it normalized. Throws `SpecError` (`core.invariant_invalid`) listing
 * every problem; warnings (`invariant.uncorrelated`) are returned on each invariant, never thrown.
 */
export function parseInvariants(raw: unknown, options: ParseInvariantsOptions = {}): ParsedInvariant[] {
  const at = options.at ?? [];
  const issues: SpecIssue[] = [];
  const where = (path: readonly PathSegment[]) => {
    const pos = options.locate?.(path);
    return { ...(options.file !== undefined ? { file: options.file } : {}), ...(pos ?? {}) };
  };
  const add = (path: readonly PathSegment[], code: string, message: string, candidates?: readonly string[]) => {
    const last = path[path.length - 1];
    const suggestion = candidates && typeof last === "string" ? didYouMean(last, candidates) : undefined;
    issues.push({ path: formatPath(path), code, message, ...(suggestion ? { suggestion } : {}), ...where(path) });
  };
  /** An enum issue suggests from the bad value, not the key. */
  const enumIssue = (path: readonly PathSegment[], value: unknown, message: string, candidates: readonly string[]) => {
    const suggestion = typeof value === "string" ? didYouMean(value, candidates) : undefined;
    issues.push({ path: formatPath(path), code: "enum", message, ...(suggestion ? { suggestion } : {}), ...where(path) });
  };

  const names = (v: unknown, path: PathSegment[], what: string): string[] | undefined => {
    const l = typeof v === "string" ? [v] : v;
    if (!Array.isArray(l) || l.length === 0 || !l.every((x) => typeof x === "string" && x.length > 0)) {
      add(path, "type", `expected ${what}: a non-empty string or list of strings`);
      return undefined;
    }
    return l as string[];
  };
  const globs = (v: unknown, path: PathSegment[]) => {
    for (const p of names(v, path, "a tool name or glob") ?? []) {
      // A lone surrogate cannot be a glob (RE2 needs well-formed text): the same message as Python.
      const re = hasLoneSurrogate(p) ? "invalid glob: invalid RE2 pattern: lone surrogate" : globToRegex(p);
      if (typeof re === "string") add(path, "glob_invalid", re);
    }
  };
  const matcher = (v: unknown, path: PathSegment[]) => {
    try {
      compileMatcher(v, {
        at: formatPath(path),
        operators: OPERATORS,
        ...(options.file !== undefined ? { file: options.file } : {}),
      });
    } catch (e) {
      if (e instanceof RangeError) return void add(path, "nesting_limit", "nested too deeply to check");
      if (!(e instanceof SpecError)) throw e;
      issues.push(...e.issues);
    }
  };
  const jsonPath = (v: unknown, path: PathSegment[]): string | undefined => {
    if (typeof v !== "string" || !v.startsWith("$")) {
      add(path, "path_invalid", `expected a JSONPath starting with $, got ${JSON.stringify(v) ?? String(v)}`);
      return undefined;
    }
    try {
      parsePath(v);
      return v;
    } catch (e) {
      if (!(e instanceof SpecError)) throw e;
      add(path, "path_invalid", e.issues[0]?.message ?? e.message);
      return undefined;
    }
  };
  const duration = (v: unknown, path: PathSegment[]): number | undefined => {
    try {
      return parseDuration(v as string);
    } catch (e) {
      if (!(e instanceof SpecError)) throw e;
      add(path, "duration_invalid", `expected a duration like 30s, 15m, 24h or 7d, got ${JSON.stringify(v) ?? String(v)}`);
      return undefined;
    }
  };
  const selector = (v: unknown, path: PathSegment[], extra: readonly string[] = []): boolean => {
    if (!isPlainObject(v)) {
      add(path, "type", SELECTOR_SHAPE);
      return false;
    }
    const keys = Object.keys(v).filter((k) => !extra.includes(k));
    if ("tool" in v) {
      for (const k of keys)
        if (k !== "tool" && k !== "args" && k !== "ok")
          add([...path, k], "unknown_key", "a tool selector has tool, args and ok", ["tool", "args", "ok"]);
      if ("ok" in v && typeof v.ok !== "boolean") add([...path, "ok"], "type", "expected true or false");
      globs(v.tool, [...path, "tool"]);
      if ("args" in v)
        // A field pattern or operators over the object; null, a list or a scalar would match nothing, so a never or
        // deny rule using it would never fire.
        isPlainObject(v.args)
          ? matcher(v.args, [...path, "args"])
          : add([...path, "args"], "type", "expected an object: a field pattern or operators");
      return true;
    }
    if ("approval" in v) {
      for (const k of keys)
        if (k === "ok") add([...path, k], "ok_not_allowed", "ok filters tool_call events; approval selectors use status");
        else if (k !== "approval") add([...path, k], "unknown_key", "an approval selector has only approval", ["approval"]);
      const a = v.approval;
      if (!isPlainObject(a)) {
        add([...path, "approval"], "type", "expected { tool?, status? }");
        return false;
      }
      for (const k of Object.keys(a))
        if (k !== "tool" && k !== "status") add([...path, "approval", k], "unknown_key", "expected tool or status", ["tool", "status"]);
      if ("tool" in a) globs(a.tool, [...path, "approval", "tool"]);
      if ("status" in a)
        for (const s of names(a.status, [...path, "approval", "status"], "a status") ?? [])
          if (!(APPROVAL_STATUSES as readonly string[]).includes(s))
            enumIssue(
              [...path, "approval", "status"],
              s,
              `unknown status "${s}"; expected ${APPROVAL_STATUSES.join(", ")}`,
              APPROVAL_STATUSES,
            );
      return true;
    }
    if ("event" in v) {
      for (const k of keys)
        if (k === "ok") add([...path, k], "ok_not_allowed", "ok filters tool_call events only");
        else if (k !== "event" && k !== "where")
          add([...path, k], "unknown_key", "an event selector has event and where", ["event", "where"]);
      if (typeof v.event !== "string" || v.event.length === 0) add([...path, "event"], "type", "expected an event type");
      if ("where" in v)
        // A field pattern or operators over the object; null, a list or a scalar would match nothing, so a never or
        // deny rule using it would never fire.
        isPlainObject(v.where)
          ? matcher(v.where, [...path, "where"])
          : add([...path, "where"], "type", "expected an object: a field pattern or operators");
      return true;
    }
    add(path, "selector_invalid", "a selector needs tool, approval or event");
    return false;
  };

  if (!Array.isArray(raw)) {
    add(at, "type", "expected a list of invariants");
    throw new SpecError(issues, { code: "core.invariant_invalid", ...(options.file !== undefined ? { subject: options.file } : {}) });
  }
  const out: ParsedInvariant[] = [];
  const seen = new Set<string>();
  for (const [i, inv] of (raw as unknown[]).entries()) {
    const path = [...at, i];
    if (!isPlainObject(inv)) {
      add(path, "type", "expected an invariant mapping");
      continue;
    }
    for (const k of Object.keys(inv))
      if (!KEYS.includes(k)) add([...path, k], "unknown_key", `unknown key; expected one of ${KEYS.join(", ")}`, KEYS);
    const name = inv.name;
    if (typeof name !== "string" || name.length === 0) add([...path, "name"], "required", "an invariant needs a name");
    else if (seen.has(name)) add([...path, "name"], "duplicate_name", `invariant "${name}" is defined twice`);
    else seen.add(name);
    const kinds = INVARIANT_KINDS.filter((k) => inv[k] !== undefined);
    if (kinds.length !== 1) {
      add(
        path,
        kinds.length === 0 ? "operator_missing" : "operator_ambiguous",
        "an invariant has exactly one of after, not_after, followed_by, limit, never",
      );
      continue;
    }
    const kind = kinds[0] as InvariantKind;
    if (kind === "never" && inv.each !== undefined) add([...path, "each"], "unexpected", "never selects its own events; drop each");
    if (kind !== "never" && inv.each === undefined) add([...path, "each"], "required", `${kind} needs each: the guarded events`);
    if (kind !== "never" && inv.each !== undefined) selector(inv.each, [...path, "each"]);

    let withinMs: number | undefined;
    let perMs: number | undefined;
    if (kind === "limit") {
      const l = inv.limit;
      if (!isPlainObject(l)) add([...path, "limit"], "type", "expected { max, by?, per?, sum? }");
      else {
        for (const k of Object.keys(l))
          if (!["max", "by", "per", "sum"].includes(k))
            add([...path, "limit", k], "unknown_key", "expected max, by, per or sum", ["max", "by", "per", "sum"]);
        if (typeof l.max !== "number" || !Number.isFinite(l.max) || l.max < 0 || (l.sum === undefined && !Number.isInteger(l.max)))
          add([...path, "limit", "max"], "type", "expected a number >= 0 (an integer when counting)");
        if (l.by !== undefined) jsonPath(l.by, [...path, "limit", "by"]);
        if (l.sum !== undefined) jsonPath(l.sum, [...path, "limit", "sum"]);
        if (l.per !== undefined) perMs = duration(l.per, [...path, "limit", "per"]);
      }
    } else {
      const target = inv[kind];
      if (kind === "followed_by" && isPlainObject(target) && "within" in target)
        withinMs = duration(target.within, [...path, kind, "within"]);
      selector(target, [...path, kind], kind === "followed_by" ? ["within"] : []);
    }

    let same: { guarded: string; other: string }[] = [];
    if (isPlainObject(inv.same)) {
      const entries = Object.entries(inv.same);
      if (entries.length === 0) add([...path, "same"], "type", "expected a non-empty map of guarded path to other path");
      same = entries.map(([g, o]) => ({
        guarded: jsonPath(g, [...path, "same", g]) ?? g,
        other: jsonPath(o, [...path, "same", g]) ?? String(o),
      }));
    } else if (inv.same !== undefined)
      same = (names(inv.same, [...path, "same"], "a JSONPath, a list of them, or a map") ?? []).map((p, j) => {
        const v = jsonPath(p, Array.isArray(inv.same) ? [...path, "same", j] : [...path, "same"]) ?? p;
        return { guarded: v, other: v };
      });
    if (inv.same !== undefined && kind !== "after" && kind !== "not_after" && kind !== "followed_by")
      add([...path, "same"], "unexpected", "same correlates after, not_after and followed_by");
    if (inv.scope !== undefined && !(INVARIANT_SCOPES as readonly unknown[]).includes(inv.scope))
      enumIssue([...path, "scope"], inv.scope, `expected ${INVARIANT_SCOPES.join(", ")}`, INVARIANT_SCOPES);
    if (inv.effect !== undefined && inv.effect !== "deny" && inv.effect !== "ask")
      enumIssue([...path, "effect"], inv.effect, "expected deny or ask", ["deny", "ask"]);

    const warnings: SpecIssue[] =
      (kind === "after" || kind === "not_after") && same.length === 0
        ? [
            {
              path: formatPath(path),
              code: "invariant.uncorrelated",
              message: `${kind} has no same: one earlier event covers every later guarded event`,
              ...where(path),
            },
          ]
        : [];
    const l = isPlainObject(inv.limit) ? inv.limit : undefined;
    const target = kind === "limit" ? undefined : (inv[kind] as Record<string, unknown>);
    const { within: _within, ...targetSelector } = isPlainObject(target) ? target : {};
    const source = where(path);
    out.push({
      name: typeof name === "string" ? name : "",
      kind,
      ...(kind !== "never" && inv.each !== undefined ? { each: inv.each as Selector } : {}),
      ...(target !== undefined ? { target: (kind === "followed_by" ? targetSelector : target) as unknown as Selector } : {}),
      ...(withinMs !== undefined ? { withinMs } : {}),
      ...(l
        ? {
            limit: {
              max: l.max as number,
              ...(typeof l.by === "string" ? { by: l.by } : {}),
              ...(typeof l.sum === "string" ? { sum: l.sum } : {}),
              ...(perMs !== undefined ? { perMs } : {}),
            },
          }
        : {}),
      same,
      scope: (inv.scope as InvariantScope | undefined) ?? "thread",
      effect: (inv.effect as "deny" | "ask" | undefined) ?? "deny",
      warnings,
      ...(Object.keys(source).length > 0 ? { source } : {}),
      doc: inv as unknown as Invariant,
    });
  }
  if (issues.length > 0)
    throw new SpecError(issues, { code: "core.invariant_invalid", ...(options.file !== undefined ? { subject: options.file } : {}) });
  return out;
}
