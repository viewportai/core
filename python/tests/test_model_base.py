from __future__ import annotations

import pydantic
import pytest

from viewportai.core._generated import (
    AgentEvent,
    ErrorInfo,
    MessageEvent,
    ModelCallEvent,
    ToolCallEvent,
    Trajectory,
    UnknownEvent,
    Usage,
)
from viewportai.core._model_base import EventMethods, TrajectoryMethods, WireModel

DOC: dict[str, object] = {
    "$schema": "https://getviewport.com/schemas/trajectory/v1.json",
    "id": "trj_1",
    "output": None,
    "x_vendor": {"nested": [1, 2.5, None]},
    "events": [
        {"type": "agent", "id": "evt_1", "name": "support", "input": None},
        {"type": "future_thing", "id": "evt_2", "parent_id": None, "payload": {"a": [True]}},
        {
            "type": "tool_call",
            "id": "evt_3",
            "parent_id": "evt_1",
            "tool_name": "issue_refund",
            "args": {"amount": 42.5},
            "result": None,
            "error": {"type": "E", "message": "m", "retryable": False},
            "extra": "kept",
        },
        {"type": "model_call", "model": "m", "usage": {"input_tokens": 3, "vendor_tokens": 9}},
    ],
}


class TestWireModel:
    def test_round_trip_keeps_unknown_events_extras_and_nulls(self) -> None:
        trj = Trajectory.from_dict(DOC)
        assert trj.to_dict() == DOC
        assert isinstance(trj.events[1], UnknownEvent)
        assert trj.schema_uri == DOC["$schema"]

    def test_model_validate_accepts_schema_alias_and_name(self) -> None:
        assert Trajectory.model_validate({"$schema": "x", "events": []}).schema_uri == "x"
        assert Trajectory.model_validate({"schema_uri": "y", "events": []}).to_dict() == {"$schema": "y", "events": []}

    def test_json_round_trip_is_stable(self) -> None:
        trj = Trajectory.from_dict(DOC)
        text = trj.to_json()
        assert Trajectory.from_json(text).to_dict() == DOC
        assert text.startswith('{"$schema":')
        assert trj.to_json(indent=2).startswith('{\n  "$schema": ')

    def test_from_json_rejects_nan_like_javascript(self) -> None:
        with pytest.raises(pydantic.ValidationError):
            Trajectory.from_json('{"events": [], "latency_ms": NaN}')

    def test_code_built_events_dump_their_discriminator(self) -> None:
        assert ToolCallEvent(tool_name="x").to_dict() == {"type": "tool_call", "tool_name": "x"}
        assert ToolCallEvent.model_construct(tool_name="x").to_dict() == {"type": "tool_call", "tool_name": "x"}
        assert MessageEvent(role="user", content="hi").to_dict() == {"type": "message", "role": "user", "content": "hi"}

    def test_explicit_none_survives_defaults_do_not(self) -> None:
        assert ToolCallEvent(tool_name="x", result=None).to_dict() == {
            "type": "tool_call",
            "tool_name": "x",
            "result": None,
        }

    def test_nested_models_in_code(self) -> None:
        e = ToolCallEvent(tool_name="x", error=ErrorInfo(type="E", message="boom"))
        trj = Trajectory(events=[e, AgentEvent(name="a")])
        assert trj.to_dict() == {
            "events": [
                {"type": "tool_call", "tool_name": "x", "error": {"type": "E", "message": "boom"}},
                {"type": "agent", "name": "a"},
            ]
        }

    def test_mixins_are_wire_models(self) -> None:
        assert issubclass(EventMethods, WireModel)
        assert issubclass(Trajectory, TrajectoryMethods)


class TestTrajectoryMethods:
    def test_filters(self) -> None:
        trj = Trajectory.from_dict(DOC)
        calls = trj.tool_calls()
        assert [c.tool_name for c in calls] == ["issue_refund"]
        assert trj.tool_calls("issue_refund") == calls
        assert trj.tool_calls("other") == []
        assert [m.model for m in trj.model_calls()] == ["m"]
        assert [a.name for a in trj.events_of("agent")] == ["support"]
        unknown = trj.events_of("future_thing")
        assert len(unknown) == 1
        assert unknown[0].type == "future_thing"

    def test_summarize(self) -> None:
        trj = Trajectory(events=[ModelCallEvent(model="m", usage=Usage(input_tokens=2, output_tokens=3, cost_usd=0.5))])
        s = trj.summarize()
        assert (s.model_calls, s.tokens, s.cost_usd) == (1, 5, 0.5)
