from __future__ import annotations

import json
from datetime import UTC, datetime
from typing import Any, cast

import pytest

from viewportai.core._errors import ViewportError
from viewportai.core._generated import ApprovalEvent, ErrorInfo, Trajectory, Usage
from viewportai.core._matcher import match
from viewportai.core._recorder import trace
from viewportai.core._sink import Sink, emit, span, with_sink
from viewportai.core._time import Clock, IdGenerator
from viewportai.core._tool import ToolContext, tool
from viewportai.core.testing import (
    FAKE_EPOCH,
    CollectingSink,
    FakeClock,
    FakeTool,
    SequentialIds,
    collect,
    fake_tool,
    normalize,
    trajectory,
)

# The TypeScript builder's output for the same calls (see test_builder_matches_typescript).
TS_BUILT = json.loads(
    '{"$schema":"https://getviewport.com/schemas/trajectory/v1.json","id":"trj_1","started_at":"2026-01-01T00:00:00.000Z",'
    '"events":[{"type":"agent","name":"support","id":"evt_1"},{"type":"model_call","model":"claude","usage":'
    '{"input_tokens":3},"parent_id":"evt_1","id":"evt_2"},{"type":"tool_call","tool_name":"issue_refund","args":'
    '{"a":1},"error":{"type":"Error","message":"declined"},"parent_id":"evt_1","id":"evt_3"},{"type":"message",'
    '"role":"assistant","content":"done","parent_id":"evt_1","id":"evt_4"},{"type":"approval","decision":"allow",'
    '"tool_call_id":"evt_3","parent_id":"evt_1","id":"evt_5"},{"type":"agent","name":"billing","parent_id":"evt_1",'
    '"id":"evt_6"},{"type":"skill_load","skill":"refunds","parent_id":"evt_6","id":"evt_7"},{"type":"handoff",'
    '"to_agent":"x","from_agent":"y","parent_id":"evt_6","id":"evt_8"},{"type":"custom","id":"own"}],"input":"hi",'
    '"output":{"ok":true},"latency_ms":5,"attributes":{"a.b":1},"error":{"type":"Error","message":"bad"}}'
)


async def test_design_quickstart() -> None:
    """DESIGN.md section 1, Python (imports from the private modules until __init__ exports them)."""

    @tool
    async def issue_refund(order_id: str, amount: float) -> dict[str, str]:
        """Refund an order."""
        return {"refund_id": f"R-{order_id[2:]}"}

    async with trace() as t:
        await issue_refund("A-1001", 42.5)

    assert match({"tool_name": "issue_refund", "args": {"amount": {"lte": 100}}}, t.trajectory.tool_calls()[0])


class TestFakeClock:
    def test_start_forms(self) -> None:
        assert FakeClock().now() == FAKE_EPOCH
        assert FakeClock("2026-01-01T00:00:01.500Z").now() == FAKE_EPOCH + 1500
        assert FakeClock(datetime(2026, 1, 1, tzinfo=UTC)).now() == FAKE_EPOCH
        assert FakeClock(datetime(2026, 1, 1)).now() == FAKE_EPOCH
        assert FakeClock(5).now() == 5

    def test_advance_and_set(self) -> None:
        clock = FakeClock()
        assert isinstance(clock, Clock)
        assert clock.advance(10).advance(0.5).now() == FAKE_EPOCH + 10.5
        assert clock.set("2026-01-02T00:00:00Z").now() == FAKE_EPOCH + 86_400_000
        assert repr(clock) == "FakeClock('2026-01-02T00:00:00.000Z')"
        with pytest.raises(ValueError, match="non-negative"):
            clock.advance(-1)
        with pytest.raises(ValueError, match="non-negative"):
            clock.advance(float("nan"))


def test_sequential_ids() -> None:
    ids = SequentialIds()
    assert isinstance(ids, IdGenerator)
    assert [ids.next("evt"), ids.next("evt"), ids.next("trj")] == ["evt_1", "evt_2", "trj_1"]


def test_collect() -> None:
    sink = collect()
    assert isinstance(sink, CollectingSink)
    assert isinstance(sink, Sink)
    with with_sink(sink), span(ApprovalEvent(decision="ask")):
        emit(ApprovalEvent(decision="allow"))
    sink(ApprovalEvent(decision="deny"))
    assert [e.type for e in sink.started] == ["approval"]
    assert len(sink.events) == 3
    sink.clear()
    assert (sink.events, sink.started) == ([], [])


class TestBuilder:
    def test_builder_matches_typescript(self) -> None:
        built = (
            trajectory()
            .input("hi")
            .agent("support")
            .model("claude", usage=Usage(input_tokens=3))
            .tool("issue_refund", args={"a": 1}, error="declined")
            .message("assistant", "done")
            .approval("allow", tool_call_id="evt_3")
            .agent("billing", parent_id="evt_1")
            .skill_load("refunds")
            .handoff("x", from_agent="y")
            .event({"type": "custom", "id": "own"})
            .output({"ok": True})
            .latency(5)
            .attributes({"a.b": 1})
            .error("bad")
            .build()
        )
        assert isinstance(built, Trajectory)
        assert built.to_dict() == TS_BUILT

    def test_error_forms_and_models(self) -> None:
        t = (
            trajectory()
            .tool("a", error=ErrorInfo(type="E", message="m"))
            .tool("b", error=None)
            .tool("c")
            .error({"type": "X", "message": "y"})
            .event(ApprovalEvent(decision="deny"))
            .build()
        )
        a, b, c = (e.to_dict() for e in t.tool_calls())
        assert a["error"] == {"type": "E", "message": "m"}
        assert b["error"] is None
        assert "error" not in c
        assert t.to_dict()["error"] == {"type": "X", "message": "y"}
        assert t.events[-1].id == "evt_4"

    def test_build_is_a_snapshot(self) -> None:
        b = trajectory().tool("a", args={"x": [1]})
        first = b.build()
        b.tool("b")
        assert len(first.events) == 1
        assert len(b.build().events) == 2


class TestNormalize:
    def test_matches_typescript(self) -> None:
        raw = Trajectory.model_validate(TS_BUILT).to_dict()
        renamed: list[dict[str, Any]] = []
        for i, e in enumerate(raw["events"]):
            c = {**e, "id": f"zz{9 - i}", "started_at": "x", "latency_ms": 1}
            if "parent_id" in e:
                c["parent_id"] = f"zz{9 - int(e['parent_id'][4:]) + 1}"
            renamed.append(c)
        got = normalize(Trajectory.model_validate({**raw, "events": renamed})).to_dict()
        expected = {k: v for k, v in TS_BUILT.items() if k not in ("started_at", "latency_ms")}
        expected["events"] = [{**e, "id": "evt_9"} if e["id"] == "own" else e for e in TS_BUILT["events"]]
        assert got == expected

    def test_keeps_null_and_missing_ids(self) -> None:
        t = Trajectory.model_validate({"events": [{"type": "x", "id": None}, {"type": "y", "parent_id": "nope"}]})
        assert normalize(t).to_dict() == {"events": [{"type": "x", "id": None}, {"type": "y", "parent_id": "nope"}]}


class TestFakeTool:
    async def test_scripted_responses(self) -> None:
        refund = fake_tool("issue_refund", [{"ok": True}, ValueError("declined")], description="Refund.")
        assert isinstance(refund, FakeTool)
        assert refund.descriptor().to_dict() == {
            "name": "issue_refund",
            "description": "Refund.",
            "input_schema": {"type": "object"},
        }
        async with trace() as t:
            first = await refund.execute({"order_id": "A"}, ToolContext(call_id="c"))
            assert first == {"ok": True}
            with pytest.raises(ValueError, match="declined"):
                await refund.execute({"order_id": "B"})
            with pytest.raises(ViewportError) as info:
                await refund.execute({})
        assert info.value.code == "core.fake_exhausted"
        assert info.value.message == 'fake tool "issue_refund" has no response for call 3'
        assert [c.args for c in refund.calls] == [{"order_id": "A"}, {"order_id": "B"}, {}]
        assert refund.calls[0].context.call_id == "c"
        assert [c.to_dict().get("error", {}).get("type") for c in t.trajectory.tool_calls()] == [
            None,
            "ValueError",
            "core.fake_exhausted",
        ]

    async def test_responses_are_copied(self) -> None:
        shared: dict[str, list[int]] = {"items": [1]}
        f: FakeTool[object] = fake_tool("x", [shared, shared, 3])
        got = await f.execute({})
        assert isinstance(got, dict)
        cast("dict[str, list[int]]", got)["items"].append(2)
        assert await f.execute({}) == {"items": [1]}
        assert await f.execute({}) == 3

    async def test_callable_behaviors(self) -> None:
        sync = fake_tool("s", lambda args, ctx: args["n"] * 2, input_schema={"type": "object", "required": ["n"]})

        async def double(args: dict[str, Any], ctx: ToolContext) -> int:
            return args["n"] * 2

        async_tool = fake_tool("a", double)
        assert await sync.execute({"n": 2}) == 4
        assert await async_tool.execute({"n": 3}) == 6
        assert sync.input_schema == {"type": "object", "required": ["n"]}
        assert len(async_tool.calls) == 1
