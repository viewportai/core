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
- Durable store: records nested deeper than 256, or holding an integer past the double range, are skipped in both
  languages without recursion, so one such record no longer breaks `read` or `list` in Python.
