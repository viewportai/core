# One task interface. `make check` runs everything in order.
# pnpm through corepack when it exists, else an installed pnpm (Node 25 and later ship without corepack).
PNPM := $(shell if command -v corepack >/dev/null 2>&1; then echo "corepack pnpm"; elif command -v pnpm >/dev/null 2>&1; then echo pnpm; fi)
UV := uv
.PHONY: need-pnpm dist setup setup-ts setup-py fix lint lint-ts lint-py types types-ts types-py test test-ts test-py \
        conformance conformance-ts conformance-py test-py-floor codegen codegen-check build build-ts build-py size \
        examples docs check yaml-differential

need-pnpm:
	@test -n "$(PNPM)" || { echo "pnpm not found. Node 25 and later ship without corepack: run npm install -g corepack (or npm install -g pnpm), then retry."; exit 1; }

setup: setup-ts setup-py
setup-ts: need-pnpm
	$(PNPM) install
setup-py:
	cd python && $(UV) sync --all-extras

fix: need-pnpm
	cd ts && $(PNPM) exec biome check --write ..
	cd python && $(UV) run ruff format . && $(UV) run ruff check --fix .
	cd python && $(UV) run ruff format --config pyproject.toml ../examples/python && $(UV) run ruff check --config pyproject.toml --fix ../examples/python

lint: lint-ts lint-py
lint-ts: need-pnpm
	cd ts && $(PNPM) exec biome check ..
lint-py:
	cd python && $(UV) run ruff check . && $(UV) run ruff format --check .
	cd python && $(UV) run ruff check --config pyproject.toml ../examples/python && $(UV) run ruff format --config pyproject.toml --check ../examples/python

types: types-ts types-py
types-ts: need-pnpm
	cd ts && $(PNPM) exec tsc --noEmit -p . && $(PNPM) exec tsc --noEmit -p ../examples/ts
types-py:
	cd python && $(UV) run pyright && $(UV) run mypy --strict src/viewportai/core

test: test-ts test-py test-py-floor
test-ts: need-pnpm
	cd ts && $(PNPM) exec vitest run --coverage
test-py:
	cd python && $(UV) run pytest -q
# The Python floor (3.11) in its own venv inside the repo, so make check catches what only the oldest version rejects.
test-py-floor:
	cd python && UV_PROJECT_ENVIRONMENT=.venv-py311 $(UV) run --python 3.11 pytest -q --no-cov

conformance: conformance-ts conformance-py
conformance-ts: need-pnpm
	cd ts && $(PNPM) exec vitest run test/conformance.test.ts
conformance-py:
	cd python && $(UV) run pytest tests/test_conformance.py --no-cov -q

codegen:
	node scripts/codegen.mjs
codegen-check: codegen
	git diff --exit-code -- ts/src/generated python/src/viewportai/core/_generated.py python/src/viewportai/core/_schemas.py python/src/viewportai/core/_casefold.py

build: build-ts build-py size
build-ts: need-pnpm
	cd ts && $(PNPM) run build && $(PNPM) exec publint --pack npm && $(PNPM) exec attw --pack . --profile esm-only
# The TypeScript package only (what the examples import), without the packaging checks build-ts runs.
dist: need-pnpm
	cd ts && $(PNPM) run build
build-py:
	cd python && $(UV) build -q
size:
	node scripts/size.mjs

examples:
	@node scripts/run-examples.mjs

docs:
	node scripts/check-docs.mjs

check: lint types test conformance build examples docs

# The YAML differential harness (not part of `check`): our TS and Python loaders against each other, and both YAML
# libraries as oracles. Fails on any TS/Python difference, a crash, or a value both libraries refuse. SEED, COUNT.
YAML_DIFF := .yaml-differential
SEED ?= 1
COUNT ?= 50000
yaml-differential: build-ts
	mkdir -p $(YAML_DIFF)
	cd python && $(UV) run python -I ../scripts/yaml-differential/gen.py ../$(YAML_DIFF)/corpus.json $(SEED) $(COUNT)
	node scripts/yaml-differential/run.mjs $(YAML_DIFF)/corpus.json $(YAML_DIFF)/ts.json
	cd python && $(UV) run python -I ../scripts/yaml-differential/run.py ../$(YAML_DIFF)/corpus.json ../$(YAML_DIFF)/py.json
	cd python && $(UV) run python -I ../scripts/yaml-differential/compare.py ../$(YAML_DIFF)/corpus.json ../$(YAML_DIFF)/ts.json ../$(YAML_DIFF)/py.json
