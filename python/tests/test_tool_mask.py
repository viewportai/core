"""call.mask vectors (spec/conformance/tool-args/mask.json), shared with ts/test/tool-mask.test.ts."""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any

import pytest

from viewportai.core import Tool, ToolCall, ToolNext, tool_middleware, with_sink, wrap_tool

_V: Any = json.loads(
    (Path(__file__).resolve().parents[2] / "spec" / "conformance" / "tool-args" / "mask.json").read_text()
)


@pytest.mark.parametrize("case", _V["cases"], ids=[c["name"] for c in _V["cases"]])
async def test_mask(case: dict[str, Any], monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("VIEWPORT_REDACT_KEY", _V["key"])
    t = Tool(name="t", input_schema={"type": "object"}, execute=lambda args: "ok")

    @tool_middleware
    async def m(call: ToolCall, next: ToolNext) -> object:
        if case.get("late"):
            out = await next()
            call.mask(case["mask"])
            return out
        call.mask(case["mask"])
        return await (next(case["substitute"]) if "substitute" in case else next())

    finals: list[Any] = []
    starts: list[Any] = []

    class Sink:
        def emit(self, event: Any) -> None:
            finals.append(event)

        def start(self, event: Any) -> None:
            starts.append(event)

    code: str | None = None
    with with_sink(Sink()):
        try:
            await wrap_tool(t, m).execute(case["args"])
        except Exception as err:
            code = getattr(err, "code", None)
    if "code" in case:
        assert code == case["code"]
        return
    assert finals[0].args == case["expect"]
    assert starts[0].args == case["expect_start"]
