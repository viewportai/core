"""``viewportai.core.yaml``: YAML for authored documents, identical to ``@viewportai/core/yaml``.

- YAML 1.2 core schema: ``yes``/``no``/``on`` are strings, ``0o17`` and ``0x1F`` are integers, ``~``/``null``/empty
  are null.
- Strict: duplicate keys, merge keys (``<<``), custom tags, complex keys, ``.inf``/``.nan``, integers outside
  +/-(2^53 - 1) and multiple documents are errors with a line and column.
- Keys are always strings: the key's text (``1: a`` gives ``"1"``).
- Aliases expand (copies, not shared references), capped at 10,000 aliased nodes against expansion attacks.
- ``locate(path)`` maps any path in the value back to a 1-based line and column (in code points) for issues.

Parsing uses ruamel.yaml's event stream only; types are resolved here, never by ruamel's YAML 1.1 resolver, and no
Python object is ever constructed from a tag. Syntax error messages come from ruamel and differ in wording from
the TypeScript ``yaml`` library; their code (``yaml_syntax``), path and position follow the same rules. One known
difference: ruamel.yaml rejects a tab used as separation after an indicator (``a:<TAB>1``), which the TypeScript
loader accepts. Indent with spaces, as YAML requires anyway.
"""

from __future__ import annotations

import bisect
import math
import re
from collections.abc import Callable, Iterator, Sequence
from dataclasses import dataclass, field
from typing import Any, Final, Generic, Literal, NoReturn, TypeVar

from ruamel.yaml import YAML
from ruamel.yaml.error import MarkedYAMLError

from ._errors import SpecError, SpecIssue
from ._json import MAX_SAFE_INTEGER, quote
from ._path import PathSegment, format_path

__all__ = ["MAX_ALIAS_NODES", "MAX_DEPTH", "SourcePosition", "YamlDocument", "load_yaml"]

MAX_ALIAS_NODES: Final = 10_000
"""Most aliased nodes one document may expand to."""

MAX_DEPTH: Final = 256
"""Deepest nesting of mappings and sequences a document may have."""

_TAG: Final = "tag:yaml.org,2002:"
_NULL: Final = re.compile(r"~|null|Null|NULL|")
_BOOL: Final = re.compile(r"true|True|TRUE|false|False|FALSE")
_INT10: Final = re.compile(r"[-+]?[0-9]+")
_INT8: Final = re.compile(r"0o[0-7]+")
_INT16: Final = re.compile(r"0x[0-9a-fA-F]+")
_FLOAT: Final = re.compile(r"[-+]?(?:\.[0-9]+|[0-9]+(?:\.[0-9]*)?)(?:[eE][-+]?[0-9]+)?")
_SPECIAL: Final = re.compile(r"[-+]?\.(?:inf|Inf|INF)|\.(?:nan|NaN|NAN)")

T = TypeVar("T")


@dataclass(frozen=True, slots=True)
class SourcePosition:
    """Where something was written. Both 1-based; ``column`` counts Unicode code points."""

    line: int
    column: int


@dataclass(frozen=True, slots=True)
class _Location:
    value: SourcePosition
    key: SourcePosition | None = None


@dataclass(frozen=True, slots=True)
class YamlDocument(Generic[T]):
    """A loaded document: its value plus a way to find where any part of it was written.

    It satisfies ``viewportai.core.schema.SpecSource``, so validation issues carry file, line and column.
    """

    value: T
    file: str | None = None
    _locations: dict[str, _Location] = field(default_factory=dict[str, _Location], repr=False, compare=False)

    def locate(self, path: Sequence[PathSegment], part: Literal["key", "value"] = "value") -> SourcePosition | None:
        """Where the value (or, with ``part="key"``, its mapping key) at ``path`` was written."""
        loc = self._locations.get(format_path(path))
        if loc is None:
            return None
        return (loc.key or loc.value) if part == "key" else loc.value


class _Fail(Exception):
    def __init__(self, issue: SpecIssue) -> None:
        super().__init__(issue.message)
        self.issue = issue


@dataclass(slots=True)
class _Node:
    kind: Literal["map", "seq", "scalar", "alias"]
    pos: SourcePosition
    tag: str | None = None
    anchor: str | None = None
    value: str = ""
    plain: bool = True
    items: list[_Node] = field(default_factory=list["_Node"])


def load_yaml(text: str, *, file: str | None = None) -> YamlDocument[Any]:
    """Parse one YAML document. Raises ``SpecError`` (``core.yaml_invalid``) with line and column."""
    line_starts = [0] + [m.end() for m in re.finditer("\n", text)]

    def pos(index: int) -> SourcePosition:
        i = bisect.bisect_right(line_starts, index) - 1
        return SourcePosition(i + 1, index - line_starts[i] + 1)

    def fail(issue: SpecIssue) -> NoReturn:
        raise SpecError(
            [issue.with_location(file=file, line=issue.line, column=issue.column)],
            code="core.yaml_invalid",
            subject=file,
        )

    early = _prescan(text)
    if early is not None:
        index, code, message = early
        where = pos(index)
        fail(SpecIssue(path="", code=code, message=message, line=where.line, column=where.column))
    try:
        docs = _build(text, pos)
    except RecursionError:
        fail(
            SpecIssue(
                path="", code="nesting_limit", message=f"nesting deeper than {MAX_DEPTH} levels", line=1, column=1
            )
        )
    except MarkedYAMLError as err:
        problem: Any = err  # ruamel.yaml's error classes are untyped
        mark: Any = problem.problem_mark or problem.context_mark
        where = pos(int(mark.index)) if mark is not None else SourcePosition(1, 1)
        message = str(problem.problem or problem.context or "invalid YAML").split("\n")[0]
        fail(SpecIssue(path="", code="yaml_syntax", message=message, line=where.line, column=where.column))
    if len(docs) > 1:
        second = docs[1][1]
        fail(
            SpecIssue(
                path="",
                code="multiple_documents",
                message="expected one YAML document",
                line=second.line,
                column=second.column,
            )
        )
    root = docs[0][0] if docs else None
    converter = _Converter()
    try:
        value = converter.convert(root, [], None) if root is not None else None
    except _Fail as err:
        fail(err.issue)
    return YamlDocument(value, file, converter.locations)


def _prescan(text: str) -> tuple[int, str, str] | None:
    """Checks both loaders make before parsing, so they reject the same input the same way and fast: a tab outside a
    quoted scalar or comment (YAML parsers disagree on tabs; quote the value instead), and flow collections nested
    deeper than MAX_DEPTH (ruamel is super-linear on them). Identical in TypeScript (``prescan``)."""
    depth = 0
    quote: str | None = None
    line_start = True
    i = 0
    n = len(text)
    while i < n:
        c = text[i]
        if quote is not None:
            if quote == "'" and c == "'":
                if i + 1 < n and text[i + 1] == "'":
                    i += 1
                else:
                    quote = None
            elif quote == '"' and c == "\\":
                i += 1
            elif quote == '"' and c == '"':
                quote = None
            i += 1
            continue
        if c == "\n":
            line_start = True
            i += 1
            continue
        prev = "\n" if i == 0 else text[i - 1]
        if c == "#" and prev in " \t\n":
            while i + 1 < n and text[i + 1] != "\n":
                i += 1
            i += 1
            continue
        if c == "\t":
            return i, "yaml_syntax", "tabs are only allowed inside quoted values and comments; use spaces"
        if c in "'\"" and (line_start or prev in " \t[{,:-?"):
            quote = c
        elif c in "[{":
            depth += 1
            if depth > MAX_DEPTH:
                return i, "nesting_limit", f"nesting deeper than {MAX_DEPTH} levels"
        elif c in "]}" and depth > 0:
            depth -= 1
        if c != " ":
            line_start = False
        i += 1
    return None


def _build(text: str, pos: Callable[[int], SourcePosition]) -> list[tuple[_Node | None, SourcePosition]]:
    """Events to a node tree per document (anchors and aliases kept, nothing resolved)."""
    yaml: Any = YAML(typ="safe", pure=True)
    docs: list[tuple[_Node | None, SourcePosition]] = []
    stack: list[_Node] = []
    root: list[_Node] = []
    doc_pos = SourcePosition(1, 1)
    events: Iterator[Any] = yaml.parse(text)
    for ev in events:
        name = type(ev).__name__
        here = pos(_value_start(text, ev))
        if name == "DocumentStartEvent":
            root = []
            doc_pos = here
        elif name == "DocumentEndEvent":
            docs.append((root[0] if root else None, doc_pos))
        elif name in ("MappingStartEvent", "SequenceStartEvent"):
            node = _Node("map" if name == "MappingStartEvent" else "seq", here, ev.tag, ev.anchor)
            (stack[-1].items if stack else root).append(node)
            stack.append(node)
        elif name in ("MappingEndEvent", "SequenceEndEvent"):
            stack.pop()
        elif name == "ScalarEvent":
            node = _Node("scalar", here, ev.tag, ev.anchor, ev.value, ev.style is None)
            (stack[-1].items if stack else root).append(node)
        elif name == "AliasEvent":
            (stack[-1].items if stack else root).append(_Node("alias", here, anchor=ev.anchor))
    return docs


_PROPERTY: Final = re.compile(r"[&!][^ \t\r\n,\[\]{}]*[ \t\r\n]*")


def _value_start(text: str, ev: Any) -> int:  # noqa: ANN401 - ruamel events are untyped
    """Where a node's content starts, as TypeScript's ``yaml`` reports it.

    ruamel marks a node at its first property (``&anchor``, ``!tag``); the content comes after them. An empty plain
    scalar (``key:`` with no value) is placed right after the indicator before it (``:`` or ``-``)."""
    index = int(ev.start_mark.index)
    if getattr(ev, "anchor", None) is not None or getattr(ev, "tag", None) is not None:
        while (m := _PROPERTY.match(text, index)) is not None and m.end() > index:
            index = m.end()
    elif type(ev).__name__ == "ScalarEvent" and ev.value == "" and ev.style is None:
        back = index - 1
        while back >= 0 and text[back] in " \t\r\n":
            back -= 1
        index = back + 1
    return index


class _Converter:
    def __init__(self) -> None:
        self.locations: dict[str, _Location] = {}
        self.anchors: dict[str, _Node] = {}
        self.expanding: set[str] = set()
        self.aliased = 0

    def convert(self, node: _Node, path: list[PathSegment], alias: SourcePosition | None, depth: int = 0) -> object:
        here = alias or node.pos
        where = format_path(path)
        if node.kind in ("map", "seq") and depth >= MAX_DEPTH:
            raise _Fail(_issue(where, "nesting_limit", f"nesting deeper than {MAX_DEPTH} levels", here))
        loc = self.locations.get(where)
        self.locations[where] = _Location(here, loc.key) if loc is not None and loc.key is not None else _Location(here)
        if alias is not None:
            self.aliased += 1
            if self.aliased > MAX_ALIAS_NODES:
                raise _Fail(_issue(where, "alias_limit", f"aliases expand to more than {MAX_ALIAS_NODES} nodes", here))
        if node.kind == "alias":
            name = node.anchor or ""
            target = self.anchors.get(name)
            if target is None:
                raise _Fail(_issue(where, "yaml_syntax", f"unknown alias *{name}", here))
            if name in self.expanding:
                raise _Fail(_issue(where, "alias_recursive", f"alias *{name} refers to a node that contains it", here))
            self.expanding.add(name)
            try:
                return self.convert(target, path, here, depth)
            finally:
                self.expanding.discard(name)
        if node.anchor and alias is None:
            self.anchors[node.anchor] = node
        if node.anchor and node.kind in ("map", "seq") and alias is None:
            self.expanding.add(node.anchor)
            try:
                return self._collection(node, path, alias=alias, depth=depth, here=here, where=where)
            finally:
                self.expanding.discard(node.anchor)
        return self._collection(node, path, alias=alias, depth=depth, here=here, where=where)

    def _collection(
        self,
        node: _Node,
        path: list[PathSegment],
        *,
        alias: SourcePosition | None,
        depth: int,
        here: SourcePosition,
        where: str,
    ) -> object:
        if node.kind == "map":
            if node.tag is not None and node.tag != f"{_TAG}map":
                raise _unsupported_tag(node.tag, where, here)
            out: dict[str, object] = {}
            seen: dict[str, SourcePosition] = {}
            pairs = node.items
            for i in range(0, len(pairs), 2):
                k = pairs[i]
                kpos = alias or k.pos
                if k.kind != "scalar":
                    raise _Fail(_issue(where, "complex_key", "keys must be scalars", kpos))
                key = k.value
                child = [*path, key]
                if (k.plain and key == "<<" and k.tag is None) or k.tag == f"{_TAG}merge":
                    raise _Fail(
                        _issue(
                            format_path(child),
                            "merge_key",
                            "merge keys (<<) are not supported; repeat the fields or use an alias",
                            kpos,
                        )
                    )
                first = seen.get(key)
                if first is not None:
                    raise _Fail(
                        _issue(
                            format_path(child),
                            "duplicate_key",
                            f"duplicate key {quote(key)} (first at line {first.line})",
                            kpos,
                        )
                    )
                seen[key] = kpos
                self.locations[format_path(child)] = _Location(kpos, kpos)
                if k.anchor and alias is None:
                    self.anchors[k.anchor] = k
                out[key] = self.convert(pairs[i + 1], child, alias, depth + 1)
            return out
        if node.kind == "seq":
            if node.tag is not None and node.tag != f"{_TAG}seq":
                raise _unsupported_tag(node.tag, where, here)
            return [self.convert(item, [*path, i], alias, depth + 1) for i, item in enumerate(node.items)]
        return _scalar(node, where, here)


def _issue(path: str, code: str, message: str, at: SourcePosition) -> SpecIssue:
    return SpecIssue(path=path, code=code, message=message, line=at.line, column=at.column)


def _unsupported_tag(tag: str, path: str, at: SourcePosition) -> _Fail:
    shown = f"!!{tag[len(_TAG) :]}" if tag.startswith(_TAG) else tag
    return _Fail(_issue(path, "unsupported_tag", f"unsupported tag {shown}", at))


def _scalar(node: _Node, where: str, at: SourcePosition) -> object:
    text = node.value
    tag = node.tag

    def unsafe() -> _Fail:
        return _Fail(_issue(where, "unsafe_integer", "integer outside +/-(2^53 - 1); quote it as a string", at))

    def number(n: float) -> int | float:
        if isinstance(n, float) and n.is_integer() and abs(n) > MAX_SAFE_INTEGER:
            raise unsafe()
        return 0 if n == 0 else n  # no -0

    def as_int() -> int | float | None:
        if _INT10.fullmatch(text):
            if len(text.lstrip("+-").lstrip("0")) > 20:
                raise unsafe()  # past 2^53 anyway; int() would hit Python's 4300-digit limit on huge inputs
            n = int(text)
            if abs(n) > MAX_SAFE_INTEGER:
                raise unsafe()
            return number(n)
        if _INT8.fullmatch(text):
            return _checked(int(text[2:], 8), unsafe)
        if _INT16.fullmatch(text):
            return _checked(int(text[2:], 16), unsafe)
        return None

    def as_float() -> int | float | None:
        if _FLOAT.fullmatch(text):
            value = float(text)
            if math.isinf(value):
                raise _Fail(_issue(where, "not_json", f"{text} is not representable in JSON", at))
            return number(int(value) if value.is_integer() and abs(value) <= MAX_SAFE_INTEGER else value)
        if _SPECIAL.fullmatch(text):
            raise _Fail(_issue(where, "not_json", f"{text} is not representable in JSON", at))
        return None

    def mismatch(kind: str) -> _Fail:
        return _Fail(_issue(where, "tag_mismatch", f"{quote(text)} is not a valid !!{kind}", at))

    if tag is None:
        if not node.plain:
            return text
        if _NULL.fullmatch(text):
            return None
        if _BOOL.fullmatch(text):
            return text[0] in "tT"
        n = as_int()
        if n is not None:
            return n
        f = as_float()
        return text if f is None else f
    if tag in ("!", f"{_TAG}str"):
        return text
    if tag == f"{_TAG}null":
        if _NULL.fullmatch(text):
            return None
        raise mismatch("null")
    if tag == f"{_TAG}bool":
        if _BOOL.fullmatch(text):
            return text[0] in "tT"
        raise mismatch("bool")
    if tag == f"{_TAG}int":
        n = as_int()
        if n is None:
            raise mismatch("int")
        return n
    if tag == f"{_TAG}float":
        n = as_int()
        if n is None:
            n = as_float()
        if n is None:
            raise mismatch("float")
        return n
    raise _unsupported_tag(tag, where, at)


def _checked(n: int, unsafe: Callable[[], _Fail]) -> int:
    if n > MAX_SAFE_INTEGER:
        raise unsafe()
    return n
