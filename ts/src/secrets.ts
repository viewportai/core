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
import { hasLoneSurrogate } from "./json.js";
import { resolvePointer, typeMatches } from "./jsonschema.js";
import { tryCompileRegex } from "./regex.js";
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

const invalidKey = (why: string) =>
  new ViewportError("core.redact_key_invalid", `redaction key: ${why}; generate one with: openssl rand -hex 32`);
const HEX_KEY = /^(?:[0-9a-fA-F]{2})+$/;
const BASE64_KEY = /^[A-Za-z0-9+/]*={0,2}$/;

/** Canonical padded standard base64 (it re-encodes to the same text), decoded; else undefined. */
function base64Bytes(text: string): Uint8Array | undefined {
  if (!BASE64_KEY.test(text) || text.length % 4 !== 0) return undefined;
  const raw = atob(text); // cannot throw: the alphabet and padding were checked
  return btoa(raw) === text ? Uint8Array.from(raw, (c) => c.charCodeAt(0)) : undefined;
}

/**
 * A master redaction key from its text, identical in Python (`decode_redact_key`):
 * - `hex:` and an even number of hex digits, or `base64:` and canonical padded standard base64 (prefixes win);
 * - unprefixed, at least 64 hex digits (what `openssl rand -hex 32` prints) are hex, and canonical base64 of at
 *   least 32 bytes (`openssl rand -base64 32`) is base64;
 * - anything else is the text's UTF-8, at least 32 bytes with at least 10 distinct byte values.
 * Decoded keys need at least 32 bytes with at least 16 distinct byte values (random keys always have them).
 */
export function decodeRedactKey(text: string): Uint8Array {
  let bytes: Uint8Array | undefined;
  if (text.startsWith("hex:")) {
    if (!HEX_KEY.test(text.slice(4))) throw invalidKey("hex: needs an even number of hex digits");
    bytes = fromHex(text.slice(4));
  } else if (text.startsWith("base64:")) {
    bytes = base64Bytes(text.slice(7));
    if (bytes === undefined) throw invalidKey("base64: needs canonical padded standard base64");
  } else if (text.length >= 64 && HEX_KEY.test(text)) bytes = fromHex(text);
  else {
    const b64 = base64Bytes(text);
    if (b64 !== undefined && b64.length >= 32) bytes = b64;
  }
  if (bytes === undefined) {
    const utf8 = encoder.encode(text);
    if (utf8.length < 32) throw invalidKey("needs at least 32 bytes");
    if (new Set(utf8).size < 10) throw invalidKey("text needs at least 10 distinct characters");
    return utf8;
  }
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
/** Schema nodes visited per call. Past it the whole value is masked: an analysis that ran out never shows a secret. */
const MAX_STEPS = 100_000;
type Schema = Record<string, unknown>;
const isObject = (x: unknown): x is Record<string, unknown> => typeof x === "object" && x !== null && !Array.isArray(x);
const list = (x: unknown): unknown[] => (Array.isArray(x) ? x : []);
const map = (x: unknown): Record<string, unknown> => (isObject(x) ? x : {});
// Keywords whose value is one schema, a list of schemas, or a map of schemas: every place a schema can sit.
const ONE =
  "not if then else items contains additionalProperties additionalItems unevaluatedProperties unevaluatedItems propertyNames contentSchema".split(
    " ",
  );
const LISTS = "allOf anyOf oneOf prefixItems items".split(" ");
const MAPS = "properties patternProperties dependentSchemas $defs definitions".split(" ");
// Applied to the same value (no input consumed).
const IN_PLACE = "allOf anyOf oneOf not if then else".split(" ");
class Unsure extends Error {}
/** Keywords that assert nothing about a value. */
const ANNOTATION_WORDS = new Set("title description default examples $comment deprecated readOnly $schema $id $anchor".split(" "));
/**
 * A catch-all subschema (`additionalProperties`, `items`, `unevaluated*`) that asserts nothing, such as `{}`, means
 * the same as `true`: it does not cover a value, so with secrets in the schema the value is masked.
 */
const assertive = (x: unknown): unknown => (isObject(x) && Object.keys(x).some((k) => !ANNOTATION_WORDS.has(k)) ? x : undefined);
/** What a value with no JSON form is masked as. */
const NON_JSON = "[non-JSON value]";
const OBJECT_WORDS =
  "properties patternProperties additionalProperties required unevaluatedProperties dependentSchemas propertyNames".split(" ");
const ARRAY_WORDS = "items prefixItems contains unevaluatedItems".split(" ");
const typesOf = (s: Schema): unknown[] => (s.type === undefined ? [] : Array.isArray(s.type) ? s.type : [s.type]);
/** No schema with a `type` admits `v`, and some schema's type or shape keywords say it is the wrong kind of value. */
const mismatch = (all: Schema[], v: unknown): boolean =>
  !all.some((s) => typesOf(s).some((t) => typeMatches(t, v))) &&
  all.some(
    (s) =>
      typesOf(s).length > 0 || (!isObject(v) && OBJECT_WORDS.some((k) => k in s)) || (!Array.isArray(v) && ARRAY_WORDS.some((k) => k in s)),
  );

/**
 * A schema node that marks its value secret: `writeOnly: true`, `x-viewport-secret: true` (a secret a policy names),
 * or `format: "password"`.
 */
const isSecretNode = (o: Record<string, unknown>): boolean =>
  o.writeOnly === true || o["x-viewport-secret"] === true || o.format === "password";
const SECRET_TEXT = ['"writeOnly":true', '"x-viewport-secret":true', '"format":"password"'];
/** @internal Whether a schema marks anything secret (writeOnly, x-viewport-secret, format: password). */
export const hasSecrets = (schema: unknown): boolean => SECRET_TEXT.some((t) => JSON.stringify(schema ?? null).includes(t));

/** How many objects carry `writeOnly: true` anywhere in `node` (`known`: only where a schema can sit). */
function countWriteOnly(node: unknown, known: boolean, refs = false, depth = 0): number {
  if (depth > MAX_DEPTH) throw new Unsure();
  const count = (x: unknown) => countWriteOnly(x, known, refs, depth + 1);
  if (Array.isArray(node)) return known ? 0 : node.reduce((n: number, x) => n + count(x), 0);
  if (!isObject(node)) return 0;
  let n = isSecretNode(node) || (refs && "$ref" in node) ? 1 : 0;
  if (!known) {
    for (const v of Object.values(node)) n += count(v);
    return n;
  }
  for (const k of ONE) if (isObject(node[k])) n += count(node[k]);
  for (const k of LISTS) for (const x of list(node[k])) n += count(x);
  for (const k of MAPS) for (const x of Object.values(map(node[k]))) n += count(x);
  return n;
}

/**
 * `value` with every part its schema marks `writeOnly: true` replaced by its marker. It fails closed: every
 * applicator counts (`properties`, `patternProperties`, `additionalProperties`, `items`, `prefixItems`, `contains`,
 * `allOf`, `anyOf`, `oneOf`, `not`, `if` / `then` / `else`, `dependentSchemas`, the `unevaluated*` keywords) whether
 * or not it would apply, `writeOnly` beside a `$ref` counts, and `$ref` resolves as the validator resolves it (`#`,
 * any local JSON pointer). When the schema cannot be fully analyzed (a `writeOnly` outside any schema position, a
 * `$ref` that does not resolve, `$dynamicRef`, an invalid pattern, more than 256 levels or 100,000 steps) the part
 * that could not be analyzed, or the whole value, becomes one marker. `key` is the tenant's key
 * (`deriveRedactKey`). Returns `value` itself when nothing is secret.
 *
 * With any `writeOnly` in the schema, every value no subschema covers (an undeclared key such as `cardToken` beside
 * `card_token`, an item past the tuple) is masked on every call. `rejected: true` is for arguments that failed
 * validation, where the value may not have the schema's shape at all: then every value of the wrong type for its
 * schema (a JSON string where an object belongs) is masked too.
 */
export function maskSecrets(schema: unknown, value: unknown, key: Uint8Array | string, options: { rejected?: boolean } = {}): unknown {
  const rejected = options.rejected === true;
  if (!isObject(schema) || !SECRET_TEXT.some((t) => JSON.stringify(schema).includes(t))) return value;
  const whole = () => (value === undefined ? value : marker(value));
  let steps = 0;
  // A value with no JSON form (NaN, a bigint, a huge integer) still gets a marker, never an exception: it can come
  // straight from model output, and a rejected call must still be recorded.
  const marker = (v: unknown) => {
    if (v === null) return v;
    try {
      return redactionMarker(v, key);
    } catch {
      return redactionMarker(NON_JSON, key);
    }
  };
  // Every schema that applies to the same value as `nodes`, through $ref and the in-place applicators.
  const expand = (nodes: unknown[]): Schema[] => {
    const out: Schema[] = [];
    const seen = new Set<unknown>();
    const queue = [...nodes];
    while (queue.length > 0) {
      const n = queue.shift();
      if (!isObject(n) || seen.has(n)) continue;
      if (++steps > MAX_STEPS) throw new Unsure();
      seen.add(n);
      out.push(n);
      if ("$dynamicRef" in n || "$recursiveRef" in n) throw new Unsure();
      if ("$ref" in n) {
        const target = typeof n.$ref === "string" ? resolvePointer(schema, n.$ref) : undefined;
        if (target === undefined) throw new Unsure();
        queue.push(target);
      }
      for (const k of IN_PLACE) queue.push(...(Array.isArray(n[k]) ? n[k] : [n[k]]));
      queue.push(...Object.values(map(n.dependentSchemas)));
    }
    return out;
  };
  const walk = (nodes: unknown[], v: unknown, depth: number): unknown => {
    if (v === undefined) return v;
    // No subschema covers this value (an undeclared key, an item past the tuple): with secrets in the schema it may
    // be one under another name, so it is masked on every call.
    if (nodes.length === 0) return marker(v);
    let all: Schema[];
    try {
      if (depth > MAX_DEPTH) throw new Unsure();
      all = expand(nodes);
      // contentSchema and propertyNames are not walked: a secret or any $ref under them masks the value (fail closed).
      if (
        all.some((s) => isSecretNode(s) || countWriteOnly(s.propertyNames, false, true) + countWriteOnly(s.contentSchema, false, true) > 0)
      )
        return marker(v);
      if (rejected && mismatch(all, v)) return marker(v);
    } catch (e) {
      if (e instanceof Unsure) return marker(v);
      throw e;
    }
    if (isObject(v)) {
      const copy: Record<string, unknown> = {};
      for (const [name, item] of Object.entries(v)) {
        const subs: unknown[] = [];
        let unsure = false;
        for (const s of all) {
          const props = map(s.properties);
          let named = Object.hasOwn(props, name);
          if (named) subs.push(props[name]);
          for (const [p, sub] of Object.entries(map(s.patternProperties))) {
            const re = tryCompileRegex(p);
            if (typeof re === "string" || hasLoneSurrogate(name)) unsure = true;
            else if (re.test(name)) {
              named = true;
              subs.push(sub);
            }
          }
          if (!named) subs.push(assertive(s.additionalProperties));
          subs.push(assertive(s.unevaluatedProperties));
        }
        Object.defineProperty(copy, name, {
          value: unsure ? marker(item) : walk(subs.filter(isObject), item, depth + 1),
          enumerable: true,
          writable: true,
          configurable: true,
        });
      }
      return copy;
    }
    if (Array.isArray(v))
      return v.map((item, i) => {
        const subs: unknown[] = [];
        for (const s of all) {
          const prefix = Array.isArray(s.prefixItems) ? s.prefixItems : Array.isArray(s.items) ? s.items : [];
          if (i < prefix.length) subs.push(prefix[i]);
          else subs.push(assertive(Array.isArray(s.items) ? s.additionalItems : s.items));
          subs.push(s.contains, assertive(s.unevaluatedItems));
        }
        return walk(subs.filter(isObject), item, depth + 1);
      });
    return v;
  };
  try {
    // A secret, or a $ref, outside every position the walker resolves (an unknown or future keyword) masks it all.
    if (countWriteOnly(schema, false, true) > countWriteOnly(schema, true, true)) return whole();
  } catch (e) {
    if (e instanceof Unsure) return whole();
    throw e;
  }
  return walk([schema], value, 0);
}
