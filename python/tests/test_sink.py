from __future__ import annotations

import asyncio
import threading
from collections.abc import Callable
from concurrent.futures import ThreadPoolExecutor
from typing import Any

import pydantic
import pytest

from viewportai.core._generated import AgentEvent, ApprovalEvent, ErrorInfo, Event, MessageEvent, ToolCallEvent
from viewportai.core._sink import (
    InScope,
    Scope,
    Sink,
    SpanHandle,
    current_clock,
    current_ids,
    emit,
    has_sink,
    resolve_sink,
    span,
    with_sink,
)
from viewportai.core._time import SYSTEM_CLOCK, UlidIds


class Clock:
    def __init__(self, ms: float = 1767225600000) -> None:
        self.ms = ms

    def now(self) -> float:
        return self.ms

    async def sleep(self, ms: float) -> None:
        raise NotImplementedError


class Ids:
    def __init__(self) -> None:
        self.n = 0

    def next(self, prefix: str) -> str:
        self.n += 1
        return f"{prefix}_{self.n}"


class Collect:
    def __init__(self, name: str = "", log: list[str] | None = None) -> None:
        self.name = name
        self.log = log
        self.events: list[Event] = []
        self.started: list[Event] = []

    def emit(self, event: Event) -> None:
        self.events.append(event)
        if self.log is not None:
            self.log.append(self.name)

    def start(self, event: Event) -> None:
        self.started.append(event)


def approval() -> ApprovalEvent:
    return ApprovalEvent(decision="allow")


class TestEmit:
    def test_no_sink_is_a_no_op(self) -> None:
        assert not has_sink()
        emit(approval())

    def test_reaches_every_sink_innermost_first(self) -> None:
        log: list[str] = []
        outer, inner = Collect("outer", log), Collect("inner", log)
        with with_sink(outer):
            assert has_sink()
            with with_sink(inner):
                emit(approval())
            emit(approval())
        assert log == ["inner", "outer", "outer"]
        assert not has_sink()

    def test_explicit_sink_replaces_the_chain(self) -> None:
        ambient, explicit = Collect(), Collect()
        with with_sink(ambient):
            emit(approval(), sink=explicit)
        assert (len(ambient.events), len(explicit.events)) == (0, 1)

    def test_function_sinks_and_mappings(self) -> None:
        got: list[Event] = []
        with with_sink(got.append):
            emit({"type": "tool_call", "tool_name": "x", "zz": 1})
            emit({"type": "brand_new", "a": 1})
        assert isinstance(got[0], ToolCallEvent)
        # emit gives each event one id (as TypeScript does), so nested traces and every sink agree on it.
        assert [e.id is not None and e.id.startswith("evt_") for e in got] == [True, True]
        assert got[0].to_dict() == {"type": "tool_call", "tool_name": "x", "zz": 1, "id": got[0].id}
        assert got[1].to_dict() == {"type": "brand_new", "a": 1, "id": got[1].id}

    def test_invalid_mapping_raises_validation_error(self) -> None:
        with with_sink(lambda e: None), pytest.raises(pydantic.ValidationError):
            emit({"type": "tool_call"})

    def test_not_a_sink(self) -> None:
        with pytest.raises(TypeError, match="emit"):
            with_sink(42)  # type: ignore[arg-type]  # pyright: ignore[reportArgumentType]

    def test_sink_protocol(self) -> None:
        assert isinstance(Collect(), Sink)
        assert not isinstance(object(), Sink)

    def test_every_sink_sees_the_event_then_the_first_error_raises(self) -> None:
        seen: list[str] = []

        def bad(name: str) -> Callable[[Event], None]:
            def sink(_: Event) -> None:
                seen.append(name)
                raise RuntimeError(name)

            return sink

        def middle(_: Event) -> None:
            seen.append("middle")

        with (
            with_sink(bad("outer")),
            with_sink(middle),
            with_sink(bad("inner")),
            pytest.raises(RuntimeError, match="inner"),
        ):
            emit(approval())
        assert seen == ["inner", "middle", "outer"]


class TestSpan:
    def test_records_id_started_at_latency_and_parents(self) -> None:
        clock, ids, sink = Clock(), Ids(), Collect()
        with InScope(Scope(sinks=(resolve_sink(sink),), clock=clock, ids=ids)):
            assert current_clock() is clock
            assert current_ids() is ids
            with span(AgentEvent(name="a")) as s:
                assert isinstance(s, SpanHandle)
                assert s.id == "evt_1"
                clock.ms += 2.5
                emit(approval())
                emit(ApprovalEvent(decision="deny", parent_id=None))
                with span(ToolCallEvent(tool_name="t")) as inner:
                    clock.ms += 1
                    inner.set(result={"ok": True})
                s.set(output="done")
                assert s.fields == {"output": "done"}
        assert [e.to_dict() for e in sink.started] == [
            {"type": "agent", "name": "a", "id": "evt_1", "started_at": "2026-01-01T00:00:00.000Z"},
            {
                "type": "tool_call",
                "tool_name": "t",
                "id": "evt_4",
                "started_at": "2026-01-01T00:00:00.002Z",
                "parent_id": "evt_1",
            },
        ]
        assert [e.to_dict() for e in sink.events] == [
            {"type": "approval", "decision": "allow", "parent_id": "evt_1", "id": "evt_2"},
            {"type": "approval", "decision": "deny", "parent_id": None, "id": "evt_3"},
            {
                "type": "tool_call",
                "tool_name": "t",
                "id": "evt_4",
                "started_at": "2026-01-01T00:00:00.002Z",
                "parent_id": "evt_1",
                "result": {"ok": True},
                "latency_ms": 1,
            },
            {
                "type": "agent",
                "name": "a",
                "id": "evt_1",
                "started_at": "2026-01-01T00:00:00.000Z",
                "output": "done",
                "latency_ms": 3.5,
            },
        ]
        assert current_clock() is SYSTEM_CLOCK
        assert isinstance(current_ids(), UlidIds)

    def test_no_sink_just_runs(self) -> None:
        with span(AgentEvent(name="a")) as s:
            s.set(output=1)
            assert s.fields == {}
            assert s.id == ""
            assert not has_sink()
        with span(AgentEvent(name="a", id="given")) as s:
            assert s.id == "given"
        assert repr(s) == "SpanHandle(id='given')"

    def test_error_is_recorded_and_reraised(self) -> None:
        sink = Collect()
        with pytest.raises(KeyError), span({"type": "agent", "name": "a", "id": "x"}, sink=sink):
            raise KeyError("k")
        (done,) = sink.events
        assert done.to_dict()["error"] == {"type": "KeyError", "message": "'k'"}
        assert done.id == "x"

    def test_error_set_by_the_body_wins(self) -> None:
        sink = Collect()

        def body() -> None:
            with span(AgentEvent(name="a"), sink=sink) as s:
                s.set(error={"type": "Custom", "message": "set"})
                raise ValueError("v")

        with pytest.raises(ValueError, match="v"):
            body()
        assert sink.events[0].to_dict()["error"] == {"type": "Custom", "message": "set"}
        assert isinstance(getattr(sink.events[0], "error", None), ErrorInfo)

    def test_error_on_event_without_error_field(self) -> None:
        sink = Collect()
        with pytest.raises(ValueError, match="v"), span(MessageEvent(role="user", content="x"), sink=sink):
            raise ValueError("v")
        assert sink.events[0].to_dict()["error"] == {"type": "ValueError", "message": "v"}

    def test_span_parent_given_is_kept(self) -> None:
        sink = Collect()
        with with_sink(sink), span(AgentEvent(name="a")), span(AgentEvent(name="b", parent_id="custom")):
            pass
        assert sink.events[-2].parent_id == "custom"

    def test_entered_once(self) -> None:
        s = span(AgentEvent(name="a"))
        with s, pytest.raises(RuntimeError, match="once"), s:
            pass

    def test_with_sink_entered_once(self) -> None:
        w = with_sink(lambda e: None)
        with w, pytest.raises(RuntimeError, match="already entered"), w:
            pass

    async def test_async_with(self) -> None:
        sink = Collect()
        async with with_sink(sink), span(AgentEvent(name="a")) as s:
            await asyncio.sleep(0)
            emit(approval())
        assert sink.events[0].parent_id == s.id
        assert not has_sink()


class TestConcurrency:
    async def test_interleaved_tasks_do_not_cross_talk(self) -> None:
        async def run(name: str) -> list[Event]:
            got: list[Event] = []
            async with with_sink(got.append):
                for i in range(3):
                    async with span(AgentEvent(name=name)) as s:
                        await asyncio.sleep(0)
                        emit(ApprovalEvent(decision="allow", reason=f"{name}{i}"))
                        await asyncio.sleep(0)
                        assert s.id
            return got

        results = await asyncio.gather(*(run(n) for n in "abcd"))
        for name, got in zip("abcd", results, strict=True):
            approvals = [e for e in got if isinstance(e, ApprovalEvent)]
            agents = [e for e in got if isinstance(e, AgentEvent)]
            assert [a.reason for a in approvals] == [f"{name}{i}" for i in range(3)]
            assert {a.name for a in agents} == {name}
            assert [a.parent_id for a in approvals] == [a.id for a in agents]

    def test_threads_get_their_own_scope(self) -> None:
        barrier = threading.Barrier(4)

        def run(name: str) -> list[Any]:
            got: list[Any] = []
            assert not has_sink()
            with with_sink(got.append):
                barrier.wait()
                with span(AgentEvent(name=name)):
                    barrier.wait()
                    emit(ApprovalEvent(decision="allow", reason=name))
            return got

        outer: list[Event] = []
        with with_sink(outer.append), ThreadPoolExecutor(4) as pool:
            results = list(pool.map(run, "wxyz"))
        assert outer == []
        for name, got in zip("wxyz", results, strict=True):
            assert [e.reason for e in got if isinstance(e, ApprovalEvent)] == [name]

    async def test_to_thread_carries_the_scope(self) -> None:
        got: list[Event] = []
        async with with_sink(got.append):
            await asyncio.to_thread(emit, approval())
        assert len(got) == 1


async def test_trace_tenant_marks_the_trajectory_and_fills_events() -> None:
    from viewportai.core import MessageEvent, tool, trace, with_ids
    from viewportai.core.store import SeededIds
    from viewportai.core.testing import SequentialIds

    @tool
    async def probe() -> str:
        """Probe."""
        return "ok"

    async with trace(tenant="acme", ids=SequentialIds()) as t:
        emit(MessageEvent(role="user", content="hi"))
        emit(MessageEvent(role="user", content="other", tenant="globex"))
        async with span(AgentEvent(name="a")):
            await probe()
        async with trace():
            emit(MessageEvent(role="assistant", content="nested"))
        with with_ids(SeededIds("step")):
            emit(MessageEvent(role="assistant", content="seeded"))
    assert t.trajectory.tenant == "acme"
    assert [e.tenant for e in t.trajectory.events] == ["acme", "globex", "acme", "acme", "acme", "acme"]
    assert t.trajectory.events[-1].id == SeededIds("step").next("evt")


def test_a_trace_for_another_tenant_inside_a_tenant_is_refused() -> None:
    from viewportai.core import ViewportError, trace

    with trace(tenant="acme"), pytest.raises(ViewportError, match="tenant"), trace(tenant="globex"):
        pass
    with trace(tenant="acme"), trace(tenant="acme"):
        pass
