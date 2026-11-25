/**
 * `@viewportai/core/yaml`: YAML for authored documents, identical to Python's `viewportai.core.yaml`.
 *
 * - YAML 1.2 core schema: `yes`/`no`/`on` are strings, `0o17` and `0x1F` are integers, `~`/`null`/empty are null.
 * - Strict: duplicate keys, merge keys (`<<`), custom tags, complex keys, `.inf`/`.nan`, integers outside
 *   +/-(2^53 - 1) and multiple documents are errors with a line and column.
 * - Keys are always strings: the key's text (`1: a` gives `"1"`).
 * - Aliases expand (copies, not shared references), capped at 10,000 aliased nodes against expansion attacks.
 * - `locate(path)` maps any path in the value back to a 1-based line and column (in code points) for issues.
 */

import { isAlias, isMap, isScalar, isSeq, LineCounter, type Node, parseAllDocuments, type Scalar } from "yaml";
import { SpecError, type SpecIssue } from "../errors.js";
import { MAX_SAFE_INTEGER } from "../json.js";
import { formatPath, type PathSegment } from "../path.js";
import type { SpecSource } from "../schema/index.js";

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
export function loadYaml<T = unknown>(text: string, options: LoadYamlOptions = {}): YamlDocument<T> {
  const lines = new LineCounter();
  const docs = parseAllDocuments(text, {
    schema: "failsafe",
    uniqueKeys: false,
    merge: false,
    // Leave !!set, !!omap and other known tags to core, which rejects them, instead of the library interpreting them.
    resolveKnownTags: false,
    version: "1.2",
    strict: true,
    lineCounter: lines,
    prettyErrors: false,
  });
  const lineStarts = [0];
  for (let i = 0; i < text.length; i++) if (text[i] === "\n") lineStarts.push(i + 1);
  const pos = (offset: number): SourcePosition => {
    let lo = 0;
    let hi = lineStarts.length - 1;
    while (lo < hi) {
      const mid = (lo + hi + 1) >> 1;
      if ((lineStarts[mid] as number) <= offset) lo = mid;
      else hi = mid - 1;
    }
    const start = lineStarts[lo] as number;
    return { line: lo + 1, column: Array.from(text.slice(start, offset)).length + 1 };
  };
  const fail = (issue: Omit<SpecIssue, "file">): never => {
    throw new SpecError([{ ...issue, ...(options.file !== undefined ? { file: options.file } : {}) }], {
      code: "core.yaml_invalid",
      ...(options.file !== undefined ? { subject: options.file } : {}),
    });
  };

  const list = Array.isArray(docs) ? docs : [docs];
  if (list.length > 1) {
    const second = list[1]?.range[0] ?? 0;
    fail({ path: "", code: "multiple_documents", message: "expected one YAML document", ...pos(second) });
  }
  const doc = list[0];
  for (const e of doc?.errors ?? []) fail({ path: "", code: "yaml_syntax", message: e.message.split("\n")[0] as string, ...pos(e.pos[0]) });

  const locations = new Map<string, { key?: SourcePosition; value: SourcePosition }>();
  const anchors = new Map<string, Node>();
  let aliased = 0;

  const convert = (node: Node | null | undefined, path: PathSegment[], alias: SourcePosition | undefined): unknown => {
    const here = alias ?? (node?.range ? pos(node.range[0]) : { line: 1, column: 1 });
    const loc = locations.get(formatPath(path));
    locations.set(formatPath(path), loc?.key ? { key: loc.key, value: here } : { value: here });
    if (alias !== undefined && ++aliased > MAX_ALIAS_NODES)
      throw new Fail({
        path: formatPath(path),
        code: "alias_limit",
        message: `aliases expand to more than ${MAX_ALIAS_NODES} nodes`,
        ...here,
      });
    if (node === null || node === undefined) return null;
    if (isAlias(node)) {
      const target = anchors.get(node.source);
      if (!target) throw new Fail({ path: formatPath(path), code: "yaml_syntax", message: `unknown alias *${node.source}`, ...here });
      return convert(target, path, here);
    }
    if (node.anchor && alias === undefined) anchors.set(node.anchor, node);
    const tag = node.tag;
    if (isMap(node)) {
      if (tag !== undefined && tag !== `${TAG}map`) throw unsupportedTag(tag, path, here);
      const out: Record<string, unknown> = {};
      const seen = new Map<string, SourcePosition>();
      for (const pair of node.items) {
        const k = pair.key as Node | null;
        const kpos = alias ?? (k?.range ? pos(k.range[0]) : here);
        if (k !== null && !isScalar(k))
          throw new Fail({ path: formatPath(path), code: "complex_key", message: "keys must be scalars", ...kpos });
        const scalar = k as Scalar | null;
        const key = scalar === null ? "" : String(scalar.value);
        if (scalar !== null && scalar.type === "PLAIN" && key === "<<" && scalar.tag === undefined)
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
        if (scalar?.anchor && alias === undefined) anchors.set(scalar.anchor, scalar);
        out[key] = convert(pair.value as Node | null, childPath, alias);
      }
      return out;
    }
    if (isSeq(node)) {
      if (tag !== undefined && tag !== `${TAG}seq`) throw unsupportedTag(tag, path, here);
      return node.items.map((item, i) => convert(item as Node | null, [...path, i], alias));
    }
    if (isScalar(node)) return scalarValue(node, path, here);
    throw new Fail({ path: formatPath(path), code: "yaml_syntax", message: "unsupported node", ...here });
  };

  let value: unknown;
  try {
    value = doc?.contents ? convert(doc.contents as Node, [], undefined) : null;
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

const unsupportedTag = (tag: string, path: PathSegment[], at: SourcePosition) =>
  new Fail({
    path: formatPath(path),
    code: "unsupported_tag",
    message: `unsupported tag ${tag.startsWith(TAG) ? `!!${tag.slice(TAG.length)}` : tag}`,
    ...at,
  });

function scalarValue(node: Scalar, path: PathSegment[], at: SourcePosition): unknown {
  const text = String(node.value);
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
    if (FLOAT.test(text)) return number(Number(text));
    if (SPECIAL.test(text)) throw notJson();
    return undefined;
  };
  if (tag === undefined) {
    if (node.type !== "PLAIN") return text;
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
