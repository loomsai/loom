import { useEffect, useRef, useState } from "react";
import { Badge } from "@clickhouse/click-ui/Badge";
import { Icon } from "@clickhouse/click-ui/Icon";
import { TextAreaField } from "@clickhouse/click-ui/TextAreaField";
import { checkQuote, QUOTE_MAX, QUOTE_MIN, type Identity, type QuoteAnswer } from "../api";
import { Alert } from "../components/ui";
import { BusyButton } from "../components/ui/BusyButton";
import { fieldError } from "../components/ui/fieldError";
import { errorLine } from "../lib/errorWords";
import { fmtInt } from "../lib/format";

interface Props {
  place: Pick<Identity, "org" | "namespace">;
  sourceUri: string;
  /** The revision of the text the dialog shows: a quote is checked against that text. */
  revision: number;
  /** The document's text as the dialog holds it, in which a found quote is located. */
  text: string;
}

// Why nothing was compared, by the reason the server gives.
const NOT_CHECKED: Record<string, string> = {
  superseded: "The document changed after it was opened here. Close it and open it again to check its current text.",
  // The preview also shows a document a connected source serves, and nothing in it says which
  // kind this one is: the words hold for both.
  missing:
    "This library stores no live document at this address. Either it was deleted after it was opened here, or a connected source serves it, and a connected source's documents are not checked.",
  unreadable: "You can no longer read this document.",
  revision_not_recorded:
    "This document has no revision number yet, so there is no text to check a quote against. It gets one the next time it is saved.",
  quote_too_short: `The quote is shorter than ${QUOTE_MIN} characters once its spacing is evened out.`,
  too_large: "This document's text is longer than a check reads.",
  over_budget: "This document is past what one check reads.",
};

/** What is wrong with the quote as typed, or null: the bounds the server holds it to. */
function problemWith(quote: string): string | null {
  const words = quote.split(/\s+/).filter(Boolean).join(" ");
  if (words.length < QUOTE_MIN) return `Enter at least ${QUOTE_MIN} characters.`;
  if (quote.length > QUOTE_MAX) return `Enter at most ${fmtInt(QUOTE_MAX)} characters.`;
  return null;
}

const WORD = "[\\p{L}\\p{N}_]";
// The characters of the document shown on each side of a found quote, and of a long quote
// the characters shown from each of its ends.
const CONTEXT = 160;

/** A found quote as the document has it, between the rest of its sentence on each side. */
export interface Passage {
  before: string;
  quote: string;
  after: string;
}

const oneLine = (s: string) => s.replace(/\s+/g, " ");

/**
 * Where the quote's words stand in `text` as written, on whole words and with any spacing
 * between them: the words and the rest of their sentence, each cut to a bound; null when this
 * plain search finds no such place. Only for showing where a found quote is: the verdict is the
 * server's, which also folds compatibility characters and reads text written without spaces, so
 * a found quote can have no place here.
 */
export function passageOf(text: string, quote: string): Passage | null {
  const words = quote.split(/\s+/).filter(Boolean);
  if (!words.length) return null;
  const body = words.map((w) => w.replace(/[.*+?^${}()|[\]\\]/g, "\\$&")).join("\\s+");
  const before = new RegExp(`^${WORD}`, "u").test(words[0]) ? `(?<!${WORD})` : "";
  const after = new RegExp(`${WORD}$`, "u").test(words[words.length - 1]) ? `(?!${WORD})` : "";
  const at = new RegExp(before + body + after, "u").exec(text);
  if (!at) return null;
  const end = at.index + at[0].length;
  // The sentence runs back to the end of the one before it and on to its own end; a blank
  // line ends one too. Past the bound, the cut falls between words and is marked.
  let lead = text.slice(Math.max(0, at.index - CONTEXT), at.index);
  const sentenceStart = [...lead.matchAll(/[.!?]\s+|\n\s*\n/g)].pop();
  if (sentenceStart) lead = lead.slice(sentenceStart.index + sentenceStart[0].length);
  else if (at.index > CONTEXT) lead = `… ${lead.replace(/^\S*\s+/, "")}`;
  // Words that end their own sentence have nothing after them to show.
  let tail = /[.!?]$/.test(at[0]) ? "" : text.slice(end, end + CONTEXT);
  const sentenceEnd = /[.!?](?=\s)|\n\s*\n/.exec(tail);
  if (sentenceEnd) tail = tail.slice(0, sentenceEnd.index + (sentenceEnd[0].trim() ? 1 : 0));
  else if (tail && end + CONTEXT < text.length) tail = `${tail.replace(/\s+\S*$/, "")} …`;
  const found = oneLine(at[0]);
  return {
    before: oneLine(lead).trimStart(),
    quote: found.length > 2 * CONTEXT ? `${found.slice(0, CONTEXT)} … ${found.slice(-CONTEXT)}` : found,
    after: oneLine(tail).trimEnd(),
  };
}

function Verdict({ answer, passage }: { answer: QuoteAnswer; passage: Passage | null }) {
  if (answer.verdict === "found")
    return (
      <>
        <Badge text="Found" state="success" size="sm" />
        <div className="min-w-0">
          <p className="m-0">
            These words are in this document's text. The check compares words: it does not say whether they support a
            claim.
          </p>
          {passage && (
            <p className="m-0 mt-2 border-l-2 border-border pl-2 text-text-muted break-words">
              <span className="sr-only">Where they are in the extracted text: </span>
              {passage.before}
              <mark className="bg-accent/15 text-text font-medium">{passage.quote}</mark>
              {passage.after}
            </p>
          )}
        </div>
      </>
    );
  if (answer.verdict === "not_in_cited_revision")
    return (
      <>
        <Badge text="Not found" state="danger" size="sm" />
        <p className="m-0">
          {answer.reason === "partial_word"
            ? "These words appear in this document's text only as part of longer words: quote whole words."
            : "These words are not in this document's text. The match is exact, so a retyped or reworded quote is not found."}
        </p>
      </>
    );
  return (
    <>
      <Badge text="Not checked" state="neutral" size="sm" />
      <p className="m-0">
        {NOT_CHECKED[answer.reason] ?? (
          <>
            Nothing was compared (<span className="font-mono">{answer.reason || "no reason given"}</span>).
          </>
        )}
      </p>
    </>
  );
}

/**
 * "Check a quote" in the Library's document preview: whether words a person pastes are in
 * the document's stored text, as an agent's citation of it is checked. A disclosure, closed
 * until asked for, under the extracted text.
 */
export function CheckQuote({ place, sourceUri, revision, text }: Props) {
  const [open, setOpen] = useState(false);
  const [quote, setQuote] = useState("");
  const [problem, setProblem] = useState<string | null>(null);
  const [busy, setBusy] = useState(false);
  // The answer, with where the words it was asked about stand in the text.
  const [checked, setChecked] = useState<{ answer: QuoteAnswer; passage: Passage | null } | null>(null);
  const [failure, setFailure] = useState<string | null>(null);
  // The check in flight: aborted when the quote changes or the dialog closes, so its answer
  // is never drawn.
  const inFlight = useRef<AbortController | null>(null);
  useEffect(() => () => inFlight.current?.abort(), []);

  const onCheck = async () => {
    const wrong = problemWith(quote);
    setProblem(wrong);
    if (wrong) return;
    const ac = new AbortController();
    inFlight.current = ac;
    setBusy(true);
    setChecked(null);
    setFailure(null);
    try {
      const answer = await checkQuote(place, sourceUri, revision, quote, ac.signal);
      if (!ac.signal.aborted)
        setChecked({ answer, passage: answer.verdict === "found" ? passageOf(text, quote) : null });
    } catch (e) {
      if (!ac.signal.aborted) setFailure(`Couldn't check the quote: ${errorLine(e, { read: true })}`);
    } finally {
      if (!ac.signal.aborted) setBusy(false);
    }
  };

  return (
    <div className="border-t border-border">
      <button
        type="button"
        aria-expanded={open}
        onClick={() => setOpen((v) => !v)}
        className="w-full flex items-center justify-between px-1 py-2.5 text-xs text-text-muted hover:text-text hover:bg-surface-2 transition-colors"
      >
        <span>Check a quote</span>
        <Icon name={open ? "chevron-down" : "chevron-right"} size="xs" aria-hidden="true" />
      </button>
      {open && (
        <div className="px-1 pb-4">
          <TextAreaField
            id="check-quote-text"
            label="Quote"
            value={quote}
            onChange={(v) => {
              setQuote(v);
              // A verdict is about the words it was given: changed words show none, and a
              // check of the earlier words still in flight is given up.
              inFlight.current?.abort();
              setBusy(false);
              setProblem(null);
              setChecked(null);
              setFailure(null);
            }}
            rows={3}
            placeholder="Paste the words to look for in this document."
            {...fieldError("check-quote-error", problem)}
            // The hint stays tied to the field beside an error.
            aria-describedby={problem ? "check-quote-error check-quote-hint" : "check-quote-hint"}
          />
          <p id="check-quote-hint" className="mt-1 mb-3 text-xs text-text-muted">
            At least {QUOTE_MIN} characters, written as they are in the document. Spacing and line breaks may differ.
          </p>
          <BusyButton type="secondary" htmlType="button" busy={busy} onClick={() => void onCheck()}>
            Check quote
          </BusyButton>
          {/* Always mounted, so a verdict that arrives is announced. */}
          <div role="status" className="mt-3 flex items-start gap-2 text-xs text-text empty:hidden">
            {checked && <Verdict answer={checked.answer} passage={checked.passage} />}
          </div>
          {failure && <Alert role="alert" className="mt-3" state="danger" size="small" text={failure} />}
        </div>
      )}
    </div>
  );
}
