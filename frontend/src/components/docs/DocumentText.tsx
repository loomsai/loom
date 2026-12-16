import { Fragment, type ReactNode, useId } from "react";
import { flushSync } from "react-dom";
import type { HiddenPassage, MarkOut } from "../../api/knowledge";
import { docsText } from "../../lib/docsText";
import { backCount, markWords, trustLabel, trustText } from "../../lib/trust";
import { changeLink, MarkCallout, type MarkCalloutProps, sectionName } from "./MarkCallout";

/** The line a mark's callout sits above: its section heading's first line, 1-based; 0 (the
 *  document level, or a line past the text) puts it above the text. */
const lineOf = (mark: Pick<MarkOut, "line">, lines: number) => {
  const line = mark.line ?? 0;
  return line >= 1 && line <= lines ? line : 0;
};

export interface DocumentTextProps {
  /** The text as `knowledge.get` serves it. */
  text: string;
  /** The open marks; each `line` is where its section starts in `text`. */
  marks: readonly MarkOut[];
  callout: (mark: MarkOut) => ReactNode;
  /** The passages its original hid (`include_hidden`), offsets in code points of `text`. */
  passages?: readonly HiddenPassage[];
}

/** A passage's [start, end) in UTF-16 units of the text. */
interface PassageRange {
  start: number;
  end: number;
  passage: HiddenPassage;
}

/** Each passage's range in `text`, in order: the server's offsets count code points, a JS
 *  string indexes UTF-16 units. One past the text or overlapping the one before it is drawn
 *  as text. */
function passageRanges(text: string, passages: readonly HiddenPassage[]): PassageRange[] {
  if (passages.length === 0) return [];
  const unit = [0];
  for (const ch of text) unit.push(unit[unit.length - 1] + ch.length);
  const out: PassageRange[] = [];
  let at = 0;
  for (const passage of [...passages].sort((a, b) => a.start - b.start)) {
    const start = unit[passage.start];
    const end = unit[passage.end];
    if (start === undefined || end === undefined || start < at) continue;
    out.push({ start, end, passage });
    at = end;
  }
  return out;
}

/** One run of the text, from UTF-16 unit `offset`: each part of a passage dimmed, its label
 *  on hover and as its description, and struck through with "agents don't read this" when
 *  agents do not read it. */
function RunText({ text, offset, ranges }: { text: string; offset: number; ranges: readonly PassageRange[] }) {
  const id = useId();
  const end = offset + text.length;
  const parts: ReactNode[] = [];
  let at = 0;
  for (const [i, r] of ranges.entries()) {
    const start = Math.max(r.start, offset) - offset;
    const stop = Math.min(r.end, end) - offset;
    if (stop <= 0 || start >= text.length) continue;
    if (start > at) parts.push(text.slice(at, start));
    const { excluded, label } = r.passage;
    parts.push(
      // Parts never move: the text and its offsets come from one read.
      <span
        key={i}
        title={label}
        aria-describedby={`${id}-${i}`}
        className={excluded ? "opacity-60 line-through" : "opacity-60"}
      >
        {text.slice(start, stop)}
        {excluded && <span className="sr-only"> (agents don't read this)</span>}
        <span id={`${id}-${i}`} hidden>
          {label}
        </span>
      </span>,
    );
    at = stop;
  }
  if (at < text.length) parts.push(text.slice(at));
  return <pre className="m-0 whitespace-pre-wrap font-sans text-xs leading-normal text-text-muted">{parts}</pre>;
}

/**
 * The extracted text, drawn as plain text and split into runs at each open mark's line, its
 * callout directly above the first line of its section (document-level marks above the
 * text), with each passage its original hid marked. The one renderer of a document's text in
 * the preview.
 */
export function DocumentText({ text, marks, callout, passages = [] }: DocumentTextProps) {
  const lines = text.split("\n");
  const at = new Map<number, MarkOut[]>();
  for (const m of marks) {
    const line = lineOf(m, lines.length);
    at.set(line, [...(at.get(line) ?? []), m]);
  }
  // Each line's first UTF-16 unit, so a run knows where it sits in the text.
  const lineStart = [0];
  for (const line of lines) lineStart.push(lineStart[lineStart.length - 1] + line.length + 1);
  // Each run starts at a marked line, so its callouts sit directly above it.
  const starts = [...new Set([1, ...at.keys()].filter((l) => l > 0))].sort((a, b) => a - b);
  const runs = starts.map((from, i) => ({
    from,
    text: lines.slice(from - 1, (starts[i + 1] ?? lines.length + 1) - 1).join("\n"),
  }));
  const ranges = passageRanges(text, passages);
  const callouts = (line: number) => (at.get(line) ?? []).map((m) => <Fragment key={m.mark_id}>{callout(m)}</Fragment>);
  return (
    <div className="px-1 pb-4">
      {callouts(0)}
      {runs.map((run) => (
        <div key={run.from}>
          {callouts(run.from)}
          {run.text && <RunText text={run.text} offset={lineStart[run.from - 1]} ranges={ranges} />}
        </div>
      ))}
    </div>
  );
}

/** The jump list's title: the trust word's mark classes, then the marks back to their
 *  anchored text, named apart and counted in no trust word. */
export function jumpTitle(marks: readonly MarkOut[]): string {
  const back = backCount(marks);
  return [
    docsText("ui.callout.jump", { trust_words: trustText(markWords(marks)) }),
    back ? docsText("ui.callout.jump_back", { n: String(back) }) : "",
  ]
    .filter(Boolean)
    .join(" · ");
}

export interface JumpListProps {
  marks: readonly MarkOut[];
  /** Opens the text, then scrolls to the mark's callout and focuses it. */
  onJump: (mark: MarkOut) => void;
}

/** Every callout of the document, above the text and outside its disclosure, so it shows
 *  whether the text is open or not. */
export function JumpList({ marks, onJump }: JumpListProps) {
  const titleId = useId();
  if (marks.length === 0) return null;
  return (
    <section aria-labelledby={titleId} className="mt-4 rounded-lg bg-surface-2 p-3 text-xs">
      <h3 id={titleId} className="m-0 text-sm font-semibold text-text">
        {jumpTitle(marks)}
      </h3>
      <ul className="m-0 mt-2 list-none space-y-1 p-0">
        {marks.map((m) => (
          <li key={m.mark_id}>
            <button
              type="button"
              onClick={() => onJump(m)}
              className="inline-flex flex-wrap items-center gap-2 rounded px-1 py-0.5 text-left hover:bg-surface-3"
            >
              <span className="text-text-muted">{trustLabel(m)}</span>
              <span className="text-text underline">{sectionName(m)}</span>
            </button>
          </li>
        ))}
      </ul>
    </section>
  );
}

/** The element id of a mark's callout. */
export const calloutId = (mark: Pick<MarkOut, "mark_id">) => `mark-callout-${mark.mark_id}`;

/** Opens the text that holds a mark's callout (`open` sets it shown), then scrolls the
 *  callout into view and moves focus to it. */
export function jumpToCallout(mark: Pick<MarkOut, "mark_id">, open: () => void): void {
  flushSync(open);
  const el = document.getElementById(calloutId(mark));
  el?.scrollIntoView?.({ block: "start" });
  el?.focus();
}

export interface MarkedTextProps extends Omit<MarkCalloutProps, "mark" | "id" | "changeHref"> {
  text: string;
  marks: readonly MarkOut[];
  passages?: readonly HiddenPassage[];
  /** The document link template of a repository, by id; "" for none. */
  templateOf: (repo: string) => string;
}

/** The text with a callout above each marked section and its hidden passages marked. */
export function MarkedText({ text, marks, passages, templateOf, ...callout }: MarkedTextProps) {
  return (
    <DocumentText
      text={text}
      marks={marks}
      passages={passages}
      callout={(m) => <MarkCallout {...callout} mark={m} id={calloutId(m)} changeHref={changeLink(m, templateOf)} />}
    />
  );
}
