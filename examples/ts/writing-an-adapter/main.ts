/** An adapter for a plain tool-use loop around a scripted model, so it runs with no API key. */
// #region adapter
import { defineTool, emit, stableJson, summarize, type Tool, TrajectoryRecorder, toolCalls, withSink, wrapTool } from "@viewportai/core";

type Reply = { tool?: { id: string; name: string; input: Record<string, unknown> }; text?: string; usage: [number, number, number] };
const SCRIPT: Reply[] = [
  { tool: { id: "toolu_1", name: "lookup_order", input: { order_id: "A-1001" } }, usage: [120, 12, 100] },
  { text: "Your order shipped.", usage: [180, 8, 120] },
];

const lookupOrder = defineTool({
  name: "lookup_order",
  input_schema: { type: "object", properties: { order_id: { type: "string" } }, required: ["order_id"] },
  execute: async ({ order_id }) => ({ order_id, status: "shipped" }),
});

async function runAgent(recorder: TrajectoryRecorder): Promise<string> {
  const tools: Record<string, Tool> = { lookup_order: wrapTool(lookupOrder) };
  return withSink(recorder, async () => {
    for (const [step, reply] of SCRIPT.entries()) {
      const [fresh, output, cached] = reply.usage;
      emit({
        type: "model_call",
        model: "scripted-1",
        provider: "example",
        turn: 0,
        step,
        usage: { input_tokens: fresh + cached, output_tokens: output, cache_read_tokens: cached },
      });
      if (reply.tool) await tools[reply.tool.name]?.execute(reply.tool.input, { callId: reply.tool.id });
      else return reply.text ?? "";
    }
    throw new Error("model never answered");
  });
}

const recorder = new TrajectoryRecorder({ input: "Where is A-1001?" });
const t = recorder.finish({ output: await runAgent(recorder) });
console.log(stableJson(t.events.map((e) => e.type))); // ["model_call","tool_call","model_call"]
console.log(toolCalls(t)[0]?.call_id); // toolu_1
console.log(summarize(t).input_tokens); // 520: cache reads included
// #endregion adapter
