"""The Viewport YAML subset parser, identical line for line in TypeScript (``ts/src/yaml/parse.ts``).

One recursive-descent parser over one grammar, so both languages accept the same documents and read them the same
way by construction. The subset: block mappings and sequences (compact and indentless forms included), flow
collections (JSON-compatible), plain, single- and double-quoted scalars, literal and folded block scalars,
``&anchor``/``*alias``, and the core-schema tags (``!!str``, ``!!int``, ... and a bare ``!`` on a scalar). Out:
directives, explicit keys (``? ``), multiple documents, verbatim tags, block indentation indicators (``|2``).

Bounded by construction: one pass with no backtracking (every regex is a single linear scan), nesting at most
MAX_DEPTH, values at most MAX_SCALAR_LENGTH code points. The functions that nest are generators: each nested call is
``yield``ed to a trampoline (``_steps.run``) that keeps the chain on an explicit stack, so the code reads line for
line like the TypeScript and the depth never touches Python's recursion limit. The input is normalized by the loader
first (LF line breaks, a final line break, no tabs, no BOM); NUL sentinels mark the end, which the loader never lets
through.
"""

from __future__ import annotations

import bisect
import re
from dataclasses import dataclass, field
from typing import Final, Literal, NoReturn

from ._steps import Step, run

MAX_DEPTH: Final = 256
"""Deepest nesting of mappings and sequences a document may have."""

MAX_SCALAR_LENGTH: Final = 1_048_576
"""Longest scalar value, in code points."""


@dataclass(slots=True)
class YNode:
    kind: Literal["map", "seq", "scalar", "alias"]
    at: int
    """Offset where the node's content starts (after its properties); an empty value sits right after its indicator."""
    tag: str | None = None
    anchor: str | None = None
    value: str = ""
    """A scalar's value, or an alias's name."""
    plain: bool = False
    """A plain scalar (resolved by the core schema); quoted and block scalars are strings."""
    items: list[YNode] = field(default_factory=list["YNode"])
    """A sequence's items, or a mapping's keys and values alternating."""
    target: YNode | None = None
    """An alias's node: the latest anchor of that name before it in the document (None: no such anchor)."""
    recursive: bool = False
    """An alias inside the node its anchor names (it would expand forever)."""


class YamlParseError(Exception):
    def __init__(self, index: int, message: str, code: str = "yaml_syntax") -> None:
        super().__init__(message)
        self.index = index
        self.message = message
        self.code = code


_TAG_PREFIX: Final = "tag:yaml.org,2002:"
_EXPLICIT: Final = "explicit keys (? key) are not supported"
_NESTED: Final = "a mapping cannot start on its key's line; quote the value or move it to the next line"
_NAME: Final = re.compile(r"[A-Za-z0-9_-]+")
_TAG_NAME: Final = re.compile(r"[A-Za-z][A-Za-z0-9./:_-]*")
_BLOCK_PLAIN: Final = re.compile(r"[^\n]*?(?= #|:[ \n]|\n)")
_FLOW_PLAIN: Final = re.compile(r"[^\n,\[\]{}]*?(?= #|:[ \n,\[\]{}]|[\n,\[\]{}])")
_SINGLE_RUN: Final = re.compile(r"[^'\n]*")
_DOUBLE_RUN: Final = re.compile(r'[^"\\\n]*')
_HEX: Final = re.compile(r"[0-9A-Fa-f]*")
_ESCAPES: Final = {
    "0": "\0",
    "a": "\x07",
    "b": "\b",
    "t": "\t",
    "n": "\n",
    "v": "\v",
    "f": "\f",
    "r": "\r",
    "e": "\x1b",
    " ": " ",
    '"': '"',
    "/": "/",
    "\\": "\\",
    "N": "\x85",
    "_": "\xa0",
    "L": "\u2028",
    "P": "\u2029",
}
_HEX_ESCAPES: Final = {"x": 2, "u": 4, "U": 8}


def parse_yaml(text: str) -> YNode | None:
    """Parse one normalized document: its root node, or None when it has none."""
    return _Parser(text).document()


def _match_len(pattern: re.Pattern[str], s: str, i: int) -> int:
    m = pattern.match(s, i)
    return 0 if m is None else m.end() - i


class _Parser:
    def __init__(self, text: str) -> None:
        self.s = text + "\0\0\0\0"  # lookahead never reads past the sentinels
        self.len = len(text)
        self.lines = [0] + [m.end() for m in re.finditer("\n", text)]
        self.depth = 0
        self.flow_level = 0
        self.flow_outer = -1
        self.end = 0
        """Where the line holding the end of the last parsed node ends (its line break, or ``len``)."""
        self.stop = 0
        """Where the last flow collection or flow scalar ended."""
        self.cache_from = -2
        self.cache_to = 0
        self.anchors: dict[str, YNode | object] = {}
        """Each anchor name's latest definition: its node, or a token while that node is still being parsed."""
        self.open: dict[str, list[object]] = {}
        """Open definitions per name, innermost last."""

    def fail(self, at: int, message: str, code: str = "yaml_syntax") -> NoReturn:
        raise YamlParseError(at, message, code)

    def col(self, i: int) -> int:
        return i - self.lines[bisect.bisect_right(self.lines, i) - 1]

    def spaces(self, i: int) -> int:
        s = self.s
        while s[i] == " ":
            i += 1
        return i

    def sep(self, i: int) -> bool:
        """A space, a line break or the end follows: ``-``, ``?`` and ``:`` are indicators only then."""
        return self.s[i] in " \n\0"

    def marker(self, i: int) -> bool:
        s = self.s
        return (
            self.col(i) == 0
            and (
                (s[i] == "-" and s[i + 1] == "-" and s[i + 2] == "-")
                or (s[i] == "." and s[i + 1] == "." and s[i + 2] == ".")
            )
            and self.sep(i + 3)
        )

    def end_of_line(self, i: int) -> int:
        """After a node: spaces, then a comment or the line's end. Returns that line end, or -1 if more text follows."""
        j = self.spaces(i)
        c = self.s[j]
        if c in "\n\0":
            return j
        if c == "#":
            if self.s[j - 1] != " " and self.col(j) != 0:
                self.fail(j, "a comment needs a space before #")
            return self.s.find("\n", j)
        return -1

    def end_or_fail(self, i: int, message: str) -> int:
        e = self.end_of_line(i)
        if e < 0:
            self.fail(self.spaces(i), message)
        return e

    def next_content(self, i: int) -> int:
        """From a line end, the first character of the next line holding content (blank and comment lines skipped)."""
        if i == self.cache_from:
            return self.cache_to
        k = i
        found = self.len
        while k < self.len:
            j = self.spaces(k + 1)
            c = self.s[j]
            if c == "\n":
                k = j
            elif c == "#":
                k = self.s.find("\n", j)
            else:
                if c != "\0":
                    found = j
                break
        self.cache_from = i
        self.cache_to = found
        return found

    def scalar_node(self, at: int, value: str, plain: bool, tag: str | None = None, anchor: str | None = None) -> YNode:
        if len(value) > MAX_SCALAR_LENGTH:
            self.fail(at, f"a value longer than {MAX_SCALAR_LENGTH} characters", "size_limit")
        return self.complete(YNode("scalar", at, tag, None, value, plain), anchor)

    def define(self, name: str) -> None:
        """An anchor seen: it names the node being parsed from here on (an alias inside that node is recursive)."""
        token = object()
        self.anchors[name] = token
        self.open.setdefault(name, []).append(token)

    def undefine(self, name: str | None) -> None:
        """Forget an anchor seen while looking ahead (properties read again when a mapping starts)."""
        if name is None:
            return
        stack = self.open.get(name)
        token = stack.pop() if stack else None
        if token is not None and self.anchors.get(name) is token:
            del self.anchors[name]

    def complete(self, n: YNode, name: str | None) -> YNode:
        """The node an anchor names is done: later aliases expand to it, unless a newer anchor of that name came."""
        if name is None:
            return n
        n.anchor = name
        stack = self.open.get(name)
        token = stack.pop() if stack else None
        if token is not None and self.anchors.get(name) is token:
            self.anchors[name] = n
        return n

    def alias_node(self, at: int, name: str) -> YNode:
        out = YNode("alias", at, value=name)
        target = self.anchors.get(name)
        if isinstance(target, YNode):
            out.target = target
        elif target is not None:
            out.recursive = True
        return out

    def enter(self, at: int) -> None:
        self.depth += 1
        if self.depth > MAX_DEPTH:
            self.fail(at, f"nesting deeper than {MAX_DEPTH} levels", "nesting_limit")

    def document(self) -> YNode | None:
        j = self.next_content(-1)
        if j < self.len and self.marker(j) and self.s[j] == "-":
            e = self.end_or_fail(j + 3, "put the document's content on the line after ---")
            j = self.next_content(e)
        if j >= self.len:
            return None
        if self.marker(j):
            self.fail(j, "a document end marker (...) needs a document before it")
        root: YNode = run(self.block(j, -1, False, False))
        k = self.next_content(self.end)
        if k < self.len and self.marker(k) and self.s[k] == ".":
            k = self.next_content(self.end_or_fail(k + 3, "unexpected text after the document end marker"))
            if k < self.len and not (self.marker(k) and self.s[k] == "-"):
                self.fail(k, "unexpected content after the document end marker")
        if k < self.len:
            if self.marker(k) and self.s[k] == "-":
                self.fail(k, "expected one YAML document", "multiple_documents")
            self.fail(k, "unexpected content; check the indentation")
        return root

    def tag(self, j: int, flow: bool) -> tuple[str, int]:
        """A tag at ``j`` (``!!name``, ``!name`` or a bare ``!``) and where it ends; its value must follow on the same
        line."""
        s = self.s
        if s[j + 1] == "<":
            self.fail(j, "verbatim tags (!<...>) are not supported")
        k = j + 1
        core = s[k] == "!"
        if core:
            k += 1
        m = _TAG_NAME.match(s, k)
        name = "" if m is None else m.group()
        k += len(name)
        if core and name == "":
            self.fail(j, "a tag must look like !!str or !name")
        if s[k] != " ":
            if self.sep(k) or (flow and s[k] in ",]}"):
                self.fail(j, "a tag must sit on the same line as its value")
            self.fail(j, "a tag must look like !!str or !name")
        f = self.spaces(k)
        if self.sep(f) or s[f] == "#" or (flow and s[f] in ",]}"):
            self.fail(j, "a tag must sit on the same line as its value")
        return (_TAG_PREFIX + name if core else f"!{name}"), k

    def anchor(self, j: int, flow: bool) -> tuple[str, int]:
        """An anchor at ``j`` and where it ends."""
        m = _NAME.match(self.s, j + 1)
        if m is None:
            self.fail(j, "an anchor must look like &name")
        name = m.group()
        k = j + 1 + len(name)
        c = self.s[k]
        if c == " " or (not flow and self.sep(k)):
            return name, k
        if flow and c in ",]}\n":
            self.fail(j, "an anchor needs a value after it on the same line")
        self.fail(j, "an anchor must look like &name and be followed by a space")

    def alias(self, j: int, flow: bool) -> tuple[str, int]:
        m = _NAME.match(self.s, j + 1)
        if m is None:
            self.fail(j, "an alias must look like *name")
        name = m.group()
        k = j + 1 + len(name)
        if not self.sep(k) and not (flow and self.s[k] in ",]}"):
            self.fail(j, "an alias must look like *name")
        return name, k

    def props(self, j: int, flow: bool) -> tuple[str | None, str | None, int]:
        """Properties (at most one tag and one anchor) from ``j``: tag, anchor, where the content starts."""
        tag: str | None = None
        anchor: str | None = None
        while True:
            c = self.s[j]
            if c == "!":
                if tag is not None:
                    self.fail(j, "a node can have only one tag")
                tag, j = self.tag(j, flow)
            elif c == "&":
                if anchor is not None:
                    self.fail(j, "a node can have only one anchor")
                anchor, j = self.anchor(j, flow)
                self.define(anchor)
            else:
                return tag, anchor, j
            j = self.spaces(j)

    def plain_start(self, j: int, keyed: bool) -> None:
        """Where a plain scalar may not start (``keyed``: it could be a key here)."""
        c = self.s[j]
        if c == "?":
            self.fail(j, _EXPLICIT if keyed else "a value cannot start with ?; quote it")
        if c == ":":
            self.fail(j, "a key cannot be empty" if keyed else "a value cannot start with :; quote it")
        if c == "%" and self.col(j) == 0:
            self.fail(j, "directives (%YAML, %TAG) are not supported")
        if c in "%@`,]}":
            self.fail(j, f"a value cannot start with {c}; quote it")

    def block(self, p: int, n: int, inline: bool, compact: bool) -> Step:
        """A block node at ``p``, inside a block collection indented ``n``. ``inline``: it follows an indicator on its
        line (``key: `` or ``- ``); ``compact``: after ``- ``, where a mapping or sequence may start on the same
        line."""
        s = self.s
        keyed = not inline or compact
        tag, anchor, j = self.props(p, False)
        if j != p and self.end_of_line(j) >= 0:
            # Properties, then the line ends: the node follows on the next lines. A tag must stay with its value.
            if tag is not None:
                self.fail(p, "a tag must sit on the same line as its value")
            if not inline:
                self.fail(p, "an anchor cannot sit alone on its line")
            e = self.end_of_line(j)
            q = self.next_content(e)
            child: YNode | None = None
            if q < self.len and not self.marker(q):
                if self.col(q) > n:
                    child = yield self.block(q, n, False, False)
                elif not compact and self.col(q) == n and s[q] == "-" and self.sep(q + 1):
                    child = yield self.seq(q, n)
            if child is None:
                self.end = e
                return self.scalar_node(j, "", True, tag, anchor)
            if child.kind == "alias":
                self.fail(q, "an alias cannot have an anchor")
            if child.anchor is not None:
                self.fail(q, "a node can have only one anchor")
            return self.complete(child, anchor)
        c = s[j]
        if c == "-" and self.sep(j + 1):
            if j != p:
                self.fail(p, "a tag or anchor cannot come before - on the same line")
            if not compact and inline:
                self.fail(j, "a block sequence cannot start on the line of its key; move it to the next line")
            return (yield self.seq(j, self.col(j)))
        if c == "?" and self.sep(j + 1) and keyed:
            self.fail(j, _EXPLICIT)
        if c in "|>":
            if not inline:
                self.fail(j, "a block scalar (| or >) must start on the line of its key or dash")
            return self.block_scalar(j, n, tag, anchor)
        if c in "[{":
            if tag == "!":
                self.fail(p, "the ! tag applies only to a scalar")
            flow = self.complete((yield self.flow(j, n)), anchor)
            flow.tag = tag
            if s[self.spaces(self.stop)] == ":":
                self.fail(j, "a flow collection cannot be a key")
            self.end = self.end_or_fail(self.stop, "unexpected text after the flow collection")
            return flow
        if c in "\"'":
            value, after, multiline = self.quoted(j, n)
            k = self.spaces(after)
            if s[k] == ":":
                if not self.sep(k + 1):
                    self.fail(k, 'a ":" after a key needs a space after it')
                if not keyed:
                    self.fail(k, _NESTED)
                if multiline:
                    self.fail(j, "a key must fit on one line")
                self.undefine(anchor)
                return (yield self.map(p))
            self.end = self.end_or_fail(after, "unexpected text after the quoted value")
            return self.scalar_node(j, value, False, tag, anchor)
        if c == "*":
            if j != p:
                self.fail(p, "an alias cannot have a tag or anchor")
            name, after = self.alias(j, False)
            k = self.spaces(after)
            if s[k] == ":" and self.sep(k + 1):
                if not keyed:
                    self.fail(k, _NESTED)
                self.undefine(anchor)
                return (yield self.map(p))
            self.end = self.end_or_fail(after, "unexpected text after the alias")
            return self.alias_node(j, name)
        self.plain_start(j, keyed)
        stop = j + _match_len(_BLOCK_PLAIN, s, j)
        if s[stop] == ":":
            if not keyed:
                self.fail(stop, _NESTED)
            self.undefine(anchor)
            return (yield self.map(p))
        return self.plain(j, n, tag, anchor)

    def map(self, p: int) -> Step:
        """A block mapping whose first entry starts at ``p``."""
        m = self.col(p)
        self.enter(p)
        out = YNode("map", p)
        q = p
        while True:
            key, colon = self.key(q)
            value = yield self.map_value(colon + 1, m)
            out.items.extend((key, value))
            r = self.next_content(self.end)
            if r >= self.len or self.marker(r):
                break
            cr = self.col(r)
            if cr < m:
                break
            if cr > m:
                self.fail(r, "this line is indented more than the mapping it is in")
            q = r
        self.depth -= 1
        return out

    def key(self, q: int) -> tuple[YNode, int]:
        """A block mapping key at ``q`` and the offset of its ``:``."""
        s = self.s
        tag, anchor, j = self.props(q, False)
        if j != q and self.end_of_line(j) >= 0:
            self.fail(q, "a key must be on the same line as its tag or anchor")
        c = s[j]
        if c in "\"'":
            value, after, multiline = self.quoted(j, -1)
            if multiline:
                self.fail(j, "a key must fit on one line")
            key = self.scalar_node(j, value, False, tag, anchor)
            k = self.spaces(after)
            if s[k] != ":":
                self.fail(k, 'expected ":" after the key')
            if not self.sep(k + 1):
                self.fail(k, 'a ":" after a key needs a space after it')
        elif c == "*":
            if j != q:
                self.fail(q, "an alias cannot have a tag or anchor")
            name, after = self.alias(j, False)
            key = self.alias_node(j, name)
            k = self.spaces(after)
            if s[k] != ":" or not self.sep(k + 1):
                self.fail(k, 'expected ":" after the key')
        else:
            if c == "-" and self.sep(j + 1):
                self.fail(j, "expected a key, found a sequence entry")
            if c == "?" and self.sep(j + 1):
                self.fail(j, _EXPLICIT)
            if c in "[{":
                self.fail(j, "a flow collection cannot be a key")
            if c in "|>!&":
                self.fail(j, "expected a key")
            self.plain_start(j, True)
            k = j + _match_len(_BLOCK_PLAIN, s, j)
            if s[k] != ":":
                self.fail(j, 'expected ":" after the key')
            key = self.scalar_node(j, s[j:k].rstrip(" "), True, tag, anchor)
        return key, k

    def map_value(self, i: int, m: int) -> Step:
        """The value after a block mapping key's ``:`` at ``i - 1``, in a mapping indented ``m``."""
        j = self.spaces(i)
        e = self.end_of_line(j)
        if e < 0:
            return (yield self.block(j, m, True, False))
        q = self.next_content(e)
        if q < self.len and not self.marker(q):
            if self.col(q) > m:
                return (yield self.block(q, m, False, False))
            if self.col(q) == m and self.s[q] == "-" and self.sep(q + 1):
                return (yield self.seq(q, m))
        self.end = e
        return self.scalar_node(i, "", True)

    def seq(self, p: int, m: int) -> Step:
        """A block sequence whose first ``-`` is at ``p``, indented ``m``."""
        self.enter(p)
        out = YNode("seq", p)
        q = p
        while True:
            k = self.spaces(q + 1)
            e = self.end_of_line(k)
            if e < 0:
                out.items.append((yield self.block(k, m, True, True)))
            else:
                r = self.next_content(e)
                if r < self.len and not self.marker(r) and self.col(r) > m:
                    out.items.append((yield self.block(r, m, False, False)))
                else:
                    self.end = e
                    out.items.append(self.scalar_node(q + 1, "", True))
            r = self.next_content(self.end)
            if r >= self.len or self.marker(r):
                break
            cr = self.col(r)
            if cr == m and self.s[r] == "-" and self.sep(r + 1):
                q = r
                continue
            if cr > m:
                self.fail(r, "this line is indented more than the sequence it is in")
            break
        self.depth -= 1
        return out

    def plain(self, j: int, n: int, tag: str | None, anchor: str | None) -> YNode:
        """A plain scalar in block context at ``j``, continuing on lines indented more than ``n``."""
        s = self.s
        stop = j + _match_len(_BLOCK_PLAIN, s, j)
        parts = [s[j:stop].rstrip(" ")]
        line_end = stop
        while s[stop] == "\n":
            k = stop
            empty = 0
            f = self.spaces(k + 1)
            while s[f] == "\n":
                empty += 1
                k = f
                f = self.spaces(k + 1)
            if s[f] == "\0" or s[f] == "#" or self.col(f) <= n or self.marker(f):
                break
            stop = f + _match_len(_BLOCK_PLAIN, s, f)
            if s[stop] == ":":
                self.fail(stop, 'a value continued on more lines cannot contain ": "; quote it')
            parts.extend((" " if empty == 0 else "\n" * empty, s[f:stop].rstrip(" ")))
            line_end = stop
        self.end = self.end_or_fail(line_end, "unexpected text") if s[line_end] == " " else line_end
        return self.scalar_node(j, "".join(parts), True, tag, anchor)

    def quoted(self, j: int, n: int) -> tuple[str, int, bool]:
        """A quoted scalar at ``j``; continuation lines must be indented more than ``n``. Returns its value, the offset
        after the closing quote, and whether it spans lines."""
        s = self.s
        q = s[j]
        run = _SINGLE_RUN if q == "'" else _DOUBLE_RUN
        out: list[str] = []
        keep = 0
        multiline = False
        i = j + 1
        while True:
            size = _match_len(run, s, i)
            if size:
                out.append(s[i : i + size])
            i += size
            c = s[i]
            if c == "\0":
                self.fail(j, f"unterminated {q} quote")
            if c == q:
                if q == "'" and s[i + 1] == "'":
                    out.append("'")
                    keep = len(out)
                    i += 2
                    continue
                i += 1
                break
            if c == "\\":
                d = s[i + 1]
                if d == "\n":
                    multiline = True
                    nxt, empty = self.quoted_line(i + 1, n, j)
                    if empty > 0:
                        self.fail(i, "an escaped line break cannot precede a blank line")
                    keep = len(out)
                    i = nxt
                    continue
                simple = _ESCAPES.get(d)
                if simple is not None:
                    out.append(simple)
                    keep = len(out)
                    i += 2
                    continue
                width = _HEX_ESCAPES.get(d)
                if width is None:
                    self.fail(i, f"unterminated {q} quote" if d == "\0" else f"invalid escape \\{d}")
                digits = s[i + 2 : i + 2 + width]
                if len(digits) != width or _HEX.fullmatch(digits) is None:
                    self.fail(i, f"invalid escape \\{d}")
                cp = int(digits, 16)
                if 0xD800 <= cp <= 0xDFFF:
                    self.fail(i, "an escape cannot be half of a surrogate pair; write the character or use \\U")
                if cp > 0x10FFFF:
                    self.fail(i, f"invalid escape \\{d}{digits}")
                out.append(chr(cp))
                keep = len(out)
                i += 2 + width
                continue
            # A line break: trailing spaces go, then one break folds to a space and each blank line is a line feed.
            multiline = True
            while len(out) > keep:
                last = out[-1].rstrip(" ")
                if last == "":
                    out.pop()
                else:
                    out[-1] = last
                    break
            nxt, empty = self.quoted_line(i, n, j)
            out.append(" " if empty == 0 else "\n" * empty)
            keep = len(out)
            i = nxt
        return "".join(out), i, multiline

    def quoted_line(self, i: int, n: int, open_at: int) -> tuple[int, int]:
        """From a line break inside a quoted scalar opened at ``open_at``: the next content offset and the blank lines
        skipped."""
        empty = 0
        f = self.spaces(i + 1)
        while self.s[f] == "\n":
            empty += 1
            f = self.spaces(f + 1)
        if self.s[f] == "\0":
            self.fail(open_at, f"unterminated {self.s[open_at]} quote")
        if self.marker(f):
            self.fail(f, "a document marker cannot appear inside a quoted value")
        if self.col(f) <= n:
            self.fail(f, "a continuation line must be indented more than its block")
        return f, empty

    def block_scalar(self, j: int, n: int, tag: str | None, anchor: str | None) -> YNode:
        """A literal (``|``) or folded (``>``) block scalar whose header is at ``j``, inside a block collection indented
        ``n``."""
        s = self.s
        i = j + 1
        chomp = "clip"
        if s[i] in "+-":
            chomp = "keep" if s[i] == "+" else "strip"
            i += 1
        if s[i] in "0123456789":
            self.fail(j, "block scalar indentation indicators (|2) are not supported")
        header = self.end_or_fail(i, "unexpected text after the block scalar header")
        lines: list[str] = []
        indent = -1
        lead = 0
        lead_at = -1
        last = -1
        last_end = header
        k = header
        while k < self.len:
            st = k + 1
            nl = s.find("\n", st)
            if nl < 0:
                break
            f = self.spaces(st)
            if f == nl:
                if indent < 0:
                    if f - st > lead:
                        lead = f - st
                        lead_at = st
                    lines.append("")
                elif f - st > indent:
                    # Spaces past the indentation are text (a line of spaces), not an empty line.
                    lines.append(s[st + indent : nl])
                    last = len(lines) - 1
                    last_end = nl
                else:
                    lines.append("")
                k = nl
                continue
            width = f - st
            if indent < 0:
                if width <= n:
                    break
                indent = width
                if lead > indent:
                    self.fail(lead_at, "a leading blank line of a block scalar cannot be indented more than its text")
            elif width < indent:
                break
            lines.append(s[st + indent : nl])
            last = len(lines) - 1
            last_end = nl
            k = nl
        if s[j] == "|":
            body = "\n".join(lines[: last + 1])
        else:
            prev = ""
            empty = 0
            parts: list[str] = []
            for x in range(last + 1):
                line = lines[x]
                if line == "":
                    empty += 1
                    continue
                kind = "spaced" if line[0] == " " else "text"
                if prev == "":
                    parts.extend(("\n" * empty, line))
                elif prev == "text" and kind == "text":
                    parts.extend((" " if empty == 0 else "\n" * empty, line))
                else:
                    parts.extend(("\n" * (empty + 1), line))
                prev = kind
                empty = 0
            body = "".join(parts)
        if last < 0:
            value = "\n" * len(lines) if chomp == "keep" else ""
        elif chomp == "strip":
            value = body
        elif chomp == "clip":
            value = f"{body}\n"
        else:
            value = f"{body}\n" + "\n" * (len(lines) - last - 1)
        self.end = last_end
        return self.scalar_node(j, value, False, tag, anchor)

    def unclosed(self) -> NoReturn:
        bracket = self.s[self.flow_outer]
        self.fail(self.flow_outer, f"unclosed {bracket}; add the matching {']' if bracket == '[' else '}'}")

    def flow_skip(self, i: int, n: int) -> int:
        """Spaces, line breaks and comments inside a flow collection; lines must be indented more than ``n``."""
        s = self.s
        while True:
            c = s[i]
            if c == " ":
                i += 1
            elif c == "#":
                if s[i - 1] != " " and s[i - 1] != "\n":
                    self.fail(i, "a comment needs a space before #")
                i = s.find("\n", i)
            elif c == "\n":
                f = self.spaces(i + 1)
                d = s[f]
                if d in "\n#":
                    i = f
                elif d == "\0" or self.marker(f):
                    self.unclosed()
                else:
                    cf = self.col(f)
                    if cf > n or (cf == n and d in "]}" and self.flow_level == 1):
                        i = f
                    else:
                        self.unclosed()
            elif c == "\0":
                self.unclosed()
            else:
                return i

    def flow(self, p: int, n: int) -> Step:
        """A flow collection at ``p`` inside a block collection indented ``n``; sets ``stop`` after its closing
        bracket."""
        s = self.s
        self.enter(p)
        if self.flow_level == 0:
            self.flow_outer = p
        self.flow_level += 1
        seq = s[p] == "["
        close = "]" if seq else "}"
        out = YNode("seq" if seq else "map", p)
        i = p + 1
        while True:
            i = self.flow_skip(i, n)
            if s[i] == close:
                i += 1
                break
            if s[i] == ",":
                self.fail(i, "a flow collection cannot have an empty entry")
            i = self.flow_skip((yield self.flow_entry(i, n, seq, out)), n)
            if s[i] == ",":
                i += 1
                continue
            if s[i] == close:
                i += 1
                break
            self.fail(i, f'expected "," or "{close}"')
        self.flow_level -= 1
        if self.flow_level == 0:
            self.flow_outer = -1
        self.depth -= 1
        self.stop = i
        return out

    def flow_entry(self, i: int, n: int, seq: bool, out: YNode) -> Step:
        """One entry of a flow collection at ``i``: a value, or ``key: value`` (a one-pair mapping in a sequence)."""
        s = self.s
        key, multiline, json = yield self.flow_node(i, n, True)
        end = self.stop
        k = self.spaces(end)
        if s[k] != ":":
            if s[self.flow_skip(end, n)] == ":":
                self.fail(self.flow_skip(end, n), 'a key must fit on one line with its ":"')
            if seq:
                out.items.append(key)
            else:
                out.items.extend((key, self.scalar_node(end, "", True)))
            return end
        if multiline:
            self.fail(i, "a key must fit on one line")
        if key.kind in ("map", "seq"):
            self.fail(i, "a flow collection cannot be a key")
        after = s[k + 1]
        if not self.sep(k + 1) and (seq or not json or after in ",]}"):
            self.fail(k, 'a ":" needs a space after it; quote the value')
        v = self.flow_skip(k + 1, n)
        if s[v] == "," or s[v] == ("]" if seq else "}"):
            value = self.scalar_node(k + 1, "", True)
            stop = v
        else:
            value = (yield self.flow_node(v, n, False))[0]
            stop = self.stop
        if seq:
            pair = YNode("map", i)
            pair.items.extend((key, value))
            out.items.append(pair)
        else:
            out.items.extend((key, value))
        return stop

    def flow_node(self, i: int, n: int, keyed: bool) -> Step:
        """A flow node at ``i``: (node, spans lines, JSON-like (quoted or a collection)); sets ``stop`` after it."""
        s = self.s
        tag, anchor, j = self.props(i, True)
        c = s[j]
        if c in "[{":
            if tag == "!":
                self.fail(i, "the ! tag applies only to a scalar")
            flow = self.complete((yield self.flow(j, n)), anchor)
            flow.tag = tag
            return flow, False, True
        if c in "\"'":
            value, after, multiline = self.quoted(j, n)
            self.stop = after
            return self.scalar_node(j, value, False, tag, anchor), multiline, True
        if c == "*":
            if j != i:
                self.fail(i, "an alias cannot have a tag or anchor")
            name, after = self.alias(j, True)
            self.stop = after
            return self.alias_node(j, name), False, False
        if c == "-" and (self.sep(j + 1) or s[j + 1] in ",]}"):
            self.fail(j, "a flow entry cannot be a lone -; quote it")
        if c in "|>":
            self.fail(j, "a block scalar (| or >) cannot appear in a flow collection")
        self.plain_start(j, keyed)
        return self.flow_plain(j, n, tag, anchor)

    def flow_plain(self, j: int, n: int, tag: str | None, anchor: str | None) -> tuple[YNode, bool, bool]:
        """A plain scalar inside a flow collection at ``j``; sets ``stop`` where it ends."""
        s = self.s
        stop = j + _match_len(_FLOW_PLAIN, s, j)
        parts = [s[j:stop].rstrip(" ")]
        multiline = False
        while s[stop] == "\n":
            empty = 0
            f = self.spaces(stop + 1)
            while s[f] == "\n":
                empty += 1
                f = self.spaces(f + 1)
            d = s[f]
            if d in "\0#,[]{}" or (d == ":" and (self.sep(f + 1) or s[f + 1] in ",[]{}")):
                break
            if self.marker(f) or self.col(f) <= n:
                break
            nxt = f + _match_len(_FLOW_PLAIN, s, f)
            parts.extend((" " if empty == 0 else "\n" * empty, s[f:nxt].rstrip(" ")))
            multiline = True
            stop = nxt
        self.stop = stop
        return self.scalar_node(j, "".join(parts), True, tag, anchor), multiline, False
