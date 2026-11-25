import { describe, expect, it } from "vitest";
import { ViewportError } from "../src/errors.js";
import {
  codePointLength,
  compareCodePoints,
  deepEqual,
  FORMAT_VALUE_MAX,
  formatNumber,
  formatValue,
  isInteger,
  isPlainObject,
  isUnsafeInteger,
  jsonType,
  MAX_SAFE_INTEGER,
  parseJson,
  quote,
  sortedKeys,
  stableJson,
} from "../src/json.js";

const GRIN = "\u{1F600}"; // one code point, two UTF-16 units

describe("deepEqual", () => {
  it("ignores key order and treats 1 and 1.0 as equal", () => {
    expect(deepEqual({ a: 1, b: [1, { c: null }] }, { b: [1.0, { c: null }], a: 1 })).toBe(true);
  });

  it("respects array order and length", () => {
    expect(deepEqual([1, 2], [2, 1])).toBe(false);
    expect(deepEqual([1], [1, 1])).toBe(false);
    expect(deepEqual([], {})).toBe(false);
  });

  it("never equates booleans with numbers, or null with missing", () => {
    expect(deepEqual(true, 1)).toBe(false);
    expect(deepEqual(0, false)).toBe(false);
    expect(deepEqual({ a: null }, {})).toBe(false);
    expect(deepEqual(null, undefined)).toBe(false);
  });

  it("treats keys holding undefined as missing, like JSON", () => {
    expect(deepEqual({ a: 1, b: undefined }, { a: 1 })).toBe(true);
    expect(deepEqual({ a: undefined }, { b: undefined })).toBe(true);
    expect(deepEqual({ a: 1, b: undefined }, { a: 1, c: 2 })).toBe(false);
  });

  it("compares objects by own keys, not inherited ones", () => {
    const proto = Object.create({ inherited: 1 }) as Record<string, unknown>;
    proto.own = 1;
    expect(deepEqual(proto, { own: 1 })).toBe(true);
    expect(deepEqual({ a: 1, b: 2 }, { a: 1, c: 2 })).toBe(false);
  });

  it("compares strings exactly", () => {
    expect(deepEqual("a", "a")).toBe(true);
    expect(deepEqual("a", "A")).toBe(false);
  });
});

describe("JSON types", () => {
  it("names JSON types and falls back to typeof", () => {
    expect([null, [], {}, "s", 1, true, undefined, () => 1].map(jsonType)).toEqual([
      "null",
      "array",
      "object",
      "string",
      "number",
      "boolean",
      "undefined",
      "function",
    ]);
  });

  it("isPlainObject excludes arrays and null", () => {
    expect(isPlainObject({})).toBe(true);
    expect(isPlainObject([])).toBe(false);
    expect(isPlainObject(null)).toBe(false);
    expect(isPlainObject("x")).toBe(false);
  });

  it("isInteger means finite with no fraction; booleans are not numbers", () => {
    expect([1, 1.0, -0, 1e300].map(isInteger)).toEqual([true, true, true, true]);
    expect([1.5, Number.NaN, Number.POSITIVE_INFINITY, true, "1"].map(isInteger)).toEqual([false, false, false, false, false]);
  });

  it("isUnsafeInteger flags integral numbers beyond 2^53 - 1 only", () => {
    expect(isUnsafeInteger(MAX_SAFE_INTEGER)).toBe(false);
    expect(isUnsafeInteger(-MAX_SAFE_INTEGER)).toBe(false);
    expect(isUnsafeInteger(MAX_SAFE_INTEGER + 1)).toBe(true);
    expect(isUnsafeInteger(-1e300)).toBe(true);
    expect(isUnsafeInteger(1e300 / 3 + 0.5)).toBe(true); // still integral at that magnitude
    expect(isUnsafeInteger(Number.POSITIVE_INFINITY)).toBe(false);
    expect(isUnsafeInteger("9007199254740993")).toBe(false);
  });
});

describe("formatNumber", () => {
  it("prints like ECMAScript Number::toString", () => {
    expect([1e-7, 42.5, 1e21, 100, -0, 0.1 + 0.2, 123456789012345680000].map(formatNumber)).toEqual([
      "1e-7",
      "42.5",
      "1e+21",
      "100",
      "0",
      "0.30000000000000004",
      "123456789012345680000",
    ]);
  });
});

describe("compareCodePoints", () => {
  it("orders by code point, so astral characters sort after the BMP private use area", () => {
    // UTF-16 code units would put U+1F600 (D83D DE00) before U+FFFF; code points put it after.
    expect(compareCodePoints(GRIN, "\u{FFFF}")).toBeGreaterThan(0);
    expect(compareCodePoints("\u{FFFF}", GRIN)).toBeLessThan(0);
    expect(compareCodePoints(GRIN, "\u{E000}")).toBeGreaterThan(0);
    expect("\u{FFFF}" < GRIN).toBe(false); // what default string comparison gets wrong
  });

  it("orders BMP strings like default comparison, shorter prefix first", () => {
    expect(compareCodePoints("a", "b")).toBeLessThan(0);
    expect(compareCodePoints("ab", "a")).toBeGreaterThan(0);
    expect(compareCodePoints("same", "same")).toBe(0);
    expect(compareCodePoints("\u{D7FF}", "\u{E000}")).toBeLessThan(0);
  });

  it("sorts keys by code point", () => {
    expect(sortedKeys({ [GRIN]: 1, "\u{FFFF}": 2, b: 3, a: 4 })).toEqual(["a", "b", "\u{FFFF}", GRIN]);
  });
});

describe("codePointLength", () => {
  it("counts surrogate pairs once and lone surrogates once each", () => {
    expect(codePointLength("")).toBe(0);
    expect(codePointLength(`a${GRIN}b`)).toBe(3);
    expect(codePointLength("\uD83D")).toBe(1);
    expect(codePointLength("\uD83Dx")).toBe(2);
    expect(codePointLength("\uDE00\uD83D")).toBe(2);
    expect(codePointLength("e\u{301}")).toBe(2); // combining marks are their own code points
  });
});

describe("quote", () => {
  it("uses JSON string escaping and escapes lone surrogates", () => {
    expect(quote('a"b\\\n')).toBe('"a\\"b\\\\\\n"');
    expect(quote("\uD800")).toBe('"\\ud800"');
    expect(quote(GRIN)).toBe(`"${GRIN}"`);
  });
});

describe("formatValue", () => {
  it("renders compact JSON with sorted keys and ECMAScript numbers", () => {
    expect(formatValue({ b: [1.5, true, null], a: "x" })).toBe('{"a":"x","b":[1.5,true,null]}');
    expect(formatValue(1e-7)).toBe("1e-7");
    expect(formatValue(false)).toBe("false");
  });

  it("drops undefined members and names undefined itself", () => {
    expect(formatValue({ a: undefined, b: 1 })).toBe('{"b":1}');
    expect(formatValue(undefined)).toBe("undefined");
  });

  it("falls back to String() for values JSON cannot hold", () => {
    expect(formatValue(Number.NaN)).toBe("NaN");
    expect(formatValue(10n)).toBe("10");
    expect(formatValue(Symbol("s"))).toBe("Symbol(s)");
  });

  it("truncates to 80 code points with an ellipsis", () => {
    const long = "x".repeat(100);
    const out = formatValue(long);
    expect(FORMAT_VALUE_MAX).toBe(80);
    expect(out).toBe(`"${"x".repeat(76)}...`);
    expect(codePointLength(out)).toBe(80);
  });

  it("counts code points, not UTF-16 units, when truncating", () => {
    // 50 emoji are 102 UTF-16 units quoted, but only 52 code points: no truncation.
    expect(formatValue(GRIN.repeat(50))).toBe(`"${GRIN.repeat(50)}"`);
    // 100 emoji: 102 code points, cut to 77 plus "..." without splitting a surrogate pair.
    const out = formatValue(GRIN.repeat(100));
    expect(out).toBe(`"${GRIN.repeat(76)}...`);
    expect(codePointLength(out)).toBe(80);
  });

  it("keeps a value of exactly 80 code points whole", () => {
    const exact = `"${"y".repeat(78)}"`;
    expect(formatValue("y".repeat(78))).toBe(exact);
    expect(formatValue("y".repeat(79))).toBe(`"${"y".repeat(76)}...`);
  });
});

describe("stableJson", () => {
  it("sorts keys by code point and prints numbers per ECMAScript", () => {
    expect(stableJson({ b: 1e21, a: [0.5, -0], [GRIN]: null, "\u{FFFF}": "z" })).toBe(
      `{"a":[0.5,0],"b":1e+21,"\u{FFFF}":"z","${GRIN}":null}`,
    );
  });

  it("indents with LF and the given number of spaces", () => {
    expect(stableJson({ b: [1, {}], a: { c: [] } }, { indent: 2 })).toBe(
      ["{", '  "a": {', '    "c": []', "  },", '  "b": [', "    1,", "    {}", "  ]", "}"].join("\n"),
    );
  });

  it("is one line by default and for indent 0", () => {
    expect(stableJson({ a: [1, 2] }, { indent: 0 })).toBe('{"a":[1,2]}');
  });

  it("omits undefined members and writes undefined array items as null, like JSON.stringify", () => {
    expect(stableJson({ a: undefined, b: [undefined, 1] })).toBe('{"b":[null,1]}');
    expect(stableJson({ a: undefined })).toBe("{}");
  });

  it("accepts null-prototype objects", () => {
    const o = Object.assign(Object.create(null) as Record<string, unknown>, { k: 1 });
    expect(stableJson(o)).toBe('{"k":1}');
  });

  it.each([
    [Number.NaN, "value: NaN is not JSON"],
    [{ a: [1, Number.POSITIVE_INFINITY] }, "a[1]: Infinity is not JSON"],
    [[{ when: new Date(0) }], "[0].when: a Date is not JSON"],
    [{ f: () => 1 }, "f: a function is not JSON"],
    [{ n: 1n }, "n: a bigint is not JSON"],
    [new Map(), "value: a Map is not JSON"],
    [undefined, "value: undefined is not JSON"],
  ])("throws core.json_invalid for %o", (value, message) => {
    let caught: unknown;
    try {
      stableJson(value);
    } catch (err) {
      caught = err;
    }
    expect(caught).toBeInstanceOf(ViewportError);
    expect((caught as ViewportError).code).toBe("core.json_invalid");
    expect((caught as ViewportError).message).toBe(message);
  });
});

describe("parseJson", () => {
  it("returns the value or ok: false, never throwing", () => {
    expect(parseJson('{"a":[1,2]}')).toEqual({ ok: true, value: { a: [1, 2] } });
    expect(parseJson("null")).toEqual({ ok: true, value: null });
    expect(parseJson("{nope")).toEqual({ ok: false });
    expect(parseJson("NaN")).toEqual({ ok: false });
    expect(parseJson("")).toEqual({ ok: false });
  });
});
