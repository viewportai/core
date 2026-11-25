"""Simple case folding from a pinned Unicode table (16.0.0, CaseFolding.txt statuses C and S).

``icontains`` gives the same answer in every language and runtime. Not ``str.lower()`` and not ``str.casefold()``
(full folding: "ß" becomes "ss").
"""

from __future__ import annotations

from functools import cache

from ._casefold import CASEFOLD_TABLE

__all__ = ["fold_case"]


@cache
def _table() -> dict[int, int]:
    table: dict[int, int] = {}
    for run in CASEFOLD_TABLE.split(";"):
        start, count, step, delta = (int(x, 36) for x in run.split(","))
        for i in range(count):
            cp = start + i * step
            table[cp] = cp + delta
    return table


def fold_case(s: str) -> str:
    """Map every code point through Unicode simple case folding."""
    return s.translate(_table())
