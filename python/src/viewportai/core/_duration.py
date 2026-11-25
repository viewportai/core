"""Human durations in authored documents: ``500ms``, ``30s``, ``5m``, ``4h``, ``7d``."""

from __future__ import annotations

import re
from typing import Final

from ._errors import SpecError, SpecIssue
from ._json import MAX_SAFE_INTEGER, format_number, quote

__all__ = ["format_duration", "parse_duration"]

_UNITS: Final = {"ms": 1, "s": 1_000, "m": 60_000, "h": 3_600_000, "d": 86_400_000}
_DURATION: Final = re.compile(r"(0|[1-9][0-9]*)(ms|s|m|h|d)")


def parse_duration(text: str, *, at: str = "", file: str | None = None) -> int:
    """Milliseconds for ``<integer><ms|s|m|h|d>``. Anything else raises ``SpecError`` (``core.duration_invalid``)."""
    m = _DURATION.fullmatch(text) if isinstance(text, str) else None  # pyright: ignore[reportUnnecessaryIsInstance]
    # More than 20 digits is past 2^53 anyway; checking first keeps int() under Python's 4300-digit limit.
    ms = int(m.group(1)) * _UNITS[m.group(2)] if m and len(m.group(1)) <= 20 else None
    if ms is None or ms > MAX_SAFE_INTEGER:
        shown = quote(text) if isinstance(text, str) else repr(text)  # pyright: ignore[reportUnnecessaryIsInstance]
        raise SpecError(
            [
                SpecIssue(
                    path=at,
                    code="duration_invalid",
                    message=f"expected a duration like 500ms, 30s, 5m, 4h or 7d, got {shown}",
                    file=file,
                )
            ],
            code="core.duration_invalid",
        )
    return ms


def format_duration(ms: float) -> str:
    """The largest exact unit: ``90000`` -> ``90s``, ``5400000`` -> ``90m``, ``1500`` -> ``1500ms``."""
    for unit in ("d", "h", "m", "s"):
        size = _UNITS[unit]
        if ms != 0 and ms % size == 0:
            return f"{format_number(ms // size if isinstance(ms, int) else ms / size)}{unit}"
    return f"{format_number(ms)}ms"
