import { defineTool, match, toolCalls, trace } from "@viewportai/core";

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

const result = match({ tool_name: "issue_refund", args: { amount: { lte: 100 } } }, toolCalls(trajectory)[0]);
console.log(result.passed); // true
