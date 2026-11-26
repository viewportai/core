/**
 * The Viewport YAML subset parser, identical line for line in Python (`viewportai.core._yaml_parse`).
 *
 * One recursive-descent parser over one grammar, so both languages accept the same documents and read them the same
 * way by construction. The subset: block mappings and sequences (compact and indentless forms included), flow
 * collections (JSON-compatible), plain, single- and double-quoted scalars, literal and folded block scalars,
 * `&anchor`/`*alias`, and the core-schema tags (`!!str`, `!!int`, ... and a bare `!` on a scalar). Out: directives,
 * explicit keys (`? `), multiple documents, verbatim tags, block indentation indicators (`|2`).
 *
 * Bounded by construction: one pass with no backtracking (every regex is a single linear scan), nesting at most
 * MAX_DEPTH, values at most MAX_SCALAR_LENGTH code points. The input is normalized by the loader first (LF line
 * breaks, a final line break, no tabs, no BOM); a NUL sentinel marks the end, which the loader never lets through.
 */

/** Deepest nesting of mappings and sequences a document may have. */
export const MAX_DEPTH = 256;
/** Longest scalar value, in code points. */
export const MAX_SCALAR_LENGTH = 1_048_576;

export interface YNode {
  kind: "map" | "seq" | "scalar" | "alias";
  /** Offset where the node's content starts (after its properties); an empty value sits right after its indicator. */
  at: number;
  tag: string | undefined;
  anchor: string | undefined;
  /** A scalar's value, or an alias's name. */
  value: string;
  /** A plain scalar (resolved by the core schema); quoted and block scalars are strings. */
  plain: boolean;
  /** A sequence's items, or a mapping's keys and values alternating. */
  items: YNode[];
  /** An alias's node: the latest anchor of that name before it in the document (undefined: no such anchor). */
  target?: YNode;
  /** An alias inside the node its anchor names (it would expand forever). */
  recursive?: boolean;
}

export class YamlParseError extends Error {
  constructor(
    readonly index: number,
    message: string,
    readonly code: string = "yaml_syntax",
  ) {
    super(message);
  }
}

const TAG_PREFIX = "tag:yaml.org,2002:";
const EXPLICIT = "explicit keys (? key) are not supported";
const NESTED = "a mapping cannot start on its key's line; quote the value or move it to the next line";
const NAME = /[A-Za-z0-9_-]+/y;
const TAG_NAME = /[A-Za-z][A-Za-z0-9./:_-]*/y;
const BLOCK_PLAIN = /[^\n]*?(?= #|:[ \n]|\n)/y;
const FLOW_PLAIN = /[^\n,[\]{}]*?(?= #|:[ \n,[\]{}]|[\n,[\]{}])/y;
const SINGLE_RUN = /[^'\n]*/y;

const DOUBLE_RUN = /[^"\\\n]*/y;
const HEX = /^[0-9A-Fa-f]*$/;
const ESCAPES: Record<string, string> = {
  "0": "\0",
  a: "\x07",
  b: "\b",
  t: "\t",
  n: "\n",
  v: "\v",
  f: "\f",
  r: "\r",
  e: "\x1b",
  " ": " ",
  '"': '"',
  "/": "/",
  "\\": "\\",
  N: "\x85",
  _: "\xa0",
  L: "\u2028",
  P: "\u2029",
};
const HEX_ESCAPES: Record<string, number> = { x: 2, u: 4, U: 8 };

const node = (
  kind: YNode["kind"],
  at: number,
  value = "",
  plain = false,
  tag: string | undefined = undefined,
  anchor: string | undefined = undefined,
): YNode => ({ kind, at, tag, anchor, value, plain, items: [] });

/** Parse one normalized document: its root node, or null when it has none. */
export function parseYaml(text: string): YNode | null {
  return new Parser(text).document();
}

/** Without trailing spaces (only spaces: other whitespace is content, as in Python's `rstrip(" ")`). Linear. */
function trimSpaces(x: string): string {
  let e = x.length;
  while (e > 0 && x.charCodeAt(e - 1) === 32) e--;
  return e === x.length ? x : x.slice(0, e);
}

/** Code points in a string (UTF-16 surrogate pairs count once, as in Python). */
function codePoints(value: string): number {
  let n = value.length;
  for (let i = 0; i < value.length; i++) {
    const c = value.charCodeAt(i);
    if (c >= 0xd800 && c <= 0xdbff) {
      const d = value.charCodeAt(i + 1);
      if (d >= 0xdc00 && d <= 0xdfff) {
        n--;
        i++;
      }
    }
  }
  return n;
}

class Parser {
  private readonly s: string;
  private readonly len: number;
  private readonly lines: number[] = [0];
  private depth = 0;
  private flowLevel = 0;
  private flowOuter = -1;
  /** Where the line holding the end of the last parsed node ends (its line break, or `len`). */
  private end = 0;
  /** Where the last flow collection or flow scalar ended. */
  private stop = 0;
  private cacheFrom = -2;
  private cacheTo = 0;
  /** Each anchor name's latest definition: its node, or a token while that node is still being parsed. */
  private readonly anchors = new Map<string, YNode | object>();
  /** Open definitions per name, innermost last. */
  private readonly open = new Map<string, object[]>();

  constructor(text: string) {
    this.s = `${text}\0\0\0\0`; // lookahead never reads past the sentinels
    this.len = text.length;
    for (let i = 0; i < text.length; i++) if (text[i] === "\n") this.lines.push(i + 1);
  }

  private fail(at: number, message: string, code = "yaml_syntax"): never {
    throw new YamlParseError(at, message, code);
  }

  private col(i: number): number {
    let lo = 0;
    let hi = this.lines.length - 1;
    while (lo < hi) {
      const mid = (lo + hi + 1) >> 1;
      if ((this.lines[mid] as number) <= i) lo = mid;
      else hi = mid - 1;
    }
    return i - (this.lines[lo] as number);
  }

  private spaces(i: number): number {
    while (this.s[i] === " ") i++;
    return i;
  }

  /** A space, a line break or the end follows: `-`, `?` and `:` are indicators only then. */
  private sep(i: number): boolean {
    const c = this.s[i];
    return c === " " || c === "\n" || c === "\0";
  }

  private marker(i: number): boolean {
    const s = this.s;
    return (
      this.col(i) === 0 &&
      ((s[i] === "-" && s[i + 1] === "-" && s[i + 2] === "-") || (s[i] === "." && s[i + 1] === "." && s[i + 2] === ".")) &&
      this.sep(i + 3)
    );
  }

  /** After a node: spaces, then a comment or the line's end. Returns that line end, or -1 if more text follows. */
  private endOfLine(i: number): number {
    const j = this.spaces(i);
    const c = this.s[j];
    if (c === "\n" || c === "\0") return j;
    if (c === "#") {
      if (this.s[j - 1] !== " " && this.col(j) !== 0) this.fail(j, "a comment needs a space before #");
      return this.s.indexOf("\n", j);
    }
    return -1;
  }

  private endOrFail(i: number, message: string): number {
    const e = this.endOfLine(i);
    if (e < 0) this.fail(this.spaces(i), message);
    return e;
  }

  /** From a line end, the first character of the next line holding content (blank and comment lines skipped). */
  private nextContent(i: number): number {
    if (i === this.cacheFrom) return this.cacheTo;
    let k = i;
    let found = this.len;
    while (k < this.len) {
      const j = this.spaces(k + 1);
      const c = this.s[j];
      if (c === "\n") k = j;
      else if (c === "#") k = this.s.indexOf("\n", j);
      else {
        if (c !== "\0") found = j;
        break;
      }
    }
    this.cacheFrom = i;
    this.cacheTo = found;
    return found;
  }

  private scalarNode(at: number, value: string, plain: boolean, tag?: string, anchor?: string): YNode {
    if (value.length > MAX_SCALAR_LENGTH && codePoints(value) > MAX_SCALAR_LENGTH)
      this.fail(at, `a value longer than ${MAX_SCALAR_LENGTH} characters`, "size_limit");
    return this.complete(node("scalar", at, value, plain, tag), anchor);
  }

  /** An anchor seen: it names the node being parsed from here on (an alias inside that node is recursive). */
  private define(name: string): void {
    const token = {};
    this.anchors.set(name, token);
    const stack = this.open.get(name);
    if (stack) stack.push(token);
    else this.open.set(name, [token]);
  }

  /** Forget an anchor seen while looking ahead (properties read again when a mapping starts). */
  private undefine(name: string | undefined): void {
    if (name === undefined) return;
    const token = this.open.get(name)?.pop();
    if (token !== undefined && this.anchors.get(name) === token) this.anchors.delete(name);
  }

  /** The node an anchor names is done: later aliases expand to it, unless a newer anchor of that name came since. */
  private complete(n: YNode, name: string | undefined): YNode {
    if (name === undefined) return n;
    n.anchor = name;
    const token = this.open.get(name)?.pop();
    if (token !== undefined && this.anchors.get(name) === token) this.anchors.set(name, n);
    return n;
  }

  private aliasNode(at: number, name: string): YNode {
    const out = node("alias", at, name);
    const target = this.anchors.get(name);
    if (target !== undefined && "kind" in target) out.target = target as YNode;
    else if (target !== undefined) out.recursive = true;
    return out;
  }

  private enter(at: number): void {
    if (++this.depth > MAX_DEPTH) this.fail(at, `nesting deeper than ${MAX_DEPTH} levels`, "nesting_limit");
  }

  document(): YNode | null {
    let j = this.nextContent(-1);
    if (j < this.len && this.marker(j) && this.s[j] === "-") {
      const e = this.endOrFail(j + 3, "put the document's content on the line after ---");
      j = this.nextContent(e);
    }
    if (j >= this.len) return null;
    if (this.marker(j)) this.fail(j, "a document end marker (...) needs a document before it");
    const root = this.block(j, -1, false, false);
    let k = this.nextContent(this.end);
    if (k < this.len && this.marker(k) && this.s[k] === ".") {
      k = this.nextContent(this.endOrFail(k + 3, "unexpected text after the document end marker"));
      if (k < this.len && !(this.marker(k) && this.s[k] === "-")) this.fail(k, "unexpected content after the document end marker");
    }
    if (k < this.len) {
      if (this.marker(k) && this.s[k] === "-") this.fail(k, "expected one YAML document", "multiple_documents");
      this.fail(k, "unexpected content; check the indentation");
    }
    return root;
  }

  /** A tag at `j` (`!!name`, `!name` or a bare `!`) and where it ends; its value must follow on the same line. */
  private tag(j: number, flow: boolean): [string, number] {
    const s = this.s;
    if (s[j + 1] === "<") this.fail(j, "verbatim tags (!<...>) are not supported");
    let k = j + 1;
    const core = s[k] === "!";
    if (core) k++;
    TAG_NAME.lastIndex = k;
    const name = TAG_NAME.exec(s)?.[0] ?? "";
    k += name.length;
    if (core && name === "") this.fail(j, "a tag must look like !!str or !name");
    if (s[k] !== " ") {
      if (this.sep(k) || (flow && ",]}".includes(s[k] as string))) this.fail(j, "a tag must sit on the same line as its value");
      this.fail(j, "a tag must look like !!str or !name");
    }
    const f = this.spaces(k);
    if (this.sep(f) || s[f] === "#" || (flow && ",]}".includes(s[f] as string)))
      this.fail(j, "a tag must sit on the same line as its value");
    return [core ? TAG_PREFIX + name : `!${name}`, k];
  }

  /** An anchor at `j` and where it ends. */
  private anchor(j: number, flow: boolean): [string, number] {
    NAME.lastIndex = j + 1;
    const name = NAME.exec(this.s)?.[0];
    if (name === undefined) this.fail(j, "an anchor must look like &name");
    const k = j + 1 + name.length;
    const c = this.s[k];
    if (c === " " || (!flow && this.sep(k))) return [name, k];
    if (flow && ",]}\n".includes(c as string)) this.fail(j, "an anchor needs a value after it on the same line");
    this.fail(j, "an anchor must look like &name and be followed by a space");
  }

  private alias(j: number, flow: boolean): [string, number] {
    NAME.lastIndex = j + 1;
    const name = NAME.exec(this.s)?.[0];
    if (name === undefined) this.fail(j, "an alias must look like *name");
    const k = j + 1 + name.length;
    if (!this.sep(k) && !(flow && ",]}".includes(this.s[k] as string))) this.fail(j, "an alias must look like *name");
    return [name, k];
  }

  /** Properties (at most one tag and one anchor) from `j`: [tag, anchor, where the content starts, tag offset]. */
  private props(j: number, flow: boolean): [string | undefined, string | undefined, number, number] {
    let tag: string | undefined;
    let anchor: string | undefined;
    let tagAt = -1;
    for (;;) {
      const c = this.s[j];
      if (c === "!") {
        if (tag !== undefined) this.fail(j, "a node can have only one tag");
        tagAt = j;
        [tag, j] = this.tag(j, flow);
      } else if (c === "&") {
        if (anchor !== undefined) this.fail(j, "a node can have only one anchor");
        [anchor, j] = this.anchor(j, flow);
        this.define(anchor);
      } else return [tag, anchor, j, tagAt];
      j = this.spaces(j);
    }
  }

  /** Where a plain scalar may not start (`keyed`: it could be a key here). */
  private plainStart(j: number, keyed: boolean): void {
    const c = this.s[j] as string;
    if (c === "?") this.fail(j, keyed ? EXPLICIT : "a value cannot start with ?; quote it");
    if (c === ":") this.fail(j, keyed ? "a key cannot be empty" : "a value cannot start with :; quote it");
    if (c === "%" && this.col(j) === 0) this.fail(j, "directives (%YAML, %TAG) are not supported");
    if ("%@`,]}".includes(c)) this.fail(j, `a value cannot start with ${c}; quote it`);
  }

  /**
   * A block node at `p`, inside a block collection indented `n`. `inline`: it follows an indicator on its line
   * (`key: ` or `- `); `compact`: after `- `, where a mapping or sequence may start on the same line.
   */
  private block(p: number, n: number, inline: boolean, compact: boolean): YNode {
    const s = this.s;
    const keyed = !inline || compact;
    const [tag, anchor, j] = this.props(p, false);
    if (j !== p && this.endOfLine(j) >= 0) {
      // Properties, then the line ends: the node follows on the next lines. A tag must stay with its value.
      if (tag !== undefined) this.fail(p, "a tag must sit on the same line as its value");
      if (!inline) this.fail(p, "an anchor cannot sit alone on its line");
      const e = this.endOfLine(j);
      const q = this.nextContent(e);
      let child: YNode | undefined;
      if (q < this.len && !this.marker(q)) {
        if (this.col(q) > n) child = this.block(q, n, false, false);
        else if (!compact && this.col(q) === n && s[q] === "-" && this.sep(q + 1)) child = this.seq(q, n);
      }
      if (child === undefined) {
        this.end = e;
        return this.scalarNode(j, "", true, tag, anchor);
      }
      if (child.kind === "alias") this.fail(q, "an alias cannot have an anchor");
      if (child.anchor !== undefined) this.fail(q, "a node can have only one anchor");
      return this.complete(child, anchor);
    }
    const c = s[j] as string;
    if (c === "-" && this.sep(j + 1)) {
      if (j !== p) this.fail(p, "a tag or anchor cannot come before - on the same line");
      if (!compact && inline) this.fail(j, "a block sequence cannot start on the line of its key; move it to the next line");
      return this.seq(j, this.col(j));
    }
    if (c === "?" && this.sep(j + 1) && keyed) this.fail(j, EXPLICIT);
    if (c === "|" || c === ">") {
      if (!inline) this.fail(j, "a block scalar (| or >) must start on the line of its key or dash");
      return this.blockScalar(j, n, tag, anchor);
    }
    if (c === "[" || c === "{") {
      if (tag === "!") this.fail(p, "the ! tag applies only to a scalar");
      const flow = this.complete(this.flow(j, n), anchor);
      flow.tag = tag;
      if (s[this.spaces(this.stop)] === ":") this.fail(j, "a flow collection cannot be a key");
      this.end = this.endOrFail(this.stop, "unexpected text after the flow collection");
      return flow;
    }
    if (c === '"' || c === "'") {
      const [value, after, multiline] = this.quoted(j, n);
      const k = this.spaces(after);
      if (s[k] === ":") {
        if (!this.sep(k + 1)) this.fail(k, 'a ":" after a key needs a space after it');
        if (!keyed) this.fail(k, NESTED);
        if (multiline) this.fail(j, "a key must fit on one line");
        this.undefine(anchor);
        return this.map(p);
      }
      this.end = this.endOrFail(after, "unexpected text after the quoted value");
      return this.scalarNode(j, value, false, tag, anchor);
    }
    if (c === "*") {
      if (j !== p) this.fail(p, "an alias cannot have a tag or anchor");
      const [name, after] = this.alias(j, false);
      const k = this.spaces(after);
      if (s[k] === ":" && this.sep(k + 1)) {
        if (!keyed) this.fail(k, NESTED);
        this.undefine(anchor);
        return this.map(p);
      }
      this.end = this.endOrFail(after, "unexpected text after the alias");
      return this.aliasNode(j, name);
    }
    this.plainStart(j, keyed);
    BLOCK_PLAIN.lastIndex = j;
    const stop = j + (BLOCK_PLAIN.exec(s)?.[0].length ?? 0);
    if (s[stop] === ":") {
      if (!keyed) this.fail(stop, NESTED);
      this.undefine(anchor);
      return this.map(p);
    }
    return this.plain(j, n, tag, anchor);
  }

  /** A block mapping whose first entry starts at `p`. */
  private map(p: number): YNode {
    const m = this.col(p);
    this.enter(p);
    const out = node("map", p);
    let q = p;
    for (;;) {
      const [key, colon] = this.key(q);
      out.items.push(key, this.mapValue(colon + 1, m));
      const r = this.nextContent(this.end);
      if (r >= this.len || this.marker(r)) break;
      const cr = this.col(r);
      if (cr < m) break;
      if (cr > m) this.fail(r, "this line is indented more than the mapping it is in");
      q = r;
    }
    this.depth--;
    return out;
  }

  /** A block mapping key at `q` and the offset of its `:`. */
  private key(q: number): [YNode, number] {
    const s = this.s;
    const [tag, anchor, j] = this.props(q, false);
    if (j !== q && this.endOfLine(j) >= 0) this.fail(q, "a key must be on the same line as its tag or anchor");
    const c = s[j] as string;
    let key: YNode;
    let k: number;
    if (c === '"' || c === "'") {
      const [value, after, multiline] = this.quoted(j, -1);
      if (multiline) this.fail(j, "a key must fit on one line");
      key = this.scalarNode(j, value, false, tag, anchor);
      k = this.spaces(after);
      if (s[k] !== ":") this.fail(k, 'expected ":" after the key');
      if (!this.sep(k + 1)) this.fail(k, 'a ":" after a key needs a space after it');
    } else if (c === "*") {
      if (j !== q) this.fail(q, "an alias cannot have a tag or anchor");
      const [name, after] = this.alias(j, false);
      key = this.aliasNode(j, name);
      k = this.spaces(after);
      if (s[k] !== ":" || !this.sep(k + 1)) this.fail(k, 'expected ":" after the key');
    } else {
      if (c === "-" && this.sep(j + 1)) this.fail(j, "expected a key, found a sequence entry");
      if (c === "?" && this.sep(j + 1)) this.fail(j, EXPLICIT);
      if (c === "[" || c === "{") this.fail(j, "a flow collection cannot be a key");
      if (c === "|" || c === ">" || c === "!" || c === "&") this.fail(j, "expected a key");
      this.plainStart(j, true);
      BLOCK_PLAIN.lastIndex = j;
      k = j + (BLOCK_PLAIN.exec(s)?.[0].length ?? 0);
      if (s[k] !== ":") this.fail(j, 'expected ":" after the key');
      key = this.scalarNode(j, trimSpaces(s.slice(j, k)), true, tag, anchor);
    }
    return [key, k];
  }

  /** The value after a block mapping key's `:` at `i - 1`, in a mapping indented `m`. */
  private mapValue(i: number, m: number): YNode {
    const j = this.spaces(i);
    const e = this.endOfLine(j);
    if (e < 0) return this.block(j, m, true, false);
    const q = this.nextContent(e);
    if (q < this.len && !this.marker(q)) {
      if (this.col(q) > m) return this.block(q, m, false, false);
      if (this.col(q) === m && this.s[q] === "-" && this.sep(q + 1)) return this.seq(q, m);
    }
    this.end = e;
    return this.scalarNode(i, "", true);
  }

  /** A block sequence whose first `-` is at `p`, indented `m`. */
  private seq(p: number, m: number): YNode {
    this.enter(p);
    const out = node("seq", p);
    let q = p;
    for (;;) {
      const k = this.spaces(q + 1);
      const e = this.endOfLine(k);
      if (e < 0) out.items.push(this.block(k, m, true, true));
      else {
        const r = this.nextContent(e);
        if (r < this.len && !this.marker(r) && this.col(r) > m) out.items.push(this.block(r, m, false, false));
        else {
          this.end = e;
          out.items.push(this.scalarNode(q + 1, "", true));
        }
      }
      const r = this.nextContent(this.end);
      if (r >= this.len || this.marker(r)) break;
      const cr = this.col(r);
      if (cr === m && this.s[r] === "-" && this.sep(r + 1)) {
        q = r;
        continue;
      }
      if (cr > m) this.fail(r, "this line is indented more than the sequence it is in");
      break;
    }
    this.depth--;
    return out;
  }

  /** A plain scalar in block context at `j`, continuing on lines indented more than `n`. */
  private plain(j: number, n: number, tag: string | undefined, anchor: string | undefined): YNode {
    const s = this.s;
    BLOCK_PLAIN.lastIndex = j;
    let stop = j + (BLOCK_PLAIN.exec(s)?.[0].length ?? 0);
    const parts = [trimSpaces(s.slice(j, stop))];
    let lineEnd = stop;
    while (s[stop] === "\n") {
      let k = stop;
      let empty = 0;
      let f = this.spaces(k + 1);
      while (s[f] === "\n") {
        empty++;
        k = f;
        f = this.spaces(k + 1);
      }
      if (s[f] === "\0" || s[f] === "#" || this.col(f) <= n || this.marker(f)) break;
      BLOCK_PLAIN.lastIndex = f;
      stop = f + (BLOCK_PLAIN.exec(s)?.[0].length ?? 0);
      if (s[stop] === ":") this.fail(stop, 'a value continued on more lines cannot contain ": "; quote it');
      parts.push(empty === 0 ? " " : "\n".repeat(empty), trimSpaces(s.slice(f, stop)));
      lineEnd = stop;
    }
    this.end = s[lineEnd] === " " ? this.endOrFail(lineEnd, "unexpected text") : lineEnd;
    return this.scalarNode(j, parts.join(""), true, tag, anchor);
  }

  /**
   * A quoted scalar at `j`; continuation lines must be indented more than `n`. Returns its value, the offset after
   * the closing quote, and whether it spans lines.
   */
  private quoted(j: number, n: number): [string, number, boolean] {
    const s = this.s;
    const q = s[j] as string;
    const run = q === "'" ? SINGLE_RUN : DOUBLE_RUN;
    const out: string[] = [];
    let keep = 0;
    let multiline = false;
    let i = j + 1;
    for (;;) {
      run.lastIndex = i;
      const chunk = run.exec(s)?.[0] ?? "";
      if (chunk !== "") out.push(chunk);
      i += chunk.length;
      const c = s[i];
      if (c === "\0") this.fail(j, `unterminated ${q} quote`);
      if (c === q) {
        if (q === "'" && s[i + 1] === "'") {
          out.push("'");
          keep = out.length;
          i += 2;
          continue;
        }
        i++;
        break;
      }
      if (c === "\\") {
        const d = s[i + 1] as string;
        if (d === "\n") {
          multiline = true;
          const [next, empty] = this.quotedLine(i + 1, n, j);
          if (empty > 0) this.fail(i, "an escaped line break cannot precede a blank line");
          keep = out.length;
          i = next;
          continue;
        }
        const simple = ESCAPES[d];
        if (simple !== undefined) {
          out.push(simple);
          keep = out.length;
          i += 2;
          continue;
        }
        const width = HEX_ESCAPES[d];
        if (width === undefined)
          this.fail(i, d === "\0" ? `unterminated ${q} quote` : `invalid escape \\${String.fromCodePoint(s.codePointAt(i + 1) as number)}`);
        const hex = s.slice(i + 2, i + 2 + width);
        if (hex.length !== width || !HEX.test(hex)) this.fail(i, `invalid escape \\${d}`);
        const cp = Number.parseInt(hex, 16);
        if (cp >= 0xd800 && cp <= 0xdfff) this.fail(i, "an escape cannot be half of a surrogate pair; write the character or use \\U");
        if (cp > 0x10ffff) this.fail(i, `invalid escape \\${d}${hex}`);
        out.push(String.fromCodePoint(cp));
        keep = out.length;
        i += 2 + width;
        continue;
      }
      // A line break: trailing spaces go, then one break folds to a space and each blank line is a line feed.
      multiline = true;
      while (out.length > keep) {
        const last = trimSpaces(out[out.length - 1] as string);
        if (last === "") out.pop();
        else {
          out[out.length - 1] = last;
          break;
        }
      }
      const [next, empty] = this.quotedLine(i, n, j);
      out.push(empty === 0 ? " " : "\n".repeat(empty));
      keep = out.length;
      i = next;
    }
    return [out.join(""), i, multiline];
  }

  /** From a line break inside a quoted scalar opened at `open`: the next content offset and the blank lines skipped. */
  private quotedLine(i: number, n: number, open: number): [number, number] {
    let empty = 0;
    let f = this.spaces(i + 1);
    while (this.s[f] === "\n") {
      empty++;
      f = this.spaces(f + 1);
    }
    if (this.s[f] === "\0") this.fail(open, `unterminated ${this.s[open]} quote`);
    if (this.marker(f)) this.fail(f, "a document marker cannot appear inside a quoted value");
    if (this.col(f) <= n) this.fail(f, "a continuation line must be indented more than its block");
    return [f, empty];
  }

  /** A literal (`|`) or folded (`>`) block scalar whose header is at `j`, inside a block collection indented `n`. */
  private blockScalar(j: number, n: number, tag: string | undefined, anchor: string | undefined): YNode {
    const s = this.s;
    let i = j + 1;
    let chomp = "clip";
    if (s[i] === "+" || s[i] === "-") {
      chomp = s[i] === "+" ? "keep" : "strip";
      i++;
    }
    if ("0123456789".includes(s[i] as string)) this.fail(j, "block scalar indentation indicators (|2) are not supported");
    const header = this.endOrFail(i, "unexpected text after the block scalar header");
    const lines: string[] = [];
    let indent = -1;
    let lead = 0;
    let leadAt = -1;
    let last = -1;
    let lastEnd = header;
    let k = header;
    while (k < this.len) {
      const st = k + 1;
      const nl = s.indexOf("\n", st);
      if (nl < 0) break;
      const f = this.spaces(st);
      if (f === nl) {
        if (indent < 0) {
          if (f - st > lead) {
            lead = f - st;
            leadAt = st;
          }
          lines.push("");
        } else if (f - st > indent) {
          // Spaces past the indentation are text (a line of spaces), not an empty line.
          lines.push(s.slice(st + indent, nl));
          last = lines.length - 1;
          lastEnd = nl;
        } else lines.push("");
        k = nl;
        continue;
      }
      const width = f - st;
      if (indent < 0) {
        if (width <= n) break;
        indent = width;
        if (lead > indent) this.fail(leadAt, "a leading blank line of a block scalar cannot be indented more than its text");
      } else if (width < indent) break;
      lines.push(s.slice(st + indent, nl));
      last = lines.length - 1;
      lastEnd = nl;
      k = nl;
    }
    let body = "";
    if (s[j] === "|") body = lines.slice(0, last + 1).join("\n");
    else {
      let prev = "";
      let empty = 0;
      const parts: string[] = [];
      for (let x = 0; x <= last; x++) {
        const line = lines[x] as string;
        if (line === "") {
          empty++;
          continue;
        }
        const kind = line[0] === " " ? "spaced" : "text";
        if (prev === "") parts.push("\n".repeat(empty), line);
        else if (prev === "text" && kind === "text") parts.push(empty === 0 ? " " : "\n".repeat(empty), line);
        else parts.push("\n".repeat(empty + 1), line);
        prev = kind;
        empty = 0;
      }
      body = parts.join("");
    }
    let value: string;
    if (last < 0) value = chomp === "keep" ? "\n".repeat(lines.length) : "";
    else if (chomp === "strip") value = body;
    else if (chomp === "clip") value = `${body}\n`;
    else value = `${body}\n${"\n".repeat(lines.length - last - 1)}`;
    this.end = lastEnd;
    return this.scalarNode(j, value, false, tag, anchor);
  }

  private unclosed(): never {
    const open = this.s[this.flowOuter] as string;
    this.fail(this.flowOuter, `unclosed ${open}; add the matching ${open === "[" ? "]" : "}"}`);
  }

  /** Spaces, line breaks and comments inside a flow collection; lines must be indented more than `n`. */
  private flowSkip(i: number, n: number): number {
    const s = this.s;
    for (;;) {
      const c = s[i];
      if (c === " ") i++;
      else if (c === "#") {
        if (s[i - 1] !== " " && s[i - 1] !== "\n") this.fail(i, "a comment needs a space before #");
        i = s.indexOf("\n", i);
      } else if (c === "\n") {
        const f = this.spaces(i + 1);
        const d = s[f];
        if (d === "\n" || d === "#") i = f;
        else if (d === "\0" || this.marker(f)) this.unclosed();
        else {
          const cf = this.col(f);
          if (cf > n || (cf === n && (d === "]" || d === "}") && this.flowLevel === 1)) i = f;
          else this.unclosed();
        }
      } else if (c === "\0") this.unclosed();
      else return i;
    }
  }

  /** A flow collection at `p` inside a block collection indented `n`; sets `stop` after its closing bracket. */
  private flow(p: number, n: number): YNode {
    const s = this.s;
    this.enter(p);
    if (this.flowLevel++ === 0) this.flowOuter = p;
    const seq = s[p] === "[";
    const close = seq ? "]" : "}";
    const out = node(seq ? "seq" : "map", p);
    let i = p + 1;
    for (;;) {
      i = this.flowSkip(i, n);
      if (s[i] === close) {
        i++;
        break;
      }
      if (s[i] === ",") this.fail(i, "a flow collection cannot have an empty entry");
      i = this.flowSkip(this.flowEntry(i, n, seq, out), n);
      if (s[i] === ",") {
        i++;
        continue;
      }
      if (s[i] === close) {
        i++;
        break;
      }
      this.fail(i, `expected "," or "${close}"`);
    }
    if (--this.flowLevel === 0) this.flowOuter = -1;
    this.depth--;
    this.stop = i;
    return out;
  }

  /** One entry of a flow collection at `i`: a value, or `key: value` (a one-pair mapping inside a sequence). */
  private flowEntry(i: number, n: number, seq: boolean, out: YNode): number {
    const s = this.s;
    const [key, multiline, json] = this.flowNode(i, n, true);
    const end = this.stop;
    const k = this.spaces(end);
    if (s[k] !== ":") {
      if (s[this.flowSkip(end, n)] === ":") this.fail(this.flowSkip(end, n), 'a key must fit on one line with its ":"');
      if (seq) out.items.push(key);
      else out.items.push(key, this.scalarNode(end, "", true));
      return end;
    }
    if (multiline) this.fail(i, "a key must fit on one line");
    if (key.kind === "map" || key.kind === "seq") this.fail(i, "a flow collection cannot be a key");
    const after = s[k + 1] as string;
    if (!this.sep(k + 1) && (seq || !json || ",]}".includes(after))) this.fail(k, 'a ":" needs a space after it; quote the value');
    const v = this.flowSkip(k + 1, n);
    let value: YNode;
    let stop: number;
    if (s[v] === "," || s[v] === (seq ? "]" : "}")) {
      value = this.scalarNode(k + 1, "", true);
      stop = v;
    } else {
      value = this.flowNode(v, n, false)[0];
      stop = this.stop;
    }
    if (seq) {
      const pair = node("map", i);
      pair.items.push(key, value);
      out.items.push(pair);
    } else out.items.push(key, value);
    return stop;
  }

  /** A flow node at `i`: [node, spans lines, JSON-like (quoted or a collection)]; sets `stop` after it. */
  private flowNode(i: number, n: number, keyed: boolean): [YNode, boolean, boolean] {
    const s = this.s;
    const [tag, anchor, j] = this.props(i, true);
    const c = s[j] as string;
    if (c === "[" || c === "{") {
      if (tag === "!") this.fail(i, "the ! tag applies only to a scalar");
      const flow = this.complete(this.flow(j, n), anchor);
      flow.tag = tag;
      return [flow, false, true];
    }
    if (c === '"' || c === "'") {
      const [value, after, multiline] = this.quoted(j, n);
      this.stop = after;
      return [this.scalarNode(j, value, false, tag, anchor), multiline, true];
    }
    if (c === "*") {
      if (j !== i) this.fail(i, "an alias cannot have a tag or anchor");
      const [name, after] = this.alias(j, true);
      this.stop = after;
      return [this.aliasNode(j, name), false, false];
    }
    if (c === "-" && (this.sep(j + 1) || ",]}".includes(s[j + 1] as string))) this.fail(j, "a flow entry cannot be a lone -; quote it");
    if (c === "|" || c === ">") this.fail(j, "a block scalar (| or >) cannot appear in a flow collection");
    this.plainStart(j, keyed);
    return this.flowPlain(j, n, tag, anchor);
  }

  /** A plain scalar inside a flow collection at `j`; sets `stop` where it ends. */
  private flowPlain(j: number, n: number, tag: string | undefined, anchor: string | undefined): [YNode, boolean, boolean] {
    const s = this.s;
    FLOW_PLAIN.lastIndex = j;
    let stop = j + (FLOW_PLAIN.exec(s)?.[0].length ?? 0);
    const parts = [trimSpaces(s.slice(j, stop))];
    let multiline = false;
    while (s[stop] === "\n") {
      let empty = 0;
      let f = this.spaces(stop + 1);
      while (s[f] === "\n") {
        empty++;
        f = this.spaces(f + 1);
      }
      const d = s[f] as string;
      if (d === "\0" || d === "#" || ",[]{}".includes(d) || (d === ":" && (this.sep(f + 1) || ",[]{}".includes(s[f + 1] as string)))) break;
      if (this.marker(f) || this.col(f) <= n) break;
      FLOW_PLAIN.lastIndex = f;
      const next = f + (FLOW_PLAIN.exec(s)?.[0].length ?? 0);
      parts.push(empty === 0 ? " " : "\n".repeat(empty), trimSpaces(s.slice(f, next)));
      multiline = true;
      stop = next;
    }
    this.stop = stop;
    return [this.scalarNode(j, parts.join(""), true, tag, anchor), multiline, false];
  }
}
