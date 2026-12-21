import { useEffect, useRef, useState } from "react";
import { Button } from "@clickhouse/click-ui/Button";
import { Checkbox } from "@clickhouse/click-ui/Checkbox";
import {
  DECIDE_MAX,
  decideSuggestions,
  listSuggestions,
  RELATION_WORDS,
  type Suggestion,
  type SuggestionDecided,
  type SuggestionsPage,
} from "../../api/suggestions";
import { confirmAction } from "../../components/ConfirmDialog";
import { TableSkeleton } from "../../components/Skeleton";
import { Unavailable } from "../../components/ui";
import { ListState } from "../../components/ui/ListState";
import { errorLine } from "../../lib/errorWords";
import { useAbortableEffect } from "../../lib/hooks";
import { REASON_WORDS } from "../../lib/kinds";
import { isOpAbsent } from "../../lib/opAbsent";
import { reviewDecided, useIdentity } from "../../lib/state";
import { useOpReason } from "../../lib/useOpReason";

export const LOADING = "Loading suggestions";
export const THINGS = "suggestions";
export const EMPTY = "No suggestions wait for review.";
export const NOT_READ = "The suggestions could not be read.";
export const UNKNOWN = "Suggestions become available when every server runs this release.";
export const INTRO =
  "Kinds and links Loom suggested from coding sessions. Nothing changes until a writer accepts one; a rejected suggestion is not suggested again.";
export const NO_WORKSTREAM = "No workstream";
export const MINE = "From my sessions";

/** Why no suggestions are being made, in the words the coding plugins and `loom worklist`
 *  print; any other reason reads "Suggestions are paused." */
export const PAUSED: Record<string, string> = {
  cost_cap:
    "Suggestions are paused: this namespace's spend over the last 24 hours, by suggestions or other work, " +
    "has reached the limit for suggestions. They resume as that spend ages out; a namespace admin can raise " +
    "daily_cost_cap_usd.",
  off: "Suggestions are off here, for this namespace or for this deployment.",
};
const PAUSED_ANY = "Suggestions are paused.";

/** What a person reads for the code a decision left an id with, never the code itself. */
export const CODE_WORDS: Record<string, string> = {
  not_found: "No longer available",
  not_pending: "Already decided",
  expired: "Expired",
  changed: "Changed since you loaded it; reload",
  row_changed: "Changed since you loaded it; reload",
  row_held: "Keep the memory first (Proposals)",
  not_permitted: "Only its writer can set this kind",
  needs_kind: "Accept the kind too",
  planned_has_outcome: "A planned experiment cannot support or refute",
  write_failed: "Not saved; try again",
};
// `not_permitted` on a link: an edge reaches every user's memories at its keys, so a token
// narrowed to one user or session adds none, and a decision may replace an older one only
// where the caller may retire it alone.
const LINK_NOT_PERMITTED = "This token cannot add links here";
const SUPERSEDE_NOT_PERMITTED = "This token cannot add links here, or you may not retire the older decision alone";
// A newer server's code.
const CODE_UNKNOWN = "Reload and try again";

export const rejectTitle = (k: number) => `Reject ${k} suggestion${k === 1 ? "" : "s"}?`;
export const rejectBody = (k: number) => `Loom will not suggest ${k === 1 ? "it" : "them"} again in this namespace.`;

/** The suggestions read past that name a memory the caller cannot read, or one that changed
 *  or left since the suggestion was made; "more" only after a listed one. */
export const hiddenLine = (n: number, more: boolean) =>
  `${n}${more ? " more" : ""} ${n === 1 ? "suggestion names a memory" : "suggestions name memories"} you cannot read or that changed since.`;

/** What a decision did: how many suggestions it decided, then the words of those it left. */
export function resultLine(decision: "accept" | "reject", done: number, notApplied: readonly string[]): string {
  const head = `${decision === "accept" ? "Accepted" : "Rejected"} ${done} suggestion${done === 1 ? "" : "s"}`;
  if (notApplied.length === 0) return `${head}.`;
  const words = [...new Set(notApplied.map((w) => w.charAt(0).toLowerCase() + w.slice(1)))];
  return `${head}; ${notApplied.length} not applied: ${words.join(", ")}.`;
}

const kindWords = (s: Suggestion) =>
  s.suggested_status ? `${s.suggested_kind} (${s.suggested_status})` : (s.suggested_kind ?? "");
const relationWord = (relation = "") => RELATION_WORDS[relation] ?? relation.replaceAll("_", " ");

/** A suggestion in words that hold no memory text: a kind and its status, or the relation's
 *  words around the other end's key. */
export function label(s: Suggestion): string {
  if (s.type === "kind") return kindWords(s);
  const word = relationWord(s.relation);
  return s.direction === "in" ? `${s.target_key} ${word} this` : `${word} ${s.target_key}`;
}

/** The other end's state after its text: refuted wins over set aside, as on its label. A
 *  reason of `other` prints no words, since they are a member's note. */
function targetState(s: Suggestion): string {
  if (s.target_status === "refuted") return " (hypothesis, refuted)";
  if (!s.target_set_aside) return "";
  const words = REASON_WORDS[s.target_set_aside];
  return words ? ` (set aside: ${words})` : " (set aside)";
}

/** An item's line: a kind and its status, or the relation's words around the other end's
 *  text, which a high-sensitivity memory withholds, and its state. */
function itemLine(s: Suggestion): string {
  if (s.type === "kind") return kindWords(s);
  const word = relationWord(s.relation);
  const text = s.target_excerpt ? `"${s.target_excerpt}"` : `${s.target_key} (text withheld)`;
  const target = `${text}${targetState(s)}`;
  return s.direction === "in" ? `${target} ${word} this` : `${word} ${target}`;
}

/** Who said what a link rests on. Never "you": every member reads the same page. */
function saidBy(s: Suggestion): string {
  if (s.said_by === "assistant") return "(said by the assistant)";
  if (!s.said_by_person) return "";
  return s.said_by === "mixed" ? `(said by ${s.said_by_person} and the assistant)` : `(said by ${s.said_by_person})`;
}

function codeWords(code: string, s: Suggestion): string {
  if (code === "not_permitted" && s.type === "link")
    return s.relation === "supersedes" ? SUPERSEDE_NOT_PERMITTED : LINK_NOT_PERMITTED;
  return CODE_WORDS[code] ?? CODE_UNKNOWN;
}

/** One memory's suggestions; `id` names its workstream and its memory, so it is unique. */
interface Row {
  id: string;
  key: string;
  excerpt: string;
  items: Suggestion[];
}

/** The suggestions by workstream, those of none last, then by memory in first-seen order. */
function groupsOf(items: readonly Suggestion[]): { workstream: string; rows: Row[] }[] {
  const byWork = new Map<string, Map<string, Suggestion[]>>();
  for (const s of items) {
    const work = s.workstream ?? "";
    const rows = byWork.get(work) ?? new Map<string, Suggestion[]>();
    byWork.set(work, rows);
    rows.set(s.memory_key, [...(rows.get(s.memory_key) ?? []), s]);
  }
  return [...byWork]
    .sort(([a], [b]) => Number(a === "") - Number(b === ""))
    .map(([workstream, rows]) => ({
      workstream,
      rows: [...rows].map(([key, its]) => ({
        id: JSON.stringify([workstream, key]),
        key,
        excerpt: its[0].memory_excerpt ?? "",
        items: its,
      })),
    }));
}

const PAGE = 50;
// The most suggestions one `memory.suggestions` call lists.
const LIST_MAX = 100;

/** The pages read, in order, and what the last one said. */
interface Loaded {
  items: Suggestion[];
  next: string;
  hidden: number;
  paused: string | null;
  /** The calls that read them. */
  calls: number;
}

const loadedOf = (page: SuggestionsPage, before?: Loaded): Loaded => ({
  items: [...(before?.items ?? []), ...(page.suggestions ?? [])],
  next: page.next_cursor ?? "",
  hidden: (before?.hidden ?? 0) + (page.hidden ?? 0),
  paused: page.paused_reason ?? null,
  calls: (before?.calls ?? 0) + 1,
});

/** Where focus goes once a decision's list is read again: the Accept of the item now at
 *  `item` in row `row`, else the heading of the row now at `index`, else Load more when the
 *  list goes on (Retry, shown in its place, when that read failed), else the empty line. */
type FocusAt = { row: string; index: number; item: number };

/**
 * The Review queue's Suggestions tab: the kinds and links Loom suggested from coding
 * sessions, by workstream, then by the memory each was suggested for. A viewer lists them;
 * a writer accepts or rejects each, or every one of a memory, bound to the text read.
 */
export function SuggestionsPanel() {
  const { org, namespace } = useIdentity();
  const decideReason = useOpReason("memory.suggestion_decide", namespace);
  const [mine, setMine] = useState(false);
  const [loaded, setLoaded] = useState<Loaded | null>(null);
  const [error, setError] = useState<unknown>(null);
  const [absent, setAbsent] = useState(false);
  const [reads, setReads] = useState(0);
  // A Load more or a read after a decision that failed: the list stays, and Retry reads again.
  const [unread, setUnread] = useState<{ more: boolean; error: unknown } | null>(null);
  const [reading, setReading] = useState(false);
  // The id of the row a decision runs on: one decision at a time.
  const [running, setRunning] = useState<string | null>(null);
  const [notApplied, setNotApplied] = useState<string[]>([]);
  const [failure, setFailure] = useState("");
  const [said, setSaid] = useState("");
  const box = useRef<HTMLDivElement>(null);
  const focusAt = useRef<FocusAt | null>(null);
  // The filter a read was asked under: an answer for another is dropped.
  const mineNow = useRef(mine);
  mineNow.current = mine;

  useAbortableEffect(
    (signal, live) => {
      setLoaded(null);
      setError(null);
      setUnread(null);
      // A decision's lines describe the list it was made on, not the one read now.
      setNotApplied([]);
      setFailure("");
      listSuggestions({ org, namespace }, { mine, limit: PAGE }, { signal })
        .then((page) => live() && setLoaded(loadedOf(page)))
        .catch((e: unknown) => {
          if (!live()) return;
          if (isOpAbsent(e)) setAbsent(true);
          else setError(e);
        });
    },
    [org, namespace, mine, reads],
  );

  /** Reads the page after the list (`more`), or, after a decision, the list again in place of
   *  it: as many suggestions as it held, in at most as many calls as read them, so the rows
   *  around the decided one stay listed. That read is fresh: a replica that has not seen the
   *  decision would list what it decided. */
  const read = async (more: boolean) => {
    const asked = mine;
    let got = more ? (loaded ?? undefined) : undefined;
    // How many the list holds once read.
    const want = (got?.items.length ?? 0) + (more ? PAGE : Math.max(PAGE, loaded?.items.length ?? 0));
    let calls = more ? 1 : (loaded?.calls ?? 1);
    setReading(true);
    try {
      do {
        const page = await listSuggestions(
          { org, namespace },
          { mine, limit: Math.min(LIST_MAX, want - (got?.items.length ?? 0)), fresh: !more, cursor: got?.next },
        );
        got = loadedOf(page, got);
      } while (--calls > 0 && got.next && got.items.length < want);
      if (mineNow.current !== asked) return;
      setLoaded(got);
      setUnread(null);
    } catch (e) {
      if (mineNow.current === asked) setUnread({ more, error: e });
    } finally {
      setReading(false);
    }
  };

  const groups = groupsOf(loaded?.items ?? []);
  const rows = groups.flatMap((g) => g.rows);
  const byId = new Map((loaded?.items ?? []).map((s) => [s.id, s]));

  useEffect(() => {
    const at = focusAt.current;
    if (!at || running || !loaded) return;
    focusAt.current = null;
    const row = rows.find((r) => r.id === at.row);
    const target = row
      ? `accept:${row.items[Math.min(at.item, row.items.length - 1)].id}`
      : rows.length
        ? `row:${rows[Math.min(at.index, rows.length - 1)].id}`
        : loaded.next
          ? unread
            ? "retry"
            : "more"
          : "empty";
    for (const el of box.current?.querySelectorAll<HTMLElement>("[data-focus-target]") ?? [])
      if (el.dataset.focusTarget === target) return el.focus();
  });

  const announce = (line: string) => setSaid((prev) => (prev === line ? `${line} ` : line));

  /** The kind suggestions an accept of `s` sends with it, or null when one is not loaded,
   *  and the item then says so before any press. */
  const needed = (s: Suggestion): Suggestion[] | null => {
    const ids = s.needs_kind ?? [];
    const found = ids.flatMap((id) => byId.get(id) ?? []);
    return found.length === ids.length ? found : null;
  };
  const withNeeds = (items: Suggestion[]) => [
    ...new Map(items.flatMap((s) => [s, ...(needed(s) ?? [])]).map((s) => [s.id, s])).values(),
  ];

  /** Sends `sent` as one decision, at most `DECIDE_MAX` ids a call, then reads the list again
   *  and moves focus to `at`. A rejection holds with no time limit, so it asks first. */
  const decide = async (decision: "accept" | "reject", sent: Suggestion[], row: Row, at: FocusAt) => {
    if (running || reading || decideReason) return;
    if (
      decision === "reject" &&
      !(await confirmAction({
        title: rejectTitle(sent.length),
        message: rejectBody(sent.length),
        confirmLabel: "Reject",
        danger: true,
      }))
    )
      return;
    setRunning(row.id);
    setNotApplied([]);
    setFailure("");
    const results: SuggestionDecided[] = [];
    let why = "";
    for (let i = 0; i < sent.length && !why; i += DECIDE_MAX) {
      try {
        results.push(...(await decideSuggestions({ org, namespace }, sent.slice(i, i + DECIDE_MAX), decision)));
      } catch (e) {
        // A replica a release behind, mid-upgrade, does not serve the op.
        why = isOpAbsent(e) ? UNKNOWN : errorLine(e);
      }
    }
    const answered = new Map(results.map((r) => [r.id, r]));
    const left = sent.flatMap((s) => {
      const r = answered.get(s.id);
      return r && !r.decided ? [{ s, words: codeWords(r.code ?? "", s) }] : [];
    });
    setNotApplied(left.map(({ s, words }) => `${s.memory_key}: ${label(s)}: ${words}`));
    const line = resultLine(
      decision,
      results.filter((r) => r.decided).length,
      left.map((l) => l.words),
    );
    setFailure(why);
    announce(why ? `${line} ${why}` : line);
    // A decided id, and one the call found decided or wrote stale, leave the list and the
    // count; one still pending stays in both.
    const gone = new Set(results.filter((r) => r.state !== "pending").map((r) => r.id));
    if (gone.size > 0) reviewDecided();
    // Until the list is read again, they leave at once.
    setLoaded((before) => before && { ...before, items: before.items.filter((s) => !gone.has(s.id)) });
    focusAt.current = at;
    await read(false);
    setRunning(null);
  };

  if (absent) return <p className="m-0 text-sm text-text-muted">{UNKNOWN}</p>;

  /** One decision's button, gated on the writer role and quiet while a decision or a read
   *  runs: a decision's read of the list would race a Load more. */
  const decisionButton = (text: string, name: string, onClick: () => void, focusTarget?: string) => (
    <Unavailable reason={decideReason}>
      <Button
        type="secondary"
        htmlType="button"
        disabled={running !== null || reading}
        aria-label={name}
        data-focus-target={focusTarget}
        onClick={onClick}
      >
        {text}
      </Button>
    </Unavailable>
  );

  const rowSection = (row: Row) => {
    const index = rows.indexOf(row);
    const headingId = `suggestions-row-${index}`;
    return (
      <section
        key={row.id}
        aria-labelledby={headingId}
        aria-busy={running === row.id || undefined}
        className="space-y-2 rounded-md border border-border p-3"
      >
        <h3
          id={headingId}
          tabIndex={-1}
          data-focus-target={`row:${row.id}`}
          className="m-0 text-sm font-normal [overflow-wrap:anywhere]"
        >
          <span className="font-mono">{row.key}</span> {row.excerpt || "(text withheld)"}
        </h3>
        <ol className="m-0 list-decimal space-y-2 pl-6">
          {row.items.map((s, i) => {
            const n = i + 1;
            const line = label(s);
            const needs = needed(s);
            const kinds = (needs ?? []).map((x) => x.suggested_kind ?? "");
            const acceptName = kinds.length
              ? `Accept ${n} and the kind${kinds.length === 1 ? "" : "s"} it needs (${kinds.join(", ")}): ${line}, for ${row.key}`
              : `Accept ${n}: ${line}, for ${row.key}`;
            const at = { row: row.id, index, item: i };
            const note = [s.reason, s.type === "link" ? saidBy(s) : ""].filter(Boolean).join(" ");
            return (
              <li key={s.id} className="text-sm">
                <div className="flex flex-wrap items-center gap-2">
                  <span className="[overflow-wrap:anywhere]">{itemLine(s)}</span>
                  {decisionButton(
                    "Accept",
                    acceptName,
                    () => void decide("accept", [s, ...(needs ?? [])], row, at),
                    `accept:${s.id}`,
                  )}
                  {decisionButton(
                    "Reject",
                    `Reject ${n}: ${line}, for ${row.key}`,
                    () => void decide("reject", [s], row, at),
                  )}
                </div>
                {note && <p className="m-0 text-text-muted [overflow-wrap:anywhere]">{note}</p>}
                {needs === null && <p className="m-0">{CODE_WORDS.needs_kind}</p>}
              </li>
            );
          })}
        </ol>
        {row.items.length > 1 && (
          <div className="flex flex-wrap gap-2">
            {decisionButton(
              "Accept all",
              `Accept all ${row.items.length} for ${row.key}`,
              () => void decide("accept", withNeeds(row.items), row, { row: row.id, index, item: 0 }),
            )}
            {decisionButton(
              "Reject all",
              `Reject all ${row.items.length} for ${row.key}`,
              () => void decide("reject", row.items, row, { row: row.id, index, item: 0 }),
            )}
          </div>
        )}
      </section>
    );
  };

  return (
    <div ref={box} className="space-y-4" aria-busy={reading || undefined}>
      <p className="m-0 max-w-2xl text-sm text-text-muted">{INTRO}</p>
      <Checkbox label={MINE} checked={mine} disabled={running !== null} onCheckedChange={(c) => setMine(c === true)} />
      <p className="sr-only" aria-live="polite">
        {said}
      </p>
      {error !== null ? (
        <ListState kind="error" things={THINGS} error={error} onRetry={() => setReads((k) => k + 1)} />
      ) : loaded === null ? (
        <TableSkeleton label={LOADING} />
      ) : (
        <>
          {loaded.paused && <p className="m-0 text-sm">{PAUSED[loaded.paused] ?? PAUSED_ANY}</p>}
          {loaded.hidden > 0 && (
            <p className="m-0 text-sm text-text-muted">{hiddenLine(loaded.hidden, loaded.items.length > 0)}</p>
          )}
          {failure && <p className="m-0 text-sm text-danger">{failure}</p>}
          {notApplied.length > 0 && (
            <ul className="m-0 list-none space-y-1 p-0 text-sm text-danger">
              {notApplied.map((line, i) => (
                <li key={`${i}:${line}`} className="[overflow-wrap:anywhere]">
                  {line}
                </li>
              ))}
            </ul>
          )}
          {/* A page may show none of the suggestions it read and still have more after it. */}
          {groups.length === 0 && !loaded.next && (
            <p tabIndex={-1} data-focus-target="empty" className="m-0 text-sm text-text-muted">
              {EMPTY}
            </p>
          )}
          {groups.map((g, gi) => (
            <section key={g.workstream} aria-labelledby={`suggestions-work-${gi}`} className="space-y-3">
              <h2 id={`suggestions-work-${gi}`} className="m-0 text-sm font-medium [overflow-wrap:anywhere]">
                {g.workstream || NO_WORKSTREAM}
              </h2>
              {g.rows.map(rowSection)}
            </section>
          ))}
          {loaded.next && !unread && (
            <Button
              type="secondary"
              htmlType="button"
              disabled={reading || running !== null}
              data-focus-target="more"
              onClick={() => void read(true)}
            >
              Load more
            </Button>
          )}
          {unread && (
            <div className="flex flex-wrap items-center gap-2">
              <p className="m-0 text-sm">
                {isOpAbsent(unread.error) ? UNKNOWN : `${NOT_READ} ${errorLine(unread.error, { read: true })}`}
              </p>
              <Button
                type="secondary"
                htmlType="button"
                disabled={reading || running !== null}
                data-focus-target="retry"
                onClick={() => void read(unread.more)}
              >
                Retry
              </Button>
            </div>
          )}
        </>
      )}
    </div>
  );
}
