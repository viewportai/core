# Viewport Core

**Status: In development.** Not yet published to npm or PyPI.

The small shared runtime under [Viewport Evals](https://github.com/viewportai/evals),
[HITL](https://github.com/viewportai/hitl) and [Context](https://github.com/viewportai/context). One vocabulary, two
native languages: Python (`viewport-core`, import `viewportai.core`) and TypeScript (`@viewportai/core`), proven to
agree by 600+ shared conformance vectors.

- **Trajectory**: the typed record of an agent run (model calls, tool calls, approvals, skill loads), as JSON Schema,
  pydantic models and TypeScript types.
- **Matcher**: one value-matching language for eval expectations and policy conditions. Tri-state results,
  RE2 regex, globs, JSONPath, JSON Schema, judges, and load errors with a line, a column and a did-you-mean.
- **Tools and middlewares**: a stack-neutral `Tool`, middlewares that compose in any order, recording built in.
- **Ambient sink**: events emitted anywhere inside `trace()` land in one trajectory, across packages, with zero config.
- **Deterministic by default**: injectable clocks and ids, fakes for both, canonical JSON and RFC 8785 digests.

## 30-second quickstart

```sh
pip install viewport-core        # or: uv add viewport-core
npm install @viewportai/core     # or: pnpm add @viewportai/core
```

```python
import asyncio

from viewportai.core import match, tool, trace


@tool
async def issue_refund(order_id: str, amount: float) -> dict[str, str]:
    """Refund an order."""
    return {"refund_id": f"R-{order_id[2:]}"}


async def main() -> None:
    async with trace() as t:
        await issue_refund("A-1001", 42.5)

    assert match({"tool_name": "issue_refund", "args": {"amount": {"lte": 100}}}, t.trajectory.tool_calls()[0])


asyncio.run(main())
```

```ts
import { defineTool, match, toolCalls, trace } from "@viewportai/core";

const issueRefund = defineTool({
  name: "issue_refund",
  description: "Refund an order.",
  input_schema: {
    type: "object",
    properties: { order_id: { type: "string" }, amount: { type: "number" } },
    required: ["order_id", "amount"],
  },
  execute: async ({ order_id }) => ({ refund_id: `R-${order_id.slice(2)}` }), // args typed from input_schema
});

const { trajectory } = await trace(() => issueRefund.execute({ order_id: "A-1001", amount: 42.5 }));

console.log(match({ tool_name: "issue_refund", args: { amount: { lte: 100 } } }, toolCalls(trajectory)[0]).passed); // true
```

## The Matcher in one screen

A matcher is plain data, so YAML, JSON, Python and TypeScript share one document. Literals match by deep equality,
objects of field names are partial patterns, objects of operators apply every operator.

```python
from viewportai.core import compile_matcher

refund_ok = compile_matcher({
    "tool_name": {"glob": "issue_*"},
    "args": {"amount": {"lte": 100}, "currency": {"any_of": ["USD", "EUR"]}, "note": {"exists": False}},
})

assert refund_ok.match({"tool_name": "issue_refund", "args": {"amount": 42.5, "currency": "USD"}})

wrong_type = refund_ok.match({"tool_name": "issue_refund", "args": {"amount": "42.5", "currency": "USD"}})
assert wrong_type.status == "unknown"  # a string where a number belongs cannot be decided
assert wrong_type.message == 'args.amount: expected a number, got "42.5" (undecidable)'

wrong_currency = refund_ok.match({"tool_name": "issue_refund", "args": {"amount": 42.5, "currency": "GBP"}})
assert wrong_currency.status == "fail"
assert wrong_currency.message == 'args.currency: expected to match any of 2 matchers, got "GBP"'
```

Results are tri-state with Kleene logic: `pass`, `fail` or `unknown`. A policy gate that fails closed treats
`unknown` like a match for its deny rules; an eval treats it as a failure.

Operators: `equals`, `fields`, `is`, `exists`, `len`, `gt`, `gte`, `lt`, `lte`, `contains`, `not_contains`,
`icontains`, `starts_with`, `ends_with`, `regex`, `glob`, `json_schema`, `jsonpath`, `any_of`, `all_of`, `not`,
`judge`. See [the matcher concept page](docs/concepts/matcher.mdx).

## What else is inside

| | Python | TypeScript |
|---|---|---|
| Validate documents | `viewportai.core.schema.validate("trajectory/v1", data)` | `validate("trajectory/v1", data)` from `@viewportai/core/schema` |
| Strict YAML with locations | `viewportai.core.yaml.load_yaml(text, file=...)` | `loadYaml(text, { file })` from `@viewportai/core/yaml` |
| Errors | `ViewportError`, `SpecError` (file, line, column) | same |
| Ids and time | `new_id("apr")`, `UlidIds`, `SYSTEM_CLOCK` | `newId("apr")`, `UlidIds`, `systemClock` |
| Digests | `stable_json`, `canonical_json`, `jcs_digest` | `stableJson`, `canonicalJson`, `jcsDigest` |
| Test helpers | `viewportai.core.testing`: `FakeClock`, `SequentialIds`, `trajectory()`, `fake_tool` | `@viewportai/core/testing`: same names in camelCase |

Runnable examples with no API keys live in [examples/](examples). The full docs are in [docs/](docs/index.mdx).

## Development

```sh
make setup   # pnpm and uv
make check   # lint, strict types, tests with coverage, conformance in both languages, build, examples, docs
```

See [CONTRIBUTING.md](CONTRIBUTING.md). Licensed under [Apache-2.0](LICENSE).
