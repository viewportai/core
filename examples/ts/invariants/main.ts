// Parse an invariants document once, the way HITL (before each action) and Evals (over a finished trajectory) both
// do, and see what core hands them. Core validates and normalizes; it does not evaluate.
// Twin: examples/python/invariants/main.py (prints the same lines).
import type { SpecError } from "@viewportai/core";
import { parseInvariants } from "@viewportai/core/invariants";
import { loadYaml } from "@viewportai/core/yaml";

// #region parse
const policy = loadYaml(
  `invariants:
  - name: approval before any send
    each: { tool: "send_*" }
    after: { approval: { tool: "send_*", status: [approved, allowed] } }
    same: $.call_id
  - name: one charge per booking
    each: { tool: charge_card }
    limit: { max: 1, by: $.args.booking_id, per: 24h }
  - name: never hard delete
    never: { tool: delete_account, args: { hard: true } }
`,
  { file: "policy.yaml" },
);
const invariants = parseInvariants((policy.value as { invariants: unknown }).invariants, {
  at: ["invariants"],
  file: "policy.yaml",
  locate: (path) => policy.locate(path),
});
for (const inv of invariants) {
  const detail = inv.limit
    ? `max ${inv.limit.max} per ${inv.limit.by} in ${inv.limit.perMs} ms`
    : `same ${inv.same.map((s) => s.guarded).join(", ") || "-"}`;
  console.log(`${inv.name}: ${inv.kind}, ${inv.effect}, ${detail}`);
}
// #endregion

// #region errors
// Every problem at once, with the line it was written on.
const broken = loadYaml(
  `invariants:
  - name: refund guard
    each: { tool: refund }
    limit: { max: 2, by: args.customer }
  - name: refund guard
    never: { tool: refund, args: { amount: { gt: 100 } } }
    after: { tool: approve }
`,
  { file: "broken.yaml" },
);
try {
  parseInvariants((broken.value as { invariants: unknown }).invariants, {
    at: ["invariants"],
    file: "broken.yaml",
    locate: (path) => broken.locate(path),
  });
} catch (e) {
  for (const i of (e as SpecError).issues) console.log(`${i.file}:${i.line} ${i.path} ${i.code}`);
}
// #endregion
