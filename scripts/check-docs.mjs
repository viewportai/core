// Docs gate (FOUNDATIONS 11): every Python and TypeScript block in README.md and docs/**/*.mdx runs with no API
// keys (a block whose fence says `norun` is only type-shown), no em dashes, relative links resolve, frontmatter has
// a title and a description. TS blocks run from examples/ts so `@viewportai/core` resolves to the built package.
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
console.log(`${files.length} files, ${ran} snippets ran`);
if (failed > 0) process.exit(1);
