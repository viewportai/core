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
the TypeScript ``yaml`` library; their code (``yaml_syntax``), path and position follow the same rules. A tab anywhere
is refused before parsing, in both languages (write ``\\t`` in a double-quoted value).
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
from ruamel.yaml.reader import ReaderError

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
    multiline: bool = False
    items: list[_Node] = field(default_factory=list["_Node"])


def load_yaml(text: str, *, file: str | None = None) -> YamlDocument[Any]:
    """Parse one YAML document. Raises ``SpecError`` (``core.yaml_invalid``) with line and column, and nothing else."""
    # One leading byte order mark is dropped and CRLF becomes LF before anything else, and a final line break is added
    # when missing (the parsers disagree on a block scalar that ends the file without one). Positions are in that text.
    text = text.removeprefix("\ufeff").replace("\r\n", "\n")
    if text != "" and not text.endswith("\n"):
        text += "\n"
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

    def unclosed() -> None:
        found = _unclosed(text)
        if found is not None:
            where = pos(found[0])
            fail(SpecIssue(path="", code="yaml_syntax", message=found[1], line=where.line, column=where.column))

    def raw(
        err: Exception,
    ) -> NoReturn:  # anything the parser raises that is not a YAML error (a bad directive, an escape)
        unclosed()
        lines = str(err).split("\n")
        fail(SpecIssue(path="", code="yaml_syntax", message=lines[0] or type(err).__name__, line=1, column=1))

    try:
        docs = _build(text, pos)
    except RecursionError:
        fail(
            SpecIssue(
                path="", code="nesting_limit", message=f"nesting deeper than {MAX_DEPTH} levels", line=1, column=1
            )
        )
    except ReaderError as err:  # a character ruamel cannot read; the pre-scan normally catches these first
        where = pos(int(getattr(err, "position", 0) or 0))
        fail(
            SpecIssue(
                path="", code="yaml_syntax", message=str(err).split("\n")[0], line=where.line, column=where.column
            )
        )
    except MarkedYAMLError as err:
        unclosed()
        problem: Any = err  # ruamel.yaml's error classes are untyped
        mark: Any = problem.problem_mark or problem.context_mark
        where = pos(int(mark.index)) if mark is not None else SourcePosition(1, 1)
        message = str(problem.problem or problem.context or "invalid YAML").split("\n")[0]
        fail(SpecIssue(path="", code="yaml_syntax", message=message, line=where.line, column=where.column))
    except _Fail as err:
        fail(err.issue)
    except Exception as err:  # load_yaml raises SpecError only
        raw(err)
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
    except RecursionError:
        fail(
            SpecIssue(
                path="", code="nesting_limit", message=f"nesting deeper than {MAX_DEPTH} levels", line=1, column=1
            )
        )
    except Exception as err:  # load_yaml raises SpecError only
        raw(err)
    return YamlDocument(value, file, converter.locations)


# YAML 1.2 c-printable minus the characters parsers treat differently as line breaks (U+0085, U+2028, U+2029), and
# minus a carriage return that is not followed by a line feed (one parser keeps it as text, the other breaks the line).
_UNSAFE: Final = re.compile("[^\t\n\r\x20-\x7e\xa0-\ud7ff\ue000-\ufffd\U00010000-\U0010ffff]|[\u2028\u2029]|\r(?!\n)")
_COMPACT: Final = re.compile(r"^(?: *-(?= ))+", re.M)
# Shape rules, identical in TypeScript (``UNSUPPORTED``). They run on text whose quoted values, block scalar bodies
# and comments are blanked, and each is linear: no two unbounded runs can match the same characters.
_UNSUPPORTED: Final = (
    (re.compile(r"^%", re.M), "directives (%YAML, %TAG) are not supported"),
    (re.compile(r"[\]}] *:(?: |$)", re.M), "a flow collection cannot be a key"),
    (re.compile(r"^ *(?:- +)*\?(?: |$)", re.M), "explicit keys (? key) are not supported"),
    (re.compile(r"(?:[\[{,]|:[ ])[ ]*\?"), "a value or flow entry cannot start with ?; quote it"),
    (re.compile(r"^ *(?:- +)*:", re.M), "a key cannot be empty"),
    (re.compile(r"[\[{,]#"), "a comment needs a space before #"),
    (re.compile(r":[\]},]"), "a : before ], } or , needs a space after it; quote the value"),
    (re.compile(r"[^\"' \n]:[\[{]"), "a : before [ or { needs a space after it"),
    (re.compile(r"[\[{,][ ]*-(?=[ ,\]}\n])"), "a flow entry cannot be a lone -; quote it"),
    (re.compile(r": +-(?= *[,\]}])"), "a flow entry cannot be a lone -; quote it"),
    (re.compile(r"(?:^|[ \[{,])[&!][^ \n,\[\]{}]* +\?(?: |$)", re.M), "explicit keys (? key) are not supported"),
    (re.compile(r"[\[{,][ ]*[&!][^ \n,\[\]{}]* +-(?=[ ,\]}\n])"), "a flow entry cannot be a lone -; quote it"),
    (re.compile(r"(?:[\[{,]|:[ ])[ ]*:"), "a value cannot start with :; quote it"),
    (re.compile(r"^ *(?:--- +)?[|>]", re.M), "a block scalar (| or >) must start on the line of its key or dash"),
    (re.compile(r"[|>][0-9+-]*[ ]*\n\n*[ ]+\n"), "a block scalar cannot start with a line of only spaces"),
    (
        re.compile(r"(?:^|[ ])[|>](?:[0-9][+-]?|[+-][0-9])[ ]*$", re.M),
        "block scalar indentation indicators (|2) are not supported",
    ),
)
_ESCAPED_BREAK: Final = re.compile(r"(?:^|[^\\])(?:\\\\)*\\\n *\n")


def _unclosed(text: str) -> tuple[int, str] | None:
    """Where the outermost flow collection left open starts, for a clearer error than "end of stream" (identical in
    TypeScript's ``unclosed``). Best effort: it runs only on a document the parser already refused."""
    opened: list[int] = []
    last = "\n"  # the last non-space character on this line, or a line break
    i = 0
    while i < len(text):
        c = text[i]
        if c == "\n":
            last = "\n"
        elif c == " ":
            pass
        elif c == "#" and (i == 0 or text[i - 1] in " \n"):
            end = text.find("\n", i)
            i = (len(text) if end < 0 else end) - 1
        else:
            start = last in "\n[{," or (last in ":-?" and text[i - 1] == " ")
            if start and c in "'\"":
                j = i + 1
                while j < len(text):
                    if text[j] == c:
                        if c == "'" and text[j + 1 : j + 2] == "'":
                            j += 2  # a doubled quote inside the value
                        else:
                            break
                    else:
                        j += 2 if c == '"' and text[j] == "\\" else 1
                i = j
            elif start and c in "[{":
                opened.append(i)
            elif c in "]}" and opened:
                opened.pop()
            last = c
        i += 1
    if not opened:
        return None
    bracket = text[opened[0]]
    return opened[0], f"unclosed {bracket}; add the matching {']' if bracket == '[' else '}'}"


_EMPTY_DOC: Final = re.compile(r"(?:[ ]*\n)*\.\.\.[ ]*(?:\n|$)")
_COMMENT: Final = re.compile(r"(^|[ ])#[^\n]*", re.M)


def _prescan(text: str) -> tuple[int, str, str] | None:
    """Checks both loaders make before parsing, identical in TypeScript (``prescan``). They read the raw text and never
    guess where a quoted value starts, so nothing can hide from them: characters the two parsers read differently
    are refused, a tab anywhere is refused (write ``\\t`` in a double-quoted value), and every ``[`` and ``{`` counts
    toward MAX_DEPTH (some parsers are super-linear on deep flows)."""
    bad = _UNSAFE.search(text)
    if bad is not None:
        return (
            bad.start(),
            "yaml_syntax",
            f"character U+{ord(bad.group()):04X} is not allowed in YAML here; escape it in a double-quoted string",
        )
    bom = text.find("\ufeff", 1)
    if bom > 0:
        return bom, "yaml_syntax", "a byte order mark (U+FEFF) is only allowed at the start"
    tab = text.find("\t")
    if tab >= 0:
        return tab, "yaml_syntax", 'tabs are not allowed; use spaces, or write "\\t" in a double-quoted value'
    # Compact block nesting (``- - - x``) costs one parser quadratic time; count the indicators that open a line.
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


def _build(text: str, pos: Callable[[int], SourcePosition]) -> list[tuple[_Node | None, SourcePosition]]:
    """Events to a node tree per document (anchors and aliases kept, nothing resolved)."""
    yaml: Any = YAML(typ="safe", pure=True)
    docs: list[tuple[_Node | None, SourcePosition]] = []
    stack: list[_Node] = []
    root: list[_Node] = []
    doc_pos = SourcePosition(1, 1)
    events: Iterator[Any] = yaml.parse(text)
    # Grammar checks ruamel skips and TypeScript's parser enforces (TypeScript refuses these itself): a quoted value or
    # a flow collection that continues on later lines must indent them past the enclosing block collection, and a
    # comment needs a space before its ``#``. ``block`` holds each open block collection's indent (None until known).
    block: list[int | None] = []
    flows: list[tuple[int, int]] = []  # (start index, enclosing block indent) of each open flow collection
    styles: list[bool] = []  # flow style of each open collection

    def indent() -> int:
        return next((n for n in reversed(block) if n is not None), -1)

    def entry(ev: Any) -> None:  # noqa: ANN401 - ruamel events are untyped
        if block and block[-1] is None and not flows:
            start = int(ev.start_mark.index)
            block[-1] = start - text.rfind("\n", 0, start) - 1

    def column(index: int) -> int:
        return index - text.rfind("\n", 0, index) - 1

    def spans(start: int, end: int, n: int, flow: bool = False) -> None:
        for m in re.finditer(r"\n( *)(?=[^ \n])", text[start:end]):
            # A flow collection's own closing bracket may open a line at the block's indent.
            if len(m.group(1)) < n or (len(m.group(1)) == n and not (flow and start + m.end() == end - 1)):
                raise _Fail(
                    _issue(
                        "",
                        "yaml_syntax",
                        "a continuation line must be indented more than its block",
                        pos(start + m.end()),
                    )
                )
        if text.startswith("#", end):
            raise _Fail(_issue("", "yaml_syntax", "a comment needs a space before #", pos(end)))

    for ev in events:
        name = type(ev).__name__
        if name in ("MappingStartEvent", "SequenceStartEvent", "ScalarEvent", "AliasEvent"):
            entry(ev)
        if name in ("MappingStartEvent", "SequenceStartEvent"):
            styles.append(bool(ev.flow_style))
            if ev.flow_style:
                flows.append((int(ev.start_mark.index), indent()))
            elif name == "SequenceStartEvent":
                block.append(column(_value_start(text, ev)))  # a block sequence starts at its first dash
            else:
                block.append(None)
        elif name in ("MappingEndEvent", "SequenceEndEvent"):
            if styles.pop():
                start, n = flows.pop()
                spans(start, int(ev.end_mark.index), n, flow=True)
            else:
                block.pop()
        elif name == "ScalarEvent" and ev.style in ("'", '"'):
            spans(int(ev.start_mark.index), int(ev.end_mark.index), indent())
        elif name == "ScalarEvent" and ev.style in ("|", ">") and not stack:
            raise _Fail(
                _issue(
                    "",
                    "yaml_syntax",
                    "a block scalar (| or >) cannot be the whole document",
                    pos(_value_start(text, ev)),
                )
            )
        elif name == "ScalarEvent" and ev.style in ("|", ">"):
            start = int(ev.start_mark.index)
            line = text.rfind("\n", 0, start) + 1
            if text[line:start].strip(" ") == "" and start - line <= indent():
                raise _Fail(
                    _issue("", "yaml_syntax", "a block scalar (| or >) must be indented under its key", pos(start))
                )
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
            node = _Node(
                "scalar", here, ev.tag, ev.anchor, ev.value, ev.style is None, ev.end_mark.line != ev.start_mark.line
            )
            (stack[-1].items if stack else root).append(node)
        elif name == "AliasEvent":
            (stack[-1].items if stack else root).append(_Node("alias", here, anchor=ev.anchor))
    # Tag shapes the parsers read differently, checked on the tokens this parser produced (TypeScript checks its own): a
    # tag is ``!!name`` or ``!name`` with its value on the same line.
    # ``shape`` is the text with quoted values, block scalar bodies and comments blanked out (from this parser's own
    # tokens; TypeScript blanks from its own), so the shape rules below never match inside a value.
    shape = list(text)

    def blank(start: int, end: int) -> None:
        for i in range(start, end):
            if shape[i] not in " \n":
                shape[i] = "x"

    for token in yaml.scan(text):
        kind = type(token).__name__
        if kind == "ScalarToken" and token.style in ("'", '"'):
            start, end = int(token.start_mark.index), int(token.end_mark.index)
            # An escaped line break before a blank line: TypeScript's parser drops the blank line.
            if token.style == '"' and _ESCAPED_BREAK.search(text, start, end) is not None:
                raise _Fail(_issue("", "yaml_syntax", "an escaped line break cannot precede a blank line", pos(start)))
            blank(start + 1, end - 1)
        elif kind == "ScalarToken" and token.style in ("|", ">"):
            body = text.find("\n", int(token.start_mark.index))
            if body >= 0:
                blank(body, int(token.end_mark.index))
        elif kind == "TagToken":
            start, end = int(token.start_mark.index), int(token.end_mark.index)
            bare_collection = text[start:end] == "!" and re.match(r" +[^ \n\[{\]},#]", text[end : end + 80]) is None
            glued = start > 0 and text[start - 1] not in " \n[{,"
            if (
                _TAG_SHAPE.fullmatch(text, start, end) is None
                or _AFTER_TAG.match(text, end) is not None
                or bare_collection
                or glued
            ):
                raise _Fail(
                    _issue(
                        "",
                        "yaml_syntax",
                        "a tag must look like !!str and sit on the same line as its value",
                        pos(start),
                    )
                )
        elif type(token).__name__ == "AnchorToken":
            start, end = int(token.start_mark.index), int(token.end_mark.index)
            if _ANCHOR_SHAPE.fullmatch(text, start, end) is None or text[end : end + 1] not in (" ", "\n", ""):
                raise _Fail(
                    _issue("", "yaml_syntax", "an anchor must look like &name and be followed by a space", pos(start))
                )
            alone = re.fullmatch(r" *(?:[&!][^ \n]* +)*", text[text.rfind("\n", 0, start) + 1 : start]) is not None
            if alone and _AFTER_TAG.match(text, end) is not None:
                raise _Fail(_issue("", "yaml_syntax", "an anchor cannot sit alone on its line", pos(start)))
    shaped = _COMMENT.sub(lambda m: m.group(1) + " " * (len(m.group()) - len(m.group(1))), "".join(shape))
    # Malformed shapes one parser loads and the other refuses, refused so both refuse (a policy never loads in only one
    # language): directives, verbatim tags, flow collections as keys, explicit and empty keys, odd block scalars.
    for pattern, message in _UNSUPPORTED:
        if (m := pattern.search(shaped)) is not None:
            raise _Fail(_issue("", "yaml_syntax", message, pos(m.start())))
    # A document end marker with no document before it (an empty document): the parsers disagree on it.
    if (m := _EMPTY_DOC.match(shaped)) is not None:
        raise _Fail(
            _issue(
                "", "yaml_syntax", "a document end marker (...) needs a document before it", pos(m.group().index("..."))
            )
        )
    return docs


_TAG_SHAPE: Final = re.compile(r"!(?:!?[A-Za-z][A-Za-z0-9./:_-]*)?")
_ANCHOR_SHAPE: Final = re.compile(r"&[A-Za-z0-9_-]+")
_AFTER_TAG: Final = re.compile(r"(?: +&[^ \n]*)*[ ]*(?:#[^\n]*)?(?:\n|$)")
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
                if k.multiline:
                    raise _Fail(_issue(where, "yaml_syntax", "a key must fit on one line", kpos))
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
