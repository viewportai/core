// Tamper-evident receipts for agent side effects: canonical JSON, a hash chain and sortable ids.
// Twin: examples/python/receipts/main.py (prints the same lines).
import { canonicalDigest, isoTimestamp, jcsDigest, UlidIds } from "@viewportai/core";
import { FakeClock } from "@viewportai/core/testing";

// #region receipt
interface Receipt {
  id: string;
  at: string;
  tool: string;
  args_digest: string; // RFC 8785 JCS digest: tool args are user data (floats, any keys)
  decision: "approved" | "denied";
  amount_micro_usd: number; // receipts are canonical JSON: integers only, so money is micro-USD
  prev: string | null;
  digest: string;
}

const clock = new FakeClock("2026-11-25T10:00:00Z");
// Deterministic for the example. In production use `new UlidIds()`: time plus 80 random bits.
const ids = new UlidIds({ clock, random: (bytes) => bytes.fill(7) });

function append(chain: Receipt[], tool: string, args: { amount: number }, decision: Receipt["decision"]): Receipt[] {
  const prev = chain.at(-1)?.digest ?? null;
  const body = {
    id: ids.next("rcpt"),
    at: isoTimestamp(clock.now()),
    tool,
    args_digest: jcsDigest(args),
    decision,
    amount_micro_usd: Math.round(args.amount * 1_000_000),
    prev,
  };
  return [...chain, { ...body, digest: canonicalDigest(body, prev) }];
}
// #endregion

// #region verify
/** The index of the first receipt whose digest or link does not check out, or -1 when the chain is intact. */
function firstBroken(chain: Receipt[]): number {
  return chain.findIndex(({ digest, ...body }, i) => {
    const prev = i === 0 ? null : (chain[i - 1] as Receipt).digest;
    return body.prev !== prev || canonicalDigest(body, prev) !== digest;
  });
}
// #endregion

// #region use
let chain: Receipt[] = [];
chain = append(chain, "issue_refund", { amount: 42.5 }, "approved");
clock.advance(1_500);
chain = append(chain, "issue_refund", { amount: 980 }, "denied");
clock.advance(250);
chain = append(chain, "issue_refund", { amount: 12.25 }, "approved");

for (const r of chain) console.log(`${r.id} ${r.at} ${r.decision} ${r.digest.slice(0, 23)}`);
console.log(`intact: ${firstBroken(chain) === -1}`);

// Someone edits the denied refund to look approved. The edit breaks its digest.
const forged = chain.map((r, i) => (i === 1 ? { ...r, decision: "approved" as const } : r));
console.log(`forged chain breaks at receipt ${firstBroken(forged)}`);
// #endregion
