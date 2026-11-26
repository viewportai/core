/**
 * `@viewportai/core/yaml`: YAML for authored documents, identical to Python's `viewportai.core.yaml`.
 *
 * - One parser for the Viewport YAML subset, written identically in both languages (`./parse.ts`), so a document
 *   loads to the same value in both or is refused by both. No YAML library at runtime.
 * - YAML 1.2 core schema: `yes`/`no`/`on` are strings, `0o17` and `0x1F` are integers, `~`/`null`/empty are null.
 * - Strict: duplicate keys, merge keys (`<<`), custom tags, complex and explicit keys, directives, `.inf`/`.nan`,
 *   integers outside +/-(2^53 - 1) and multiple documents are errors with a line and column.
 * - Keys are always strings: the key's text (`1: a` gives `"1"`).
 * - One leading BOM is dropped and CRLF read as LF first. No tabs anywhere (write `\t` in a double-quoted value),
 *   no other carriage return, no control or line-separator characters: refused before parsing.
 * - Aliases expand (copies, not shared references), capped at 10,000 aliased nodes against expansion attacks. An
 *   alias inside the node it names (`a: &a [*a]`) is an error, and so is nesting deeper than 256 levels. Documents
 *   are at most MAX_YAML_LENGTH and values at most MAX_SCALAR_LENGTH code points.
 * - `__proto__` is an ordinary key, never the object's prototype.
 * - `locate(path)` maps any path in the value back to a 1-based line and column (in code points) for issues.
 */

import { SpecError, type SpecIssue } from "../errors.js";
import { MAX_SAFE_INTEGER } from "../json.js";
import { formatPath, type PathSegment } from "../path.js";
import type { SpecSource } from "../schema/index.js";
import { MAX_DEPTH, MAX_SCALAR_LENGTH, parseYaml, YamlParseError, type YNode } from "./parse.js";

export { MAX_DEPTH, MAX_SCALAR_LENGTH };

export interface SourcePosition {
  /** 1-based. */
  line: number;
  /** 1-based, in Unicode code points. */
  column: number;
}

export interface YamlDocument<T = unknown> extends SpecSource {
  readonly value: T;
  readonly file?: string;
  /** Where the value (or its key) at `path` was written. */
  locate(path: readonly PathSegment[], part?: "key" | "value"): SourcePosition | undefined;
}

export interface LoadYamlOptions {
  /** Reported on issues. */
  file?: string;
}

/** Most aliased nodes one document may expand to. */
export const MAX_ALIAS_NODES = 10_000;

/** Longest document, in code points. */
export const MAX_YAML_LENGTH = 2_097_152;

const TAG = "tag:yaml.org,2002:";
const NULL = /^(?:~|null|Null|NULL|)$/;
const BOOL = /^(?:true|True|TRUE|false|False|FALSE)$/;
const INT10 = /^[-+]?[0-9]+$/;
const INT8 = /^0o[0-7]+$/;
const INT16 = /^0x[0-9a-fA-F]+$/;
const FLOAT = /^[-+]?(?:\.[0-9]+|[0-9]+(?:\.[0-9]*)?)(?:[eE][-+]?[0-9]+)?$/;
const SPECIAL = /^(?:[-+]?\.(?:inf|Inf|INF)|\.(?:nan|NaN|NAN))$/;

class Fail extends Error {
  constructor(readonly issue: Omit<SpecIssue, "file">) {
    super(issue.message);
  }
}

/** Parse one YAML document. Throws `SpecError` (`core.yaml_invalid`) with line and column. */
export function loadYaml<T = unknown>(source: string, options: LoadYamlOptions = {}): YamlDocument<T> {
  // One leading byte order mark is dropped and CRLF becomes LF before anything else, and a final line break is added
  // when missing. Positions are in that text.
  const lf = (source.startsWith("\uFEFF") ? source.slice(1) : source).replace(/\r\n/g, "\n");
  const text = lf === "" || lf.endsWith("\n") ? lf : `${lf}\n`;
  const fail = (issue: Omit<SpecIssue, "file">): never => {
    throw new SpecError([{ ...issue, ...(options.file !== undefined ? { file: options.file } : {}) }], {
      code: "core.yaml_invalid",
      ...(options.file !== undefined ? { subject: options.file } : {}),
    });
  };
  if (text.length > MAX_YAML_LENGTH && Array.from(text).length > MAX_YAML_LENGTH)
    fail({ path: "", code: "size_limit", message: `a document longer than ${MAX_YAML_LENGTH} characters`, line: 1, column: 1 });
  const lineStarts = [0];
  for (let i = 0; i < text.length; i++) if (text[i] === "\n") lineStarts.push(i + 1);
  const lowSurrogates = new Map<number, Uint32Array>();
  const pos = (offset: number): SourcePosition => {
    let lo = 0;
    let hi = lineStarts.length - 1;
    while (lo < hi) {
      const mid = (lo + hi + 1) >> 1;
      if ((lineStarts[mid] as number) <= offset) lo = mid;
      else hi = mid - 1;
    }
    const start = lineStarts[lo] as number;
    // Columns count code points: subtract the low surrogates of astral characters before `offset` on this line.
    // Counted once per line and cached, so long one-line flow documents stay linear.
    let lows = lowSurrogates.get(lo);
    if (lows === undefined) {
      const end = (lineStarts[lo + 1] as number | undefined) ?? text.length;
      lows = new Uint32Array(end - start + 1);
      for (let i = start; i < end; i++) {
        const c = text.charCodeAt(i);
        (lows as Uint32Array)[i - start + 1] =
          ((lows as Uint32Array)[i - start] as number) +
          (c >= 0xdc00 && c <= 0xdfff && i > start && (text.charCodeAt(i - 1) & 0xfc00) === 0xd800 ? 1 : 0);
      }
      lowSurrogates.set(lo, lows);
    }
    const units = offset - start;
    return { line: lo + 1, column: units - ((lows[units] as number | undefined) ?? 0) + 1 };
  };
  const early = prescan(text);
  if (early) fail({ path: "", code: early.code, message: early.message, ...pos(early.index) });
  let root: YNode | null;
  try {
    root = parseYaml(text);
  } catch (err) {
    if (err instanceof YamlParseError) return fail({ path: "", code: err.code, message: err.message, ...pos(err.index) });
    throw err;
  }

  const locations = new Map<string, { key?: SourcePosition; value: SourcePosition }>();
  const anchors = new Map<string, YNode>();
  const expanding = new Set<string>();
  let aliased = 0;

  const convert = (node: YNode, path: PathSegment[], alias: SourcePosition | undefined, depth: number): unknown => {
    const here = alias ?? pos(node.at);
    if ((node.kind === "map" || node.kind === "seq") && depth >= MAX_DEPTH)
      throw new Fail({ path: formatPath(path), code: "nesting_limit", message: `nesting deeper than ${MAX_DEPTH} levels`, ...here });
    const loc = locations.get(formatPath(path));
    locations.set(formatPath(path), loc?.key ? { key: loc.key, value: here } : { value: here });
    if (alias !== undefined && ++aliased > MAX_ALIAS_NODES)
      throw new Fail({
        path: formatPath(path),
        code: "alias_limit",
        message: `aliases expand to more than ${MAX_ALIAS_NODES} nodes`,
        ...here,
      });
    if (node.kind === "alias") {
      const target = anchors.get(node.value);
      if (!target) throw new Fail({ path: formatPath(path), code: "yaml_syntax", message: `unknown alias *${node.value}`, ...here });
      if (expanding.has(node.value))
        throw new Fail({
          path: formatPath(path),
          code: "alias_recursive",
          message: `alias *${node.value} refers to a node that contains it`,
          ...here,
        });
      expanding.add(node.value);
      try {
        return convert(target, path, here, depth);
      } finally {
        expanding.delete(node.value);
      }
    }
    if (node.anchor !== undefined && alias === undefined) anchors.set(node.anchor, node);
    if (node.anchor !== undefined && alias === undefined && node.kind !== "scalar") {
      expanding.add(node.anchor);
      try {
        return collection(node, path, alias, depth, here);
      } finally {
        expanding.delete(node.anchor);
      }
    }
    return collection(node, path, alias, depth, here);
  };

  const collection = (
    node: YNode,
    path: PathSegment[],
    alias: SourcePosition | undefined,
    depth: number,
    here: SourcePosition,
  ): unknown => {
    const tag = node.tag;
    if (node.kind === "map") {
      if (tag !== undefined && tag !== `${TAG}map`) throw unsupportedTag(tag, path, here);
      const out: Record<string, unknown> = {};
      const seen = new Map<string, SourcePosition>();
      for (let i = 0; i < node.items.length; i += 2) {
        const k = node.items[i] as YNode;
        const kpos = alias ?? pos(k.at);
        if (k.kind !== "scalar") throw new Fail({ path: formatPath(path), code: "complex_key", message: "keys must be scalars", ...kpos });
        const key = k.value;
        if (key === "" && k.plain)
          throw new Fail({ path: formatPath(path), code: "yaml_syntax", message: "a key cannot be empty", ...kpos });
        if ((k.plain && key === "<<" && k.tag === undefined) || k.tag === `${TAG}merge`)
          throw new Fail({
            path: formatPath([...path, key]),
            code: "merge_key",
            message: "merge keys (<<) are not supported; repeat the fields or use an alias",
            ...kpos,
          });
        const first = seen.get(key);
        if (first)
          throw new Fail({
            path: formatPath([...path, key]),
            code: "duplicate_key",
            message: `duplicate key ${JSON.stringify(key)} (first at line ${first.line})`,
            ...kpos,
          });
        seen.set(key, kpos);
        const childPath = [...path, key];
        locations.set(formatPath(childPath), { key: kpos, value: kpos });
        if (k.anchor !== undefined && alias === undefined) anchors.set(k.anchor, k);
        // defineProperty, not assignment: `__proto__` is data here, never the object's prototype.
        Object.defineProperty(out, key, {
          value: convert(node.items[i + 1] as YNode, childPath, alias, depth + 1),
          enumerable: true,
          writable: true,
          configurable: true,
        });
      }
      return out;
    }
    if (node.kind === "seq") {
      if (tag !== undefined && tag !== `${TAG}seq`) throw unsupportedTag(tag, path, here);
      return node.items.map((item, i) => convert(item, [...path, i], alias, depth + 1));
    }
    return scalarValue(node, path, here);
  };

  let value: unknown = null;
  try {
    if (root !== null) value = convert(root, [], undefined, 0);
  } catch (err) {
    if (err instanceof Fail) fail(err.issue);
    throw err;
  }
  return {
    value: value as T,
    ...(options.file !== undefined ? { file: options.file } : {}),
    locate(path, part = "value") {
      const loc = locations.get(formatPath(path));
      return loc ? (part === "key" ? (loc.key ?? loc.value) : loc.value) : undefined;
    },
  };
}

/**
 * YAML 1.2 c-printable minus the characters parsers treat differently as line breaks (U+0085, U+2028, U+2029), and
 * minus any carriage return left after CRLF became LF.
 */
const UNSAFE = /[^\t\n\x20-\x7E\xA0-\uD7FF\uE000-\uFFFD\u{10000}-\u{10FFFF}]|[\u2028\u2029]/u;

/**
 * Checks before parsing, identical in Python (`_prescan`): characters outside the allowed set, a byte order mark
 * anywhere (one leading one was already dropped), a tab anywhere (write `\t` in a double-quoted value), and nesting
 * past MAX_DEPTH counted cheaply on the raw text (every bracket, and the `-` indicators opening a line).
 */
function prescan(text: string): { index: number; code: string; message: string } | undefined {
  const bad = UNSAFE.exec(text);
  if (bad) {
    const cp = (bad[0].codePointAt(0) as number).toString(16).toUpperCase().padStart(4, "0");
    return {
      index: bad.index,
      code: "yaml_syntax",
      message: `character U+${cp} is not allowed in YAML here; escape it in a double-quoted string`,
    };
  }
  const bom = text.indexOf("\uFEFF");
  if (bom >= 0) return { index: bom, code: "yaml_syntax", message: "a byte order mark (U+FEFF) is only allowed at the start" };
  const tab = text.indexOf("\t");
  if (tab >= 0)
    return { index: tab, code: "yaml_syntax", message: 'tabs are not allowed; use spaces, or write "\\t" in a double-quoted value' };
  for (const m of text.matchAll(/^(?: *-(?= ))+/gm))
    if (m[0].split("-").length - 1 > MAX_DEPTH)
      return { index: m.index, code: "nesting_limit", message: `nesting deeper than ${MAX_DEPTH} levels` };
  let depth = 0;
  for (let i = 0; i < text.length; i++) {
    const c = text[i];
    if (c === "[" || c === "{") {
      if (++depth > MAX_DEPTH) return { index: i, code: "nesting_limit", message: `nesting deeper than ${MAX_DEPTH} levels` };
    } else if ((c === "]" || c === "}") && depth > 0) depth--;
  }
  return undefined;
}

const unsupportedTag = (tag: string, path: PathSegment[], at: SourcePosition) =>
  new Fail({
    path: formatPath(path),
    code: "unsupported_tag",
    message: `unsupported tag ${tag.startsWith(TAG) ? `!!${tag.slice(TAG.length)}` : tag}`,
    ...at,
  });

function scalarValue(node: YNode, path: PathSegment[], at: SourcePosition): unknown {
  const text = node.value;
  const tag = node.tag;
  const where = formatPath(path);
  const notJson = () => new Fail({ path: where, code: "not_json", message: `${text} is not representable in JSON`, ...at });
  const number = (n: number) => {
    if (Number.isInteger(n) && Math.abs(n) > MAX_SAFE_INTEGER)
      throw new Fail({ path: where, code: "unsafe_integer", message: "integer outside +/-(2^53 - 1); quote it as a string", ...at });
    return n === 0 ? 0 : n; // no -0
  };
  const int = (): number | undefined => {
    if (INT10.test(text)) {
      const big = BigInt(text);
      if (big > BigInt(MAX_SAFE_INTEGER) || big < -BigInt(MAX_SAFE_INTEGER))
        throw new Fail({ path: where, code: "unsafe_integer", message: "integer outside +/-(2^53 - 1); quote it as a string", ...at });
      return number(Number(big));
    }
    if (INT8.test(text)) return number(Number.parseInt(text.slice(2), 8));
    if (INT16.test(text)) return number(Number.parseInt(text.slice(2), 16));
    return undefined;
  };
  const float = (): number | undefined => {
    if (FLOAT.test(text)) {
      const n = Number(text);
      if (!Number.isFinite(n)) throw notJson();
      return number(n);
    }
    if (SPECIAL.test(text)) throw notJson();
    return undefined;
  };
  if (tag === undefined) {
    if (!node.plain) return text;
    if (NULL.test(text)) return null;
    if (BOOL.test(text)) return text[0] === "t" || text[0] === "T";
    return int() ?? float() ?? text;
  }
  const bad = (kind: string) =>
    new Fail({ path: where, code: "tag_mismatch", message: `${JSON.stringify(text)} is not a valid !!${kind}`, ...at });
  switch (tag) {
    case "!":
    case `${TAG}str`:
      return text;
    case `${TAG}null`:
      if (NULL.test(text)) return null;
      throw bad("null");
    case `${TAG}bool`:
      if (BOOL.test(text)) return text[0] === "t" || text[0] === "T";
      throw bad("bool");
    case `${TAG}int`: {
      const n = int();
      if (n === undefined) throw bad("int");
      return n;
    }
    case `${TAG}float`: {
      const n = int() ?? float();
      if (n === undefined) throw bad("float");
      return n;
    }
  }
  throw unsupportedTag(tag, path, at);
}
