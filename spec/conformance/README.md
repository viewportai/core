# Viewport Core conformance vectors

Language-neutral vectors that pin every shared semantic (FOUNDATIONS 2.5) and every Matcher verdict, failure
and message. The TypeScript runner (`ts/test/conformance.test.ts`) and the Python runner
(`python/tests/test_conformance.py`) both read every file here and compare their output to `expected` exactly.
Because both compare to the same bytes, a divergence between the languages fails at least one of them.
`make conformance` runs both.

Vectors are JSON (not YAML), so the YAML loader is itself under test (`yaml/`) and never trusted by the harness.

## Directories

| Dir | What a vector pins |
|---|---|
| `matcher/` | a matcher spec plus a value -> status, failures (path, status, operator, message) and the joined message; or a spec that fails to compile -> the issues |
| `semantics/` | one core function, called with JSON arguments -> its JSON result or its error code and issues |
| `valid/<schema>/` | a document that validates against a core schema (`trajectory`, `matcher`, `range`, `budget`, `tool`) |
| `invalid/<schema>/` | a document that does not -> the normalized issues |
| `yaml/` | YAML text -> the loaded value plus located paths, or the issue with line and column |

## Matcher files

```json
{
  "description": "what this file covers",
  "cases": [
    { "name": "gt passes", "spec": { "gt": 1 }, "value": 2, "status": "pass" },
    {
      "name": "gt on a string is undecidable",
      "spec": { "gt": 1 },
      "value": "2",
      "status": "unknown",
      "failures": [{ "path": "", "status": "unknown", "operator": "gt", "message": "expected a number, got \"2\"" }],
      "message": "expected a number, got \"2\" (undecidable)"
    },
    {
      "name": "mixed keys are a load error",
      "spec": { "equals": 1, "contans": 2 },
      "at": "expect.output",
      "operators": ["equals"],
      "issues": [{ "path": "expect.output.contans", "code": "mixed_keys", "message": "...", "suggestion": "contains" }]
    },
    {
      "name": "judge",
      "spec": { "judge": { "rubric": "polite", "threshold": 0.5 } },
      "value": "hi",
      "judge": [{ "passed": true, "score": 0.4, "reason": "curt" }],
      "status": "fail"
    }
  ]
}
```

- `value` absent means the value is missing (the root is matched against "nothing").
- `failures` and `message` are compared when present. Omitting them asserts only `status`.
- `issues` means compilation must fail with `core.matcher_invalid` and exactly these issues (`path`, `code`,
  `message`, and `suggestion` when present, nothing else compared).
- `judge` scripts the verdicts returned, in order, by a judge registered as every name; the case runs through
  `matchAsync` / `amatch`. `judge_requests`, when present, pins the requests the judge received (without `signal`).

## Semantics files

```json
{
  "fn": "format_number",
  "description": "ECMAScript Number::toString",
  "cases": [
    { "args": [1e-7], "result": "1e-7" },
    { "args": [{ "$special": "-0" }], "result": "0" }
  ]
}
```

- `fn` is the snake_case name. Each runner maps it to its own function and converts the result to JSON
  (see the adapter table in each runner). Arguments are positional; `kwargs` (snake_case keys) holds options.
- `result` is compared with deep equality, except where noted per function (strings compared exactly).
- `error` instead of `result`: `{ "code": "core.xxx", "issues": [...] }`; `issues` is optional.
- Values JSON cannot hold are tagged: `{ "$special": "NaN" | "Infinity" | "-Infinity" | "-0" | "undefined" }`.

## Schema files

`valid/<schema>/<name>.json` holds the document itself. `invalid/<schema>/<name>.json` holds
`{ "description", "document", "issues": [{ "path", "code", "message", "suggestion"? }] }` with issues in the
sorted order `validate` returns.

## YAML files

```json
{
  "description": "...",
  "cases": [
    { "name": "yes is a string", "text": "a: yes\n", "value": { "a": "yes" }, "locate": [{ "path": ["a"], "part": "value", "line": 1, "column": 4 }] },
    { "name": "duplicate key", "text": "a: 1\na: 2\n", "issue": { "path": "a", "code": "duplicate_key", "line": 2, "column": 1 } }
  ]
}
```

`issue` compares `path`, `code`, `line`, `column`, and `message` when present (parser syntax messages differ
between YAML libraries, so `yaml_syntax` vectors omit `message`).
