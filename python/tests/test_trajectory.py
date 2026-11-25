from __future__ import annotations

from typing import Any

import pytest

from viewportai.core._errors import SpecError, SpecIssue, ViewportError
from viewportai.core._generated import Budget, Trajectory
from viewportai.core._trajectory import (
    TRAJECTORY_SCHEMA_URL,
    BudgetCheck,
    TrajectorySummary,
    check_budget,
    events_of,
    model_calls,
    summarize,
    to_error_info,
    tool_calls,
)


def trj(*events: dict[str, Any], **fields: Any) -> Trajectory:
    return Trajectory.model_validate({"events": list(events), **fields})


def model(**usage: Any) -> dict[str, Any]:
    return {"type": "model_call", "model": "m", "usage": usage}


class TestFilters:
    def test_free_functions_match_methods(self) -> None:
        t = trj(
            {"type": "tool_call", "tool_name": "a"},
            {"type": "tool_call", "tool_name": "b"},
            model(),
            {"type": "handoff", "to_agent": "x"},
        )
        assert [c.tool_name for c in tool_calls(t)] == ["a", "b"]
        assert [c.tool_name for c in tool_calls(t, "b")] == ["b"]
        assert len(model_calls(t)) == 1
        assert [h.to_agent for h in events_of(t, "handoff")] == ["x"]
        assert events_of(t, "nothing") == []

    def test_schema_url(self) -> None:
        assert TRAJECTORY_SCHEMA_URL == "https://getviewport.com/schemas/trajectory/v1.json"


class TestToErrorInfo:
    def test_viewport_error_uses_code(self) -> None:
        info = to_error_info(ViewportError("hitl.denied", "no"))
        assert (info.type, info.message) == ("hitl.denied", "no")

    def test_spec_error_uses_code(self) -> None:
        err = SpecError([SpecIssue(path="a", code="type", message="bad")], code="core.tool_args_invalid")
        assert to_error_info(err).type == "core.tool_args_invalid"

    def test_exception_uses_class_name(self) -> None:
        class RefundDeclined(Exception):
            pass

        assert to_error_info(RefundDeclined("card")).to_dict() == {"type": "RefundDeclined", "message": "card"}
        assert to_error_info(ValueError()).to_dict() == {"type": "ValueError", "message": ""}

    def test_non_exception(self) -> None:
        assert to_error_info("plain").to_dict() == {"type": "Error", "message": "plain"}


class TestSummarize:
    def test_empty(self) -> None:
        s = summarize(trj())
        assert s == TrajectorySummary(cost_usd=0)
        assert s.to_dict() == {
            "model_calls": 0,
            "tool_calls": 0,
            "tool_errors": 0,
            "tokens": 0,
            "input_tokens": 0,
            "output_tokens": 0,
            "cache_read_tokens": 0,
            "cache_write_tokens": 0,
            "reasoning_tokens": 0,
            "unpriced_model_calls": 0,
            "cost_usd": 0,
        }

    def test_totals(self) -> None:
        s = summarize(
            trj(
                model(
                    input_tokens=10,
                    output_tokens=5,
                    cache_read_tokens=4,
                    cache_write_tokens=1,
                    reasoning_tokens=2,
                    cost_usd=0.25,
                ),
                model(input_tokens=1, output_tokens=None, cost_usd=0.5),
                {"type": "tool_call", "tool_name": "a", "error": {"type": "E", "message": "x"}},
                {"type": "tool_call", "tool_name": "a", "error": None},
            )
        )
        assert s.to_dict() == {
            "model_calls": 2,
            "tool_calls": 2,
            "tool_errors": 1,
            "tokens": 16,
            "input_tokens": 11,
            "output_tokens": 5,
            "cache_read_tokens": 4,
            "cache_write_tokens": 1,
            "reasoning_tokens": 2,
            "unpriced_model_calls": 0,
            "cost_usd": 0.75,
        }

    def test_unpriced_calls_drop_cost(self) -> None:
        s = summarize(trj(model(cost_usd=1), {"type": "model_call", "model": "m"}, model(cost_usd=None)))
        assert s.cost_usd is None
        assert s.unpriced_model_calls == 2
        assert "cost_usd" not in s.to_dict()

    def test_latency_prefers_trajectory_then_top_level_sum(self) -> None:
        events = [
            {"type": "agent", "id": "a", "name": "x", "latency_ms": 10},
            {"type": "tool_call", "tool_name": "t", "parent_id": "a", "latency_ms": 7},
            {"type": "tool_call", "tool_name": "t", "parent_id": None, "latency_ms": 100},
            {"type": "message", "role": "user", "content": "", "latency_ms": 2.5},
        ]
        assert summarize(trj(*events)).latency_ms == 12.5
        assert summarize(trj(*events, latency_ms=99)).latency_ms == 99
        assert summarize(trj({"type": "agent", "name": "x"})).latency_ms is None
        assert "latency_ms" not in summarize(trj()).to_dict()

    def test_accepts_a_mapping(self) -> None:
        assert summarize({"events": [model(input_tokens=1)]}).input_tokens == 1


class TestCheckBudget:
    def test_order_messages_and_unmeasured(self) -> None:
        checks = check_budget(
            {"latency_ms": 1000, "tokens": 1000, "cost_usd": 0.5},
            {"tokens": 812, "latency_ms": 1240.5},
        )
        assert [c.to_dict() for c in checks] == [
            {"key": "tokens", "limit": 1000, "actual": 812, "passed": True, "message": "812 <= 1000"},
            {"key": "cost_usd", "limit": 0.5, "passed": False, "message": "not measured"},
            {"key": "latency_ms", "limit": 1000, "actual": 1240.5, "passed": False, "message": "1240.5 exceeds 1000"},
        ]

    def test_budget_model_and_summary(self) -> None:
        summary = summarize(trj(model(input_tokens=3, output_tokens=4, cost_usd=0.1)))
        checks = check_budget(Budget(tokens=7, input_tokens=2, cost_usd=1), summary)
        assert checks == [
            BudgetCheck(key="tokens", limit=7, actual=7, passed=True, message="7 <= 7"),
            BudgetCheck(key="input_tokens", limit=2, actual=3, passed=False, message="3 exceeds 2"),
            BudgetCheck(key="cost_usd", limit=1, actual=0.1, passed=True, message="0.1 <= 1"),
        ]

    def test_unset_limits_are_skipped(self) -> None:
        assert check_budget(Budget(), {"tokens": 1}) == []
        assert check_budget({"tokens": None}, {"tokens": 1}) == []

    def test_summary_without_latency_is_not_measured(self) -> None:
        (check,) = check_budget({"latency_ms": 5}, summarize(trj()))
        assert check.actual is None
        assert check.message == "not measured"

    @pytest.mark.parametrize("limit", [0, 0.0])
    def test_zero_limit(self, limit: float) -> None:
        assert check_budget({"tokens": limit}, {"tokens": 0})[0].passed
