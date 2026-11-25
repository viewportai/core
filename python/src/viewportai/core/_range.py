"""Range: a count constraint. A number means exactly N; ``{"min", "max"}`` gives inclusive bounds."""

from __future__ import annotations

from collections.abc import Mapping
from typing import TypeAlias

from ._errors import SpecIssue
from ._json import format_number, is_integer, is_number, json_type
from ._path import format_path, join_path
from ._suggest import did_you_mean

__all__ = ["Range", "format_range", "in_range", "range_issues"]

Range: TypeAlias = "int | float | Mapping[str, int | float]"
"""``2`` (exactly), or ``{"min": 1, "max": 3}`` (inclusive; either bound may be omitted)."""


def in_range(n: float, range: Range) -> bool:
    """True when ``n`` satisfies the range."""
    if not isinstance(range, Mapping):
        return n == range
    lo = range.get("min")
    hi = range.get("max")
    return (lo is None or n >= lo) and (hi is None or n <= hi)


def format_range(range: Range) -> str:
    """``exactly 2``, ``1..3``, ``>= 1``, ``<= 3``."""
    if not isinstance(range, Mapping):
        return f"exactly {format_number(range)}"
    lo = range.get("min")
    hi = range.get("max")
    if lo is not None and hi is not None:
        return f"{format_number(lo)}..{format_number(hi)}"
    if lo is not None:
        return f">= {format_number(lo)}"
    if hi is not None:
        return f"<= {format_number(hi)}"
    return "any"


def range_issues(value: object, at: str = "") -> list[SpecIssue]:
    """Validate an authored Range: a non-negative integer, or ``{min?, max?}`` with non-negative integers, at least
    one key, and ``min <= max``. Issue paths are prefixed with ``at`` (e.g. ``expect.model_calls``)."""

    def path(seg: str | None = None) -> str:
        return at if seg is None else join_path(at, format_path([seg]))

    def bound(v: object, seg: str | None = None) -> list[SpecIssue]:
        if not is_integer(v):
            return [SpecIssue(path=path(seg), code="type", message=f"expected integer, got {json_type(v)}")]
        if v < 0:  # type: ignore[operator]
            return [SpecIssue(path=path(seg), code="minimum", message="expected >= 0")]
        return []

    if is_number(value):
        return bound(value)
    if not isinstance(value, Mapping):
        return [SpecIssue(path=path(), code="type", message=f"expected integer or object, got {json_type(value)}")]
    obj: Mapping[str, object] = value  # pyright: ignore[reportUnknownVariableType]
    issues: list[SpecIssue] = []
    if len(obj) == 0:
        issues.append(SpecIssue(path=path(), code="min_properties", message="expected at least 1 key"))
    for k in obj:
        if k in ("min", "max"):
            issues.extend(bound(obj[k], k))
        else:
            hint = did_you_mean(k, ["min", "max"])
            issues.append(SpecIssue(path=path(k), code="unknown_key", message="unknown key", suggestion=hint))
    lo = obj.get("min")
    hi = obj.get("max")
    if not issues and is_integer(lo) and is_integer(hi) and lo > hi:  # type: ignore[operator]
        issues.append(SpecIssue(path=path(), code="range_order", message="min must be <= max"))
    return issues
