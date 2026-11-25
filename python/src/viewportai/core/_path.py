"""Paths in two notations.

- Issue and failure paths (``expect.tools.calls[0].args``, ``["odd key"]``), identical in both languages.
- JSONPath queries, a strict subset of RFC 9535: ``$``, ``.name``, ``.*``, ``['name']``, ``["name"]``, ``[n]``,
  ``[-n]``, ``[*]``. No filters, slices, unions or descendant segments.
"""

from __future__ import annotations

import re
from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from typing import TypeAlias

from ._errors import SpecError, SpecIssue
from ._json import MAX_SAFE_INTEGER, is_array, quote

__all__ = [
    "IndexSelector",
    "JsonPathSelector",
    "NameSelector",
    "PathNode",
    "PathSegment",
    "WildcardSelector",
    "format_path",
    "join_path",
    "parse_path",
    "query_path",
    "query_path_nodes",
    "select_nodes",
    "static_prefix",
    "try_parse_path",
]

PathSegment: TypeAlias = str | int
"""A step into a JSON value: an object key or an array index."""

_IDENT = re.compile(r"[A-Za-z_][A-Za-z0-9_]*")


def format_path(segments: Sequence[PathSegment]) -> str:
    """Format segments as ``a.b[0]["odd key"]``. The root is the empty string."""
    out = ""
    for s in segments:
        if isinstance(s, int):
            out += f"[{s}]"
        elif _IDENT.fullmatch(s):
            out += s if out == "" else f".{s}"
        else:
            out += f"[{quote(s)}]"
    return out


def join_path(prefix: str, rel: str) -> str:
    """Join a prefix like ``expect.output`` with a relative path."""
    if prefix == "":
        return rel
    if rel == "":
        return prefix
    return f"{prefix}{rel}" if rel.startswith("[") else f"{prefix}.{rel}"


# ---------------------------------------------------------------- JSONPath


@dataclass(frozen=True, slots=True)
class NameSelector:
    name: str


@dataclass(frozen=True, slots=True)
class IndexSelector:
    index: int


@dataclass(frozen=True, slots=True)
class WildcardSelector:
    pass


JsonPathSelector: TypeAlias = NameSelector | IndexSelector | WildcardSelector


@dataclass(frozen=True, slots=True)
class PathNode:
    """A node selected by a JSONPath query: its concrete location and value."""

    path: str
    segments: tuple[PathSegment, ...]
    value: object


class _PathSyntaxError(Exception):
    pass


_BLANK = frozenset(" \t\n\r")
_INDEX = re.compile(r"-?(?:0|[1-9][0-9]*)")
_HEX4 = re.compile(r"[0-9A-Fa-f]{4}")
_LOW = re.compile(r"\\u([Dd][C-Fc-f][0-9A-Fa-f]{2})")
_ESCAPES: Mapping[str, str] = {"b": "\b", "f": "\f", "n": "\n", "r": "\r", "t": "\t", "/": "/", "\\": "\\"}


def _name_first(c: str) -> bool:
    o = ord(c)
    return ("A" <= c <= "Z") or ("a" <= c <= "z") or c == "_" or (o >= 0x80 and not 0xD800 <= o <= 0xDFFF)


def _utf16_pos(expr: str, i: int) -> int:
    """TypeScript reports positions in UTF-16 code units."""
    return i + sum(1 for c in expr[:i] if ord(c) > 0xFFFF)


def try_parse_path(expr: str) -> list[JsonPathSelector] | str:
    """Parse a JSONPath expression, or return the error message."""

    def fail(pos: int, what: str) -> str:
        return f"invalid JSONPath {quote(expr)} at position {_utf16_pos(expr, pos)}: {what}"

    if not expr.startswith("$"):
        return fail(0, 'must start with "$"')
    selectors: list[JsonPathSelector] = []
    i = 1
    n = len(expr)
    while i < n:
        while i < n and expr[i] in _BLANK:
            i += 1
        if i >= n:
            break
        c = expr[i]
        if c == ".":
            i += 1
            if i < n and expr[i] == "*":
                selectors.append(WildcardSelector())
                i += 1
                continue
            start = i
            if i >= n or not _name_first(expr[i]):
                return fail(i, "expected a member name or * after .")
            while i < n and (_name_first(expr[i]) or (expr[i].isascii() and expr[i].isdigit())):
                i += 1
            selectors.append(NameSelector(expr[start:i]))
        elif c == "[":
            i += 1
            while i < n and expr[i] in _BLANK:
                i += 1
            d = expr[i] if i < n else ""
            if d == "*":
                selectors.append(WildcardSelector())
                i += 1
            elif d in ("'", '"'):
                try:
                    value, i2 = _read_string(expr, i)
                except _PathSyntaxError as err:
                    return fail(i, str(err))
                selectors.append(NameSelector(value))
                i = i2
            else:
                m = _INDEX.match(expr, i)
                if not m or m.group() == "-0":
                    return fail(i, "expected an index, a quoted name or *")
                index = int(m.group())
                if abs(index) > MAX_SAFE_INTEGER:
                    return fail(i, "index out of range")
                selectors.append(IndexSelector(index))
                i = m.end()
            while i < n and expr[i] in _BLANK:
                i += 1
            nxt = expr[i] if i < n else ""
            if nxt == ",":
                return fail(i, "unions are not supported")
            if nxt == ":":
                return fail(i, "slices are not supported")
            if nxt != "]":
                return fail(i, 'expected "]"')
            i += 1
        else:
            return fail(i, f"unexpected {quote(c)}")
    return selectors


def _read_string(s: str, start: int) -> tuple[str, int]:
    q = s[start]
    out: list[str] = []
    i = start + 1
    while i < len(s):
        c = s[i]
        if c == q:
            return "".join(out), i + 1
        if c == "\\":
            if i + 1 >= len(s):
                break
            e = s[i + 1]
            if e == q:
                out.append(q)
            elif e in _ESCAPES:
                out.append(_ESCAPES[e])
            elif e == "u":
                hexs = s[i + 2 : i + 6]
                if not _HEX4.fullmatch(hexs):
                    raise _PathSyntaxError("invalid \\u escape")
                unit = int(hexs, 16)
                if 0xDC00 <= unit <= 0xDFFF:
                    raise _PathSyntaxError("unpaired surrogate escape")
                if 0xD800 <= unit <= 0xDBFF:
                    low = _LOW.match(s, i + 6)
                    if not low:
                        raise _PathSyntaxError("unpaired surrogate escape")
                    lo = int(low.group(1), 16)
                    out.append(chr(0x10000 + ((unit - 0xD800) << 10) + (lo - 0xDC00)))
                    i += 12
                    continue
                out.append(chr(unit))
                i += 6
                continue
            else:
                raise _PathSyntaxError(f"invalid escape \\{e}")
            i += 2
            continue
        if ord(c) < 0x20:
            raise _PathSyntaxError("control character in string")
        out.append(c)
        i += 1
    raise _PathSyntaxError("unterminated string")


def parse_path(expr: str) -> list[JsonPathSelector]:
    """Parse a JSONPath expression. Raises ``SpecError`` (``core.path_invalid``)."""
    r = try_parse_path(expr)
    if isinstance(r, str):
        raise SpecError([SpecIssue(path="", code="path_invalid", message=r)], code="core.path_invalid")
    return r


def select_nodes(root: object, selectors: Sequence[JsonPathSelector]) -> list[PathNode]:
    """Every node a parsed JSONPath selects, in document order (object members in key order)."""
    current: list[tuple[tuple[PathSegment, ...], object]] = [((), root)]
    for sel in selectors:
        nxt: list[tuple[tuple[PathSegment, ...], object]] = []
        for segments, value in current:
            if isinstance(sel, NameSelector):
                if isinstance(value, Mapping) and sel.name in value:
                    nxt.append(((*segments, sel.name), value[sel.name]))  # pyright: ignore[reportUnknownArgumentType]
            elif isinstance(sel, IndexSelector):
                if is_array(value):
                    seq: Sequence[object] = value  # type: ignore[assignment]
                    idx = len(seq) + sel.index if sel.index < 0 else sel.index
                    if 0 <= idx < len(seq):
                        nxt.append(((*segments, idx), seq[idx]))
            elif is_array(value):
                items: Sequence[object] = value  # type: ignore[assignment]
                nxt.extend(((*segments, idx), x) for idx, x in enumerate(items))
            elif isinstance(value, Mapping):
                obj: Mapping[str, object] = value  # pyright: ignore[reportUnknownVariableType]
                nxt.extend(((*segments, k), x) for k, x in obj.items())
        current = nxt
    return [PathNode(format_path(segs), segs, v) for segs, v in current]


def query_path(root: object, expr: str) -> list[object]:
    """Values selected by a JSONPath expression. Raises ``SpecError`` for an invalid path."""
    return [n.value for n in select_nodes(root, parse_path(expr))]


def query_path_nodes(root: object, expr: str) -> list[PathNode]:
    """Nodes (concrete path plus value) selected by a JSONPath expression."""
    return select_nodes(root, parse_path(expr))


def static_prefix(selectors: Sequence[JsonPathSelector]) -> list[PathSegment]:
    """The segments of a query up to its first wildcard: where a missing value is reported."""
    out: list[PathSegment] = []
    for s in selectors:
        if isinstance(s, WildcardSelector):
            break
        out.append(s.name if isinstance(s, NameSelector) else s.index)
    return out
