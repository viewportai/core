"""Record a whole agent run as a trajectory, then assert on it: which tools ran, with what args, at what cost.

The model is scripted so the example runs with no API key; a real loop emits the same events.
Twin: examples/ts/agent-run/main.ts (prints the same lines).
"""

from __future__ import annotations

import asyncio
from typing import Any

from viewportai.core import (
    AgentEvent,
    ModelCallEvent,
    Tool,
    ToolContext,
    Usage,
    check_budget,
    emit,
    match,
    span,
    stable_json,
    summarize,
    tool,
    trace,
)
from viewportai.core.testing import FakeClock, SequentialIds


# region tools
@tool
async def lookup_order(order_id: str) -> dict[str, Any]:
    """Look up an order by id."""
    return {"order_id": order_id, "status": "delivered", "total": 42.5}


@tool
async def issue_refund(order_id: str, amount: float) -> dict[str, Any]:
    """Refund an order."""
    return {"refund_id": f"R-{order_id}", "amount": amount}


# endregion

# region agent
SCRIPT: list[dict[str, Any]] = [
    {"tool": "lookup_order", "args": {"order_id": "A-1001"}},
    {"tool": "issue_refund", "args": {"order_id": "A-1001", "amount": 42.5}},
    {"text": "Refunded $42.50 for order A-1001."},
]
TOOLS: dict[str, Tool[Any]] = {"lookup_order": lookup_order, "issue_refund": issue_refund}


async def run_agent(clock: FakeClock) -> str:
    """A plain tool-use loop. Each turn: one model call (emitted), then the tool it asked for."""
    async with span(AgentEvent(name="support")) as agent:
        for turn, step in enumerate(SCRIPT):
            clock.advance(400)
            usage = Usage(input_tokens=900, output_tokens=60)
            emit(ModelCallEvent(model="fake-model", turn=turn, usage=usage, latency_ms=400))
            if "text" in step:
                agent.set(output=step["text"])
                return str(step["text"])
            clock.advance(50)
            await TOOLS[step["tool"]].execute(step["args"], ToolContext(call_id=f"call_{turn}"))
    raise RuntimeError("the script ended without an answer")


# endregion


async def main() -> None:
    # region record
    clock = FakeClock()
    async with trace(input="Refund order A-1001", clock=clock, ids=SequentialIds()) as t:
        t.output = await run_agent(clock)
    trajectory = t.trajectory
    # endregion

    # region assert
    print(t.output)
    print(" -> ".join(c.tool_name for c in trajectory.tool_calls()))

    refund = match({"args": {"order_id": "A-1001", "amount": {"lte": 100}}}, trajectory.tool_calls("issue_refund")[0])
    print(f"refund within policy: {refund.status}")

    summary = summarize(trajectory)
    print(stable_json(summary.to_dict()))
    for check in check_budget({"tokens": 5_000, "latency_ms": 1_000}, summary):
        print(f"{check.key}: {check.message}")
    # endregion


asyncio.run(main())
