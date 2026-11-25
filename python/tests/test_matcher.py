"""The Python surface of the matcher. Semantics are pinned by spec/conformance/matcher; these tests cover what is
specific to Python: truthiness, reprs, pydantic inputs, judges, errors and immutability."""

from __future__ import annotations

import asyncio
import dataclasses
from typing import Any

import pytest
from pydantic import BaseModel

from viewportai.core import (
    MATCHER_OPERATORS,
    JudgeRequest,
    JudgeVerdict,
    MatcherOperator,
    MatchFailure,
    MatchResult,
    SpecError,
    ToolCallEvent,
    Trajectory,
    ViewportError,
    amatch,
    compile_matcher,
    match,
)


def test_result_is_truthy_only_when_passed() -> None:
    assert match({"gt": 1}, 2)
    assert not match({"gt": 1}, 0)
    assert not match({"gt": 1}, "x")  # unknown is not a pass


def test_result_repr_and_message_read_well_in_pytest_output() -> None:
    ok = match(1, 1)
    assert repr(ok) == "MatchResult(status='pass')"
    assert ok.message == "matched"
    bad = match({"a": {"gt": 1}, "b": 1}, {"a": "x", "b": 2})
    assert bad.status == "fail"
    assert bad.message == 'a: expected a number, got "x" (undecidable)\nb: expected 1, got 2'
    assert repr(bad) == f"MatchResult(status='fail', message={bad.message!r})"
    assert bad.failures == (
        MatchFailure("a", "unknown", "gt", 'expected a number, got "x"'),
        MatchFailure("b", "fail", "equals", "expected 1, got 2"),
    )


def test_results_are_immutable() -> None:
    r = match(1, 2)
    with pytest.raises(dataclasses.FrozenInstanceError):
        r.status = "pass"  # type: ignore[misc]


def test_matches_pydantic_models_without_confusing_null_and_missing() -> None:
    event = ToolCallEvent(tool_name="issue_refund", args={"amount": 42.5})
    assert match({"type": "tool_call", "tool_name": "issue_refund", "args": {"amount": {"lte": 100}}}, event)
    assert not match({"result": {"exists": True}}, event)  # never set
    assert match({"error": None}, ToolCallEvent(tool_name="x", error=None))  # explicitly null


def test_matches_models_nested_in_plain_data() -> None:
    class Order(BaseModel):
        id: str
        lines: tuple[int, ...]

    assert match({"order": {"id": "A-1", "lines": [1, 2]}}, {"order": Order(id="A-1", lines=(1, 2))})


def test_quickstart_shape() -> None:
    t = Trajectory.model_validate(
        {"events": [{"type": "tool_call", "tool_name": "issue_refund", "args": {"amount": 42.5}}]}
    )
    assert match({"tool_name": "issue_refund", "args": {"amount": {"lte": 100}}}, t.tool_calls()[0])


def test_compiled_matchers_are_reusable_and_report_the_spec() -> None:
    spec = {"tool_name": {"glob": "issue_*"}}
    m = compile_matcher(spec)
    assert m.spec is spec
    assert not m.uses_judge
    assert m.match({"tool_name": "issue_refund"})
    assert not m.match({"tool_name": "lookup"})
    assert match(m, {"tool_name": "issue_x"})


def test_compile_errors_carry_at_and_file() -> None:
    with pytest.raises(SpecError) as info:
        compile_matcher({"gt": "1"}, at="expect.output", file="evals/refund.yaml")
    err = info.value
    assert err.code == "core.matcher_invalid"
    assert err.docs_url == "https://docs.getviewport.com/errors/core.matcher_invalid"
    assert [(i.path, i.code, i.file) for i in err.issues] == [("expect.output.gt", "type", "evals/refund.yaml")]
    assert (
        str(err)
        == "evals/refund.yaml is invalid (1 issue)\n  evals/refund.yaml expect.output.gt: expected number, got string"
    )


def test_allowlist_takes_any_iterable() -> None:
    allowed: list[MatcherOperator] = ["equals"]
    assert compile_matcher({"a": {"equals": 1}}, operators=iter(allowed)).match({"a": 1})
    with pytest.raises(SpecError):
        compile_matcher({"judge": {"rubric": "r"}}, operators=frozenset({"equals"}))


def test_non_json_spec_values_are_load_errors() -> None:
    with pytest.raises(SpecError) as info:
        compile_matcher({"a": object()})
    assert info.value.issues[0].code == "type"
    with pytest.raises(SpecError) as info:
        compile_matcher({"equals": float("nan")})
    assert info.value.issues[0].message == "expected a finite number"


def test_operator_list_is_complete_and_ordered() -> None:
    assert MATCHER_OPERATORS[:3] == ("equals", "fields", "is")
    assert len(MATCHER_OPERATORS) == 22
    assert MATCHER_OPERATORS[-1] == "judge"


def test_sync_match_refuses_judges() -> None:
    m = compile_matcher({"judge": {"rubric": "polite"}})
    assert m.uses_judge
    with pytest.raises(ViewportError) as info:
        m.match("hi")
    assert info.value.code == "core.matcher_async"


async def test_amatch_with_named_judges_and_missing_judge() -> None:
    seen: list[JudgeRequest] = []

    async def strict(r: JudgeRequest) -> JudgeVerdict:
        seen.append(r)
        return JudgeVerdict(passed=False, score=0.2, reason="rude")

    spec = {"judge": {"rubric": "polite", "judge": "strict", "threshold": 0.5}}
    r = await amatch(spec, "go away", judge={"strict": strict})
    assert r.status == "fail"
    assert r.message == 'judge "strict" failed (score 0.2 < 0.5): rude'
    assert seen == [JudgeRequest(rubric="polite", judge="strict", value="go away", path="", threshold=0.5)]
    with pytest.raises(ViewportError) as info:
        await amatch(spec, "x", judge={"default": strict})
    assert info.value.code == "core.judge_unavailable"
    assert info.value.details == {"judge": "strict"}
    with pytest.raises(ViewportError):
        await amatch(spec, "x")


async def test_amatch_without_judges_is_plain_matching() -> None:
    assert await amatch({"gt": 1}, 2)


async def test_compiled_matcher_is_safe_across_concurrent_tasks() -> None:
    async def judge(r: JudgeRequest) -> JudgeVerdict:
        await asyncio.sleep(0)
        return JudgeVerdict(passed=r.value == "good")

    m = compile_matcher({"all_of": [{"is": "string"}, {"judge": {"rubric": "r"}}]})
    values: list[Any] = ["good", "bad", 1, "good"]
    results = await asyncio.gather(*(m.amatch(v, judge=judge) for v in values))
    assert [r.status for r in results] == ["pass", "fail", "fail", "pass"]


def test_match_result_can_be_built_directly() -> None:
    r = MatchResult("unknown", (MatchFailure("", "unknown", "gt", "x"),))
    assert not r.passed
    assert r.message == "x (undecidable)"
