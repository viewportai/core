/** Reading trajectories: typed event filters, totals, budgets and error normalization. */

import { SpecError, ViewportError } from "./errors.js";
import type { Budget, ErrorInfo, Event, EventType, ModelCallEvent, ToolCallEvent, Trajectory } from "./generated/types.js";
import { formatNumber } from "./json.js";
import { formatPath } from "./path.js";
import { didYouMean } from "./suggest.js";

/** Written on every trajectory core produces. */
export const TRAJECTORY_SCHEMA_URL = "https://getviewport.com/schemas/trajectory/v1.json";

/** Events of one type, narrowed. */
export function eventsOf<T extends EventType>(trajectory: Pick<Trajectory, "events">, type: T): Array<Extract<Event, { type: T }>> {
  return trajectory.events.filter((e): e is Extract<Event, { type: T }> => e.type === type);
}

/** Tool calls, optionally only those to `name`. */
export function toolCalls(trajectory: Pick<Trajectory, "events">, name?: string): ToolCallEvent[] {
  const calls = eventsOf(trajectory, "tool_call");
  return name === undefined ? calls : calls.filter((c) => c.tool_name === name);
}

/** Model calls (round trips). */
export const modelCalls = (trajectory: Pick<Trajectory, "events">): ModelCallEvent[] => eventsOf(trajectory, "model_call");

/** Normalize anything thrown into `{ type, message }`. A `ViewportError` reports its code as the type. */
export function toErrorInfo(err: unknown): ErrorInfo {
  try {
    return errorInfo(err);
  } catch {
    // A hostile error (a throwing `message` getter) must never replace the error being recorded.
    return { type: "Error", message: "error could not be described" };
  }
}

function errorInfo(err: unknown): ErrorInfo {
  if (err instanceof ViewportError) return { type: err.code, message: err.message };
  if (err instanceof Error) {
    const ctor = (err as { constructor?: { name?: string } }).constructor?.name;
    return { type: err.name !== "Error" ? err.name : ctor && ctor !== "" ? ctor : "Error", message: err.message };
  }
  return { type: "Error", message: typeof err === "string" ? err : String(err) };
}

/** Totals over a trajectory, keyed like Budget so `checkBudget` can read it directly. */
export interface TrajectorySummary {
  model_calls: number;
  tool_calls: number;
  /** Tool calls whose `error` is set. */
  tool_errors: number;
  /** input_tokens + output_tokens. */
  tokens: number;
  input_tokens: number;
  output_tokens: number;
  cache_read_tokens: number;
  cache_write_tokens: number;
  reasoning_tokens: number;
  /** Sum of reported costs. Absent when any model call has no `usage.cost_usd` (price it, then compare). */
  cost_usd?: number;
  /** Model calls with no reported cost. */
  unpriced_model_calls: number;
  /** `trajectory.latency_ms`, else the sum of top-level event latencies, else absent. */
  latency_ms?: number;
}

export function summarize(trajectory: Trajectory): TrajectorySummary {
  const s: TrajectorySummary = {
    model_calls: 0,
    tool_calls: 0,
    tool_errors: 0,
    tokens: 0,
    input_tokens: 0,
    output_tokens: 0,
    cache_read_tokens: 0,
    cache_write_tokens: 0,
    reasoning_tokens: 0,
    unpriced_model_calls: 0,
  };
  let cost = 0;
  let topLatency: number | undefined;
  for (const e of trajectory.events) {
    if (e.parent_id === undefined && typeof e.latency_ms === "number") topLatency = (topLatency ?? 0) + e.latency_ms;
    if (e.type === "model_call") {
      s.model_calls++;
      const u = e.usage ?? {};
      s.input_tokens += u.input_tokens ?? 0;
      s.output_tokens += u.output_tokens ?? 0;
      s.cache_read_tokens += u.cache_read_tokens ?? 0;
      s.cache_write_tokens += u.cache_write_tokens ?? 0;
      s.reasoning_tokens += u.reasoning_tokens ?? 0;
      if (typeof u.cost_usd === "number") cost += u.cost_usd;
      else s.unpriced_model_calls++;
    } else if (e.type === "tool_call") {
      s.tool_calls++;
      if (e.error !== undefined && e.error !== null) s.tool_errors++;
    }
  }
  s.tokens = s.input_tokens + s.output_tokens;
  if (s.unpriced_model_calls === 0) s.cost_usd = cost;
  const latency = typeof trajectory.latency_ms === "number" ? trajectory.latency_ms : topLatency;
  if (latency !== undefined) s.latency_ms = latency;
  return s;
}

export type BudgetKey = keyof Budget;
const BUDGET_KEYS: readonly BudgetKey[] = ["tokens", "input_tokens", "output_tokens", "cost_usd", "latency_ms"];

export interface BudgetCheck {
  key: BudgetKey;
  limit: number;
  /** Absent when the summary has no measurement (e.g. unpriced cost). */
  actual?: number;
  passed: boolean;
  /** `812 <= 1000`, `1240 exceeds 1000`, or `not measured`. */
  message: string;
}

/**
 * One check per budget key that is set, in a fixed order (tokens, input_tokens, output_tokens, cost_usd,
 * latency_ms). Unmeasured actuals fail. An unknown budget key throws `SpecError` (`core.spec_invalid`): a typo
 * like `token` would otherwise check nothing and pass.
 */
export function checkBudget(budget: Budget, actuals: Partial<Record<BudgetKey, number>>): BudgetCheck[] {
  const unknown = Object.keys(budget).filter((k) => !(BUDGET_KEYS as readonly string[]).includes(k));
  if (unknown.length > 0)
    throw new SpecError(
      unknown.map((k) => {
        const suggestion = didYouMean(k, BUDGET_KEYS);
        return { path: formatPath([k]), code: "unknown_key", message: "unknown key", ...(suggestion ? { suggestion } : {}) };
      }),
      { subject: "budget" },
    );
  const out: BudgetCheck[] = [];
  for (const key of BUDGET_KEYS) {
    const limit = budget[key];
    if (limit === undefined) continue;
    const actual = actuals[key];
    if (actual === undefined) out.push({ key, limit, passed: false, message: "not measured" });
    else if (actual <= limit) out.push({ key, limit, actual, passed: true, message: `${formatNumber(actual)} <= ${formatNumber(limit)}` });
    else out.push({ key, limit, actual, passed: false, message: `${formatNumber(actual)} exceeds ${formatNumber(limit)}` });
  }
  return out;
}
