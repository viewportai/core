"""Build a trajectory from plain data and summarize it. TypeScript twin: examples/ts/trajectory/main.ts."""

# region summary
from viewportai.core import Trajectory, stable_json, summarize

t = Trajectory.model_validate(
    {
        "events": [
            {
                "type": "model_call",
                "model": "m",
                "usage": {"input_tokens": 812, "output_tokens": 64, "cost_usd": 0.0034},
            },
            {"type": "tool_call", "tool_name": "lookup_order", "args": {"order_id": "A-1001"}},
            {"type": "tool_call", "tool_name": "issue_refund", "error": {"type": "Timeout", "message": "slow"}},
        ]
    }
)
print(stable_json([c.tool_name for c in t.tool_calls()]))  # ["lookup_order","issue_refund"]
s = summarize(t)
print(s.model_calls, s.tool_calls, s.tool_errors, s.tokens, s.cost_usd)  # 1 2 1 876 0.0034
# endregion summary
