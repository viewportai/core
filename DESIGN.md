# Viewport Core: design

Status: v0.1.0 built in TypeScript and Python, released 2026-11-29. This document is the design and its decision record: the
numbered sections describe the system as built, "Design decisions" and the later sections explain the choices that
are not obvious, and the [decision log](#decision-log) at the end records what changed while building it and why.

Core is the small shared runtime under Viewport Evals, HITL, Context and Console. Its users are mostly those packages,
plus power users writing adapters, middlewares and custom assertions. It must be stable early, boring in the
best way, and identical in behavior across Python and TypeScript.

## 1. Quickstart

### TypeScript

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

match({ tool_name: "issue_refund", args: { amount: { lte: 100 } } }, toolCalls(trajectory)[0]).passed; // true
```

### Python

```python
from viewportai.core import match, tool, trace

@tool
async def issue_refund(order_id: str, amount: float) -> dict[str, str]:
    """Refund an order."""
    return {"refund_id": f"R-{order_id[2:]}"}

async with trace() as t:
    await issue_refund("A-1001", 42.5)

assert match({"tool_name": "issue_refund", "args": {"amount": {"lte": 100}}}, t.trajectory.tool_calls()[0])
```

## 2. Public API (stable from v0.1)

| Concept | TypeScript | Python |
|---|---|---|
| Trajectory and events | `Trajectory`, `Event` union, `AgentEvent`, `ModelCallEvent`, `ToolCallEvent`, `ApprovalEvent`, `SkillLoadEvent`, `HandoffEvent`, `MessageEvent`, `Usage`, `ErrorInfo` (generated interfaces) | same names, pydantic v2 models (generated), `extra="allow"`, plus `UnknownEvent` |
| Reading trajectories | `toolCalls(trj, name?)`, `modelCalls(trj)`, `eventsOf(trj, type)`, `summarize(trj)` | `trj.tool_calls(name=None)`... as methods: `trj.tool_calls()`, `trj.model_calls()`, `trj.events_of(type)`, `summarize(trj)` |
| Parse and validate | `@viewportai/core/schema`: `parse(id, value, { source })`, `validate(id, value)`, `schemas`, `validators` | `viewportai.core.schema`: `parse(id, value, source=)`, `validate(id, value)`, `SCHEMAS`, `VALIDATORS` |
| Package validators | `defineValidator({ id, schema, check })` (ajv standalone function) | `define_validator(schema, registry=)` (`jsonschema`) |
| Matcher | `match(spec, value)`, `matchAsync(spec, value, { judge })`, `compileMatcher(spec, { at, operators, file })` -> `CompiledMatcher { match, matchAsync, usesJudge }` | `match`, `amatch(spec, value, judge=)`, `compile_matcher(spec, at=, operators=, file=)` -> `CompiledMatcher { match, amatch, uses_judge }` |
| Match outcome | `MatchResult { status, passed, failures, message }`, `status` is `pass` / `fail` / `unknown` (Kleene) | `MatchResult(status, failures)`, `passed`, truthy only when `pass`, `message` / `repr` for plain `assert` |
| Judge hook | `Judge = (req: JudgeRequest) => Promise<JudgeVerdict>`; `JudgeVerdict { passed, score?, reason? }` | `Judge = Callable[[JudgeRequest], Awaitable[JudgeVerdict]]` |
| Range, Budget, durations | `inRange`, `formatRange`, `checkBudget(budget, summary)`, `parseDuration`, `formatDuration` | `in_range`, `format_range`, `check_budget`, `parse_duration`, `format_duration` |
| JSONPath subset | `queryPath(value, path)`, `queryPathNodes`, `parsePath` | `query_path`, `query_path_nodes`, `parse_path` |
| YAML | `@viewportai/core/yaml`: `loadYaml(text, { file })` -> `YamlDocument { value, file, locate(path) }` | `viewportai.core.yaml`: `load_yaml(text, file=)` |
| Errors | `ViewportError`, `SpecError`, `SpecIssue` | same |
| Ids, time | `newId(prefix)`, `UlidIds`, `IdGenerator`, `Clock`, `systemClock`, `isoTimestamp` | `new_id`, `UlidIds`, `IdGenerator`, `Clock`, `SYSTEM_CLOCK`, `iso_timestamp` |
| Canonical JSON | `canonicalJson(value)`, `canonicalDigest(value, prev)`, `jcs(value)`, `jcsDigest(value)`, `stableJson(value, { indent })` | `canonical_json`, `canonical_digest`, `jcs`, `jcs_digest`, `stable_json(value, indent=)` |
| Tools | `Tool`, `ToolContext { callId, signal, sink, attributes }`, `ToolMiddleware`, `defineTool`, `wrapTool`, `compose`, `toolMiddleware` | `Tool`, `ToolContext(call_id, sink, attributes)`, `ToolMiddleware`, `@tool`, `wrap_tool`, `compose`, `tool_middleware` |
| Sink | `Sink { emit, start?, flush? }` or a function; `emit`, `withSink`, `span`, `trace`, `currentClock`, `currentIds` | same; `with_sink` is a context manager |
| Recorder | `TrajectoryRecorder` | `TrajectoryRecorder` |
| Shared semantics | `deepEqual`, `foldCase`, `formatNumber`, `formatValue`, `formatPath` | `deep_equal`, `fold_case`, `format_number`, `format_value`, `format_path` |
| Test helpers | `@viewportai/core/testing`: `FakeClock`, `SequentialIds`, `trajectory()` builder, `fakeTool`, `collect()`, `normalize()`; `@viewportai/core/vitest`: `toMatchSpec` | `viewportai.core.testing`: same names |

Sync vs async. Matching is pure CPU work unless a `judge` operator is present, so `match` is sync in both
languages; `matchAsync` / `amatch` run judges. `compileMatcher` reports `usesJudge`, and the sync `match` raises
`ViewportError("core.matcher_async")` up front for such specs. Tools are async in both languages.

Tool recording is built in. A tool made with `defineTool` / `@tool` (or wrapped with `wrapTool`) emits one
`tool_call` span per call whenever a sink is in scope, and costs one context lookup otherwise. `wrapTool(tool,
...middlewares)` applies middlewares inside that span, so a HITL gate that denies a call still leaves a recorded
`tool_call` with an error, and the `approval` event it emits gets `parent_id` = the tool call id. Recording is never
duplicated by stacking wrappers. Python `@tool` keeps the function callable with its own signature
(`await issue_refund("A-1001", 42.5)`); `.execute(args, ctx)` is the form adapters use.

## 3. Matcher language (`matcher/v1`)

A matcher is plain data, so YAML and inline code are the same document.

- Literal (string, number, boolean, null): deep equality.
- Array: the value is an array of the same length, matched element by element.
- Object whose keys are all operators: every operator must pass.
- Object with no operator keys: a partial field pattern. Listed keys must match, extra keys are allowed. A
  missing key fails unless its matcher accepts a missing value (`{ exists: false }`, or `not`, `any_of` around it).
- Object that mixes operators and field names: a load error. Each non-operator key that is close to an operator
  gets a did-you-mean (`contans` -> `contains`). To match a field whose name is an operator (`type`, `path`),
  use `{ fields: { type: "refund" } }`.

Operators:

| Operator | Operand | Passes when |
|---|---|---|
| `equals` | any JSON | deep equal (exact, not partial) |
| `fields` | object of matchers | the value is an object and each listed field matches (explicit partial pattern) |
| `is` | `string` `number` `integer` `boolean` `object` `array` `null` | JSON type; `integer` is finite with no fraction |
| `exists` | boolean | `true`: present (null is present). `false`: missing |
| `len` | Range | string (code points), array, or object (key count) |
| `gt` `gte` `lt` `lte` | number | number value (booleans are not numbers) |
| `contains` | matcher | string value: operand is a string and a substring. Array value: some element matches |
| `not_contains` | matcher | string or array value that does not `contains` |
| `icontains` | string | string value contains the operand under core's simple case folding |
| `starts_with`, `ends_with` | string | string value |
| `regex` | `pattern` or `{ pattern, flags }` (`i`, `m`, `s`) | RE2 search (unanchored) on a string value |
| `glob` | string | anchored glob on a string value: `*` any run, `?` one code point, `[a-z]` / `[!a-z]` classes, `\\` escapes; a pattern with `/` matches the lexically normalized path and is `unknown` on traversal above the root (see the decision log) |
| `json_schema` | JSON Schema 2020-12 object (core's interpreter subset) | value validates. A string value is parsed as JSON first; invalid JSON is `unknown` |
| `jsonpath` | `{ "<jsonpath>": matcher }` | every node the path selects matches; nothing selected means the value is missing |
| `any_of`, `all_of` | non-empty list of matchers | some / every matcher passes |
| `not` | matcher | the matcher fails |
| `judge` | `{ rubric, threshold?, judge?, options? }` | the configured Judge passes it (`score >= threshold` when both exist) |

Results are tri-state with Kleene logic (from the HITL design). `unknown` means the question
could not be answered: a typed operator met the wrong JSON type (`gt` on a string, `fields` on an array, `regex`
on a number) or a JSON-in-string value did not parse. A missing value is always `fail`, never `unknown`. AND
(operator objects, field patterns, arrays, `all_of`): fail beats unknown beats pass. OR (`any_of`, `contains` over
arrays): pass beats unknown beats fail. `not` swaps pass and fail and keeps unknown. `passed` is true only for
`pass`. Security consumers (HITL) treat `unknown` as matching deny and ask rules and not matching allow rules.
`compileMatcher(spec, { operators })` is an allowlist: any other operator is a load error (`operator_not_allowed`).

The old operator names (`type`, `path`, `length`, `schema`) were renamed before v0.1 because they collide
with common tool-argument names. Used as field-pattern keys with an operator-shaped value they are a load error
(`suspicious_key`) with a did-you-mean, and so is any field-pattern key one edit away from an operator of five or
more letters (`contans`). To match such a field, use `fields`.

String operators never stringify non-strings (a number never "contains" "42"); that keeps Python and JS
identical without depending on number or JSON printing.

Load-time checks (`compileMatcher`): unknown or mixed keys with did-you-mean, operand types, invalid RE2
patterns and flags, invalid globs, invalid JSONPath, invalid or unsupported `json_schema` keywords, integral
numbers beyond +/-(2^53-1), empty `any_of`/`all_of`, Range `min <= max`, `judge.threshold` in [0, 1], the
operator allowlist. Issue paths are relative to `at` (e.g. `expect.output`).

`MatchFailure { path, status, operator, message }`. `path` is the concrete location inside the value
(`items[2].id`, `["odd key"]`, `""` for the root), `operator` is the operator that failed (`equals` for a literal,
`exists` for a missing field, `fields` / `array` for shape mismatches). Messages are byte-identical across
languages: they use `formatValue` (JSON with sorted keys, ECMAScript number printing, truncated by code points).

## 4. Schemas and types

- `spec/schemas/<path>/v1.json`, `$id` `https://getviewport.com/schemas/<path>/v1.json`: `trajectory`, `matcher`,
  `range`, `budget`, `tool`. Shipped in both packages (`@viewportai/core/schemas/*`, `importlib.resources`).
- Authored documents (`matcher`, `range`, `budget`, `tool` descriptor) are strict (`additionalProperties: false`).
  Machine records (`trajectory`, events, `usage`, `ErrorInfo`) are open: extra fields validate and survive a round
  trip. Unknown event types validate as `{ type: string }` and are preserved.
- Unions are written as type-dispatched `if/then/else` (and event `type` dispatch), never `anyOf`/`oneOf`, so ajv and
  `jsonschema` report the same leaf errors and issue lists can be compared by conformance.
- Codegen: `scripts/codegen.mjs` reads the schemas and writes (1) TS interfaces, (2) pydantic v2 models, (3) ajv
  standalone ESM validators, (4) case-fold tables for both languages. All output is committed; CI regenerates and
  fails on diff. Why our own codegen instead of `json-schema-to-ts` + `datamodel-code-generator`: one generator
  gives identical names and docs in both languages, understands our event dispatch (TS discriminated union, pydantic
  callable discriminator with an `UnknownEvent` arm), and keeps open records open (`extra="allow"`). The schemas
  use a small, documented subset that the generator supports and rejects anything else. Matcher types are
  hand-written (recursive), pinned by vectors.
- Validators: ajv standalone in TS (no runtime code generation; edge safe), `jsonschema` in Python. Raw errors
  are normalized to `SpecIssue { path, code, message, suggestion?, file?, line?, column? }` by the same rules in
  both languages (one issue per unknown key, `required` points at the missing key, `if` wrapper errors dropped).
- The `json_schema` matcher operator validates user schemas at runtime with core's own small JSON Schema 2020-12
  interpreter (`jsonschema.ts`, `_jsonschema.py`, line-for-line twins): no `new Function`, so it runs on Workers
  and Edge, and both languages accept, reject and explain identically (RE2 patterns, code point lengths, core's
  deep equality). Formats are annotations only. Only local `$ref` is resolved. Unsupported keywords
  (`unevaluated*`, `$dynamicRef`, `$recursiveRef`) are load errors.

## 5. What you approve is what runs

One rule governs tool arguments in both languages, so there is never a second copy of the arguments that a gate,
the trajectory or the tool body could see differently:

1. A call's arguments are validated into one **view**: frozen, canonical JSON (a pydantic model's dump with its
   secrets revealed and sets in canonical order; a JSON Schema tool's validated copy; a Standard Schema validator's
   JSON output). The view must be exact: integers within +/-(2^53 - 1) and well-formed Unicode text, and numbers in
   canonical form (-0 as 0, an integral float as an integer), so its JCS digest never confuses two different
   arguments and two arguments with one digest reach the body as one value.
2. Gates (middlewares) see the view, a tool server is asked with it, and the trajectory records it, masked.
3. The tool body runs only on a **fresh parse of the view**, on every attempt, so a body that mutates its arguments
   cannot change what a retry runs with.
4. Validation must be idempotent on the view: parsing it again must give the same view, else the call is refused
   with `core.tool_args_unstable`. Argument models whose dump cannot round-trip (an excluded field, a field or model
   serializer at any depth, a computed field, a one-sided alias) are refused when the tool is defined
   (`core.tool_schema_invalid`), and a pydantic
   secret core cannot reveal would reach the gate as `**********` (two cards would look alike), so it is refused.
5. `call.revalidate(args)` turns other arguments into a view the same way, and `next(view)` (or any `next(args)`)
   validates the substitute, passes it inward as the call's view, and records it as the arguments that ran, with
   `viewport.args.requested_digest` (the JCS digest of the requested arguments as recorded) and
   `viewport.args.substituted_by` (the middleware's name). Unvalidated arguments never run. What is recorded is the
   attempt that last reached the tool body or tool server: a substitution that failed before it, after which the
   middleware fell back to `next()`, is not recorded as what ran.
   Arguments a plain middleware changed without `next` are recorded as what ran, `substituted_by` "unrecorded
   middleware". Exceptions are listed in the CHANGELOG under "Known limits" and pointed to from SECURITY.md: gates
   between such a middleware and the body see its arguments as passed, concurrent `next` calls, and a retry from
   inside the recorded call.
6. `call.mask(jsonpaths)` marks parts of a call's arguments secret at call time (a policy's secrets), unioned with
   the schema's positions (`writeOnly`, `x-viewport-secret: true`, `format: "password"`) and applied to the requested
   and run arguments and to errors that touch them. The start event waits until the call reaches its body, so a
   middleware calls it before `next()`.
7. Masking fails closed: anything the walker does not positively resolve masks the whole value at that position (a
   secret or any `$ref` under `contentSchema` or `propertyNames`, a `$ref` in an unknown keyword). The call's secret
   strings (6 or more characters at a masked position) are also scrubbed, by exact match, from recorded and thrown
   errors, middleware errors and recorded string results.
8. Masking reads the validator's own private copy of the schema. A validator message located at a masked position
   is withheld, and so is the message of a validator that throws when the schema holds a secret. A message located
   elsewhere that quotes a secret is not detected (SECURITY.md).

Microtask order: a JSON Schema tool validates synchronously, with no promise between the call and its body, so
parallel calls start their bodies in call order, in the same tick, like a tool with no validation. A Standard Schema
validator may be async, so its body starts at least one microtask later; hosts must not rely on state a tool body
changes before its first `await`.

In Python, a plain-def tool runs synchronously in place under a running loop unless a middleware on it is declared
`tool_middleware(loop_bound=True)` (an approval wait); `execute_sync(tool, args)` is the bridge for hosts that drive
sync agents from async code.

## 5b. Ambient sink and recording

- One context-local scope: `{ sinks, parentId }`. Python: a `ContextVar`. Node: `AsyncLocalStorage` stored on
  `globalThis[Symbol.for("viewportai.sink")]` so duplicate copies of core share it, obtained through
  `process.getBuiltinModule("node:async_hooks")` or `globalThis.AsyncLocalStorage` (Workers, Edge). Without either,
  a synchronous stack fallback is used and documented.
- `emit(event, { sink })`: an explicit sink replaces the ambient chain. Otherwise the event goes to every sink in
  scope, innermost first, so an Evals `trace()` around a HITL-gated tool sees the HITL `approval` events. If the event
  has no `parent_id` and a span is open, the span id is filled in. A throwing sink never stops the other sinks from
  seeing the event; the first error is then raised to the emitter. The one exception is the closing event of a span
  or tool call that succeeded: a sink failure there is reported (Python `logging` on `viewportai.core`, TS
  `reportError` or `console.error`) instead of raised, so a failing sink never turns a completed side effect into an
  error a caller would retry.
- `span(event, fn)`: assigns `id` and `started_at`, runs `fn` with that id as the ambient parent, then emits the
  event with `latency_ms` and `error` (an `ErrorInfo`) filled in. `recordToolCalls()` uses it, so an approval
  emitted inside a gated tool gets `parent_id` = the tool call id.
- `trace(fn, { input, clock, ids })` returns `{ result, events, trajectory }` and rethrows errors unchanged.
  Python: `with trace() as t:` and `async with trace() as t:`; after the block `t.trajectory` exists even when
  the block raised (the error is recorded and re-raised). Concurrent tasks each get their own scope: no
  cross-talk (tested with interleaved tasks in both languages).
- Events are in completion order. Parentage is `parent_id`, never position.
- `TrajectoryRecorder` is a Sink that assigns missing event ids and builds the final `Trajectory`
  (`finish({ output, error })`). Adapters that translate a framework stream use it directly.

## 6. Errors

`ViewportError(code, message, { cause, details })`, `docsUrl` = `https://docs.getviewport.com/errors/<code>`.
`SpecError(issues, { code = "core.spec_invalid", file })`. Message: one line per issue,
`file:line:column path: message. Did you mean "x"?`. In TS, `instanceof` works across duplicate copies of core
(branded with `Symbol.for`). Core codes: `core.spec_invalid`, `core.yaml_invalid`, `core.matcher_invalid`,
`core.matcher_async`, `core.judge_unavailable`, `core.canonical_json_invalid`, `core.path_invalid`.

## 7. Canonical JSON

Rules from `viewport.run_receipt/v1`: UTF-8, no whitespace, floats rejected, integers within +/-(2^53-1),
keys `^[a-z][a-z0-9_]*$` sorted byte-wise, minimal escaping, no lone surrogates. User payloads (any keys, floats)
are hashed with RFC 8785 JCS instead (`jcs`, `jcsDigest`), which any JCS implementation can verify. `canonicalDigest` is
`"sha256:" + hex(sha256(canonical + (prev ?? "")))`, synchronous in TS via a small built-in SHA-256 so it runs
on every runtime.

## 8. Module map

```
spec/schemas/           trajectory, matcher, range, budget, tool (v1)
spec/conformance/       valid/ invalid/ matcher/ semantics/  (+ README with the vector format)
spec/data/              CaseFolding source (Unicode 16.0.0) used by codegen
scripts/codegen.mjs     schemas -> TS types, pydantic models, ajv standalone validators, fold tables
make conformance        runs the shared vectors in spec/conformance/ in both languages
ts/src/                 errors, json (deepEqual, formatNumber, formatValue), path, fold, regex, matcher,
                        range, budget, schema (validate/parse/defineValidator), trajectory, ids, clock,
                        canonical, sha256, tool, sink, recorder, yaml/ (subpath), testing/ (subpath)
python/src/viewportai/core/   same modules, snake_case; yaml.py and testing.py are submodules
```

Runtime deps. TS: `re2js`, `yaml` (only through the `yaml` subpath). Python: `pydantic>=2.7`, `google-re2`,
`jsonschema` (only in `viewportai.core.schema`), `ruamel.yaml` (only in `viewportai.core.yaml`).

## 9. Concurrency, storage, scale

Core is stateless except for the ambient scope (context-local) and the ULID monotonic counter (per generator).
Compiled matchers are immutable and safe to share across tasks; compile once, match many. Regex is linear time.
YAML alias expansion is capped (10,000 aliased nodes) against entity-expansion attacks. Nothing does IO.

## 10. Out of scope

LLM judges (Evals owns them), pricing tables (Evals), policies and approvals (HITL), skills (Context), OTel spans
(packages, behind optional peers), JSONL trajectory streaming files (Evals, using these types), framework adapters.

## Design decisions

1. `fields` operator added to matcher/v1, and mixed operator/field objects are a load error. Without it a pattern
   could never match a field named `type`, `path` or `length`, and a typo like `{ equals: 1, contans: 2 }` silently
   became a field pattern (a fail-open risk for HITL policy conditions).
2. `exists: true` treats `null` as present, because null is not missing. Use `type: null` for nulls.
3. String operators (`contains`, `regex`, `starts_with`...) apply to strings only and never stringify other values.
4. "Integers beyond +/-2^53": enforced for any integral number (so `1e300` is rejected in both languages, since JS
   cannot tell it from an integer). The YAML loader applies the same rule to every integer it reads.
5. YAML: one parser for the Viewport YAML subset, written line for line in TS (`ts/src/yaml/parse.ts`) and Python
   (`_yaml_parse.py`), so a document loads to the same value in both or is refused by both, with the same issue (pulled
   into v0.1 when the closing review of the two-library design kept finding value disagreements). Neither package has a YAML library at runtime; `yaml` and `ruamel.yaml` are test-only
   oracles in the differential harness (`make yaml-differential`).
   - The subset: block mappings and sequences (compact and indentless forms), JSON-compatible flow collections,
     plain, single- and double-quoted scalars, literal and folded block scalars, `&anchor`/`*alias` (an alias expands
     to the latest anchor of that name before it in the document, as copies, capped at 10,000 aliased nodes; one
     inside its own anchor is `alias_recursive`), and the core-schema tags (`!!str`, `!!int`, `!!float`, `!!bool`,
     `!!null`, `!!map`, `!!seq`, a bare `!` on a scalar; any other tag is `unsupported_tag`). Keys are always strings
     (the key's text; `1: a` gives `"1"`). Out: directives, explicit keys (`?` in any key position), complex keys,
     multiple documents, verbatim tags, block indentation indicators (`|2`), merge keys (`<<`), `.inf`/`.nan`.
   - Normalized first: one leading BOM dropped, CRLF read as LF, a final line break added; positions are in that text.
     Refused before parsing: any other BOM, any other carriage return, tabs (write `\t` in a double-quoted value), and
     characters outside YAML 1.2 c-printable plus U+0085, U+2028, U+2029.
   - Bounded by construction: one linear pass with no backtracking, nesting at most 256 levels (block and flow
     together), documents at most 2,097,152 and values at most 1,048,576 code points (`size_limit`). Python nests on an
     explicit stack (generators and a trampoline), never on the interpreter's recursion limit; TS recurses about three
     frames per level and maps a stack overflow to `nesting_limit` (at the default stack 256 levels load with room to
     spare; a caller that has nearly exhausted the stack can see `nesting_limit` on a shallow document). The converter spells out a path only for an issue
     and keeps locations as a tree, so cost is linear in the document whatever the key length or depth.
   - Punctuation: an unquoted value may not start with `?`, `:`, `%`, `@`, a backtick, `,`, `]` or `}`, a flow entry
     may not be a lone `-`, and a `:` in a flow collection needs a space after it unless the key is quoted ("quote
     it"). A tag must have its value on the same line, so `!!map` and `!!seq` apply to flow collections; an anchor may
     end a key's or dash's line (`base: &b` then the mapping) but not sit alone on a line. `--- value` on the marker
     line and `---` followed only by `...` are refused. An alias is never a key: `{*a : 2}` is `complex_key`, also when
   the anchor names a scalar (both libraries would load it as the scalar's text).
   - Verified: every conformance vector, and 250,000 fuzzed documents with zero TS/Python differences, zero loads that
     both libraries refuse, and zero values that differ where both libraries agree. Known difference from a library
     reading: object key order, since a JS object lists integer-like keys first (`{"2": .., "b": ..}`); values are
     equal and JSON object order carries no meaning.
6. Events are ordered by completion; an `agent` span is recorded when it ends, after the events inside it. `model_call`
   and `agent` events may carry `error` (ErrorInfo), an additive field.
7. `trajectory/v1` requires only `events`; everything else is optional so hand-written fixtures stay small. Writers
   always emit `$schema`, `id` and `started_at`.
8. Canonical JSON is exactly the receipt rules; user payloads use RFC 8785 JCS (`jcs`, `jcsDigest`) instead of a
   relaxed canonical mode.
9. Runtime JSON Schema validation for the `json_schema` operator uses core's own interpreter in both languages, not
   ajv (which compiles with `new Function`) and not two different libraries (which explain failures differently).
10. Python `match` / TS `match` are sync; `amatch` / `matchAsync` support judges (section 2).

## Durable trajectories and tenants

Problem: a run on a durable runtime (DBOS, Temporal, LangGraph checkpoints) is many executions: worker threads,
replays that skip completed steps, recovery in another process, and episodes over days. An in-memory recorder in
one ContextVar sees one of them, and a re-executed step emits its events again with new ids. (API review folded
in: records per segment, tenant-qualified keys, `durableStep`, one ordering rule, run status.)

```ts
import { durableStep, durableTrace, jsonl, readTrajectory } from "@viewportai/core/store";
const store = jsonl("./trajectories");
// in the workflow body; the same code runs on first execution and on recovery
await durableTrace(() => runEpisode(), { store, trajectoryId: "trj_booking_42", episodeId: "ep_3", tenant: "acme" });
// in each durable step: seeded ids, and its records are durable before the step returns
await durableStep(`${workflowId}:${stepId}`, () => sendReminder());
const whole = await readTrajectory(store, "trj_booking_42", { tenant: "acme" });   // stitched, deduped, with status
```
```python
from viewportai.core.store import durable_step, durable_trace, jsonl, read_trajectory
store = jsonl("./trajectories")
async with durable_trace(store=store, trajectory_id="trj_booking_42", episode_id="ep_3", tenant="acme"):
    async with durable_step(f"{workflow_id}:{step_id}"):
        await send_reminder()
whole = read_trajectory(store, "trj_booking_42", tenant="acme")
```

- **Subpath.** Everything below except `tenant` and the `suspend`/`resume` events lives in
  `@viewportai/core/store` / `viewportai.core.store`, so the main entry stays small and does no IO.
- **Store.** `TrajectoryStore { append(key, records); read(key, { after? }) -> { records, cursor }; list({ tenant?,
  before?, limit? }) -> summaries; delete(key) }`, where `key = { tenant?, trajectory_id }` and methods may return
  promises. `append` is idempotent per `(segment_id, seq)`. Core ships `memory()` and `jsonl(dir)`: one file per
  segment (`<dir>/<tenant or _>/<trajectory_id>/<segment_id>.records.jsonl`), so every file has one writer by
  construction; one `write` per record; a line that does not parse (a torn write) is skipped and the next write
  starts a new line. A record with the wrong field types, a non-finite number (including an integer past the double
  range) or nesting deeper than 256 is skipped identically in both languages, checked without recursion, so one bad
  record never breaks `read` or `list`. `fsync: true` opts into fsync per record. Postgres: the record schema plus reference DDL in `spec/store/`; the
  implementation lives in a runtime slug, not in core. `storeContract(makeStore)` in testing checks any store.
- **Records** (`trajectory-record/v1`, schema in `spec/schemas/`): every record has `trajectory_id`, `segment_id`,
  `seq` (per segment, from 0), and `kind`: `segment` (opens: `episode_id?`, `tenant?`, `started_at`, `input?`,
  `attributes?`), `start` (a span opened: `event`), `event` (a finished event: `event`) or `end` (closes:
  `ended_at`, `output?`, `error?`). A `redact(record)` hook runs before `append`.
- **Writing.** `storeSink(store, { trajectoryId, episodeId?, tenant?, attributes?, redact? })` is a Sink with
  `flush()` and `close({ output, error })`. `durableTrace(fn, options)` opens one (appending to an existing
  trajectory by default; `exclusive: true` raises `core.trajectory_exists`), seeds the scope with
  `SeededIds(jcs([tenant, trajectoryId, episodeId]))` unless `ids` is given (`episodeId` is required) (the body must be deterministic, as durable
  runtimes already require), runs `fn`, and closes. `durableStep(key, fn)` runs `fn` under `SeededIds(jcs([tenant, key]))` and
  awaits the sink's `flush()` before returning, the rule that makes records durable before a step checkpoints.
- **Segment attributes (evals, Console).** Pinned keys, `SEGMENT_ATTRIBUTES` in both languages: `host.name` and
  `process.pid` (OTel resource conventions), `viewport.durable.workflow_id`, `viewport.durable.step_id`,
  `viewport.durable.recovery`. `durableTrace` sets only `recovery` (true when the store already holds a segment of the
  same episode), because it is the only one core knows deterministically; hosts and runtime adapters set the rest on
  `attributes`. Setting host and pid by default would make recorded segments differ run to run.
- **Ordering and dedupe (one rule for the recorder, the reader and Console).** Records order by (segment
  `ordinal`, `started_at`, `seq`), the ordinal being how many segments the log held when the segment opened. Events dedupe by `id`; the last finish wins at its own position (so completion order holds).
  Events key by (id, type, tool_name, call_id): the same id for a different operation is its own entry with a
  `core.id_conflict` diagnostic, a different outcome of the same operation replaces it with `core.id_replaced`.
  Timestamps must be RFC 3339 with an offset; any other string counts as no time, in both languages. A `start` with no finish is open while its
  segment is the newest of its episode and has not ended, else it gets `error: { type: "core.interrupted" }`.
- **Stitched shape.** `readTrajectory` returns a `trajectory/v1` with `id`, `tenant`, `input` (first segment),
  `output`/`error` (only from a last segment that ended), `started_at`, `latency_ms` (elapsed) and
  `attributes.active_ms` (summed segment durations), `status` in `attributes.status` (`running`, `suspended` (a
  suspend without its resume), `completed`, `failed`, `interrupted`), `episode_id` stamped on every event, and
  `attributes.episodes: [{ id, started_at, ended_at?, status, active_ms, segments: [{ id, started_at, ended_at?,
  status: ended | interrupted | open, recovery_of?, attributes? }] }]`, enough for Console's bands and recovery
  labels. `waited_ms` on `resume` is computed from its `suspend` when absent.
- **Ids.** `SeededIds(seed)`: `<prefix>_` plus 26 Crockford characters of `sha256(jcs([seed, prefix, n]))`, a
  counter per prefix (seed with tenant to avoid cross-tenant collisions). Not time-sortable. Known limit: a step
  that forgets `durableStep` shares the body counter; the conflict diagnostic makes that visible instead of silent.
  A per-parent counter is planned for v0.2.
- **Threads.** The ambient scope is a ContextVar / AsyncLocalStorage: a worker thread (a DBOS queue) does not see a
  caller's `trace()`. Open `durableTrace` inside the workflow; `contextvars.copy_context().run` carries the scope
  into a thread you start yourself.
- **Tenant.** Optional `tenant` on the trajectory and every event, filled from scope. A `trace(tenant=X)` nested in a
  different tenant raises `core.tenant_mismatch`; a store sink refuses (reports, never writes) an event whose
  tenant differs from its segment's; appending to a trajectory key under another tenant raises.
- **Suspend and resume.** `suspend { wait_id, wait_for?, reason?, until? }`, `resume { wait_id, reason?,
  waited_ms? }`. HITL emits only its `approval{status: pending}`; the host (or a runtime slug) emits `suspend` with
  `wait_id = approval_id` and `parent_id` the pending approval event.
- **Retries.** A step a durable runtime retries keeps its seeded ids, so the last attempt wins; earlier attempts are
  kept as `attributes.attempts` on the winning event (count) in v0.1, and an `attempts: "all"` read is planned.
- **At-least-once.** `append` may see a record twice; `(segment_id, seq)` makes it a no-op. Sections 9 and 10 are
  amended: the store subpath does IO and owns the record log format; `*.trajectory.jsonl` stays
  the single-trajectory export format.

## Planned (additive, not yet built)

- **Tool annotations.** `Tool.annotations` aligned with MCP (`read_only`, `destructive`, `idempotent`,
  `open_world`, all optional booleans) plus `risk` (`low | medium | high`), in `tool/v1` and the `Tool` type,
  passed through `defineTool` / `@tool(annotations=...)` and recorded on `tool_call` events as
  `attributes.annotations`. HITL reads it for defaults (`destructive` asks), Evals asserts on it. Adapters map MCP
  `annotations` (`readOnlyHint` and so on) one to one.
- **Language-neutral artifact.** `spec/` already holds the schemas and vectors
  both runners execute. The artifact is a versioned tarball of `spec/schemas` and `spec/conformance` plus a
  `MANIFEST.json` (vector files, function names, argument and result conventions, the `$special` encoding) and a
  one-page runner guide, so Go and PHP implement `jcs`, `canonical_json`, `canonical_digest`, the matcher and
  receipt verification against the same files. Built by `make artifact`; published with each release once it is
  decided whether `protocol` hosts it.
- **Dev releases.** Release automation tags a green `main` as `0.1.0.devN` (PyPI) / `0.1.0-dev.N` (npm
  `dev` dist-tag) once publishing starts; no editable path dependencies in published metadata (sibling
  packages pin a dev version in CI, `[tool.uv.sources]` stays dev-only and is not shipped).
- **Crash conformance (built; kept here as its spec).** `spec/conformance/crash/` holds scenarios as data:
  a workflow of named steps, the durable boundaries of each (`record`, `flush`; for HITL `consume`, `effect`,
  `settle`), a crash point, and the expected end state after recovery. Core ships the harness that runs a scenario
  in two processes (crash with exit, recover in a fresh process) for each language, the `TrajectoryStore`
  contract (`storeContract` / `store_contract`), and the stitching scenarios it already pins. Each package plugs
  its boundaries into the harness (HITL its consume/settle contract) and runs it in CI.
- **Durable follow-ups from the API review.** A per-parent id counter in `SeededIds` (a step that forgets
  `durableStep` then cannot collide with the body), `readTrajectory(..., { attempts: "all" })`, a `sqlite()`
  store, the `trajectory-record/v1` JSON Schema and reference Postgres DDL in `spec/store/`, and a worked DBOS
  example in CI (the acceptance test today uses a DBOS-like fixture, not DBOS itself).

## Tool server (Evals replay, `replay.tools: recorded`; built)

Evals replays a production run by serving every tool the result production recorded. Sinks only
observe, and an Evals middleware only reaches tools Evals itself wraps, so core needs one scope-level hook.

- **API.** TS: `withToolServer(server, fn)`, `type ToolServer = (call: ToolServerCall) => ToolServed | undefined |
  Promise<ToolServed | undefined>`, `ToolServerCall = { tool_name, args, call_id?, tenant? }`, `ToolServed =
  { result: unknown } | { error: ErrorInfo }`. Python: `with tool_server(server):` / `async with`, the same call as a
  dict, returning a dict or `None` (sync or async). Exported from the main entry, about 300 bytes.
- **Where.** Consulted in the innermost tool body: after argument validation, inside every middleware and inside the
  recording span, exactly where `execute` would run. HITL gates still decide first, and a served call records as an
  ordinary `tool_call` (same id, parent, `call_id`, masked args). `undefined` / `None` runs the tool as usual.
- **Scope.** Ambient like the sink (`AsyncLocalStorage`, `contextvars`). Nested servers: the innermost one answers,
  outer ones are not asked (a test can override part of a replay by serving `undefined` only where it wants the real
  tool, so composition stays the caller's choice).
- **Errors.** `{ error: ErrorInfo }` raises a `ViewportError` subclass carrying that `ErrorInfo`, and the recorder
  writes it back verbatim, so a replayed failure records byte for byte like the original. A server that throws is a
  tool failure, recorded as one.
- **Covered tools.** Every tool core records: `defineTool` / `@tool`, `Tool(...)`, `wrapTool` / `wrap_tool` (adapter
  and MCP tools included). A tool core never sees cannot be served; that is the adapter's job to wrap.
- **Visible, not compared.** A served call's final `tool_call` carries the span attribute `viewport.tool.served: true`
  (`SPAN_ATTRIBUTES.tool_served`), never anything in `args` or `result`, so replay comparisons stay identical while
  Console, the evals viewer or Langfuse show the call never ran for real.
- **No silent production use.** Outside a test runner (Vitest, Jest, `NODE_ENV=test`, pytest) the first server in a
  process warns once; `{ warn: false }` / `warn=False` acknowledges it.
- **Conformance.** `spec/conformance/tool-server/serve.json`, run by both languages: served and executed calls record
  identically apart from the attribute; a served error is verbatim; `null` runs the tool; the innermost server
  answers; a gate that denies first means the server is never asked.

## Decision log

- 2026-11-25, build phase: synced with the shared spec's later revisions:
  operator renames (`is`, `len`, `json_schema`, `jsonpath`), `glob`, tri-state `MatchResult`, the operator
  allowlist, `jcs`/`jcsDigest`, `stableJson`, `parseDuration`. Schema validation is a subpath in both languages
  (`@viewportai/core/schema`, `viewportai.core.schema`) so the main TS bundle stays small. The Python quickstart
  calls `tool_calls()` as a method, as the API table always said. The `json_schema` operator uses core's own
  interpreter in both languages so messages are identical.

- 2026-11-25, first hardening pass: tool arguments are validated (strictly, as JSON) before any
  middleware runs, so a gate sees exactly what the tool gets; the `json_schema` interpreter rejects unknown keywords
  (annotations and `x-` keys allowed), malformed keyword values and `$ref` cycles that never consume input, and has
  an evaluation budget (beyond it the operator is `unknown`); operator names written in another case or with
  `_`/`-` are load errors in field patterns; strings with lone surrogates are `unknown` for string operators; YAML
  rejects recursive aliases, nesting deeper than 256, `!!merge` keys and floats that overflow; `checkBudget` rejects
  unknown keys; tool recording dedupes by tool identity, not name (a tool calling itself recursively records only
  the outer call, a documented limit).

- 2026-11-25, TypeScript parity pass: the first hardening pass's fixes are now in TypeScript too (JSON Schema
  strictness, ref cycles and evaluation budget, YAML recursion/depth/merge/overflow, `checkBudget` unknown keys).
  The evaluation limit has two messages, one for steps and one for depth. Tools whose `input_schema` is a plain
  JSON Schema now validate their arguments with core's interpreter in both languages (before, only pydantic models
  and Standard Schemas were validated, so a gate could still be bypassed for JSON Schema tools); an
  uncompilable schema raises `core.tool_schema_invalid` when the tool is defined. YAML `__proto__` is a plain key
  in TypeScript. Every one of these is pinned by shared vectors or a regression test in both languages.

- 2026-11-25, final hardening pass: fail-open fixes. A `json_schema` pattern that meets a string or
  key with a lone surrogate, and any non-finite number (NaN, Infinity, an integer past the double range), make the
  result undecidable (`unknown`) in both languages; matcher operators other than `exists` are `unknown` on
  non-finite numbers; NaN/Infinity are never valid tool arguments and never valid schema bounds. Tool arguments
  are validated once on a copy (deep-frozen in TS), so a caller mutating its object while a gate awaits approval
  changes nothing, and Python's trajectory keeps its own copy. `wrapTool` validates foreign TS tools; Python
  `Tool.replace(input_schema=)` keeps validation. A sink failure on a failed call is reported, never raised over
  the call's own error (Python now matches TS). Python `emit` gives id-less events one shared id (TS already did).
  A value nested past the stack is `unknown`, not a crash. Malformed judge verdicts are `unknown`. Node floor is
  22.3 (`process.getBuiltinModule`).
- Known cross-language differences, documented rather than fixed: integer-like object keys iterate first in JS,
  so failure lists for `{"b":..,"1":..}` order differently; RE2 compile error wording differs between re2js and
  google-re2 (status and code agree); the YAML parsers treat U+2028 and U+0085 in plain scalars differently and
  word syntax errors differently (code, path and position rules agree); Python walks the whole value before
  matching, so a value nested past ~1000 levels is `unknown` in Python even where TS (which only walks what a rule
  reads) decides it. `json_schema` and `jsonpath` read a string value as a JSON document by default; the non-coercing
  mode HITL uses is below.

- 2026-11-25: `invariant/v1` (requested by HITL and Evals). Core owns the schema,
  the normative semantics (docs/concepts/invariants.mdx, which is the reference both evaluators follow), the shared
  vectors in spec/conformance/invariants/ (seeded from HITL's 17 replay and 8 invalid cases) and
  `parseInvariants` / `parse_invariants` on a subpath (`@viewportai/core/invariants`) so the main bundle stays under
  budget. No evaluator in core. Issue codes are HITL's, so HITL swaps its local validator without changes; the
  error code is `core.invariant_invalid`. Types are hand-written (the schema uses unions the codegen does not emit),
  and both conformance runners check that the schema accepts every invariant the parser accepts.

- 2026-11-25, decisions: main bundle budget 52 KB minified, raised the same day (the closing review's fail-closed
  fixes cost about 200 bytes; per-import budgets live in `scripts/size.mjs`); a matcher mode in which `json_schema` and
  `jsonpath` do not parse string values as JSON, the default for HITL policy conditions (Evals keeps parsing): compile-time
  `parseJsonStrings` / `parse_json_strings`, default true, HITL passes false; pinned by vectors in both languages); the Postgres trajectory store lives outside core
  (core owns the interface and record format); core hosts the crash-conformance harness.
- 2026-11-28, path globs (security): `glob: "/tmp/**"` used to match `/tmp/../etc/passwd` as text, so an allow
  rule admitted a path outside `/tmp` and a `not` around a deny glob passed. Kept one `glob` operator: a pattern
  with `/` makes it a path glob, and the value is normalized lexically (repeated `/`, `.`, `..`, trailing `/`; no
  filesystem access, no symlinks) before matching. `..` above the root or above a relative start is `unknown`, not
  `fail`: `unknown` is what fails closed everywhere (deny rules count it as a match, allow rules and evals do not,
  and `not` keeps it), where `fail` would turn `not: { glob }` and deny rules open. NUL in any glob value is
  `unknown`. Backslashes and percent-encodings are literal. A path glob with a `..` segment is a load error.
  Pinned by `spec/conformance/matcher/glob-paths.json`. Symlinks remain out of scope: a lexical check cannot see
  them, so a gate that must resist links resolves the path itself before matching.
- 2026-11-28, outsider review round 1 (security): secret masking fails closed. The walker counts `writeOnly` beside
  a `$ref`, follows every applicator whether or not it would apply (over-masking is acceptable, a leak is not),
  resolves `$ref` with the validator's resolver (`#`, deep and escaped pointers), masks the subtree past 256 levels
  or 100,000 steps, masks a property an invalid `patternProperties` regex might cover, and masks the whole argument
  when a `writeOnly` sits outside any schema position or the schema uses `$dynamicRef`. YAML aliases are also capped
  by expanded size (2,097,152 code points, the document limit) and alias depth (64). Path globs: a non-absolute value
  against an absolute pattern is `unknown` (policies must receive absolute, resolved paths), and `*`, `?` and negated
  classes are segment-bound with `**` crossing, matching shell and gitignore conventions before v0.1 freezes them.
  `\Q...\E` is refused in both languages because re2js and C++ RE2 read it differently.
