"""``viewportai.core.yaml``: YAML for authored documents, identical to ``@viewportai/core/yaml``.

- One parser for the Viewport YAML subset, written identically in both languages (``_yaml_parse``), so a document
  loads to the same value in both or is refused by both. No YAML library at runtime.
- YAML 1.2 core schema: ``yes``/``no``/``on`` are strings, ``0o17`` and ``0x1F`` are integers, ``~``/``null``/empty
  are null.
- Strict: duplicate keys, merge keys (``<<``), custom tags, complex and explicit keys, directives, ``.inf``/``.nan``,
  integers outside +/-(2^53 - 1) and multiple documents are errors with a line and column.
- Keys are always strings: the key's text (``1: a`` gives ``"1"``).
- One leading BOM is dropped and CRLF read as LF first. No tabs anywhere (write ``\\t`` in a double-quoted value),
  no other carriage return, no control or line-separator characters: refused before parsing.
- Aliases expand (copies, not shared references), capped at 10,000 aliased nodes, 2,097,152 expanded code points
  (scalar values and keys) and 64 levels of aliases inside aliases, against expansion attacks. Nesting
  is at most 256 levels; documents are at most MAX_YAML_LENGTH and values at most MAX_SCALAR_LENGTH code points.
- ``locate(path)`` maps any path in the value back to a 1-based line and column (in code points) for issues.
"""

from __future__ import annotations

import bisect
import math
import re
from collections.abc import Callable, Sequence
from dataclasses import dataclass, field
from typing import Any, Final, Generic, Literal, NoReturn, TypeVar

from ._errors import SpecError, SpecIssue
from ._json import MAX_SAFE_INTEGER, quote
from ._path import PathSegment, format_path
from ._steps import Step, run
from ._yaml_parse import MAX_DEPTH, MAX_SCALAR_LENGTH, YamlParseError, YNode, parse_yaml

__all__ = [
    "MAX_ALIAS_DEPTH",
    "MAX_ALIAS_LENGTH",
    "MAX_ALIAS_NODES",
    "MAX_DEPTH",
    "MAX_SCALAR_LENGTH",
    "MAX_YAML_LENGTH",
    "SourcePosition",
    "YamlDocument",
    "load_yaml",
]

MAX_ALIAS_NODES: Final = 10_000
"""Most aliased nodes one document may expand to."""
MAX_ALIAS_LENGTH: Final = 2_097_152
"""Most code points (scalar values and keys) aliases may expand to in one document: the document size limit."""
MAX_ALIAS_DEPTH: Final = 64
"""Deepest chain of aliases inside aliased nodes."""

MAX_YAML_LENGTH: Final = 2_097_152
"""Longest document, in code points."""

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


@dataclass(slots=True)
class _Loc:
    """Where a value (and its key) was written, and its children's locations."""

    value: SourcePosition
    key: SourcePosition | None = None
    children: dict[PathSegment, _Loc] | None = None


@dataclass(frozen=True, slots=True)
class _Link:
    """A path as a chain from the node up to the root, spelled out only when an issue needs it."""

    parent: _Link | None
    seg: PathSegment


def _path_of(link: _Link | None) -> list[PathSegment]:
    out: list[PathSegment] = []
    while link is not None:
        out.append(link.seg)
        link = link.parent
    out.reverse()
    return out


def _where(link: _Link | None) -> str:
    return format_path(_path_of(link))


@dataclass(frozen=True, slots=True)
class YamlDocument(Generic[T]):
    """A loaded document: its value plus a way to find where any part of it was written.

    It satisfies ``viewportai.core.schema.SpecSource``, so validation issues carry file, line and column.
    """

    value: T
    file: str | None = None
    _located: _Loc | None = field(default=None, repr=False, compare=False)

    def locate(self, path: Sequence[PathSegment], part: Literal["key", "value"] = "value") -> SourcePosition | None:
        """Where the value (or, with ``part="key"``, its mapping key) at ``path`` was written."""
        loc = self._located
        for seg in path:
            if loc is None or loc.children is None:
                return None
            loc = loc.children.get(seg)
        if loc is None:
            return None
        return (loc.key or loc.value) if part == "key" else loc.value


class _Fail(Exception):
    def __init__(self, issue: SpecIssue) -> None:
        super().__init__(issue.message)
        self.issue = issue


def load_yaml(text: str, *, file: str | None = None) -> YamlDocument[Any]:
    """Parse one YAML document. Raises ``SpecError`` (``core.yaml_invalid``) with line and column, and nothing else."""
    # One leading byte order mark is dropped and CRLF becomes LF before anything else, and a final line break is added
    # when missing. Positions are in that text.
    text = text.removeprefix("\ufeff").replace("\r\n", "\n")
    if text != "" and not text.endswith("\n"):
        text += "\n"

    def fail(issue: SpecIssue) -> NoReturn:
        raise SpecError(
            [issue.with_location(file=file, line=issue.line, column=issue.column)],
            code="core.yaml_invalid",
            subject=file,
        )

    if len(text) > MAX_YAML_LENGTH:
        fail(
            SpecIssue(
                path="",
                code="size_limit",
                message=f"a document longer than {MAX_YAML_LENGTH} characters",
                line=1,
                column=1,
            )
        )
    line_starts = [0] + [m.end() for m in re.finditer("\n", text)]

    def pos(index: int) -> SourcePosition:
        i = bisect.bisect_right(line_starts, index) - 1
        return SourcePosition(i + 1, index - line_starts[i] + 1)

    early = _prescan(text)
    if early is not None:
        index, code, message = early
        where = pos(index)
        fail(SpecIssue(path="", code=code, message=message, line=where.line, column=where.column))
    # The parser and the converter nest through generators on an explicit stack (``_steps``), never through Python
    # recursion, so MAX_DEPTH levels load whatever the caller's stack depth or the interpreter's recursion limit.
    try:
        root = parse_yaml(text)
    except YamlParseError as err:
        where = pos(err.index)
        fail(SpecIssue(path="", code=err.code, message=err.message, line=where.line, column=where.column))
    converter = _Converter(pos)
    try:
        value = run(converter.convert(root, None, converter.located, None, 0)) if root is not None else None
    except _Fail as err:
        fail(err.issue)
    return YamlDocument(value=value, file=file, _located=converter.located if root is not None else None)


# YAML 1.2 c-printable minus the characters parsers treat differently as line breaks (U+0085, U+2028, U+2029), and
# minus any carriage return left after CRLF became LF.
_UNSAFE: Final = re.compile("[^\t\n\x20-\x7e\xa0-\ud7ff\ue000-\ufffd\U00010000-\U0010ffff]|[\u2028\u2029]")


def _prescan(text: str) -> tuple[int, str, str] | None:
    """Checks before parsing, identical in TypeScript (``prescan``): characters outside the allowed set, a byte order
    mark anywhere (one leading one was already dropped), and a tab anywhere (write ``\\t`` in a double-quoted value).
    The parser itself caps nesting at MAX_DEPTH."""
    bad = _UNSAFE.search(text)
    if bad is not None:
        return (
            bad.start(),
            "yaml_syntax",
            f"character U+{ord(bad.group()):04X} is not allowed in YAML here; escape it in a double-quoted string",
        )
    bom = text.find("\ufeff")
    if bom >= 0:
        return bom, "yaml_syntax", "a byte order mark (U+FEFF) is only allowed at the start"
    tab = text.find("\t")
    if tab >= 0:
        return tab, "yaml_syntax", 'tabs are not allowed; use spaces, or write "\\t" in a double-quoted value'
    return None


class _Converter:
    """Paths are linked from the node up and spelled out only for an issue, and locations form a tree that ``locate``
    walks, so a long key or deep nesting costs linear time and memory, never path length times node count."""

    def __init__(self, pos: Callable[[int], SourcePosition]) -> None:
        self.pos = pos
        self.located = _Loc(SourcePosition(1, 1))
        self.expanding: set[int] = set()
        self.aliased = 0
        self.aliased_length = 0

    def grow(self, text: str, link: _Link | None, at: SourcePosition) -> None:
        self.aliased_length += len(text)
        if self.aliased_length > MAX_ALIAS_LENGTH:
            message = f"aliases expand to more than {MAX_ALIAS_LENGTH} code points"
            raise _Fail(_issue(_where(link), "alias_limit", message, at))

    def convert(self, node: YNode, link: _Link | None, loc: _Loc, alias: SourcePosition | None, depth: int) -> Step:
        here = alias or self.pos(node.at)
        loc.value = here
        if node.kind in ("map", "seq") and depth >= MAX_DEPTH:
            raise _Fail(_issue(_where(link), "nesting_limit", f"nesting deeper than {MAX_DEPTH} levels", here))
        if alias is not None:
            self.aliased += 1
            if self.aliased > MAX_ALIAS_NODES:
                message = f"aliases expand to more than {MAX_ALIAS_NODES} nodes"
                raise _Fail(_issue(_where(link), "alias_limit", message, here))
            if node.kind == "scalar":
                self.grow(node.value, link, here)
        if node.kind == "alias":
            target = node.target
            if node.recursive or (target is not None and id(target) in self.expanding):
                message = f"alias *{node.value} refers to a node that contains it"
                raise _Fail(_issue(_where(link), "alias_recursive", message, here))
            if target is None:
                raise _Fail(_issue(_where(link), "yaml_syntax", f"unknown alias *{node.value}", here))
            if len(self.expanding) >= MAX_ALIAS_DEPTH:
                message = f"aliases nest deeper than {MAX_ALIAS_DEPTH} levels"
                raise _Fail(_issue(_where(link), "alias_limit", message, here))
            self.expanding.add(id(target))
            try:
                return (yield self.convert(target, link, loc, here, depth))
            finally:
                self.expanding.discard(id(target))
        if node.kind == "map":
            if node.tag is not None and node.tag != f"{_TAG}map":
                raise _unsupported_tag(node.tag, _where(link), here)
            out: dict[str, object] = {}
            seen: dict[str, SourcePosition] = {}
            pairs = node.items
            for i in range(0, len(pairs), 2):
                k = pairs[i]
                kpos = alias or self.pos(k.at)
                if k.kind != "scalar":
                    raise _Fail(_issue(_where(link), "complex_key", "keys must be scalars", kpos))
                key = k.value
                if key == "" and k.plain:
                    raise _Fail(_issue(_where(link), "yaml_syntax", "a key cannot be empty", kpos))
                child = _Link(link, key)
                if alias is not None:
                    self.grow(key, child, kpos)
                if (k.plain and key == "<<" and k.tag is None) or k.tag == f"{_TAG}merge":
                    message = "merge keys (<<) are not supported; repeat the fields or use an alias"
                    raise _Fail(_issue(_where(child), "merge_key", message, kpos))
                first = seen.get(key)
                if first is not None:
                    message = f"duplicate key {quote(key)} (first at line {first.line})"
                    raise _Fail(_issue(_where(child), "duplicate_key", message, kpos))
                seen[key] = kpos
                at = _Loc(kpos, kpos)
                if loc.children is None:
                    loc.children = {}
                loc.children[key] = at
                out[key] = yield self.convert(pairs[i + 1], child, at, alias, depth + 1)
            return out
        if node.kind == "seq":
            if node.tag is not None and node.tag != f"{_TAG}seq":
                raise _unsupported_tag(node.tag, _where(link), here)
            items: list[object] = []
            for i, item in enumerate(node.items):
                at = _Loc(here)
                if loc.children is None:
                    loc.children = {}
                loc.children[i] = at
                items.append((yield self.convert(item, _Link(link, i), at, alias, depth + 1)))
            return items
        return _scalar(node, lambda: _where(link), here)


def _issue(path: str, code: str, message: str, at: SourcePosition) -> SpecIssue:
    return SpecIssue(path=path, code=code, message=message, line=at.line, column=at.column)


def _unsupported_tag(tag: str, path: str, at: SourcePosition) -> _Fail:
    shown = f"!!{tag[len(_TAG) :]}" if tag.startswith(_TAG) else tag
    return _Fail(_issue(path, "unsupported_tag", f"unsupported tag {shown}", at))


def _scalar(node: YNode, where: Callable[[], str], at: SourcePosition) -> object:
    text = node.value
    tag = node.tag

    def unsafe() -> _Fail:
        return _Fail(_issue(where(), "unsafe_integer", "integer outside +/-(2^53 - 1); quote it as a string", at))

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
                raise _Fail(_issue(where(), "not_json", f"{text} is not representable in JSON", at))
            return number(int(value) if value.is_integer() and abs(value) <= MAX_SAFE_INTEGER else value)
        if _SPECIAL.fullmatch(text):
            raise _Fail(_issue(where(), "not_json", f"{text} is not representable in JSON", at))
        return None

    def mismatch(kind: str) -> _Fail:
        return _Fail(_issue(where(), "tag_mismatch", f"{quote(text)} is not a valid !!{kind}", at))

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
    raise _unsupported_tag(tag, where(), at)


def _checked(n: int, unsafe: Callable[[], _Fail]) -> int:
    if n > MAX_SAFE_INTEGER:
        raise unsafe()
    return n
