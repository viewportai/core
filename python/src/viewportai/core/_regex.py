"""RE2 regular expressions (FOUNDATIONS 2.5): linear time, no lookaround or backreferences, identical semantics to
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
        return bool(self._search(text))


def try_compile_regex(pattern: str, flags: str = "") -> CompiledRegex | str:
    """Compile, or return an error message. Flags are applied as an inline group so both engines see one pattern."""
    if not _FLAGS.fullmatch(flags):
        return f"invalid flags {quote(flags)}: use i, m, s"
    unique = "".join(sorted(set(flags)))
    source = f"(?{unique}){pattern}" if unique else pattern
    try:
        compiled: Any = re2.compile(source, _OPTIONS)
    except re2.error as err:
        raw: object = err.args[0] if err.args else err
        text = raw.decode("utf-8", "replace") if isinstance(raw, bytes) else str(raw)
        message = text.removeprefix("error parsing regexp: ")
        return f"invalid RE2 pattern: {message}"
    return CompiledRegex(pattern, flags, compiled.search)
