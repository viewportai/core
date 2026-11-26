"""parse_invariants: the twin of ts/test/invariants.test.ts."""

from __future__ import annotations

from typing import Any

import pytest

from viewportai.core import SpecError
from viewportai.core.invariants import Correlation, Limit, parse_invariants
from viewportai.core.yaml import load_yaml


def _issues(raw: object) -> list[str]:
    try:
        parse_invariants(raw)
    except SpecError as e:
        return [f"{i.path} {i.code}" for i in e.issues]
    return []


def test_normalizes_every_operator() -> None:
    after, limit, followed, never, not_after = parse_invariants(
        [
            {
                "name": "approval before send",
                "each": {"tool": "send_*"},
                "after": {"approval": {"tool": "send_*", "status": ["approved"]}},
                "same": "$.call_id",
            },
            {
                "name": "one charge",
                "each": {"tool": "charge"},
                "limit": {"max": 1, "by": "$.args.booking", "per": "24h"},
                "scope": "tenant",
                "effect": "ask",
            },
            {
                "name": "receipt",
                "each": {"tool": "charge", "ok": True},
                "followed_by": {"tool": "send_receipt", "within": "5m"},
                "same": {"$.args.id": "$.args.charge_id"},
            },
            {"name": "never delete", "never": {"tool": "delete", "args": {"hard": True}}},
            {
                "name": "no charge after cancel",
                "each": {"tool": "charge"},
                "not_after": {"event": "cancelled", "where": {"reason": {"exists": True}}},
                "same": ["$.args.booking"],
            },
        ]
    )
    assert (after.kind, after.scope, after.effect, after.same, after.warnings) == (
        "after",
        "thread",
        "deny",
        (Correlation("$.call_id", "$.call_id"),),
        (),
    )
    assert limit.limit == Limit(max=1, by="$.args.booking", per_ms=86_400_000)
    assert (limit.target, limit.scope, limit.effect) == (None, "tenant", "ask")
    assert followed.target == {"tool": "send_receipt"}
    assert followed.within_ms == 300_000
    assert followed.same == (Correlation("$.args.id", "$.args.charge_id"),)
    assert (never.target, never.each, never.same) == ({"tool": "delete", "args": {"hard": True}}, None, ())
    assert not_after.same == (Correlation("$.args.booking", "$.args.booking"),)


def test_warns_when_after_has_no_same() -> None:
    (inv,) = parse_invariants([{"name": "x", "each": {"tool": "a"}, "after": {"tool": "b"}}], at=["invariants"])
    assert [(w.path, w.code) for w in inv.warnings] == [("invariants[0]", "invariant.uncorrelated")]


def test_reports_every_problem_with_file_and_position() -> None:
    text = (
        "invariants:\n  - name: x\n    never: { tool: '[z-a]' }\n"
        "  - name: y\n    each: { tool: a }\n    limit: { max: 1.5 }\n"
    )
    doc = load_yaml(text)
    with pytest.raises(SpecError) as info:
        parse_invariants(doc.value["invariants"], at=["invariants"], file="policy.yaml", locate=doc.locate)
    assert [(i.path, i.code, i.file, i.line) for i in info.value.issues] == [
        ("invariants[0].never.tool", "glob_invalid", "policy.yaml", 3),
        ("invariants[1].limit.max", "type", "policy.yaml", 6),
    ]


@pytest.mark.parametrize(
    ("raw", "want"),
    [
        (
            [{"name": "x", "never": {"tool": "a", "args": {"judge": {"rubric": "r"}}}}],
            ["[0].never.args.judge operator_not_allowed"],
        ),
        ({"name": "x"}, [" type"]),
        ([1], ["[0] type"]),
        ([{"name": "", "never": 1}], ["[0].name required", "[0].never type"]),
        ([{"name": "x", "never": {"nothing": 1}}], ["[0].never selector_invalid"]),
        (
            [{"name": "x", "never": {"tool": "a"}, "same": "$.id", "each": {"tool": "b"}}],
            ["[0].each unexpected", "[0].same unexpected"],
        ),
        (
            [{"name": "x", "each": {"tool": "a"}, "limit": {"max": 1, "sum": "x", "extra": 1}}],
            ["[0].limit.extra unknown_key", "[0].limit.sum path_invalid"],
        ),
        (
            [{"name": "x", "each": {"tool": "a"}, "followed_by": {"tool": "b", "within": "soon"}, "same": {}}],
            ["[0].followed_by.within duration_invalid", "[0].same type"],
        ),
        (
            [{"name": "x", "each": {"event": ""}, "after": {"approval": 1}, "effect": "maybe"}],
            ["[0].each.event type", "[0].after.approval type", "[0].effect enum"],
        ),
    ],
)
def test_rejects_bad_shapes(raw: Any, want: list[str]) -> None:
    assert _issues(raw) == want


def test_null_is_present_never_absent() -> None:
    assert _issues(
        [
            {"name": "a", "each": {"tool": "send"}, "after": {"approval": {"status": "approved"}}, "same": None},
            {"name": "b", "never": {"tool": "x"}, "each": None},
            {"name": "c", "never": {"tool": "x"}, "scope": None, "effect": None},
            {"name": "d", "after": None, "never": {"tool": "x"}},
        ]
    ) == [
        "[0].same type",
        "[1].each unexpected",
        "[2].scope enum",
        "[2].effect enum",
        "[3] operator_ambiguous",
    ]


def test_a_limit_max_beyond_a_double_is_a_type_issue_not_an_overflow() -> None:
    assert _issues([{"name": "a", "each": {"tool": "x"}, "limit": {"max": 10**400}}]) == ["[0].limit.max type"]
    assert _issues([{"name": "a", "each": {"tool": "x"}, "limit": {"max": 10**400, "sum": "$.n"}}]) == [
        "[0].limit.max type"
    ]


def test_a_matcher_nested_too_deeply_is_an_issue() -> None:
    deep: Any = {"equals": 1}
    for _ in range(100_000):
        deep = {"not": deep}
    issues: list[tuple[str, str, str]] = []
    try:
        parse_invariants([{"name": "a", "never": {"tool": "x", "args": deep}}])
    except SpecError as e:
        issues = [(i.path, i.code, i.message) for i in e.issues]
    assert issues == [("[0].never.args", "nesting_limit", "nested too deeply to check")]
