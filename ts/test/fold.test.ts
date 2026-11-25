import { describe, expect, it } from "vitest";
import { foldCase } from "../src/fold.js";
import { CASEFOLD_UNICODE_VERSION } from "../src/generated/casefold.js";

describe("foldCase", () => {
  it("is pinned to Unicode 16.0.0", () => {
    expect(CASEFOLD_UNICODE_VERSION).toBe("16.0.0");
  });

  it("folds ASCII and Latin-1 letters and leaves everything else alone", () => {
    expect(foldCase("Refund ORDER A-1001 Ünïcödé")).toBe("refund order a-1001 ünïcödé");
    expect(foldCase("123 !? \n")).toBe("123 !? \n");
  });

  it("uses simple folding: one code point maps to one code point", () => {
    expect(foldCase("ß")).toBe("ß"); // full folding would give "ss"
    expect(foldCase("\u{1E9E}")).toBe("ß"); // capital sharp s, status S
    expect(foldCase("\u{130}")).toBe("\u{130}"); // dotted capital I has only T and F mappings
  });

  it("folds letters that toLowerCase treats differently", () => {
    expect(foldCase("\u{212A}")).toBe("k"); // KELVIN SIGN
    expect(foldCase("ς")).toBe("σ"); // final sigma folds to sigma; toLowerCase leaves it
    expect(foldCase("Σ")).toBe("σ");
    expect(foldCase("\u{B5}")).toBe("μ"); // MICRO SIGN
  });

  it("folds astral letters", () => {
    expect(foldCase("\u{10400}")).toBe("\u{10428}"); // DESERET CAPITAL LONG I
    expect(foldCase("\u{1F600}")).toBe("\u{1F600}");
  });

  it("is idempotent", () => {
    const s = "Straße ΣΑΣ \u{212A} \u{10400}";
    expect(foldCase(foldCase(s))).toBe(foldCase(s));
  });
});
