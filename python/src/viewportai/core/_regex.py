"""RE2 regular expressions: linear time, no lookaround or backreferences, identical semantics to
TypeScript's re2js. Flags: ``i`` (case-insensitive), ``m`` (multi-line), ``s`` (dot matches newline).
"""

from __future__ import annotations

import importlib
import re
from dataclasses import dataclass, field
from typing import Any

from ._json import quote

__all__ = ["CompiledRegex", "try_compile_regex"]

_FLAGS = re.compile(r"[ims]*")
_SURROGATE = re.compile("[\ud800-\udfff]")
_ANY_BYTE = re.compile(r"(?<!\\)(?:\\\\)*\\C")
_QUOTED = re.compile(r"(?<!\\)(?:\\\\)*\\Q")
# C++ RE2's error texts, rewritten in re2js's words (TypeScript's): one message per error in both languages.
_MESSAGES = (
    ("missing ): ", "missing closing ): "),
    ("unexpected ): ", "unexpected ): "),
    ("missing ]: ", "missing closing ]: "),
    ("invalid character class range: ", "invalid character class range: "),
    ("invalid character class: ", "invalid character class: "),
    ("bad repetition operator: ", "invalid nested repetition operator: "),
    ("no argument for repetition operator: ", "missing argument to repetition operator: "),
    ("invalid repetition size: ", "invalid repeat count: "),
    ("invalid escape sequence: ", "invalid escape sequence: "),
    ("invalid named capture group: ", "invalid named capture: "),
    ("invalid perl operator: ", "invalid or unsupported Perl syntax: "),
)


def _canonical(text: str) -> str:
    """RE2's message as re2js words it: re2js's phrase, and the offending text in backticks."""
    if text == "trailing \\":
        return "trailing backslash at end of expression"
    for cpp, js in _MESSAGES:
        if text.startswith(cpp):
            return f"{js}`{text[len(cpp) :]}`"
    return text


def _duplicate_group(pattern: str) -> str | None:
    """The first capture group name used twice (re2js refuses it, C++ RE2 accepts it), skipping escapes and classes."""
    seen: set[str] = set()
    i = 0
    while i < len(pattern):
        c = pattern[i]
        if c == "\\":
            i += 2
            continue
        if c == "[":
            j = i + 1
            if j < len(pattern) and pattern[j] == "^":
                j += 1
            if j < len(pattern) and pattern[j] == "]":
                j += 1
            while j < len(pattern) and pattern[j] != "]":
                j += 2 if pattern[j] == "\\" else 1
            i = j + 1
            continue
        m = _NAMED.match(pattern, i)
        if m is not None:
            name = m.group(1)
            if name in seen:
                return name
            seen.add(name)
        i += 1
    return None


_NAMED = re.compile(r"\(\?P?<([A-Za-z0-9_]+)>")

# google-re2 ships no type stubs; keep the untyped surface to this module.
re2: Any = importlib.import_module("re2")
_OPTIONS: Any = re2.Options()
_OPTIONS.log_errors = False


@dataclass(frozen=True, slots=True)
class CompiledRegex:
    """A compiled RE2 pattern. ``test`` is an unanchored search."""

    pattern: str
    flags: str
    _search: Any = field(repr=False, compare=False)

    def test(self, text: str) -> bool:
        if _SURROGATE.search(text):
            return False  # not encodable as UTF-8; the matcher reports such values as undecidable first
        return bool(self._search(text))


def try_compile_regex(pattern: str, flags: str = "") -> CompiledRegex | str:
    """Compile, or return an error message. Flags are applied as an inline group so both engines see one pattern."""
    if not _FLAGS.fullmatch(flags):
        return f"invalid flags {quote(flags)}: use i, m, s"
    if _QUOTED.search(pattern):  # re2js and C++ RE2 disagree inside \Q...\E quoting, so both languages refuse it
        return "invalid RE2 pattern: \\Q...\\E quoting is not supported; escape each character instead"
    if _SURROGATE.search(pattern):
        return "invalid RE2 pattern: lone surrogate"
    if _ANY_BYTE.search(pattern):
        return "invalid RE2 pattern: invalid escape sequence: `\\C`"  # re2js rejects \C (any byte); match it
    unique = "".join(sorted(set(flags)))
    source = f"(?{unique}){pattern}" if unique else pattern
    try:
        compiled: Any = re2.compile(source, _OPTIONS)
    except re2.error as err:
        raw: object = err.args[0] if err.args else err
        text = raw.decode("utf-8", "replace") if isinstance(raw, bytes) else str(raw)
        return f"invalid RE2 pattern: {_canonical(text.removeprefix('error parsing regexp: '))}"
    duplicate = _duplicate_group(pattern)
    if duplicate is not None:
        return f"invalid RE2 pattern: duplicate capture group name: `{duplicate}`"
    return CompiledRegex(pattern, flags, compiled.search)
