/**
 * What core gives you directly, in one run: the YAML subset parser, a compiled matcher, recording under a fake clock,
 * secret redaction, and a tool server that answers a call instead of running the tool. No API key, no network.
 * Twin: examples/python/runtime_tour/main.py (prints the same lines).
 */
// #region tour
import { compileMatcher, defineTool, type SpecError, stableJson, toolCalls, trace, withToolServer } from "@viewportai/core";
import { FakeClock, SequentialIds } from "@viewportai/core/testing";
import { loadYaml } from "@viewportai/core/yaml";

// A fixed demo key so the marker below is reproducible; real deployments use `openssl rand -hex 32`.
process.env.VIEWPORT_REDACT_KEY = "000102030405060708090a0b0c0d0e0f101112131415161718191a1b1c1d1e1f";

const chargeCard = defineTool({
  name: "charge_card",
  description: "Charge a card.",
  input_schema: {
    type: "object",
    properties: { amount: { type: "number" }, card_token: { type: "string", writeOnly: true } },
    required: ["amount", "card_token"],
  },
  execute: async () => {
    throw new Error("never runs: the tool server answers");
  },
});

// One parser, written line for line in both languages: the same YAML loads to the same value everywhere.
const expected = compileMatcher(loadYaml("tool_name: charge_card\nargs: { amount: { lte: 100 } }\n").value);

// The tool server answers where the tool body would run; Evals replays recorded results this way.
const replay = () => ({ result: { charge_id: "ch_1" } });
const { trajectory } = await trace(
  () => withToolServer(replay, () => chargeCard.execute({ amount: 42.5, card_token: "tok_4242" }), { warn: false }),
  { clock: new FakeClock(), ids: new SequentialIds() },
);

const call = toolCalls(trajectory)[0];
console.log(call?.id, call?.started_at);
console.log(stableJson(call?.args)); // the server got "tok_4242"; the recording holds a marker
console.log(stableJson(call?.result), stableJson(call?.attributes));
console.log(expected.match(call).status); // pass

try {
  loadYaml("args:\n  amount: 1\n  amount: 2\n", { file: "case.yaml" });
} catch (err) {
  console.log((err as SpecError).message);
}
// #endregion tour
