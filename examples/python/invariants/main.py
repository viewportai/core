"""Parse an invariants document once, the way HITL (before each action) and Evals (over a finished trajectory) both
do, and see what core hands them. Core validates and normalizes; it does not evaluate.

Twin: examples/ts/invariants/main.ts (prints the same lines).
"""

from __future__ import annotations

from viewportai.core import SpecError
from viewportai.core.invariants import parse_invariants
from viewportai.core.yaml import load_yaml

# region parse
policy = load_yaml(
    """invariants:
  - name: approval before any send
    each: { tool: "send_*" }
    after: { approval: { tool: "send_*", status: [approved, allowed] } }
    same: $.call_id
  - name: one charge per booking
    each: { tool: charge_card }
    limit: { max: 1, by: $.args.booking_id, per: 24h }
  - name: never hard delete
    never: { tool: delete_account, args: { hard: true } }
""",
    file="policy.yaml",
)
invariants = parse_invariants(policy.value["invariants"], at=["invariants"], file="policy.yaml", locate=policy.locate)
for inv in invariants:
    if inv.limit:
        detail = f"max {inv.limit.max} per {inv.limit.by} in {inv.limit.per_ms} ms"
    else:
        detail = f"same {', '.join(s.guarded for s in inv.same) or '-'}"
    print(f"{inv.name}: {inv.kind}, {inv.effect}, {detail}")
# endregion

# region errors
# Every problem at once, with the line it was written on.
broken = load_yaml(
    """invariants:
  - name: refund guard
    each: { tool: refund }
    limit: { max: 2, by: args.customer }
  - name: refund guard
    never: { tool: refund, args: { amount: { gt: 100 } } }
    after: { tool: approve }
""",
    file="broken.yaml",
)
try:
    parse_invariants(broken.value["invariants"], at=["invariants"], file="broken.yaml", locate=broken.locate)
except SpecError as e:
    for i in e.issues:
        print(f"{i.file}:{i.line} {i.path} {i.code}")
# endregion
