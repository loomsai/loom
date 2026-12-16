import type { DiscussionDocument, DiscussionHit, DiscussionTurn } from "../api";
import { displayLink } from "./displayLink";
import { truncate } from "./format";

// A meeting's or chat's turns as the Library shows them. A turn's char range counts Unicode
// code points (the server's string indices), so text is cut with `codePointSlice`: a
// `String.prototype.slice` counts UTF-16 units and drifts after the first emoji.

let memo: { text: string; points: string[] } | null = null;

/** The code points `start` to `end` (exclusive) of `text`. The split of the last text is kept,
 *  so the turns of one document split it once. */
export function codePointSlice(text: string, start: number, end: number): string {
  if (memo?.text !== text) memo = { text, points: Array.from(text) };
  return memo.points.slice(Math.max(0, start), Math.max(0, end)).join("");
}

/** `m:ss` under an hour, `h:mm:ss` from one hour. */
function clockText(ms: number): string {
  const whole = Math.floor(Math.max(0, ms) / 1000);
  const hours = Math.floor(whole / 3600);
  const minutes = Math.floor((whole % 3600) / 60);
  const seconds = String(whole % 60).padStart(2, "0");
  return hours ? `${hours}:${String(minutes).padStart(2, "0")}:${seconds}` : `${minutes}:${seconds}`;
}

/** Where a turn starts, as the server words it: "12:34 into the recording", "12:34 into the
 *  meeting" at a Meet export's time markers, or "0:05 into recording 2 of 2" for a meeting
 *  recorded in several files, where `ms` counts from that file's start. */
export function offsetText(ms: number, precision: string, file = 1, files = 1): string {
  if (precision === "marker") return `${clockText(ms)} into the meeting`;
  if (files > 1 && file >= 1) return `${clockText(ms)} into recording ${file} of ${files}`;
  return `${clockText(ms)} into the recording`;
}

/** Where to go in a recording that opens at its start: "then go to 12:34", or "then go to 0:05
 *  in recording 2 of 2" for a later file of a meeting recorded in several; '' without a
 *  turn's own offset. */
export function goToText(at: number | null, precision: string, file: number, files: number): string {
  if (at === null || precision !== "turn") return "";
  return files > 1 && file >= 1
    ? `then go to ${clockText(at)} in recording ${file} of ${files}`
    : `then go to ${clockText(at)}`;
}

/** Where a turn can be opened: a meeting's recording (which opens at its start, so `goTo` says
 *  where to go in it), a chat message's own link, or the transcript in its store; null when
 *  none is kept. */
export function turnLink(
  turn: DiscussionTurn,
  discussion: Pick<DiscussionDocument, "recording_link" | "recording_files" | "time_precision">,
  doc: { source_link?: string | null },
): { label: string; href: string; goTo: string } | null {
  if (discussion.recording_link) {
    const { recording_files: files, time_precision: precision } = discussion;
    const goTo = goToText(turn.offset_start_ms, precision, turn.recording_file, files);
    return { label: "Open recording", href: discussion.recording_link, goTo };
  }
  if (turn.permalink) return { label: "Open in Slack", href: turn.permalink, goTo: "" };
  if (doc.source_link) return { label: "Open transcript in Drive", href: doc.source_link, goTo: "" };
  return null;
}

/** The names a cited passage shows, as the agent's `speaker=` label lists them: three, then
 *  "and N more". */
export function speakerText(speakers: string[]): string {
  const shown = speakers.slice(0, 3).join(", ");
  return speakers.length > 3 ? `${shown} and ${speakers.length - 3} more` : shown;
}

/** Where a meeting passage plays: "12:34–12:51 into the recording" from its first cited turn's
 *  start to its last one's end; the first start alone when the two are in different recording
 *  files or the last has no end ("19:58 into recording 1 of 2"), and at a Meet export's time
 *  markers ("12:34 into the meeting"). "" for a chat, a section and a turn with no offset. */
export function citedSpanText(d: Pick<DiscussionHit, "kind" | "time_precision" | "recording_files" | "turns">): string {
  const first = d.turns[0];
  const last = d.turns[d.turns.length - 1];
  if (d.kind !== "meeting" || !first || first.offset_start_ms === null) return "";
  const start = first.offset_start_ms;
  const end = last.recording_file === first.recording_file ? last.offset_end_ms : null;
  if (d.time_precision !== "turn" || end === null || end <= start) {
    return offsetText(start, d.time_precision, first.recording_file, d.recording_files);
  }
  const span = `${clockText(start)}–${clockText(end)}`;
  const files = d.recording_files;
  return files > 1 && first.recording_file >= 1
    ? `${span} into recording ${first.recording_file} of ${files}`
    : `${span} into the recording`;
}

/** Where a cited passage can be opened (`turnLink` of its first cited turn), checked as any
 *  link the dashboard shows; null when none is kept. */
export function citedLink(
  d: DiscussionHit,
  sourceLink: string | null | undefined,
): { label: string; href: string; goTo: string } | null {
  const first = d.turns[0];
  const link = first
    ? turnLink(first, d, { source_link: sourceLink })
    : d.recording_link
      ? { label: "Open recording", href: d.recording_link, goTo: "" }
      : null;
  const href = link ? displayLink(link.href) : null;
  return link && href ? { ...link, href } : null;
}

/** A low-confidence span of a meeting's text: words its transcript's vendor scored low. */
export type LowConfidenceSpan = DiscussionDocument["low_confidence_spans"][number];

/** A piece of a text: words of one low-confidence span, or the text between spans (null). */
export type Piece = { text: string; span: LowConfidenceSpan | null };

/** Code points `start` to `end` of `text`, cut where each of `spans` (ranges in the same text)
 *  starts and ends: each piece with the span it lies in, null between them. */
export function spanPieces(text: string, start: number, end: number, spans: LowConfidenceSpan[]): Piece[] {
  const pieces: Piece[] = [];
  let at = start;
  const inside = spans.filter((s) => s.char_start < end && s.char_end > start);
  for (const s of [...inside].sort((a, b) => a.char_start - b.char_start)) {
    const from = Math.max(s.char_start, at);
    const to = Math.min(s.char_end, end);
    if (to <= from) continue;
    if (from > at) pieces.push({ text: codePointSlice(text, at, from), span: null });
    pieces.push({ text: codePointSlice(text, from, to), span: s });
    at = to;
  }
  if (at < end) pieces.push({ text: codePointSlice(text, at, end), span: null });
  return pieces;
}

/** `pieces` with their whitespace collapsed as one text's would be (each run one space, none
 *  at either end), so they still join into that text. */
function collapsed(pieces: Piece[]): Piece[] {
  const out: Piece[] = [];
  let spaced = true; // a space the text would start with is dropped
  for (const p of pieces) {
    let text = p.text.replace(/\s+/g, " ");
    if (spaced && text.startsWith(" ")) text = text.slice(1);
    if (!text) continue;
    spaced = text.endsWith(" ");
    out.push({ ...p, text });
  }
  while (out.length) {
    const last = out[out.length - 1];
    const text = last.text.trimEnd();
    if (text) {
      out[out.length - 1] = { ...last, text };
      break;
    }
    out.pop();
  }
  return out;
}

/** `pieces` as a row's excerpt shows their text: whitespace collapsed, then cut to `max`
 *  UTF-16 units with an ellipsis where `truncate` cuts the joined text. */
export function excerptPieces(pieces: Piece[], max: number): Piece[] {
  const kept = collapsed(pieces);
  const whole = kept.map((p) => p.text).join("");
  const shown = truncate(whole, max);
  // `truncate` keeps a prefix of the text and adds a one-unit ellipsis.
  const cut = shown === whole ? whole.length : shown.length - 1;
  const out: Piece[] = [];
  let at = 0;
  for (const p of kept) {
    if (at >= cut) break;
    out.push({ ...p, text: p.text.slice(0, cut - at) });
    at += p.text.length;
  }
  if (cut < whole.length) out.push({ text: "…", span: null });
  return out;
}

/** A span's score as its line and note print it: two decimals. */
export function scoreText(score: number): string {
  return score.toFixed(2);
}

/** What a screen reader reads after a low-confidence span's words. */
export function lowConfidenceNote(s: LowConfidenceSpan): string {
  return `low confidence ${scoreText(s.asr_confidence)}, check the recording`;
}

/** The pointer tooltip of a low-confidence span: the note again, for a mouse. */
export function lowConfidenceTip(s: LowConfidenceSpan): string {
  return `Low confidence (${scoreText(s.asr_confidence)}): check the recording`;
}

/** Where a span's words are said: its own offset, else the start of the turn that holds it,
 *  into that turn's recording file when the meeting has several, as the server words it; ""
 *  when neither is known, or when the file is unknown in a meeting recorded in several. */
function spanTime(
  s: LowConfidenceSpan,
  turns: DiscussionTurn[],
  discussion: Pick<DiscussionDocument, "recording_files">,
): string {
  const turn = turns.find((t) => t.char_start <= s.char_start && s.char_start < t.char_end);
  const ms = s.offset_ms >= 0 ? s.offset_ms : (turn?.offset_start_ms ?? null);
  const files = discussion.recording_files;
  if (ms === null || (!turn && files > 1)) return "";
  return turn && files > 1 && turn.recording_file >= 1
    ? `${clockText(ms)} into recording ${turn.recording_file} of ${files}`
    : clockText(ms);
}

/** The visible line under a text with low-confidence words, the CLI's: "Low confidence: Rusk
 *  (0.42) at 12:40, eighteen (0.31) at 12:41. Check the recording."; "" for none. Each span's
 *  words are read from `text`, where its range counts. */
export function lowConfidenceLine(
  text: string,
  spans: LowConfidenceSpan[],
  turns: DiscussionTurn[],
  discussion: Pick<DiscussionDocument, "recording_files">,
): string {
  const words = [...spans]
    .sort((a, b) => a.char_start - b.char_start)
    .map((s) => {
      const said = codePointSlice(text, s.char_start, s.char_end).replace(/\s+/g, " ").trim();
      if (!said) return "";
      const at = spanTime(s, turns, discussion);
      return `${said} (${scoreText(s.asr_confidence)})${at ? ` at ${at}` : ""}`;
    })
    .filter(Boolean);
  return words.length ? `Low confidence: ${words.join(", ")}. Check the recording.` : "";
}
