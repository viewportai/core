/**
 * The shared crash-conformance harness (FOUNDATIONS 12.3). A scenario is data: steps run by named processes that
 * share only durable state; switching to a new process name is a crash of the previous one (its in-memory objects
 * are dropped and the next step runs against a fresh instance built from the durable state). Every package plugs
 * its durable boundaries in through an adapter and runs the same files in both languages. Twin of Python's
 * `viewportai.core.testing.run_crash_scenarios`.
 *
 * ```yaml
 * name: store boundaries
 * cases:
 *   - name: crash after the start record, recovery finishes the span
 *     steps:
 *       - { process: A, do: open, episode: ep_1 }
 *       - { process: A, do: start, id: e1, tool: charge }
 *       - { process: B, do: open, episode: ep_1 }          # A crashed here
 *       - { process: B, do: event, id: e1, tool: charge, expect: { ok: true } }
 *     expect: { status: running, events: [{ id: e1 }] }    # a core Matcher spec over the adapter's final()
 * ```
 */

import { match } from "../matcher.js";

export interface CrashStep {
  /** The process that runs this step; a new name means the previous process crashed before it. */
  process?: string;
  /** The operation, looked up in `adapter.ops`. */
  do: string;
  /** A Matcher spec the operation's result must match. */
  expect?: unknown;
  [key: string]: unknown;
}

export interface CrashCase {
  name: string;
  steps: CrashStep[];
  /** A Matcher spec over `adapter.final()` after the last step. */
  expect?: unknown;
}

export interface CrashScenarios {
  name?: string;
  cases: CrashCase[];
}

export interface CrashAdapter<P> {
  /** Start a case with empty durable state. */
  reset(): void | Promise<void>;
  /** A fresh process: new in-memory objects over the shared durable state. */
  process(name: string): P | Promise<P>;
  /** Operations by name: run one step in a process and return what `expect` is matched against. */
  ops: Record<string, (process: P, step: CrashStep) => unknown>;
  /** What the case's `expect` is matched against after the last step (e.g. the stitched trajectory). */
  final?(): unknown;
}

export interface CrashResult {
  name: string;
  passed: boolean;
  /** One line per failed step or final expectation: where and the matcher's message. */
  failures: string[];
}

/** Run every case; never throws for a scenario failure (an unknown op or a throwing op is reported as a failure). */
export async function runCrashScenarios<P>(doc: CrashScenarios, adapter: CrashAdapter<P>): Promise<CrashResult[]> {
  const results: CrashResult[] = [];
  for (const c of doc.cases) {
    const failures: string[] = [];
    await adapter.reset();
    let current: { name: string; process: P } | undefined;
    for (const [i, step] of c.steps.entries()) {
      const name = step.process ?? current?.name ?? "A";
      if (current?.name !== name) current = { name, process: await adapter.process(name) };
      const op = Object.hasOwn(adapter.ops, step.do) ? adapter.ops[step.do] : undefined;
      if (!op) {
        failures.push(`step ${i} (${step.do}): no such operation`);
        break;
      }
      let result: unknown;
      try {
        result = await op(current.process, step);
      } catch (err) {
        result = { error: errorCode(err) };
        // A throw is only a result when the step expected one; otherwise it is a failure, never swallowed.
        if (step.expect === undefined) failures.push(`step ${i} (${step.do} in ${name}): threw ${errorCode(err)}`);
      }
      if (step.expect !== undefined) {
        const r = match(step.expect as never, result);
        if (!r.passed) failures.push(`step ${i} (${step.do} in ${name}): ${r.message}`);
      }
    }
    if (c.expect !== undefined) {
      if (!adapter.final) failures.push("final: the case has an expect but the adapter has no final()");
      else {
        const r = match(c.expect as never, await adapter.final());
        if (!r.passed) failures.push(`final: ${r.message}`);
      }
    }
    results.push({ name: c.name, passed: failures.length === 0, failures });
  }
  return results;
}

const errorCode = (err: unknown): string =>
  typeof err === "object" && err !== null && typeof (err as { code?: unknown }).code === "string"
    ? (err as { code: string }).code
    : String(err);
