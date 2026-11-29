"""Runs every vector in spec/conformance (format: spec/conformance/README.md).

The TypeScript runner (ts/test/conformance.test.ts) reads the same files and compares to the same expected bytes,
so any divergence between the languages fails at least one of them.
"""

from __future__ import annotations

import importlib
import json
import math
from collections.abc import Callable, Iterator, Mapping, Sequence
from dataclasses import asdict, is_dataclass
from pathlib import Path
from typing import Any, cast

import pytest

from viewportai.core._errors import SpecError, SpecIssue, ViewportError
from viewportai.core._generated import Trajectory
from viewportai.core._matcher import JudgeRequest, JudgeVerdict, compile_matcher

ROOT = Path(__file__).resolve().parents[2] / "spec" / "conformance"
_UNDEFINED = object()


def _files(sub: str) -> list[Path]:
    base = ROOT / sub
    return sorted(base.rglob("*.json")) if base.exists() else []


def _read(path: Path) -> Any:
    return json.loads(path.read_text(encoding="utf-8"))


def _decode(v: Any) -> Any:
    if isinstance(v, list):
        return [_decode(x) for x in cast("list[Any]", v)]
    if isinstance(v, dict):
        o = cast("dict[str, Any]", v)
        if set(o) == {"$special"}:
            special = {"NaN": math.nan, "Infinity": math.inf, "-Infinity": -math.inf, "-0": -0.0}
            if o["$special"] == "undefined":
                return _UNDEFINED
            return special[o["$special"]]
        return {k: _decode(x) for k, x in o.items()}
    return v


def _plain(v: Any) -> Any:
    """Results as JSON data, the way the TS runner sees them after JSON.stringify."""
    if hasattr(v, "to_dict"):
        return _plain(v.to_dict())
    if is_dataclass(v) and not isinstance(v, type):
        return _plain({k: x for k, x in asdict(v).items() if x is not None})
    if isinstance(v, Mapping):
        return {k: _plain(x) for k, x in cast("Mapping[str, Any]", v).items()}
    if isinstance(v, (list, tuple)):
        return [_plain(x) for x in cast("Sequence[Any]", v)]
    return v


def _shape(
    actual: Sequence[SpecIssue | Mapping[str, Any]], expected: Sequence[Mapping[str, Any]]
) -> list[dict[str, Any]]:
    out: list[dict[str, Any]] = []
    for i, a in enumerate(actual):
        d = _plain(a) if isinstance(a, SpecIssue) else dict(a)
        e: Mapping[str, Any] = expected[i] if i < len(expected) else {}
        row: dict[str, Any] = {"path": d["path"], "code": d["code"]}
        for key in ("message", "line", "column"):
            if key in e:
                row[key] = d.get(key)
        if d.get("suggestion") is not None:
            row["suggestion"] = d["suggestion"]
        out.append(row)
    return out


def _fn(module: str, name: str) -> Callable[..., Any]:
    try:
        return cast("Callable[..., Any]", getattr(importlib.import_module(f"viewportai.core.{module}"), name))
    except (ImportError, AttributeError):  # pragma: no cover - only while a module is being ported
        pytest.skip(f"viewportai.core.{module}.{name} not available")


def _regex_test(pattern: str, flags: str, inputs: list[str]) -> list[bool]:
    re = _fn("_regex", "try_compile_regex")(pattern, flags)
    if isinstance(re, str):
        raise ViewportError("regex_invalid", re)
    return [re.test(s) for s in inputs]


def _glob_test(glob: str, inputs: list[str]) -> list[bool]:
    re = _fn("_matcher", "glob_to_regex")(glob)
    if isinstance(re, str):
        raise ViewportError("glob_invalid", re)
    return [re.test(s) for s in inputs]


def _json_schema(schema: object, value: object) -> object:
    c = _fn("_jsonschema", "compile_json_schema")(schema)
    if isinstance(c, list):
        problems = [{"path": p.path, "code": "schema_invalid", "message": p.message} for p in cast("list[Any]", c)]
        raise ViewportError("schema_invalid", "; ".join(p["message"] for p in problems), details={"problems": problems})
    return [{"path": e.path, "keyword": e.keyword, "message": e.message} for e in c.validate(value)]


def _wall_clock(samples: list[list[float]]) -> list[float]:
    walls = iter(s[0] for s in samples)
    monos = iter(s[1] for s in samples)
    clock = _fn("_time", "_SystemClock")(lambda: next(walls), lambda: next(monos))
    return [clock.now() for _ in samples]


def _ulid_sequence(times: list[float], random_hex: str) -> list[str]:
    now = [0.0]
    ulid_ids = _fn("_time", "UlidIds")

    class _Clock:
        def now(self) -> float:
            return now[0]

    data = bytes.fromhex(random_hex)

    def random(n: int) -> bytes:
        return data[:n]

    ids = ulid_ids(clock=_Clock(), random=random)
    out: list[str] = []
    for t in times:
        now[0] = t
        out.append(ids.next("evt"))
    return out


def _parse_path(expr: str) -> list[dict[str, Any]]:
    out: list[dict[str, Any]] = []
    for s in _fn("_path", "parse_path")(expr):
        kind = type(s).__name__.removesuffix("Selector").lower()
        row: dict[str, Any] = {"kind": kind}
        if kind == "name":
            row["name"] = s.name
        elif kind == "index":
            row["index"] = s.index
        out.append(row)
    return out


def _parse_json(text: str) -> dict[str, Any]:
    ok, value = _fn("_json", "parse_json")(text)
    return {"ok": True, "value": value} if ok else {"ok": False}


def _sign(n: int) -> int:
    return (n > 0) - (n < 0)


def _compare_code_points(a: str, b: str) -> int:
    return _sign((a > b) - (a < b))


FNS: dict[str, Callable[[list[Any], dict[str, Any]], Any]] = {
    "format_number": lambda a, _: _fn("_json", "format_number")(a[0]),
    "deep_equal": lambda a, _: _fn("_json", "deep_equal")(a[0], a[1]),
    "format_value": lambda a, _: _fn("_json", "format_value")(a[0]),
    "stable_json": lambda a, kw: _fn("_json", "stable_json")(a[0], indent=kw.get("indent")),
    "parse_json": lambda a, _: _parse_json(a[0]),
    "code_point_length": lambda a, _: _fn("_json", "code_point_length")(a[0]),
    "compare_code_points": lambda a, _: _compare_code_points(a[0], a[1]),
    "fold_case": lambda a, _: _fn("_fold", "fold_case")(a[0]),
    "edit_distance": lambda a, _: _fn("_suggest", "edit_distance")(a[0], a[1]),
    "did_you_mean": lambda a, _: _fn("_suggest", "did_you_mean")(a[0], a[1]),
    "format_path": lambda a, _: _fn("_path", "format_path")(a[0]),
    "join_path": lambda a, _: _fn("_path", "join_path")(a[0], a[1]),
    "parse_path": lambda a, _: _parse_path(a[0]),
    "query_path_nodes": lambda a, _: [
        {"path": n.path, "value": n.value} for n in _fn("_path", "query_path_nodes")(a[0], a[1])
    ],
    "regex_test": lambda a, _: _regex_test(a[0], a[1], a[2]),
    "glob_test": lambda a, _: _glob_test(a[0], a[1]),
    "in_range": lambda a, _: _fn("_range", "in_range")(a[0], a[1]),
    "format_range": lambda a, _: _fn("_range", "format_range")(a[0]),
    "range_issues": lambda a, _: _fn("_range", "range_issues")(a[0], a[1] if len(a) > 1 else ""),
    "parse_duration": lambda a, _: _fn("_duration", "parse_duration")(a[0]),
    "format_duration": lambda a, _: _fn("_duration", "format_duration")(a[0]),
    "canonical_json": lambda a, _: _fn("_canonical", "canonical_json")(a[0]),
    "canonical_digest": lambda a, _: _fn("_canonical", "canonical_digest")(a[0], a[1] if len(a) > 1 else None),
    "jcs": lambda a, _: _fn("_canonical", "jcs")(a[0]),
    "jcs_digest": lambda a, _: _fn("_canonical", "jcs_digest")(a[0]),
    "summarize": lambda a, _: _fn("_trajectory", "summarize")(Trajectory.model_validate(a[0])),
    "check_budget": lambda a, _: _fn("_trajectory", "check_budget")(a[0], a[1]),
    "iso_timestamp": lambda a, _: _fn("_time", "iso_timestamp")(a[0]),
    "round_ms": lambda a, _: _fn("_time", "round_ms")(a[0]),
    "wall_clock": lambda a, _: _wall_clock(a[0]),
    "ulid_sequence": lambda a, _: _ulid_sequence(a[0], a[1]),
    "seeded_ids": lambda a, _: [g.next(p) for g in [_fn("store", "SeededIds")(a[0])] for p in a[1]],
    "json_schema": lambda a, _: _json_schema(a[0], a[1]),
    "validate": lambda a, _: _fn("schema", "validate")(a[0], a[1]),
}


def _semantic_cases() -> Iterator[Any]:
    for f in _files("semantics"):
        doc = _read(f)
        for i, c in enumerate(doc["cases"]):
            yield pytest.param(doc["fn"], c, id=f"{f.stem}:{c.get('name', i)}")


def _error_of(err: BaseException) -> dict[str, Any]:
    if isinstance(err, SpecError):
        return {"code": err.code, "issues": list(err.issues)}
    if isinstance(err, ViewportError):
        problems = (err.details or {}).get("problems")
        return {"code": err.code, "issues": problems} if isinstance(problems, list) else {"code": err.code}
    raise err


@pytest.mark.parametrize(("fn", "case"), list(_semantic_cases()))
def test_semantics(fn: str, case: dict[str, Any]) -> None:
    adapter = FNS[fn]
    args = _decode(case.get("args", []))
    kwargs = _decode(case.get("kwargs", {}))
    if "error" in case:
        want = case["error"]
        with pytest.raises(ViewportError) as info:
            adapter(args, kwargs)
        got = _error_of(info.value)
        assert got["code"] == want["code"]
        if "issues" in want:
            assert _shape(got.get("issues") or [], want["issues"]) == want["issues"]
    else:
        got = adapter(args, kwargs)
        assert json.loads(json.dumps(_plain(got))) == case["result"]


def _matcher_cases() -> Iterator[Any]:
    for f in _files("matcher"):
        for c in _read(f)["cases"]:
            yield pytest.param(c, id=f"{f.stem}:{c['name']}")


@pytest.mark.parametrize("case", list(_matcher_cases()))
async def test_matcher(case: dict[str, Any]) -> None:
    opts: dict[str, Any] = {}
    if "at" in case:
        opts["at"] = case["at"]
    if "operators" in case:
        opts["operators"] = case["operators"]
    if "parse_json_strings" in case:
        opts["parse_json_strings"] = case["parse_json_strings"]
    if "issues" in case:
        with pytest.raises(SpecError) as info:
            compile_matcher(case["spec"], **opts)
        assert info.value.code == "core.matcher_invalid"
        assert _shape(info.value.issues, case["issues"]) == case["issues"]
        return
    m = compile_matcher(case["spec"], **opts)
    from viewportai.core._matcher import _MISSING  # pyright: ignore[reportPrivateUsage]

    value = case.get("value", _MISSING)
    requests: list[JudgeRequest] = []
    if "judge" in case:
        verdicts = [JudgeVerdict(**v) for v in case["judge"]]

        async def judge(r: JudgeRequest) -> JudgeVerdict:
            requests.append(r)
            return verdicts[len(requests) - 1]

        r = await m.amatch(value, judge=judge)
    else:
        r = m.match(value)
    assert r.status == case["status"]
    assert r.passed is (case["status"] == "pass")
    if "failures" in case:
        assert [_plain(f) for f in r.failures] == case["failures"]
    if "message" in case:
        assert r.message == case["message"]
    if "judge_requests" in case:
        assert [_plain(q) for q in requests] == case["judge_requests"]


def _schema_id(path: Path, base: str) -> str:
    return f"{path.relative_to(ROOT / base).parts[0]}/v1"


@pytest.mark.parametrize("path", _files("valid"), ids=lambda p: str(p.relative_to(ROOT)))
def test_valid(path: Path) -> None:
    assert _fn("schema", "validate")(_schema_id(path, "valid"), _read(path)) == []


@pytest.mark.parametrize("path", _files("invalid"), ids=lambda p: str(p.relative_to(ROOT)))
def test_invalid(path: Path) -> None:
    doc = _read(path)
    issues = _fn("schema", "validate")(_schema_id(path, "invalid"), doc["document"])
    assert _shape(issues, doc["issues"]) == doc["issues"]


def _yaml_cases() -> Iterator[Any]:
    for f in _files("yaml"):
        for c in _read(f)["cases"]:
            yield pytest.param(c, id=f"{f.stem}:{c['name']}")


@pytest.mark.parametrize("case", list(_yaml_cases()))
def test_yaml(case: dict[str, Any]) -> None:
    load_yaml = _fn("yaml", "load_yaml")
    if "issue" in case:
        with pytest.raises(SpecError) as info:
            load_yaml(case["text"])
        assert info.value.code == "core.yaml_invalid"
        assert _shape(info.value.issues, [case["issue"]])[0] == case["issue"]
        return
    doc = load_yaml(case["text"])
    assert doc.value == case["value"]
    for loc in case.get("locate", []):
        pos = doc.locate(tuple(loc["path"]), loc.get("part", "value"))
        assert pos is not None, loc
        assert (pos.line, pos.column) == (loc["line"], loc["column"])


# ---------------------------------------------------------------- invariant/v1 documents


def _invariant_cases() -> Iterator[Any]:
    from viewportai.core.yaml import load_yaml

    for f in sorted((ROOT / "invariants").rglob("*.yaml")):
        doc = cast("dict[str, Any]", load_yaml(f.read_text("utf-8")).value)
        for c in doc["cases"]:
            yield pytest.param(c, id=f"{f.relative_to(ROOT)}::{c['name']}")


@pytest.mark.parametrize("case", list(_invariant_cases()))
def test_invariants(case: dict[str, Any]) -> None:
    """Core only parses: replay cases load (their verdicts are for HITL and Evals), invalid ones list exact issues."""
    from viewportai.core.invariants import parse_invariants

    if "issues" not in case:
        parse_invariants(case["invariants"], at=["invariants"])
        validate = _fn("schema", "validate")
        for inv in case["invariants"]:  # the schema and the parser agree on every valid document
            assert validate("invariant/v1", inv) == []
        return
    with pytest.raises(SpecError) as info:
        parse_invariants(case["invariants"], at=["invariants"])
    assert info.value.code == "core.invariant_invalid"
    assert _shape(info.value.issues, case["issues"]) == case["issues"]


# ---------------------------------------------------------------- durable trajectories (stitch/)


def _stitch_cases() -> Iterator[Any]:
    for c in _read(ROOT / "stitch" / "stitch.json")["cases"]:
        yield pytest.param(c, id=c["name"])


@pytest.mark.parametrize("case", list(_stitch_cases()))
def test_stitch(case: dict[str, Any]) -> None:
    """Records in, the stitched trajectory out: every key of `expect` equals the same key of the trajectory's JSON."""
    from viewportai.core._json import stable_json
    from viewportai.core.store import stitch

    got = stitch(case["records"]).to_dict()
    picked = {k: got.get(k) for k in case["expect"]}
    assert stable_json(picked) == stable_json(case["expect"])
