import { describe, expect, it } from "vitest";
import { type CompiledRegex, tryCompileRegex } from "../src/regex.js";

function compile(pattern: string, flags?: string): CompiledRegex {
  const re = tryCompileRegex(pattern, flags);
  if (typeof re === "string") throw new Error(re);
  return re;
}

describe("tryCompileRegex", () => {
  it("searches unanchored and remembers pattern and flags", () => {
    const re = compile("R-[0-9]+", "i");
    expect(re.test("refund r-42 issued")).toBe(true);
    expect(re.test("refund pending")).toBe(false);
    expect(re.pattern).toBe("R-[0-9]+");
    expect(re.flags).toBe("i");
  });

  it("is case sensitive and line oriented unless flags say otherwise", () => {
    expect(compile("abc").test("ABC")).toBe(false);
    expect(compile("^b$").test("a\nb")).toBe(false);
    expect(compile("^b$", "m").test("a\nb")).toBe(true);
    expect(compile("a.b").test("a\nb")).toBe(false);
    expect(compile("a.b", "s").test("a\nb")).toBe(true);
  });

  it("accepts flags in any order and repeated", () => {
    const re = compile("^A.B$", "smis");
    expect(re.test("x\na\nb")).toBe(true);
    expect(re.flags).toBe("smis");
  });

  it("rejects flags other than i, m and s", () => {
    expect(tryCompileRegex("a", "g")).toBe('invalid flags "g": use i, m, s');
    expect(tryCompileRegex("a", "iu")).toBe('invalid flags "iu": use i, m, s');
  });

  it("rejects what RE2 does not support, such as lookaround and backreferences", () => {
    for (const p of ["(?=a)", "(?<!a)b", "(a)\\1"]) {
      const r = tryCompileRegex(p);
      expect(typeof r).toBe("string");
      expect(r as string).toMatch(/^invalid RE2 pattern: /);
      expect(r as string).not.toMatch(/error parsing regexp/);
    }
  });

  it("rejects malformed patterns", () => {
    expect(tryCompileRegex("(unclosed")).toMatch(/^invalid RE2 pattern: missing closing \)/);
    expect(tryCompileRegex("[z-a]")).toMatch(/^invalid RE2 pattern: /);
  });

  it("matches code points, not UTF-16 units", () => {
    expect(compile("^.$").test("\u{1F600}")).toBe(true);
  });
});
