/**
 * Matchers as policy conditions. Results are tri-state: a condition that cannot be decided (a number where a string
 * was expected) is `unknown`, and a fail-closed gate treats `unknown` as matching its deny rules.
 */
import { compileMatcher } from "@viewportai/core";

// An allowlist keeps judges and other expensive operators out of policies.
const dangerous = compileMatcher(
  { tool_name: { glob: "shell_*" }, args: { command: { any_of: [{ regex: "rm\\s+-rf" }, { icontains: "drop table" }] } } },
  { operators: ["glob", "any_of", "regex", "icontains"], at: "rules[0].when" },
);

for (const args of [{ command: "ls -la" }, { command: "rm -rf /" }, { command: 42 }]) {
  const r = dangerous.match({ tool_name: "shell_exec", args });
  const deny = r.status !== "fail"; // fail closed: pass and unknown both deny
  console.log(JSON.stringify(args), r.status, deny ? "deny" : "allow");
}
