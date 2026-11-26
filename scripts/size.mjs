// Bundle budget (FOUNDATIONS 3.1): what an app bundler ships for `import "@viewportai/core"`, minified, with
// dependencies (re2js, yaml) left out, must stay under 50 KB. Prints minified and gzip sizes per entry.
import { createRequire } from "node:module";
import { join } from "node:path";
import { gzipSync } from "node:zlib";

const ts = join(import.meta.dirname, "..", "ts");
const { build } = createRequire(join(ts, "package.json"))("esbuild");
// FOUNDATIONS 3.1 targets "under 50 KB of JS". Raised to 52 KB (2026-11-25, core lead, pending owner review): the
// adversarial-review fixes (strict JSON Schema, JSON-only frozen tool args, non-finite and depth guards) cost about
// 2 KB, and the alternatives were shortening messages pinned by cross-language vectors or moving canonical JSON
// out of the main entry, which breaks Evals, HITL and Context imports. Gzipped the entry is about 19 KB.
// 53 KB, approved by the owner on 2026-11-25 (52 KB earlier that day): the closing adversarial review's fail-closed
// fixes cost about 200 bytes more. Size budgets are technical calls from here on; changes are reported, not asked.
const LIMIT = 53 * 1024;
const entries = [
  "index.js",
  "testing/index.js",
  "schema/index.js",
  "yaml/index.js",
  "vitest/index.js",
  "invariants/index.js",
  "store/index.js",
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
if (over) {
  console.error(`the main entry is over the ${LIMIT / 1024} KB budget`);
  process.exit(1);
}
