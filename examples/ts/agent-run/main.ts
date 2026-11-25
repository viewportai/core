// Record a whole agent run as a trajectory, then assert on it: which tools ran, with what args, at what cost.
// The model is scripted so the example runs with no API key; a real loop emits the same events.
// Twin: examples/python/agent_run/main.py (prints the same lines).
import { checkBudget, defineTool, emit, match, span, stableJson, summarize, type Tool, toolCalls, trace } from "@viewportai/core";
import { FakeClock, SequentialIds } from "@viewportai/core/testing";

// #region tools
const lookupOrder = defineTool({
  name: "lookup_order",
  description: "Look up an order by id.",
  input_schema: { type: "object", properties: { order_id: { type: "string" } }, required: ["order_id"] },
  execute: async ({ order_id }) => ({ order_id, status: "delivered", total: 42.5 }),
});

const issueRefund = defineTool({
  name: "issue_refund",
  description: "Refund an order.",
  input_schema: {
    type: "object",
    properties: { order_id: { type: "string" }, amount: { type: "number" } },
    required: ["order_id", "amount"],
  },
  execute: async ({ order_id, amount }) => ({ refund_id: `R-${order_id}`, amount }),
});
// #endregion

// #region agent
type Step = { tool: string; args: Record<string, unknown> } | { text: string };
const script: Step[] = [
  { tool: "lookup_order", args: { order_id: "A-1001" } },
  { tool: "issue_refund", args: { order_id: "A-1001", amount: 42.5 } },
  { text: "Refunded $42.50 for order A-1001." },
];
const tools: Record<string, Tool> = { lookup_order: lookupOrder, issue_refund: issueRefund };

/** A plain tool-use loop. Each turn: one model call (emitted), then the tool it asked for. */
async function runAgent(clock: FakeClock): Promise<string> {
  return span({ type: "agent", name: "support" }, async (agent) => {
    for (const [turn, step] of script.entries()) {
      clock.advance(400);
      emit({ type: "model_call", model: "fake-model", turn, usage: { input_tokens: 900, output_tokens: 60 }, latency_ms: 400 });
      if ("text" in step) {
        agent.set({ output: step.text });
        return step.text;
      }
      clock.advance(50);
      await (tools[step.tool] as Tool).execute(step.args, { callId: `call_${turn}` });
    }
    throw new Error("the script ended without an answer");
  });
}
// #endregion

// #region record
const clock = new FakeClock();
const { result, trajectory } = await trace(() => runAgent(clock), {
  input: "Refund order A-1001",
  clock,
  ids: new SequentialIds(),
});
// #endregion

// #region assert
console.log(result);
console.log(
  toolCalls(trajectory)
    .map((c) => c.tool_name)
    .join(" -> "),
);

const refund = match({ args: { order_id: "A-1001", amount: { lte: 100 } } }, toolCalls(trajectory, "issue_refund")[0]);
console.log(`refund within policy: ${refund.status}`);

const summary = summarize(trajectory);
console.log(stableJson(summary));
for (const check of checkBudget({ tokens: 5_000, latency_ms: 1_000 }, summary)) console.log(`${check.key}: ${check.message}`);
// #endregion
