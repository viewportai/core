/** Deterministic clocks and ids, scripted fake tools and the trajectory builder. */
// #region fakes
import { match, stableJson, toolCalls, trace } from "@viewportai/core";
import { FakeClock, fakeTool, SequentialIds, trajectory } from "@viewportai/core/testing";

const clock = new FakeClock();
const lookup = fakeTool("lookup_order", [{ status: "delivered" }]);
const refund = fakeTool("issue_refund", () => {
  clock.advance(120);
  return { refund_id: "R-1" };
});

const { trajectory: t } = await trace(
  async () => {
    await lookup.execute({ order_id: "A-1" });
    await refund.execute({ order_id: "A-1", amount: 42.5 });
  },
  { clock, ids: new SequentialIds() },
);
console.log(stableJson(refund.calls.map((c) => c.args))); // [{"amount":42.5,"order_id":"A-1"}]
const call = toolCalls(t, "issue_refund")[0];
console.log(call?.id, call?.latency_ms); // evt_2 120
console.log(match({ result: { refund_id: "R-1" } }, call).passed); // true

const built = trajectory()
  .agent("support")
  .model("m", { usage: { input_tokens: 10 } })
  .tool("issue_refund", { args: { amount: 5 } })
  .build();
console.log(toolCalls(built)[0]?.parent_id); // evt_1
// #endregion fakes
