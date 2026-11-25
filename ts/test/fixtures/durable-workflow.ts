// A DBOS-like workflow for the crash test: steps whose results are checkpointed in a file are skipped on recovery,
// the body re-runs from the top, and CRASH_AT=step2 kills the process after step 2 emitted one event.
import { existsSync, readFileSync, writeFileSync } from "node:fs";
import { emit, span } from "../../src/sink.js";
import { durableStep, durableTrace, jsonl } from "../../src/store/index.js";

const [dir, checkpoints] = [process.argv[2] as string, process.argv[3] as string];
const done: Record<string, unknown> = existsSync(checkpoints) ? JSON.parse(readFileSync(checkpoints, "utf8")) : {};
const step = async (id: string, fn: () => Promise<unknown>) => {
  if (id in done) return done[id]; // completed steps are skipped on recovery
  const out = await durableStep(`wf_1:${id}`, fn);
  done[id] = out ?? null;
  writeFileSync(checkpoints, JSON.stringify(done)); // the runtime checkpoints after the step returns
  return out;
};
const say = (content: string) => emit({ type: "message", role: "assistant", content } as never);

await durableTrace(
  async () => {
    say("hello"); // workflow body, deterministic, seeded by the trace
    await step("step1", async () => span({ type: "tool_call", tool_name: "lookup" } as never, async () => "found"));
    await step("step2", async () => {
      say("step 2 working");
      if (process.env.CRASH_AT === "step2") process.exit(9); // killed mid-step
      await span({ type: "tool_call", tool_name: "charge" } as never, async () => "charged");
    });
    await step("step3", async () => say("done"));
    return "booked";
  },
  { store: jsonl(dir), trajectoryId: "trj_booking_1", episodeId: "ep_1", tenant: "acme" },
);
