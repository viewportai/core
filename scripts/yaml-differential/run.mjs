// TypeScript side of the YAML differential harness: our loader and parser, and the `yaml` library as an oracle.
// Usage: node run.mjs CORPUS.json OUT.json (after `make build-ts`). Writes, per case: our outcome (value or issue),
// our scalar-string tree, the library's outcome and tree, and timings for the big documents.
import { readFileSync, writeFileSync } from "node:fs";
import { createRequire } from "node:module";
import { dirname, join } from "node:path";
import { fileURLToPath } from "node:url";

process.removeAllListeners("warning"); // the yaml library warns on collection keys, which we refuse anyway
const here = dirname(fileURLToPath(import.meta.url));
const ts = join(here, "..", "..", "ts");
const require = createRequire(join(ts, "package.json"));
const { build } = require("esbuild");
const { loadYaml } = await import(join(ts, "dist", "yaml", "index.js"));
const bundled = await build({ entryPoints: [join(ts, "src", "yaml", "parse.ts")], bundle: true, write: false, format: "esm" });
const { parseYaml } = await import(`data:text/javascript;base64,${Buffer.from(bundled.outputFiles[0].text).toString("base64")}`);
const { parseAllDocuments } = await import(join(ts, "node_modules", "yaml", "dist", "index.js"));

const normalize = (t) => {
  const lf = (t.startsWith("\uFEFF") ? t.slice(1) : t).replace(/\r\n/g, "\n");
  return lf === "" || lf.endsWith("\n") ? lf : `${lf}\n`;
};

/** Our node tree with aliases expanded and every scalar as its string: what the libraries' string schemas give. */
function tree(root) {
  const walk = (n) => {
    if (n.kind === "alias") return walk(n.target); // the node the parser bound it to, in document order
    if (n.kind === "scalar") return n.value;
    if (n.kind === "seq") return n.items.map(walk);
    const out = {};
    for (let i = 0; i < n.items.length; i += 2) {
      const k = n.items[i];
      Object.defineProperty(out, k.value, { value: walk(n.items[i + 1]), enumerable: true, writable: true, configurable: true });
    }
    return out;
  };
  return root === null ? null : walk(root);
}

function oracle(text) {
  try {
    const docs = parseAllDocuments(text, {
      version: "1.2",
      schema: "failsafe",
      strict: true,
      uniqueKeys: false,
      merge: false,
      prettyErrors: false,
    });
    const list = Array.isArray(docs) ? docs : [docs];
    if (list.length !== 1) return { ok: false };
    if (list[0].errors.length > 0) return { ok: false };
    // A recursive alias builds a circular value, and some library values have no JSON form: both are refusals.
    const json = JSON.stringify(list[0].toJS({ maxAliasCount: -1 }) ?? null);
    return json === undefined ? { ok: false } : { ok: true, tree: JSON.parse(json) };
  } catch {
    return { ok: false };
  }
}

const corpus = JSON.parse(readFileSync(process.argv[2], "utf8"));
const results = [];
for (const text of corpus.cases) {
  let ours;
  try {
    const value = loadYaml(text).value;
    ours = { ok: true, value, tree: tree(parseYaml(normalize(text))) };
  } catch (e) {
    const i = e.issues?.[0];
    ours = i ? { ok: false, issue: [i.code, i.line, i.column, i.message] } : { ok: false, crash: String(e) };
  }
  results.push({ ours, lib: oracle(text) });
}
const timings = [];
for (const text of corpus.big) {
  const runs = [];
  for (let r = 0; r < 5; r++) {
    const s = performance.now();
    loadYaml(text);
    runs.push(performance.now() - s);
  }
  timings.push({ kb: text.length / 1024, ms: Math.min(...runs) });
}
const perCase = [];
for (const text of corpus.cases) {
  const s = performance.now();
  try {
    loadYaml(text);
  } catch {}
  perCase.push({ kb: Math.max(text.length, 1) / 1024, ms: performance.now() - s });
}
writeFileSync(process.argv[3], JSON.stringify({ results, timings, perCase }));
console.log(`ts: ${results.length} cases`);
