"""A middleware that refuses large refunds, recorded in the trajectory with zero config.

Middlewares run inside the tool's recording span, so a refused call still shows up as a `tool_call` with an error,
and any event the middleware emits gets the call as its parent.
"""

import asyncio

from viewportai.core import (
    ApprovalEvent,
    ToolCall,
    ToolNext,
    ViewportError,
    emit,
    tool,
    tool_middleware,
    trace,
    wrap_tool,
)
from viewportai.core.testing import FakeClock, SequentialIds, normalize


@tool
async def issue_refund(order_id: str, amount: float) -> dict[str, str]:
    """Refund an order."""
    return {"refund_id": f"R-{order_id[2:]}"}


@tool_middleware
async def refund_limit(call: ToolCall, next: ToolNext) -> object:
    allowed = call.args["amount"] <= 100
    emit(ApprovalEvent(decision="allow" if allowed else "deny", tool_name=call.tool.name, decided_by="policy"))
    if not allowed:
        raise ViewportError("example.refund_denied", "refunds over $100 need a human")
    return await next()


guarded = wrap_tool(issue_refund, refund_limit)


async def main() -> None:
    async with trace(clock=FakeClock(), ids=SequentialIds()) as t:
        await guarded.execute({"order_id": "A-1001", "amount": 42.5})
        try:
            await guarded.execute({"order_id": "A-1002", "amount": 500})
        except ViewportError as err:
            print("refused:", err.code)

    for event in normalize(t.trajectory).events:
        print(event.to_json())


asyncio.run(main())
