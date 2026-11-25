// Runs every example with no API keys and checks that the Python and TypeScript twins print the same output.
// examples/ts/<name>/main.ts runs with Node's type stripping against the built package (run `make build` first);
// examples/python/<name>/main.py runs in the python/ project's environment.
import { execFileSync } from "node:child_process";
import { existsSync, readdirSync } from "node:fs";
import { join } from "node:path";

const root = join(import.meta.dirname, "..");
const env = { ...process.env };
for (const key of Object.keys(env)) if (/API_KEY|TOKEN|SECRET/i.test(key)) delete env[key];

const run = (cmd, args, cwd) => execFileSync(cmd, args, { cwd, env, encoding: "utf8", stdio: ["ignore", "pipe", "inherit"] });
const outputs = new Map();
let failed = 0;

for (const name of readdirSync(join(root, "examples/ts")).sort()) {
  const file = join(root, "examples/ts", name, "main.ts");
  if (!existsSync(file)) continue;
  try {
    outputs.set(`ts:${name.replaceAll("-", "_")}`, run("node", ["--experimental-strip-types", "--no-warnings", file], root));
    console.log(`ok  ts/${name}`);
  } catch {
    failed++;
    console.log(`FAIL ts/${name}`);
  }
}
for (const name of readdirSync(join(root, "examples/python")).sort()) {
  const file = join(root, "examples/python", name, "main.py");
  if (!existsSync(file)) continue;
  try {
    outputs.set(`py:${name}`, run("uv", ["run", "--project", "python", "python", file], root));
    console.log(`ok  python/${name}`);
  } catch {
    failed++;
    console.log(`FAIL python/${name}`);
  }
}
for (const [key, out] of outputs) {
  if (!key.startsWith("py:")) continue;
  const twin = outputs.get(`ts:${key.slice(3)}`);
  if (twin !== undefined && twin.replace(/\btrue\b/g, "True") !== out.replace(/\btrue\b/g, "True")) {
    failed++;
    console.log(`DIFF ${key.slice(3)}: Python and TypeScript print different output\n--- python\n${out}--- ts\n${twin}`);
  }
}
if (failed > 0) {
  console.error(`${failed} example check(s) failed`);
  process.exit(1);
}
