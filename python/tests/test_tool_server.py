"""Tool server vectors (spec/conformance/tool-server/serve.json), shared with ts/test/tool-server.test.ts."""

from __future__ import annotations

import contextlib
import json
from pathlib import Path
from typing import Any

import pytest

from viewportai.core import Tool, ToolCall, ToolNext, ViewportError, tool_middleware, tool_server, wrap_tool
from viewportai.core._generated import Event, ToolCallEvent
from viewportai.core._sink import with_sink

_V: Any = json.loads(
    (Path(__file__).resolve().parents[2] / "spec" / "conformance" / "tool-server" / "serve.json").read_text()
)


@pytest.mark.parametrize("case", _V["cases"], ids=[c["name"] for c in _V["cases"]])
async def test_serve(case: dict[str, Any]) -> None:
    lookup = Tool(name="lookup", input_schema=_V["input_schema"], execute=lambda args: case["executes"])
    asked = [False] * len(case["servers"])

    def server(i: int) -> Any:
        def answer(call: dict[str, Any]) -> object:
            asked[i] = True
            assert call == {"tool_name": "lookup", "args": case["args"]}
            return case["servers"][i]

        return answer

    @tool_middleware
    async def gate(call: ToolCall, next: ToolNext) -> object:
        if case.get("gate") == "deny":
            raise ViewportError("hitl.denied", "denied")
        return await next()

    events: list[Event] = []
    with contextlib.ExitStack() as stack:
        stack.enter_context(with_sink(events.append))
        for i in range(len(case["servers"])):
            stack.enter_context(tool_server(server(i)))
        with contextlib.suppress(ViewportError):
            await wrap_tool(gate(lookup)).execute(case["args"])
    final = [e for e in events if isinstance(e, ToolCallEvent)]
    assert len(final) == 1
    got = final[0].model_dump(mode="json", exclude_none=True)
    for k in ("id", "started_at", "latency_ms", "parent_id"):
        got.pop(k, None)
    assert got == case["expect"]
    assert asked == case["asked"]


def test_warns_once_outside_a_test_runner(monkeypatch: pytest.MonkeyPatch) -> None:
    import warnings

    from viewportai.core import _tool  # pyright: ignore[reportPrivateUsage]

    monkeypatch.setattr(_tool, "_under_test", lambda: False)
    monkeypatch.setattr(_tool, "_warned_server", False)
    with warnings.catch_warnings(record=True) as caught:
        warnings.simplefilter("always")
        with tool_server(lambda call: None, warn=False):
            pass
        with tool_server(lambda call: None), tool_server(lambda call: None):
            pass
    assert [str(w.message) for w in caught] == [
        "viewport: a tool server is answering tool calls instead of running the tools (tool_server)"
    ]
