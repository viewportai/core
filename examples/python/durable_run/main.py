"""A long-horizon run on a durable runtime: episode 1 asks for an approval and suspends; episode 2 is killed mid-step,
and its recovery in a fresh execution finishes the job. One stitched trajectory, no duplicates.

Twin: examples/ts/durable-run/main.ts (prints the same lines).
"""

from __future__ import annotations

import asyncio
from typing import Any

from viewportai.core import MessageEvent, ResumeEvent, SuspendEvent, ToolCallEvent, emit, span, stable_json
from viewportai.core.store import durable_step, durable_trace, memory, read_trajectory, store_sink
from viewportai.core.testing import FakeClock


async def main() -> None:
    store = memory()  # jsonl("./trajectories") in production; any TrajectoryStore works
    clock = FakeClock()
    run: dict[str, Any] = {"store": store, "trajectory_id": "trj_booking_42", "tenant": "acme", "clock": clock}

    def say(content: str) -> None:
        emit(MessageEvent(role="assistant", content=content))

    # region episodes
    # Episode 1: quote, then wait for the owner's approval (a suspend the stitched view shows as a gap).
    async with durable_trace(**run, episode_id="ep_1", input="book a haircut"):
        say("A cut is $40. Shall I book it?")
        emit(SuspendEvent(wait_id="apr_7", wait_for="approval"))
    clock.advance(6 * 3_600_000)  # the owner approves six hours later

    # Episode 2, first execution: killed while charging (its span opened, nothing closed).
    killed = store_sink(store, trajectory_id="trj_booking_42", episode_id="ep_2", tenant="acme", clock=clock)
    killed.start(ToolCallEvent(id="evt_charge_try", tool_name="charge_card"))
    clock.advance(30_000)

    # Episode 2, recovery in a fresh process: the same code runs again; each step is seeded by its execution identity.
    async with durable_trace(**run, episode_id="ep_2") as t:
        emit(ResumeEvent(wait_id="apr_7"))
        async with durable_step("wf_42:charge"), span(ToolCallEvent(tool_name="charge_card")):
            pass
        say("Booked for Friday at 3pm.")
        t.output = "booked"
    # endregion

    # region read
    trajectory = read_trajectory(store, "trj_booking_42", tenant="acme")
    attrs = trajectory.to_dict()["attributes"]
    print(f"status: {attrs['status']}, output: {stable_json(trajectory.output)}")
    for ep in attrs["episodes"]:
        print(f"{ep['id']}: {ep['status']} ({', '.join(s['status'] for s in ep['segments'])})")
    for e in trajectory.to_dict()["events"]:
        label = e.get("tool_name") or e.get("content") or e.get("wait_id")
        if e["type"] == "resume":
            extra = f" waited {stable_json(e.get('waited_ms'))} ms"
        elif e.get("error"):
            extra = f" {e['error']['type']}"
        else:
            extra = ""
        print(f"{e['episode_id']} {e['type']} {label}{extra}")
    # endregion


asyncio.run(main())
