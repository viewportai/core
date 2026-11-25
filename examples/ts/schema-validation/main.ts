/** Authored documents are strict: an unknown key is an issue with a did-you-mean. */
// #region budget-issues
import { stableJson } from "@viewportai/core";
import { validate } from "@viewportai/core/schema";

const issues = validate("budget/v1", { tokns: 1000, cost_usd: -1 });
console.log(stableJson(issues.map((i) => [i.path, i.code, i.suggestion ?? null]))); // [["cost_usd","minimum",null],["tokns","unknown_key","tokens"]]
// #endregion budget-issues
