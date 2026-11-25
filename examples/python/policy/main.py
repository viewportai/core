"""Matchers as policy conditions. Results are tri-state: a condition that cannot be decided (a number where a string
was expected) is `unknown`, and a fail-closed gate treats `unknown` as matching its deny rules."""

import json

from viewportai.core import compile_matcher

# An allowlist keeps judges and other expensive operators out of policies.
dangerous = compile_matcher(
    {
        "tool_name": {"glob": "shell_*"},
        "args": {"command": {"any_of": [{"regex": "rm\\s+-rf"}, {"icontains": "drop table"}]}},
    },
    operators=["glob", "any_of", "regex", "icontains"],
    at="rules[0].when",
)

for args in [{"command": "ls -la"}, {"command": "rm -rf /"}, {"command": 42}]:
    r = dangerous.match({"tool_name": "shell_exec", "args": args})
    deny = r.status != "fail"  # fail closed: pass and unknown both deny
    print(json.dumps(args, separators=(",", ":")), r.status, "deny" if deny else "allow")
