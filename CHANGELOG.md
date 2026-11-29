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
- Tools and middlewares with built-in recording, the ambient event sink, spans and `trace()`. Arguments are
  validated once, on a copy, before any middleware runs, so a gate sees exactly what the tool gets.
- Secret tool arguments: a value marked `writeOnly` (pydantic's `SecretStr` and `SecretBytes` emit it) reaches
  middleware and the tool with its real value, while every recorded `tool_call` event holds
  `[redacted hmac:<12 hex>]`. Masking fails closed: `writeOnly` beside a `$ref`, every applicator (pattern
  properties, `if` / `then` / `else`, `dependentSchemas`, `contains`, `not`), any local `$ref` (`#`, deep and escaped
  pointers) count, and a schema that cannot be fully analyzed, or a value nested past 256 levels, masks the part it
  cannot see, or the whole argument. One master key for every package, `VIEWPORT_REDACT_KEY` (`openssl rand -hex 32` as
  pasted works; random per process by default), and one per-tenant derivation: `decodeRedactKey`,
  `deriveRedactKey`, `redactionMarker`, `maskSecrets`, `redactionKey`, error code `core.redact_key_invalid`.
- Tool servers: `withToolServer` / `tool_server` answer tool calls inside the recording span and every middleware
  (Evals replay). Served calls carry `viewport.tool.served`, errors are recorded verbatim, and the first use outside
  a test runner warns once.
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
