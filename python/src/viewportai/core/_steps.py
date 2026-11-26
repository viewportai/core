"""Recursion without Python recursion: a nested computation written as generators, each ``yield``ing the nested step
it needs, driven from an explicit stack. Depth then never touches the interpreter's recursion limit (process-global,
so a load in one thread never depends on another thread's stack or settings)."""

from __future__ import annotations

from collections.abc import Generator
from typing import Any

Step = Generator[Any, Any, Any]
"""A step: yields the nested steps it needs and receives their results; returns its own."""


def run(step: Step) -> Any:  # noqa: ANN401 - the step's own result
    """Drive ``step`` and every step it yields from an explicit stack."""
    stack = [step]
    value: Any = None
    while True:
        try:
            nested = stack[-1].send(value)
        except StopIteration as done:
            stack.pop()
            if not stack:
                return done.value
            value = done.value
            continue
        stack.append(nested)
        value = None
