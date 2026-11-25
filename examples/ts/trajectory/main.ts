/** Build a trajectory from plain data and summarize it. */
// #region summary
import { stableJson, summarize, type Trajectory, toolCalls } from "@viewportai/core";

const t: Trajectory = {
  events: [
    { type: "model_call", model: "m", usage: { input_tokens: 812, output_tokens: 64, cost_usd: 0.0034 } },
    { type: "tool_call", tool_name: "lookup_order", args: { order_id: "A-1001" } },
    { type: "tool_call", tool_name: "issue_refund", error: { type: "Timeout", message: "slow" } },
  ],
};
console.log(stableJson(toolCalls(t).map((c) => c.tool_name))); // ["lookup_order","issue_refund"]
const s = summarize(t);
console.log(s.model_calls, s.tool_calls, s.tool_errors, s.tokens, s.cost_usd); // 1 2 1 876 0.0034
// #endregion summary
