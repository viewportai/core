/** Record a tool call into a trajectory and assert on it. */
// #region record-and-match
import { defineTool, match, stableJson, toolCalls, trace } from "@viewportai/core";

const issueRefund = defineTool({
  name: "issue_refund",
  description: "Refund an order.",
  input_schema: {
    type: "object",
    properties: { order_id: { type: "string" }, amount: { type: "number" } },
    required: ["order_id", "amount"],
  },
  execute: async ({ order_id }) => ({ refund_id: `R-${order_id.slice(2)}` }),
});

const { trajectory } = await trace(() => issueRefund.execute({ order_id: "A-1001", amount: 42.5 }));

const call = toolCalls(trajectory)[0];
console.log(stableJson(call?.result)); // {"refund_id":"R-1001"}
console.log(match({ tool_name: "issue_refund", args: { amount: { lte: 100 } } }, call).passed); // true
// #endregion record-and-match
