import asyncio

from viewportai.core import match, tool, trace


@tool
async def issue_refund(order_id: str, amount: float) -> dict[str, str]:
    """Refund an order."""
    return {"refund_id": f"R-{order_id[2:]}"}


async def main() -> None:
    async with trace() as t:
        await issue_refund("A-1001", 42.5)

    result = match({"tool_name": "issue_refund", "args": {"amount": {"lte": 100}}}, t.trajectory.tool_calls()[0])
    print(result.passed)  # True


asyncio.run(main())
