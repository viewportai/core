/** Authored documents fail with a file, a line, a column and a did-you-mean. */
import { SpecError } from "@viewportai/core";
import { validate } from "@viewportai/core/schema";
import { loadYaml } from "@viewportai/core/yaml";

const text = `tool:
  name: issue_refund
  input_schema: { type: object }
  provider_option: { anthropic: { defer_loading: true } }
`;

const doc = loadYaml<{ tool: unknown }>(text, { file: "tools/refund.yaml" });
const issues = validate("tool/v1", doc.value.tool, { at: ["tool"], source: doc });
console.log(new SpecError(issues, { subject: "tools/refund.yaml" }).message);
