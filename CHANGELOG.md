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
