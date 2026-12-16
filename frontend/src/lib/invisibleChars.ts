// Characters that render as nothing, written as a visible escape `⟨U+XXXX⟩` wherever a
// person reviews text an agent wrote: a draft, its diff and its change note. The ranges
// are the server's rule (server/core/invisible_chars.py), generated into
// invisibleRanges.ts; tests/fixtures/invisible_chars.json holds the same table.
import { INVISIBLE_RANGES } from "./invisibleRanges";

const hex = (cp: number) => `\\u{${cp.toString(16)}}`;

/** Any one character that renders as nothing. */
export const INVISIBLE = new RegExp(`[${INVISIBLE_RANGES.map(([a, b]) => `${hex(a)}-${hex(b)}`).join("")}]`, "gu");

/** The escape of one code point: at least four upper-case hex digits. */
export function codepointName(cp: number): string {
  return `U+${cp.toString(16).toUpperCase().padStart(4, "0")}`;
}

export type Revealed = string | { codepoint: string };

/** `text` as plain runs and, in their place, each character that renders as nothing. */
export function revealInvisible(text: string): Revealed[] {
  const out: Revealed[] = [];
  let last = 0;
  for (const m of text.matchAll(INVISIBLE)) {
    const at = m.index ?? 0;
    if (at > last) out.push(text.slice(last, at));
    out.push({ codepoint: codepointName(m[0].codePointAt(0) ?? 0) });
    last = at + m[0].length;
  }
  if (last < text.length) out.push(text.slice(last));
  return out;
}

/** How many more characters that render as nothing `after` holds than `before`. */
export function countAdded(before: string, after: string): number {
  const count = (t: string) => (t.match(INVISIBLE) ?? []).length;
  return Math.max(0, count(after) - count(before));
}
