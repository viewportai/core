/**
 * Secret arguments in recorded trajectories, identical in Python (`viewportai.core._secrets`).
 *
 * A tool declares a secret argument with `writeOnly: true` in its input schema (pydantic's `SecretStr` and
 * `SecretBytes` emit exactly that). Middleware, gates and the tool see the real value, so a digest covers what runs;
 * every recorded `tool_call` event holds `[redacted hmac:<first 12 hex of HMAC-SHA256(tenant key, value)>]` instead,
 * the marker HITL shows approvers, so one secret reads the same in a trajectory and in an approval: values can be told
 * apart, and without the key nobody can brute-force a low-entropy secret from it.
 *
 * One master key for every package: `VIEWPORT_REDACT_KEY` (`hex:...`, `base64:...` or plain text; at least 32 bytes
 * with at least 16 distinct byte values), else a random key per process. Each tenant gets its own key,
 * HMAC-SHA256(master, "viewport.redact:" + ("t:" + tenant | "none")).
 */

import { jcs } from "./canonical.js";
import { ViewportError } from "./errors.js";
import { sha256Hex } from "./sha256.js";

const encoder = new TextEncoder();
const fromHex = (hex: string): Uint8Array => Uint8Array.from(hex.match(/../g) ?? [], (b) => Number.parseInt(b, 16));

/** HMAC-SHA256 (RFC 2104) of a UTF-8 message, hex. */
export function hmacSha256Hex(key: Uint8Array | string, message: string): string {
  let k = typeof key === "string" ? encoder.encode(key) : key;
  if (k.length > 64) k = fromHex(sha256Hex(k));
  const block = new Uint8Array(64);
  block.set(k);
  const body = encoder.encode(message);
  const inner = new Uint8Array(64 + body.length);
  const outer = new Uint8Array(64 + 32);
  for (let i = 0; i < 64; i++) {
    inner[i] = (block[i] as number) ^ 0x36;
    outer[i] = (block[i] as number) ^ 0x5c;
  }
  inner.set(body, 64);
  outer.set(fromHex(sha256Hex(inner)), 64);
  return sha256Hex(outer);
}

const invalidKey = (why: string) => new ViewportError("core.redact_key_invalid", `redaction key: ${why}`);

/**
 * A master redaction key from its text: `hex:` and an even number of hex digits, `base64:` and canonical padded
 * standard base64, else the text's UTF-8. At least 32 bytes with at least 16 distinct byte values.
 */
export function decodeRedactKey(text: string): Uint8Array {
  let bytes: Uint8Array;
  if (text.startsWith("hex:")) {
    const hex = text.slice(4);
    if (!/^(?:[0-9a-fA-F]{2})+$/.test(hex)) throw invalidKey("hex: needs an even number of hex digits");
    bytes = fromHex(hex);
  } else if (text.startsWith("base64:")) {
    const b64 = text.slice(7);
    if (!/^[A-Za-z0-9+/]*={0,2}$/.test(b64) || b64.length % 4 !== 0) throw invalidKey("base64: is not valid base64");
    const raw = atob(b64); // cannot throw: the alphabet and padding were checked
    if (btoa(raw) !== b64) throw invalidKey("base64: must be canonical padded standard base64");
    bytes = Uint8Array.from(raw, (c) => c.charCodeAt(0));
  } else bytes = encoder.encode(text);
  if (bytes.length < 32) throw invalidKey("needs at least 32 bytes");
  if (new Set(bytes).size < 16) throw invalidKey("needs at least 16 distinct byte values");
  return bytes;
}

/** A tenant's redaction key: HMAC-SHA256(master, "viewport.redact:" + ("t:" + tenant, or "none")). */
export function deriveRedactKey(master: Uint8Array | string, tenant?: string | null): Uint8Array {
  const tag = tenant === null || tenant === undefined ? "none" : `t:${tenant}`;
  return fromHex(hmacSha256Hex(master, `viewport.redact:${tag}`));
}

let processKey: Uint8Array | undefined;

/** The master redaction key: `VIEWPORT_REDACT_KEY` (decoded), else one random key for this process. */
export function redactionKey(): Uint8Array {
  const env = typeof process === "object" ? process.env?.VIEWPORT_REDACT_KEY : undefined;
  if (env) return decodeRedactKey(env);
  if (processKey === undefined) {
    processKey = new Uint8Array(32);
    globalThis.crypto.getRandomValues(processKey);
  }
  return processKey;
}

/** The marker for one secret value: strings as their UTF-8, anything else as its JCS (RFC 8785) text. */
export function redactionMarker(value: unknown, key: Uint8Array | string): string {
  const text = typeof value === "string" ? value : jcs(value);
  return `[redacted hmac:${hmacSha256Hex(key, text).slice(0, 12)}]`;
}

const MAX_DEPTH = 256;
type Schema = Record<string, unknown>;
const isObject = (x: unknown): x is Record<string, unknown> => typeof x === "object" && x !== null && !Array.isArray(x);

/**
 * `value` with every part its schema marks `writeOnly: true` replaced by its marker. Follows local `$ref`s
 * (`#/$defs/...`, `#/definitions/...`), `properties`, `additionalProperties`, `items`, `prefixItems` and the
 * branches of `anyOf`, `oneOf` and `allOf`, at most 256 levels deep. `key` is the tenant's key (`deriveRedactKey`).
 * Returns `value` itself when nothing is secret.
 */
export function maskSecrets(schema: unknown, value: unknown, key: Uint8Array | string): unknown {
  if (!isObject(schema) || !JSON.stringify(schema).includes('"writeOnly":true')) return value;
  const defs = { ...(isObject(schema.definitions) ? schema.definitions : {}), ...(isObject(schema.$defs) ? schema.$defs : {}) };
  const resolve = (node: unknown): Schema | undefined => {
    let s = node;
    for (let hops = 0; isObject(s) && typeof s.$ref === "string" && hops < 32; hops++) {
      const m = /^#\/(?:\$defs|definitions)\/(.+)$/.exec(s.$ref);
      s = m ? defs[m[1] as string] : undefined;
    }
    return isObject(s) ? s : undefined;
  };
  const walk = (node: unknown, v: unknown, depth: number): unknown => {
    const s = resolve(node);
    if (s === undefined || depth > MAX_DEPTH || v === undefined) return v;
    if (s.writeOnly === true && v !== null) return redactionMarker(v, key);
    let out: unknown = v;
    for (const word of ["allOf", "anyOf", "oneOf"]) {
      const branches = s[word];
      if (Array.isArray(branches)) for (const b of branches) out = walk(b, out, depth + 1);
    }
    if (isObject(out)) {
      const props = isObject(s.properties) ? s.properties : {};
      const extra = isObject(s.additionalProperties) ? s.additionalProperties : undefined;
      const copy: Record<string, unknown> = {};
      for (const [name, item] of Object.entries(out)) {
        const sub = Object.hasOwn(props, name) ? props[name] : extra;
        Object.defineProperty(copy, name, {
          value: sub === undefined ? item : walk(sub, item, depth + 1),
          enumerable: true,
          writable: true,
          configurable: true,
        });
      }
      return copy;
    }
    if (Array.isArray(out)) {
      const prefix = Array.isArray(s.prefixItems) ? s.prefixItems : [];
      return out.map((item, i) => {
        const sub = i < prefix.length ? prefix[i] : s.items;
        return sub === undefined ? item : walk(sub, item, depth + 1);
      });
    }
    return out;
  };
  return walk(schema, value, 0);
}
