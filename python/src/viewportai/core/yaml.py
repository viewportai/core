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
- Aliases expand (copies, not shared references), capped at 10,000 aliased nodes against expansion attacks. Nesting
  is at most 256 levels; documents are at most MAX_YAML_LENGTH and values at most MAX_SCALAR_LENGTH code points.
- ``locate(path)`` maps any path in the value back to a 1-based line and column (in code points) for issues.
"""

from __future__ import annotations

import bisect
import math
import re
import sys
from collections.abc import Callable, Sequence
from dataclasses import dataclass, field
from types import FrameType
from typing import Any, Final, Generic, Literal, NoReturn, TypeVar

from ._errors import SpecError, SpecIssue
from ._json import MAX_SAFE_INTEGER, quote
from ._path import PathSegment, format_path
from ._yaml_parse import MAX_DEPTH, MAX_SCALAR_LENGTH, YamlParseError, YNode, parse_yaml

__all__ = [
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
    # The parser and the converter recurse at most four frames per nesting level, so MAX_DEPTH levels always fit on
    # top of the caller's stack: the limit is raised for this call only (never lowered) and restored after it, so a
    # document never fails here for a reason TypeScript does not have.
    limit = sys.getrecursionlimit()
    needed = _stack_depth() + 4 * MAX_DEPTH + 200
    if needed > limit:
        sys.setrecursionlimit(needed)
    try:
        try:
            root = parse_yaml(text)
        except YamlParseError as err:
            where = pos(err.index)
            fail(SpecIssue(path="", code=err.code, message=err.message, line=where.line, column=where.column))
        converter = _Converter(pos)
        try:
            value = converter.convert(root, [], None) if root is not None else None
        except _Fail as err:
            fail(err.issue)
    finally:
        if needed > limit:
            sys.setrecursionlimit(limit)
    return YamlDocument(value=value, file=file, _locations=converter.locations)


def _stack_depth() -> int:
    frame: FrameType | None = sys._getframe()  # pyright: ignore[reportPrivateUsage]  # the cheap way to measure the stack
    depth = 0
    while frame is not None:
        depth += 1
        frame = frame.f_back
    return depth


# YAML 1.2 c-printable minus the characters parsers treat differently as line breaks (U+0085, U+2028, U+2029), and
# minus any carriage return left after CRLF became LF.
_UNSAFE: Final = re.compile("[^\t\n\x20-\x7e\xa0-\ud7ff\ue000-\ufffd\U00010000-\U0010ffff]|[\u2028\u2029]")
_COMPACT: Final = re.compile(r"^(?: *-(?= ))+", re.M)


def _prescan(text: str) -> tuple[int, str, str] | None:
    """Checks before parsing, identical in TypeScript (``prescan``): characters outside the allowed set, a byte order
    mark anywhere (one leading one was already dropped), a tab anywhere (write ``\\t`` in a double-quoted value),
    and nesting past MAX_DEPTH counted cheaply on the raw text (every bracket, and the ``-`` indicators opening a
    line)."""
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
    for m in _COMPACT.finditer(text):
        if m.group().count("-") > MAX_DEPTH:
            return m.start(), "nesting_limit", f"nesting deeper than {MAX_DEPTH} levels"
    depth = 0
    for i, c in enumerate(text):
        if c in "[{":
            depth += 1
            if depth > MAX_DEPTH:
                return i, "nesting_limit", f"nesting deeper than {MAX_DEPTH} levels"
        elif c in "]}" and depth > 0:
            depth -= 1
    return None


class _Converter:
    def __init__(self, pos: Callable[[int], SourcePosition]) -> None:
        self.pos = pos
        self.locations: dict[str, _Location] = {}
        self.anchors: dict[str, YNode] = {}
        self.expanding: set[str] = set()
        self.aliased = 0

    def convert(self, node: YNode, path: list[PathSegment], alias: SourcePosition | None, depth: int = 0) -> object:
        here = alias or self.pos(node.at)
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
            name = node.value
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
        node: YNode,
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
                kpos = alias or self.pos(k.at)
                if k.kind != "scalar":
                    raise _Fail(_issue(where, "complex_key", "keys must be scalars", kpos))
                key = k.value
                if key == "" and k.plain:
                    raise _Fail(_issue(where, "yaml_syntax", "a key cannot be empty", kpos))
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


def _scalar(node: YNode, where: str, at: SourcePosition) -> object:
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
