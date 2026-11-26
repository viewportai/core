/**
 * `@viewportai/core/yaml`: YAML for authored documents, identical to Python's `viewportai.core.yaml`.
 *
 * - YAML 1.2 core schema: `yes`/`no`/`on` are strings, `0o17` and `0x1F` are integers, `~`/`null`/empty are null.
 * - Strict: duplicate keys, merge keys (`<<`), custom tags, complex keys, `.inf`/`.nan`, integers outside
 *   +/-(2^53 - 1) and multiple documents are errors with a line and column.
 * - Keys are always strings: the key's text (`1: a` gives `"1"`).
 * - No tabs anywhere (write `\t` in a double-quoted value), no bare carriage return, no control or line-separator
 *   characters, flow nesting at most 256: refused before parsing, identically in Python.
 * - Aliases expand (copies, not shared references), capped at 10,000 aliased nodes against expansion attacks. An
 *   alias inside the node it names (`a: &a [*a]`) is an error, and so is nesting deeper than 256 levels.
 * - `__proto__` is an ordinary key, never the object's prototype.
 * - `locate(path)` maps any path in the value back to a 1-based line and column (in code points) for issues.
 */

import { isAlias, isMap, isScalar, isSeq, Lexer, LineCounter, type Node, parseAllDocuments, type Scalar, visit } from "yaml";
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

/** Deepest nesting of mappings and sequences a document may have. */
export const MAX_DEPTH = 256;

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
  // when missing (the parsers disagree on a block scalar that ends the file without one). Positions are in that text.
  const lf = (source.startsWith("\uFEFF") ? source.slice(1) : source).replace(/\r\n/g, "\n");
  const text = lf === "" || lf.endsWith("\n") ? lf : `${lf}\n`;
  const early = prescan(text);
  if (early) {
    const before = text.slice(0, early.index);
    const line = before.split("\n").length;
    const column = Array.from(before.slice(before.lastIndexOf("\n") + 1)).length + 1;
    throw new SpecError(
      [{ path: "", code: early.code, message: early.message, line, column, ...(options.file !== undefined ? { file: options.file } : {}) }],
      {
        code: "core.yaml_invalid",
        ...(options.file !== undefined ? { subject: options.file } : {}),
      },
    );
  }
  const lines = new LineCounter();
  const fail = (issue: Omit<SpecIssue, "file">): never => {
    throw new SpecError([{ ...issue, ...(options.file !== undefined ? { file: options.file } : {}) }], {
      code: "core.yaml_invalid",
      ...(options.file !== undefined ? { subject: options.file } : {}),
    });
  };
  const nestingLimit = { path: "", code: "nesting_limit", message: `nesting deeper than ${MAX_DEPTH} levels`, line: 1, column: 1 };
  let parsed: ReturnType<typeof parseAllDocuments>;
  try {
    parsed = parseAllDocuments(text, {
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
  } catch (err) {
    // The parser recurses per level; a pathologically deep document overflows the stack before core can count.
    if (err instanceof RangeError) return fail(nestingLimit);
    throw err;
  }
  const docs = parsed;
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
  const list = Array.isArray(docs) ? docs : [docs];
  const doc = list[0];
  // A syntax error comes first, as in Python, whose parser stops at it before seeing a second document.
  const error = list.flatMap((d) => d.errors)[0];
  if (error) {
    if (error.message.includes("Maximum call stack")) fail(nestingLimit);
    const open = unclosed(text);
    if (open) fail({ path: "", code: "yaml_syntax", message: open.message, ...pos(open.index) });
    fail({ path: "", code: "yaml_syntax", message: error.message.split("\n")[0] as string, ...pos(error.pos[0]) });
  }
  if (list.length > 1) {
    const second = list[1]?.range?.[0] ?? 0;
    fail({ path: "", code: "multiple_documents", message: "expected one YAML document", ...pos(second) });
  }
  // Tag and block-scalar shapes the parsers read differently, checked on the tokens this parser produced (Python checks
  // its own): a tag is `!!name` or `!name` with its value on the same line, and a block scalar is never the document.
  // `shape` is the text with quoted values, block scalar bodies and comments blanked out (from this parser's own tokens;
  // Python blanks from its own), so the shape rules below never match inside a value.
  const shape = text.split("");
  const blank = (from: number, to: number) => {
    for (let i = from; i < to; i++) if (shape[i] !== " " && shape[i] !== "\n") shape[i] = "x";
  };
  let offset = 0;
  let scalar = false;
  let header = false;
  for (const token of new Lexer().lex(text)) {
    if (token === "\x02" || token === "\x18" || token === "\x1f") {
      scalar = token === "\x1f";
      continue;
    }
    if (token[0] === '"' || token[0] === "'") {
      // A quote this parser closed early (it recovers by splitting the line) or an escaped line break before a blank
      // line (this parser drops the blank line): Python reads both differently.
      if (!(token[0] === "'" ? /^'(?:[^']|'')*'$/ : /^"(?:[^"\\]|\\[\s\S])*"$/).test(token))
        fail({ path: "", code: "yaml_syntax", message: `unterminated ${token[0]} quote`, ...pos(offset) });
      if (token[0] === '"' && ESCAPED_BREAK.test(token))
        fail({ path: "", code: "yaml_syntax", message: "an escaped line break cannot precede a blank line", ...pos(offset) });
      blank(offset + 1, offset + token.length - 1);
    } else if (scalar && header) blank(offset, offset + token.length);
    if (!scalar && (token[0] === "|" || token[0] === ">")) header = true;
    else if (scalar || !/^(?: *|#.*|\n)$/.test(token)) header = false;
    if (!scalar && token[0] === "!") {
      AFTER_TAG.lastIndex = offset + token.length;
      if (
        !TAG_SHAPE.test(token) ||
        AFTER_TAG.test(text) ||
        !/[ \n[{,]/.test(text[offset - 1] ?? " ") ||
        (token === "!" && !/^ +[^ \n[{\]},#]/.test(text.slice(offset + 1, offset + 80)))
      )
        fail({
          path: "",
          code: "yaml_syntax",
          message: "a tag must look like !!str and sit on the same line as its value",
          ...pos(offset),
        });
    } else if (!scalar && token[0] === "&") {
      if (!ANCHOR_SHAPE.test(token) || !/[ \n]/.test(text[offset + token.length] ?? "\n"))
        fail({ path: "", code: "yaml_syntax", message: "an anchor must look like &name and be followed by a space", ...pos(offset) });
      AFTER_TAG.lastIndex = offset + token.length;
      if (/^ *(?:[&!][^ \n]* +)*$/.test(text.slice(text.lastIndexOf("\n", offset - 1) + 1, offset)) && AFTER_TAG.test(text))
        fail({ path: "", code: "yaml_syntax", message: "an anchor cannot sit alone on its line", ...pos(offset) });
    }
    scalar = false;
    offset += token.length;
  }
  const shaped = shape.join("").replace(/(^|[ ])#[^\n]*/gm, (m, lead: string) => lead + " ".repeat(m.length - lead.length));
  // Malformed shapes one parser loads and the other refuses, refused so both refuse (a policy never loads in only one
  // language): directives, verbatim tags, flow collections as keys, explicit and empty keys, odd block scalars.
  for (const [re, message] of UNSUPPORTED) {
    const m = re.exec(shaped);
    if (m) fail({ path: "", code: "yaml_syntax", message, ...pos(m.index) });
  }
  // A document end marker with no document before it (an empty document): the parsers disagree on it.
  const empty = /^(?:[ ]*\n)*\.\.\.[ ]*(?:\n|$)/.exec(shaped);
  if (empty)
    fail({
      path: "",
      code: "yaml_syntax",
      message: "a document end marker (...) needs a document before it",
      ...pos(empty[0].indexOf("...")),
    });
  // A plain value continuing on later lines must indent them past its enclosing block collection (Python's parser
  // refuses these itself; this one accepts some after a comment line).
  if (doc)
    visit(doc, {
      Scalar(_, node, ancestors) {
        if (node.type !== "PLAIN" || !node.range || !text.slice(node.range[0], node.range[1]).includes("\n")) return;
        let n = -1;
        for (let i = ancestors.length - 1; i >= 0; i--) {
          const a = ancestors[i];
          if ((isMap(a) || isSeq(a)) && !a.flow && a.range) {
            const line = text.lastIndexOf("\n", a.range[0] - 1) + 1;
            // Properties before the first key (`&a key: v`) start the collection, as Python counts it.
            const props = /(?:[&!][^ \n]* +)+$/.exec(text.slice(line, a.range[0]));
            n = a.range[0] - (props ? props[0].length : 0) - line;
            break;
          }
        }
        for (const m of text.slice(node.range[0], node.range[1]).matchAll(/\n( *)(?=[^ \n])/g))
          if ((m[1] as string).length <= n)
            fail({
              path: "",
              code: "yaml_syntax",
              message: "a continuation line must be indented more than its block",
              ...pos(node.range[0] + m.index + m[0].length),
            });
      },
    });
  // `"a":1` inside a flow sequence (a pair with no space after the colon): Python's parser refuses it.
  if (doc)
    visit(doc, {
      Pair(_, pair, ancestors) {
        const map = ancestors[ancestors.length - 1];
        const seq = ancestors[ancestors.length - 2];
        const key = pair.key as Scalar | null;
        if (!isMap(map) || !isSeq(seq) || !seq.flow || !map.range || text[map.range[0]] === "{" || !key?.range) return;
        if (
          (key.type === "QUOTE_DOUBLE" || key.type === "QUOTE_SINGLE") &&
          text[key.range[1]] === ":" &&
          !/[ \n]/.test(text[key.range[1] + 1] ?? "\n")
        )
          fail({ path: "", code: "yaml_syntax", message: "a : after a key needs a space after it", ...pos(key.range[1]) });
      },
    });
  const top = doc?.contents;
  if (isScalar(top) && (top.type === "BLOCK_LITERAL" || top.type === "BLOCK_FOLDED"))
    fail({ path: "", code: "yaml_syntax", message: "a block scalar (| or >) cannot be the whole document", ...pos(top.range?.[0] ?? 0) });

  const locations = new Map<string, { key?: SourcePosition; value: SourcePosition }>();
  const anchors = new Map<string, Node>();
  const expanding = new Set<string>();
  let aliased = 0;

  const convert = (node: Node | null | undefined, path: PathSegment[], alias: SourcePosition | undefined, depth: number): unknown => {
    const here = alias ?? (node?.range ? pos(node.range[0]) : { line: 1, column: 1 });
    if ((isMap(node) || isSeq(node)) && depth >= MAX_DEPTH) throw new Fail({ ...nestingLimit, path: formatPath(path), ...here });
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
      if (expanding.has(node.source))
        throw new Fail({
          path: formatPath(path),
          code: "alias_recursive",
          message: `alias *${node.source} refers to a node that contains it`,
          ...here,
        });
      expanding.add(node.source);
      try {
        return convert(target, path, here, depth);
      } finally {
        expanding.delete(node.source);
      }
    }
    if (node.anchor && alias === undefined) anchors.set(node.anchor, node);
    if (node.anchor && alias === undefined && (isMap(node) || isSeq(node))) {
      expanding.add(node.anchor);
      try {
        return collection(node, path, alias, depth, here);
      } finally {
        expanding.delete(node.anchor);
      }
    }
    return collection(node, path, alias, depth, here);
  };

  const collection = (node: Node, path: PathSegment[], alias: SourcePosition | undefined, depth: number, here: SourcePosition): unknown => {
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
        // A key spanning lines (allowed in flow by one parser, refused by Python's) is refused.
        if (scalar?.range && text.slice(scalar.range[0], scalar.range[1]).includes("\n"))
          throw new Fail({ path: formatPath(path), code: "yaml_syntax", message: "a key must fit on one line", ...kpos });
        if (key === "" && (scalar === null || scalar.type === "PLAIN"))
          throw new Fail({ path: formatPath(path), code: "yaml_syntax", message: "a key cannot be empty", ...kpos });
        if ((scalar !== null && scalar.type === "PLAIN" && key === "<<" && scalar.tag === undefined) || scalar?.tag === `${TAG}merge`)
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
        // defineProperty, not assignment: `__proto__` is data here, never the object's prototype.
        Object.defineProperty(out, key, {
          value: convert(pair.value as Node | null, childPath, alias, depth + 1),
          enumerable: true,
          writable: true,
          configurable: true,
        });
      }
      return out;
    }
    if (isSeq(node)) {
      if (tag !== undefined && tag !== `${TAG}seq`) throw unsupportedTag(tag, path, here);
      return node.items.map((item, i) => convert(item as Node | null, [...path, i], alias, depth + 1));
    }
    if (isScalar(node)) return scalarValue(node, path, here);
    throw new Fail({ path: formatPath(path), code: "yaml_syntax", message: "unsupported node", ...here });
  };

  let value: unknown;
  try {
    value = doc?.contents ? convert(doc.contents as Node, [], undefined, 0) : null;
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
 * Checks both loaders make before parsing, so they reject the same input the same way and fast: a tab outside a
 * quoted scalar or comment (YAML parsers disagree on tabs; quote the value instead), and flow collections nested
 * deeper than MAX_DEPTH (some parsers are super-linear on them). Identical in Python (`_prescan`).
 */
/**
 * YAML 1.2 c-printable minus the characters parsers treat differently as line breaks (U+0085, U+2028, U+2029), and
 * minus a carriage return that is not followed by a line feed (one parser keeps it as text, the other breaks the line).
 */
const UNSAFE = /[^\t\n\r\x20-\x7E\xA0-\uD7FF\uE000-\uFFFD\u{10000}-\u{10FFFF}]|[\u2028\u2029]|\r(?!\n)/u;

/**
 * Checks both loaders make before parsing, identical in Python (`_prescan`). They read the raw text and never guess
 * where a quoted value starts, so nothing can hide from them:
 * - characters the two parsers read differently (see UNSAFE) are refused;
 * - a tab anywhere is refused: write `\t` in a double-quoted value;
 * - flow collections nested deeper than MAX_DEPTH are refused, counting every bracket (some parsers are super-linear
 *   on deep flows, and a guessed quote must not switch the count off).
 */
// Shape rules, identical in Python (`_UNSUPPORTED`). They run on text whose quoted values, block scalar bodies and
// comments are blanked, and each is linear: no two unbounded runs can match the same characters.
const UNSUPPORTED: ReadonlyArray<readonly [RegExp, string]> = [
  [/^%/m, "directives (%YAML, %TAG) are not supported"],
  [/[\]}] *:(?: |$)/m, "a flow collection cannot be a key"],
  [/^ *(?:- +)*\?(?: |$)/m, "explicit keys (? key) are not supported"],
  [/(?:[[{,]|:[ ])[ ]*\?/, "a value or flow entry cannot start with ?; quote it"],
  [/^ *(?:- +)*:/m, "a key cannot be empty"],
  [/[[{,]#/, "a comment needs a space before #"],
  [/:[\]},]/, "a : before ], } or , needs a space after it; quote the value"],
  [/[^"' \n]:[[{]/, "a : before [ or { needs a space after it"],
  [/[[{,][ ]*-(?=[ ,\]}\n])/, "a flow entry cannot be a lone -; quote it"],
  [/: +-(?= *[,\]}])/, "a flow entry cannot be a lone -; quote it"],
  [/(?:^|[ [{,])[&!][^ \n,[\]{}]* +\?(?: |$)/m, "explicit keys (? key) are not supported"],
  [/[[{,][ ]*[&!][^ \n,[\]{}]* +-(?=[ ,\]}\n])/, "a flow entry cannot be a lone -; quote it"],
  [/(?:[[{,]|:[ ])[ ]*:/, "a value cannot start with :; quote it"],
  [/^ *(?:--- +)?[|>]/m, "a block scalar (| or >) must start on the line of its key or dash"],
  [/[|>][0-9+-]*[ ]*\n\n*[ ]+\n/, "a block scalar cannot start with a line of only spaces"],
  [/(?:^|[ ])[|>](?:[0-9][+-]?|[+-][0-9])[ ]*$/m, "block scalar indentation indicators (|2) are not supported"],
];
const ESCAPED_BREAK = /(?:^|[^\\])(?:\\\\)*\\\n *\n/;

/**
 * Where the outermost flow collection left open starts, for a clearer error than "end of stream" (identical in
 * Python's `_unclosed`). Best effort: it runs only on a document the parser already refused.
 */
function unclosed(text: string): { index: number; message: string } | undefined {
  const open: number[] = [];
  let last = "\n"; // the last non-space character on this line, or a line break
  for (let i = 0; i < text.length; i++) {
    const c = text[i] as string;
    if (c === "\n") {
      last = "\n";
      continue;
    }
    if (c === " ") continue;
    if (c === "#" && (text[i - 1] === " " || text[i - 1] === "\n" || i === 0)) {
      const end = text.indexOf("\n", i);
      i = (end < 0 ? text.length : end) - 1;
      continue;
    }
    const start = "\n[{,".includes(last) || (":-?".includes(last) && text[i - 1] === " ");
    if (start && (c === "'" || c === '"')) {
      let j = i + 1;
      while (j < text.length) {
        if (text[j] === c) {
          if (c === "'" && text[j + 1] === "'")
            j += 2; // a doubled quote inside the value
          else break;
        } else j += c === '"' && text[j] === "\\" ? 2 : 1;
      }
      i = j;
    } else if (start && (c === "[" || c === "{")) open.push(i);
    else if ((c === "]" || c === "}") && open.length > 0) open.pop();
    last = c;
  }
  const first = open[0];
  if (first === undefined) return undefined;
  const bracket = text[first] as string;
  return { index: first, message: `unclosed ${bracket}; add the matching ${bracket === "[" ? "]" : "}"}` };
}

const TAG_SHAPE = /^!(?:!?[A-Za-z][A-Za-z0-9./:_-]*)?$/;
const ANCHOR_SHAPE = /^&[A-Za-z0-9_-]+$/;
const AFTER_TAG = /(?: +&[^ \n]*)*[ ]*(?:#[^\n]*)?(?:\n|$)/y;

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
  // A byte order mark is only a byte order mark at the very start; elsewhere one parser drops it and the other keeps it.
  const bom = text.indexOf("\uFEFF", 1);
  if (bom > 0) return { index: bom, code: "yaml_syntax", message: "a byte order mark (U+FEFF) is only allowed at the start" };
  const tab = text.indexOf("\t");
  if (tab >= 0)
    return { index: tab, code: "yaml_syntax", message: 'tabs are not allowed; use spaces, or write "\\t" in a double-quoted value' };
  // Compact block nesting (`- - - x`) costs one parser quadratic time; count the indicators that open a line.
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
    if (FLOAT.test(text)) {
      const n = Number(text);
      if (!Number.isFinite(n)) throw notJson();
      return number(n);
    }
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
