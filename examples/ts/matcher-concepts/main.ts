/** Matcher concepts: literals, operators and partial field patterns. */
// #region partial-patterns
import { match } from "@viewportai/core";

const call = { tool_name: "issue_refund", args: { order_id: "A-1001", amount: 42.5, reason: "Damaged on arrival" } };

console.log(match({ tool_name: "issue_refund" }, call).passed); // true
console.log(match({ args: { order_id: { regex: "^A-\\d+$" }, amount: { gt: 0, lte: 100 } } }, call).passed); // true
console.log(match({ args: { reason: { icontains: "DAMAGED" }, note: { exists: false } } }, call).passed); // true
console.log(match({ jsonpath: { "$.args.amount": { is: "number" } } }, call).passed); // true
console.log(!match({ args: { amount: { lt: 10 } } }, call).passed); // true: 42.5 is not below 10
// #endregion partial-patterns
