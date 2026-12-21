/**
 * SHA-256 of `bytes` as lower-case hex, or `undefined` where Web Crypto is missing (a browser
 * page on plain http); each caller decides what a missing digest means.
 */
export async function sha256Hex(bytes: Uint8Array): Promise<string | undefined> {
  const subtle = globalThis.crypto?.subtle;
  if (!subtle) return undefined;
  const digest = await subtle.digest("SHA-256", bytes as BufferSource);
  return Array.from(new Uint8Array(digest), (b) => b.toString(16).padStart(2, "0")).join("");
}
