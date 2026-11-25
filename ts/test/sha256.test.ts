import { createHash } from "node:crypto";
import { describe, expect, it } from "vitest";
import { sha256Hex } from "../src/sha256.js";

const reference = (input: string | Uint8Array) => createHash("sha256").update(input).digest("hex");

describe("sha256Hex", () => {
  // FIPS 180-2 / NIST CSRC example vectors.
  it.each([
    ["the empty string", "", "e3b0c44298fc1c149afbf4c8996fb92427ae41e4649b934ca495991b7852b855"],
    ['"abc" (one block)', "abc", "ba7816bf8f01cfea414140de5dae2223b00361a396177a9cb410ff61f20015ad"],
    [
      "448 bits (padding spills into a second block)",
      "abcdbcdecdefdefgefghfghighijhijkijkljklmklmnlmnomnopnopq",
      "248d6a61d20638b8e5c026930c3e6039a33ce45964ff2167f6ecedd419db06c1",
    ],
    [
      "896 bits (two full blocks)",
      "abcdefghbcdefghicdefghijdefghijkefghijklfghijklmghijklmnhijklmnoijklmnopjklmnopqklmnopqrlmnopqrsmnopqrstnopqrstu",
      "cf5b16a778af8380036ce59e7b0492370b249b11e8f07a51afac45037afee9d1",
    ],
  ])("matches the NIST vector for %s", (_, input, digest) => {
    expect(sha256Hex(input)).toBe(digest);
  });

  it("matches the NIST vector for one million 'a' (15,625 blocks)", () => {
    expect(sha256Hex("a".repeat(1_000_000))).toBe("cdc76e5c9914fb9281a1c7e284d73e67f1809a48a497200e046d39ccc7112cd0");
  });

  it("hashes the UTF-8 encoding of non-ASCII text", () => {
    for (const s of ["caf\u{E9}", "\u{1F600} refund", "\u{4E2D}\u{6587}", "\u{FEFF}bom"]) expect(sha256Hex(s)).toBe(reference(s));
  });

  it("agrees with node:crypto at every length around the block and padding boundaries", () => {
    for (let n = 0; n <= 130; n++) {
      const s = "x".repeat(n);
      expect(sha256Hex(s), `length ${n}`).toBe(reference(s));
    }
  });

  it("hashes raw bytes, including bytes that are not valid UTF-8", () => {
    const bytes = new Uint8Array([0x00, 0xff, 0xfe, 0x80, 0xc3]);
    expect(sha256Hex(bytes)).toBe(reference(bytes));
    expect(sha256Hex(new Uint8Array())).toBe(sha256Hex(""));
  });
});
