"""What a tool_call records (spec/conformance/tool-args/record.json), shared with ts/test/tool-record.test.ts."""

from __future__ import annotations

import json
import re
from pathlib import Path
from typing import Any

import pytest

from viewportai.core import Tool, ToolCall, ToolContext, ToolNext, tool_middleware, with_sink, wrap_tool

_V: Any = json.loads(
    (Path(__file__).resolve().parents[2] / "spec" / "conformance" / "tool-args" / "record.json").read_text()
)


def _fill(template: str, args: dict[str, Any]) -> str:
    return re.sub(r"\{(\w+)\}", lambda m: str(args[m.group(1)]), template)


@pytest.mark.parametrize("case", _V["cases"], ids=[c["name"] for c in _V["cases"]])
async def test_record(case: dict[str, Any], monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("VIEWPORT_REDACT_KEY", _V["key"])

    def body(args: dict[str, Any]) -> str:
        if "body_throws" in case:
            raise RuntimeError(_fill(case["body_throws"], args))
        return _fill(case["body_returns"], args) if "body_returns" in case else "ok"

    t = Tool(name="t", input_schema=case.get("schema", {"type": "object"}), execute=body)
    mws: list[Any] = []
    if "outer_next" in case or "mask" in case:

        @tool_middleware
        async def outer(call: ToolCall, next: ToolNext) -> object:
            if "mask" in case:
                call.mask(case["mask"])
            return await (next(case["outer_next"]) if "outer_next" in case else next())

        mws.append(outer)
    if "plain_set" in case:

        def plain(inner: Tool[Any]) -> Tool[Any]:
            async def run(args: object, ctx: ToolContext | None) -> object:
                return await inner.execute({**dict(args), **case["plain_set"]}, ctx)  # type: ignore[call-overload]

            return inner.replace(execute=run)

        mws.append(plain)
    events: list[Any] = []
    thrown: str | None = None
    with with_sink(events.append):
        try:
            await wrap_tool(t, *mws).execute(case["args"])
        except Exception as err:
            thrown = str(err)
    e = events[0]
    want = case["expect"]
    assert e.args == want["args"]
    attributes: dict[str, Any] = dict(e.attributes or {})
    assert attributes.get("viewport.args.substituted_by") == want.get("substituted_by")
    assert (e.error.message if e.error else None) == want.get("error")
    assert e.result == want.get("result")
    assert thrown == want.get("thrown")
