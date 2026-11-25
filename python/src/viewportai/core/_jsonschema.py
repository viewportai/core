"""A small JSON Schema 2020-12 interpreter for the ``json_schema`` matcher operator, where user schemas arrive at
runtime. Line-for-line twin of ``ts/src/jsonschema.ts``, so both languages accept, reject and explain identically:

- ``pattern`` and ``patternProperties`` use RE2 (FOUNDATIONS 2.5), string lengths count code points, equality is
  core's ``deep_equal`` (1 == 1.0, booleans are not numbers).
- ``format`` is an annotation only. Only local ``$ref`` (``#``, ``#/json/pointer``) is resolved.
- Unsupported keywords are rejected when the schema is compiled: ``unevaluatedProperties``, ``unevaluatedItems``,
  ``$dynamicRef``, ``$dynamicAnchor``, ``$recursiveRef``, ``$recursiveAnchor``. Unknown keywords are ignored.

Keywords are evaluated in a fixed order and object members in code point order, so error lists are stable.
"""

from __future__ import annotations

import math
import re
from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from typing import Final, TypeAlias, cast
from urllib.parse import unquote

from ._json import (
    as_number,
    deep_equal,
    format_number,
    format_value,
    is_array,
    is_integer,
    is_number,
    json_type,
    quote,
)
from ._path import PathSegment, format_path
from ._regex import CompiledRegex, try_compile_regex

__all__ = ["CompiledJsonSchema", "JsonSchemaError", "SchemaProblem", "compile_json_schema"]

_UNSUPPORTED: Final = (
    "unevaluatedProperties",
    "unevaluatedItems",
    "$dynamicRef",
    "$dynamicAnchor",
    "$recursiveRef",
    "$recursiveAnchor",
)
_SCHEMA_MAPS: Final = ("properties", "patternProperties", "$defs", "definitions", "dependentSchemas")
_SCHEMA_LISTS: Final = ("allOf", "anyOf", "oneOf", "prefixItems")
_SCHEMA_ONE: Final = ("not", "if", "then", "else", "items", "contains", "additionalProperties", "propertyNames")
_MAX_DEPTH: Final = 256
_INDEX: Final = re.compile(r"0|[1-9][0-9]*")

_Schema: TypeAlias = "bool | Mapping[str, object]"


@dataclass(frozen=True, slots=True)
class JsonSchemaError:
    """One reason a value does not match. ``path`` locates it in the value, in issue notation."""

    path: str
    keyword: str
    message: str


@dataclass(frozen=True, slots=True)
class SchemaProblem:
    """Why a schema cannot be compiled. ``path`` locates the problem inside the schema."""

    path: str
    message: str


class CompiledJsonSchema:
    """A checked schema with its regexes compiled. Immutable and safe to share."""

    __slots__ = ("_regexes", "_root")

    def __init__(self, root: _Schema, regexes: Mapping[str, CompiledRegex]) -> None:
        self._root = root
        self._regexes = regexes

    def validate(self, value: object) -> list[JsonSchemaError]:
        """Every error, in evaluation order. Empty means valid."""
        return _Run(self._root, self._regexes).run(value)


def _is_obj(v: object) -> bool:
    return isinstance(v, Mapping)


def _obj(v: object) -> Mapping[str, object]:
    return cast("Mapping[str, object]", v)


def _seq(v: object) -> Sequence[object]:
    return cast("Sequence[object]", v)


def compile_json_schema(schema: object) -> CompiledJsonSchema | list[SchemaProblem]:
    """Compile a schema, or return the problems found."""
    problems: list[SchemaProblem] = []
    regexes: dict[str, CompiledRegex] = {}

    def add_regex(p: object, where: list[PathSegment]) -> None:
        if not isinstance(p, str):
            problems.append(SchemaProblem(format_path(where), "a pattern must be a string"))
            return
        r = try_compile_regex(p)
        if isinstance(r, str):
            problems.append(SchemaProblem(format_path(where), r))
        else:
            regexes[p] = r

    def check(node: object, at: list[PathSegment]) -> None:
        if isinstance(node, bool):
            return
        if not _is_obj(node):
            problems.append(
                SchemaProblem(format_path(at), f"a schema must be an object or a boolean, got {json_type(node)}")
            )
            return
        n = _obj(node)
        problems.extend(
            SchemaProblem(format_path([*at, k]), f"unsupported keyword {k}") for k in _UNSUPPORTED if k in n
        )
        if "pattern" in n:
            add_regex(n["pattern"], [*at, "pattern"])
        pp = n.get("patternProperties")
        if _is_obj(pp):
            for p in _obj(pp):
                add_regex(p, [*at, "patternProperties", p])
        if "$ref" in n:
            ref = n["$ref"]
            if not isinstance(ref, str) or _resolve_pointer(schema, ref) is None:
                problems.append(
                    SchemaProblem(
                        format_path([*at, "$ref"]),
                        f"unresolvable $ref {format_value(ref)} (only local refs are supported)",
                    )
                )
        for k in _SCHEMA_MAPS:
            if k not in n:
                continue
            m = n[k]
            if not _is_obj(m):
                problems.append(SchemaProblem(format_path([*at, k]), f"{k} must be an object"))
            else:
                for pk, pv in _obj(m).items():
                    check(pv, [*at, k, pk])
        for k in _SCHEMA_LISTS:
            if k not in n:
                continue
            lst = n[k]
            if not is_array(lst) or len(_seq(lst)) == 0:
                problems.append(SchemaProblem(format_path([*at, k]), f"{k} must be a non-empty array"))
            else:
                for i, x in enumerate(_seq(lst)):
                    check(x, [*at, k, i])
        for k in _SCHEMA_ONE:
            if k in n:
                check(n[k], [*at, k])

    check(schema, [])
    if problems:
        return problems
    return CompiledJsonSchema(cast("_Schema", schema), regexes)


def _resolve_pointer(root: object, ref: str) -> _Schema | None:
    if ref == "#":
        node: object = root
    elif not ref.startswith("#/"):
        return None
    else:
        node = root
        for raw in ref[2:].split("/"):
            try:
                token = unquote(raw, errors="strict").replace("~1", "/").replace("~0", "~")
            except UnicodeDecodeError:
                return None
            if is_array(node):
                items = _seq(node)
                idx = int(token) if _INDEX.fullmatch(token) else -1
                node = items[idx] if 0 <= idx < len(items) else None
                if idx < 0 or idx >= len(items):
                    return None
            elif _is_obj(node):
                o = _obj(node)
                if token not in o:
                    return None
                node = o[token]
            else:
                return None
    return cast("_Schema", node) if isinstance(node, bool) or _is_obj(node) else None


def _plural(n: float, word: str) -> str:
    return f"{format_number(n)} {word}{'' if n == 1 else 's'}"


def _type_matches(t: object, v: object) -> bool:
    if t == "integer":
        return is_integer(v)
    if t == "number":
        return is_number(v)
    return json_type(v) == t


def _num(s: Mapping[str, object], key: str) -> float | None:
    x = s.get(key)
    return as_number(cast("int | float", x)) if is_number(x) else None


class _Run:
    __slots__ = ("_regexes", "_root")

    def __init__(self, root: _Schema, regexes: Mapping[str, CompiledRegex]) -> None:
        self._root = root
        self._regexes = regexes

    def run(self, value: object) -> list[JsonSchemaError]:
        out: list[JsonSchemaError] = []
        self._eval(self._root, value, [], out, 0)
        return out

    def _test(self, s: _Schema, v: object, depth: int) -> bool:
        scratch: list[JsonSchemaError] = []
        self._eval(s, v, [], scratch, depth)
        return not scratch

    def _eval(self, schema: _Schema, v: object, at: list[PathSegment], out: list[JsonSchemaError], depth: int) -> None:
        def err(keyword: str, message: str, where: list[PathSegment] | None = None) -> None:
            out.append(JsonSchemaError(format_path(at if where is None else where), keyword, message))

        if depth > _MAX_DEPTH:
            err("$ref", "schema recursion too deep")
            return
        if schema is True:
            return
        if schema is False:
            err("false", "not allowed")
            return
        s = _obj(schema)

        def sub(key: str) -> _Schema:
            return cast("_Schema", s[key])

        ref = s.get("$ref")
        if isinstance(ref, str):
            target = _resolve_pointer(self._root, ref)
            if target is not None:
                self._eval(target, v, at, out, depth + 1)

        if "type" in s:
            t = s["type"]
            types = list(_seq(t)) if is_array(t) else [t]
            if not any(_type_matches(x, v) for x in types):
                err("type", f"expected {' or '.join(str(x) for x in types)}, got {json_type(v)}")
                return  # the remaining keywords would only repeat the type error
        enum = s.get("enum")
        if is_array(enum) and not any(deep_equal(e, v) for e in _seq(enum)):
            err("enum", f"expected one of {', '.join(format_value(e) for e in _seq(enum))}")
        if "const" in s and not deep_equal(s["const"], v):
            err("const", f"expected {format_value(s['const'])}")

        if is_number(v):
            x = as_number(cast("int | float", v))
            multiple = _num(s, "multipleOf")
            if multiple is not None:
                q = x / multiple if multiple != 0 else math.inf
                if not math.isfinite(q) or q != math.trunc(q):
                    err("multipleOf", f"expected a multiple of {format_number(multiple)}")
            if (b := _num(s, "maximum")) is not None and x > b:
                err("maximum", f"expected <= {format_number(b)}")
            if (b := _num(s, "exclusiveMaximum")) is not None and x >= b:
                err("exclusiveMaximum", f"expected < {format_number(b)}")
            if (b := _num(s, "minimum")) is not None and x < b:
                err("minimum", f"expected >= {format_number(b)}")
            if (b := _num(s, "exclusiveMinimum")) is not None and x <= b:
                err("exclusiveMinimum", f"expected > {format_number(b)}")

        if isinstance(v, str):
            length = len(v)
            if (b := _num(s, "maxLength")) is not None and length > b:
                err("maxLength", f"expected at most {_plural(b, 'character')}")
            if (b := _num(s, "minLength")) is not None and length < b:
                err("minLength", f"expected at least {_plural(b, 'character')}")
            pattern = s.get("pattern")
            if isinstance(pattern, str) and not self._regexes[pattern].test(v):
                err("pattern", f"expected to match /{pattern}/")

        if is_array(v):
            items = _seq(v)
            prefix = 0
            prefix_items = s.get("prefixItems")
            if is_array(prefix_items):
                schemas = _seq(prefix_items)
                prefix = len(schemas)
                for i in range(min(prefix, len(items))):
                    self._eval(cast("_Schema", schemas[i]), items[i], [*at, i], out, depth + 1)
            if "items" in s:
                for i in range(prefix, len(items)):
                    self._eval(sub("items"), items[i], [*at, i], out, depth + 1)
            if "contains" in s:
                hits = sum(1 for x in items if self._test(sub("contains"), x, depth + 1))
                least = _num(s, "minContains")
                least = 1 if least is None else least
                if hits < least:
                    err("contains", f"expected at least {_plural(least, 'item')} matching contains")
                if (b := _num(s, "maxContains")) is not None and hits > b:
                    err("maxContains", f"expected at most {_plural(b, 'item')} matching contains")
            if (b := _num(s, "maxItems")) is not None and len(items) > b:
                err("maxItems", f"expected at most {_plural(b, 'item')}")
            if (b := _num(s, "minItems")) is not None and len(items) < b:
                err("minItems", f"expected at least {_plural(b, 'item')}")
            if s.get("uniqueItems") is True and any(
                any(deep_equal(x, items[j]) for j in range(i)) for i, x in enumerate(items)
            ):
                err("uniqueItems", "expected unique items")

        if _is_obj(v):
            obj = _obj(v)
            keys = sorted(obj)
            present = set(keys)
            required = s.get("required")
            if is_array(required):
                for r in _seq(required):
                    if isinstance(r, str) and r not in present:
                        err("required", "missing", [*at, r])
            dep_req = s.get("dependentRequired")
            if _is_obj(dep_req):
                dr = _obj(dep_req)
                for k in sorted(dr):
                    deps = dr[k]
                    if k in present and is_array(deps):
                        for d in _seq(deps):
                            if isinstance(d, str) and d not in present:
                                err("dependentRequired", f"missing (required by {quote(k)})", [*at, d])
            empty: Mapping[str, object] = {}
            props = _obj(s["properties"]) if _is_obj(s.get("properties")) else empty
            pattern_props = _obj(s["patternProperties"]) if _is_obj(s.get("patternProperties")) else empty
            patterns = sorted(pattern_props)
            additional = s.get("additionalProperties")
            for k in keys:
                covered = False
                if k in props:
                    covered = True
                    self._eval(cast("_Schema", props[k]), obj[k], [*at, k], out, depth + 1)
                for p in patterns:
                    if self._regexes[p].test(k):
                        covered = True
                        self._eval(cast("_Schema", pattern_props[p]), obj[k], [*at, k], out, depth + 1)
                if not covered and "additionalProperties" in s:
                    if additional is False:
                        err("additionalProperties", "unknown key", [*at, k])
                    else:
                        self._eval(cast("_Schema", additional), obj[k], [*at, k], out, depth + 1)
                if "propertyNames" in s and not self._test(sub("propertyNames"), k, depth + 1):
                    err("propertyNames", "key does not match propertyNames", [*at, k])
            dep_schemas = s.get("dependentSchemas")
            if _is_obj(dep_schemas):
                ds = _obj(dep_schemas)
                for k in sorted(ds):
                    if k in present:
                        self._eval(cast("_Schema", ds[k]), v, at, out, depth + 1)
            if (b := _num(s, "maxProperties")) is not None and len(keys) > b:
                err("maxProperties", f"expected at most {_plural(b, 'key')}")
            if (b := _num(s, "minProperties")) is not None and len(keys) < b:
                err("minProperties", f"expected at least {_plural(b, 'key')}")

        all_of = s.get("allOf")
        if is_array(all_of):
            for part in _seq(all_of):
                self._eval(cast("_Schema", part), v, at, out, depth + 1)
        any_of = s.get("anyOf")
        if is_array(any_of) and not any(self._test(cast("_Schema", x), v, depth + 1) for x in _seq(any_of)):
            err("anyOf", f"expected to match at least one of {_plural(len(_seq(any_of)), 'schema')} in anyOf")
        one_of = s.get("oneOf")
        if is_array(one_of):
            matched = sum(1 for x in _seq(one_of) if self._test(cast("_Schema", x), v, depth + 1))
            if matched != 1:
                err("oneOf", f"expected to match exactly one schema in oneOf, matched {format_number(matched)}")
        if "not" in s and self._test(sub("not"), v, depth + 1):
            err("not", "expected not to match the schema in not")
        if "if" in s:
            branch = "then" if self._test(sub("if"), v, depth + 1) else "else"
            if branch in s:
                self._eval(sub(branch), v, at, out, depth + 1)
