/** Events from concurrent agents land in one trajectory, each parented to its own span. */
// #region concurrent-agents
import { emit, span, trace } from "@viewportai/core";
import { FakeClock, SequentialIds } from "@viewportai/core/testing";

const agent = (name: string) =>
  span({ type: "agent", name }, async (s) => {
    emit({ type: "approval", decision: "allow", tool_name: "lookup", decided_by: "policy" });
    s.set({ output: "done" });
  });

const { events } = await trace(() => Promise.all([agent("a"), agent("b")]), { clock: new FakeClock(), ids: new SequentialIds() });
const agents = new Set(events.filter((e) => e.type === "agent").map((e) => e.id));
console.log(events.filter((e) => e.type === "approval").every((e) => agents.has(e.parent_id))); // true
// #endregion concurrent-agents
