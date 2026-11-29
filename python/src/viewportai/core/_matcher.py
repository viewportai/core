"""The Matcher engine (matcher/v1). One engine shared by Evals expectations and HITL policy conditions, twin of
``ts/src/matcher.ts``. Conformance vectors pin verdicts, failure paths and messages.

    literal               deep equality
    [m1, m2]              an array of the same length, element by element
    {op: ..., ...}        every operator passes (all keys are operators)
    {field: m, ...}       partial field pattern (no key is an operator)

Specs are validated once by ``compile_matcher`` (did-you-mean, RE2, JSONPath, typo detection). A compiled matcher
is immutable and safe to share across threads and tasks.

Evaluation is tri-state with Kleene logic. ``unknown`` means a typed operator met the wrong JSON type (``gt`` on a
string, ``fields`` on an array) or a JSON-in-string value did not parse; ``fail`` means the question was answered
no, including every check against a missing value. AND (operator objects, field patterns, arrays, ``all_of``):
fail > unknown > pass. OR (``any_of``, ``contains`` over arrays): pass > unknown > fail. ``not`` swaps pass and
fail and keeps unknown.
"""

from __future__ import annotations

import json
import math
import operator
import re
from collections.abc import Awaitable, Callable, Generator, Iterable, Mapping, Sequence, Sized
from dataclasses import dataclass, field
from types import MappingProxyType
from typing import Final, Literal, TypeAlias, cast

from ._errors import SpecError, SpecIssue, ViewportError
from ._fold import fold_case
from ._json import (
    MISSING,
    as_number,
    deep_equal,
    format_number,
    format_value,
    is_array,
    is_integer,
    is_number,
    is_unsafe_integer,
    json_type,
    parse_json,
    quote,
    to_json_value,
)
from ._jsonschema import CompiledJsonSchema, compile_json_schema
from ._path import JsonPathSelector, PathSegment, format_path, join_path, select_nodes, static_prefix, try_parse_path
from ._range import Range, format_range, in_range, range_issues
from ._regex import CompiledRegex, try_compile_regex
from ._suggest import did_you_mean, edit_distance

__all__ = [
    "MATCHER_OPERATORS",
    "CompiledMatcher",
    "Judge",
    "JudgeRequest",
    "JudgeVerdict",
    "MatchFailure",
    "MatchResult",
    "MatchStatus",
    "Matcher",
    "MatcherOperator",
    "amatch",
    "compile_matcher",
    "glob_to_regex",
    "match",
]

Matcher: TypeAlias = object
"""A matcher spec: plain data (``None``, bool, number, str, list, dict), identical in YAML, JSON, Python and TS."""

MatcherOperator: TypeAlias = Literal[
    "equals",
    "fields",
    "is",
    "exists",
    "len",
    "gt",
    "gte",
    "lt",
    "lte",
    "contains",
    "not_contains",
    "icontains",
    "starts_with",
    "ends_with",
    "regex",
    "glob",
    "json_schema",
    "jsonpath",
    "any_of",
    "all_of",
    "not",
    "judge",
]

MATCHER_OPERATORS: Final[tuple[MatcherOperator, ...]] = (
    "equals",
    "fields",
    "is",
    "exists",
    "len",
    "gt",
    "gte",
    "lt",
    "lte",
    "contains",
    "not_contains",
    "icontains",
    "starts_with",
    "ends_with",
    "regex",
    "glob",
    "json_schema",
    "jsonpath",
    "any_of",
    "all_of",
    "not",
    "judge",
)
"""Every operator, in evaluation order."""

_OPERATORS: Final = frozenset(MATCHER_OPERATORS)
_TYPES: Final = ("string", "number", "integer", "boolean", "object", "array", "null")
_OLD_NAMES: Final = {"type": "is", "path": "jsonpath", "length": "len", "schema": "json_schema"}
"""Operator names before matcher/v1 was finalized. Used only for hints."""
_TYPO_CANDIDATES: Final = tuple(o for o in MATCHER_OPERATORS if len(o) >= 5)
_LOGICAL: Final = frozenset({"exists", "not", "any_of", "all_of"})
_SURROGATE: Final = re.compile("[\ud800-\udfff]")


def _normalize(key: str) -> str:
    return key.lower().replace("_", "").replace("-", "")


_OPERATOR_FORMS: Final = {_normalize(o): o for o in MATCHER_OPERATORS}


def _has_lone_surrogate(s: str) -> bool:
    """Python strings hold code points, so any surrogate is unpaired. TypeScript checks for unpaired halves."""
    return _SURROGATE.search(s) is not None


# ---------------------------------------------------------------- results and judges

MatchStatus: TypeAlias = Literal["pass", "fail", "unknown"]
"""``pass``, ``fail``, or ``unknown`` (undecidable: a typed operator met the wrong JSON type)."""


@dataclass(frozen=True, slots=True)
class MatchFailure:
    """Why (part of) a value did not match."""

    path: str
    """Concrete location inside the value (``items[2].id``), ``""`` for the value itself."""
    status: Literal["fail", "unknown"]
    """``fail`` (answered no) or ``unknown`` (could not be decided)."""
    operator: str
    """The operator that failed: ``equals`` for literals, ``exists`` for missing values, ``fields`` or ``array``
    for shapes."""
    message: str
    """What went wrong. Identical across languages."""


@dataclass(frozen=True, slots=True)
class MatchResult:
    """The outcome of a match. Truthy only when ``status == "pass"``, so ``assert match(spec, value)`` works."""

    status: MatchStatus
    failures: tuple[MatchFailure, ...] = ()

    @property
    def passed(self) -> bool:
        """``status == "pass"``. HITL treats ``unknown`` as matching deny and ask rules, not allow rules."""
        return self.status == "pass"

    @property
    def message(self) -> str:
        """Failures, one per line (``path: message``), or ``matched``."""
        if self.status == "pass":
            return "matched"
        return "\n".join(
            f"{f.path + ': ' if f.path else ''}{f.message}{' (undecidable)' if f.status == 'unknown' else ''}"
            for f in self.failures
        )

    def __bool__(self) -> bool:
        return self.passed

    def __repr__(self) -> str:
        if self.passed:
            return "MatchResult(status='pass')"
        return f"MatchResult(status={self.status!r}, message={self.message!r})"


@dataclass(frozen=True, slots=True)
class JudgeRequest:
    """What a Judge is asked to grade."""

    rubric: str
    judge: str
    """The judge name the spec asked for (``default`` when omitted)."""
    value: object
    """The value under judgment."""
    path: str
    """Where the value is, in failure-path notation."""
    threshold: float | None = None
    options: Mapping[str, object] | None = None


@dataclass(frozen=True, slots=True)
class JudgeVerdict:
    """A judge's answer. When the spec has a ``threshold`` and the verdict a ``score``, the score decides."""

    passed: bool
    score: float | None = None
    """0 to 1."""
    reason: str | None = None


Judge: TypeAlias = Callable[[JudgeRequest], Awaitable[JudgeVerdict]]
"""Grades ``judge`` operators. Core ships no LLM code; Viewport Evals provides LLM judges."""

# ---------------------------------------------------------------- compiled form


@dataclass(frozen=True, slots=True)
class _Literal:
    value: object


@dataclass(frozen=True, slots=True)
class _Array:
    items: tuple[_Node, ...]


@dataclass(frozen=True, slots=True)
class _Fields:
    fields: tuple[tuple[str, _Node], ...]


@dataclass(frozen=True, slots=True)
class _Op:
    """One compiled operator. ``arg`` holds the operand in its compiled form."""

    op: MatcherOperator
    arg: object
    raw: object = None
    text: bool = False
    """``json_schema`` only: whether the schema's top-level ``type`` is exactly ``"string"``."""
    path: bool = False
    """``glob`` only: the pattern has a ``/``, so values are normalized lexically before matching."""


@dataclass(frozen=True, slots=True)
class _Ops:
    ops: tuple[_Op, ...]


_Node: TypeAlias = "_Literal | _Array | _Fields | _Ops"


@dataclass(frozen=True, slots=True)
class _JsonPath:
    expr: str
    selectors: tuple[JsonPathSelector, ...]
    node: _Node


@dataclass(frozen=True, slots=True)
class _JudgeSpec:
    rubric: str
    judge: str | None
    threshold: float | None
    options: Mapping[str, object] | None


class _NeverRegex:
    def test(self, text: str) -> bool:  # pragma: no cover - only reachable after a compile error was reported
        return False


class _NoSchema:
    def validate(self, value: object) -> list[object]:  # pragma: no cover - see _NeverRegex
        return []


def _is_map(v: object) -> bool:
    """A JSON object. A plain bool (not a TypeGuard) keeps the value typed as ``object`` for strict checkers."""
    return isinstance(v, Mapping)


def _obj(v: object) -> Mapping[str, object]:
    return cast("Mapping[str, object]", v)


def _seq(v: object) -> Sequence[object]:
    return cast("Sequence[object]", v)


class _Compiler:
    def __init__(self, at: str, allowed: frozenset[str] | None, parse: bool = True) -> None:
        self.at = at
        self.allowed = allowed
        self.parse = parse
        self.issues: list[SpecIssue] = []
        self.uses_judge = False

    def issue(self, segs: Sequence[PathSegment], code: str, message: str, suggestion: str | None = None) -> None:
        self.issues.append(
            SpecIssue(path=join_path(self.at, format_path(segs)), code=code, message=message, suggestion=suggestion)
        )

    def type_issue(self, segs: Sequence[PathSegment], expected: str, v: object) -> None:
        self.issue(segs, "type", f"expected {expected}, got {json_type(v)}")

    def check_json(self, v: object, segs: list[PathSegment]) -> None:
        """Walk any JSON operand for integers both languages cannot represent."""
        if is_unsafe_integer(v):
            self.issue(segs, "unsafe_integer", "integer outside +/-(2^53 - 1); quote it as a string")
        elif isinstance(v, float) and not math.isfinite(v):
            self.issue(segs, "type", "expected a finite number")
        elif is_array(v):
            for i, x in enumerate(_seq(v)):
                self.check_json(x, [*segs, i])
        elif _is_map(v):
            for k, x in _obj(v).items():
                self.check_json(x, [*segs, k])

    def node(self, spec: object, segs: list[PathSegment]) -> _Node:
        if is_array(spec):
            return _Array(tuple(self.node(s, [*segs, i]) for i, s in enumerate(_seq(spec))))
        if _is_map(spec):
            obj = _obj(spec)
            keys = list(obj)
            ops = [k for k in keys if k in _OPERATORS]
            if not ops:
                return self.pattern(obj, keys, segs, lint=True)
            for k in keys:
                if k not in _OPERATORS:
                    self.issue(
                        [*segs, k],
                        "mixed_keys",
                        "not an operator; an object that uses operators cannot also list fields"
                        " (wrap fields in `fields`)",
                        _OLD_NAMES.get(k) or did_you_mean(k, MATCHER_OPERATORS),
                    )
            if self.allowed is not None:
                for o in ops:
                    if o not in self.allowed:
                        self.issue([*segs, o], "operator_not_allowed", f'operator "{o}" is not allowed here')
            return _Ops(tuple(self.op(o, obj[o], [*segs, o]) for o in MATCHER_OPERATORS if o in obj))
        if spec is None or isinstance(spec, (str, bool, int, float)):
            self.check_json(spec, segs)
            return _Literal(spec)
        self.issue(segs, "type", f"expected a JSON value, got {json_type(spec)}")
        return _Literal(None)

    def pattern(self, spec: Mapping[str, object], keys: list[str], segs: list[PathSegment], *, lint: bool) -> _Fields:
        fields: list[tuple[str, _Node]] = []
        for k in keys:
            if lint:
                hint = self.suspicious(k, spec[k])
                if hint is not None:
                    self.issue([*segs, k], "suspicious_key", hint[0], hint[1])
                    continue
            fields.append((k, self.node(spec[k], [*segs, k])))
        return _Fields(tuple(fields))

    def suspicious(self, key: str, operand: object) -> tuple[str, str] | None:
        """A field-pattern key that is almost certainly a misspelled or renamed operator. ``fields`` skips this."""
        renamed = _OLD_NAMES.get(key)
        if renamed is not None and _old_name_shape(key, operand):
            return (
                f'"{key}" is a field pattern here, but its value looks like the operator "{renamed}"; '
                f'to match a field named "{key}", use {{ fields: {{ {key}: ... }} }}',
                renamed,
            )
        normalized = _OPERATOR_FORMS.get(_normalize(key))
        if normalized is not None:
            return (
                f'looks like the operator "{normalized}" written differently; '
                f'to match a field named "{key}", use {{ fields: {{ {key}: ... }} }}',
                normalized,
            )
        for op in _TYPO_CANDIDATES:
            if edit_distance(key, op) == 1:
                return (
                    "looks like a misspelled operator; "
                    f'to match a field named "{key}", use {{ fields: {{ {key}: ... }} }}',
                    op,
                )
        return None

    def op(self, name: MatcherOperator, v: object, segs: list[PathSegment]) -> _Op:
        def text() -> str:
            if not isinstance(v, str):
                self.type_issue(segs, "string", v)
                return ""
            if _has_lone_surrogate(v):
                self.issue(segs, "type", "expected a well-formed string")
            return v

        def num() -> float:
            if not is_number(v):
                self.type_issue(segs, "number", v)
                return 0
            self.check_json(v, segs)
            return as_number(cast("int | float", v))

        def nodes() -> tuple[_Node, ...]:
            if not is_array(v):
                self.type_issue(segs, "array", v)
                return ()
            items = _seq(v)
            if not items:
                self.issue(segs, "min_items", "expected at least 1 item")
            return tuple(self.node(m, [*segs, i]) for i, m in enumerate(items))

        if name == "equals":
            self.check_json(v, segs)
            return _Op(name, v)
        if name == "fields":
            if not _is_map(v):
                self.type_issue(segs, "object", v)
                return _Op(name, _Fields(()))
            return _Op(name, self.pattern(_obj(v), list(_obj(v)), segs, lint=False))
        if name == "is":
            if not isinstance(v, str) or v not in _TYPES:
                self.issue(segs, "enum", f"expected one of {', '.join(quote(t) for t in _TYPES)}")
            return _Op(name, v if isinstance(v, str) else "")
        if name == "exists":
            if not isinstance(v, bool):
                self.type_issue(segs, "boolean", v)
            return _Op(name, v is True)
        if name == "len":
            issues = range_issues(v, join_path(self.at, format_path(segs)))
            self.issues.extend(issues)
            return _Op(name, 0 if issues else v)
        if name in ("gt", "gte", "lt", "lte"):
            return _Op(name, num())
        if name in ("contains", "not_contains", "not"):
            if name != "not" and isinstance(v, str) and _has_lone_surrogate(v):
                self.issue(segs, "type", "expected a well-formed string")
            return _Op(name, self.node(v, segs), v)
        if name == "icontains":
            needle = text()
            return _Op(name, fold_case(needle), needle)
        if name in ("starts_with", "ends_with"):
            return _Op(name, text())
        if name == "regex":
            return _Op(name, self.regex(v, segs))
        if name == "glob":
            pattern = text()
            # A pattern with a "/" is a path glob: values are normalized lexically before matching (normalize_path).
            path = "/" in pattern
            if path and ".." in pattern.split("/"):
                self.issue(segs, "glob_invalid", 'invalid glob: a path glob may not contain a ".." segment')
                return _Op(name, _NeverRegex(), pattern, path=path)
            rx = glob_to_regex(cast("str", normalize_path(pattern)), path=True) if path else glob_to_regex(pattern)
            if isinstance(rx, str):
                self.issue(segs, "glob_invalid", rx)
                return _Op(name, _NeverRegex(), pattern, path=path)
            return _Op(name, rx, pattern, path=path)
        if name == "json_schema":
            if not _is_map(v):
                self.type_issue(segs, "object", v)
                return _Op(name, _NoSchema(), self.parse)
            compiled = compile_json_schema(v)
            if isinstance(compiled, list):
                base = join_path(self.at, format_path(segs))
                for p in compiled:
                    self.issues.append(
                        SpecIssue(path=join_path(base, p.path), code="schema_invalid", message=p.message)
                    )
                return _Op(name, _NoSchema(), self.parse)
            return _Op(name, compiled, self.parse, cast("Mapping[str, object]", v).get("type") == "string")
        if name == "jsonpath":
            if not _is_map(v):
                self.type_issue(segs, "object", v)
                return _Op(name, (), self.parse)
            paths: list[_JsonPath] = []
            for expr, sub in _obj(v).items():
                parsed = try_parse_path(expr)
                node = self.node(sub, [*segs, expr])
                if isinstance(parsed, str):
                    self.issue([*segs, expr], "path_invalid", parsed)
                else:
                    paths.append(_JsonPath(expr, tuple(parsed), node))
            return _Op(name, tuple(paths), self.parse)
        if name in ("any_of", "all_of"):
            return _Op(name, nodes())
        return _Op(name, self.judge(v, segs))

    def regex(self, v: object, segs: list[PathSegment]) -> CompiledRegex | _NeverRegex:
        pattern = ""
        flags = ""
        if isinstance(v, str):
            pattern = v
            if _has_lone_surrogate(v):
                self.issue(segs, "type", "expected a well-formed string")
                return _NeverRegex()
        elif _is_map(v):
            o = _obj(v)
            for k in o:
                if k not in ("pattern", "flags"):
                    self.issue([*segs, k], "unknown_key", "unknown key", did_you_mean(k, ["flags", "pattern"]))
            if "pattern" not in o:
                self.issue([*segs, "pattern"], "required", "missing")
            elif not isinstance(o["pattern"], str):
                self.type_issue([*segs, "pattern"], "string", o["pattern"])
            else:
                pattern = o["pattern"]
            if "flags" in o and not isinstance(o["flags"], str):
                self.type_issue([*segs, "flags"], "string", o["flags"])
            elif isinstance(o.get("flags"), str):
                flags = cast("str", o["flags"])
        else:
            self.type_issue(segs, "string or object", v)
        rx = try_compile_regex(pattern, flags)
        if isinstance(rx, str):
            self.issue(segs, "regex_invalid", rx)
            return _NeverRegex()
        return rx

    def judge(self, v: object, segs: list[PathSegment]) -> _JudgeSpec:
        self.uses_judge = True
        if not _is_map(v):
            self.type_issue(segs, "object", v)
            return _JudgeSpec("", None, None, None)
        o = _obj(v)
        allowed = ("judge", "options", "rubric", "threshold")
        for k in o:
            if k not in allowed:
                self.issue([*segs, k], "unknown_key", "unknown key", did_you_mean(k, allowed))
        rubric = o.get("rubric")
        if "rubric" not in o:
            self.issue([*segs, "rubric"], "required", "missing")
        elif not isinstance(rubric, str):
            self.type_issue([*segs, "rubric"], "string", rubric)
        elif rubric == "":
            self.issue([*segs, "rubric"], "min_length", "expected at least 1 character")
        threshold = o.get("threshold")
        if "threshold" in o:
            if not is_number(threshold):
                self.type_issue([*segs, "threshold"], "number", threshold)
            elif cast("float", threshold) < 0:
                self.issue([*segs, "threshold"], "minimum", "expected >= 0")
            elif cast("float", threshold) > 1:
                self.issue([*segs, "threshold"], "maximum", "expected <= 1")
        name = o.get("judge")
        if "judge" in o and (not isinstance(name, str) or name == ""):
            if isinstance(name, str):
                self.issue([*segs, "judge"], "min_length", "expected at least 1 character")
            else:
                self.issue([*segs, "judge"], "type", f"expected string, got {json_type(name)}")
        options = o.get("options")
        if "options" in o and not _is_map(options):
            self.type_issue([*segs, "options"], "object", options)
        return _JudgeSpec(
            rubric if isinstance(rubric, str) else "",
            name if isinstance(name, str) else None,
            cast("float", threshold) if is_number(threshold) else None,
            _obj(options) if _is_map(options) else None,
        )


def _old_name_shape(key: str, v: object) -> bool:
    if key == "type":
        return isinstance(v, str) and v in _TYPES
    if not _is_map(v) or len(_obj(v)) == 0:
        return False
    keys = list(_obj(v))
    if key == "path":
        return all(k.startswith("$") for k in keys)
    if key == "length":
        return all(k in ("min", "max") for k in keys)
    # key == "schema"
    return "$schema" in keys or ("type" in keys and ("properties" in keys or "items" in keys or "required" in keys))


_GLOB_SPECIAL: Final = frozenset("\\.+*?()|[]{}^$-")


def normalize_path(text: str) -> str | None:
    """Lexical path normalization for path globs, with no filesystem access and no symlink resolution: repeated "/"
    collapse, "." segments drop, ".." removes the segment before it, and a trailing "/" drops. Returns ``None`` when
    ".." would climb above the root ("/..") or above the start of a relative path ("a/../.."): the value is outside
    anything the pattern can name, so the glob is undecidable and fails closed. Only "/" separates segments; a
    backslash, "%2e%2e" or any other spelling is literal text. An empty relative result is "."."""
    out: list[str] = []
    for seg in text.split("/"):
        if seg in ("", "."):
            continue
        if seg != "..":
            out.append(seg)
        elif not out:
            return None
        else:
            out.pop()
    joined = "/".join(out)
    if text.startswith("/"):
        return "/" + joined
    return joined or "."


def glob_to_regex(glob: str, path: bool = False) -> CompiledRegex | str:
    """Translate a glob to an anchored RE2 pattern, or return an error message.

    ``*`` matches any run (including none and newlines), ``?`` one code point, ``[...]`` a class (``!`` or ``^``
    first negates, ``a-z`` ranges, ``]`` first is literal), ``\\x`` the literal x. With ``path``, ``*``, ``?`` and
    negated classes stay inside one segment (never match ``/``), ``**`` matches across segments, and a ``**/``
    segment also matches no segment at all (``/a/**/b`` matches ``/a/b``).
    """

    def lit(c: str) -> str:
        return f"\\{c}" if c in _GLOB_SPECIAL else c

    chars = glob
    out = ""
    i = 0
    n = len(chars)
    while i < n:
        c = chars[i]
        if c == "*" and path:
            j = i
            while j + 1 < n and chars[j + 1] == "*":
                j += 1
            if j == i:
                out += "[^/]*"
            elif j + 1 < n and chars[j + 1] == "/" and (i == 0 or chars[i - 1] == "/"):
                out += "(?:.*/)?"
                j += 1
            else:
                out += ".*"
            i = j
        elif c == "*":
            out += ".*"
        elif c == "?":
            out += "[^/]" if path else "."
        elif c == "\\":
            if i + 1 >= n:
                return "invalid glob: trailing backslash"
            i += 1
            out += lit(chars[i])
        elif c == "[":
            j = i + 1
            cls = ""
            if j < n and chars[j] in ("!", "^"):
                cls += "^"
                j += 1
            first = True
            while j < n:
                d = chars[j]
                if d == "]" and not first:
                    break
                first = False
                if d == "\\":
                    if j + 1 >= n:
                        return "invalid glob: trailing backslash"
                    j += 1
                    cls += lit(chars[j])
                elif d == "-" and cls not in ("", "^") and j + 1 < n and chars[j + 1] != "]":
                    cls += "-"
                else:
                    cls += lit(d)
                j += 1
            if j >= n:
                return f'invalid glob: unclosed "[" at position {_utf16_index(glob, i)}'
            out += f"[{cls}{'/' if path and cls.startswith('^') else ''}]"
            i = j
        else:
            out += lit(c)
        i += 1
    compiled = try_compile_regex(f"^(?:{out})$", "s")
    if isinstance(compiled, str):
        return f"invalid glob: {compiled}"
    return CompiledRegex(glob, "", compiled._search)  # pyright: ignore[reportPrivateUsage]


def _utf16_index(s: str, i: int) -> int:
    """TypeScript counts glob positions in code points (Array.from), so the index is already right."""
    del s
    return i


# ---------------------------------------------------------------- evaluation


_MISSING: Final = MISSING

_Eval: TypeAlias = Generator[JudgeRequest, JudgeVerdict, MatchStatus]


def _and(a: MatchStatus, b: MatchStatus) -> MatchStatus:
    if a == "fail" or b == "fail":
        return "fail"
    if a == "unknown" or b == "unknown":
        return "unknown"
    return "pass"


def _or(a: MatchStatus, b: MatchStatus) -> MatchStatus:
    if a == "pass" or b == "pass":
        return "pass"
    if a == "unknown" or b == "unknown":
        return "unknown"
    return "fail"


def _negate(a: MatchStatus) -> MatchStatus:
    return "fail" if a == "pass" else "pass" if a == "fail" else "unknown"


def _show(v: object) -> str:
    return "nothing" if v is _MISSING else format_value(v)


def _record(
    out: list[MatchFailure], at: Sequence[PathSegment], operator: str, status: Literal["fail", "unknown"], message: str
) -> MatchStatus:
    out.append(MatchFailure(format_path(at), status, operator, message))
    return status


def _eval_node(node: _Node, v: object, at: list[PathSegment], out: list[MatchFailure]) -> _Eval:
    if isinstance(node, _Literal):
        if v is _MISSING:
            return _record(out, at, "exists", "fail", "missing")
        if deep_equal(v, node.value):
            return "pass"
        return _record(out, at, "equals", "fail", f"expected {format_value(node.value)}, got {format_value(v)}")
    if isinstance(node, _Array):
        if v is _MISSING:
            return _record(out, at, "exists", "fail", "missing")
        if not is_array(v):
            return _record(out, at, "array", "unknown", f"expected an array, got {format_value(v)}")
        items = _seq(v)
        if len(items) != len(node.items):
            return _record(
                out,
                at,
                "array",
                "fail",
                f"expected {format_number(len(node.items))} item{'' if len(node.items) == 1 else 's'}, "
                f"got {format_number(len(items))}",
            )
        status: MatchStatus = "pass"
        for i, sub in enumerate(node.items):
            status = _and(status, (yield from _eval_node(sub, items[i], [*at, i], out)))
        return status
    if isinstance(node, _Fields):
        if v is _MISSING:
            return _record(out, at, "exists", "fail", "missing")
        return (yield from _eval_fields(node, v, at, out))
    return (yield from _eval_ops(node.ops, v, at, out))


def _eval_fields(node: _Fields, v: object, at: list[PathSegment], out: list[MatchFailure]) -> _Eval:
    if not _is_map(v):
        return _record(out, at, "fields", "unknown", f"expected an object, got {format_value(v)}")
    obj = _obj(v)
    status: MatchStatus = "pass"
    for k, sub in node.fields:
        child = obj.get(k, _MISSING)
        status = _and(status, (yield from _eval_node(sub, child, [*at, k], out)))
    return status


def _probe(node: _Node, v: object, at: list[PathSegment]) -> _Eval:
    """Evaluate without recording, for ``not``, ``any_of`` and ``contains``."""
    return (yield from _eval_node(node, v, at, []))


_JSON_TEXT: Final = "JSON text, not parsed here"
# JavaScript's \s, which is what TypeScript tests with (Python's differs on a few control and format characters).
_JS_SPACE_THEN_OPEN: Final = re.compile(
    "[\t\n\v\f\r \u00a0\u1680\u2000-\u200a\u2028\u2029\u202f\u205f\u3000\ufeff]*[\\[{]"
)


def _is_json_text(v: object, parse: bool) -> bool:
    """A string holding a JSON object or array, met by a matcher compiled not to parse strings."""
    return not parse and isinstance(v, str) and _JS_SPACE_THEN_OPEN.match(v) is not None and parse_json(v)[0]


def _json_document(v: object, parse: bool) -> tuple[bool, object]:
    """``json_schema`` and ``jsonpath`` read strings as JSON documents, unless compiled not to. A JSON string with a
    duplicate key is undecidable, as the YAML loader refuses one: a parser downstream that keeps the first key would
    act on a value the policy never saw."""
    if not parse or not isinstance(v, str):
        return True, v
    ok, doc = parse_json(v)
    if ok and _has_duplicate_keys(v):
        return False, None
    return ok, doc


class _DuplicateKeyError(ValueError):
    pass


def _no_duplicates(pairs: list[tuple[str, object]]) -> dict[str, object]:
    out: dict[str, object] = {}
    for k, x in pairs:
        if k in out:
            raise _DuplicateKeyError(k)
        out[k] = x
    return out


def _has_duplicate_keys(text: str) -> bool:
    try:
        json.loads(text, object_pairs_hook=_no_duplicates)
    except _DuplicateKeyError:
        return True
    except (ValueError, RecursionError):
        return False
    return False


_COMPARE: Final[Mapping[str, tuple[Callable[[float, float], bool], str]]] = {
    "gt": (operator.gt, ">"),
    "gte": (operator.ge, ">="),
    "lt": (operator.lt, "<"),
    "lte": (operator.le, "<="),
}


def _eval_ops(ops: tuple[_Op, ...], v: object, at: list[PathSegment], out: list[MatchFailure]) -> _Eval:
    status: MatchStatus = "pass"

    def bad(operator: str, s: Literal["fail", "unknown"], message: str) -> None:
        nonlocal status
        status = _and(status, _record(out, at, operator, s, message))

    reported_missing = False
    for o in ops:
        if v is _MISSING and o.op not in _LOGICAL:
            if not reported_missing:
                bad("exists", "fail", "missing")
            reported_missing = True
            continue
        name = o.op
        if name == "equals":
            if not deep_equal(v, o.arg):
                bad("equals", "fail", f"expected {format_value(o.arg)}, got {format_value(v)}")
        elif name == "fields":
            status = _and(status, (yield from _eval_fields(cast("_Fields", o.arg), v, at, out)))
        elif name == "is":
            ok = is_integer(v) if o.arg == "integer" else json_type(v) == o.arg
            if not ok:
                bad("is", "fail", f"expected {o.arg}, got {json_type(v)}")
        elif name == "exists":
            if o.arg and v is _MISSING:
                if not reported_missing:
                    bad("exists", "fail", "missing")
                reported_missing = True
            elif not o.arg and v is not _MISSING:
                bad("exists", "fail", f"expected nothing, got {format_value(v)}")
        elif name == "len":
            length = len(cast("Sized", v)) if isinstance(v, str) or is_array(v) or _is_map(v) else None  # code points
            if length is None:
                bad("len", "unknown", f"expected a string, array or object, got {format_value(v)}")
            elif not in_range(length, cast("Range", o.arg)):
                bad("len", "fail", f"expected length {format_range(cast('Range', o.arg))}, got {format_number(length)}")
        elif name in _COMPARE:
            if not is_number(v):
                bad(name, "unknown", f"expected a number, got {format_value(v)}")
                continue
            fn, sym = _COMPARE[name]
            num = as_number(cast("int | float", v))
            bound = cast("float", o.arg)
            if not fn(num, bound):
                bad(name, "fail", f"expected {sym} {format_number(bound)}, got {format_number(num)}")
        elif name in ("contains", "not_contains"):
            found: MatchStatus
            if isinstance(v, str) and _has_lone_surrogate(v):
                bad(name, "unknown", f"expected a well-formed string, got {format_value(v)}")
                continue
            if isinstance(v, str):
                found = ("pass" if o.raw in v else "fail") if isinstance(o.raw, str) else "unknown"
            elif is_array(v):
                found = "fail"
                for i, x in enumerate(_seq(v)):
                    found = _or(found, (yield from _probe(cast("_Node", o.arg), x, [*at, i])))
                    if found == "pass":
                        break
            else:
                found = "unknown"
            s = found if name == "contains" else _negate(found)
            if s == "pass":
                continue
            if found == "unknown" and not isinstance(v, str) and not is_array(v):
                bad(name, "unknown", f"expected a string or array, got {format_value(v)}")
            elif found == "unknown" and isinstance(v, str):
                bad(name, "unknown", f"expected a string to look for in a string, got {format_value(o.raw)}")
            else:
                prefix = "" if name == "contains" else "not "
                bad(
                    name,
                    s,
                    f"expected {prefix}to contain {format_value(o.raw)}, got {format_value(v)}",
                )
        elif name in ("icontains", "starts_with", "ends_with", "regex", "glob"):
            if not isinstance(v, str):
                bad(name, "unknown", f"expected a string, got {format_value(v)}")
                continue
            if _has_lone_surrogate(v):
                bad(name, "unknown", f"expected a well-formed string, got {format_value(v)}")
                continue
            if name == "icontains":
                if cast("str", o.arg) not in fold_case(v):
                    bad(name, "fail", f"expected to contain {format_value(o.raw)} ignoring case, got {format_value(v)}")
            elif name == "starts_with":
                if not v.startswith(cast("str", o.arg)):
                    bad(name, "fail", f"expected to start with {format_value(o.arg)}, got {format_value(v)}")
            elif name == "ends_with":
                if not v.endswith(cast("str", o.arg)):
                    bad(name, "fail", f"expected to end with {format_value(o.arg)}, got {format_value(v)}")
            elif name == "regex":
                rx = cast("CompiledRegex", o.arg)
                if not rx.test(v):
                    bad(name, "fail", f"expected to match /{rx.pattern}/{rx.flags}, got {format_value(v)}")
            elif "\0" in v:
                bad(name, "unknown", f"expected a string without NUL characters, got {format_value(v)}")
            else:
                subject = normalize_path(v) if o.path else v
                if o.path and cast("str", o.raw).startswith("/") and not v.startswith("/"):
                    bad(name, "unknown", f"expected an absolute path, got {format_value(v)}")
                elif subject is None:
                    bad(name, "unknown", f"expected a path that stays inside its root, got {format_value(v)}")
                elif not cast("CompiledRegex", o.arg).test(subject):
                    bad(name, "fail", f"expected to match glob {format_value(o.raw)}, got {format_value(v)}")
        elif name == "json_schema":
            ok, doc = _json_document(v, o.raw is not False)
            if not ok:
                bad(name, "unknown", f"expected JSON, got {format_value(v)}")
                continue
            errors = cast("CompiledJsonSchema", o.arg).validate(doc)
            # Not parsing a string that holds a JSON object or array: undecidable (both pass and fail), so neither a
            # deny nor an allow rule written for the object can be satisfied by its text. Only ``type: string`` decides.
            hidden = _is_json_text(v, o.raw is not False) and not (o.text and not errors)
            if hidden and not errors:
                bad(name, "unknown", _JSON_TEXT)
            elif errors and errors[0].keyword == "limit":
                bad(name, "unknown", f"could not decide: {errors[0].message}")
            elif errors:
                e = errors[0]
                more = f" (and {format_number(len(errors) - 1)} more)" if len(errors) > 1 else ""
                where = f"{e.path}: " if e.path else ""
                why = f"does not match the schema: {where}{e.message}{more}"
                bad(name, "unknown", f"{why} ({_JSON_TEXT})") if hidden else bad(name, "fail", why)
        elif name == "jsonpath":
            ok, doc = _json_document(v, o.raw is not False)
            if not ok or _is_json_text(v, o.raw is not False):
                bad(name, "unknown", f"expected JSON, got {format_value(v)}" if not ok else _JSON_TEXT)
                continue
            for p in cast("tuple[_JsonPath, ...]", o.arg):
                selected = select_nodes(doc, p.selectors)
                if not selected:
                    status = _and(
                        status, (yield from _eval_node(p.node, _MISSING, [*at, *static_prefix(p.selectors)], out))
                    )
                for n in selected:
                    status = _and(status, (yield from _eval_node(p.node, n.value, [*at, *n.segments], out)))
        elif name == "any_of":
            subs = cast("tuple[_Node, ...]", o.arg)
            s = "fail"
            for sub in subs:
                s = _or(s, (yield from _probe(sub, v, at)))
                if s == "pass":
                    break
            if s != "pass":
                bad(name, s, f"expected to match any of {format_number(len(subs))} matchers, got {_show(v)}")
        elif name == "all_of":
            for sub in cast("tuple[_Node, ...]", o.arg):
                status = _and(status, (yield from _eval_node(sub, v, at, out)))
        elif name == "not":
            s = _negate((yield from _probe(cast("_Node", o.arg), v, at)))
            if s != "pass":
                message = (
                    f"cannot decide {format_value(o.raw)} for {_show(v)}"
                    if s == "unknown"
                    else f"expected not to match {format_value(o.raw)}, got {_show(v)}"
                )
                bad(name, s, message)
        else:  # judge
            spec = cast("_JudgeSpec", o.arg)
            request = JudgeRequest(
                rubric=spec.rubric,
                judge=spec.judge or "default",
                value=None if v is _MISSING else v,
                path=format_path(at),
                threshold=spec.threshold,
                options=spec.options,
            )
            verdict = yield request
            # A judge is foreign code (often an LLM wrapper): `passed="false"` must not read as a pass.
            if (
                not isinstance(verdict, JudgeVerdict)  # pyright: ignore[reportUnnecessaryIsInstance]
                or not isinstance(verdict.passed, bool)  # pyright: ignore[reportUnnecessaryIsInstance]
                or (verdict.score is not None and not _finite(verdict.score))
            ):
                bad(
                    "judge",
                    "unknown",
                    f'judge "{request.judge}" returned a malformed verdict',
                )
                continue
            ok = (
                verdict.score >= spec.threshold
                if spec.threshold is not None and verdict.score is not None
                else verdict.passed
            )
            if not ok:
                score = ""
                if verdict.score is not None:
                    limit = f" < {format_number(spec.threshold)}" if spec.threshold is not None else ""
                    score = f" (score {format_number(verdict.score)}{limit})"
                reason = f": {verdict.reason}" if verdict.reason else ""
                bad("judge", "fail", f'judge "{request.judge}" failed{score}{reason}')
    return status


# ---------------------------------------------------------------- public API


@dataclass(frozen=True, slots=True, eq=False)
class CompiledMatcher:
    """A validated matcher. Immutable; compile once, match many, share freely."""

    spec: Matcher
    """The spec this was compiled from."""
    uses_judge: bool
    """True when the spec contains a ``judge`` operator, so only ``amatch`` can evaluate it."""
    _root: _Node = field(repr=False)
    options: Mapping[str, bool] = field(default_factory=lambda: MappingProxyType({"parse_json_strings": True}))
    """The compile options that change outcomes (a policy digest covers them)."""

    def match(self, value: object) -> MatchResult:
        """Synchronous match. Raises ``ViewportError("core.matcher_async")`` when ``uses_judge``."""
        if self.uses_judge:
            raise ViewportError("core.matcher_async", "this matcher uses `judge`; call amatch() with a judge")
        out: list[MatchFailure] = []
        try:
            doc = to_json_value(value)
            undecidable = _non_finite(doc)
            if undecidable is not None:
                return undecidable
            gen = _eval_node(self._root, doc, [], out)
            next(gen)
        except StopIteration as done:
            return MatchResult(cast("MatchStatus", done.value), tuple(out))
        except RecursionError:
            return _TOO_DEEP
        raise ViewportError(
            "core.matcher_async", "this matcher uses `judge`; call amatch() with a judge"
        )  # pragma: no cover

    async def amatch(self, value: object, *, judge: Judge | Mapping[str, Judge] | None = None) -> MatchResult:
        """Match, awaiting the judge for every ``judge`` operator (in evaluation order)."""
        out: list[MatchFailure] = []
        try:
            doc = to_json_value(value)
            undecidable = _non_finite(doc)
            if undecidable is not None:
                return undecidable
            gen = _eval_node(self._root, doc, [], out)
            request = next(gen)
            while True:
                chosen = _pick_judge(judge, request.judge)
                if chosen is None:
                    raise ViewportError(
                        "core.judge_unavailable",
                        f'no judge named "{request.judge}" is configured',
                        details={"judge": request.judge},
                    )
                request = gen.send(await chosen(request))
        except StopIteration as done:
            return MatchResult(cast("MatchStatus", done.value), tuple(out))
        except RecursionError:
            return _TOO_DEEP


def _finite(n: object) -> bool:
    return is_number(n) and math.isfinite(as_number(cast("int | float", n)))


def _non_finite(value: object) -> MatchResult | None:
    """NaN and Infinity are not JSON and compare false against everything, so ``not: 100`` or ``not: {lte: 100}``
    would pass on them. A value holding one anywhere (or an int past the double range) is undecidable as a whole.
    Iterative and cycle-safe, with parent links so a deep value stays linear; the path is built only for a hit."""
    seen: set[int] = set()
    stack: list[tuple[object, PathSegment | None, int]] = [(value, None, -1)]
    nodes: list[tuple[PathSegment | None, int]] = []
    while stack:
        v, key, up = stack.pop()
        nodes.append((key, up))
        if is_number(v) and not _finite(v):
            at: list[PathSegment] = []
            i = len(nodes) - 1
            while nodes[i][1] >= 0:
                at.insert(0, cast("PathSegment", nodes[i][0]))
                i = nodes[i][1]
            message = f"{format_number(cast('int | float', v))} is not a JSON number"
            failure = MatchFailure(path=format_path(at), status="unknown", operator="is", message=message)
            return MatchResult("unknown", (failure,))
        container: object = v
        cid = id(v)
        if isinstance(container, (dict, list)) and cid not in seen:
            seen.add(cid)
            here = len(nodes) - 1
            if isinstance(container, dict):
                pairs = list(cast("dict[PathSegment, object]", container).items())
            else:
                pairs = list(enumerate(cast("list[object]", container)))
            stack.extend((x, k, here) for k, x in pairs)
    return None


_TOO_DEEP: Final = MatchResult(
    "unknown",
    (MatchFailure(path="", status="unknown", operator="limit", message="value nested too deeply"),),
)
"""A value nested past the stack is undecidable, never a crash and never a pass."""


def _pick_judge(judge: Judge | Mapping[str, Judge] | None, name: str) -> Judge | None:
    if isinstance(judge, Mapping):
        # pyright narrows a Callable-or-Mapping union to Mapping[Unknown, Unknown]; mypy does not need the cast.
        return cast("Mapping[str, Judge]", judge).get(name)  # type: ignore[redundant-cast]
    return judge


def compile_matcher(
    spec: Matcher,
    *,
    at: str = "",
    operators: Iterable[MatcherOperator] | None = None,
    file: str | None = None,
    parse_json_strings: bool = True,
) -> CompiledMatcher:
    """Validate and compile a matcher spec.

    ``at`` prefixes issue paths (``expect.output``), ``operators`` is an allowlist (any other operator is a load
    error, e.g. ``judge`` in a HITL policy), ``file`` is reported on issues. Raises ``SpecError``
    (``core.matcher_invalid``) listing every issue. ``parse_json_strings=False`` makes ``json_schema`` and ``jsonpath``
    check a string value as the string itself instead of reading it as JSON: the mode for HITL policy conditions,
    fixed at compile time and exposed as ``compiled.options["parse_json_strings"]`` so a policy digest covers it.
    """
    if not isinstance(parse_json_strings, bool):  # pyright: ignore[reportUnnecessaryIsInstance]
        raise TypeError("parse_json_strings must be true or false")
    c = _Compiler(at, None if operators is None else frozenset(operators), parse_json_strings)
    plain = to_json_value(spec)
    root = c.node(plain, [])
    if c.issues:
        issues = c.issues if file is None else [i.with_location(file=file) for i in c.issues]
        raise SpecError(issues, code="core.matcher_invalid", subject=file or "matcher")
    return CompiledMatcher(spec, c.uses_judge, root, MappingProxyType({"parse_json_strings": parse_json_strings}))


def match(spec: Matcher | CompiledMatcher, value: object) -> MatchResult:
    """Match a value against a spec (or a compiled matcher). Synchronous; see ``amatch`` for judges."""
    return (spec if isinstance(spec, CompiledMatcher) else compile_matcher(spec)).match(value)


async def amatch(
    spec: Matcher | CompiledMatcher, value: object, *, judge: Judge | Mapping[str, Judge] | None = None
) -> MatchResult:
    """Match with support for ``judge`` operators."""
    return await (spec if isinstance(spec, CompiledMatcher) else compile_matcher(spec)).amatch(value, judge=judge)
