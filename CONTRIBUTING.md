# Contributing to Viewport Core

This repo holds two packages that implement one spec: `ts/` (npm `@viewportai/core`) and `python/` (PyPI
`viewport-core`, import `viewportai.core`). Every Viewport package (Evals, HITL, Context, Console) builds on them, so
behavior changes are deliberate and land in both languages at once, with a conformance vector in `spec/conformance/`
that proves they agree.

## Setup

Requirements: Node 22.18 or newer (the build tooling requires it; the built package runs on 22.3+) with corepack,
which provides the pinned pnpm (Node 25 and later ship without it: `npm install -g corepack`, or install pnpm
itself; `make` uses whichever it finds); Python 3.11 or newer; and [uv](https://docs.astral.sh/uv/).

```sh
git clone https://github.com/viewportai/core.git
cd core
make setup    # pnpm install (TypeScript) and uv sync --all-extras (Python)
make build    # the examples, the docs check and the TS example types use the built package in ts/dist
make check    # lint, types, tests, conformance, build, examples, docs
```

`make check` is what CI runs, split into jobs, on Python 3.11 to 3.14 and Node 22 and 24. Each part has its own
target: `make lint`, `make types`, `make test`, `make conformance`, `make build`, `make size`, `make examples`,
`make docs`, and the `-ts` / `-py` variants such as `make test-py`. `make test-py-floor` runs the Python tests on 3.11
in `python/.venv-py311`. `make fix` applies the formatters.

## Examples

Every example runs with no API keys and no network, in both languages, and the two twins must print identical output:

```sh
make examples                                                       # all of them, with the output parity check
node --experimental-strip-types examples/ts/runtime-tour/main.ts    # one, TypeScript (needs make build)
uv run --project python python examples/python/runtime_tour/main.py # its Python twin
```

The docs in `docs/` include code only from example regions (`// #region name` in TypeScript, `# region name` in
Python). `make docs` fails on a fenced code block in `docs/`, a missing region, a frontmatter without a title and a
description, a broken relative link or an em dash, and it runs every `ts` and `python` block in the README.

## Schemas and generated code

The JSON Schemas in `spec/schemas/` are the source of truth. After changing one, run `make codegen` and commit the
generated TypeScript types, ajv validators and pydantic models. `make codegen-check` (run in CI) fails if they drift.

## Conformance vectors

`spec/conformance/` holds the vectors both languages run (`make conformance`): matcher, schema validity, YAML,
secrets, tool server, invariants, stitching and crash scenarios. Messages are part of the contract and are
byte-identical across languages.

## The YAML differential harness

Not part of `make check`. `make yaml-differential SEED=1 COUNT=50000` fuzzes the TS and Python YAML loaders against
each other, with the `yaml` and `ruamel.yaml` libraries as dev-only oracles. Output goes to `.yaml-differential/`
(gitignored).

## Rules

- Conventional commits (`feat:`, `fix:`, `docs:`, `test:`, `refactor:`, `build:`, `ci:`, `chore:`), one logical
  change per commit.
- Every behavior change has a test in both languages and a conformance vector when it is observable across them.
- Within a major version, schemas and public APIs change additively only.
- Strict types in both languages (tsc strict, pyright strict, mypy strict), lint clean (biome, ruff), coverage above
  90% in both languages. Size budgets for the TS bundle are checked by `make size`.
- Runtime code runs on edge runtimes: no `new Function`, no `eval`, no Node-only APIs outside guarded lookups.
- Examples and docs snippets run with no API keys and make no network calls.
- Writing style: direct and specific, no em dashes.
- Security issues go through [SECURITY.md](SECURITY.md), never a public issue.
