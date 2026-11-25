"""Regression tests for the first adversarial review of core (each named for its finding)."""

from __future__ import annotations

import logging
import threading
from typing import Any

import pytest

from viewportai.core import (
    AgentEvent,
    Event,
    SpecError,
    ToolCall,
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


# ---------------------------------------------------------------- review round 2 (TS parity pass)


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
