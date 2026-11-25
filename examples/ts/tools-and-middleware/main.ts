/** A tool, two composed middlewares and the recorded calls. */
// #region guarded-tool
import { compose, defineTool, stableJson, toolCalls, toolMiddleware, trace, ViewportError, wrapTool } from "@viewportai/core";

const issueRefund = defineTool({
  name: "issue_refund",
  input_schema: {
    type: "object",
    properties: { order_id: { type: "string" }, amount: { type: "number" } },
    required: ["order_id", "amount"],
  },
  execute: async ({ order_id }, context) => ({ refund_id: `R-${order_id.slice(2)}`, call: context.callId ?? "" }),
});

const maxAmount = toolMiddleware(async (call, next) => {
  if ((call.args as { amount: number }).amount > 100) throw new ViewportError("example.too_large", "refunds over $100 need approval");
  return next();
});
const audit = toolMiddleware(async (call, next) => next(call.args, { ...call.context, attributes: { audited: true } }));

const guarded = wrapTool(issueRefund, compose(audit, maxAmount)); // audit sees the call first

console.log(stableJson(guarded.input_schema.required)); // ["order_id","amount"]

const { trajectory } = await trace(async () => {
  await guarded.execute({ order_id: "A-1", amount: 5 }, { callId: "toolu_1" });
  await guarded.execute({ order_id: "A-2", amount: 500 }).catch(() => {});
});
console.log(toolCalls(trajectory)[0]?.call_id); // toolu_1
console.log(stableJson(toolCalls(trajectory).map((c) => c.error?.type ?? "ok"))); // ["ok","example.too_large"]
// #endregion guarded-tool
