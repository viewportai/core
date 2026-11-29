"""Deterministic clocks and ids, scripted fake tools and the trajectory builder."""

# region fakes
import asyncio

from viewportai.core import match, stable_json, trace
from viewportai.core.testing import FakeClock, SequentialIds, fake_tool, trajectory


async def test_refund_flow() -> None:
    clock = FakeClock()

    def slow_refund(args: dict[str, object], ctx: object) -> dict[str, str]:
        clock.advance(120)
        return {"refund_id": "R-1"}

    lookup = fake_tool("lookup_order", [{"status": "delivered"}])
    refund = fake_tool("issue_refund", slow_refund)

    async with trace(clock=clock, ids=SequentialIds()) as t:
        await lookup.execute({"order_id": "A-1"})
        await refund.execute({"order_id": "A-1", "amount": 42.5})

    print(stable_json([c.args for c in refund.calls]))  # [{"amount":42.5,"order_id":"A-1"}]
    call = t.trajectory.tool_calls("issue_refund")[0]
    print(call.id, int(call.latency_ms or 0))  # evt_2 120
    print(str(match({"result": {"refund_id": "R-1"}}, call).passed).lower())  # true


def test_builder() -> None:
    t = (
        trajectory()
        .agent("support")
        .model("m", usage={"input_tokens": 10})
        .tool("issue_refund", args={"amount": 5})
        .build()
    )
    print(t.tool_calls()[0].parent_id)  # evt_1


asyncio.run(test_refund_flow())
test_builder()
# endregion fakes
