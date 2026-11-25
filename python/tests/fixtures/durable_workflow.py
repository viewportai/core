"""A DBOS-like workflow for the crash test (the twin of ts/test/fixtures/durable-workflow.ts): steps whose results are
checkpointed in a file are skipped on recovery, the body re-runs from the top, and CRASH_AT=step2 kills the process
after step 2 emitted one event. Usage: durable_workflow.py <store dir> <checkpoints file>."""

import asyncio
import json
import os
import sys
from collections.abc import Awaitable, Callable
from pathlib import Path
from typing import Any

from viewportai.core import emit, span
from viewportai.core.store import durable_step, durable_trace, jsonl

directory, checkpoints = sys.argv[1], Path(sys.argv[2])
done: dict[str, Any] = json.loads(checkpoints.read_text()) if checkpoints.exists() else {}


async def step(step_id: str, fn: Callable[[], Awaitable[Any]]) -> Any:
    if step_id in done:
        return done[step_id]  # completed steps are skipped on recovery
    async with durable_step(f"wf_1:{step_id}"):
        out = await fn()
    done[step_id] = out
    checkpoints.write_text(json.dumps(done))  # noqa: ASYNC240 - the runtime checkpoints after the step returns
    return out


def say(content: str) -> None:
    emit({"type": "message", "role": "assistant", "content": content})


async def main() -> None:
    async with durable_trace(
        store=jsonl(directory), trajectory_id="trj_booking_1", episode_id="ep_1", tenant="acme"
    ) as t:
        say("hello")  # workflow body, deterministic, seeded by the trace

        async def lookup() -> None:
            async with span({"type": "tool_call", "tool_name": "lookup"}):
                pass

        async def step2() -> None:
            say("step 2 working")
            if os.environ.get("CRASH_AT") == "step2":
                os._exit(9)  # killed mid-step
            async with span({"type": "tool_call", "tool_name": "charge"}):
                pass

        async def step3() -> None:
            say("done")

        await step("step1", lookup)
        await step("step2", step2)
        await step("step3", step3)
        t.output = "booked"


asyncio.run(main())
