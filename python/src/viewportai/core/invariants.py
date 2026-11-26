"""``viewportai.core.invariants``: the ``invariant/v1`` document (schemas/invariant/v1.json) and ``parse_invariants``,
identical to ``@viewportai/core/invariants``.

Core validates and normalizes; it does not evaluate. HITL enforces invariants before each action and Evals asserts
them over a finished trajectory, both from the same parsed form, so one document gives one verdict at runtime and in
tests. Semantics: core DESIGN.md, "Invariants".
"""

from __future__ import annotations

import json
import math
from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass, field
from typing import Any, Final, Literal, TypeAlias, cast

from ._duration import parse_duration
from ._errors import SpecError, SpecIssue
from ._matcher import MATCHER_OPERATORS, MatcherOperator, compile_matcher, glob_to_regex
from ._path import PathSegment, format_path, parse_path
from ._suggest import did_you_mean

__all__ = [
    "APPROVAL_STATUSES",
    "INVARIANT_KINDS",
    "INVARIANT_SCOPES",
    "InvariantKind",
    "InvariantScope",
    "ParsedInvariant",
    "parse_invariants",
]

APPROVAL_STATUSES: Final = ("allowed", "approved", "denied", "expired", "cancelled")
"""Statuses an ``approval`` event can carry."""
INVARIANT_SCOPES: Final = ("thread", "session", "actor", "tenant")
"""Where HITL keeps the history an invariant reads. Evals ignores it."""
INVARIANT_KINDS: Final = ("after", "not_after", "followed_by", "limit", "never")
"""The operators; an invariant has exactly one."""

InvariantKind: TypeAlias = Literal["after", "not_after", "followed_by", "limit", "never"]
InvariantScope: TypeAlias = Literal["thread", "session", "actor", "tenant"]
Selector: TypeAlias = Mapping[str, Any]
"""``{tool, args?, ok?}``, ``{approval: {tool?, status?}}`` or ``{event, where?}``, as authored."""

_KEYS: Final = ("name", "each", *INVARIANT_KINDS, "same", "scope", "effect")
# Selectors may use every matcher operator except `judge`: an invariant must be decidable without a model.
_OPERATORS: Final[tuple[MatcherOperator, ...]] = tuple(o for o in MATCHER_OPERATORS if o != "judge")
_SELECTOR_SHAPE: Final = (
    "expected a selector: { tool, args?, ok? }, { approval: { tool?, status? } } or { event, where? }"
)


@dataclass(frozen=True, slots=True)
class Correlation:
    """A pair of paths: resolved on the guarded event and on the other event, the two values must be deep-equal."""

    guarded: str
    other: str


@dataclass(frozen=True, slots=True)
class Limit:
    max: float
    by: str | None = None
    sum: str | None = None
    per_ms: int | None = None


@dataclass(frozen=True, slots=True)
class ParsedInvariant:
    """An invariant after ``parse_invariants``: defaults applied, durations in milliseconds, correlation as pairs."""

    name: str
    kind: InvariantKind
    doc: Mapping[str, Any]
    """The invariant as authored."""
    each: Selector | None = None
    """The guarded events; ``None`` for ``never``."""
    target: Selector | None = None
    """The operator's selector (``followed_by`` without ``within``); ``None`` for ``limit``."""
    within_ms: int | None = None
    limit: Limit | None = None
    same: tuple[Correlation, ...] = ()
    scope: InvariantScope = "thread"
    effect: Literal["deny", "ask"] = "deny"
    warnings: tuple[SpecIssue, ...] = field(default=())
    """Load-time warnings, e.g. ``invariant.uncorrelated``. Never errors."""
    file: str | None = None
    line: int | None = None
    column: int | None = None


def _shown(v: object) -> str:
    try:
        return json.dumps(v, ensure_ascii=False)
    except (TypeError, ValueError):
        return repr(v)


def parse_invariants(
    raw: object,
    *,
    file: str | None = None,
    at: Sequence[PathSegment] = (),
    locate: Callable[[Sequence[PathSegment]], Any] | None = None,
) -> list[ParsedInvariant]:
    """Validate an ``invariants:`` list and return it normalized. Raises ``SpecError`` (``core.invariant_invalid``)
    listing every problem; warnings (``invariant.uncorrelated``) are returned on each invariant, never raised.

    ``at`` prefixes issue paths (``["invariants"]``); ``locate`` (a ``YamlDocument.locate``) adds positions.
    """
    issues: list[SpecIssue] = []

    def where(path: Sequence[PathSegment]) -> tuple[int | None, int | None]:
        pos = locate(path) if locate is not None else None
        return (pos.line, pos.column) if pos is not None else (None, None)

    def add(path: Sequence[PathSegment], code: str, message: str, candidates: Sequence[str] | None = None) -> None:
        line, column = where(path)
        last = path[-1] if path else None
        suggestion = did_you_mean(last, candidates) if candidates and isinstance(last, str) else None
        issue = SpecIssue(
            path=format_path(path),
            code=code,
            message=message,
            suggestion=suggestion,
            file=file,
            line=line,
            column=column,
        )
        issues.append(issue)

    def enum_issue(path: Sequence[PathSegment], value: object, message: str, candidates: Sequence[str]) -> None:
        """An enum issue suggests from the bad value, not the key."""
        line, column = where(path)
        suggestion = did_you_mean(value, candidates) if isinstance(value, str) else None
        issues.append(
            SpecIssue(
                path=format_path(path),
                code="enum",
                message=message,
                suggestion=suggestion,
                file=file,
                line=line,
                column=column,
            )
        )

    def names(v: object, path: list[PathSegment], what: str) -> list[str] | None:
        items = [v] if isinstance(v, str) else v
        if (
            not isinstance(items, list)
            or not items
            or not all(isinstance(x, str) and x for x in cast("list[object]", items))
        ):
            add(path, "type", f"expected {what}: a non-empty string or list of strings")
            return None
        return cast("list[str]", items)

    def globs(v: object, path: list[PathSegment]) -> None:
        for p in names(v, path, "a tool name or glob") or []:
            r = glob_to_regex(p)
            if isinstance(r, str):
                add(path, "glob_invalid", r)

    def matcher(v: object, path: list[PathSegment]) -> None:
        try:
            compile_matcher(
                cast("Any", v),
                at=format_path(path),
                operators=_OPERATORS,
                file=file,
            )
        except SpecError as e:
            issues.extend(e.issues)
        except RecursionError:
            add(path, "nesting_limit", "nested too deeply to check")

    def json_path(v: object, path: list[PathSegment]) -> str | None:
        if not isinstance(v, str) or not v.startswith("$"):
            add(path, "path_invalid", f"expected a JSONPath starting with $, got {_shown(v)}")
            return None
        try:
            parse_path(v)
        except SpecError as e:
            add(path, "path_invalid", e.issues[0].message if e.issues else str(e))
            return None
        return v

    def duration(v: object, path: list[PathSegment]) -> int | None:
        try:
            return parse_duration(cast("str", v))
        except SpecError:
            add(path, "duration_invalid", f"expected a duration like 30s, 15m, 24h or 7d, got {_shown(v)}")
            return None

    def selector(v: object, path: list[PathSegment], extra: Sequence[str] = ()) -> None:
        if not isinstance(v, Mapping):
            add(path, "type", _SELECTOR_SHAPE)
            return
        s = cast("Mapping[str, Any]", v)
        keys = [k for k in s if k not in extra]
        if "tool" in s:
            for k in keys:
                if k not in ("tool", "args", "ok"):
                    add([*path, k], "unknown_key", "a tool selector has tool, args and ok", ("tool", "args", "ok"))
            if "ok" in s and not isinstance(s["ok"], bool):
                add([*path, "ok"], "type", "expected true or false")
            globs(s["tool"], [*path, "tool"])
            if "args" in s:
                # A field pattern or operators over the object; null, a list or a scalar would match nothing.
                if isinstance(s["args"], Mapping):
                    matcher(cast("Mapping[str, object]", s["args"]), [*path, "args"])
                else:
                    add([*path, "args"], "type", "expected an object: a field pattern or operators")
            return
        if "approval" in s:
            for k in keys:
                if k == "ok":
                    add([*path, k], "ok_not_allowed", "ok filters tool_call events; approval selectors use status")
                elif k != "approval":
                    add([*path, k], "unknown_key", "an approval selector has only approval", ("approval",))
            a = s["approval"]
            if not isinstance(a, Mapping):
                add([*path, "approval"], "type", "expected { tool?, status? }")
                return
            am = cast("Mapping[str, Any]", a)
            for k in am:
                if k not in ("tool", "status"):
                    add([*path, "approval", k], "unknown_key", "expected tool or status", ("tool", "status"))
            if "tool" in am:
                globs(am["tool"], [*path, "approval", "tool"])
            if "status" in am:
                for st in names(am["status"], [*path, "approval", "status"], "a status") or []:
                    if st not in APPROVAL_STATUSES:
                        enum_issue(
                            [*path, "approval", "status"],
                            st,
                            f'unknown status "{st}"; expected {", ".join(APPROVAL_STATUSES)}',
                            APPROVAL_STATUSES,
                        )
            return
        if "event" in s:
            for k in keys:
                if k == "ok":
                    add([*path, k], "ok_not_allowed", "ok filters tool_call events only")
                elif k not in ("event", "where"):
                    add([*path, k], "unknown_key", "an event selector has event and where", ("event", "where"))
            if not isinstance(s["event"], str) or not s["event"]:
                add([*path, "event"], "type", "expected an event type")
            if "where" in s:
                # A field pattern or operators over the object; null, a list or a scalar would match nothing.
                if isinstance(s["where"], Mapping):
                    matcher(cast("Mapping[str, object]", s["where"]), [*path, "where"])
                else:
                    add([*path, "where"], "type", "expected an object: a field pattern or operators")
            return
        add(path, "selector_invalid", "a selector needs tool, approval or event")

    def fail() -> SpecError:
        return SpecError(issues, code="core.invariant_invalid", subject=file)

    if not isinstance(raw, list):
        add(list(at), "type", "expected a list of invariants")
        raise fail()
    out: list[ParsedInvariant] = []
    seen: set[str] = set()
    for i, item in enumerate(cast("list[object]", raw)):
        path: list[PathSegment] = [*at, i]
        if not isinstance(item, Mapping):
            add(path, "type", "expected an invariant mapping")
            continue
        inv = cast("Mapping[str, Any]", item)
        for k in inv:
            if k not in _KEYS:
                add([*path, k], "unknown_key", f"unknown key; expected one of {', '.join(_KEYS)}", _KEYS)
        name = inv.get("name")
        if not isinstance(name, str) or not name:
            add([*path, "name"], "required", "an invariant needs a name")
        elif name in seen:
            add([*path, "name"], "duplicate_name", f'invariant "{name}" is defined twice')
        else:
            seen.add(name)
        kinds = [k for k in INVARIANT_KINDS if k in inv]  # null is present, never absent
        if len(kinds) != 1:
            add(
                path,
                "operator_missing" if not kinds else "operator_ambiguous",
                "an invariant has exactly one of after, not_after, followed_by, limit, never",
            )
            continue
        kind = cast("InvariantKind", kinds[0])
        each = inv.get("each")
        if kind == "never" and "each" in inv:
            add([*path, "each"], "unexpected", "never selects its own events; drop each")
        if kind != "never" and "each" not in inv:
            add([*path, "each"], "required", f"{kind} needs each: the guarded events")
        if kind != "never" and "each" in inv:
            selector(each, [*path, "each"])

        within_ms: int | None = None
        limit: Limit | None = None
        target: Selector | None = None
        if kind == "limit":
            lim = inv["limit"]
            if not isinstance(lim, Mapping):
                add([*path, "limit"], "type", "expected { max, by?, per?, sum? }")
            else:
                lm = cast("Mapping[str, Any]", lim)
                for k in lm:
                    if k not in ("max", "by", "per", "sum"):
                        add(
                            [*path, "limit", k],
                            "unknown_key",
                            "expected max, by, per or sum",
                            ("max", "by", "per", "sum"),
                        )
                mx = lm.get("max")
                try:
                    bad_max = (
                        isinstance(mx, bool)
                        or not isinstance(mx, (int, float))
                        or not math.isfinite(mx)
                        or mx < 0
                        or ("sum" not in lm and not float(mx).is_integer())
                    )
                except OverflowError:  # an integer too large for a double is not a finite number
                    bad_max = True
                if bad_max:
                    add([*path, "limit", "max"], "type", "expected a number >= 0 (an integer when counting)")
                by = json_path(lm["by"], [*path, "limit", "by"]) if "by" in lm else None
                total = json_path(lm["sum"], [*path, "limit", "sum"]) if "sum" in lm else None
                per_ms = duration(lm["per"], [*path, "limit", "per"]) if "per" in lm else None
                if not bad_max:
                    limit = Limit(max=cast("float", mx), by=by, sum=total, per_ms=per_ms)
        else:
            t: object = inv[kind]
            if kind == "followed_by" and isinstance(t, Mapping) and "within" in t:
                within_ms = duration(cast("Mapping[str, Any]", t)["within"], [*path, kind, "within"])
            selector(inv[kind], [*path, kind], ("within",) if kind == "followed_by" else ())
            if isinstance(t, Mapping):
                target = {
                    k: v
                    for k, v in cast("Mapping[str, Any]", t).items()
                    if not (kind == "followed_by" and k == "within")
                }

        same: list[Correlation] = []
        raw_same = inv.get("same")
        if isinstance(raw_same, Mapping):
            entries = list(cast("Mapping[str, Any]", raw_same).items())
            if not entries:
                add([*path, "same"], "type", "expected a non-empty map of guarded path to other path")
            for g, o in entries:
                gp = json_path(g, [*path, "same", g]) or g
                op = json_path(o, [*path, "same", g]) or str(o)
                same.append(Correlation(gp, op))
        elif "same" in inv:
            for j, p in enumerate(names(raw_same, [*path, "same"], "a JSONPath, a list of them, or a map") or []):
                v = json_path(p, [*path, "same", j] if isinstance(raw_same, list) else [*path, "same"]) or p
                same.append(Correlation(v, v))
        if "same" in inv and kind not in ("after", "not_after", "followed_by"):
            add([*path, "same"], "unexpected", "same correlates after, not_after and followed_by")
        scope = inv.get("scope")
        if "scope" in inv and scope not in INVARIANT_SCOPES:
            enum_issue([*path, "scope"], scope, f"expected {', '.join(INVARIANT_SCOPES)}", INVARIANT_SCOPES)
        effect = inv.get("effect")
        if "effect" in inv and effect not in ("deny", "ask"):
            enum_issue([*path, "effect"], effect, "expected deny or ask", ("deny", "ask"))

        line, column = where(path)
        warnings: tuple[SpecIssue, ...] = ()
        if kind in ("after", "not_after") and not same:
            warnings = (
                SpecIssue(
                    path=format_path(path),
                    code="invariant.uncorrelated",
                    message=f"{kind} has no same: one earlier event covers every later guarded event",
                    file=file,
                    line=line,
                    column=column,
                ),
            )
        out.append(
            ParsedInvariant(
                name=name if isinstance(name, str) else "",
                kind=kind,
                doc=inv,
                each=cast("Selector", each) if kind != "never" and "each" in inv else None,
                target=target,
                within_ms=within_ms,
                limit=limit,
                same=tuple(same),
                scope=scope if scope in INVARIANT_SCOPES else "thread",
                effect=effect if effect in ("deny", "ask") else "deny",
                warnings=warnings,
                file=file,
                line=line,
                column=column,
            )
        )
    if issues:
        raise fail()
    return out
