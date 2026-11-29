from __future__ import annotations

import asyncio
import json
from collections.abc import Callable
from typing import Annotated, Any, ClassVar, assert_type, cast

import pytest
from pydantic import BaseModel, Field, SecretStr, field_validator

from viewportai.core._errors import SpecError, ViewportError
from viewportai.core._generated import ApprovalEvent, Event, ToolCallEvent
from viewportai.core._recorder import trace
from viewportai.core._sink import emit, with_sink
from viewportai.core._tool import (
    FunctionTool,
    Tool,
    ToolCall,
    ToolContext,
    ToolMiddleware,
    ToolNext,
    compose,
    tool,
    tool_middleware,
    wrap_tool,
)


class Ids:
    def __init__(self) -> None:
        self.n: dict[str, int] = {}

    def next(self, prefix: str) -> str:
        self.n[prefix] = self.n.get(prefix, 0) + 1
        return f"{prefix}_{self.n[prefix]}"


class Clock:
    ms = 1767225600000.0

    def now(self) -> float:
        return self.ms

    async def sleep(self, ms: float) -> None:
        raise NotImplementedError


@tool
async def issue_refund(order_id: str, amount: float) -> dict[str, str]:
    """Refund an order."""
    return {"refund_id": f"R-{order_id[2:]}"}


class RefundArgs(BaseModel):
    order_id: str
    amount: float = Field(gt=0, description="US dollars")


def tool_calls(events: list[Event]) -> list[ToolCallEvent]:
    return [e for e in events if isinstance(e, ToolCallEvent)]


class TestDecorator:
    def test_descriptor_from_signature_and_docstring(self) -> None:
        assert isinstance(issue_refund, FunctionTool)
        assert issue_refund.name == "issue_refund"
        assert issue_refund.descriptor().to_dict() == {
            "name": "issue_refund",
            "description": "Refund an order.",
            "input_schema": {
                "type": "object",
                "properties": {"order_id": {"type": "string"}, "amount": {"type": "number"}},
                "required": ["order_id", "amount"],
                "additionalProperties": False,
            },
        }
        assert issue_refund.__name__ == "issue_refund"
        assert issue_refund.__doc__ == "Refund an order."
        assert repr(issue_refund) == "FunctionTool(name='issue_refund')"

    async def test_callable_with_its_own_signature_and_typed(self) -> None:
        result = await issue_refund("A-1001", amount=42.5)
        assert_type(result, dict[str, str])
        assert result == {"refund_id": "R-1001"}

    async def test_execute_validates_strictly_as_json(self) -> None:
        assert await issue_refund.execute({"order_id": "A-9", "amount": 1}) == {"refund_id": "R-9"}  # int is a number
        with pytest.raises(SpecError):
            await issue_refund.execute({"order_id": "A-9", "amount": "1.5"})  # a string is not
        with pytest.raises(SpecError) as info:
            await issue_refund.execute({"order_id": 1, "extra": True})
        err = info.value
        assert err.code == "core.tool_args_invalid"
        assert [(i.path, i.code) for i in err.issues] == [
            ("order_id", "tool_args_invalid"),
            ("amount", "tool_args_invalid"),
            ("extra", "tool_args_invalid"),
        ]
        assert err.message.startswith("issue_refund arguments is invalid (3 issues)")

    async def test_options_sync_function_defaults_and_context(self) -> None:
        @tool(name="lookup", description="Find an order.", attributes={"app.risk": "low"})
        def find(order_id: Annotated[str, Field(description="The order")], ctx: ToolContext, limit: int = 3) -> str:
            return f"{order_id}:{limit}:{ctx.call_id}"

        d = find.descriptor().to_dict()
        assert d["name"] == "lookup"
        assert d["description"] == "Find an order."
        assert d["attributes"] == {"app.risk": "low"}
        assert d["input_schema"]["properties"] == {
            "order_id": {"type": "string", "description": "The order"},
            "limit": {"type": "integer", "default": 3},
        }
        assert await find.execute({"order_id": "A"}, ToolContext(call_id="c1")) == "A:3:c1"
        # Inside a running loop a plain def tool refuses a direct call: its middleware belongs to this loop.
        with pytest.raises(ViewportError) as err:
            find("B", ToolContext(), limit=1)
        assert err.value.code == "core.tool_sync_in_loop"
        assert "await lookup.execute(" in err.value.message

    async def test_positional_only_and_optional_context(self) -> None:
        @tool
        async def echo(x: int, /, ctx: ToolContext | None = None) -> int:
            assert ctx is not None
            return x

        assert await echo(3) == 3
        assert echo.input_schema["required"] == ["x"]
        assert echo.description is None

    def test_varargs_rejected(self) -> None:
        with pytest.raises(TypeError, match=r"\*args"):

            @tool
            def bad(*xs: int) -> None: ...

    async def test_a_missing_or_unknown_argument_is_recorded_as_invalid(self) -> None:
        async with trace() as t:
            with pytest.raises(SpecError):
                await issue_refund("A-1")  # type: ignore[call-arg]  # pyright: ignore[reportCallIssue]
            with pytest.raises(SpecError):
                await issue_refund("A-1", 1.0, note="x")  # type: ignore[call-arg]  # pyright: ignore[reportCallIssue]
        assert [c.error.type for c in t.trajectory.tool_calls() if c.error] == ["core.tool_args_invalid"] * 2

    async def test_arguments_that_cannot_be_lined_up_are_a_type_error(self) -> None:
        with pytest.raises(TypeError):
            await issue_refund("A-1", 1.0, 2, 3)  # type: ignore[call-arg]  # pyright: ignore[reportCallIssue]


class TestToolClass:
    async def test_json_schema_passes_args_through(self) -> None:
        seen: list[object] = []

        def run(args: dict[str, Any], ctx: ToolContext) -> int:
            seen.append((args, ctx.attributes))
            return 7

        t = Tool(
            name="count",
            description="Count.",
            input_schema={"type": "object"},
            execute=run,
            output_schema={"type": "integer"},
            provider_options={"anthropic": {"defer_loading": True}},
        )
        assert_type(t, Tool[int])
        assert await t.execute({"anything": [1]}) == 7
        assert seen == [({"anything": [1]}, {})]
        assert t.descriptor().to_dict() == {
            "name": "count",
            "description": "Count.",
            "input_schema": {"type": "object"},
            "output_schema": {"type": "integer"},
            "provider_options": {"anthropic": {"defer_loading": True}},
        }
        assert t.is_recorded

    async def test_pydantic_model_schema_validates(self) -> None:
        async def run(args: RefundArgs) -> float:
            return args.amount * 2

        t = Tool(name="refund", input_schema=RefundArgs, execute=run)
        assert_type(t, Tool[float])
        assert t.input_schema["properties"]["amount"] == {
            "type": "number",
            "exclusiveMinimum": 0,
            "description": "US dollars",
        }
        assert t.input_schema["title"] == "RefundArgs"
        assert await t.execute({"order_id": "A", "amount": 2}) == 4
        assert await t.execute(RefundArgs(order_id="A", amount=1)) == 2
        with pytest.raises(SpecError) as info:
            await t.execute({"order_id": "A", "amount": -1})
        assert info.value.issues[0].path == "amount"
        assert info.value.issues[0].message == "Input should be greater than 0"

    async def test_sync_execute_without_context(self) -> None:
        t = Tool(name="x", input_schema={}, execute=len)
        assert await t.execute({"a": 1, "b": 2}) == 2

    async def test_builtin_execute(self) -> None:
        t: Tool[Any] = Tool(name="x", input_schema={}, execute=print)
        with_ctx = await t.execute({}, ToolContext())
        assert with_ctx is None

    def test_bad_construction(self) -> None:
        with pytest.raises(TypeError, match="name"):
            Tool(name="", input_schema={}, execute=lambda a: a)
        with pytest.raises(TypeError, match="input_schema"):
            Tool(name="x", input_schema=3, execute=lambda a: a)  # type: ignore[call-overload]  # pyright: ignore[reportCallIssue, reportArgumentType]

    async def test_replace(self) -> None:
        t = issue_refund.replace(description="Refund.", attributes=None)
        assert t.description == "Refund."
        assert t.name == "issue_refund"
        assert not t.is_recorded
        assert await t.execute({"order_id": "A-5", "amount": 1}) == {"refund_id": "R-5"}
        renamed = t.replace(name="r2", input_schema={"type": "object"}, output_schema=None, provider_options={})
        assert (renamed.name, renamed.input_schema, renamed.provider_options) == ("r2", {"type": "object"}, {})


class TestRecording:
    async def test_quickstart(self) -> None:
        async with trace() as t:
            await issue_refund("A-1001", 42.5)
        (call,) = t.trajectory.tool_calls()
        assert call.tool_name == "issue_refund"
        assert call.args == {"order_id": "A-1001", "amount": 42.5}
        assert call.result == {"refund_id": "R-1001"}

    async def test_span_fields(self) -> None:
        clock = Clock()

        @tool
        async def slow(x: int, ctx: ToolContext) -> int:
            clock.ms += 3
            emit(ApprovalEvent(decision="allow"))
            return x + 1

        async with trace(clock=clock, ids=Ids()) as t:
            await slow.execute({"x": 1}, ToolContext(call_id="toolu_1"))
        assert [e.to_dict() for e in t.trajectory.events] == [
            {"type": "approval", "decision": "allow", "parent_id": "evt_1", "id": "evt_2"},
            {
                "type": "tool_call",
                "id": "evt_1",
                "started_at": "2026-01-01T00:00:00.000Z",
                "tool_name": "slow",
                "call_id": "toolu_1",
                "args": {"x": 1},
                "result": 2,
                "latency_ms": 3,
            },
        ]

    async def test_error_is_recorded_and_reraised(self) -> None:
        @tool
        async def boom() -> None:
            raise ViewportError("app.down", "service down")

        async with trace() as t:
            with pytest.raises(ViewportError):
                await boom()
        (call,) = t.trajectory.tool_calls()
        assert call.to_dict()["error"] == {"type": "app.down", "message": "service down"}
        assert "result" not in call.to_dict()

    async def test_no_sink_no_event_and_explicit_sink(self) -> None:
        assert await issue_refund("A-1", 1) == {"refund_id": "R-1"}
        got: list[Event] = []
        ambient: list[Event] = []
        with with_sink(ambient.append):
            await issue_refund.execute({"order_id": "A-1", "amount": 1}, ToolContext(sink=got.append))
        assert len(tool_calls(got)) == 1
        assert ambient == []

    async def test_parent_from_enclosing_span(self) -> None:
        outer = Tool(name="outer", input_schema={}, execute=lambda a: issue_refund("A-2", 1))
        async with trace(ids=Ids()) as t:
            await outer.execute({})
        inner, out = t.trajectory.tool_calls()
        assert (inner.tool_name, inner.parent_id) == ("issue_refund", out.id)

    async def test_concurrent_calls_are_isolated(self) -> None:
        @tool
        async def step(n: int) -> int:
            await asyncio.sleep(0)
            emit(ApprovalEvent(decision="allow", reason=str(n)))
            await asyncio.sleep(0)
            return n

        async with trace() as t:
            await asyncio.gather(*(step(i) for i in range(5)))
        calls = {c.id: c.args["n"] for c in t.trajectory.tool_calls()}
        for a in t.trajectory.events_of("approval"):
            assert a.parent_id is not None
            assert str(calls[a.parent_id]) == a.reason


class TestMiddleware:
    async def test_gate_runs_inside_one_span(self) -> None:
        @tool_middleware
        async def gate(call: ToolCall, next: ToolNext) -> object:
            args = cast("dict[str, Any]", call.args)
            emit(ApprovalEvent(decision="deny" if args["amount"] > 100 else "allow"))
            if args["amount"] > 100:
                raise ViewportError("hitl.denied", "needs approval")
            return await next()

        gated = wrap_tool(issue_refund, gate)
        assert gated.is_recorded
        async with trace(ids=Ids()) as t:
            assert await gated.execute({"order_id": "A-1", "amount": 5}) == {"refund_id": "R-1"}
            with pytest.raises(ViewportError, match="needs approval"):
                await gated.execute({"order_id": "A-2", "amount": 500})
        events = t.trajectory.events
        assert [e.type for e in events] == ["approval", "tool_call", "approval", "tool_call"]
        assert events[0].parent_id == events[1].id
        assert events[3].to_dict()["error"] == {"type": "hitl.denied", "message": "needs approval"}

    async def test_compose_order_and_next_overrides(self) -> None:
        order: list[str] = []

        def named(name: str) -> ToolMiddleware:
            @tool_middleware
            async def mw(call: ToolCall, next: ToolNext) -> object:
                order.append(name)
                return await next()

            return mw

        @tool_middleware
        async def rewrite(call: ToolCall, next: ToolNext) -> object:
            return await next({"order_id": "A-77", "amount": 1}, ToolContext(call_id="new"))

        t = wrap_tool(issue_refund, compose(named("a"), named("b")), rewrite)
        async with trace() as tr:
            assert await t.execute({"order_id": "A-1", "amount": 1}) == {"refund_id": "R-77"}
        assert order == ["a", "b"]
        (call,) = tr.trajectory.tool_calls()
        assert call.args == {"order_id": "A-1", "amount": 1}

    async def test_wrapping_twice_records_once(self) -> None:
        @tool_middleware
        async def passthrough(call: ToolCall, next: ToolNext) -> object:
            return await next()

        twice = wrap_tool(wrap_tool(issue_refund, passthrough), passthrough)
        async with trace() as t:
            await twice.execute({"order_id": "A-1", "amount": 1})
        assert len(t.trajectory.tool_calls()) == 1

    async def test_middleware_on_a_recorded_tool_without_wrap(self) -> None:
        @tool_middleware
        async def passthrough(call: ToolCall, next: ToolNext) -> object:
            return await next()

        plain = passthrough(issue_refund)
        assert not plain.is_recorded
        async with trace() as t:
            await plain.execute({"order_id": "A-1", "amount": 1})
        assert len(t.trajectory.tool_calls()) == 1

    async def test_wrap_foreign_unrecorded_tool(self) -> None:
        foreign = issue_refund.replace(execute=lambda args, ctx: asyncio.sleep(0, result="raw"))
        wrapped = wrap_tool(foreign)
        async with trace() as t:
            assert await wrapped.execute({"order_id": "A-1", "amount": 1}) == "raw"
        assert len(t.trajectory.tool_calls()) == 1
        assert wrap_tool(wrapped) is not wrapped


class Card(BaseModel):
    holder: str
    number: SecretStr


class _AllEvents:
    """A sink keeping span starts too, so a test can check every event a trajectory export would see."""

    def __init__(self) -> None:
        self.events: list[Event] = []

    def emit(self, event: Event) -> None:
        self.events.append(event)

    def start(self, event: Event) -> None:
        self.events.append(event)


class TestSecrets:
    """A pydantic secret runs with its real value (middleware, gate digests, the tool), but no recorded event holds the
    plaintext: trajectories carry `[redacted hmac:...]` markers (HITL H6-3, coordinator follow-up)."""

    async def test_digest_and_tool_see_the_secret_and_no_event_holds_it(self) -> None:
        import hashlib

        from viewportai.core._json import stable_json

        digests: list[str] = []
        ran: list[str] = []
        numbers = ["4111111111111111", "5500000000000004", "340000000000009"]

        @tool
        async def charge(card: Card) -> str:
            ran.append(card.number.get_secret_value())
            return "ok"

        @tool_middleware
        async def gate(call: ToolCall, next: ToolNext) -> object:
            digests.append(hashlib.sha256(stable_json(call.args).encode()).hexdigest())
            return await next()

        gated = wrap_tool(gate(charge))  # recorded: arguments are validated before the middleware runs
        sink = _AllEvents()
        with with_sink(sink):
            await gated.execute({"card": {"holder": "Ann", "number": numbers[0]}})
            await gated.execute({"card": {"holder": "Ann", "number": numbers[1]}})
            await gated.execute({"card": Card(holder="Ann", number=SecretStr(numbers[2]))})
        assert ran == numbers
        expected = [
            hashlib.sha256(stable_json({"card": {"holder": "Ann", "number": n}}).encode()).hexdigest() for n in numbers
        ]
        assert digests == expected  # the gate digested the real values, so each card gets its own digest
        calls = [e for e in sink.events if isinstance(e, ToolCallEvent)]
        assert len(calls) == 6  # three starts and three finals
        recorded = [e.model_dump_json() for e in calls]
        for text in recorded:
            assert all(n not in text for n in numbers)
        markers = [cast("dict[str, Any]", e.args)["card"]["number"] for e in calls]
        assert all(m.startswith("[redacted hmac:") and len(m) == len("[redacted hmac:]") + 12 for m in markers)
        assert len({markers[0], markers[2], markers[4]}) == 3  # distinct cards stay distinguishable


class Shout(BaseModel):
    n: str

    @field_validator("n")
    @classmethod
    def exclaim(cls, v: str) -> str:
        Shout.runs += 1
        return v + "!"

    runs: ClassVar[int] = 0


class TestValidatesOnce:
    """A transforming validator runs once per call: the call's validated args, or a canonically equal copy (a gate
    re-reading its grant), pass straight through; different args are validated as input (HITL TS report)."""

    async def test_once(self) -> None:
        @tool
        async def shout(s: Shout) -> str:
            return s.n

        def replay(pick: Callable[[Any], Any]) -> Tool[Any]:
            @tool_middleware
            async def again(call: ToolCall, next: ToolNext) -> object:
                return await next(pick(call.args))

            return wrap_tool(again(shout))

        Shout.runs = 0
        assert await replay(lambda a: a).execute({"s": {"n": "a"}}) == "a!"
        assert await replay(lambda a: json.loads(json.dumps(a))).execute({"s": {"n": "a"}}) == "a!"
        assert Shout.runs == 2
        assert await replay(lambda a: {"s": {"n": "b"}}).execute({"s": {"n": "a"}}) == "b!"
        assert Shout.runs == 4
        async with trace():
            assert await replay(lambda a: json.loads(json.dumps(a))).execute({"s": {"n": "a"}}) == "a!"
        assert Shout.runs == 5
