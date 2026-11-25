/** The judge operator asks a grader you supply; specs that use it need the async matcher. */
// #region judge
import { matchAsync } from "@viewportai/core";

const result = await matchAsync(
  { reply: { judge: { rubric: "polite", threshold: 0.8 } } },
  { reply: "Please hold." },
  {
    judge: async (request) => ({ passed: String(request.value).toLowerCase().includes("please"), score: 0.9 }),
  },
);
console.log(result.passed); // true
// #endregion judge
