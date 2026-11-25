// Docs gate (FOUNDATIONS 11, leads-brief "Examples and docs convention"):
// - docs/**/*.mdx holds no ts/python code: it pulls regions of examples/<lang>/<name>/main.<ext> with Fumadocs
//   `<include lang="ts">../../examples/ts/<name>/main.ts#region</include>`. Every include must resolve to such an
//   example (which `make examples` runs) and name a region that exists (`// #region x` / `# region x`).
// - README.md (read on GitHub, which cannot include) may hold fenced blocks; each one runs with no API keys
//   (a fence that says `norun` is only shown). TS blocks run from examples/ts so `@viewportai/core` resolves.
// - Everywhere: no em dashes, relative links resolve, MDX frontmatter has a title and a description.
import { execFileSync } from "node:child_process";
import { existsSync, mkdirSync, readdirSync, readFileSync, rmSync, writeFileSync } from "node:fs";
import { dirname, join, relative } from "node:path";

const root = join(import.meta.dirname, "..");
const files = ["README.md"];
const walk = (dir) => {
  for (const e of readdirSync(join(root, dir), { withFileTypes: true })) {
    if (e.isDirectory()) walk(join(dir, e.name));
    else if (e.name.endsWith(".mdx") || e.name.endsWith(".md")) files.push(join(dir, e.name));
  }
};
if (existsSync(join(root, "docs"))) walk("docs");

const tmp = join(root, "examples", "ts", ".docs");
const pytmp = join(root, "python", ".docs");
rmSync(tmp, { recursive: true, force: true });
rmSync(pytmp, { recursive: true, force: true });
mkdirSync(tmp, { recursive: true });
mkdirSync(pytmp, { recursive: true });
const env = { ...process.env };
for (const key of Object.keys(env)) if (/API_KEY|TOKEN|SECRET/i.test(key)) delete env[key];

let failed = 0;
let ran = 0;
let included = 0;
const fail = (msg) => {
  failed++;
  console.log(`FAIL ${msg}`);
};

for (const file of files) {
  const text = readFileSync(join(root, file), "utf8");
  if (text.includes("—")) fail(`${file}: contains an em dash`);
  if (file.endsWith(".mdx") && !/^---\ntitle: .+\ndescription: .+\n/m.test(text)) fail(`${file}: frontmatter needs title and description`);
  for (const m of text.matchAll(/\]\((?!https?:|#|mailto:)([^)\s]+)\)/g)) {
    const target = m[1].split("#")[0];
    if (target === "") continue;
    const candidates = [join(dirname(join(root, file)), target), `${join(dirname(join(root, file)), target)}.mdx`];
    if (!candidates.some((c) => existsSync(c))) fail(`${file}: broken link ${m[1]}`);
  }
  if (file.startsWith("docs")) {
    for (const m of text.matchAll(/^```(ts|tsx|js|javascript|typescript|python|py)\b/gm))
      fail(`${file}: fenced ${m[1]} block; pull it from examples/ with <include> instead`);
    for (const m of text.matchAll(/<include\b[^>]*>([^<]+)<\/include>/g)) {
      const [target, region] = m[1].trim().split("#");
      const abs = join(dirname(join(root, file)), target);
      const rel = relative(root, abs);
      if (!/^examples\/(ts\/[a-z0-9-]+\/main\.ts|python\/[a-z0-9_]+\/main\.py)$/.test(rel)) {
        fail(`${file}: include ${m[1]} is not an example (examples/<lang>/<name>/main.<ext>)`);
        continue;
      }
      if (!existsSync(abs)) {
        fail(`${file}: include ${m[1]} does not exist`);
        continue;
      }
      included++;
      if (region === undefined) continue;
      const src = readFileSync(abs, "utf8");
      const esc = region.replace(/[.*+?^${}()|[\]\\]/g, "\\$&");
      const start = new RegExp(`^[ \\t]*(//|#)[ \\t]*#?[ \\t]*region[ \\t]+${esc}[ \\t]*$`, "m").exec(src);
      if (!start) fail(`${file}: include ${m[1]}: no region "${region}" in ${rel}`);
      else if (!/^[ \t]*(\/\/|#)[ \t]*#?[ \t]*endregion\b/m.test(src.slice(start.index)))
        fail(`${file}: include ${m[1]}: region "${region}" never ends`);
    }
    continue;
  }
  let n = 0;
  for (const m of text.matchAll(/```(python|ts)([^\n]*)\n([\s\S]*?)```/g)) {
    const [, lang, info, code] = m;
    n++;
    if (info.includes("norun")) continue;
    const name = `${relative(root, file).replace(/[^A-Za-z0-9]+/g, "_")}_${n}`;
    try {
      if (lang === "python") {
        const p = join(pytmp, `${name}.py`);
        writeFileSync(p, code);
        execFileSync("uv", ["run", "--project", "python", "python", p], { cwd: root, env, stdio: ["ignore", "pipe", "pipe"] });
      } else {
        const p = join(tmp, `${name}.ts`);
        writeFileSync(p, code);
        execFileSync("node", ["--experimental-strip-types", "--no-warnings", p], { cwd: root, env, stdio: ["ignore", "pipe", "pipe"] });
      }
      ran++;
    } catch (err) {
      fail(`${file} block ${n} (${lang}):\n${String(err.stderr ?? err).slice(0, 1500)}`);
    }
  }
}
rmSync(tmp, { recursive: true, force: true });
rmSync(pytmp, { recursive: true, force: true });
console.log(`${files.length} files, ${ran} README snippets ran, ${included} example includes resolved`);
if (failed > 0) process.exit(1);
