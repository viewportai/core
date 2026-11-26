"""The Viewport error model (FOUNDATIONS section 6).

Exceptions mean "you used it wrong" or "the world broke". Outcomes (a failed match, an over-budget run) are values.
Every Viewport package subclasses these, so ``isinstance(err, ViewportError)`` works across packages.
"""

from __future__ import annotations

import pickle
import threading
from collections.abc import Iterable, Mapping, Sequence
from dataclasses import dataclass, replace
from typing import Any, cast

__all__ = ["DOCS_BASE", "SpecError", "SpecIssue", "ViewportError", "format_issue"]

DOCS_BASE = "https://docs.getviewport.com/errors/"


class ViewportError(Exception):
    """Base class of every Viewport error. ``code`` is stable API, the message is for humans."""

    code: str
    details: Mapping[str, object] | None = None
    docs_url: str

    def __init__(self, code: str, message: str, *, details: Mapping[str, object] | None = None) -> None:
        super().__init__(message)
        self.code = code
        self.details = details
        self.docs_url = f"{DOCS_BASE}{code}"

    @property
    def message(self) -> str:
        return str(self.args[0]) if self.args else ""

    @property
    def unpicklable(self) -> tuple[str, ...]:
        """Names of the attributes dropped when this error was pickled (a lock, a live connection), or ``()``."""
        return _names(getattr(self, "_viewport_unpicklable", ()))

    def __reduce__(self) -> tuple[object, ...]:
        """Pickle without calling ``__init__``: durable runtimes (DBOS) pickle exceptions raised inside a step, and a
        subclass's constructor (``SpecError(issues)``, HITL's errors) cannot be called with the message alone. Every
        attribute that pickles is kept; one that does not (a lock, a live connection) is dropped and named in
        ``unpicklable``, so the error and its ``code`` always survive the step boundary.

        An attribute that is an error (or holds only errors) is never probed: its own ``__reduce__`` drops its bad
        attributes when it is pickled, so a chain of errors pickles in linear time, a bad attribute inside an inner
        error never drops the whole ``inner``, and a reference back to this error is kept. ``details`` keeps its
        picklable items. State (not constructor arguments) carries the values, so reference cycles and ``__slots__``
        round-trip. A subclass whose ``__getstate__`` returns something other than a dict (or a ``(dict, slots)``
        pair) gets that state back unchanged in its own ``__setstate__``."""
        state, raw = _state_of(self)
        nested = bool(_active())
        if state is None:
            return (_rebuild, (type(self), self.args if nested else _safe_args(self)), raw)
        if nested:
            # Met while another error probes its attributes: return as is, so the probe stays linear and a cycle ends.
            return (_rebuild, (type(self), self.args), state)
        active = _active()
        active.add(id(self))
        try:
            dropped = list(_names(state.pop("_viewport_unpicklable", ())))
            for key in list(state):
                value = state[key]
                if _only_errors(value):
                    continue
                try:
                    pickle.dumps(value)
                except Exception:
                    del state[key]
                    if key == "details" and isinstance(value, Mapping):
                        kept, lost = _picklable_items(cast("Mapping[object, object]", value))
                        state[key] = kept
                        dropped.extend(f"details.{k}" for k in lost)
                    else:
                        dropped.append(key)
            args = _safe_args(self)
        finally:
            active.discard(id(self))
        if dropped:
            state["_viewport_unpicklable"] = tuple(dropped)
        return (_rebuild, (type(self), args), state)

    def __setstate__(self, state: dict[str, Any] | None) -> None:
        for key, value in (state or {}).items():
            object.__setattr__(self, key, value)


_local = threading.local()


def _active() -> set[int]:
    return cast("set[int]", _local.__dict__.setdefault("active", set()))


def _names(value: object) -> tuple[str, ...]:
    if isinstance(value, tuple) and all(isinstance(x, str) for x in cast("tuple[object, ...]", value)):
        return cast("tuple[str, ...]", value)
    return ()


def _only_errors(value: object, seen: set[int] | None = None) -> bool:
    """Whether ``value`` is an error, or a non-empty list, tuple, set or dict holding only errors (checked
    recursively), so it is left for the errors' own ``__reduce__``."""
    if isinstance(value, ViewportError):
        return True
    if not isinstance(value, (list, tuple, set, frozenset, dict)):
        return False
    box = cast("Iterable[object]", value)
    seen = set() if seen is None else seen
    if id(box) in seen:
        return False
    seen.add(id(box))
    items = cast("Iterable[object]", cast("dict[object, object]", value).values()) if isinstance(value, dict) else box
    count = 0
    for item in items:
        count += 1
        if not _only_errors(item, seen):
            return False
    if isinstance(value, dict) and not all(isinstance(k, (str, int)) for k in cast("dict[object, object]", value)):
        return False
    return count > 0


def _picklable_items(items: Mapping[object, object]) -> tuple[dict[object, object], list[str]]:
    kept: dict[object, object] = {}
    lost: list[str] = []
    for k, v in items.items():
        try:
            if not _only_errors(v):
                pickle.dumps((k, v))
            kept[k] = v
        except Exception:
            lost.append(str(k))
    return kept, lost


def _safe_args(err: ViewportError) -> tuple[object, ...]:
    """``err.args``, or ``(message,)`` when the arguments do not pickle."""
    if _only_errors(err.args):
        return err.args
    try:
        pickle.dumps(err.args)
    except Exception:
        return (err.message,)
    return err.args


def _plain(value: object) -> object:
    return value


def _state_of(err: ViewportError) -> tuple[dict[str, object] | None, object]:
    """The error's state from its own ``__getstate__`` (so a subclass can hide an attribute), as one dict: the
    ``(dict, slots)`` form is merged. Any other shape comes back as ``(None, raw)`` to pass through unchanged."""
    raw: object = err.__getstate__()
    same = _plain(raw)
    if isinstance(raw, dict):
        return dict(cast("dict[str, object]", raw)), same
    if isinstance(raw, tuple):
        parts = cast("tuple[object, ...]", raw)
        if len(parts) == 2 and all(p is None or isinstance(p, dict) for p in parts):
            state: dict[str, object] = {}
            for part in parts:
                if isinstance(part, dict):
                    state.update(cast("dict[str, object]", part))
            return state, same
    return None, same


def _rebuild(cls: type[ViewportError], args: tuple[object, ...]) -> ViewportError:
    err = cls.__new__(cls)
    Exception.__init__(err, *args)
    return err


@dataclass(frozen=True, slots=True)
class SpecIssue:
    """One problem in an authored document: where it is and what is wrong."""

    path: str
    """Dotted/bracket path inside the document, ``expect.tools.calls[0].args``. Empty string for the root."""
    code: str
    """Stable reason code, e.g. ``unknown_key``, ``type``, ``required``, ``regex_invalid``."""
    message: str
    suggestion: str | None = None
    """A did-you-mean candidate, e.g. for a misspelled key."""
    file: str | None = None
    line: int | None = None
    """1-based."""
    column: int | None = None
    """1-based, in Unicode code points."""

    def with_location(
        self, *, file: str | None = None, line: int | None = None, column: int | None = None
    ) -> SpecIssue:
        return replace(self, file=file if file is not None else self.file, line=line, column=column)


def format_issue(issue: SpecIssue) -> str:
    """``file:line:column path: message. Did you mean "x"?``"""
    where = ""
    if issue.file is not None:
        where = issue.file
        if issue.line is not None:
            where += f":{issue.line}" + (f":{issue.column}" if issue.column is not None else "")
        where += " "
    hint = f'. Did you mean "{issue.suggestion}"?' if issue.suggestion is not None else ""
    return f"{where}{issue.path or '(root)'}: {issue.message}{hint}"


def _format_issues(issues: Sequence[SpecIssue], subject: str | None) -> str:
    lines = [format_issue(i) for i in issues]
    if len(lines) == 1 and subject is None:
        return lines[0]
    head = f"{subject or 'document'} is invalid ({len(issues)} issue{'' if len(issues) == 1 else 's'})"
    return "\n".join([head, *(f"  {line}" for line in lines)])


class SpecError(ViewportError):
    """An authored document (a matcher, a case, a policy, YAML) is invalid. Carries every issue found."""

    issues: list[SpecIssue]

    def __init__(
        self,
        issues: Sequence[SpecIssue],
        *,
        code: str = "core.spec_invalid",
        subject: str | None = None,
        details: Mapping[str, object] | None = None,
    ) -> None:
        super().__init__(code, _format_issues(issues, subject), details=details)
        self.issues = list(issues)
