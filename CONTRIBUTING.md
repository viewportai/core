# Contributing to Viewport Core

Thanks for helping. This repo holds two packages that implement one spec: `ts/` (npm `@viewportai/core`) and
`python/` (PyPI `viewport-core`, import `viewportai.core`). Every Viewport package (Evals, HITL, Context) builds on
them, so behavior changes are deliberate and land in both languages at once, with a conformance vector in
`spec/conformance/` that proves they agree.

## Setup

Requirements: Node 22.3+ (async scoping needs `process.getBuiltinModule`), pnpm through corepack, Python 3.11+, uv.

```sh
make setup     # installs both languages
make check     # lint, types, tests, conformance, build, examples, docs
```

## Rules

- Conventional commits (`feat:`, `fix:`, `docs:`, `test:`, `refactor:`, `chore:`).
- The JSON Schemas in `spec/schemas/` are the source of truth. After changing one, run `pnpm run codegen` and commit
  the generated TypeScript types, ajv validators and pydantic models. CI fails if they drift.
- Every behavior change has a test in both languages and a conformance vector when it is observable across them.
  Messages are part of the contract: they are byte-identical across languages.
- Within a major version, schemas and public APIs change additively only.
- Strict types in both languages (tsc strict, pyright strict, mypy strict), lint clean (biome, ruff), coverage above
  90% in both languages.
- Runtime code runs on edge runtimes: no `new Function`, no `eval`, no Node-only APIs outside guarded lookups.
- Examples and docs snippets run with no API keys.
- Writing style: direct, specific, no em dashes.
