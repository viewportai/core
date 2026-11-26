import { describe, expect, it } from "vitest";
import { SpecError, type SpecIssue } from "../src/errors.js";
import { loadYaml, MAX_ALIAS_NODES, MAX_DEPTH } from "../src/yaml/index.js";

const value = (text: string) => loadYaml(text).value;

/** The single issue loadYaml reports for `text`. */
function issue(text: string, file?: string): SpecIssue {
  try {
    loadYaml(text, file === undefined ? {} : { file });
  } catch (err) {
    expect(err).toBeInstanceOf(SpecError);
    expect((err as SpecError).code).toBe("core.yaml_invalid");
    expect((err as SpecError).issues).toHaveLength(1);
    return (err as SpecError).issues[0] as SpecIssue;
  }
  throw new Error("expected loadYaml to throw");
}

describe("loadYaml: YAML 1.2 core schema", () => {
  it("reads null, booleans, integers and floats; everything else is a string", () => {
    expect(
      value(
        [
          "nulls: [~, null, Null, NULL]",
          "empty:",
          "bools: [true, True, TRUE, false, False, FALSE]",
          "not_bools: [yes, no, on, off, y, n]",
          "ints: [0, -7, +3, 017, 0o17, 0x1F, 0xff]",
          "floats: [1.5, -0.5, .5, 1., 1e3, 2.5E-1, +1.0e+2]",
          "strings: [1_000, 0b11, nULL, tRUE, 12:30, '42', \"true\"]",
        ].join("\n"),
      ),
    ).toEqual({
      nulls: [null, null, null, null],
      empty: null,
      bools: [true, true, true, false, false, false],
      not_bools: ["yes", "no", "on", "off", "y", "n"],
      ints: [0, -7, 3, 17, 15, 31, 255],
      floats: [1.5, -0.5, 0.5, 1, 1000, 0.25, 100],
      strings: ["1_000", "0b11", "nULL", "tRUE", "12:30", "42", "true"],
    });
  });

  it("reads an empty document as null", () => {
    expect(value("")).toBeNull();
    expect(value("# only a comment\n")).toBeNull();
  });

  it("never produces -0", () => {
    expect(Object.is(value("-0"), 0)).toBe(true);
    expect(Object.is(value("-0.0"), 0)).toBe(true);
  });

  it("keeps block and quoted scalars as strings", () => {
    expect(value("a: |\n  line 1\n  line 2\nb: >-\n  folded\n  text\nc: '1'\n")).toEqual({
      a: "line 1\nline 2\n",
      b: "folded text",
      c: "1",
    });
  });

  it("makes every key a string: the key's own text", () => {
    expect(value('1: a\ntrue: b\n~: c\n1.50: d\n"": e\n')).toEqual({ "1": "a", true: "b", "~": "c", "1.50": "d", "": "e" });
  });

  it("honors the standard tags", () => {
    expect(
      value(
        "a: !!str 12\nb: !!int '12'\nc: !!float 1\nd: !!float '2.5'\ne: !!bool 'true'\nf: !!null ''\ng: ! 12\nh: !!map {k: 1}\ni: !!seq [1]\n",
      ),
    ).toEqual({
      a: "12",
      b: 12,
      c: 1,
      d: 2.5,
      e: true,
      f: null,
      g: "12",
      h: { k: 1 },
      i: [1],
    });
  });

  it("expands aliases into copies", () => {
    const v = value("base: &b {retries: 3, tags: [x]}\nother: *b\n") as { base: object; other: object };
    expect(v.other).toEqual({ retries: 3, tags: ["x"] });
    expect(v.other).not.toBe(v.base);
  });

  it("resolves an anchor to its latest definition, including anchors on keys", () => {
    expect(value("a: &x 1\nb: &x 2\nc: *x\n")).toEqual({ a: 1, b: 2, c: 2 });
    expect(value("&k key: v\nref: *k\n")).toEqual({ key: "v", ref: "key" });
  });
});

describe("loadYaml: strictness", () => {
  it("rejects duplicate keys, pointing at the second one", () => {
    expect(issue("name: a\nother: 1\nname: b\n", "case.yaml")).toEqual({
      path: "name",
      code: "duplicate_key",
      message: 'duplicate key "name" (first at line 1)',
      file: "case.yaml",
      line: 3,
      column: 1,
    });
    expect(issue("a:\n  1: x\n  '1': y\n")).toMatchObject({ path: 'a["1"]', code: "duplicate_key", line: 3, column: 3 });
  });

  it("rejects merge keys", () => {
    expect(issue("base: &b {a: 1}\nchild:\n  <<: *b\n")).toEqual({
      path: 'child["<<"]',
      code: "merge_key",
      message: "merge keys (<<) are not supported; repeat the fields or use an alias",
      line: 3,
      column: 3,
    });
    expect(value("'<<': quoted is fine\n")).toEqual({ "<<": "quoted is fine" });
  });

  it("rejects complex keys", () => {
    expect(issue("? [a, b]\n: 1\n")).toEqual({
      path: "",
      code: "yaml_syntax",
      message: "explicit keys (? key) are not supported",
      line: 1,
      column: 1,
    });
    expect(issue("[a, b]: 1\n")).toEqual({
      path: "",
      code: "yaml_syntax",
      message: "a flow collection cannot be a key",
      line: 1,
      column: 1,
    });
  });

  it("rejects custom and unsupported tags", () => {
    expect(issue("a: !secret x\n")).toEqual({
      path: "a",
      code: "unsupported_tag",
      message: "unsupported tag !secret",
      line: 1,
      column: 12,
    });
    // Positions point at the tagged node, identically in Python.
    expect(issue("a: !!binary aGk=\n")).toMatchObject({ code: "unsupported_tag", message: "unsupported tag !!binary", column: 13 });
    expect(issue("a: !!set {x: null}\n")).toMatchObject({ code: "unsupported_tag", message: "unsupported tag !!set", column: 10 });
    expect(issue("a: !!omap [x: 1]\n")).toMatchObject({ code: "unsupported_tag", message: "unsupported tag !!omap", column: 11 });
    expect(issue("a: !!timestamp 2026-01-01\n")).toMatchObject({ code: "unsupported_tag" });
  });

  it("rejects scalars that do not fit their tag", () => {
    expect(issue("a: !!int 1.5\n")).toMatchObject({ path: "a", code: "tag_mismatch", message: '"1.5" is not a valid !!int' });
    expect(issue("a: !!float x\n")).toMatchObject({ code: "tag_mismatch", message: '"x" is not a valid !!float' });
    expect(issue("a: !!bool yes\n")).toMatchObject({ code: "tag_mismatch", message: '"yes" is not a valid !!bool' });
    expect(issue("a: !!null nil\n")).toMatchObject({ code: "tag_mismatch", message: '"nil" is not a valid !!null' });
  });

  it("rejects values JSON cannot hold", () => {
    for (const t of [".inf", "-.Inf", "+.INF", ".nan", ".NaN"])
      expect(issue(`x: ${t}\n`)).toMatchObject({ path: "x", code: "not_json", message: `${t} is not representable in JSON` });
    expect(issue("x: !!float .nan\n")).toMatchObject({ code: "not_json" });
  });

  it("rejects integers beyond 2^53 - 1 in every notation", () => {
    expect(value("[9007199254740991, -9007199254740991]")).toEqual([9007199254740991, -9007199254740991]);
    for (const t of ["9007199254740992", "-9007199254740992", "0x20000000000000", "0o400000000000000000", "1e300"])
      expect(issue(`n: ${t}\n`)).toMatchObject({
        path: "n",
        code: "unsafe_integer",
        message: "integer outside +/-(2^53 - 1); quote it as a string",
      });
  });

  it("rejects more than one document", () => {
    expect(issue("a: 1\n---\nb: 2\n")).toEqual({
      path: "",
      code: "multiple_documents",
      message: "expected one YAML document",
      line: 2,
      column: 1,
    });
  });

  it("reports syntax errors with a position", () => {
    const i = issue("a: [1, 2\nb: 3\n", "bad.yaml");
    expect(i).toMatchObject({ path: "", code: "yaml_syntax", file: "bad.yaml" });
    expect(i.line).toBeGreaterThanOrEqual(1);
    expect(i.message).not.toContain("\n");
    expect(issue("a: *nowhere\n")).toMatchObject({ code: "yaml_syntax" });
  });

  it("names the file in the error message", () => {
    try {
      loadYaml("a: 1\na: 2\n", { file: "evals/refund.yaml" });
      expect.unreachable();
    } catch (err) {
      expect((err as SpecError).message).toBe(
        'evals/refund.yaml is invalid (1 issue)\n  evals/refund.yaml:2:1 a: duplicate key "a" (first at line 1)',
      );
    }
    expect(() => loadYaml("a: 1\na: 2\n")).toThrow('a: duplicate key "a" (first at line 1)');
  });
});

describe("loadYaml: alias expansion cap", () => {
  // Each level is ten aliases of the previous one. Expanding *a costs 11 nodes (the list and its 10 items), so the
  // levels cost 110, 1,110 and 11,110 aliased nodes: a billion-laughs document trips the cap at the fourth.
  const level = (name: string, ref: string) => `${name}: &${name} [${Array(10).fill(`*${ref}`).join(", ")}]`;
  const laughs = ["a: &a [x, x, x, x, x, x, x, x, x, x]", level("b", "a"), level("c", "b")];

  it("expands documents under 10,000 aliased nodes", () => {
    expect(MAX_ALIAS_NODES).toBe(10_000);
    const v = value(laughs.join("\n")) as { c: unknown[][][] };
    expect(v.c.flat(2)).toHaveLength(1000);
  });

  it("stops a billion-laughs document", () => {
    expect(issue([...laughs, level("d", "c")].join("\n"))).toMatchObject({
      code: "alias_limit",
      message: "aliases expand to more than 10000 nodes",
      line: 4,
    });
  });
});

describe("YamlDocument.locate", () => {
  const doc = loadYaml(
    [
      "name: refund",
      "expect:",
      "  tools:",
      "    - name: issue_refund",
      "      args: {amount: 42.5}",
      "  \u{1F600}: emoji key",
      "list:",
      "- a",
      "- b",
    ].join("\n"),
    { file: "case.yaml" },
  );

  it("keeps the file name", () => {
    expect(doc.file).toBe("case.yaml");
    expect(loadYaml("a: 1")).not.toHaveProperty("file");
  });

  it("finds values and keys by path, 1-based, with columns in code points", () => {
    expect(doc.locate([])).toEqual({ line: 1, column: 1 });
    expect(doc.locate(["name"])).toEqual({ line: 1, column: 7 });
    expect(doc.locate(["name"], "key")).toEqual({ line: 1, column: 1 });
    expect(doc.locate(["expect", "tools", 0, "name"])).toEqual({ line: 4, column: 13 });
    expect(doc.locate(["expect", "tools", 0, "args", "amount"])).toEqual({ line: 5, column: 22 });
    expect(doc.locate(["expect", "\u{1F600}"])).toEqual({ line: 6, column: 6 });
    expect(doc.locate(["list", 1])).toEqual({ line: 9, column: 3 });
  });

  it("returns undefined for paths that were not written", () => {
    expect(doc.locate(["nope"])).toBeUndefined();
    expect(doc.locate(["list", 5])).toBeUndefined();
  });

  it("locates an empty value just after its key", () => {
    const d = loadYaml("a:\nb: 1\n");
    expect(d.value).toEqual({ a: null, b: 1 });
    expect(d.locate(["a"])).toEqual({ line: 1, column: 3 });
    expect(d.locate(["a"], "key")).toEqual({ line: 1, column: 1 });
  });

  it("locates values expanded from an alias at the alias", () => {
    const d = loadYaml("base: &b\n  retries: 3\ncopy: *b\n");
    expect(d.locate(["copy", "retries"])).toEqual({ line: 3, column: 7 });
    expect(d.locate(["base", "retries"])).toEqual({ line: 2, column: 12 });
  });
});

describe("loadYaml at the nesting cap", () => {
  const shapes: Record<string, (n: number) => string> = {
    block: (n) => `${Array.from({ length: n - 1 }, (_, i) => `${"  ".repeat(i)}a:\n`).join("")}${"  ".repeat(n - 1)}a: x\n`,
    compact: (n) => `${"- ".repeat(n)}x\n`,
    flow: (n) => `${"[".repeat(n)}${"]".repeat(n)}`,
  };
  for (const [name, make] of Object.entries(shapes))
    it(`${name}: ${MAX_DEPTH} levels load and one more is refused`, () => {
      expect(() => loadYaml(make(MAX_DEPTH))).not.toThrow();
      expect(issue(make(MAX_DEPTH + 1)).code).toBe("nesting_limit");
    });
});

describe("loadYaml cost", () => {
  it("is linear for long keys and deep nesting", () => {
    const longKey = `"${"k ".repeat(5000)}":\n${"- 1\n".repeat(20_000)}`;
    const deep = `${"[".repeat(255)}${"1,".repeat(20_000)}1${"]".repeat(255)}`;
    for (const text of [longKey, deep]) {
      const start = performance.now();
      const doc = loadYaml(text);
      expect(performance.now() - start).toBeLessThan(5000); // was quadratic: a 100 KB key document ran for minutes
      expect(doc.locate([])).toBeDefined();
    }
  });
});
