/**
 * Runs every vector in spec/conformance (format: spec/conformance/README.md). The Python runner
 * (python/tests/test_conformance.py) reads the same files and compares to the same expected bytes.
 */

import { readdirSync, readFileSync, statSync } from "node:fs";
import { join, relative } from "node:path";
import { describe, expect, it } from "vitest";
import { canonicalDigest, canonicalJson, jcs, jcsDigest } from "../src/canonical.js";
import { formatDuration, parseDuration } from "../src/duration.js";
import { SpecError, ViewportError } from "../src/errors.js";
import { foldCase } from "../src/fold.js";
import type { Budget, Trajectory } from "../src/generated/types.js";
import { codePointLength, compareCodePoints, deepEqual, formatNumber, formatValue, parseJson, stableJson } from "../src/json.js";
import { compileJsonSchema } from "../src/jsonschema.js";
import { compileMatcher, globToRegex, type JudgeRequest, type JudgeVerdict, type Matcher, type MatcherOperator } from "../src/matcher.js";
import { formatPath, joinPath, type PathSegment, parsePath, queryPathNodes } from "../src/path.js";
import { formatRange, inRange, type Range, rangeIssues } from "../src/range.js";
import { tryCompileRegex } from "../src/regex.js";
import { type SchemaId, validate } from "../src/schema/index.js";
import { SeededIds } from "../src/store/index.js";
import { didYouMean, editDistance } from "../src/suggest.js";
import { isoTimestamp, roundMs, UlidIds, wallClock } from "../src/time.js";
import { checkBudget, summarize } from "../src/trajectory.js";
import { loadYaml } from "../src/yaml/index.js";

const ROOT = join(import.meta.dirname, "..", "..", "spec", "conformance");

function files(dir: string): string[] {
  const abs = join(ROOT, dir);
  let out: string[] = [];
  for (const name of readdirSync(abs).sort()) {
    const p = join(abs, name);
    if (statSync(p).isDirectory()) out = out.concat(files(join(dir, name)));
    else if (name.endsWith(".json")) out.push(join(dir, name));
  }
  return out;
}

const read = (rel: string): Record<string, unknown> => JSON.parse(readFileSync(join(ROOT, rel), "utf8"));

/** Decode `{ "$special": ... }` tags into values JSON cannot hold. */
function decode(v: unknown): unknown {
  if (Array.isArray(v)) return v.map(decode);
  if (typeof v === "object" && v !== null) {
    const o = v as Record<string, unknown>;
    if (Object.keys(o).length === 1 && typeof o.$special === "string") {
      switch (o.$special) {
        case "NaN":
          return Number.NaN;
        case "Infinity":
          return Number.POSITIVE_INFINITY;
        case "-Infinity":
          return Number.NEGATIVE_INFINITY;
        case "-0":
          return -0;
        case "undefined":
          return undefined;
      }
      throw new Error(`unknown $special ${String(o.$special)}`);
    }
    return Object.fromEntries(Object.entries(o).map(([k, x]) => [k, decode(x)]));
  }
  return v;
}

interface Issue {
  path: string;
  code: string;
  message?: string;
  suggestion?: string;
  line?: number;
  column?: number;
}

/** Keep the fields the expected issue names; `suggestion` is always compared. */
function shapeIssues(actual: readonly Issue[], expected: readonly Issue[]): Issue[] {
  return actual.map((a, i) => {
    const e = expected[i] ?? ({} as Issue);
    const out: Issue = { path: a.path, code: a.code };
    if ("message" in e) out.message = a.message;
    if (a.suggestion !== undefined) out.suggestion = a.suggestion;
    if ("line" in e) out.line = a.line;
    if ("column" in e) out.column = a.column;
    return out;
  });
}

type Fn = (args: unknown[], kwargs: Record<string, unknown>) => unknown;

const FNS: Record<string, Fn> = {
  format_number: ([n]) => formatNumber(n as number),
  deep_equal: ([a, b]) => deepEqual(a, b),
  format_value: ([v]) => formatValue(v),
  stable_json: ([v], kw) => stableJson(v, kw.indent === undefined ? {} : { indent: kw.indent as number }),
  parse_json: ([text]) => {
    const r = parseJson(text as string);
    return r.ok ? { ok: true, value: r.value } : { ok: false };
  },
  code_point_length: ([s]) => codePointLength(s as string),
  compare_code_points: ([a, b]) => Math.sign(compareCodePoints(a as string, b as string)),
  fold_case: ([s]) => foldCase(s as string),
  edit_distance: ([a, b]) => editDistance(a as string, b as string),
  did_you_mean: ([k, c]) => didYouMean(k as string, c as string[]) ?? null,
  format_path: ([segs]) => formatPath(segs as PathSegment[]),
  join_path: ([a, b]) => joinPath(a as string, b as string),
  parse_path: ([expr]) => parsePath(expr as string),
  query_path_nodes: ([value, expr]) => queryPathNodes(value, expr as string).map((n) => ({ path: n.path, value: n.value })),
  regex_test: ([pattern, flags, inputs]) => {
    const re = tryCompileRegex(pattern as string, flags as string);
    if (typeof re === "string") throw new ViewportError("regex_invalid", re);
    return (inputs as string[]).map((s) => re.test(s));
  },
  glob_test: ([glob, inputs]) => {
    const re = globToRegex(glob as string);
    if (typeof re === "string") throw new ViewportError("glob_invalid", re);
    return (inputs as string[]).map((s) => re.test(s));
  },
  in_range: ([n, r]) => inRange(n as number, r as Range),
  format_range: ([r]) => formatRange(r as Range),
  range_issues: ([v, at]) => rangeIssues(v, (at as string | undefined) ?? ""),
  parse_duration: ([text]) => parseDuration(text as string),
  format_duration: ([ms]) => formatDuration(ms as number),
  canonical_json: ([v]) => canonicalJson(v),
  canonical_digest: ([v, prev]) => canonicalDigest(v, prev as string | null | undefined),
  jcs: ([v]) => jcs(v),
  jcs_digest: ([v]) => jcsDigest(v),
  summarize: ([t]) => summarize(t as Trajectory),
  check_budget: ([b, actuals]) => checkBudget(b as Budget, actuals as Record<string, number>),
  iso_timestamp: ([ms]) => isoTimestamp(ms as number),
  round_ms: ([ms]) => roundMs(ms as number),
  wall_clock: ([samples]) => {
    const s = samples as Array<[number, number]>;
    let i = 0;
    let j = 0;
    const clock = wallClock(
      () => (s[i++] as [number, number])[0],
      () => (s[j++] as [number, number])[1],
    );
    return s.map(() => clock.now());
  },
  ulid_sequence: ([times, randomHex]) => {
    let t = 0;
    const bytes = (randomHex as string).match(/../g)?.map((h) => Number.parseInt(h, 16)) ?? [];
    const ids = new UlidIds({ clock: { now: () => t }, random: (b) => b.set(bytes.slice(0, b.length)) });
    return (times as number[]).map((x) => {
      t = x;
      return ids.next("evt");
    });
  },
  seeded_ids: ([seed, prefixes]) => {
    const ids = new SeededIds(seed as string);
    return (prefixes as string[]).map((p) => ids.next(p));
  },
  json_schema: ([schema, value]) => {
    const c = compileJsonSchema(schema);
    if (Array.isArray(c)) {
      const problems = c.map((p) => ({ path: p.path, code: "schema_invalid", message: p.message }));
      throw new ViewportError("schema_invalid", problems.map((p) => p.message).join("; "), { details: { problems } });
    }
    return c.validate(value);
  },
  validate: ([id, value]) => validate(id as SchemaId, value),
};

function errorOf(err: unknown): { code: string; issues?: Issue[] } {
  if (err instanceof SpecError) return { code: err.code, issues: [...err.issues] };
  if (err instanceof ViewportError) {
    const problems = err.details?.problems;
    return Array.isArray(problems) ? { code: err.code, issues: problems as Issue[] } : { code: err.code };
  }
  throw err;
}

describe("semantics", () => {
  for (const file of files("semantics")) {
    const doc = read(file) as { fn: string; cases: Array<Record<string, unknown>> };
    describe(relative(".", file), () => {
      doc.cases.forEach((c, i) => {
        it(String(c.name ?? `${doc.fn} #${i}`), () => {
          const fn = FNS[doc.fn];
          if (!fn) throw new Error(`no adapter for ${doc.fn}`);
          const args = decode(c.args ?? []) as unknown[];
          const kwargs = (decode(c.kwargs ?? {}) as Record<string, unknown>) ?? {};
          if ("error" in c) {
            const want = c.error as { code: string; issues?: Issue[] };
            let got: { code: string; issues?: Issue[] } | undefined;
            try {
              fn(args, kwargs);
            } catch (err) {
              got = errorOf(err);
            }
            expect(got, "expected an error").toBeDefined();
            expect(got?.code).toBe(want.code);
            if (want.issues) expect(shapeIssues(got?.issues ?? [], want.issues)).toEqual(want.issues);
          } else {
            const got = fn(args, kwargs);
            expect(JSON.parse(JSON.stringify(got ?? null))).toEqual(c.result);
          }
        });
      });
    });
  }
});

const scriptedJudge = (verdicts: JudgeVerdict[], requests: Array<Omit<JudgeRequest, "signal">>) => {
  let i = 0;
  return async (r: JudgeRequest): Promise<JudgeVerdict> => {
    requests.push(r);
    const v = verdicts[i++];
    if (!v) throw new Error("judge script exhausted");
    return v;
  };
};

describe("matcher", () => {
  for (const file of files("matcher")) {
    const doc = read(file) as { cases: Array<Record<string, unknown>> };
    describe(relative(".", file), () => {
      for (const c of doc.cases) {
        it(String(c.name), async () => {
          const opts = {
            ...(c.at !== undefined ? { at: c.at as string } : {}),
            ...(c.operators !== undefined ? { operators: c.operators as MatcherOperator[] } : {}),
            ...(c.parse_json_strings !== undefined ? { parseJsonStrings: c.parse_json_strings as boolean } : {}),
          };
          if ("issues" in c) {
            let err: unknown;
            try {
              compileMatcher(c.spec as Matcher, opts);
            } catch (e) {
              err = e;
            }
            expect(err).toBeInstanceOf(SpecError);
            const se = err as SpecError;
            expect(se.code).toBe("core.matcher_invalid");
            const want = c.issues as Issue[];
            expect(shapeIssues(se.issues, want)).toEqual(want);
            return;
          }
          const m = compileMatcher(c.spec as Matcher, opts);
          const value = "value" in c ? c.value : undefined;
          const requests: Array<Omit<JudgeRequest, "signal">> = [];
          const r =
            "judge" in c ? await m.matchAsync(value, { judge: scriptedJudge(c.judge as JudgeVerdict[], requests) }) : m.match(value);
          expect(r.status).toBe(c.status);
          expect(r.passed).toBe(c.status === "pass");
          if ("failures" in c) expect(r.failures.map((f) => ({ ...f }))).toEqual(c.failures);
          if ("message" in c) expect(r.message).toBe(c.message);
          if ("judge_requests" in c) expect(JSON.parse(JSON.stringify(requests))).toEqual(c.judge_requests);
        });
      }
    });
  }
});

describe("schemas", () => {
  for (const file of files("valid")) {
    it(`valid: ${file}`, () => {
      const id = `${file.split("/")[1]}/v1` as SchemaId;
      expect(validate(id, read(file))).toEqual([]);
    });
  }
  for (const file of files("invalid")) {
    it(`invalid: ${file}`, () => {
      const id = `${file.split("/")[1]}/v1` as SchemaId;
      const doc = read(file) as { document: unknown; issues: Issue[] };
      expect(shapeIssues(validate(id, doc.document), doc.issues)).toEqual(doc.issues);
    });
  }
});

describe("yaml", () => {
  for (const file of files("yaml")) {
    const doc = read(file) as { cases: Array<Record<string, unknown>> };
    describe(relative(".", file), () => {
      for (const c of doc.cases) {
        it(String(c.name), () => {
          if ("issue" in c) {
            let err: unknown;
            try {
              loadYaml(c.text as string);
            } catch (e) {
              err = e;
            }
            expect(err).toBeInstanceOf(SpecError);
            const want = c.issue as Issue;
            expect((err as SpecError).code).toBe("core.yaml_invalid");
            expect(shapeIssues((err as SpecError).issues, [want])[0]).toEqual(want);
            return;
          }
          const y = loadYaml(c.text as string);
          expect(y.value).toEqual(c.value);
          for (const l of (c.locate as Array<{ path: PathSegment[]; part?: "key" | "value"; line: number; column: number }>) ?? []) {
            expect(y.locate(l.path, l.part ?? "value"), JSON.stringify(l.path)).toEqual({ line: l.line, column: l.column });
          }
        });
      }
    });
  }
});

// invariant/v1 documents (spec/conformance/invariants). Core only parses: every replay case's invariants load
// (their verdicts are for HITL and Evals to reproduce), and every invalid document gives exactly the listed issues.
describe("invariants", async () => {
  const { parseInvariants } = await import("../src/invariants/index.js");
  const dir = join(ROOT, "invariants");
  const yamlFiles = (d: string): string[] =>
    readdirSync(d)
      .sort()
      .flatMap((n) => (statSync(join(d, n)).isDirectory() ? yamlFiles(join(d, n)) : n.endsWith(".yaml") ? [join(d, n)] : []));
  for (const file of yamlFiles(dir)) {
    const doc = loadYaml(readFileSync(file, "utf8")).value as { cases: Array<Record<string, unknown>> };
    describe(relative(ROOT, file), () => {
      for (const c of doc.cases) {
        it(String(c.name), () => {
          if (!("issues" in c)) {
            expect(() => parseInvariants(c.invariants, { at: ["invariants"] })).not.toThrow();
            // The schema and the parser agree on every valid document.
            for (const inv of c.invariants as unknown[]) expect(validate("invariant/v1", inv)).toEqual([]);
            return;
          }
          let err: unknown;
          try {
            parseInvariants(c.invariants, { at: ["invariants"] });
          } catch (e) {
            err = e;
          }
          expect(err).toBeInstanceOf(SpecError);
          expect((err as SpecError).code).toBe("core.invariant_invalid");
          const want = c.issues as Issue[];
          expect(shapeIssues((err as SpecError).issues, want)).toEqual(want);
        });
      }
    });
  }
});

// Durable trajectories (spec/conformance/stitch): records in, the stitched trajectory out, identical in both languages.
describe("stitch", async () => {
  const { stitch } = await import("../src/store/index.js");
  const doc = read("stitch/stitch.json") as { cases: Array<{ name: string; records: unknown[]; expect: Record<string, unknown> }> };
  for (const c of doc.cases)
    it(c.name, () => {
      const t = stitch(c.records as never) as unknown as Record<string, unknown>;
      const got = Object.fromEntries(Object.keys(c.expect).map((k) => [k, t[k]]));
      expect(JSON.parse(JSON.stringify(got))).toEqual(c.expect);
    });
});
