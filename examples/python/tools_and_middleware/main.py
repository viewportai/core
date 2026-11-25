"""A tool, a middleware and the recorded calls.

The TypeScript twin (examples/ts/tools-and-middleware/main.ts) composes a second middleware, `audit`, with
`compose`; Python has `wrap_tool(tool, *middlewares)` for the same purpose.
"""

# region guarded-tool
import asyncio
import contextlib

from viewportai.core import (
    ToolCall,
    ToolContext,
    ToolNext,
    ViewportError,
    stable_json,
    tool,
    tool_middleware,
    trace,
    wrap_tool,
)


@tool
async def issue_refund(order_id: str, amount: float, ctx: ToolContext) -> dict[str, str]:
    """Refund an order."""
    return {"refund_id": f"R-{order_id[2:]}", "call": ctx.call_id or ""}


@tool_middleware
async def max_amount(call: ToolCall, next: ToolNext) -> object:
    if call.args["amount"] > 100:
        raise ViewportError("example.too_large", "refunds over $100 need approval")
    return await next()


guarded = wrap_tool(issue_refund, max_amount)
print(stable_json(guarded.descriptor().input_schema["required"]))  # ["order_id","amount"]: ctx is not in the schema


async def main() -> None:
    async with trace() as t:
        await guarded.execute({"order_id": "A-1", "amount": 5}, ToolContext(call_id="toolu_1"))
        with contextlib.suppress(ViewportError):
            await guarded.execute({"order_id": "A-2", "amount": 500})
    calls = t.trajectory.tool_calls()
    print(calls[0].call_id)  # toolu_1
    print(stable_json([c.error.type if c.error else "ok" for c in calls]))  # ["ok","example.too_large"]


asyncio.run(main())
# endregion guarded-tool
