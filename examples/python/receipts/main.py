"""Tamper-evident receipts for agent side effects: canonical JSON, a hash chain and sortable ids.

Twin: examples/ts/receipts/main.ts (prints the same lines).
"""

from __future__ import annotations

from typing import Any

from viewportai.core import UlidIds, canonical_digest, iso_timestamp, jcs_digest
from viewportai.core.testing import FakeClock

# region receipt
clock = FakeClock("2026-11-25T10:00:00Z")
# Deterministic for the example. In production use `UlidIds()`: time plus 80 random bits.
ids = UlidIds(clock=clock, random=lambda n: bytes([7] * n))


def append(chain: list[dict[str, Any]], tool: str, args: dict[str, Any], decision: str) -> list[dict[str, Any]]:
    prev = chain[-1]["digest"] if chain else None
    body = {
        "id": ids.next("rcpt"),
        "at": iso_timestamp(clock.now()),
        "tool": tool,
        "args_digest": jcs_digest(args),  # RFC 8785 JCS digest: tool args are user data (floats, any keys)
        "decision": decision,
        "amount_micro_usd": round(args["amount"] * 1_000_000),  # canonical JSON is integers only
        "prev": prev,
    }
    return [*chain, {**body, "digest": canonical_digest(body, prev)}]


# endregion


# region verify
def first_broken(chain: list[dict[str, Any]]) -> int:
    """The index of the first receipt whose digest or link does not check out, or -1 when the chain is intact."""
    for i, receipt in enumerate(chain):
        body = {k: v for k, v in receipt.items() if k != "digest"}
        prev = chain[i - 1]["digest"] if i > 0 else None
        if body["prev"] != prev or canonical_digest(body, prev) != receipt["digest"]:
            return i
    return -1


# endregion

# region use
chain: list[dict[str, Any]] = []
chain = append(chain, "issue_refund", {"amount": 42.5}, "approved")
clock.advance(1_500)
chain = append(chain, "issue_refund", {"amount": 980}, "denied")
clock.advance(250)
chain = append(chain, "issue_refund", {"amount": 12.25}, "approved")

for r in chain:
    print(f"{r['id']} {r['at']} {r['decision']} {r['digest'][:23]}")
print(f"intact: {str(first_broken(chain) == -1).lower()}")

# Someone edits the denied refund to look approved. The edit breaks its digest.
forged = [{**r, "decision": "approved"} if i == 1 else r for i, r in enumerate(chain)]
print(f"forged chain breaks at receipt {first_broken(forged)}")
# endregion
