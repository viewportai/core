"""Test a payment gate with core's testing helpers: a scripted fake tool, a fake clock and readable ids, and a
hand-built trajectory fixture for the policy check. No payment provider, no API key.

Twin: examples/ts/tools-testing/main.ts (prints the same lines).
"""

from __future__ import annotations

import asyncio
import contextlib

from viewportai.core import (
    ToolCall,
    ToolNext,
    Trajectory,
    ViewportError,
    match,
    tool_middleware,
    trace,
    wrap_tool,
)
from viewportai.core.testing import FakeClock, SequentialIds, fake_tool, trajectory

# region fake
# Scripted responses, in order: a success, then the provider declines (an exception in the list is raised).
charge_card = fake_tool(
    "charge_card",
    [{"charge_id": "ch_1"}, ViewportError("payments.declined", "card declined")],
    input_schema={"type": "object", "properties": {"amount": {"type": "number"}}, "required": ["amount"]},
)
# endregion


# region gate
# The code under test: a gate that refuses charges over 100 before they reach the provider.
@tool_middleware
async def over_limit(call: ToolCall, next: ToolNext) -> object:
    amount = call.args["amount"]
    if amount > 100:
        raise ViewportError("example.over_limit", f"amount {amount} is over the limit of 100")
    return await next()


guarded = wrap_tool(charge_card, over_limit)
# endregion


# region fixture
def never_over_limit(t: Trajectory) -> bool:
    """The policy check under test: no charge over 100 ever succeeded."""
    return all(
        c.error is not None or match({"args": {"amount": {"lte": 100}}}, c).passed for c in t.tool_calls("charge_card")
    )


# A hand-built trajectory where a bad charge got through, to prove the check catches it.
leaked = (
    trajectory()
    .tool("charge_card", args={"amount": 20}, result={"charge_id": "ch_1"})
    .tool("charge_card", args={"amount": 500}, result={"charge_id": "ch_2"})
    .build()
)
# endregion


async def main() -> None:
    # region run
    async with trace(clock=FakeClock(), ids=SequentialIds()) as t:
        for amount in (20, 500, 30):
            with contextlib.suppress(ViewportError):
                await guarded.execute({"amount": amount})
    recorded = t.trajectory

    for c in recorded.tool_calls():
        print(f"{c.id} amount={c.args['amount']} {c.error.type if c.error else 'ok'}")
    print(f"provider saw {len(charge_card.calls)} calls")  # the gate stopped the 500 before the provider
    # endregion

    print(f"recorded run passes: {str(never_over_limit(recorded)).lower()}")
    print(f"leaked fixture caught: {str(not never_over_limit(leaked)).lower()}")


asyncio.run(main())
