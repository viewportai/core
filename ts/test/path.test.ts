import { describe, expect, it } from "vitest";
import { SpecError } from "../src/errors.js";
import { formatPath, joinPath, parsePath, queryPath, queryPathNodes, staticPrefix, tryParsePath } from "../src/path.js";

describe("formatPath", () => {
  it("writes identifiers dotted, indexes bracketed and other keys quoted", () => {
    expect(formatPath([])).toBe("");
    expect(formatPath(["expect", "tools", "calls", 0, "args"])).toBe("expect.tools.calls[0].args");
    expect(formatPath([0, "id"])).toBe("[0].id");
    expect(formatPath(["odd key", "_ok9", "9lives", ""])).toBe('["odd key"]._ok9["9lives"][""]');
    expect(formatPath(['quote"d'])).toBe('["quote\\"d"]');
  });
});

describe("joinPath", () => {
  it("joins a prefix and a relative path with a dot unless the relative path is bracketed", () => {
    expect(joinPath("expect.output", "items[0]")).toBe("expect.output.items[0]");
    expect(joinPath("expect.output", "[0].id")).toBe("expect.output[0].id");
    expect(joinPath("", "a")).toBe("a");
    expect(joinPath("a", "")).toBe("a");
    expect(joinPath("", "")).toBe("");
  });
});

describe("JSONPath parsing", () => {
  it("accepts the RFC 9535 subset: names, quoted names, indexes, negative indexes and wildcards", () => {
    expect(parsePath("$")).toEqual([]);
    expect(parsePath("$.a['b c'][\"d\"][0][-1][*].*")).toEqual([
      { kind: "name", name: "a" },
      { kind: "name", name: "b c" },
      { kind: "name", name: "d" },
      { kind: "index", index: 0 },
      { kind: "index", index: -1 },
      { kind: "wildcard" },
      { kind: "wildcard" },
    ]);
  });

  it("allows blanks between segments and inside brackets", () => {
    expect(parsePath("$ .a [ 0 ]\t[ * ]")).toEqual([{ kind: "name", name: "a" }, { kind: "index", index: 0 }, { kind: "wildcard" }]);
  });

  it("accepts non-ASCII and astral member names in dot notation", () => {
    expect(parsePath("$.größe.\u{1F600}x_1")).toEqual([
      { kind: "name", name: "größe" },
      { kind: "name", name: "\u{1F600}x_1" },
    ]);
  });

  it("decodes escapes in quoted names, including surrogate pairs", () => {
    expect(parsePath(String.raw`$['it\'s']["say \"hi\""]['\u00e9\n\t\/\\\b\f\r']`)).toEqual([
      { kind: "name", name: "it's" },
      { kind: "name", name: 'say "hi"' },
      { kind: "name", name: "é\n\t/\\\b\f\r" },
    ]);
    expect(parsePath(String.raw`$['\uD83D\uDE00']`)).toEqual([{ kind: "name", name: "\u{1F600}" }]);
  });

  it.each([
    ["a", 'must start with "$"'],
    ["", 'must start with "$"'],
    ["$..a", "at position 2: expected a member name or * after ."],
    ["$.1a", "at position 2: expected a member name or * after ."],
    ["$.", "at position 2: expected a member name or * after ."],
    ["$a", 'at position 1: unexpected "a"'],
    ["$[-0]", "at position 2: expected an index, a quoted name or *"],
    ["$[01]", 'at position 3: expected "]"'],
    ["$[?@.a]", "at position 2: expected an index, a quoted name or *"],
    ["$[0,1]", "at position 3: unions are not supported"],
    ["$[0:2]", "at position 3: slices are not supported"],
    ["$[0", 'at position 3: expected "]"'],
    ["$[9007199254740992]", "at position 2: index out of range"],
    ["$['a", "at position 2: unterminated string"],
    ["$['a\\", "at position 2: unterminated string"],
    ["$['\\x']", "at position 2: invalid escape \\x"],
    ["$['\\u12']", "at position 2: invalid \\u escape"],
    ["$['\\uDE00']", "at position 2: unpaired surrogate escape"],
    ["$['\\uD83D']", "at position 2: unpaired surrogate escape"],
    ["$['\\uD83D\\u0041']", "at position 2: unpaired surrogate escape"],
    ["$['a\nb']", "at position 2: control character in string"],
  ])("rejects %j", (expr, why) => {
    const r = tryParsePath(expr);
    expect(r.ok).toBe(false);
    expect(r.ok ? "" : r.message).toBe(`invalid JSONPath ${JSON.stringify(expr)} ${why.startsWith("at") ? why : `at position 0: ${why}`}`);
  });

  it("throws core.path_invalid from parsePath and the query helpers", () => {
    for (const f of [() => parsePath("x"), () => queryPath({}, "$["), () => queryPathNodes({}, "$..a")]) {
      try {
        f();
        expect.unreachable();
      } catch (err) {
        expect(err).toBeInstanceOf(SpecError);
        expect((err as SpecError).code).toBe("core.path_invalid");
        expect((err as SpecError).issues[0]?.code).toBe("path_invalid");
      }
    }
  });
});

describe("JSONPath queries", () => {
  const doc = { order: { id: "A-1", items: [{ sku: "x", qty: 1 }, { sku: "y" }], "odd key": true, gone: undefined } };

  it("selects by name and index, with negative indexes from the end", () => {
    expect(queryPath(doc, "$.order.id")).toEqual(["A-1"]);
    expect(queryPath(doc, "$.order.items[-1].sku")).toEqual(["y"]);
    expect(queryPath(doc, "$['order']['odd key']")).toEqual([true]);
    expect(queryPath(doc, "$")).toEqual([doc]);
  });

  it("selects every array item or object member with a wildcard, in document order", () => {
    expect(queryPath(doc, "$.order.items[*].sku")).toEqual(["x", "y"]);
    expect(queryPath({ b: 1, a: 2 }, "$.*")).toEqual([1, 2]);
  });

  it("selects nothing for missing keys, out-of-range indexes, wrong types and undefined members", () => {
    expect(queryPath(doc, "$.order.nope")).toEqual([]);
    expect(queryPath(doc, "$.order.items[2]")).toEqual([]);
    expect(queryPath(doc, "$.order.items[-3]")).toEqual([]);
    expect(queryPath(doc, "$.order.id[0]")).toEqual([]);
    expect(queryPath(doc, "$.order.items.sku")).toEqual([]);
    expect(queryPath(doc, "$.order.gone")).toEqual([]);
    expect(queryPath("scalar", "$[*]")).toEqual([]);
    expect(queryPath(doc, "$.order.*")).toHaveLength(3); // `gone` is undefined, so not a member
  });

  it("does not see inherited properties", () => {
    expect(queryPath({}, "$.toString")).toEqual([]);
    expect(queryPath({}, "$.constructor")).toEqual([]);
  });

  it("reports the concrete location of each node", () => {
    expect(queryPathNodes(doc, "$.order.items[*].sku")).toEqual([
      { path: "order.items[0].sku", segments: ["order", "items", 0, "sku"], value: "x" },
      { path: "order.items[1].sku", segments: ["order", "items", 1, "sku"], value: "y" },
    ]);
    expect(queryPathNodes(doc, "$.order.items[-1]")[0]?.path).toBe("order.items[1]");
    expect(queryPathNodes(doc, "$.order['odd key']")[0]?.path).toBe('order["odd key"]');
  });
});

describe("staticPrefix", () => {
  it("keeps segments up to the first wildcard", () => {
    expect(staticPrefix(parsePath("$.a[0].b[*].c"))).toEqual(["a", 0, "b"]);
    expect(staticPrefix(parsePath("$.*.c"))).toEqual([]);
    expect(staticPrefix(parsePath("$.a[-1]"))).toEqual(["a", -1]);
  });
});
