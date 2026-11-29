import { readFileSync } from "node:fs";
import { describe, expect, it } from "vitest";
import { canonicalDigest } from "../src/canonical.js";
import { ViewportError } from "../src/errors.js";
import type { Event, ToolCallEvent } from "../src/generated/types.js";
import { decodeRedactKey, deriveRedactKey, maskSecrets, redactionMarker } from "../src/secrets.js";
import { withSink } from "../src/sink.js";
import { defineTool, toolMiddleware } from "../src/tool.js";

const _keyHex = (bytes: Uint8Array): string => Array.from(bytes, (b) => b.toString(16).padStart(2, "0")).join("");
const read = (name: string) => JSON.parse(readFileSync(new URL(`../../spec/conformance/secrets/${name}`, import.meta.url), "utf8"));
const vectors = read("mask.json") as {
  key: string;
  cases: Array<{ name: string; schema: unknown; value: unknown; expect: unknown; rejected?: boolean }>;
};
const keys = read("keys.json") as {
  decode: Array<{ text: string; bytes_hex: string }>;
  invalid: Array<{ text: string; code: string; message: string }>;
  derive: Array<{ master: string; tenant: string | null; key_hex: string }>;
  markers: Array<{ master: string; tenant: string | null; value: unknown; marker: string }>;
};

describe("secret masking vectors (shared with Python)", () => {
  for (const c of vectors.cases)
    it(c.name, () => expect(maskSecrets(c.schema, c.value, vectors.key, { rejected: c.rejected === true })).toEqual(c.expect));
  it("returns the value itself when nothing is secret", () => {
    const value = { a: "b" };
    expect(maskSecrets({ type: "object" }, value, "k")).toBe(value);
  });
});

describe("shared redaction keys (core and HITL, both languages)", () => {
  for (const c of keys.decode) it(`decodes ${c.text.slice(0, 20)}`, () => expect(_keyHex(decodeRedactKey(c.text))).toBe(c.bytes_hex));
  for (const c of keys.invalid)
    it(`refuses ${c.text.slice(0, 20)}`, () => {
      let err: unknown;
      try {
        decodeRedactKey(c.text);
      } catch (e) {
        err = e;
      }
      expect(err).toBeInstanceOf(ViewportError);
      expect([(err as ViewportError).code, (err as ViewportError).message]).toEqual([c.code, c.message]);
    });
  it("decodes generated keys every time (`openssl rand -hex 32` or `-base64 32`, pasted bare)", () => {
    for (let i = 0; i < 1000; i++) {
      const bytes = new Uint8Array(32);
      crypto.getRandomValues(bytes);
      expect(decodeRedactKey(_keyHex(bytes))).toHaveLength(32);
      expect(decodeRedactKey(btoa(String.fromCharCode(...bytes)))).toHaveLength(32);
    }
  });
  it("derives tenant keys and markers", () => {
    for (const c of keys.derive) expect(_keyHex(deriveRedactKey(decodeRedactKey(c.master), c.tenant))).toBe(c.key_hex);
    for (const c of keys.markers) expect(redactionMarker(c.value, deriveRedactKey(decodeRedactKey(c.master), c.tenant))).toBe(c.marker);
  });
});

describe("recorded tool calls", () => {
  it("run and digest the real secret, and no recorded event holds it", async () => {
    const ran: string[] = [];
    const digests: string[] = [];
    const charge = defineTool({
      name: "charge",
      input_schema: {
        type: "object",
        properties: {
          card: {
            type: "object",
            properties: { holder: { type: "string" }, number: { type: "string", writeOnly: true } },
            required: ["holder", "number"],
          },
        },
        required: ["card"],
      } as const,
      execute: (args: { card: { number: string } }) => {
        ran.push(args.card.number);
        return "ok";
      },
    });
    const gate = toolMiddleware(async (call, next) => {
      digests.push(canonicalDigest(call.args));
      return next();
    });
    const gated = gate(charge);
    const events: Event[] = [];
    const numbers = ["4111111111111111", "5500000000000004"];
    await withSink({ emit: (e: Event) => events.push(e), start: (e: Event) => events.push(e) }, async () => {
      for (const n of numbers) await gated.execute({ card: { holder: "Ann", number: n } });
    });
    expect(ran).toEqual(numbers);
    expect(digests).toEqual(numbers.map((n) => canonicalDigest({ card: { holder: "Ann", number: n } })));
    const calls = events.filter((e): e is ToolCallEvent => e.type === "tool_call");
    expect(calls).toHaveLength(4);
    for (const e of calls) for (const n of numbers) expect(JSON.stringify(e)).not.toContain(n);
    const markers = calls.map((e) => (e.args as { card: { number: string } }).card.number);
    for (const m of markers) expect(m).toMatch(/^\[redacted hmac:[0-9a-f]{12}\]$/);
    expect(new Set(markers).size).toBe(2);
  });
});
