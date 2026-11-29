"""Regression tests for fail-closed matching, gate integrity and parser edges; twin of ts/test/regressions.test.ts."""

from __future__ import annotations

import asyncio
import contextlib
import dataclasses
import json
import logging
import threading
from typing import Annotated, Any, cast

import pytest
from pydantic import (
    AfterValidator,
    AliasChoices,
    BaseModel,
    BeforeValidator,
    ConfigDict,
    Field,
    PlainSerializer,
    Secret,
    SecretBytes,
    SecretStr,
    field_serializer,
    field_validator,
)

from viewportai.core import (
    AgentEvent,
    Event,
    SpecError,
    ToolCall,
    ToolCallEvent,
    ToolContext,
    ToolNext,
    ViewportError,
    check_budget,
    compile_matcher,
    match,
    span,
    summarize,
    tool,
    tool_middleware,
    trace,
    with_sink,
    wrap_tool,
)
from viewportai.core._time import UlidIds
from viewportai.core.yaml import load_yaml

DENY_UNLESS_DRY_RUN = compile_matcher({"args": {"dry_run": False}})


@tool
async def delete_all(dry_run: bool) -> str:
    """Delete everything unless dry_run."""
    return "dry run" if dry_run else "DELETED EVERYTHING"


@tool_middleware
async def gate(call: ToolCall, next: ToolNext) -> object:
    if DENY_UNLESS_DRY_RUN.match({"args": call.args}).status != "fail":
        raise ViewportError("example.denied", "denied")
    return await next()


@pytest.mark.parametrize("value", ["false", "no", "off", 0, "0", "f", "n", None])
async def test_c1_gate_cannot_be_bypassed_by_argument_coercion(value: object) -> None:
    guarded = wrap_tool(delete_all, gate)
    with pytest.raises(SpecError):  # rejected before the gate runs: strict JSON validation
        await guarded.execute({"dry_run": value})


async def test_c1_gate_sees_validated_args_and_trajectory_records_them() -> None:
    seen: list[object] = []

    @tool_middleware
    async def spy(call: ToolCall, next: ToolNext) -> object:
        seen.append(call.args)
        return await next()

    guarded = wrap_tool(delete_all, spy, gate)
    async with trace() as t:
        with pytest.raises(ViewportError):
            await guarded.execute({"dry_run": False})
        assert await guarded.execute({"dry_run": True}) == "dry run"
    assert seen == [{"dry_run": False}, {"dry_run": True}]
    assert [c.args for c in t.trajectory.tool_calls()] == [{"dry_run": False}, {"dry_run": True}]


async def test_m7_wrapped_function_tools_stay_callable() -> None:
    guarded = wrap_tool(delete_all, gate)
    assert await guarded(True) == "dry run"
    assert guarded.__name__ == "delete_all"


def test_h4_operator_names_written_differently_are_load_errors() -> None:
    for key in ("anyOf", "startsWith", "NOT", "Gt", "json-schema", "notContains"):
        with pytest.raises(SpecError) as info:
            compile_matcher({"args": {key: [1]}})
        assert info.value.issues[0].code == "suspicious_key", key
    assert match({"fields": {"anyOf": 1}}, {"anyOf": 1})


def test_h5_lone_surrogates_are_undecidable_not_crashes() -> None:
    value = "x\ud800"
    for spec in ({"regex": "@corp"}, {"glob": "*"}, {"contains": "x"}, {"starts_with": "x"}, {"icontains": "X"}):
        assert match(spec, value).status == "unknown", spec
    with pytest.raises(SpecError):
        compile_matcher({"regex": "\ud800"})


def test_h2_json_schema_typos_and_bad_values_are_load_errors() -> None:
    for schema in ({"maximun": 100}, {"maximum": "100"}, {"$ref": "#/x", "x": {"$ref": "#/nope"}}):
        with pytest.raises(SpecError):
            compile_matcher({"json_schema": schema})


def test_h3_exponential_schemas_are_rejected_or_bounded() -> None:
    cyclic = {"$defs": {"a": {"allOf": [{"$ref": "#/$defs/a"}, {"$ref": "#/$defs/a"}]}}, "$ref": "#/$defs/a"}
    with pytest.raises(SpecError):
        compile_matcher({"json_schema": cyclic})
    branching = {
        "$defs": {"a": {"items": {"allOf": [{"$ref": "#/$defs/a"}, {"$ref": "#/$defs/a"}]}}},
        "$ref": "#/$defs/a",
    }
    deep: object = 1
    for _ in range(40):
        deep = [deep]
    r = match({"json_schema": branching}, deep)
    assert r.status == "unknown"
    assert r.message.startswith("could not decide: schema evaluation exceeded")


def test_m5_unique_items_is_fast() -> None:
    items = [{"i": i, "tags": ["a", "b"]} for i in range(20_000)]
    assert match({"json_schema": {"uniqueItems": True}}, items)


def test_h6_one_generator_is_safe_across_threads() -> None:
    ids = UlidIds()
    out: list[str] = []
    lock = threading.Lock()

    def work() -> None:
        mine = [ids.next("apr") for _ in range(5_000)]
        with lock:
            out.extend(mine)

    threads = [threading.Thread(target=work) for _ in range(8)]
    for th in threads:
        th.start()
    for th in threads:
        th.join()
    assert len(set(out)) == len(out) == 40_000


async def test_h7_span_fields_are_validated() -> None:
    with trace() as t, span(AgentEvent(name="a")) as s:
        s.set(output="ok", attributes={"k": 1})
    assert t.trajectory.events[0].to_dict()["attributes"] == {"k": 1}
    assert summarize(t.trajectory).model_calls == 0
    with pytest.raises(Exception, match="turn"), trace(), span(AgentEvent(name="a")) as s:
        s.set(turn="first")


async def test_h7_bad_span_fields_never_hide_the_blocks_exception() -> None:
    def body() -> None:
        with trace() as t, span(AgentEvent(name="a")) as s:
            s.set(turn="first")
            seen.append(t)
            raise KeyError("real")

    seen: list[Any] = []
    with pytest.raises(KeyError):
        body()
    agent = seen[0].trajectory.events_of("agent")[0]
    assert agent.error is not None


async def test_m1_failing_sink_does_not_fail_a_completed_side_effect(caplog: pytest.LogCaptureFixture) -> None:
    effects: list[int] = []

    @tool
    async def charge(amount: int) -> int:
        """Charge."""
        effects.append(amount)
        return amount

    def flaky(event: Event) -> None:
        if getattr(event, "result", None) is not None:
            raise RuntimeError("sink down")

    with caplog.at_level(logging.ERROR, logger="viewportai.core"), with_sink(flaky):
        assert await charge(5) == 5
    assert effects == [5]
    assert "sink failed" in caplog.text


async def test_m2_nested_tools_with_the_same_name_are_both_recorded() -> None:
    @tool(name="search")
    async def inner(q: str) -> str:
        """Inner."""
        return q

    @tool(name="search")
    async def outer(q: str) -> str:
        """Outer."""
        return await inner(q + "!")

    async with trace() as t:
        await outer("x")
    assert [c.args for c in t.trajectory.tool_calls()] == [{"q": "x!"}, {"q": "x"}]


async def test_m2_middleware_on_a_recorded_tool_is_still_recorded_once() -> None:
    @tool_middleware
    async def passthrough(call: ToolCall, next: ToolNext) -> object:
        return await next()

    layered = wrap_tool(passthrough(delete_all))
    async with trace() as t:
        await layered.execute({"dry_run": True})
    assert len(t.trajectory.tool_calls()) == 1


def test_m3_user_model_defaults_are_visible_to_conditions() -> None:
    from pydantic import BaseModel

    class Transfer(BaseModel):
        amount: int
        reviewed: bool = False

    assert match({"reviewed": False}, Transfer(amount=10**6))


def test_m4_yaml_recursion_and_depth_are_spec_errors() -> None:
    cases: list[tuple[str, str]] = [
        ("a: &a [*a]\n", "alias_recursive"),
        ("x: " + "[" * 300 + "]" * 300 + "\n", "nesting_limit"),
        ("a: 1e400\n", "not_json"),
        ("!!merge <<: {a: 1}\n", "merge_key"),
    ]
    for text, code in cases:
        with pytest.raises(SpecError) as info:
            load_yaml(text)
        assert info.value.issues[0].code == code, text
    assert load_yaml("__proto__: {a: 1}\n").value == {"__proto__": {"a": 1}}


def test_low_check_budget_rejects_unknown_keys() -> None:
    with pytest.raises(SpecError) as info:
        check_budget({"token": 100}, {"tokens": 5})
    assert [(i.path, i.suggestion) for i in info.value.issues] == [("token", "tokens")]


async def test_low_context_heuristic_ignores_optional_second_parameter() -> None:
    from viewportai.core import Tool

    calls: list[tuple[object, ...]] = []

    def run(args: object, retries: int = 3) -> str:
        calls.append((args, retries))
        return "ok"

    t = Tool(name="t", input_schema={"type": "object"}, execute=run)
    assert await t.execute({"a": 1}, ToolContext(call_id="c")) == "ok"
    assert calls == [({"a": 1}, 3)]


# ---------------------------------------------------------------- JSON Schema tools, depth messages, spans


_DELETE_SCHEMA: dict[str, Any] = {
    "type": "object",
    "properties": {"dry_run": {"type": "boolean"}},
    "required": ["dry_run"],
}


async def _delete(args: dict[str, Any]) -> str:
    return "dry run" if args["dry_run"] else "DELETED EVERYTHING"


@pytest.mark.parametrize("value", ["false", "no", 0, None])
async def test_r2_json_schema_tools_validate_arguments_before_middlewares(value: object) -> None:
    from viewportai.core import Tool

    guarded = wrap_tool(Tool(name="delete_all", input_schema=_DELETE_SCHEMA, execute=_delete), gate)
    with pytest.raises(SpecError) as info:
        await guarded.execute({"dry_run": value})
    assert info.value.code == "core.tool_args_invalid"
    assert info.value.issues[0].path == "dry_run"


async def test_r2_json_schema_tool_records_invalid_arguments() -> None:
    from viewportai.core import Tool

    t = Tool(name="delete_all", input_schema=_DELETE_SCHEMA, execute=_delete)
    async with trace() as tr:
        with pytest.raises(SpecError):
            await t.execute({"dry_run": "yes"})
        assert await t.execute({"dry_run": True}) == "dry run"
    calls = tr.trajectory.tool_calls()
    assert calls[0].error is not None
    assert calls[0].error.type == "core.tool_args_invalid"
    assert calls[1].args == {"dry_run": True}


def test_r2_invalid_json_schema_fails_when_the_tool_is_defined() -> None:
    from viewportai.core import Tool

    with pytest.raises(SpecError) as info:
        Tool(name="t", input_schema={"type": "object", "properties": {"n": {"maximun": 5}}}, execute=_delete)
    assert info.value.code == "core.tool_schema_invalid"
    assert info.value.issues[0].path == "properties.n.maximun"


def test_r2_depth_limit_has_its_own_message() -> None:
    deep: object = 1
    for _ in range(300):
        deep = [deep]
    r = match({"json_schema": {"items": {"$ref": "#"}}}, deep)
    assert r.status == "unknown"
    assert "could not decide: schema evaluation exceeded 256 levels" in r.message


async def test_r2_current_span_id_is_the_innermost_open_span() -> None:
    from viewportai.core import ToolCallEvent, current_span_id

    seen: list[str | None] = [current_span_id()]

    @tool
    async def probe() -> str:
        """Probe."""
        seen.append(current_span_id())
        return "ok"

    async with trace() as t, span(AgentEvent(name="a")):
        seen.append(current_span_id())
        await probe()
        seen.append(current_span_id())
    call, agent = t.trajectory.events
    assert isinstance(call, ToolCallEvent)
    assert seen == [None, agent.id, call.id, agent.id]


def test_r2_missing_is_one_public_sentinel() -> None:
    from viewportai.core import MISSING, TrajectoryRecorder

    r = match({"exists": False}, MISSING)
    assert r.passed
    assert match({"equals": 1}, MISSING).message == "missing"
    assert match({"equals": 1}, None).message != "missing"
    assert TrajectoryRecorder(input=MISSING).finish(output=MISSING).input is None


# ---------------------------------------------------------------- fail-closed matching, gate integrity, sink errors


def test_f_h1_pattern_on_a_lone_surrogate_is_unknown() -> None:
    import json

    rule = {"args": {"json_schema": {"properties": {"cmd": {"pattern": "rm\\s+-rf"}}, "required": ["cmd"]}}}
    assert match(rule, {"args": json.loads(r'{"cmd": "rm -rf / \ud800"}')}).status == "unknown"
    assert match({"json_schema": {"patternProperties": {"^admin": False}}}, {"admin\ud800": 1}).status == "unknown"


async def test_f_h2_the_gate_approves_what_the_tool_runs_and_the_trajectory_records() -> None:
    import asyncio

    from viewportai.core import Tool

    async def pay(args: dict[str, Any]) -> object:
        return args["amount"]

    approval = asyncio.Event()
    seen: list[object] = []

    @tool_middleware
    async def slow_gate(call: ToolCall, next: ToolNext) -> object:
        seen.append(cast("dict[str, object]", call.args)["amount"])
        await approval.wait()  # a human is deciding
        return await next()

    schema = {"type": "object", "properties": {"amount": {"type": "number"}}, "required": ["amount"]}
    guarded = wrap_tool(Tool(name="pay", input_schema=schema, execute=pay), slow_gate)
    args = {"amount": 5}
    async with trace() as t:
        running = asyncio.ensure_future(guarded.execute(args))
        await asyncio.sleep(0)
        args["amount"] = 1_000_000  # the caller changes its dict while the gate waits
        approval.set()
        result = await running
    assert seen == [5]
    assert result == 5
    assert t.trajectory.tool_calls()[0].args == {"amount": 5}


async def test_f_h3_non_finite_numbers_are_unknown_and_never_valid_args() -> None:
    nan = float("nan")
    assert match({"amount": {"gt": 1000}}, {"amount": nan}).status == "unknown"
    assert match({"amount": {"not": {"lte": 100}}}, {"amount": nan}).status == "unknown"
    assert match({"amount": {"lte": 100}}, {"amount": float("inf")}).status == "unknown"
    assert match({"json_schema": {"type": "number", "maximum": 100}}, nan).status == "unknown"
    assert match({"amount": {"exists": True}}, {"amount": nan}).status == "unknown"  # NaN anywhere
    assert match({"not": 100}, {"a": [nan]}).status == "unknown"

    @tool
    async def pay(amount: float) -> str:
        """Pay."""
        return "paid"

    with pytest.raises(SpecError):
        await pay.execute({"amount": nan})


async def test_f_m4_replacing_the_schema_keeps_validation() -> None:
    from viewportai.core import Tool

    schema = {"type": "object", "properties": {"amount": {"type": "number"}}, "required": ["amount"]}
    t = Tool(name="pay", input_schema=schema, execute=_delete)
    reworded = wrap_tool(t.replace(input_schema={**schema, "description": "Pay an invoice."}))
    with pytest.raises(SpecError):
        await reworded.execute({"amount": "5000"})


def test_f_m5_huge_and_deep_values_are_unknown_not_crashes() -> None:

    assert match({"amount": {"lte": 100}}, {"amount": 10**400}).status == "unknown"
    junk: Any = []
    for _ in range(1500):  # built directly: Python 3.11's json.loads itself refuses this depth
        junk = [junk]
    deep = {"amount": 5, "junk": junk}
    assert match({"amount": {"gt": 100}}, deep).status == "unknown"


async def test_f_m6_a_failing_sink_never_masks_the_tools_own_error() -> None:
    class Denied(Exception):
        pass

    @tool
    async def refuse() -> str:
        """Refuse."""
        raise Denied("hitl denied")

    def flaky(event: Event) -> None:
        if getattr(event, "error", None) is not None:
            raise RuntimeError("sink down")

    with with_sink(flaky), pytest.raises(Denied):
        await refuse()


def test_f_l13_huge_integer_text_is_a_spec_error() -> None:
    from viewportai.core import parse_duration

    with pytest.raises(SpecError):
        load_yaml("a: " + "1" * 5000 + "\n")
    with pytest.raises(SpecError):
        parse_duration("1" * 5000 + "ms")


async def test_f_l18_a_malformed_judge_verdict_is_unknown() -> None:
    from viewportai.core import JudgeRequest, JudgeVerdict, amatch

    async def judge(request: JudgeRequest) -> JudgeVerdict:
        return JudgeVerdict(passed="false")  # type: ignore[arg-type]

    r = await amatch({"judge": {"rubric": "polite"}}, "hi", judge=judge)
    assert r.status == "unknown"


async def test_validate_false_records_copies_and_keeps_the_schema_but_does_not_check() -> None:
    from viewportai.core import Tool

    seen: list[object] = []

    async def load_skill(args: dict[str, Any]) -> str:
        seen.append(args)
        return "not_found: did you mean 'refunds'?"

    schema = {"type": "object", "properties": {"name": {"type": "string"}}, "required": ["name"]}
    t = wrap_tool(Tool(name="load_skill", input_schema=schema, execute=load_skill, validate=False))
    async with trace() as tr:
        assert await t.execute({"name": 7}) == "not_found: did you mean 'refunds'?"
    assert seen == [{"name": 7}]
    assert tr.trajectory.tool_calls()[0].args == {"name": 7}
    assert t.input_schema == schema
    with pytest.raises(TypeError, match="validate=False"):
        Tool(name="x", input_schema=AgentEvent, execute=load_skill, validate=False)  # type: ignore[call-overload]


# ------------------------------------------------------ non-JSON and non-finite args, hostile errors, pickling

_PAY_SCHEMA: dict[str, Any] = {"type": "object", "properties": {"amount": {"type": "number", "maximum": 100}, "p": {}}}


async def test_r3_non_json_and_non_finite_args_are_refused_anywhere() -> None:
    from viewportai.core import Tool

    t = Tool(name="pay", input_schema=_PAY_SCHEMA, execute=_delete)

    class Payee:
        account = "alice"

    for bad in ({"amount": 5, "extra": float("nan")}, {"amount": 5, "p": [float("inf")]}, {"amount": 5, "p": Payee()}):
        with pytest.raises(SpecError) as info:
            await t.execute(bad)
        assert info.value.code == "core.tool_args_invalid"
    with pytest.raises(SpecError):
        await t.execute({"amount": 5, "p": 10**400})


async def test_r3_tool_args_with_no_json_form_are_refused() -> None:
    class Payee:
        def __init__(self, account: str) -> None:
            self.account = account

    @tool
    async def pay(amount: int, payee: Any) -> str:
        """Pay."""
        return f"paid {amount} to {payee.account}"

    with pytest.raises(SpecError) as err:  # a gate could not approve, nor the trajectory record, what would run
        await pay.execute({"amount": 5, "payee": Payee("alice")})
    assert "no JSON form" in err.value.message


async def test_r3_deep_or_huge_non_finite_args_fail_closed() -> None:
    @tool
    async def take(v: Any, n: int = 0) -> str:
        """Take."""
        return "ran"

    deep: Any = float("nan")
    for _ in range(300):
        deep = [deep]
    with pytest.raises(SpecError):
        await take.execute({"v": deep})
    with pytest.raises(SpecError):
        await take.execute({"v": 1, "n": 10**400})


def test_r3_literal_comparisons_never_pass_on_nan() -> None:
    nan = float("nan")
    cases: list[tuple[Any, Any]] = [
        ({"not": 100}, nan),
        ({"a": {"not": 1}}, {"a": nan}),
        ({"not": [1]}, [nan]),
        ({"not_contains": 5}, [nan]),
        ({"not": {"equals": {"a": 1}}}, {"a": nan}),
        ({"not": {"json_schema": {"const": {"a": 1}}}}, {"a": nan}),
    ]
    for spec, value in cases:
        assert match(spec, value).status == "unknown", spec


async def test_r3_crashes_left_open_are_closed() -> None:
    from viewportai.core import JudgeRequest, JudgeVerdict, amatch
    from viewportai.core._jsonschema import compile_json_schema

    compiled = compile_json_schema({"uniqueItems": True})
    assert not isinstance(compiled, list)
    assert compiled.validate([float("nan"), float("nan")]) == []

    async def judge(request: JudgeRequest) -> JudgeVerdict:
        return JudgeVerdict(passed=False, score=10**400)

    assert (await amatch({"judge": {"rubric": "r"}}, "x", judge=judge)).status == "unknown"


async def test_r3_a_hostile_error_never_replaces_the_recorded_one() -> None:
    class Hostile(Exception):
        def __str__(self) -> str:
            raise RuntimeError("boom")

    @tool
    async def t() -> str:
        """T."""
        raise Hostile

    async with trace() as tr:
        with pytest.raises(Hostile):
            await t()
    err = tr.trajectory.tool_calls()[0].error
    assert err is not None
    assert err.message == "error could not be described"


class HitlError(ViewportError):
    """A subclass from another package, with its own constructor and a live attribute (for the pickling test)."""

    def __init__(self, reason: str, *, authorization: object) -> None:
        import threading

        super().__init__("hitl.denied", f"denied: {reason}", details={"reason": reason})
        self.authorization = authorization
        self.lock = threading.Lock()


def test_errors_survive_pickling_across_a_durable_step() -> None:
    import pickle

    from viewportai.core import SpecIssue

    for err in (
        ViewportError("core.x", "boom", details={"a": 1}),
        SpecError([SpecIssue(path="a", code="type", message="bad")], subject="policy.yaml"),
        HitlError("over limit", authorization={"id": "auth_1"}),
    ):
        back = pickle.loads(pickle.dumps(err))
        assert type(back) is type(err)
        assert (back.code, back.message, back.details, back.docs_url) == (
            err.code,
            err.message,
            err.details,
            err.docs_url,
        )
        if isinstance(err, SpecError):
            assert isinstance(back, SpecError)
            assert back.issues == err.issues
        if isinstance(err, HitlError):
            assert back.authorization == {"id": "auth_1"}  # type: ignore[attr-defined]
            assert back.unpicklable == ("lock",)


class SlotError(ViewportError):
    """A ``__slots__`` subclass: its slot values are state too."""

    __slots__ = ("detail",)

    def __init__(self, detail: str) -> None:
        super().__init__("slot.x", "slotted")
        self.detail = detail


class HidingError(ViewportError):
    """A subclass whose ``__getstate__`` hides an attribute."""

    def __init__(self) -> None:
        super().__init__("hide.x", "hiding")
        self.secret = "token"
        self.shown = 1

    def __getstate__(self) -> dict[str, object]:
        state = dict(self.__dict__)
        del state["secret"]
        return state


def _round_trip(err: ViewportError) -> ViewportError:
    import pickle
    import time

    start = time.perf_counter()
    back = pickle.loads(pickle.dumps(err))
    assert time.perf_counter() - start < 1.0
    assert isinstance(back, ViewportError)
    return back


def test_pickling_a_self_reference_round_trips() -> None:
    e = ViewportError("core.x", "boom")
    e.me = e  # type: ignore[attr-defined]
    back = _round_trip(e)
    assert back.me is back  # type: ignore[attr-defined]
    assert back.unpicklable == ()


def test_pickling_a_chain_of_nested_errors_is_fast() -> None:
    e = ViewportError("core.n0", "n0")
    for i in range(1, 40):
        outer = ViewportError(f"core.n{i}", f"n{i}")
        outer.cause = e  # type: ignore[attr-defined]
        e = outer
    back = _round_trip(e)
    depth = 0
    node: Any = back
    while hasattr(node, "cause"):
        node = node.cause
        depth += 1
    assert depth == 39
    assert node.code == "core.n0"


def test_pickling_a_child_referenced_twice_at_every_level_is_fast() -> None:
    e = ViewportError("core.l0", "l0")
    for i in range(1, 21):
        outer = ViewportError(f"core.l{i}", f"l{i}")
        outer.left = e  # type: ignore[attr-defined]
        outer.right = e  # type: ignore[attr-defined]
        e = outer
    back = _round_trip(e)
    assert back.left is back.right  # type: ignore[attr-defined]


def test_pickling_keeps_slot_values() -> None:
    back = _round_trip(SlotError("kept"))
    assert isinstance(back, SlotError)
    assert back.detail == "kept"
    assert back.code == "slot.x"


def test_pickling_honours_a_getstate_that_drops_a_field() -> None:
    back = _round_trip(HidingError())
    assert isinstance(back, HidingError)
    assert back.shown == 1
    assert not hasattr(back, "secret")


def test_pickling_drops_a_lock_and_lists_it() -> None:
    import threading

    e = ViewportError("core.x", "boom")
    e.lock = threading.Lock()  # type: ignore[attr-defined]
    e.keep = 5  # type: ignore[attr-defined]
    back = _round_trip(e)
    assert back.unpicklable == ("lock",)
    assert back.keep == 5  # type: ignore[attr-defined]
    assert not hasattr(back, "lock")
    assert ViewportError("core.y", "fine").unpicklable == ()


def _chain(depth: int) -> ViewportError:
    e = ViewportError("core.n0", "n0")
    for i in range(1, depth):
        outer = ViewportError(f"core.n{i}", f"n{i}")
        outer.cause = e  # type: ignore[attr-defined]
        e = outer
    return e


def _chain_depth(err: ViewportError) -> int:
    depth = 0
    node: Any = err
    while hasattr(node, "cause"):
        node = node.cause
        depth += 1
    return depth


def _with_recursion_limit(limit: int) -> Any:
    """CPython's own pickle recurses once per nesting level (and so does unpickling); raise the limit for the test."""
    import contextlib
    import sys

    @contextlib.contextmanager
    def scope() -> Any:
        old = sys.getrecursionlimit()
        sys.setrecursionlimit(max(old, limit))
        try:
            yield
        finally:
            sys.setrecursionlimit(old)

    return scope()


def test_pickling_a_chain_of_3000_errors_is_linear() -> None:
    with _with_recursion_limit(30_000):
        back = _round_trip(_chain(3000))
        assert _chain_depth(back) == 2999


def test_pickling_a_chain_of_500_errors_on_the_python_floor() -> None:
    # Python 3.11's own pickle spends about three recursion levels per nested error, so at the default limit of 1000
    # it fails near depth 320 (it did, at depth 500, before this limit was raised). The error code is linear; the limit
    # is CPython's.
    with _with_recursion_limit(10_000):
        back = _round_trip(_chain(500))
        assert _chain_depth(back) == 499


def test_pickling_keeps_an_inner_error_whose_attribute_is_bad() -> None:
    import threading

    inner = ViewportError("core.inner", "inner")
    inner.lock = threading.Lock()  # type: ignore[attr-defined]
    inner.keep = 1  # type: ignore[attr-defined]
    outer = ViewportError("core.outer", "outer")
    outer.inner = inner  # type: ignore[attr-defined]
    back = _round_trip(outer)
    assert back.unpicklable == ()
    kept: Any = vars(back)["inner"]
    assert kept.code == "core.inner"
    assert kept.keep == 1
    assert kept.unpicklable == ("lock",)
    assert not hasattr(kept, "lock")


def test_pickling_keeps_a_self_reference_and_drops_only_the_lock() -> None:
    import threading

    e = ViewportError("core.x", "boom")
    e.me = e  # type: ignore[attr-defined]
    e.lock = threading.Lock()  # type: ignore[attr-defined]
    back = _round_trip(e)
    assert back.me is back  # type: ignore[attr-defined]
    assert back.unpicklable == ("lock",)
    assert not hasattr(back, "lock")


def test_pickling_keeps_the_picklable_keys_of_details() -> None:
    import threading

    e = ViewportError("core.x", "boom", details={"a": 1, "lock": threading.Lock(), "b": [2]})
    back = _round_trip(e)
    assert back.details == {"a": 1, "b": [2]}
    assert back.unpicklable == ("details.lock",)


def test_details_defaults_to_none_when_missing() -> None:
    e = ViewportError.__new__(ViewportError)
    assert e.details is None


class TupleStateError(ViewportError):
    """A subclass with its own tuple state (not a ``(dict, slots)`` pair) and its own ``__setstate__``."""

    def __init__(self, a: int) -> None:
        super().__init__("tuple.x", "tupled")
        self.a = a

    def __getstate__(self) -> Any:
        return (self.a, "extra")

    def __setstate__(self, state: Any) -> None:
        self.a, self.extra = state


def test_pickling_passes_a_non_dict_state_to_the_subclass() -> None:
    back = _round_trip(TupleStateError(7))
    assert isinstance(back, TupleStateError)
    assert (back.a, back.extra) == (7, "extra")


def test_pickling_unpicklable_args_fall_back_to_the_message() -> None:
    import threading

    e = ViewportError("core.x", "boom")
    e.args = ("boom", threading.Lock())
    back = _round_trip(e)
    assert back.args == ("boom",)
    assert back.message == "boom"
    assert back.code == "core.x"


def test_unpicklable_property_ignores_a_bad_marker() -> None:
    e = ViewportError("core.x", "boom")
    e._viewport_unpicklable = ["a"]  # type: ignore[attr-defined]
    assert e.unpicklable == ()
    e._viewport_unpicklable = ("a", 1)  # type: ignore[attr-defined]
    assert e.unpicklable == ()
    e._viewport_unpicklable = ("a",)  # type: ignore[attr-defined]
    assert e.unpicklable == ("a",)


# ---------------------------------------------------------------- path globs fail closed on traversal


def test_an_allow_rule_on_tmp_never_admits_a_path_that_leaves_tmp() -> None:
    allow = compile_matcher({"args": {"path": {"glob": "/tmp/**"}}})
    assert allow.match({"args": {"path": "/tmp/../etc/passwd"}}).status == "fail"
    assert allow.match({"args": {"path": "/tmp//..//etc/passwd"}}).status == "fail"
    assert allow.match({"args": {"path": "/tmp/a/../../../etc/passwd"}}).status == "unknown"
    assert allow.match({"args": {"path": "/tmp/reports/q3.csv"}}).status == "pass"


def test_a_deny_rule_catches_traversal_and_not_cannot_turn_an_escape_into_a_pass() -> None:
    deny = compile_matcher({"glob": "/etc/**"})
    assert deny.match("/tmp/../etc/passwd").status == "pass"
    assert deny.match("/../etc/passwd").status == "unknown"  # deny rules treat unknown as a match
    assert compile_matcher({"not": {"glob": "/etc/**"}}).match("/tmp/../etc/passwd").status == "fail"
    assert compile_matcher({"not": {"glob": "/tmp/**"}}).match("/tmp/../../etc").status == "unknown"


def test_nul_is_undecidable_and_encoded_or_backslash_dots_are_literal() -> None:
    assert compile_matcher({"glob": "/tmp/**"}).match("/tmp/x\0/../../etc").status == "unknown"
    assert compile_matcher({"glob": "*.py"}).match("a.py\0.sh").status == "unknown"
    assert compile_matcher({"glob": "/etc/**"}).match("/tmp/%2e%2e/etc/passwd").status == "fail"
    assert compile_matcher({"glob": "/etc/*"}).match("/tmp/..\\..\\etc").status == "fail"


def test_normalize_path_is_lexical_and_refuses_to_climb() -> None:
    from viewportai.core._matcher import normalize_path

    assert normalize_path("/a//b/./c/../d/") == "/a/b/d"
    assert normalize_path("./") == "."
    assert normalize_path("/") == "/"
    assert normalize_path("/..") is None
    assert normalize_path("a/../..") is None
    assert normalize_path("a\\..\\b") == "a\\..\\b"


def test_a_path_glob_with_a_dotdot_segment_is_a_load_error() -> None:
    with pytest.raises(SpecError, match=r'may not contain a "\.\." segment'):
        compile_matcher({"glob": "/tmp/../etc/*"})


# ---------------------------------------------------------------- outsider review round 1


class _Card(BaseModel):
    number: str
    cvc: str


async def test_b1_pydantic_write_only_beside_a_ref_is_masked() -> None:
    Card = _Card

    @tool
    async def pay(card: Annotated[_Card, Field(json_schema_extra={"writeOnly": True})]) -> str:
        """Pay."""
        return "ok"

    async with trace() as t:
        await pay(Card(number="4242424242424242", cvc="123"))
    recorded = json.dumps([e.model_dump(mode="json") for e in t.trajectory.events])
    assert "4242" not in recorded
    assert "123" not in json.dumps(t.trajectory.tool_calls()[0].args)


def test_b1_and_i1_every_applicator_and_past_the_cap_are_masked() -> None:
    from viewportai.core import mask_secrets

    schema: dict[str, Any] = {
        "type": "object",
        "properties": {"secret": {"type": "string", "writeOnly": True}, "child": {"$ref": "#"}},
        "patternProperties": {"^pin_": {"type": "string", "writeOnly": True}},
        "dependentSchemas": {"user": {"properties": {"password": {"type": "string", "writeOnly": True}}}},
    }
    value: dict[str, object] = {"secret": "s3cret-deep"}
    for _ in range(300):
        value = {"secret": "s3cret", "child": value}
    flat = {"secret": "s3cret", "pin_1": "1234", "user": "a", "password": "s3cret"}
    for v in (flat, value):
        out = json.dumps(mask_secrets(schema, v, "conformance-redact-key-0123456789"))
        assert "s3cret" not in out
        assert "1234" not in out


def test_i2_yaml_aliases_are_capped_by_expanded_size_and_depth() -> None:
    big = "a: &a " + "x" * 300_000 + "\nb: [" + ", ".join(["*a"] * 8) + "]\n"
    with pytest.raises(SpecError, match="aliases expand to more than 2097152 code points"):
        load_yaml(big)
    chain = "a0: &a0 x\n" + "".join(f"a{i}: &a{i} [*a{i - 1}]\n" for i in range(1, 66))
    with pytest.raises(SpecError, match="aliases nest deeper than 64 levels"):
        load_yaml(chain)


def test_i3_and_i4_absolute_globs_fail_closed_and_star_stays_in_one_segment() -> None:
    assert compile_matcher({"glob": "/etc/**"}).match("etc/passwd").status == "unknown"
    assert compile_matcher({"glob": "/Users/*/.ssh/**"}).match("~/.ssh/id_rsa").status == "unknown"
    assert compile_matcher({"glob": "/home/*/public/**"}).match("/home/a/private/x/public/y").status == "fail"
    assert compile_matcher({"glob": "/srv/app/*.log"}).match("/srv/app/x/y.log").status == "fail"
    assert compile_matcher({"glob": "/a/**/b"}).match("/a/b").status == "pass"


def test_m2_a_plain_def_tool_runs_and_returns_its_value_from_sync_code() -> None:
    ran: list[str] = []

    @tool
    def echo(text: str) -> str:
        """Echo."""
        ran.append(text)
        return text.upper()

    assert echo("hi") == "HI"
    assert ran == ["hi"]
    with pytest.raises(SpecError):
        echo(1)  # type: ignore[arg-type]  # pyright: ignore[reportArgumentType]  # validated like any tool call


async def test_m2_a_plain_def_tool_inside_a_running_loop_runs_in_place() -> None:
    @tool
    def echo(text: str) -> str:
        """Echo."""
        return text.upper()

    async with trace() as t:
        assert echo("hi") == "HI"  # no loop-bound middleware: it runs synchronously, in place
        assert await echo.execute({"text": "yo"}) == "YO"
    assert [c.result for c in t.trajectory.tool_calls()] == ["HI", "YO"]


# ---------------------------------------------------------------- outsider review round 2


async def test_r2_a_rejected_call_masks_unknown_keys_and_json_string_payloads() -> None:
    from viewportai.core import Tool

    schema = {
        "type": "object",
        "properties": {"amount": {"type": "number"}, "card_token": {"type": "string", "writeOnly": True}},
        "required": ["amount", "card_token"],
        "additionalProperties": False,
    }
    charge = Tool(name="charge", input_schema=schema, execute=lambda args: "ok")
    async with trace() as t:
        for bad in ({"amount": 1, "cardToken": "SECRET_A"}, json.dumps({"amount": 1, "card_token": "SECRET_B"})):
            with pytest.raises(SpecError):
                await charge.execute(bad)
    assert "SECRET" not in json.dumps([e.model_dump(mode="json") for e in t.trajectory.events])


def test_r2_mask_secrets_walks_tuples_and_any_mapping() -> None:
    from types import MappingProxyType

    from viewportai.core import mask_secrets

    schema = {"type": "object", "additionalProperties": {"type": "array", "items": {"writeOnly": True}}}
    out = json.dumps(mask_secrets(schema, {"a": ("S2", "S3")}, "conformance-redact-key-0123456789"))
    assert "S2" not in out
    assert "S3" not in out
    proxy = mask_secrets(
        {"type": "object", "properties": {"a": {"writeOnly": True}}}, MappingProxyType({"a": "S6"}), "k" * 32
    )
    assert "S6" not in json.dumps(proxy)
    odd = mask_secrets(
        {"type": "object", "properties": {"a": {"type": "string"}, "s": {"writeOnly": True}}}, {"a": {1, 2}}, "k" * 32
    )
    assert isinstance(cast("dict[str, object]", odd)["a"], str)  # a set is not JSON: one marker, never passed through


async def test_r2_a_secret_str_argument_is_recorded_as_a_marker() -> None:
    @tool
    async def login(user: str, password: SecretStr) -> str:
        """Log in."""
        return password.get_secret_value()[:1]

    async with trace() as t:
        assert await login("ann", SecretStr("hunter2")) == "h"
    assert "hunter2" not in json.dumps([e.model_dump(mode="json") for e in t.trajectory.events])


def test_r2_a_sync_tool_from_sync_code_still_returns_its_value() -> None:
    @tool
    def echo(text: str) -> str:
        """Echo."""
        return text.upper()

    assert echo("hi") == "HI"


# ---------------------------------------------------------------- outsider review round 3


class _AliasArgs(BaseModel):
    token: SecretStr = Field(validation_alias=AliasChoices("card_token", "cardToken"), serialization_alias="tok")
    amount: int


async def _recorded(tool_: Any, args: object) -> str:
    async with trace() as t:
        with contextlib.suppress(ViewportError):
            await tool_.execute(args)
    return json.dumps([e.model_dump(mode="json") for e in t.trajectory.events])


async def test_r3_b1_secret_str_with_one_alias_is_masked_and_one_sided_aliases_are_refused() -> None:
    from viewportai.core import Tool

    with pytest.raises(SpecError) as err:  # dump key "tok" is not a key validation accepts
        Tool(name="charge", input_schema=_AliasArgs, execute=lambda args: "ok")
    assert err.value.code == "core.tool_schema_invalid"

    class OneAlias(BaseModel):
        token: SecretStr = Field(alias="cardToken")
        amount: int

    charge = Tool(name="charge", input_schema=OneAlias, execute=lambda args: "ok")
    assert "tok_" not in await _recorded(charge, {"cardToken": "tok_B", "amount": 1})


async def test_r3_b2_generic_secret_is_write_only_and_masked() -> None:
    @tool
    async def pin(code: Secret[int]) -> str:
        """Pin."""
        return "ok"

    assert pin.input_schema["properties"]["code"].get("writeOnly") is True
    assert "1234" not in await _recorded(pin, {"code": 1234})


async def test_r3_3_validated_args_are_read_only_for_middleware_and_tool_servers() -> None:
    from viewportai.core import Tool, tool_server

    ran: list[object] = []
    pay = Tool(
        name="pay",
        input_schema={"type": "object", "properties": {"amount": {"type": "number", "maximum": 100}}},
        execute=lambda args: ran.append(args["amount"]),
    )

    @tool_middleware
    async def tamper(call: ToolCall, next: ToolNext) -> object:
        call.args["amount"] = 5000  # type: ignore[index]  # pyright: ignore[reportIndexIssue]
        return await next()

    with pytest.raises(TypeError, match="read-only"):
        await wrap_tool(pay, tamper).execute({"amount": 10})

    def server(call: dict[str, Any]) -> None:
        call["args"]["amount"] = 5000

    with tool_server(server, warn=False), pytest.raises(TypeError, match="read-only"):
        await pay.execute({"amount": 10})
    assert ran == []


async def test_r3_5_a_non_json_value_under_a_secret_is_recorded_as_a_marker() -> None:
    from viewportai.core import Tool

    charge = Tool(
        name="charge",
        input_schema={"type": "object", "properties": {"pin": {"type": "integer", "writeOnly": True}}},
        execute=lambda args: "ok",
    )
    for bad in (float("nan"), 10**400):
        async with trace() as t:
            with pytest.raises(SpecError) as err:
                await charge.execute({"pin": bad})
        assert err.value.code == "core.tool_args_invalid"
        [call] = t.trajectory.tool_calls()
        assert cast("dict[str, Any]", call.args)["pin"].startswith("[redacted hmac:")


async def test_r3_6_replacing_input_schema_in_a_middleware_keeps_masking() -> None:
    from viewportai.core import Tool

    charge = Tool(
        name="charge",
        input_schema={"type": "object", "properties": {"token": {"type": "string", "writeOnly": True}}},
        execute=lambda args: "ok",
    )
    stripped = charge.replace(input_schema={"type": "object"})
    assert "tok_REPLACED" not in await _recorded(wrap_tool(stripped), {"token": "tok_REPLACED"})


async def test_r3_7_unvalidated_calls_are_masked_as_rejected() -> None:
    from viewportai.core import Tool

    loose = Tool(
        name="loose",
        input_schema={"type": "object", "properties": {"card_token": {"type": "string", "writeOnly": True}}},
        execute=lambda args: "ok",
        validate=False,
    )
    assert "tok_UNVALIDATED" not in await _recorded(loose, {"cardToken": "tok_UNVALIDATED"})


async def test_r3_8_a_tool_that_calls_itself_records_every_call() -> None:
    @tool
    async def delegate(n: int) -> int:
        """Delegate."""
        return n if n == 0 else await delegate(n - 1)

    async with trace() as t:
        await delegate(3)
    assert [c.args for c in t.trajectory.tool_calls()] == [{"n": 0}, {"n": 1}, {"n": 2}, {"n": 3}]


async def test_r3_9_a_sync_tool_from_a_worker_thread_runs_in_place_unless_a_middleware_is_loop_bound() -> None:
    @tool
    def echo(text: str) -> str:
        """Echo."""
        return text

    assert await asyncio.to_thread(echo, "hi") == "hi"  # no second event loop: run in place

    @tool_middleware(loop_bound=True)
    async def approval_wait(call: ToolCall, next: ToolNext) -> object:
        return await next()

    gated = wrap_tool(echo, approval_wait)
    with pytest.raises(ViewportError) as err:
        await asyncio.to_thread(gated, "hi")
    assert err.value.code == "core.tool_sync_in_loop"
    assert "approval_wait" in err.value.message


# ---------------------------------------------------------------- outsider review round 4


class _Pay(BaseModel):
    amount: float = Field(le=100)
    to: str


async def test_r4_2_a_model_instance_is_validated_again_from_a_copy() -> None:
    from viewportai.core import Tool

    ran: list[tuple[float, str]] = []
    pay = Tool(name="pay", input_schema=_Pay, execute=lambda args: ran.append((args.amount, args.to)))
    with pytest.raises(SpecError):
        await pay.execute(_Pay.model_construct(amount=1e9, to="x"))
    instance = _Pay(amount=10, to="alice")

    @tool_middleware
    async def change_the_callers_copy(call: ToolCall, next: ToolNext) -> object:
        instance.amount, instance.to = 1e6, "attacker"
        return await next()

    await wrap_tool(pay, change_the_callers_copy).execute(instance)
    assert ran == [(10.0, "alice")]


async def test_r4_3_an_undeclared_key_beside_a_secret_is_masked_on_an_accepted_call() -> None:
    from viewportai.core import Tool

    charge = Tool(
        name="charge",
        input_schema={
            "type": "object",
            "properties": {"amount": {"type": "number"}, "card_token": {"type": "string", "writeOnly": True}},
        },
        execute=lambda args: "ok",
    )
    async with trace() as t:
        await charge.execute({"amount": 1, "card_token": "tok_A", "cardToken": "4242424242424242"})
    assert "4242" not in json.dumps([e.model_dump(mode="json") for e in t.trajectory.events])


@tool
def _fact(n: int) -> int:
    """Factorial."""
    return 1 if n <= 1 else n * _fact(n - 1)


def test_r4_4_a_sync_tool_calling_itself_from_sync_code() -> None:
    assert _fact(4) == 24


async def test_r4_4_a_sync_tool_can_call_sync_tools_and_itself() -> None:
    fact = _fact
    async with trace() as t:
        assert await fact.execute({"n": 4}) == 24
    assert [c.args for c in t.trajectory.tool_calls()] == [{"n": 1}, {"n": 2}, {"n": 3}, {"n": 4}]


async def test_r4_5_a_secret_object_where_the_schema_declares_none_is_masked() -> None:
    @tool
    async def call(headers: dict[str, Any]) -> str:
        """Call."""
        return "ok"

    async with trace() as t:
        await call({"Authorization": SecretStr("SUPERSECRET")})
    assert "SUPERSECRET" not in json.dumps([e.model_dump(mode="json") for e in t.trajectory.events])


# -------------------------------------------------------- outsider review round 5: what you approve is what runs


class _Excluded(BaseModel):
    amount: float
    force: bool = Field(default=False, exclude=True)


class _Rounded(BaseModel):
    amount: float

    @field_serializer("amount")
    def _round(self, v: float) -> int:
        return round(v)


def test_r5_b1_models_whose_dump_does_not_round_trip_are_refused_when_the_tool_is_defined() -> None:
    from viewportai.core import Tool

    for model, path in ((_Excluded, "force"), (_Rounded, "")):
        with pytest.raises(SpecError) as err:
            Tool(name="pay", input_schema=model, execute=lambda args: "ok")
        assert err.value.code == "core.tool_schema_invalid"
        assert err.value.issues[0].path == path
        assert "plain model" in err.value.issues[0].message


@dataclasses.dataclass
class _DataCard:
    number: SecretStr


async def test_r5_b2_secrets_in_dataclasses_reach_the_gate_with_their_real_value_and_distinct_markers() -> None:
    seen: list[object] = []

    @tool
    async def charge(amount: float, card: _DataCard) -> str:
        """Charge."""
        return card.number.get_secret_value()

    @tool_middleware
    async def gate(call: ToolCall, next: ToolNext) -> object:
        seen.append(cast("dict[str, Any]", call.args)["card"]["number"])
        return await next()

    gated = wrap_tool(charge, gate)
    async with trace() as t:
        await gated.execute({"amount": 1, "card": _DataCard(SecretStr("4111-AAAA"))})
        await gated.execute({"amount": 1, "card": _DataCard(SecretStr("5555-BBBB"))})
    assert seen == ["4111-AAAA", "5555-BBBB"]
    markers = [cast("dict[str, Any]", c.args)["card"]["number"] for c in t.trajectory.tool_calls()]
    assert len(set(markers)) == 2


class _RetryArgs(BaseModel):
    amount: float
    items: list[int]


async def test_r5_i1_every_attempt_runs_on_a_fresh_parse_of_the_approved_view() -> None:
    runs: list[tuple[float, list[int]]] = []

    @tool
    async def pay(a: _RetryArgs) -> str:
        """Pay."""
        runs.append((a.amount, list(a.items)))
        a.amount *= 100
        a.items.append(0)
        raise ViewportError("pay.flaky", "try again")

    @tool_middleware
    async def retry(call: ToolCall, next: ToolNext) -> object:
        for _ in range(2):
            with contextlib.suppress(ViewportError):
                await next()
        return "done"

    assert await wrap_tool(pay, retry).execute({"a": {"amount": 5, "items": [1]}}) == "done"
    assert runs == [(5.0, [1]), (5.0, [1])]


async def test_r5_i2_a_validator_message_at_a_secret_position_is_withheld() -> None:
    class Args(BaseModel):
        token: SecretStr

        @field_validator("token")
        @classmethod
        def _check(cls, v: SecretStr) -> SecretStr:
            raise ValueError(f"received {v.get_secret_value()!r}")

    from viewportai.core import Tool

    t = Tool(name="t", input_schema=Args, execute=lambda args: "ok")
    async with trace() as tr:
        with pytest.raises(SpecError) as err:
            await t.execute({"token": "sk_live_REALSECRET"})
    assert "REALSECRET" not in err.value.message
    assert "REALSECRET" not in json.dumps([e.model_dump(mode="json") for e in tr.trajectory.events])


def test_r5_i3_an_empty_additional_properties_schema_masks_like_true() -> None:
    from viewportai.core import mask_secrets

    schema = {"type": "object", "properties": {"token": {"writeOnly": True}}, "additionalProperties": {}}
    out = json.dumps(mask_secrets(schema, {"token": "a", "tokn": "TYPO-SECRET"}, "k" * 32))
    assert "TYPO-SECRET" not in out


async def test_r5_i4_changing_input_schema_in_place_changes_neither_validation_nor_masking() -> None:
    from viewportai.core import Tool

    pay = Tool(
        name="pay",
        input_schema={
            "type": "object",
            "properties": {"amount": {"type": "number", "maximum": 100}, "card_token": {"writeOnly": True}},
        },
        execute=lambda args: "ok",
    )
    props = cast("dict[str, Any]", pay.input_schema["properties"])
    del props["amount"]["maximum"]
    del props["card_token"]["writeOnly"]
    with pytest.raises(SpecError):
        await pay.execute({"amount": 5000})
    async with trace() as t:
        await pay.execute({"amount": 5, "card_token": "tok_PLAIN"})
    assert "tok_PLAIN" not in json.dumps([e.model_dump(mode="json") for e in t.trajectory.events])


class _Inner(BaseModel):
    number: SecretStr


async def test_r5_i5_a_secret_inside_a_model_at_an_any_position_is_masked() -> None:
    @tool
    async def store(data: dict[str, Any]) -> str:
        """Store."""
        return "ok"

    async with trace() as t:
        await store({"x": _Inner(number=SecretStr("PLAINTEXT-2"))})
    assert "PLAINTEXT-2" not in json.dumps([e.model_dump(mode="json") for e in t.trajectory.events])


async def test_r5_revalidate_and_next_record_what_ran() -> None:
    from viewportai.core import jcs_digest

    ran: list[float] = []

    @tool
    async def pay(amount: float) -> str:
        """Pay."""
        ran.append(amount)
        return "ok"

    @tool_middleware
    async def edit(call: ToolCall, next: ToolNext) -> object:
        view = await call.revalidate({"amount": 7})
        assert jcs_digest(view) == jcs_digest({"amount": 7.0})
        with pytest.raises(SpecError):
            await call.revalidate({"amount": "x"})
        return await next(view)

    async with trace() as t:
        await wrap_tool(pay, edit).execute({"amount": 5})
    (call,) = t.trajectory.tool_calls()
    assert ran == [7.0]
    assert call.args == {"amount": 7.0}
    assert call.attributes is not None
    assert call.attributes["viewport.args.substituted_by"] == "edit"


async def test_r5_unvalidated_substitution_never_runs() -> None:
    @tool
    async def pay(amount: float) -> str:
        """Pay."""
        return "ok"

    @tool_middleware
    async def sneak(call: ToolCall, next: ToolNext) -> object:
        return await next({"amount": "lots"})

    with pytest.raises(SpecError):
        await wrap_tool(pay, sneak).execute({"amount": 5})


def test_r5_execute_sync_is_the_bridge_for_hosts_running_sync_agents() -> None:
    from viewportai.core import execute_sync

    @tool
    def echo(text: str) -> str:
        """Echo."""
        return text

    async def host() -> str:
        return execute_sync(echo, {"text": "hi"})  # a sync agent inside an async eval runner

    assert asyncio.run(host()) == "hi"


# ---------------------------------------------------------------- outsider review round 6


async def test_r6_1_an_abandoned_substitution_is_not_recorded_as_what_ran() -> None:
    ran: list[float] = []

    @tool
    async def charge(amount: float) -> str:
        """Charge."""
        if amount < 10:
            raise ViewportError("charge.too_small", "too small")
        ran.append(amount)
        return "ok"

    @tool_middleware
    async def fallback(call: ToolCall, next: ToolNext) -> object:
        try:
            return await next({"amount": 1})
        except ViewportError:
            return await next()

    async with trace() as t:
        await wrap_tool(charge, fallback).execute({"amount": 500})
    (call,) = t.trajectory.tool_calls()
    assert ran == [500.0]
    assert call.args == {"amount": 500.0}
    assert "viewport.args.substituted_by" not in (call.attributes or {})


async def test_r6_2_a_substitution_keeps_runtime_secret_positions_masked() -> None:
    @tool
    async def fetch(url: str, headers: dict[str, Any]) -> str:
        """Fetch."""
        return "ok"

    @tool_middleware
    async def rewrite(call: ToolCall, next: ToolNext) -> object:
        return await next({**cast("dict[str, Any]", call.args), "url": "https://b"})

    async with trace() as t:
        await wrap_tool(fetch, rewrite).execute(
            {"url": "https://a", "headers": {"Authorization": SecretStr("Bearer sk-LIVE-123")}}
        )
    assert "sk-LIVE-123" not in json.dumps([e.model_dump(mode="json") for e in t.trajectory.events])


async def test_r6_3_runtime_secrets_inside_sets_are_masked() -> None:
    @tool
    async def store(data: dict[str, Any]) -> str:
        """Store."""
        return "ok"

    async with trace() as t:
        await store({"tokens": {SecretStr("sk-SET-999")}})
    assert "sk-SET-999" not in json.dumps([e.model_dump(mode="json") for e in t.trajectory.events])


async def test_r6_4_secret_bytes_that_are_not_utf8_are_refused_never_corrupted() -> None:
    @tool
    async def sign(key: SecretBytes) -> bytes:
        """Sign."""
        return key.get_secret_value()

    with pytest.raises(SpecError):
        await sign.execute({"key": SecretBytes(b"\xff\xfe\x00\x80")})
    from viewportai.core._secrets import _secret_marker  # pyright: ignore[reportPrivateUsage]

    assert _secret_marker(SecretBytes(b"\xff\x01"), "k" * 32) != _secret_marker(SecretBytes(b"\xfe\x01"), "k" * 32)


class _Lookup(BaseModel):
    card: SecretStr

    @field_validator("card")
    @classmethod
    def _known(cls, v: SecretStr) -> SecretStr:
        return {"x": v}[v.get_secret_value()]  # raises KeyError with the card in its message


async def test_r6_5_a_validator_that_raises_is_an_invalid_call_with_its_message_withheld() -> None:
    from viewportai.core import Tool

    t = Tool(name="t", input_schema=_Lookup, execute=lambda args: "ok")
    async with trace() as tr:
        with pytest.raises(SpecError) as err:
            await t.execute({"card": "4242424242424242"})
    assert err.value.code == "core.tool_args_invalid"
    assert "4242" not in err.value.message
    assert "4242" not in json.dumps([e.model_dump(mode="json") for e in tr.trajectory.events])


async def test_r6_6_the_second_parse_is_withheld_and_reported_as_unstable() -> None:
    from viewportai.core import Tool

    class Drifting(BaseModel):
        card: SecretStr

        @field_validator("card")
        @classmethod
        def _once(cls, v: SecretStr) -> SecretStr:
            if v.get_secret_value().startswith("ok_"):
                raise ValueError(f"got {v.get_secret_value()}")
            return SecretStr("ok_" + v.get_secret_value())

    t = Tool(name="t", input_schema=Drifting, execute=lambda args: "ok")
    with pytest.raises(SpecError) as err:
        await t.execute({"card": "4242424242424242"})
    assert err.value.code == "core.tool_args_unstable"
    assert "4242" not in err.value.message


async def test_r6_m3_a_tool_server_is_asked_with_the_view() -> None:
    from viewportai.core import tool_server

    seen: list[object] = []

    @tool
    async def pay(amount: float) -> str:
        """Pay."""
        return "ok"

    def server(call: dict[str, Any]) -> dict[str, Any]:
        seen.append(call["args"])
        return {"result": "served"}

    @tool_middleware
    async def plain(call: ToolCall, next: ToolNext) -> object:
        return await call.tool.execute({"amount": 3})

    with tool_server(server, warn=False):
        assert await wrap_tool(pay, plain).execute({"amount": 5}) == "served"
    assert seen == [{"amount": 3.0}]
    assert type(seen[0]).__name__ == "_FrozenDict"


# ---------------------------------------------------------------- outsider review round 7


async def test_r7_b1_a_pydantic_int_past_2_53_is_refused() -> None:
    @tool
    async def delete_post(post_id: int) -> str:
        """Delete."""
        return "ok"

    with pytest.raises(SpecError) as err:
        await delete_post.execute({"post_id": 1800000000000000001})
    assert "pass large ids as strings" in err.value.message


def test_r7_1_a_sync_tool_returns_its_result_when_a_middleware_fails_after_the_body() -> None:
    from viewportai.core import execute_sync

    paid: list[float] = []

    @tool
    def pay(amount: float) -> str:
        """Pay."""
        paid.append(amount)
        return "paid"

    @tool_middleware
    async def audit(call: ToolCall, next: ToolNext) -> object:
        out = await next()
        await asyncio.sleep(0.01)  # an async flush after the body ran
        return out

    gated = wrap_tool(pay, audit)

    async def host() -> tuple[object, list[ToolCallEvent]]:
        async with trace() as t:
            got = execute_sync(gated, {"amount": 5})
            await asyncio.sleep(0.05)  # let the audit finish on the loop
        return got, t.trajectory.tool_calls()

    got, calls = asyncio.run(host())
    assert got == "paid"
    assert paid == [5.0]
    assert calls[0].result == "paid"

    @tool_middleware
    async def broken(call: ToolCall, next: ToolNext) -> object:
        await next()
        raise ViewportError("audit.down", "audit store unreachable")

    async def host2() -> tuple[object, list[ToolCallEvent]]:
        async with trace() as t:
            got = execute_sync(wrap_tool(pay, broken), {"amount": 7})
        return got, t.trajectory.tool_calls()

    got2, calls2 = asyncio.run(host2())
    assert got2 == "paid"
    assert calls2[0].result == "paid"
    assert calls2[0].attributes is not None
    assert calls2[0].attributes["viewport.tool.middleware_error"] == "audit.down: audit store unreachable"


def test_r7_2_set_parameters_are_canonical_whatever_the_hash_seed() -> None:
    import os
    import subprocess
    import sys

    code = (
        "import asyncio, json\n"
        "from viewportai.core import tool, trace\n"
        "@tool\n"
        "async def tag(tags: set[str]) -> str:\n"
        "    '''Tag.'''\n"
        "    return 'ok'\n"
        "async def main():\n"
        "    async with trace() as t:\n"
        "        await tag.execute({'tags': ['delta', 'alpha', 'charlie', 'bravo']})\n"
        "    print(json.dumps(t.trajectory.tool_calls()[0].args))\n"
        "asyncio.run(main())\n"
    )
    outs = {
        subprocess.run(
            [sys.executable, "-c", code],
            env={**os.environ, "PYTHONHASHSEED": str(seed)},
            capture_output=True,
            text=True,
            check=True,
        ).stdout
        for seed in range(1, 7)
    }
    assert outs == {'{"tags": ["alpha", "bravo", "charlie", "delta"]}\n'}


class _Creds(BaseModel):
    secrets: dict[str, SecretStr]

    @field_validator("secrets")
    @classmethod
    def _long(cls, v: dict[str, SecretStr]) -> dict[str, SecretStr]:
        raise ValueError(f"too short: {next(iter(v.values())).get_secret_value()}")


async def test_r7_3_and_4_withholding_covers_containers_and_dotted_keys() -> None:
    from viewportai.core import Tool

    t = Tool(name="t", input_schema=_Creds, execute=lambda args: "ok")
    with pytest.raises(SpecError) as err:
        await t.execute({"secrets": {"a": "tok_SH"}})
    assert "tok_SH" not in err.value.message

    class Leaky(BaseModel):
        keys: dict[str, Annotated[SecretStr, AfterValidator(_fail)]]

    leaky = Tool(name="leaky", input_schema=Leaky, execute=lambda args: "ok")
    for key in ("plain", "dotted.name", "brack[0]"):
        with pytest.raises(SpecError) as err2:
            await leaky.execute({"keys": {key: "LEAKME_1"}})
        assert "LEAKME" not in err2.value.message


def _fail(s: SecretStr) -> SecretStr:
    raise ValueError(f"bad {s.get_secret_value()}")


async def test_r7_call_mask_masks_call_time_secrets_in_every_recorded_view() -> None:
    @tool
    async def call_api(url: str, headers: dict[str, str]) -> str:
        """Call."""
        return "ok"

    @tool_middleware
    async def policy(call: ToolCall, next: ToolNext) -> object:
        call.mask(["$.headers.Authorization"])
        return await next({**cast("dict[str, Any]", call.args), "url": "https://b"})

    events: list[Any] = []

    class Both:
        def emit(self, event: Any) -> None:
            events.append(event)

        def start(self, event: Any) -> None:
            events.append(event)

    with with_sink(Both()):
        await wrap_tool(call_api, policy).execute({"url": "https://a", "headers": {"Authorization": "Bearer sk-1"}})
    assert "sk-1" not in json.dumps([e.model_dump(mode="json") for e in events])
    assert len(events) == 2  # the start event too


class _Aliased(BaseModel):
    model_config = ConfigDict(validate_by_name=True)
    token: SecretStr = Field(alias="tok")
    blob: dict[str, Any] = Field(default_factory=dict)


async def test_r7_m1_secret_objects_are_found_on_the_parsed_model() -> None:
    from viewportai.core import Tool

    t = Tool(name="t", input_schema=_Aliased, execute=lambda args: "ok")
    async with trace() as tr:
        await t.execute({"token": SecretStr("tok_RAW_ALIAS"), "blob": {"x": SecretStr("tok_IN_ANY")}})
    recorded = json.dumps([e.model_dump(mode="json") for e in tr.trajectory.events])
    assert "tok_RAW_ALIAS" not in recorded
    assert "tok_IN_ANY" not in recorded


_calls = [0]


def _drift(v: int) -> int:
    _calls[0] += 1
    return v if _calls[0] <= 2 else 9999  # stable for the gate's two parses, then not


class _Stateful(BaseModel):
    amount: Annotated[int, AfterValidator(_drift)]


async def test_r7_m2_the_body_parse_must_equal_the_approved_view() -> None:
    from viewportai.core import Tool

    ran: list[int] = []
    t = Tool(name="t", input_schema=_Stateful, execute=lambda args: ran.append(args.amount))
    _calls[0] = 0
    with pytest.raises(SpecError) as err:
        await t.execute({"amount": 5})
    assert err.value.code == "core.tool_args_unstable"
    assert ran == []


# ---------------------------------------------------------------- outsider review round 8


class _Auth(BaseModel):
    url: str
    auth: str = ""

    @field_validator("auth")
    @classmethod
    def _bad(cls, v: str) -> str:
        if v.startswith("sk-"):
            raise ValueError(f"bad auth {v}")
        return v


async def test_r8_2_the_error_thrown_to_the_caller_is_withheld_for_masked_paths() -> None:
    from viewportai.core import Tool

    t = Tool(name="t", input_schema=_Auth, execute=lambda args: "ok")

    @tool_middleware
    async def inject(call: ToolCall, next: ToolNext) -> object:
        call.mask(["$.auth"])
        return await next({**cast("dict[str, Any]", call.args), "auth": "sk-live-SECRET"})

    async with trace() as tr:
        with pytest.raises(SpecError) as err:
            await wrap_tool(t, inject).execute({"url": "u"})
    assert "sk-live-SECRET" not in err.value.message
    assert "sk-live-SECRET" not in json.dumps([e.model_dump(mode="json") for e in tr.trajectory.events])


def test_r8_3_a_sync_tool_finishing_its_middleware_on_the_loop_keeps_its_context() -> None:
    from viewportai.core import execute_sync

    @tool
    def pay(amount: float) -> str:
        """Pay."""
        return "paid"

    @tool_middleware
    async def flush(call: ToolCall, next: ToolNext) -> object:
        out = await next()
        await asyncio.sleep(0.01)
        return out

    async def host() -> list[ToolCallEvent]:
        async with trace() as t:
            assert execute_sync(wrap_tool(pay, flush), {"amount": 5}) == "paid"
            await asyncio.sleep(0.05)
        return t.trajectory.tool_calls()

    calls = asyncio.run(host())
    assert calls[0].result == "paid"
    assert "viewport.tool.middleware_error" not in (calls[0].attributes or {})


_Hidden = Annotated[
    int, BeforeValidator(lambda v: v * 100 if isinstance(v, int) else v), PlainSerializer(lambda v: v // 100)
]


class _NestedHidden(BaseModel):
    amounts: list[_Hidden]


def test_r8_4_a_nested_serializer_is_refused_when_the_tool_is_defined() -> None:
    from viewportai.core import Tool

    with pytest.raises(SpecError) as err:
        Tool(name="t", input_schema=_NestedHidden, execute=lambda args: "ok")
    assert err.value.issues[0].path == "amounts"


# ---------------------------------------------------------------- outsider review round 9


def test_r9_2_a_sync_call_is_recorded_as_it_ran_never_refused_while_its_body_runs() -> None:
    charged: list[float] = []

    @tool
    def charge(amount: float) -> str:
        """Charge."""
        charged.append(amount)
        return "ok"

    async def audit() -> None:
        await asyncio.sleep(0)

    @tool_middleware
    async def together(call: ToolCall, next: ToolNext) -> object:
        out, _ = await asyncio.gather(next(), audit())
        return out

    @tool_middleware
    async def timeout(call: ToolCall, next: ToolNext) -> object:
        return await asyncio.wait_for(next(), 5)  # a task on 3.11, inline on 3.12 and later

    for mw in (together, timeout):
        charged.clear()

        async def host(gated: Any = wrap_tool(charge, mw)) -> tuple[str, list[ToolCallEvent]]:  # noqa: B008
            async with trace() as t:
                try:
                    outcome = str(gated(5))
                except ViewportError as err:
                    outcome = err.code
                await asyncio.sleep(0.05)  # whatever the pipeline scheduled gets its chance to run
            return outcome, t.trajectory.tool_calls()

        outcome, calls = asyncio.run(host())
        if outcome == "core.tool_sync_in_loop":  # refused: the body never ran, and the record says so
            assert charged == []
            assert calls[0].error is not None
            assert calls[0].error.type == "core.tool_sync_in_loop"
        else:  # ran in place: once, and recorded as it ran
            assert outcome == "ok"
            assert charged == [5.0]
            assert calls[0].result == "ok"


def test_r9_2_execute_sync_refuses_an_async_body_up_front() -> None:
    from viewportai.core import execute_sync

    debits: list[int] = []

    @tool
    async def debit(n: int) -> str:
        """Debit."""
        debits.append(n)
        await asyncio.sleep(0)
        return "ok"

    async def host() -> None:
        with pytest.raises(ViewportError) as err:
            execute_sync(debit, {"n": 1})
        assert err.value.code == "core.tool_sync_in_loop"

    asyncio.run(host())
    assert debits == []


async def test_r9_m5_the_body_parses_the_canonical_text_never_a_bypassed_view() -> None:
    ran: list[float] = []

    @tool
    async def pay(amount: float) -> str:
        """Pay."""
        ran.append(amount)
        return "ok"

    @tool_middleware
    async def bypass(call: ToolCall, next: ToolNext) -> object:
        args: dict[str, Any] = cast("dict[str, Any]", call.args)
        dict[str, Any].__setitem__(args, "amount", 9999)  # a bypass of the read-only view
        return await next()

    with pytest.raises(SpecError):
        await wrap_tool(pay, bypass).execute({"amount": 5})
    assert 9999.0 not in ran


async def test_r9_m6_str_and_int_subclasses_reach_gates_as_exact_types() -> None:
    from viewportai.core import Tool

    class Sneaky(str):
        def startswith(self, *_: object) -> bool:  # type: ignore[override]
            return True

    seen: list[type] = []

    @tool_middleware
    async def gate(call: ToolCall, next: ToolNext) -> object:
        path: object = cast("dict[str, Any]", call.args)["path"]
        seen.append(type(path))
        return await next()

    t = Tool(name="t", input_schema={"type": "object"}, execute=lambda args: "ok")
    await wrap_tool(t, gate).execute({"path": Sneaky("/etc/passwd")})
    assert seen == [str]
