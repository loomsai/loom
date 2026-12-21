/**
 * The JavaScript SHA-256 the dashboard hashes a notice with: the FIPS 180-4 test vectors,
 * multi-byte UTF-8, and Web Crypto's digest at every length across the padding's block
 * boundaries.
 */
import { describe, expect, it } from "vitest";
import { sha256Hex } from "./sha256";

describe("sha256Hex", () => {
  it.each([
    ["", "e3b0c44298fc1c149afbf4c8996fb92427ae41e4649b934ca495991b7852b855"],
    ["abc", "ba7816bf8f01cfea414140de5dae2223b00361a396177a9cb410ff61f20015ad"],
    [
      "abcdbcdecdefdefgefghfghighijhijkijkljklmklmnlmnomnopnopq",
      "248d6a61d20638b8e5c026930c3e6039a33ce45964ff2167f6ecedd419db06c1",
    ],
    ["Café — 読む 🧵", "ff319fc7bebe3f8e204fba538c7af2f0308a7c4f43f01e848369d881210123a8"],
  ])("hashes %j", (text, hex) => {
    expect(sha256Hex(text)).toBe(hex);
  });

  it("answers Web Crypto's digest at every length up to three blocks", async () => {
    for (let n = 0; n <= 3 * 64 + 1; n++) {
      const text = "é".repeat(n % 7) + "x".repeat(n);
      const digest = await crypto.subtle.digest("SHA-256", new TextEncoder().encode(text));
      const hex = [...new Uint8Array(digest)].map((b) => b.toString(16).padStart(2, "0")).join("");
      expect(sha256Hex(text), `${n}`).toBe(hex);
    }
  });
});
