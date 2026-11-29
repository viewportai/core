# Security policy

`@viewportai/core` and `viewport-core` are the shared runtime under every Viewport package: the matcher behind HITL
policy conditions and Evals assertions, the JSON Schema interpreter that validates tool arguments, the strict YAML
loader, tools and middlewares, and canonical JSON for receipts. A flaw that lets a gate pass when it should fail is
a security issue here, even when it looks like an ordinary matching bug.

## Reporting a vulnerability

Please do not open a public issue.

Report it privately through GitHub: open the **Security** tab of
[github.com/viewportai/core](https://github.com/viewportai/core/security) and choose **Report a vulnerability**.
If you can't use GitHub, email **hello@getviewport.com** with "security" in the subject.

Include what you can: the affected version or commit, a description, steps or a proof of concept, and the impact
you see. We acknowledge reports within 3 business days and keep you updated until a fix ships. We credit
reporters in the release notes unless you prefer otherwise.

## Supported versions

Security fixes land on the latest minor release.

## Scope

In scope: a matcher or `json_schema` check that passes when it should fail or be undecidable (a fail-open in a HITL
policy condition); tool arguments that reach a middleware or the tool unvalidated, or change after a gate approved
them; regex, JSONPath, JSON Schema or YAML inputs that take super-linear time, exhaust memory or crash the process;
YAML that constructs objects, sets a prototype, expands without bound or escapes the strict schema; a JSON Schema
`$ref` that reaches the network; two different values that share a canonical JSON or JCS digest; events from one
async task or thread reaching another task's sink.

Out of scope by design: what your own judges, sinks and middlewares do with the data core hands them, and
`json_schema` / `jsonpath` reading a string value as a JSON document (documented in the matcher reference).

Known behavior: the durable store writes a segment's `input` and `output` (what the operator passes to
`durableTrace` / `durable_trace`) as given, so a pydantic secret there is stored with its real value, while event
results hold `**********`. Redact those values with the store's `redact` hook before they are written.

Known behavior: "what you approve is what runs" (DESIGN.md section 5) has documented exceptions, listed in the
CHANGELOG under "Known limits": gates between a middleware that calls `inner.execute(args)` directly and the body see
those arguments as passed (use `next(args)`), concurrent `next` calls from one middleware, and a retry from inside the
recorded call.

Known behavior: secrets echoed by a tool body or a tool server are scrubbed from the record and from thrown errors by
exact match only (6 or more characters, at a position the schema or `call.mask` marks secret). An encoded, split or
shorter secret is not found; do not return or raise secrets from tool bodies.

Known behavior: core withholds a validator message located at a secret position, and any message of a validator that
throws when the schema holds a secret, but it cannot tell when a message located elsewhere quotes a secret (an issue
at `amount` that prints the card). Do not echo other fields' values in validator messages.

Known behavior: validation errors name rejected keys verbatim (`SUPERSECRET: unknown key`), also when a schema marks
key names secret through `propertyNames`. Do not put secrets in key names. In the `json_schema` matcher operator,
`format` and `contentSchema` are annotations only (`format: email` passes `"nope"`), and a nested `$id` is ignored
(`$ref` resolves from the root). In `jsonpath`, `[*]` requires every selected node to match: a deny rule
`{"$.items[*].price": {gt: 100}}` does not fire once one item is cheap; write it with `any_of` over indexes, or match
the list with `contains`. YAML parsing is linear in size but slow in Python (a 2 MB document can take over 10 s);
bound the size of untrusted YAML where CPU time matters.