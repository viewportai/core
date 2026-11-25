"""An adapter for a plain tool-use loop around a scripted model, so it runs with no API key."""

# region adapter
import asyncio
from typing import Any

from viewportai.core import (
    ModelCallEvent,
    ToolContext,
    TrajectoryRecorder,
    Usage,
    emit,
    stable_json,
    tool,
    with_sink,
    wrap_tool,
)

# A scripted "model": first asks for a tool, then answers.
SCRIPT: list[dict[str, Any]] = [
    {"tool": {"id": "toolu_1", "name": "lookup_order", "input": {"order_id": "A-1001"}}, "usage": (120, 12, 100)},
    {"text": "Your order shipped.", "usage": (180, 8, 120)},
]


@tool
async def lookup_order(order_id: str) -> dict[str, str]:
    """Look up an order."""
    return {"order_id": order_id, "status": "shipped"}


async def run_agent(prompt: str, recorder: TrajectoryRecorder) -> str:
    tools = {"lookup_order": wrap_tool(lookup_order)}
    with with_sink(recorder):
        for step, reply in enumerate(SCRIPT):
            fresh, output, cached = reply["usage"]
            usage = Usage(input_tokens=fresh + cached, output_tokens=output, cache_read_tokens=cached)
            emit(ModelCallEvent(model="scripted-1", provider="example", turn=0, step=step, usage=usage))
            if "tool" in reply:
                call = reply["tool"]
                await tools[call["name"]].execute(call["input"], ToolContext(call_id=call["id"]))
            else:
                return reply["text"]
    raise RuntimeError("model never answered")


async def main() -> None:
    recorder = TrajectoryRecorder(input="Where is A-1001?")
    answer = await run_agent("Where is A-1001?", recorder)
    t = recorder.finish(output=answer)
    print(stable_json([e.type for e in t.events]))  # ["model_call","tool_call","model_call"]
    print(t.tool_calls()[0].call_id)  # toolu_1
    print(t.summarize().input_tokens)  # 520: cache reads included


asyncio.run(main())
# endregion adapter
