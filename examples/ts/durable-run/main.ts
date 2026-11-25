// A long-horizon run on a durable runtime: episode 1 asks for an approval and suspends; episode 2 is killed
// mid-step, and its recovery in a fresh execution finishes the job. One stitched trajectory, no duplicates.
// Twin: examples/python/durable_run/main.py (prints the same lines).
import { emit, span, stableJson } from "@viewportai/core";
import { durableStep, durableTrace, memory, readTrajectory, storeSink } from "@viewportai/core/store";
import { FakeClock } from "@viewportai/core/testing";

const store = memory(); // jsonl("./trajectories") in production; any TrajectoryStore works
const clock = new FakeClock();
const run = { store, trajectoryId: "trj_booking_42", tenant: "acme", clock } as const;
const say = (content: string) => emit({ type: "message", role: "assistant", content });

// #region episodes
// Episode 1: quote, then wait for the owner's approval (a suspend the stitched view shows as a gap).
await durableTrace(
  async () => {
    say("A cut is $40. Shall I book it?");
    emit({ type: "suspend", wait_id: "apr_7", wait_for: "approval" });
  },
  { ...run, episodeId: "ep_1", input: "book a haircut" },
);
clock.advance(6 * 3_600_000); // the owner approves six hours later

// Episode 2, first execution: killed while charging (its span opened, nothing closed).
const killed = storeSink(store, { trajectoryId: "trj_booking_42", episodeId: "ep_2", tenant: "acme", clock });
killed.start?.({ type: "tool_call", id: "evt_charge_try", tool_name: "charge_card", started_at: new Date(clock.now()).toISOString() });
clock.advance(30_000);

// Episode 2, recovery in a fresh process: the same code runs again; each step is seeded by its execution identity.
await durableTrace(
  async () => {
    emit({ type: "resume", wait_id: "apr_7" });
    await durableStep("wf_42:charge", () => span({ type: "tool_call", tool_name: "charge_card" }, async () => "ch_1"));
    say("Booked for Friday at 3pm.");
    return "booked";
  },
  { ...run, episodeId: "ep_2" },
);
// #endregion

// #region read
const t = await readTrajectory(store, "trj_booking_42", { tenant: "acme" });
const attrs = t.attributes as { status: string; episodes: Array<{ id: string; status: string; segments: Array<{ status: string }> }> };
console.log(`status: ${attrs.status}, output: ${stableJson(t.output)}`);
for (const ep of attrs.episodes) console.log(`${ep.id}: ${ep.status} (${ep.segments.map((s) => s.status).join(", ")})`);
for (const e of t.events) {
  const label = (e as { tool_name?: string }).tool_name ?? (e as { content?: string }).content ?? (e as { wait_id?: string }).wait_id;
  const extra =
    e.type === "resume"
      ? ` waited ${(e as { waited_ms?: number }).waited_ms} ms`
      : (e as { error?: { type: string } }).error
        ? ` ${(e as { error: { type: string } }).error.type}`
        : "";
  console.log(`${e.episode_id} ${e.type} ${label}${extra}`);
}
// #endregion
