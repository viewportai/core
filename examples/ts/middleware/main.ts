/**
 * A middleware that refuses large refunds, recorded in the trajectory with zero config.
 *
 * Middlewares run inside the tool's recording span, so a refused call still shows up as a `tool_call` with an
 * error, and any event the middleware emits gets the call as its parent.
 */
import { defineTool, emit, stableJson, toolMiddleware, trace, ViewportError, wrapTool } from "@viewportai/core";
import { FakeClock, normalize, SequentialIds } from "@viewportai/core/testing";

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

const refundLimit = toolMiddleware(async (call, next) => {
  const allowed = (call.args as { amount: number }).amount <= 100;
  emit({ type: "approval", decision: allowed ? "allow" : "deny", tool_name: call.tool.name, decided_by: "policy" });
  if (!allowed) throw new ViewportError("example.refund_denied", "refunds over $100 need a human");
  return next();
});

const guarded = wrapTool(issueRefund, refundLimit);

const { trajectory } = await trace(
  async () => {
    await guarded.execute({ order_id: "A-1001", amount: 42.5 });
    try {
      await guarded.execute({ order_id: "A-1002", amount: 500 });
    } catch (err) {
      console.log("refused:", (err as ViewportError).code);
    }
  },
  { clock: new FakeClock(), ids: new SequentialIds() },
);

for (const event of normalize(trajectory).events) console.log(stableJson(event));
