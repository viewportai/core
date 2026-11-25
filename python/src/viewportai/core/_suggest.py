"""Did-you-mean suggestions, identical to TypeScript."""

from __future__ import annotations

from collections.abc import Iterable

__all__ = ["did_you_mean", "edit_distance"]


def edit_distance(a: str, b: str) -> int:
    """Optimal string alignment distance (Damerau-Levenshtein with adjacent transpositions), by code point."""
    rows = len(a) + 1
    cols = len(b) + 1
    d = [[0] * cols for _ in range(rows)]
    for i in range(rows):
        d[i][0] = i
    for j in range(cols):
        d[0][j] = j
    for i in range(1, rows):
        for j in range(1, cols):
            cost = 0 if a[i - 1] == b[j - 1] else 1
            v = min(d[i - 1][j] + 1, d[i][j - 1] + 1, d[i - 1][j - 1] + cost)
            if i > 1 and j > 1 and a[i - 1] == b[j - 2] and a[i - 2] == b[j - 1]:
                v = min(v, d[i - 2][j - 2] + 1)
            d[i][j] = v
    return d[-1][-1]


def did_you_mean(key: str, candidates: Iterable[str]) -> str | None:
    """The closest candidate within distance 2 that is also less than half the key's length away.

    Ties go to the candidate that sorts first (by code point), so the answer is stable.
    """
    best: str | None = None
    best_d = float("inf")
    limit = min(2, -(-len(key) // 2) - 1)
    for c in sorted(candidates):
        dist = edit_distance(key, c)
        if dist <= limit and dist < best_d:
            best, best_d = c, dist
    return best
