/** Budgets limit resources; ranges constrain counts. */
// #region budgets
import { checkBudget, formatRange, inRange, stableJson } from "@viewportai/core";

console.log(stableJson(checkBudget({ tokens: 1000, cost_usd: 0.01 }, { tokens: 1240 }).map((c) => c.message))); // ["1240 exceeds 1000","not measured"]
console.log(inRange(2, { min: 1, max: 3 }), formatRange({ min: 1 })); // true >= 1
// #endregion budgets
