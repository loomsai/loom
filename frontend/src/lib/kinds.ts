// How the dashboard words a row's kind and state: the twins of the server's
// `record_kinds` (`REASON_WORDS`, `pursuit`) and `served_label` (`set_aside_words`,
// `kind_label`), so a badge reads as the label every other read prints; and the note lines
// and confirms of a refuted or set-aside upstream, or of one that holds again.
import { useEffect, useState } from "react";
import { getMemoryById } from "../api";
import type { Kind, KindState } from "../api/kinds";
import type { UpstreamChange } from "../api/upstream";
import { formatValue } from "./format";
import { sharedTurn } from "./inTurn";
import { shared } from "./sharedReads";
import { dayOf, isStateChange, writerName } from "./upstream";

export const KINDS: readonly Kind[] = ["requirement", "hypothesis", "experiment", "decision"];

/** Whether a memory type is one of the four kinds. */
export const isKind = (memoryType?: string | null): memoryType is Kind => KINDS.includes(memoryType as Kind);

/** The words a set-aside label prints for each reason; `other` prints the note's first words
 *  instead. `tests/unit/test_reason_words_twin.py` holds this literal to the server's. */
export const REASON_WORDS: Record<string, string> = {
  priority: "priorities changed",
  constraint: "a constraint",
  scope: "out of scope",
  premise: "a premise changed",
};

/** Why a row is no longer pursued: refuted wins over set aside; "" while it is pursued. */
export type Pursuit = "refuted" | "set_aside" | "";

export function pursuit(state?: KindState | null): Pursuit {
  if (state?.kind === "hypothesis" && state.status === "refuted") return "refuted";
  return state?.set_aside ? "set_aside" : "";
}

// The next three equal the server's (`tests/unit/test_reason_words_twin.py`).
// The `kind-status-by:` value of a status its writer stated.
const WRITER = "writer";
// The longest key a refuted label prints; a longer one ends in "…".
const KEY_CHARS = 60;
// The note words a set-aside label quotes.
const NOTE_WORDS_CHARS = 40;
// What a label leaves out: parentheses, brackets, double quotes and control characters.
const LABEL_DROPS = /[()[\]"\p{C}]/gu;

// The whitespace Python's `str.split()` folds, which is not JS's `\s`: U+001C-U+001F and
// U+0085 are spaces to Python and U+FEFF is not.
const SPACE = /[\t-\r\x1c-\x20\x85\xa0\u1680\u2000-\u200a\u2028\u2029\u202f\u205f\u3000]+/u;
const oneLine = (text: string) => text.split(SPACE).filter(Boolean).join(" ");
const joined = (...parts: string[]) => parts.filter(Boolean).join(", ");

/** `raw` on one line without what a label leaves out, cut to `limit` characters. */
function labelText(raw: string, limit = Infinity): string {
  return [...oneLine(oneLine(raw).replace(LABEL_DROPS, ""))].slice(0, limit).join("").trimEnd();
}

/** `text` on one line, cut at the last space within `limit` characters (at `limit` when it
 *  holds none), ending in "…" when cut. */
function firstWords(text: string, limit: number): string {
  const line = [...oneLine(text)];
  if (line.length <= limit) return line.join("");
  const head = line.slice(0, limit + 1).join("");
  const space = head.lastIndexOf(" ");
  return `${(space > 0 ? head.slice(0, space) : line.slice(0, limit).join("")).trimEnd()}…`;
}

/** The set-aside label without its parentheses, `set aside: a constraint, "infra budget
 *  cut", 15 Dec`; "" when the row is not set aside, refuted or not. */
export function setAsideWords(state?: KindState | null): string {
  const aside = state?.set_aside;
  if (!aside) return "";
  const note = firstWords(labelText(aside.note ?? ""), NOTE_WORDS_CHARS);
  return `set aside: ${joined(REASON_WORDS[aside.reason] ?? "", note && `"${note}"`, dayOf(aside.on))}`.trimEnd();
}

/** The label of a row's state, `(refuted by exp:latency-run, 14 Dec)` or `(set aside:
 *  priorities changed, 14 Dec)`; "" when it is neither refuted nor set aside. */
export function kindLabel(state?: KindState | null): string {
  if (state && pursuit(state) === "refuted") {
    const by = state.status_by;
    const cut = [...labelText(by, KEY_CHARS + 1)].length > KEY_CHARS;
    // No experiment named: the status is the one its writer stated.
    const who = !by || by === WRITER ? "its writer" : `${labelText(by, KEY_CHARS)}${cut ? "…" : ""}`;
    return `(${joined(`refuted by ${who}`, dayOf(state.status_on))})`;
  }
  const words = setAsideWords(state);
  return words ? `(${words})` : "";
}

// ===== Upstream notes on a refuted, set-aside or reinstated row =====

// The longest excerpt a note line quotes.
const EXCERPT_CHARS = 80;

const excerptId = (org: string, memoryId: string) => `excerpt:${org}:${memoryId}`;
// A tab of 100 groups asks for up to 100 excerpts: a few reads out at once.
const excerptTurn = sharedTurn(4);

/** The upstream's text as a note line quotes it, or null when it cannot be read or comes
 *  without its value (a high row): one read per row for 30 s, whoever asks. */
const readExcerpt = (org: string, memoryId: string): Promise<string | null> =>
  shared(excerptId(org, memoryId), 30_000, () =>
    excerptTurn(() => getMemoryById(org, memoryId, { omit_high_value: true })),
  )
    .then((r) => (r.found && r.value != null ? firstWords(formatValue(r.value), EXCERPT_CHARS) : null))
    .catch(() => null);

/** The excerpts of the refuted, set-aside and reinstated upstreams of `changes`, by upstream
 *  `memory_id`; an id still reading is absent. */
export function useExcerpts(org: string, changes: UpstreamChange[]): Map<string, string | null> {
  const ids = [...new Set(changes.filter((c) => isStateChange(c.change)).map((c) => c.memory_id))];
  const wanted = ids.join("\n");
  // Every answer so far, by `excerptId`, so a new org never shows another's.
  const [read, setRead] = useState<ReadonlyMap<string, string | null>>(new Map());
  useEffect(() => {
    let live = true;
    for (const id of wanted ? wanted.split("\n") : [])
      void readExcerpt(org, id).then((text) => {
        if (live) setRead((prev) => new Map(prev).set(excerptId(org, id), text));
      });
    return () => {
      live = false;
    };
  }, [org, wanted]);
  return new Map(
    ids.flatMap((id) => (read.has(excerptId(org, id)) ? [[id, read.get(excerptId(org, id)) ?? null]] : [])),
  );
}

/** Whether a note line waits for `c`'s excerpt: its change quotes one not read yet. */
export const excerptPending = (c: UpstreamChange, excerpts: Map<string, string | null>) =>
  isStateChange(c.change) && !excerpts.has(c.memory_id);

/** The note under a refuted or set-aside upstream, or one that holds again under a row set
 *  aside for it, quoting `excerpt` (the key when it is null); null under every other change. */
export function noteLine(c: UpstreamChange, excerpt: string | null): string | null {
  const up = excerpt === null ? c.key : `"${excerpt}"`;
  const day = dayOf(c.changed_at);
  if (c.change === "refuted")
    return `Rests on ${up}, refuted by ${c.cause?.experiment_key || "its writer"} on ${day}. Does this still hold?`;
  if (c.change === "reinstated")
    return `Rested on ${up}, which holds again since ${day}${c.changed_by ? ` (${writerName(c.changed_by)})` : ""}. Bring this back?`;
  if (c.change !== "set_aside") return null;
  const reason = c.cause?.reason;
  const words =
    reason === "other"
      ? firstWords(labelText(c.cause?.note ?? ""), NOTE_WORDS_CHARS)
      : (REASON_WORDS[reason ?? ""] ?? "");
  return `Rests on ${up}, set aside on ${day}${words && ` (${words})`}, though it may still be right. Is this still needed?`;
}

type Confirm = { title: string; message: string; confirmLabel: string };

/** The confirm before Set this aside too sets `row`, or these `k` rows, aside. */
export const asideConfirm = (row: string, k: number): Confirm =>
  k === 1
    ? {
        title: `Set ${row} aside because ${REASON_WORDS.premise}?`,
        message: "It stays findable, labelled set aside, and the memories that rest on it get a note.",
        confirmLabel: "Set aside",
      }
    : {
        title: `Set these ${k.toLocaleString()} aside because ${REASON_WORDS.premise}?`,
        message: "They stay findable, labelled set aside, and the memories that rest on them get a note.",
        confirmLabel: "Set aside",
      };

/** The confirm before Restore brings the set-aside `row`, or these `k` rows, back. */
export const restoreConfirm = (row: string, k = 1): Confirm =>
  k === 1
    ? {
        title: `Bring ${row} back?`,
        message:
          "It is no longer labelled set aside. The notes its set-aside raised clear, and the notes it settled show again.",
        confirmLabel: "Restore",
      }
    : {
        title: `Bring these ${k.toLocaleString()} back?`,
        message:
          "They are no longer labelled set aside. The notes their set-aside raised clear, and the notes it settled show again.",
        confirmLabel: "Restore",
      };
