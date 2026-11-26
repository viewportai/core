from __future__ import annotations

import asyncio

import pytest

from viewportai.core._errors import ViewportError
from viewportai.core._generated import AgentEvent, ApprovalEvent, ErrorInfo, Event
from viewportai.core._recorder import MISSING, Trace, TrajectoryRecorder, trace
from viewportai.core._sink import current_clock, current_ids, emit, has_sink, span, with_sink
from viewportai.core._trajectory import TRAJECTORY_SCHEMA_URL


class Clock:
    def __init__(self, ms: float = 1767225600000) -> None:
        self.ms = ms

    def now(self) -> float:
        return self.ms

    async def sleep(self, ms: float) -> None:
        raise NotImplementedError


class Ids:
    def __init__(self) -> None:
        self.n: dict[str, int] = {}

    def next(self, prefix: str) -> str:
        self.n[prefix] = self.n.get(prefix, 0) + 1
        return f"{prefix}_{self.n[prefix]}"


class TestTrajectoryRecorder:
    def test_assigns_ids_and_builds_the_trajectory(self) -> None:
        clock = Clock()
        rec = TrajectoryRecorder(input={"q": 1}, attributes={"app.x": 1}, clock=clock, ids=Ids())
        rec.emit(ApprovalEvent(decision="allow"))
        rec.emit({"type": "agent", "name": "a", "id": "keep"})
        clock.ms += 12.3456
        trj = rec.finish(output=None, error=ErrorInfo(type="T", message="m"))
        assert trj.to_dict() == {
            "$schema": TRAJECTORY_SCHEMA_URL,
            "id": "trj_1",
            "started_at": "2026-01-01T00:00:00.000Z",
            "latency_ms": 12.346,
            "input": {"q": 1},
            "output": None,
            "error": {"type": "T", "message": "m"},
            "attributes": {"app.x": 1},
            "events": [
                {"type": "approval", "decision": "allow", "id": "evt_1"},
                {"type": "agent", "name": "a", "id": "keep"},
            ],
        }
        assert rec.id == "trj_1"
        assert rec.started_at == 1767225600000
        assert len(rec.events) == 2

    def test_minimal_finish_omits_input_output_error(self) -> None:
        trj = TrajectoryRecorder(clock=Clock()).finish()
        assert set(trj.to_dict()) == {"$schema", "id", "started_at", "latency_ms", "events"}
        assert trj.id is not None
        assert trj.id.startswith("trj_")

    @pytest.mark.parametrize(
        ("error", "expected"),
        [
            (ValueError("bad"), {"type": "ValueError", "message": "bad"}),
            (ViewportError("core.x", "nope"), {"type": "core.x", "message": "nope"}),
            ({"type": "Custom", "message": "dict", "extra": 1}, {"type": "Custom", "message": "dict", "extra": 1}),
            ({"type": 1}, {"type": "Error", "message": "{'type': 1}"}),
            ("text", {"type": "Error", "message": "text"}),
        ],
    )
    def test_error_shapes(self, error: object, expected: dict[str, object]) -> None:
        assert TrajectoryRecorder().finish(error=error).to_dict()["error"] == expected

    def test_is_a_sink_for_with_sink(self) -> None:
        rec = TrajectoryRecorder(ids=Ids())
        with with_sink(rec), span(AgentEvent(name="a")):
            emit(ApprovalEvent(decision="deny"))
        assert [e.type for e in rec.finish().events] == ["approval", "agent"]


class TestTrace:
    def test_sync_with(self) -> None:
        clock, ids = Clock(), Ids()
        with trace(input="hi", clock=clock, ids=ids) as t:
            assert isinstance(t, Trace)
            assert current_clock() is clock
            assert current_ids() is ids
            emit(ApprovalEvent(decision="allow"))
            assert len(t.events) == 1
            assert t.trajectory.events[0].id == "evt_1"
            clock.ms += 5
            t.output = {"answer": 42}
        assert t.trajectory.to_dict() == {
            "$schema": TRAJECTORY_SCHEMA_URL,
            "id": "trj_1",
            "started_at": "2026-01-01T00:00:00.000Z",
            "latency_ms": 5,
            "input": "hi",
            "output": {"answer": 42},
            "events": [{"type": "approval", "decision": "allow", "id": "evt_1"}],
        }
        assert not has_sink()

    async def test_async_with_and_error_is_recorded_and_reraised(self) -> None:
        err = RuntimeError("boom")
        t = trace(ids=Ids(), clock=Clock())

        async def body() -> None:
            async with t, span(AgentEvent(name="a")):
                await asyncio.sleep(0)
                raise err

        with pytest.raises(RuntimeError) as info:
            await body()
        assert info.value is err
        trj = t.trajectory
        assert trj.error == ErrorInfo(type="RuntimeError", message="boom")
        assert "output" not in trj.to_dict()
        assert trj.events[0].to_dict()["error"] == {"type": "RuntimeError", "message": "boom"}

    def test_output_none_is_recorded(self) -> None:
        with trace() as t:
            t.output = None
        assert t.trajectory.to_dict()["output"] is None
        assert t.output is None
        assert MISSING is not None
        assert repr(MISSING) == "MISSING"

    def test_events_reach_enclosing_sinks_and_nested_traces(self) -> None:
        outer_events: list[Event] = []
        with with_sink(outer_events.append), trace() as outer, trace() as inner:
            emit(ApprovalEvent(decision="allow"))
        assert len(inner.trajectory.events) == 1
        assert len(outer.trajectory.events) == 1
        assert len(outer_events) == 1

    def test_nested_trace_inherits_clock_and_ids(self) -> None:
        clock, ids = Clock(), Ids()
        with trace(clock=clock, ids=ids), trace() as inner:
            assert current_clock() is clock
            with span(AgentEvent(name="a")):
                pass
        assert inner.trajectory.id == "trj_2"
        assert inner.trajectory.started_at == "2026-01-01T00:00:00.000Z"
        assert inner.trajectory.events[0].id == "evt_1"

    def test_nested_trace_is_not_parented_by_the_enclosing_span(self) -> None:
        with trace(ids=Ids()), span(AgentEvent(name="a")), trace() as inner:
            emit(ApprovalEvent(decision="allow"))
        assert inner.trajectory.events[0].parent_id is None

    def test_misuse(self) -> None:
        t = trace()
        with pytest.raises(RuntimeError, match="has not started"):
            _ = t.events
        with t, pytest.raises(RuntimeError, match="entered once"), t:
            pass

    async def test_concurrent_traces_are_isolated(self) -> None:
        async def run(name: str) -> Trace:
            async with trace(input=name) as t:
                for _ in range(3):
                    await asyncio.sleep(0)
                    emit(ApprovalEvent(decision="allow", reason=name))
            return t

        traces = await asyncio.gather(*(run(n) for n in "abc"))
        for name, t in zip("abc", traces, strict=True):
            assert [e.to_dict()["reason"] for e in t.trajectory.events] == [name] * 3


async def test_reexecuted_step_with_seeded_ids_records_each_event_once() -> None:
    from viewportai.core import MessageEvent, emit, with_ids
    from viewportai.core.store import SeededIds

    def step(content: str) -> None:
        with with_ids(SeededIds("wf_1:step_2")):
            emit(MessageEvent(role="assistant", content=content))

    with trace() as t:
        step("first try")
        emit(MessageEvent(role="user", content="between"))
        step("retried")
    assert [getattr(e, "content", None) for e in t.trajectory.events] == ["between", "retried"]


async def test_identical_reemission_keeps_its_place_a_retry_replaces_and_a_different_event_is_kept() -> None:
    from viewportai.core import MessageEvent, emit, with_ids
    from viewportai.core.store import SeededIds

    def send(event: Event) -> None:
        with with_ids(SeededIds("wf_1:step_2")):
            emit(event)

    def contents(t: Trace) -> list[object]:
        return [getattr(e, "content", None) or getattr(e, "tool_name", None) for e in t.trajectory.events]

    with trace() as t:
        send(MessageEvent(role="assistant", content="same"))
        emit(MessageEvent(role="user", content="between"))
        send(MessageEvent(role="assistant", content="same"))  # identical: keeps its first place
    assert contents(t) == ["same", "between"]
    with trace() as t:
        send(MessageEvent(role="assistant", content="first"))
        emit(MessageEvent(role="user", content="between"))
        send(MessageEvent(role="assistant", content="second"))  # a retry: replaces, at the new place
    assert contents(t) == ["between", "second"]
    with trace() as t:
        send(MessageEvent(role="assistant", content="msg"))
        send(AgentEvent(name="other"))  # a different event reusing the id: kept alongside
    assert [e.type for e in t.trajectory.events] == ["message", "agent"]
