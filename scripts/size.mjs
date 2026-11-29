// Bundle budget: what an app bundler ships for `import "@viewportai/core"`, minified, with dependencies (re2js) left
// out, must stay under LIMIT. Prints minified and gzip sizes per entry, and checks a budget per typical import set.
import { createRequire } from "node:module";
import { join } from "node:path";
import { gzipSync } from "node:zlib";

const ts = join(import.meta.dirname, "..", "ts");
const { build } = createRequire(join(ts, "package.json"))("esbuild");
// The original target was 50 KB. What it costs now and why: strict JSON Schema, JSON-only frozen tool args and the
// non-finite and depth guards (about 2 KB; the alternatives were shortening messages pinned by cross-language vectors
// or moving canonical JSON out of the main entry, which Evals, HITL and Context import), keyed markers for secret
// arguments and a redaction key that decodes in every form people paste (about 4 KB), the tool server (1 KB), and
// fail-closed secret masking plus path globs (about 1.5 KB, security fixes from the first outsider review), and
// masking of rejected calls plus strict tool-server answers (about 1 KB, the second review), and the rule that what
// a gate approves is what runs (one frozen view, revalidate, recorded substitution, withheld messages: about 1.5 KB),
// and exact views, call.mask, deferred start events and duplicate-key detection (about 2.5 KB, review 7), and
// secret-string scrubbing plus fail-closed contentSchema / propertyNames masking (about 1 KB, review 9).
// Gzipped the entry is about 22 KB. The matcher is 16 KB of it and is the place to look in a size pass.
const LIMIT = 68 * 1024;
// Budgets per typical import set (KB, minified), measured 2026-11-25 with headroom; see `sets` below.
const SET_BUDGETS = { defineTool: 37, trace: 9, matcher: 39, invariants: 46, store: 24, yaml: 24 };
const entries = [
  "index.js",
  "testing/index.js",
  "schema/index.js",
  "yaml/index.js",
  "vitest/index.js",
  "invariants/index.js",
  "store/index.js",
  "matcher/index.js",
];
const kb = (n) => `${(n / 1024).toFixed(1)} KB`;

let over = false;
for (const entry of entries) {
  const out = await build({
    entryPoints: [join(ts, "dist", entry)],
    bundle: true,
    minify: true,
    format: "esm",
    write: false,
    external: ["re2js", "yaml", "vitest"],
    logLevel: "silent",
  });
  const code = out.outputFiles[0].contents;
  console.log(`${entry.padEnd(18)} ${kb(code.length).padStart(9)} min ${kb(gzipSync(code).length).padStart(8)} gzip`);
  if (entry === "index.js" && code.length > LIMIT) over = true;
}
if (over) console.error(`the main entry is over the ${LIMIT / 1024} KB budget`);

// What consumers actually pay: the package is `sideEffects: false` ESM, so a bundler keeps only what an app imports.
// Each typical import set has its own budget (KB, minified), set from measurement with some headroom.
const sets = [
  { name: "defineTool", from: "index.js", names: ["defineTool"], budget: SET_BUDGETS.defineTool },
  { name: "trace + withSink", from: "index.js", names: ["trace", "withSink"], budget: SET_BUDGETS.trace },
  { name: "compileMatcher", from: "matcher/index.js", names: ["compileMatcher"], budget: SET_BUDGETS.matcher },
  { name: "parseInvariants", from: "invariants/index.js", names: ["parseInvariants"], budget: SET_BUDGETS.invariants },
  { name: "durable store", from: "store/index.js", names: ["durableTrace", "jsonl", "readTrajectory"], budget: SET_BUDGETS.store },
  { name: "loadYaml", from: "yaml/index.js", names: ["loadYaml"], budget: SET_BUDGETS.yaml },
];
for (const set of sets) {
  const out = await build({
    stdin: {
      contents: `export { ${set.names.join(", ")} } from ${JSON.stringify(join(ts, "dist", set.from))};`,
      resolveDir: ts,
      loader: "js",
    },
    bundle: true,
    minify: true,
    format: "esm",
    write: false,
    external: ["re2js", "yaml", "vitest"],
    logLevel: "silent",
  });
  const code = out.outputFiles[0].contents;
  const fits = code.length <= set.budget * 1024;
  console.log(`import ${set.name.padEnd(18)} ${kb(code.length).padStart(9)} min (budget ${set.budget} KB)${fits ? "" : "  OVER"}`);
  if (!fits) over = true;
}
if (over) process.exit(1);
