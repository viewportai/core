"""Record a tool call into a trajectory and assert on it."""

# region record-and-match
import asyncio

from viewportai.core import match, stable_json, tool, trace


@tool
async def issue_refund(order_id: str, amount: float) -> dict[str, str]:
    """Refund an order."""
    return {"refund_id": f"R-{order_id[2:]}"}


async def main() -> None:
    async with trace() as t:
        await issue_refund("A-1001", 42.5)

    call = t.trajectory.tool_calls()[0]
    print(stable_json(call.result))  # {"refund_id":"R-1001"}
    print(str(match({"tool_name": "issue_refund", "args": {"amount": {"lte": 100}}}, call).passed).lower())  # true


asyncio.run(main())
# endregion record-and-match
