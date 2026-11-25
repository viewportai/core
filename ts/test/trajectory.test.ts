import { describe, expect, expectTypeOf, it } from "vitest";
import { ViewportError } from "../src/errors.js";
import type { ApprovalEvent, ToolCallEvent } from "../src/generated/types.js";
import { trajectory } from "../src/testing/index.js";
import { checkBudget, eventsOf, modelCalls, summarize, toErrorInfo, toolCalls } from "../src/trajectory.js";

const run = trajectory()
  .agent("support")
  .model("claude-x", { usage: { input_tokens: 100, output_tokens: 20, cache_read_tokens: 60, cost_usd: 0.002 }, latency_ms: 300 })
  .tool("lookup_order", { args: { order_id: "A-1" }, result: { amount: 42.5 }, latency_ms: 12 })
  .approval("allow")
  .tool("issue_refund", { args: { amount: 42.5 }, error: "declined", latency_ms: 8 })
  .model("claude-x", { usage: { input_tokens: 150, output_tokens: 30, reasoning_tokens: 10, cache_write_tokens: 5, cost_usd: 0.003 } })
  .build();

describe("event filters", () => {
  it("toolCalls returns tool calls in order, optionally by name", () => {
    expect(toolCalls(run).map((c) => c.tool_name)).toEqual(["lookup_order", "issue_refund"]);
    expect(toolCalls(run, "issue_refund")).toHaveLength(1);
    expect(toolCalls(run, "missing")).toEqual([]);
    expectTypeOf(toolCalls(run)).toEqualTypeOf<ToolCallEvent[]>();
  });

  it("modelCalls and eventsOf narrow by type", () => {
    expect(modelCalls(run)).toHaveLength(2);
    const approvals = eventsOf(run, "approval");
    expect(approvals.map((a) => a.decision)).toEqual(["allow"]);
    expectTypeOf(approvals).toEqualTypeOf<ApprovalEvent[]>();
    expect(eventsOf({ events: [] }, "handoff")).toEqual([]);
  });
});

describe("summarize", () => {
  it("totals calls, errors, tokens and cost", () => {
    const s = summarize(run);
    expect(s).toEqual({
      model_calls: 2,
      tool_calls: 2,
      tool_errors: 1,
      tokens: 300,
      input_tokens: 250,
      output_tokens: 50,
      cache_read_tokens: 60,
      cache_write_tokens: 5,
      reasoning_tokens: 10,
      cost_usd: 0.005,
      unpriced_model_calls: 0,
    });
  });

  it("leaves cost out when any model call is unpriced", () => {
    const s = summarize(
      trajectory()
        .model("a", { usage: { cost_usd: 1 } })
        .model("b")
        .build(),
    );
    expect(s.cost_usd).toBeUndefined();
    expect(s.unpriced_model_calls).toBe(1);
    expect(s.input_tokens).toBe(0);
  });

  it("reports cost 0 for a run with no model calls", () => {
    expect(summarize(trajectory().build()).cost_usd).toBe(0);
  });

  it("does not count a null tool error", () => {
    expect(summarize(trajectory().tool("t", { error: null }).build()).tool_errors).toBe(0);
  });

  it("takes latency from the trajectory, else sums top-level events, else leaves it out", () => {
    expect(summarize(trajectory().latency(1000).tool("t", { latency_ms: 5 }).build()).latency_ms).toBe(1000);
    const nested = trajectory()
      .event({ type: "agent", name: "a", id: "a1", latency_ms: 50 })
      .tool("t", { latency_ms: 30, parent_id: "a1" })
      .tool("u", { latency_ms: 7 });
    expect(summarize(nested.build()).latency_ms).toBe(57);
    expect(summarize(trajectory().tool("t").build())).not.toHaveProperty("latency_ms");
  });
});

describe("checkBudget", () => {
  it("checks each set key in a fixed order", () => {
    expect(checkBudget({ latency_ms: 500, tokens: 1000, cost_usd: 0.01 }, { tokens: 812, cost_usd: 0.02, latency_ms: 500 })).toEqual([
      { key: "tokens", limit: 1000, actual: 812, passed: true, message: "812 <= 1000" },
      { key: "cost_usd", limit: 0.01, actual: 0.02, passed: false, message: "0.02 exceeds 0.01" },
      { key: "latency_ms", limit: 500, actual: 500, passed: true, message: "500 <= 500" },
    ]);
  });

  it("fails what was not measured", () => {
    expect(checkBudget({ cost_usd: 1 }, summarize(trajectory().model("unpriced").build()))).toEqual([
      { key: "cost_usd", limit: 1, passed: false, message: "not measured" },
    ]);
  });

  it("returns nothing for an empty budget", () => {
    expect(checkBudget({}, { tokens: 1 })).toEqual([]);
  });
});

describe("toErrorInfo", () => {
  it("uses a ViewportError's code as the type", () => {
    expect(toErrorInfo(new ViewportError("hitl.action_denied", "no"))).toEqual({ type: "hitl.action_denied", message: "no" });
  });

  it("uses the error's name, or its class name when the name is the default", () => {
    class QuotaExceeded extends Error {}
    class Named extends Error {
      override name = "RateLimited";
    }
    expect(toErrorInfo(new TypeError("t"))).toEqual({ type: "TypeError", message: "t" });
    expect(toErrorInfo(new QuotaExceeded("q"))).toEqual({ type: "QuotaExceeded", message: "q" });
    expect(toErrorInfo(new Named("n"))).toEqual({ type: "RateLimited", message: "n" });
    expect(toErrorInfo(new Error("plain"))).toEqual({ type: "Error", message: "plain" });
  });

  it("falls back to Error for anonymous classes and for thrown non-errors", () => {
    const Anonymous = (() => class extends Error {})();
    expect(toErrorInfo(new Anonymous("a")).type).toBe("Error");
    expect(toErrorInfo("just a string")).toEqual({ type: "Error", message: "just a string" });
    expect(toErrorInfo(404)).toEqual({ type: "Error", message: "404" });
    expect(toErrorInfo(undefined)).toEqual({ type: "Error", message: "undefined" });
  });
});
