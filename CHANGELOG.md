# Changelog

All notable changes to this project are documented here. The format follows
[Keep a Changelog](https://keepachangelog.com/en/1.1.0/) and the project uses [Semantic Versioning](https://semver.org/).
Both packages (`@viewportai/core` and `viewport-core`) are versioned in lockstep.

## [Unreleased]

### Added

- JSON Schemas v1: `trajectory`, `matcher`, `range`, `budget`, `tool`, with generated TypeScript types, ajv
  standalone validators and pydantic v2 models.
- Matcher engine in both languages: tri-state results with Kleene logic, 22 operators, an operator allowlist,
  did-you-mean load errors, RE2 regex, globs, a JSONPath subset, core's own JSON Schema interpreter, judges.
- Trajectory helpers (`summarize`, `checkBudget` / `check_budget`, event filters), Range and duration parsing.
- Errors (`ViewportError`, `SpecError` with file, line and column), strict YAML loader with source locations,
  schema validation with issues identical across languages.
- Ids (`<prefix>_<ulid>`), injectable clocks, `stableJson`, canonical JSON and RFC 8785 JCS digests.
- Tools and middlewares with built-in recording, the ambient event sink, spans and `trace()`.
- Test helpers: `FakeClock`, `SequentialIds`, trajectory builder, `collect()`, `normalize()`, `fakeTool`.
- Conformance vectors that both languages pass byte for byte.

### Changed

- YAML loader: a document never loads in only one language. Malformed shapes that one parser accepted and the other
  refused are now refused by both, as `core.yaml_invalid` / `yaml_syntax` with a line and column (pinned in
  `spec/conformance/yaml/strict.json`). Two visible changes for authors:
  - Explicit keys (`? key`) are refused; `? [1, 2]` now reports `explicit keys (? key) are not supported`
    instead of `complex_key`.
  - Unquoted values with unusual punctuation are refused with a "quote it" note: a value or flow entry starting
    with `:` (`a: :x`), a lone `-` flow entry (`[a, -]`), and `:` directly before `]`, `}` or `,` (`[x:]`). Quoted
    values, block scalars and comments are never affected.
  - One leading byte order mark is dropped and CRLF is read as LF before any check, so Windows-authored files load
    the same in both languages.
  - An unclosed `[` or `{` is reported where it opens (`unclosed [; add the matching ]`), not at the end of the file.
- Secret tool arguments: a value declared secret (`writeOnly: true` in the input schema, which pydantic's
  `SecretStr` and `SecretBytes` emit) runs with its real value, so middleware, gate digests and the tool see what the
  caller sent (Python no longer masks it as `"**********"`, which let an approval for one value redeem for any).
  Every recorded `tool_call` event, start and final, holds `[redacted hmac:<first 12 hex of HMAC-SHA256(tenant key,
  value)>]` instead, the marker HITL shows approvers. One master key for all packages, `VIEWPORT_REDACT_KEY`
  (`openssl rand -hex 32` pasted as it is works; default random per process), and one derivation, HMAC-SHA256(master, "viewport.redact:" + tag): new exports
  `decodeRedactKey`, `deriveRedactKey`, `redactionMarker`, `maskSecrets`, `redactionKey` (Python
  snake_case, from `viewportai.core`), error code `core.redact_key_invalid`, vectors in `spec/conformance/secrets/`.
- Tool servers: `withToolServer` / `tool_server` answer tool calls inside the recording span and every middleware
  (Evals replay); served calls carry `viewport.tool.served` (`SPAN_ATTRIBUTES`), errors are recorded verbatim, and
  the first use outside a test runner warns once. Vectors in `spec/conformance/tool-server/`.
- Store: `SEGMENT_ATTRIBUTES` pins `host.name`, `process.pid`, `viewport.durable.workflow_id`,
  `viewport.durable.step_id` and `viewport.durable.recovery`; `durableTrace` marks recovery segments.
- RE2 and glob errors read the same in both languages (re2js's wording), and a duplicate capture group name is
  refused in Python too.
- Tools: a transforming validator runs once per call. Args a middleware passes on that are canonically equal to the
  call's validated args go straight to the tool; different args are validated as input.
- Durable store: records nested deeper than 256, or holding an integer past the double range, are skipped in both
  languages without recursion, so one such record no longer breaks `read` or `list` in Python.
