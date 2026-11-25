import { createHash } from "node:crypto";
import { describe, expect, it } from "vitest";
import { canonicalDigest, canonicalJson, jcs, jcsDigest } from "../src/canonical.js";
import { ViewportError } from "../src/errors.js";

const sha256 = (s: string) => createHash("sha256").update(s, "utf8").digest("hex");

/** Run `f` and return the ViewportError it throws. */
function thrown(f: () => unknown): ViewportError {
  try {
    f();
  } catch (err) {
    expect(err).toBeInstanceOf(ViewportError);
    return err as ViewportError;
  }
  throw new Error("expected a throw");
}

/** An IEEE 754 double from its 16 hex digits, as RFC 8785 Appendix B lists them. */
function double(hex: string): number {
  const view = new DataView(new ArrayBuffer(8));
  view.setBigUint64(0, BigInt(`0x${hex}`));
  return view.getFloat64(0);
}

describe("canonicalJson (receipt rules)", () => {
  it("sorts snake_case keys, drops undefined members and adds no whitespace", () => {
    expect(canonicalJson({ run_id: "r1", amount_micro_usd: 42_500_000, ok: true, note: null, skipped: undefined, tags: ["a", 1] })).toBe(
      '{"amount_micro_usd":42500000,"note":null,"ok":true,"run_id":"r1","tags":["a",1]}',
    );
  });

  it("prints integers at the safe limits and -0 as 0", () => {
    expect(canonicalJson([9007199254740991, -9007199254740991, -0])).toBe("[9007199254740991,-9007199254740991,0]");
  });

  it("escapes minimally and keeps non-ASCII text as UTF-8", () => {
    expect(canonicalJson({ s: 'caf\u{E9} "q" \\ \n \u{1F600}' })).toBe(`{"s":"caf\u{E9} \\"q\\" \\\\ \\n \u{1F600}"}`);
  });

  it.each([
    [{ amount: 42.5 }, "amount: floats are not allowed in canonical JSON; use scaled integers (e.g. micro-USD)"],
    [{ items: [{ n: Number.NaN }] }, "items[0].n: floats are not allowed in canonical JSON; use scaled integers (e.g. micro-USD)"],
    [[9007199254740992], "[0]: integer outside +/-(2^53 - 1)"],
    [{ runId: 1 }, 'value: key "runId" is not ASCII snake_case'],
    [{ "1st": 1 }, 'value: key "1st" is not ASCII snake_case'],
    [{ "caf\u{E9}": 1 }, 'value: key "caf\u{E9}" is not ASCII snake_case'],
    [{ s: "\u{D800}" }, "s: string contains a lone surrogate"],
    [{ s: "x\u{DC00}" }, "s: string contains a lone surrogate"],
    [() => 1, "value: function is not allowed in canonical JSON"],
    [{ at: new Date(0) }, "at: Date is not allowed in canonical JSON"],
    [new Map([["a", 1]]), "value: Map is not allowed in canonical JSON"],
    [10n, "value: bigint is not allowed in canonical JSON"],
  ])("rejects %o", (value, message) => {
    const err = thrown(() => canonicalJson(value));
    expect(err.code).toBe("core.canonical_json_invalid");
    expect(err.message).toBe(message);
  });

  it("reports the offending path in details", () => {
    expect(thrown(() => canonicalJson({ a: { b: [1.5] } })).details).toEqual({ path: "a.b[0]" });
  });
});

describe("canonicalDigest", () => {
  it("is sha256 over the canonical bytes", () => {
    expect(canonicalDigest({ b: 1, a: 2 })).toBe(`sha256:${sha256('{"a":2,"b":1}')}`);
  });

  it("chains with the previous digest, treating null and undefined as the start", () => {
    const first = canonicalDigest({ seq: 1 });
    expect(canonicalDigest({ seq: 1 }, null)).toBe(first);
    expect(canonicalDigest({ seq: 2 }, first)).toBe(`sha256:${sha256(`{"seq":2}${first}`)}`);
    expect(canonicalDigest({ seq: 2 }, first)).not.toBe(canonicalDigest({ seq: 2 }));
  });
});

describe("jcs (RFC 8785)", () => {
  it("canonicalizes the example of section 3.2.2", () => {
    const input = {
      // biome-ignore lint/correctness/noPrecisionLoss: the RFC's input literal, which JSON parsing rounds the same way
      numbers: [333333333.33333329, 1e30, 4.5, 2e-3, 0.000000000000000000000000001],
      string: '\u{20AC}$\u{F}\nA\'B"\\\\"/',
      literals: [null, true, false],
    };
    expect(jcs(input)).toBe(
      `{"literals":[null,true,false],"numbers":[333333333.3333333,1e+30,4.5,0.002,1e-27],"string":"\u{20AC}$\\u000f\\nA'B\\"\\\\\\\\\\"/"}`,
    );
  });

  it("sorts keys by UTF-16 code units, as in section 3.2.3", () => {
    const input = {
      "\u{20AC}": "Euro Sign",
      "\r": "Carriage Return",
      "\u{FB33}": "Hebrew Letter Dalet With Dagesh",
      "1": "One",
      "\u{1F600}": "Emoji: Grinning Face",
      "\u{80}": "Control",
      "\u{F6}": "Latin Small Letter O With Diaeresis",
    };
    const order = ["\r", "1", "\u{80}", "\u{F6}", "\u{20AC}", "\u{1F600}", "\u{FB33}"] as const;
    expect(jcs(input)).toBe(`{${order.map((k) => `${JSON.stringify(k)}:${JSON.stringify(input[k])}`).join(",")}}`);
  });

  it.each([
    ["0000000000000000", "0"],
    ["8000000000000000", "0"],
    ["0000000000000001", "5e-324"],
    ["8000000000000001", "-5e-324"],
    ["7fefffffffffffff", "1.7976931348623157e+308"],
    ["ffefffffffffffff", "-1.7976931348623157e+308"],
    ["4340000000000000", "9007199254740992"],
    ["c340000000000000", "-9007199254740992"],
    ["4430000000000000", "295147905179352830000"],
    ["44b52d02c7e14af5", "9.999999999999997e+22"],
    ["44b52d02c7e14af6", "1e+23"],
    ["44b52d02c7e14af7", "1.0000000000000001e+23"],
    ["444b1ae4d6e2ef4e", "999999999999999700000"],
    ["444b1ae4d6e2ef4f", "999999999999999900000"],
    ["444b1ae4d6e2ef50", "1e+21"],
    ["3eb0c6f7a0b5ed8c", "9.999999999999997e-7"],
    ["3eb0c6f7a0b5ed8d", "0.000001"],
    ["41b3de4355555553", "333333333.3333332"],
    ["41b3de4355555554", "333333333.33333325"],
    ["41b3de4355555555", "333333333.3333333"],
    ["41b3de4355555556", "333333333.3333334"],
    ["41b3de4355555557", "333333333.33333343"],
    ["becbf647612f3696", "-0.0000033333333333333333"],
    ["43143ff3c1cb0959", "1424953923781206.2"],
  ])("serializes the Appendix B number %s as %s", (hex, text) => {
    expect(jcs(double(hex))).toBe(text);
  });

  it("allows any keys and floats, unlike canonicalJson", () => {
    expect(jcs({ camelCase: 1.5, "with space": [] })).toBe('{"camelCase":1.5,"with space":[]}');
  });

  it.each([
    [Number.NaN, "value: NaN is not JSON"],
    [{ a: [Number.NEGATIVE_INFINITY] }, "a[0]: -Infinity is not JSON"],
    [{ s: "\u{DBFF}" }, "s: string contains a lone surrogate"],
    [{ "\u{DC00}": 1 }, 'value: key "\\udc00" contains a lone surrogate'],
    [{ when: new Date(0) }, "when: Date is not JSON"],
    [undefined, "value: undefined is not JSON"],
    [Symbol("s"), "value: symbol is not JSON"],
  ])("rejects %o with core.jcs_invalid", (value, message) => {
    const err = thrown(() => jcs(value));
    expect(err.code).toBe("core.jcs_invalid");
    expect(err.message).toBe(message);
  });

  it("digests the JCS bytes", () => {
    expect(jcsDigest({ b: 0.5, a: "\u{1F600}" })).toBe(`sha256:${sha256('{"a":"\u{1F600}","b":0.5}')}`);
  });
});
