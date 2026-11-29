# Changelog

All notable changes to this project are documented here. The format follows
[Keep a Changelog](https://keepachangelog.com/en/1.1.0/) and the project uses [Semantic Versioning](https://semver.org/).
Both packages (`@viewportai/core` and `viewport-core`) are versioned in lockstep.

## [0.1.0] - Unreleased

The first version of both packages. Not on npm or PyPI yet; install from source.

### Added

- JSON Schemas v1: `trajectory`, `matcher`, `range`, `budget`, `tool` and `invariant`, with generated TypeScript
  types and pydantic v2 models. Documents are validated with ajv standalone validators in TypeScript and `jsonschema`
  (Draft 2020-12, offline registry) in Python, with issues normalized to the same list in both.
- Path globs: a `glob` pattern containing `/` matches the value as a lexically normalized path (repeated `/`, `.`
  and `..` segments, trailing `/`; no filesystem access), so `/tmp/**` fails on `/tmp/../etc/passwd`. `*`, `?` and
  negated classes stay inside one segment; `**` crosses. A `..` that climbs above the root or a relative start, a
  non-absolute value against an absolute pattern, and NUL in any glob value are `unknown` (fail closed).
  Backslashes and percent-encodings are literal. Vectors in `spec/conformance/matcher/glob-paths.json`.
- Regex: `\Q...\E` quoting is refused in both languages (the two RE2 engines disagree inside it).
- Matcher engine in both languages: tri-state results with Kleene logic, 22 operators, an operator allowlist,
  did-you-mean load errors, RE2 regex, globs, a JSONPath subset, judges, and core's own JSON Schema interpreter for
  the `json_schema` operator and tool arguments (no `new Function`, the same messages in both languages).
- One YAML subset parser written line for line in TypeScript and Python, with no YAML library at runtime. Linear time,
  nesting depth 256, size limits, a line and column on every value; duplicate keys, explicit keys, tabs and ambiguous
  punctuation are refused with a location and a "quote it" note. Aliases are capped at 10,000 expanded nodes, 2,097,152
  expanded code points and 64 levels of aliases inside aliases (`alias_limit`, located). A leading BOM is dropped and
  CRLF is read as LF, so Windows-authored files load the same. `make yaml-differential` fuzzes both loaders against each
  other.
- Errors (`ViewportError`, `SpecError` with file, line and column) and schema validation with identical issues.
- Trajectory helpers (`summarize`, `checkBudget` / `check_budget`, event filters), Range and duration parsing.
- Ids (`<prefix>_<ulid>`), injectable clocks, `stableJson`, canonical JSON and RFC 8785 JCS digests.
  The system clock reads wall time (`Date.now()`, `time.time()`) and never goes backwards; the monotonic clock only
  refines readings and runs waits, so timestamps stay right across system sleep.
- What you approve is what runs (DESIGN.md section 5): arguments are validated into one frozen JSON view that gates
  approve, the trajectory records and the tool body re-parses on every attempt. Validation must be idempotent on the
  view (`core.tool_args_unstable` otherwise); argument models with excluded fields, serializers or computed fields
  are refused when the tool is defined. `call.revalidate(args)` gives a fresh view; `next(args)` validates the
  substitute, passes it inward and records it as what ran, with `viewport.args.requested_digest` and
  `viewport.args.substituted_by`. Validator messages at secret positions are withheld.
- Tools and middlewares with built-in recording, the ambient event sink, spans and `trace()`. A Python `@tool` on a
  plain `def` returns its value when called on the main thread with no event loop running, and raises
  `core.tool_sync_in_loop` inside a running loop or from a worker thread (use `await tool.execute(...)` on the loop that
  owns the middleware); inside another tool's body it runs in place, so sync tools can call sync tools and themselves. A
  pydantic model instance passed as arguments is validated again from a copy of its fields. Arguments are validated
  once, on a copy, before any middleware runs, and are read-only from then on in both languages (frozen in TypeScript,
  read-only dicts and lists in Python), so what a gate approved is what the tool runs. A tool that calls itself records
  every call. A Python call with a missing or unknown keyword is recorded and refused as `core.tool_args_invalid`, as in
  TypeScript.
- Secret tool arguments: a value marked `writeOnly` (every pydantic secret type, `Secret[T]` included) reaches
  middleware and the tool with its real value, while every recorded `tool_call` event holds `[redacted hmac:<12 hex>]`.
  With any `writeOnly` in the schema, a value no subschema covers (an undeclared key such as `cardToken` beside
  `card_token`) is masked on every call, and in Python a secret object passed where the schema declares none (`dict[str,
  Any]`) is masked at its position. Masking fails closed: `writeOnly` beside a `$ref`, every applicator (pattern
  properties, `if` / `then` / `else`, `dependentSchemas`, `contains`, `not`), any local `$ref` (`#`, deep and escaped
  pointers) count, and a schema that cannot be fully analyzed, or a value nested past 256 levels, masks the part it
  cannot see, or the whole argument. On a rejected call, every value no subschema covers (an unknown key such as
  `cardToken`) and every value of the wrong type for its schema (a JSON string where an object belongs) is masked too.
  Python's `mask_secrets` walks any Mapping and any non-text Sequence, and masks any other non-JSON value. Masking reads
  the validator's own schema (a middleware replacing `input_schema` cannot switch it off; pydantic arguments are masked
  under every alias), treats calls that were never fully validated (`validate: false`, a foreign schema core cannot run)
  as rejected, and gives a value with no JSON form (NaN, a bigint) a marker instead of throwing. One master key for
  every package, `VIEWPORT_REDACT_KEY` (`openssl rand -hex 32` as pasted works; random per process by default), and one
  per-tenant derivation: `decodeRedactKey`, `deriveRedactKey`, `redactionMarker`, `maskSecrets`, `redactionKey`, error
  code `core.redact_key_invalid`.
- Tool servers: `withToolServer` / `tool_server` answer tool calls inside the recording span and every middleware
  (Evals replay). Served calls carry `viewport.tool.served`, errors are recorded verbatim, and the first use outside
  a test runner warns once. A server answers exactly `{ result }` or `{ error: { type, message } }`, or `undefined` /
  `null` / `None` to run the tool; any other answer is `core.tool_server_invalid` in both languages.
- `invariant/v1` documents (`parseInvariants`), shared by Evals assertions and HITL runtime checks.
- Durable trajectory store (`@viewportai/core/store`, `viewportai.core.store`): segments per process, stitching into
  one trajectory after a crash and recovery, tenants, pinned `SEGMENT_ATTRIBUTES`, and the crash-conformance
  harness (`runCrashScenarios` / `run_crash_scenarios`).
- Test helpers: `FakeClock`, `SequentialIds`, trajectory builder, `collect()`, `normalize()`, `fakeTool`, and a
  Vitest matcher (`@viewportai/core/vitest`).
- `@viewportai/core/matcher` subpath and size budgets per typical import set.
- Conformance vectors in `spec/conformance/` that both languages pass byte for byte.

### Known differences between the languages

Object key order (JavaScript lists integer-like keys first), RE2 compile error wording, how the YAML parsers word
syntax errors and treat U+2028 and U+0085 in plain scalars, and values nested past about 1,000 levels (`unknown` in
Python, sometimes decided in TypeScript). Status, codes, paths and positions agree. See DESIGN.md, "Decision log".

Foreign schemas: TypeScript's `wrapTool` accepts a schema core cannot compile and masks its calls as unvalidated;
Python's `Tool(...)` refuses it.

Integer arguments: a TypeScript tool whose input schema says `type: integer` accepts `1.0` (JSON has one number
type), while a Python `@tool` with an `int` parameter refuses it (pydantic's strict integers). The same payload can
be valid in one language and invalid in the other; send integers without a fraction.

### Known limits in v0.1

- A matcher failure message in Python prints an integer beyond 2^53 rounded (`{lte: 9007199254740991}` on
  `9007199254740993` says "got 9007199254740992"). The verdict is correct; only the number in the message is off.
- Secret masking reads the tool's input schema. With a Standard Schema validator that transforms its input, the
  recorded arguments are the transformed value masked by the input schema, so a transform that moves a secret to a
  place the input schema does not mark `writeOnly` can record it in plaintext. Mark secrets where the transformed
  value keeps them, or use a validator that does not reshape.
- In TypeScript, a rejected call on a tool with no `writeOnly` records the caller's own object as its `args`, so
  mutating that object afterwards changes the recorded event. Do not reuse argument objects after a failed call.
- A Python tool whose input schema contains a non-dict Mapping (such as `MappingProxyType`) compiles, but every
  call made while a sink is active raises `TypeError` and records nothing. Use plain dicts in schemas.
- Python's read-only argument dicts and lists refuse every normal change, but operator code can still bypass them
  (`dict.__setitem__(d, ...)`, calling `__init__` again). Treat them as read-only; the tool body never sees them, it
  runs on a fresh parse of the view.
- A middleware that calls `inner.execute(args)` directly instead of `next(args)` gets those arguments validated, but
  gates between it and the body see them as passed, and the trajectory does not record them as substituted. Use
  `next(args)`, or `call.revalidate(args)` and then `next(view)`.
- Python callers can pass dict keys that are not strings; they reach the recorded `args`, and `stable_json` on such
  a trajectory raises. Use string keys.
- A retry middleware that calls the recorded tool again from inside the call runs the inner gates on the
  arguments it passes, unvalidated, and the second attempt is not recorded as its own event. Retry outside the
  recorded tool, or around `execute`.

### Planned for 0.2

- Draft-07 tuples in foreign tools: when a schema has both `prefixItems` and an array `items`, mask every position
  either reading would mark (today a draft-07 reading of `items` as the tuple is not masked).
- Python YAML speed: parsing is linear but slow in Python. The worst case measured is a 2 MB block sequence of
  maps: 11 to 15 s in Python against 1.6 s in TypeScript (a flow sequence: about 10 s against 1.1 s), on a loaded
  machine. Cap the size of untrusted documents below the 2 MB limit where that CPU cost matters.
- An opt-in Windows mode for path globs. Today a backslash is literal text, so `/tmp/**` passes `/tmp/..\..\etc`;
  tools that run on Windows must normalize separators before matching.
