import type { DecisionCheckFlag, DecisionQuote } from "../api";

// A meeting decision's check flags as people read them: one chip per marked text, its
// category from the flag that is not a near-term match ("Russia · name · may be 'Rusk'"),
// and the quote's flagged spans, each in a wrapper a chip names. Agent text and the CLI
// print the same grouping as `Check …` lines.

/** The flags on one text, whitespace and case aside. */
export interface FlagGroup {
  key: string;
  flags: DecisionCheckFlag[];
  /** The flag that names the category: the first that is no near-term match. */
  lead: DecisionCheckFlag;
  /** A near-term flag's glossary term; '' without one. */
  suggestion: string;
  /** A person confirmed or edited the decision at its current content. */
  reviewed: boolean;
  /** Where to listen, as the server serves the first flag's; '' with no offset. */
  offsetText: string;
}

/** A flagged span of a quote's words, in the wrapper `id` its chips name. */
export interface FlagSpan {
  start: number;
  end: number;
  flags: DecisionCheckFlag[];
  id: string;
}

/** A flag's text as the server and the CLI tell texts apart (`check_flags.fold`): whitespace
 *  runs as one space, case folded. Upper then lower case folds as Python's `casefold` does
 *  where `toLowerCase` alone does not: "ß" and "SS" both read "ss". */
function textKey(text: string): string {
  return text.split(/\s+/).filter(Boolean).join(" ").toUpperCase().toLowerCase();
}

/** The flags grouped by their text, in the order the server serves them. */
export function flagGroups(flags: DecisionCheckFlag[]): FlagGroup[] {
  const groups = new Map<string, DecisionCheckFlag[]>();
  for (const f of flags) {
    const key = textKey(f.text);
    groups.set(key, [...(groups.get(key) ?? []), f]);
  }
  return [...groups].map(([key, on]) => ({
    key,
    flags: on,
    lead: on.find((f) => f.category !== "term_near") ?? on[0],
    suggestion: on.find((f) => f.category === "term_near")?.suggestion ?? "",
    reviewed: on.every((f) => f.reviewed),
    offsetText: on[0].offset_text ?? "",
  }));
}

/** "number", "name" or "term": a near-term flag reads as a term. */
export function categoryWord(flag: DecisionCheckFlag): string {
  return flag.category === "term_near" ? "term" : flag.category;
}

/** "18 · number", "Russia · name · may be 'Rusk'". */
export function chipLabel(g: FlagGroup): string {
  const parts = [g.lead.text, categoryWord(g.lead)];
  if (g.suggestion) parts.push(`may be '${g.suggestion}'`);
  return parts.join(" · ");
}

/** The words a flagged span's hidden note says: "check flag: number", with ", may be Rusk"
 *  when a flag on it names a suggestion. */
export function flagNote(flags: DecisionCheckFlag[]): string {
  const kind = flags[0] ? categoryWord(flags[0]) : "word";
  const suggestion = flags.find((f) => f.suggestion)?.suggestion;
  return `check flag: ${kind}${suggestion ? `, may be ${suggestion}` : ""}`;
}

/** The flagged spans of the outcome quote's words, by start, an overlapping span dropped,
 *  each in the wrapper `<idPrefix>-<n>`. A flag on that quote (index 0) marks its own
 *  characters; any other marks the first place the quote's words, past the speaker's
 *  label, hold its text as whole words, case and whitespace aside, since a text the
 *  outcome repeats is flagged on the outcome alone. Offsets count code points, as the
 *  server's do. */
export function flagSpans(
  idPrefix: string,
  flags: DecisionCheckFlag[],
  quote: Pick<DecisionQuote, "text" | "speaker">,
): FlagSpan[] {
  const { text } = quote;
  const length = Array.from(text).length;
  const from = wordsStart(quote);
  const byRange = new Map<string, Omit<FlagSpan, "id">>();
  for (const f of flags) {
    const own = f.field === "quote" && f.quote_index === 0;
    const [start, end] = own ? [f.char_start, f.char_end] : (wordsAt(text, f.text, from) ?? [0, 0]);
    if (start >= end || end > length) continue;
    const key = `${start}:${end}`;
    const span = byRange.get(key) ?? { start, end, flags: [] };
    span.flags.push(f);
    byRange.set(key, span);
  }
  const spans: FlagSpan[] = [];
  let at = 0;
  for (const s of [...byRange.values()].sort((a, b) => a.start - b.start)) {
    if (s.start < at) continue;
    spans.push({ ...s, id: `${idPrefix}-${spans.length}` });
    at = s.end;
  }
  return spans;
}

/** Where a quote's words start, in UTF-16 units: past a leading "<speaker>: " label that
 *  names its speaker, which the server finds no flag in (`check_flags._texts`); else 0. */
function wordsStart({ text, speaker }: Pick<DecisionQuote, "text" | "speaker">): number {
  const label = /^\s*([^:\n]{1,80}):\s/u.exec(text);
  if (!label) return 0;
  const key = textKey(label[1]);
  return key && key === textKey(speaker) ? label[0].length : 0;
}

/** Where `text` first holds `words` as whole words at or past UTF-16 unit `from`, in any
 *  case, a whitespace run matching any other: [start, end) in code points; undefined when
 *  it does not. */
function wordsAt(text: string, words: string, from: number): [number, number] | undefined {
  const parts = words
    .split(/\s+/)
    .filter(Boolean)
    .map((w) => w.replace(/[.*+?^${}()|[\]\\]/g, "\\$&"));
  if (parts.length === 0) return undefined;
  const pattern = new RegExp(`(?<![\\p{L}\\p{N}_])${parts.join("\\s+")}(?![\\p{L}\\p{N}_])`, "giu");
  pattern.lastIndex = from;
  const found = pattern.exec(text);
  if (!found) return undefined;
  const start = Array.from(text.slice(0, found.index)).length;
  return [start, start + Array.from(found[0]).length];
}

/** The span on screen that holds one of the group's flags; undefined when none does. */
export function spanOf(g: FlagGroup, spans: FlagSpan[]): FlagSpan | undefined {
  return spans.find((s) => s.flags.some((f) => g.flags.includes(f)));
}
