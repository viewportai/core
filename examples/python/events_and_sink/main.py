"""Events from concurrent agents land in one trajectory, each parented to its own span."""

# region concurrent-agents
import asyncio

from viewportai.core import AgentEvent, ApprovalEvent, emit, span, trace
from viewportai.core.testing import FakeClock, SequentialIds


async def agent(name: str) -> None:
    async with span(AgentEvent(name=name)) as s:
        emit(ApprovalEvent(decision="allow", tool_name="lookup", decided_by="policy"))
        s.set(output="done")


async def main() -> None:
    with trace(clock=FakeClock(), ids=SequentialIds()) as t:
        await asyncio.gather(agent("a"), agent("b"))
    events = t.trajectory.events
    parents = {e.parent_id for e in events if e.type == "approval"}
    print(
        str(parents == {e.id for e in events if e.type == "agent"}).lower()
    )  # true: each approval belongs to its own agent


asyncio.run(main())
# endregion concurrent-agents
