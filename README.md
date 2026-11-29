# Viewport Core

[![ci](https://github.com/viewportai/core/actions/workflows/ci.yml/badge.svg)](https://github.com/viewportai/core/actions/workflows/ci.yml)

The shared runtime under every Viewport package, in Python and TypeScript: one YAML parser, one matcher language, tools
that record themselves, a deterministic clock and a single redaction key, with a shared conformance suite that holds
both languages to the same results. For people writing agent tooling, adapters, gates or eval runners.

## What it does

Most users meet core through [Evals](https://github.com/viewportai/evals), [HITL](https://github.com/viewportai/hitl)
or [Context](https://github.com/viewportai/context). Used directly, it gives you the pieces they are made of. This
program loads a YAML expectation, calls a tool that takes a card token, lets a tool server answer instead of running
the tool, records the call under a fake clock and checks it:

```ts
import { compileMatcher, defineTool, type SpecError, stableJson, toolCalls, trace, withToolServer } from "@viewportai/core";
import { FakeClock, SequentialIds } from "@viewportai/core/testing";
import { loadYaml } from "@viewportai/core/yaml";

// A fixed demo key so the marker below is reproducible; real deployments use `openssl rand -hex 32`.
process.env.VIEWPORT_REDACT_KEY = "000102030405060708090a0b0c0d0e0f101112131415161718191a1b1c1d1e1f";

const chargeCard = defineTool({
  name: "charge_card",
  description: "Charge a card.",
  input_schema: {
    type: "object",
    properties: { amount: { type: "number" }, card_token: { type: "string", writeOnly: true } },
    required: ["amount", "card_token"],
  },
  execute: async () => {
    throw new Error("never runs: the tool server answers");
  },
});

// One parser, written line for line in both languages: the same YAML loads to the same value everywhere.
const expected = compileMatcher(loadYaml("tool_name: charge_card\nargs: { amount: { lte: 100 } }\n").value);

// The tool server answers where the tool body would run; Evals replays recorded results this way.
const replay = () => ({ result: { charge_id: "ch_1" } });
const { trajectory } = await trace(
  () => withToolServer(replay, () => chargeCard.execute({ amount: 42.5, card_token: "tok_4242" }), { warn: false }),
  { clock: new FakeClock(), ids: new SequentialIds() },
);

const call = toolCalls(trajectory)[0];
console.log(call?.id, call?.started_at);
console.log(stableJson(call?.args)); // the server got "tok_4242"; the recording holds a marker
console.log(stableJson(call?.result), stableJson(call?.attributes));
console.log(expected.match(call).status); // pass

try {
  loadYaml("args:\n  amount: 1\n  amount: 2\n", { file: "case.yaml" });
} catch (err) {
  console.log((err as SpecError).message);
}
```

```python
import asyncio
import os

from pydantic import SecretStr

from viewportai.core import SpecError, compile_matcher, stable_json, tool, tool_server, trace
from viewportai.core.testing import FakeClock, SequentialIds
from viewportai.core.yaml import load_yaml

# A fixed demo key so the marker below is reproducible; real deployments use `openssl rand -hex 32`.
os.environ["VIEWPORT_REDACT_KEY"] = "000102030405060708090a0b0c0d0e0f101112131415161718191a1b1c1d1e1f"


@tool
async def charge_card(amount: float, card_token: SecretStr) -> dict[str, str]:
    """Charge a card."""
    raise RuntimeError("never runs: the tool server answers")


# One parser, written line for line in both languages: the same YAML loads to the same value everywhere.
expected = compile_matcher(load_yaml("tool_name: charge_card\nargs: { amount: { lte: 100 } }\n").value)


# The tool server answers where the tool body would run; Evals replays recorded results this way.
def replay(call: object) -> dict[str, object]:
    return {"result": {"charge_id": "ch_1"}}


async def main() -> None:
    async with trace(clock=FakeClock(), ids=SequentialIds()) as t:
        with tool_server(replay, warn=False):
            await charge_card(42.5, "tok_4242")

    call = t.trajectory.tool_calls()[0]
    print(call.id, call.started_at)
    print(stable_json(call.args))  # the server got "tok_4242"; the recording holds a marker
    print(stable_json(call.result), stable_json(call.attributes))
    print(expected.match(call).status)  # pass

    try:
        load_yaml("args:\n  amount: 1\n  amount: 2\n", file="case.yaml")
    except SpecError as err:
        print(err)


asyncio.run(main())
```

Both print the same lines, byte for byte. This is the [runtime-tour](examples/ts/runtime-tour) example, and
`make examples` fails if the TypeScript and Python version of any example print different output:

```text
evt_1 2026-01-01T00:00:00.000Z
{"amount":42.5,"card_token":"[redacted hmac:b6c02ec2b0f4]"}
{"charge_id":"ch_1"} {"viewport.tool.served":true}
pass
case.yaml is invalid (1 issue)
  case.yaml:3:3 args.amount: duplicate key "amount" (first at line 2)
```

What each line shows:

- **One YAML subset parser.** Written line for line in TypeScript and Python with no YAML library at runtime, so a
  document never loads in one language and fails in the other. Linear time, nesting capped at 256, and every value
  keeps its line and column, so errors point at `case.yaml:3:3`.
- **The matcher.** One value-matching language for eval expectations and policy conditions, as plain data that YAML,
  JSON, Python and TypeScript share. Results are tri-state (`pass`, `fail`, `unknown`), regex is RE2, and load errors
  come with a did-you-mean. A `glob` with a `/` matches the lexically normalized path with segment-bound `*`, so
  `/tmp/**` never admits `/tmp/../etc/passwd`, and a non-absolute value against an absolute pattern is `unknown`.
  22 operators: [matcher concept page](docs/concepts/matcher.mdx).
- **Recording.** A tool built with `defineTool` / `@tool` validates its arguments against its input schema and
  records a `tool_call` event into whatever `trace()` scope is active, across packages, with zero config.
- **What you approve is what runs.** Arguments are validated into one frozen JSON view. Gates approve that view,
  the trajectory records it, and the tool body runs on a fresh parse of it on every attempt. Arguments a middleware
  substitutes through `next(args)` are validated the same way and recorded as what ran.
- **Clock and ids.** `FakeClock` and `SequentialIds` make the recorded ids and timestamps stable, so trajectories
  can be compared in tests.
- **The redaction key.** An argument marked `writeOnly` (pydantic `SecretStr` emits it) reaches middleware and the
  tool with its real value, but the recording holds only an HMAC marker. One key, `VIEWPORT_REDACT_KEY`, is shared
  by every package, so HITL shows approvers the same marker the trajectory holds. Set it in every process: without
  it each process uses its own random key and markers do not line up across processes. Masking fails closed: a
  schema it cannot fully analyze masks the whole argument.
- **The tool server.** `withToolServer` / `tool_server` answers calls where the tool body would run: after
  validation and inside every middleware, so gates still decide first. Evals replays recorded results this way.

## Install

```sh
npm install @viewportai/core        # or: pnpm add @viewportai/core
pip install viewport-core           # or: uv add viewport-core
```

The TypeScript package needs Node 22.3 or later. The Python package needs Python 3.11 or later.

Run a TypeScript file with `npx tsx example.mts` (or `node example.mts` on Node 22.18 or later, which strips types
itself). Use `.mts`, or set `"type": "module"` in your `package.json`, because the packages are ESM only.

### From source

To run the examples below or work on core itself, clone the repo. Building from source needs Node 22.18 or later with
corepack (the build tooling requires it, and older Node ships a corepack that cannot verify current pnpm releases),
Python 3.11+ and [uv](https://docs.astral.sh/uv/). On Node 25 and later, corepack is no longer bundled: run
`npm install -g corepack` (or `npm install -g pnpm`; `make` uses whichever it finds) first.

```sh
git clone https://github.com/viewportai/core.git
cd core && make setup dist
```

pnpm may print "Ignored build scripts: esbuild"; that is expected and needs no action.

The packages under `examples/` depend on `@viewportai/core` with `workspace:*`, which links this checkout. To copy an
example out of the repo, change that to `^0.1.0`.

## Getting started in 5 minutes

From a source clone (`core/`, where the block above leaves you), with no API keys:

```sh
node --experimental-strip-types examples/ts/runtime-tour/main.ts
uv run --project python python examples/python/runtime_tour/main.py
make examples   # every example in both languages, checking each pair prints the same output
```

Node may print an `ExperimentalWarning` about type stripping; that is expected (newer Node versions strip types by
default and accept the flag). Every example folder linked below runs the same way. Then try a change: in
`examples/ts/runtime-tour/main.ts` or `examples/python/runtime_tour/main.py`, change `lte: 100` to `lte: 10`, and
the fourth line prints `fail`.

## Use cases

- **Assert on what an agent did, not what it said.** Record a scripted tool-use loop with `trace()`, then check
  which tools ran, in what order, with what arguments, and whether the run fit its token and latency budget (the
  last line it prints is a budget breach, on purpose).
  [agent-run](examples/ts/agent-run) ([Python](examples/python/agent_run))
- **Gate side effects with middleware.** A middleware refuses charges over a limit before the provider sees them, and
  a scripted fake tool proves it. [tools-testing](examples/ts/tools-testing) ([Python](examples/python/tools_testing)),
  [policy](examples/ts/policy) ([Python](examples/python/policy))
- **Tamper-evident receipts.** Canonical JSON and RFC 8785 digests chain one receipt to the next, so editing any
  receipt breaks every digest after it. [receipts](examples/ts/receipts) ([Python](examples/python/receipts))
- **A run that survives a crash.** The durable store writes one segment per process; a run killed mid-step and
  recovered elsewhere reads back as one trajectory with no duplicates. [durable-run](examples/ts/durable-run)
  ([Python](examples/python/durable_run))
- **Authoring errors people can fix.** YAML documents validated against core's schemas fail with a file, a line, a
  column and a did-you-mean. [yaml-validation](examples/ts/yaml-validation)
  ([Python](examples/python/yaml_validation)), [invariants](examples/ts/invariants)
  ([Python](examples/python/invariants))

To bring a new agent framework in, [writing-an-adapter](examples/ts/writing-an-adapter)
([Python](examples/python/writing_an_adapter)) maps its events onto a trajectory.

## How it fits with Viewport

Viewport is a set of small open-source packages for building agents that act. Evals, HITL, Context and Console build
on core: Evals reads case files through core's YAML parser, compiles expectations with the matcher and replays tools
through the tool server; HITL evaluates policy conditions with the matcher, masks secrets with the shared redaction
key and digests receipts with JCS; Context binds core tools and records its loads as core trajectory events; Console
reads core's durable store.

| Package | What it is |
|---|---|
| **core** | This package: schemas, the matcher, YAML, tools and middleware, recording, the event sink |
| [evals](https://github.com/viewportai/evals) | Declarative evals for agent trajectories, with replay fixtures and CI gates |
| [hitl](https://github.com/viewportai/hitl) | Human approval and policy gates before an agent's side effects |
| [context](https://github.com/viewportai/context) | Progressive skill loading, per-skill tool binding, token budgets |
| [daemon](https://github.com/viewportai/daemon) | Run and supervise coding agents on your own machines |
| [relay](https://github.com/viewportai/relay) | Connect daemons on many machines to one place over WebSockets |
| [console](https://github.com/viewportai/console) | A local, self-hostable control plane for daemons, approvals and eval runs |

## Docs

[docs.getviewport.com/core](https://docs.getviewport.com/core) covers concepts, guides and the API reference. The same
pages live in [docs/](docs/index.mdx), and every code sample in them is included from a tested example. The design and
its decisions are in [DESIGN.md](DESIGN.md).

## Status

v0.1.0, released 2026-11-29 on npm and PyPI; see CHANGELOG for known limits.

| Area | Status |
|---|---|
| Schemas (trajectory, matcher, range, budget, tool, invariant) with generated TS types and pydantic models | Built |
| Matcher with its own JSON Schema interpreter, RE2 regex, JSONPath subset (TypeScript and Python) | Built |
| YAML subset parser; document validation with located errors (ajv in TS, `jsonschema` in Python) | Built |
| Tools, middleware, recording, `trace()`, ambient sink, tool server, secret redaction | Built |
| Clocks, ids, canonical JSON and JCS digests, testing helpers | Built |
| Durable store, stitching, crash-conformance harness | Built |
| Cross-language conformance suite (known differences listed in [CHANGELOG.md](CHANGELOG.md)) | Built |
| Tool annotations aligned with MCP, a language-neutral spec artifact, dev releases | Planned |

## License

Apache-2.0. See [LICENSE](LICENSE).
