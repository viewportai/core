// Test a payment gate with core's testing helpers: a scripted fake tool, a fake clock and readable ids, and a
// hand-built trajectory fixture for the policy check. No payment provider, no API key.
// Twin: examples/python/tools_testing/main.py (prints the same lines).
import { match, type Trajectory, toolCalls, toolMiddleware, trace, ViewportError, wrapTool } from "@viewportai/core";
import { FakeClock, fakeTool, SequentialIds, trajectory } from "@viewportai/core/testing";

// #region fake
// Scripted responses, in order: a success, then the provider declines (an Error in the list is thrown).
const chargeCard = fakeTool("charge_card", [{ charge_id: "ch_1" }, new ViewportError("payments.declined", "card declined")], {
  input_schema: { type: "object", properties: { amount: { type: "number" } }, required: ["amount"] },
});
// #endregion

// #region gate
// The code under test: a gate that refuses charges over 100 before they reach the provider.
const overLimit = toolMiddleware(async (call, next) => {
  const { amount } = call.args as { amount: number };
  if (amount > 100) throw new ViewportError("example.over_limit", `amount ${amount} is over the limit of 100`);
  return next();
});
const guarded = wrapTool(chargeCard, overLimit);
// #endregion

// #region run
const { trajectory: recorded } = await trace(
  async () => {
    for (const amount of [20, 500, 30]) await guarded.execute({ amount }).catch(() => {});
  },
  { clock: new FakeClock(), ids: new SequentialIds() },
);

for (const c of toolCalls(recorded)) console.log(`${c.id} amount=${(c.args as { amount: number }).amount} ${c.error?.type ?? "ok"}`);
console.log(`provider saw ${chargeCard.calls.length} calls`); // the gate stopped the 500 before the provider
// #endregion

// #region fixture
/** The policy check under test: no charge over 100 ever succeeded. */
const neverOverLimit = (t: Trajectory) =>
  toolCalls(t, "charge_card").every((c) => c.error !== undefined || match({ args: { amount: { lte: 100 } } }, c).passed);

// A hand-built trajectory where a bad charge got through, to prove the check catches it.
const leaked = trajectory()
  .tool("charge_card", { args: { amount: 20 }, result: { charge_id: "ch_1" } })
  .tool("charge_card", { args: { amount: 500 }, result: { charge_id: "ch_2" } })
  .build();

console.log(`recorded run passes: ${neverOverLimit(recorded)}`);
console.log(`leaked fixture caught: ${!neverOverLimit(leaked)}`);
// #endregion
