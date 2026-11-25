/** The five-line tour on the docs landing page: match a tool call against a partial pattern. */
// #region first-match
import { match } from "@viewportai/core";

const result = match(
  { tool_name: "issue_refund", args: { amount: { lte: 100 } } },
  { tool_name: "issue_refund", args: { order_id: "A-1001", amount: 42.5 } },
);
console.log(result.passed); // true
// #endregion first-match
