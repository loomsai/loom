// How the dashboard words and settles upstream notes: a memory that rests on another
// (a `depends_on` or `derived_from` link) whose upstream changed after it was written or
// last confirmed. The Review queue's Upstream changes tab, the memory drawer's Upstream
// changes section, the counts of what rests on a memory and the search badge take every
// word they print from here, and share the settle memory and the bulk runner.
import { useSyncExternalStore } from "react";
import {
  countDependents,
  type KeepCallArguments,
  type LinkResult,
  type RowRef,
  type SettledNote,
  type UpstreamChange,
  type UpstreamEntry,
} from "../api/upstream";
import { inTurn, sharedTurn } from "./inTurn";
import { parseChTime } from "./chTime";
import { ApiError } from "./errors";
import { errorLine } from "./errorWords";
import { truncate } from "./format";
import { displaySubject } from "./grantSubject";
import { knownUpstreamEdges, shared } from "./sharedReads";

// ===== Words =====

/** A key as a button prints it; the whole key is the button's accessible name and tooltip. */
export const buttonKey = (key: string) => truncate(key, 40);

const MONTHS = ["Jan", "Feb", "Mar", "Apr", "May", "Jun", "Jul", "Aug", "Sep", "Oct", "Nov", "Dec"];

/** "3 Dec", or "12 Dec 14:05 UTC" with the time, in UTC as the server's labels print it; ""
 *  for no time. */
export function dayOf(time: string | null | undefined, withTime = false): string {
  const at = parseChTime(time);
  if (!at) return "";
  const day = `${at.getUTCDate()} ${MONTHS[at.getUTCMonth()]}`;
  if (!withTime) return day;
  const pad = (n: number) => String(n).padStart(2, "0");
  return `${day} ${pad(at.getUTCHours())}:${pad(at.getUTCMinutes())} UTC`;
}

/** A writer as a person reads it: "human:alice" is alice, a service account its name. */
export const writerName = (actor: string) => displaySubject(actor.replace(/^(human|process):/, ""));

const memories = (n: number) => `${n.toLocaleString()} ${n === 1 ? "memory" : "memories"}`;
const rows = (n: number) => `${n.toLocaleString()} ${n === 1 ? "row" : "rows"}`;
/** "3 memories rest", "1 memory rests", "at least 3 memories rest". */
const restCount = (n: number, atLeast: boolean) =>
  `${atLeast ? "at least " : ""}${memories(n)} ${n === 1 && !atLeast ? "rests" : "rest"}`;
const capital = (s: string) => s.charAt(0).toUpperCase() + s.slice(1);

export const TAB = "Upstream changes";
export const SECTION = "Upstream changes";
export const BADGE = "Upstream changed";
export const INTRO_LEAD = "Memories that rest on a memory that changed.";
export const INTRO_TAIL = "settles the note without marking the text verified.";
export const LOADING = "Loading upstream changes";
export const THINGS = "upstream changes";
export const EMPTY = "Nothing here rests on a change any more";
/** An empty list from a read cut short: it is not known that nothing waits. */
export const CUT_SHORT = "The read was cut short before it found any changed upstream.";
/** The same, under Show only this upstream: the upstream is named, its memories are not. */
export const CUT_SHORT_ONE = "The read was cut short before it found a memory resting on this upstream.";
export const NOT_READ = "The upstream changes could not be read.";
export const UNKNOWN_KIND = "This list becomes available when every server runs this release.";
export const OLDER_LATER = "Older ones show here as these are settled.";
export const BACK_TO_ALL = "Back to all upstreams";
export const OPEN_UPSTREAM = "Open upstream";
export const COMPARE = "Compare";
export const EDIT = "Edit";
export const OPEN = "Open";
export const STILL_HOLDS = "Still holds after this change";
/** Sets the resting memory aside too, for its premise, offered on the four kinds. */
export const SET_ASIDE_TOO = "Set this aside too";
/** The two answers to a premise that holds again: bring the memory set aside for it back, or
 *  settle the note and leave it set aside. */
export const RESTORE = "Restore";
export const KEEP_SET_ASIDE = "Keep set aside";
export const UNKNOWN = "Could not check what this rests on.";
export const READING = "Reading the texts";
export const GONE_LINK = "This link was removed, so there is nothing to settle.";
export const NOT_VERIFIED = "Their text is not marked verified.";

/** The tab's first line: "3 of 12 changed upstreams, newest change first". */
export function firstLine(shown: number, total: number, capped: boolean): string {
  return `${shown.toLocaleString()} of ${capped ? "at least " : ""}${total.toLocaleString()} changed upstream${
    total === 1 && !capped ? "" : "s"
  }, newest change first`;
}

/** The one-upstream view's first line, after the key: ": 100 of 993 memories". */
export function oneUpstreamLine(shown: number, total: number, capped: boolean): string {
  return `: ${shown.toLocaleString()} of ${capped ? "at least " : ""}${memories(total)}`;
}

export const showOnly = (shown: number, total: number, capped: boolean) =>
  `Show only this upstream (${shown.toLocaleString()} of ${capped ? "at least " : ""}${total.toLocaleString()})`;

/** A change kind as words: "set_aside" is "set aside"; a kind this build does not know
 *  is printed the same way, never as an identifier. */
export const changeWords = (kind: string) => kind.replaceAll("_", " ");

/** Whether Compare has a text to show: a revision's versions, or the last text of an upstream
 *  that was superseded or retired, beside what replaced it when that is readable. */
export const comparable = (kind: string) => kind === "revised" || kind === "superseded" || kind === "retired";

/** A change of the upstream's state, not its claim: it names no version the rows stood
 *  behind. */
export const isStateChange = (kind: string) => kind === "refuted" || kind === "set_aside" || kind === "reinstated";

/** What happened to the upstream, after its key: " was revised on 3 Dec by bob", " stopped
 *  being valid on 3 Dec". An expiry, and a change no writer made, name nobody. */
export function changePhrase(c: Pick<UpstreamChange, "change" | "changed_at" | "changed_by">): string {
  const day = dayOf(c.changed_at);
  if (c.change === "expired") return ` stopped being valid on ${day}`;
  return ` was ${changeWords(c.change)} on ${day}${c.changed_by ? ` by ${writerName(c.changed_by)}` : ""}`;
}

/** A group header's count, after the change: "; 12 memories rest on it". */
export const restsOnIt = (n: number, atLeast: boolean) => `; ${restCount(n, atLeast)} on it`;
export const REPLACED_BY = "; replaced by ";
/** "(2 rows at this key changed)", when more than one did. */
export const rowsChanged = (n: number) => ` (${rows(n)} at this key changed)`;

/** A row's writer: its agent, and the user it is filed under when it names one. */
export const rowWriter = (agent: string, userId: string) =>
  userId && userId !== "-" ? `${agent} for ${userId}` : agent;

/** A row's note on its writer: "+2 rows of other writers at this key". */
export const otherRows = (m: number) => `+${rows(m)} of other writers at this key`;

/** "the text of 3 Dec by alice"; with `withTime` the time too. */
export function textOf(at: string | null | undefined, by: string | null | undefined, withTime = false): string {
  const day = dayOf(at, withTime);
  return `the text of ${day || "an unknown day"}${by ? ` by ${writerName(by)}` : ""}`;
}

/** A version step's label: "Stood behind the text of 3 Dec by alice · 4 memories". A row
 *  that was not live at the key when it last stood behind it stood behind no text; a state
 *  change names no text, so its step says only the count. */
export function stepLabel(step: Step, withTime: boolean): string {
  const n = memories(step.entries.length);
  if (step.at) return `Stood behind ${textOf(step.at, step.by, withTime)} · ${n}`;
  return step.entries.some((e) => isStateChange(e.upstream.change))
    ? n
    : `Stood behind no live text at this key · ${n}`;
}

/** A revised upstream's two texts, the one the rows stood behind first: "the text of 3 Dec
 *  by alice", "the text of 12 Dec by bob". Two of one day name their times, so only two
 *  written in one minute read the same. */
export function revisedSides(c: UpstreamChange): [string, string] {
  const sameDay = dayOf(c.version_then_at) === dayOf(c.changed_at);
  return [textOf(c.version_then_at, c.version_then_by, sameDay), textOf(c.changed_at, c.changed_by, sameDay)];
}

/** Compare's labels of a revised upstream's two versions, older first; each version's header
 *  says who wrote it and when, in UTC. */
export const BEFORE = "Before";
export const AFTER = "After";

/** The label over the last text the rows stood behind: "The text of 3 Dec by alice". */
export const lastTextLabel = (c: UpstreamChange) => capital(textOf(c.version_then_at, c.version_then_by));
/** A revised upstream's Compare when its key held no live row while the rows rested on it:
 *  that line, then the text now under its label, "The text of 12 Dec by bob". */
export const NO_TEXT_THEN = "No live text stood at this key when these memories rested on it.";
export const nowTextLabel = (c: UpstreamChange) => capital(textOf(c.changed_at, c.changed_by));
export const restedOn = (key: string) => `${key} (what these rested on)`;
export const replacedWith = (key: string) => `${key} (what replaced it)`;
export const goneSuccessor = (key: string) =>
  `Replaced by a memory that is gone or that you cannot read; this link keeps resting on ${key}.`;
export const retiredLine = (c: UpstreamChange) =>
  `Retired${c.changed_by ? ` by ${writerName(c.changed_by)}` : ""} on ${dayOf(c.changed_at)}.`;
export const expiredLine = (c: UpstreamChange) =>
  `The text did not change; it stopped being valid on ${dayOf(c.changed_at)}.`;

// The per-edge actions, as a button prints them and as their accessible names say them.
export const restOnInstead = (successor: string) => `Rest on ${buttonKey(successor)} instead`;
export const keepResting = (key: string) => `Still holds; keep resting on ${buttonKey(key)}`;
export const noLongerRestsOn = (key: string) => `No longer rests on ${buttonKey(key)}`;
export const restOnToo = (key: string) => `Rest on ${buttonKey(key)} too`;
export const forThese = (label: string, k: number) => `${label}, for these ${k.toLocaleString()}`;

/** A tab row's accessible names, each with the row's key and the upstream. */
export const rowNames = {
  stillHolds: (row: string, up: string) => `${STILL_HOLDS}: ${row}, upstream ${up}`,
  restOnInstead: (row: string, successor: string) => `Rest on ${successor} instead: ${row}`,
  keepResting: (row: string, up: string) => `Still holds; keep resting on ${up}: ${row}`,
  noLongerRestsOn: (row: string, up: string) => `No longer rests on ${up}: ${row}`,
  setAsideToo: (row: string, up: string) => `${SET_ASIDE_TOO}: ${row}, upstream ${up}`,
  restore: (row: string, up: string) => `${RESTORE}: ${row}, upstream ${up}`,
  keepSetAside: (row: string, up: string) => `${KEEP_SET_ASIDE}: ${row}, upstream ${up}`,
  edit: (row: string) => `Edit ${row}`,
  open: (row: string) => `Open ${row}`,
  step: (label: string, k: number, up: string) => `${label}, for these ${memories(k)}, upstream ${up}`,
};

/** The drawer's accessible names, each with the upstream key, since they repeat per upstream. */
export const lineNames = {
  openUpstream: (up: string) => `Open upstream ${up}`,
  compare: (up: string) => `Compare ${up}`,
  restOnInstead: (successor: string, up: string) => `Rest on ${successor} instead of ${up}`,
  keepResting: (up: string) => `Still holds; keep resting on ${up}`,
  stillHolds: (up: string) => `${STILL_HOLDS}, upstream ${up}`,
  noLongerRestsOn: (up: string) => `No longer rests on ${up}`,
  setAsideToo: (up: string) => `${SET_ASIDE_TOO}, upstream ${up}`,
  restore: (up: string) => `${RESTORE}, upstream ${up}`,
  keepSetAside: (up: string) => `${KEEP_SET_ASIDE}, upstream ${up}`,
};

/** Which settle a person picked: re-affirm, re-point to the successor, re-affirm a replaced
 *  upstream where it is, remove the link, set the resting memory aside too, or, under a
 *  premise that holds again, restore the memory or keep it set aside. */
export type SettleKind = "still" | "repoint" | "keep" | "remove" | "aside" | "restore" | "keepAside";
/** The settles that change the resting memory's state, each a `memory.set_aside` call. */
export type AsideKind = "aside" | "restore";
/** The settles of an edge, each a `memory.link` call: Keep set aside re-affirms the edge. */
export type LinkKind = Exclude<SettleKind, AsideKind>;
export const isAsideKind = (kind: SettleKind): kind is AsideKind => kind === "aside" || kind === "restore";

/** The rows a settle reaches at the keys it covers, and how many of them other writers wrote. */
export type Reach = { rows: number; others: number };

/** The confirm a settle of the edge asks before it runs over `k` memories, reaching `reach`
 *  rows at their keys. `c` is the upstream change the rows rest on. */
export function confirmOf(
  kind: LinkKind,
  c: UpstreamChange,
  k: number,
  reach: Reach,
): { title: string; message: string; confirmLabel: string } {
  const key = c.key;
  const day = dayOf(c.changed_at);
  const all = rows(reach.rows);
  const others = reach.others;
  const settle = `This settles the note on every row at ${k === 1 ? "this key" : "these keys"}: ${all}, ${others.toLocaleString()} of them written by others.`;
  const hold = k === 1 ? "Does this memory still hold" : `Do these ${memories(k)} still hold`;
  const successor = c.successor?.key ?? "";
  if (kind === "keepAside")
    return {
      title: `${KEEP_SET_ASIDE}?`,
      message: `${key} holds again since ${day}. ${k === 1 ? "This memory stays" : `These ${memories(k)} stay`} set aside. ${settle} ${NOT_VERIFIED}`,
      confirmLabel: KEEP_SET_ASIDE,
    };
  if (kind === "remove")
    return {
      title: `No longer rests on ${key}?`,
      message: `The link to ${key} goes for every row at ${k === 1 ? "this key" : "these keys"}: ${all}, ${others.toLocaleString()} of them written by others, and their notes are settled. ${NOT_VERIFIED}`,
      confirmLabel: "Remove the link",
    };
  if (kind === "repoint")
    return {
      title: `Rest on ${successor} instead?`,
      message: `${key} was replaced by ${successor} on ${day}. ${hold}? All ${all} at ${k === 1 ? "this key" : "these keys"}, ${others.toLocaleString()} of them written by others, will rest on ${successor} from now on, and their notes are settled. ${NOT_VERIFIED}`,
      confirmLabel: "Rest on it instead",
    };
  if (kind === "keep")
    return {
      title: `Keep resting on ${key}?`,
      message: `${key} was replaced by ${successor} on ${day}. ${hold}? ${settle} ${key} will not change again, so these memories stop being watched for it. ${NOT_VERIFIED}`,
      confirmLabel: "Keep resting on it",
    };
  const then = c.change === "revised" ? `${key} changed from ${revisedSides(c).join(" to ")}.` : null;
  const lead =
    then ??
    (c.change === "expired"
      ? `${key} stopped being valid on ${day}.`
      : c.change === "retired" && c.changed_by
        ? `${key} was deleted by ${writerName(c.changed_by)} on ${day}.`
        : `${key} was ${changeWords(c.change)} on ${day}.`);
  const without = c.change === "retired" || c.change === "superseded" ? " without it" : "";
  // The sentence speaks of an upstream that left or ran out; a refuted or set-aside one is live.
  const again = ["superseded", "retired", "expired"].includes(c.change)
    ? " If it is written again, they will be flagged."
    : "";
  return {
    title: `${STILL_HOLDS}?`,
    message: `${lead} ${hold}${without}?${again} ${settle} ${NOT_VERIFIED}`,
    confirmLabel: "Still holds",
  };
}

/** What a settle did to each row, as its progress and result lines say it. */
const SETTLED: Record<SettleKind, string> = {
  still: "re-affirmed",
  repoint: "re-affirmed",
  keep: "re-affirmed",
  remove: "removed",
  aside: "set aside",
  restore: "restored",
  keepAside: "kept set aside",
};

export const progressLine = (kind: SettleKind, done: number, total: number) =>
  `${done.toLocaleString()} of ${total.toLocaleString()} ${SETTLED[kind]}`;

/** The result a settle announces: "12 re-affirmed, 1 refused". */
export function resultLine(kind: SettleKind, done: number, refused: number): string {
  const said = `${done.toLocaleString()} ${SETTLED[kind]}`;
  return refused > 0 ? `${said}, ${refused.toLocaleString()} refused` : said;
}

/** What a re-point answered, beyond the settle: where the edge rests now. */
export function repointLine(result: LinkResult, upstreamKey: string): string | null {
  const to = result.repointed_to;
  if (!to) return null;
  const kept = result.kept_old_edge;
  if (kept?.reason === "live_rows_remain")
    return `Now rests on ${to}, and still on ${upstreamKey}, where another writer's copy is live.`;
  if (kept?.reason === "other_successors" && kept.other_successors.length)
    return `Now rests on ${to}. ${upstreamKey} was also replaced by ${kept.other_successors.join(", ")}.`;
  return `Now rests on ${to}.`;
}

/** A settle a server a release behind ran as a plain re-link, or null when it ran it whole. */
export function behindLine(result: LinkResult, upstreamKey: string): string | null {
  const ignored = result.ignored_args ?? [];
  if (!ignored.includes("reaffirm") && !ignored.includes("successor_key")) return null;
  return `Settled by a server a release behind: this link's explanation and evidence were not kept, and it still rests on ${upstreamKey}.`;
}

/** A re-point refused after others moved their edges: where those rest now, then why. */
export const refusedAfter = (moved: string[], reason: string) =>
  moved.length ? `${nowRestsOn(moved)}; ${reason}` : reason;

/** Why a settle was refused, in words: the link went, what replaced the upstream changed,
 *  or the server's own words. */
export function refusalLine(err: unknown, upstreamKey: string): string {
  if (err instanceof ApiError && err.status === 404) return GONE_LINK;
  if (err instanceof ApiError && err.status === 409) {
    const now = (Array.isArray(err.detail.successors) ? err.detail.successors : [])
      .map((s) => (s && typeof s === "object" && "key" in s ? String(s.key) : ""))
      .filter(Boolean);
    if (err.detail.reason === "no_successor")
      return `What replaced ${upstreamKey} changed since this page loaded: nothing live replaces it now.`;
    if (err.detail.reason === "successor_changed")
      return `What replaced ${upstreamKey} changed since this page loaded: now ${now.join(", ")}.`;
  }
  return errorLine(err);
}

// The drawer's whole-row settles: Still true and Edit.
/** How many changed upstreams the row rests on: one per edge of the changes served, plus
 *  the changes past those served (`upstream_changes_more`). */
export const changedUpstreams = (changes: UpstreamChange[], more = 0) =>
  new Set(changes.map((c) => JSON.stringify([c.key, c.relation]))).size + more;
export const repointBox = (successor: string, up: string, others: number) =>
  `Rest on ${successor} instead of ${up}${others > 0 ? ` (also settles ${rows(others)} of other writers at this key)` : ""}`;
export const stopsWatching = (up: string) => `${up} will not change again; this memory stops being watched for it.`;
/** The Still true confirm's line for `n` changed upstreams, after `outOfDate`, the
 *  out-of-date message, when the row is out of date too. */
export function stillTrueLine(n: number, outOfDate?: string): string {
  const notes =
    n === 1 ? "the note from its changed upstream" : `the notes from all ${n.toLocaleString()} changed upstreams`;
  return outOfDate
    ? `${outOfDate} It also settles ${notes}.`
    : `This signs the text as verified by you and settles ${notes}.`;
}
/** Still true's done line: what it settled, after the re-points it made first. */
export function stillTrueDone(n: number, opts: { outOfDate?: boolean; moved?: string[] } = {}): string {
  const notes =
    n === 1
      ? "the note from its changed upstream is settled"
      : `the notes from ${n.toLocaleString()} changed upstreams are settled`;
  const done = opts.outOfDate
    ? `marked still true; the out-of-date label is cleared, and ${notes}`
    : `marked still true; ${notes}`;
  return opts.moved?.length ? `${nowRestsOn(opts.moved)}; ${done}.` : `${capital(done)}.`;
}
/** The line above Save: "This memory rests on B (revised 3 Dec). Saving a change settles
 *  that note too." Opened from the tab's group for upstream `from`, it names the others:
 *  "This memory also rests on B (revised 3 Dec). Saving a change settles that too." */
export function editLine(changes: UpstreamChange[], from?: string | null): string {
  // One clause per upstream key, its newest change (the list is newest first).
  const upstreams = changes.filter((c, i) => changes.findIndex((d) => d.key === c.key) === i);
  const others = from ? upstreams.filter((c) => c.key !== from) : [];
  const named = (others.length ? others : upstreams).map(
    (c) => `${c.key} (${changeWords(c.change)} ${dayOf(c.changed_at)})`,
  );
  const list = named.length > 1 ? `${named.slice(0, -1).join(", ")} and ${named.at(-1)}` : named[0];
  if (others.length)
    return `This memory also rests on ${list}. Saving a change settles ${named.length > 1 ? "those" : "that"} too.`;
  return `This memory rests on ${list}. Saving a change settles ${named.length > 1 ? "those notes" : "that note"} too.`;
}
export const nowRestsOn = (keys: string[]) => `Now rests on ${keys.join(", ")}`;
/** An edit's done line, after the re-points it made first. */
export const savedLine = (moved: string[]) => (moved.length ? `${nowRestsOn(moved)}; saved` : "Saved");
export const editNotSaved = (keys: string[], reason: string) =>
  `${nowRestsOn(keys)}; your edit was not saved: ${reason}`;

// The drawer's status line and Links section, and its Rests on… control.
export const SUPERSEDED_BY = "Superseded by ";
export const SUPERSEDED_ABOUT = "Replaced by a newer row, at this key or another. History shows the chain.";
export const confirmedOn = (at: string) => `confirmed ${dayOf(at)}`;
export const RESTS_ON = "Rests on…";
export const RESTS_ON_LABEL = "Find the memory this rests on";
export const ALREADY = "Already rests on this";
export const PICK_HINT = "Type at least 2 characters";
export const noMatch = (q: string) => `No memory here matches '${q}'`;
export const restOn = (key: string) => `Rest on ${buttonKey(key)}`;
export const restOnName = (key: string) => `Rest on ${key}`;
/** A picked key the row rests on whose upstream changed: a link to its line in the Upstream
 *  changes section. */
export const SEE_CHANGE = "It changed: see Upstream changes";
export const seeChangeName = (key: string) => `${SEE_CHANGE}, ${key}`;
/** The confirm before a link of the Links section goes; `c` is its upstream change when the
 *  link is flagged, whose note the removal settles. */
export function removeLinkConfirm(
  key: string,
  c: UpstreamChange | undefined,
): { title: string; message: string; confirmLabel: string } {
  if (c) return confirmOf("remove", c, 1, rowReach(c.also_settles_other_writers));
  return {
    title: `No longer rests on ${key}?`,
    message: `The link to ${key} goes for every row at this key.`,
    confirmLabel: "Remove the link",
  };
}

// ===== What rests on a memory =====

/** "12 memories rest on this", "At least 12 memories rest on this". */
export const restOnThis = (n: number, atLeast = false) => `${capital(restCount(n, atLeast))} on this`;
export const editAlert = (n: number) => `${restOnThis(n)}; saving new wording flags them.`;
export const deleteAdds = (n: number) => `${restOnThis(n)} and will be flagged.`;
export const restoreAdds = (n: number) =>
  `${capital(restCount(n, false))} on this key; restoring text other than what they stood behind flags them.`;
export const mergeAdds = (n: number, atLeast: boolean) =>
  `${capital(restCount(n, atLeast))} on the memories this deletes.`;
export const forgetAdds = (n: number, atLeast: boolean) => `${capital(restCount(n, atLeast))} on rows this retires.`;
export const rollbackAdds = (n: number, atLeast: boolean) =>
  `${capital(restCount(n, atLeast))} on rows this rollback changes.`;
export const acceptAdds = (n: number, atLeast: boolean) =>
  `${capital(restCount(n, atLeast))} on the memories these retire.`;

/** The keys a confirm over many rows counts, at most, and the reads out at once. */
export const COUNT_KEYS = 20;
const AT_ONCE = 4;

// The counts answered so far in this page view, for a confirm that says them without
// waiting for a read.
const answered = new Map<string, number>();
// Every count of the page waits here for one of 4 places, whichever surface asked it: a
// Conflicts page counts each side apart, and each count runs a scan.
const countTurn = sharedTurn(AT_ONCE);
const countId = (scope: { org: string; namespace: string }, key: string) => `${scope.org}/${scope.namespace}/${key}`;

/** The sum of `counts` (null where a count is missing): null when none is known or the sum
 *  is 0; `atLeast` when keys were left out or a count is missing. */
function summed(counts: (number | null)[], distinct: number): { n: number; atLeast: boolean } | null {
  const known = counts.filter((n): n is number => n !== null);
  const n = known.reduce((a, b) => a + b, 0);
  return known.length === 0 || n === 0
    ? null
    : { n, atLeast: distinct > counts.length || known.length < counts.length };
}

/** How many memories rest on `keys`, by memory.backlinks for each of the first 20 distinct
 *  keys, 4 at a time across the page, each count kept a minute for every surface. Null
 *  where the namespace holds no watched edge, where none rests on them, or where no count
 *  could be read; `atLeast` when keys were left out or a read failed. */
export async function countRestingOn(
  scope: { org: string; namespace: string },
  keys: string[],
): Promise<{ n: number; atLeast: boolean } | null> {
  if (knownUpstreamEdges(scope) === false) return null;
  const distinct = [...new Set(keys)];
  const counts = await Promise.all(
    distinct.slice(0, COUNT_KEYS).map((key) =>
      shared(`dependents:${countId(scope, key)}`, 60_000, () =>
        countTurn(async () => {
          const n = await countDependents(scope, key);
          answered.set(countId(scope, key), n);
          return n;
        }),
      ).catch(() => null),
    ),
  );
  return summed(counts, distinct.length);
}

/** What `countRestingOn` already answered for `keys`, read now: for a confirm, which says
 *  the count when it is known and never waits for it. */
export function restingNow(
  scope: { org: string; namespace: string },
  keys: string[],
): { n: number; atLeast: boolean } | null {
  if (knownUpstreamEdges(scope) === false) return null;
  const distinct = [...new Set(keys)];
  return summed(
    distinct.slice(0, COUNT_KEYS).map((key) => answered.get(countId(scope, key)) ?? null),
    distinct.length,
  );
}

// ===== The settle memory =====

// A read can lag a settle by a replica's lag, so every surface leaves out, for 20 s, a note
// a settle here cleared. An edge settle keeps each row of its `notes_settled` with the
// change it cleared, so a newer change on the edge still shows. A whole-row settle (Still
// true, an edit) keeps the server's time of the write, so a note whose `since` is later
// still shows. The times are the server's, never the browser clock. A search hit carries no
// memory id, so each is also kept by the row's key and writer for the badge.
const KEEP_MS = 20_000;
const edges = new Map<string, { at: number; changedAt: number }>();
const wholeRows = new Map<string, { at: number; time: number }>();
const listeners = new Set<() => void>();
let settleVersion = 0;

/** A row as a search hit names it: its namespace, key and writer. */
export interface HitRow {
  namespace: string;
  key: string;
  agent: string;
  user_id: string;
  session_id: string;
}

const byId = (memoryId: string, ...more: string[]) => JSON.stringify(["id", memoryId, ...more]);
const byRow = (r: HitRow, ...more: string[]) =>
  JSON.stringify(["row", r.namespace, r.key, r.agent, r.user_id || "-", r.session_id || "-", ...more]);
const timeOf = (t: string | null | undefined) => parseChTime(t)?.getTime() ?? 0;

function changed() {
  settleVersion += 1;
  for (const l of listeners) l();
}

/** Remember every row each note of `notes_settled` was cleared on; the rows are at
 *  `fromKey` in `namespace`, the key of the edge settled. */
export function rememberSettled(
  notes: SettledNote[] | undefined,
  where: { namespace: string; fromKey: string },
  now = Date.now(),
): void {
  if (!notes?.length) return;
  for (const note of notes)
    for (const r of note.rows) {
      const kept = { at: now, changedAt: timeOf(note.changed_at) };
      edges.set(byId(r.memory_id, note.upstream_key, note.relation), kept);
      edges.set(byRow({ ...r, namespace: where.namespace, key: where.fromKey }, note.upstream_key), kept);
    }
  changed();
}

/** Remember a whole-row settle of one row at `serverMs`: a verify's `verified_at`, or an
 *  update's `new_version` (epoch nanoseconds) in milliseconds. */
export function rememberRow(memoryId: string, row: HitRow, serverMs: number, now = Date.now()): void {
  const kept = { at: now, time: serverMs };
  wholeRows.set(byId(memoryId), kept);
  wholeRows.set(byRow(row), kept);
  changed();
}

/** The held entry, dropped once 20 s old. */
function fresh<T extends { at: number }>(map: Map<string, T>, id: string, now: number): T | null {
  const s = map.get(id);
  if (!s) return null;
  if (now - s.at <= KEEP_MS) return s;
  map.delete(id);
  return null;
}

const edgeHeld = (id: string, changedAt: string, now: number) => {
  const s = fresh(edges, id, now);
  return !!s && timeOf(changedAt) <= s.changedAt;
};

/** Whether the row's note on this upstream change was settled here within the last 20 s. */
export function settledHere(
  memoryId: string,
  c: Pick<UpstreamChange, "key" | "relation" | "changed_at" | "since">,
  now = Date.now(),
): boolean {
  if (edgeHeld(byId(memoryId, c.key, c.relation), c.changed_at, now)) return true;
  const row = fresh(wholeRows, byId(memoryId), now);
  return !!row && timeOf(c.since) < row.time;
}

/** A search hit's flag, which names its newest change but no edge or `since`: by the change,
 *  or by any whole-row settle of the row. */
export function settledHit(row: HitRow, flag: { key: string; changed_at: string }, now = Date.now()): boolean {
  return !!fresh(wholeRows, byRow(row), now) || edgeHeld(byRow(row, flag.key), flag.changed_at, now);
}

/** Drawn again whenever a settle is remembered. */
export function useSettleMemory(): number {
  return useSyncExternalStore(
    (l) => {
      listeners.add(l);
      return () => listeners.delete(l);
    },
    () => settleVersion,
  );
}

// ===== The tab's groups =====

/** An entry's identity: its row, upstream and relation (a row rests on several upstreams,
 *  and on one by two relations). */
export const entryId = (e: UpstreamEntry) => JSON.stringify([e.ref, e.upstream.key, e.upstream.relation]);

/** The rows that stood behind one upstream version. A state change names none; a reinstated
 *  one forms a step apart from a refuted or set-aside one, since other settles answer it. */
export interface Step {
  versionThen: string | null;
  reinstated: boolean;
  at: string | null;
  by: string | null;
  entries: UpstreamEntry[];
}

/** One changed upstream and the rows that rest on it. `head` is the entry of its newest
 *  change, which the header names. */
export interface Group {
  key: string;
  head: UpstreamEntry;
  entries: UpstreamEntry[];
  steps: Step[];
}

/** The entries in groups, one per upstream key in the order the list gives them, each with
 *  its version steps. */
export function groupEntries(entries: UpstreamEntry[]): Group[] {
  const groups = new Map<string, Group>();
  for (const e of entries) {
    const key = e.upstream.key;
    let g = groups.get(key);
    if (!g) {
      g = { key, head: e, entries: [], steps: [] };
      groups.set(key, g);
    }
    g.entries.push(e);
    if (timeOf(e.upstream.changed_at) > timeOf(g.head.upstream.changed_at)) g.head = e;
    const then = e.upstream.version_then ?? null;
    const reinstated = e.upstream.change === "reinstated";
    let step = g.steps.find((s) => s.versionThen === then && s.reinstated === reinstated);
    if (!step) {
      step = {
        versionThen: then,
        reinstated,
        at: e.upstream.version_then_at ?? null,
        by: e.upstream.version_then_by ?? null,
        entries: [],
      };
      g.steps.push(step);
    }
    step.entries.push(e);
  }
  return [...groups.values()];
}

/** Whether two steps of a group that name a text share a day and a writer, so their labels
 *  need the time. */
export function stepsNeedTime(steps: Step[]): boolean {
  const seen = new Set<string>();
  for (const s of steps) {
    if (!s.at) continue;
    const id = `${dayOf(s.at)}\u0000${s.by ?? ""}`;
    if (seen.has(id)) return true;
    seen.add(id);
  }
  return false;
}

/** The upstream was replaced by a row at another key. */
export const replacedElsewhere = (c: UpstreamChange): c is UpstreamChange & { successor: RowRef } =>
  !!c.successor && c.successor.key !== c.key;

/** What a settle of one row reaches: the row, and the other writers' rows at its key. */
export const rowReach = (others: number): Reach => ({ rows: 1 + others, others });

/** What a settle of `entries` reaches. Per key: the rows listed there, or the row and the
 *  other writers' rows its entries count when that is more (the list carries the other
 *  writers' rows the caller reads too, so adding both would count those twice). */
export function reachOf(entries: UpstreamEntry[]): Reach {
  const byKey = new Map<string, { listed: Set<string>; others: number }>();
  for (const e of entries) {
    const at = byKey.get(e.target_key) ?? { listed: new Set<string>(), others: 0 };
    at.listed.add(e.ref);
    at.others = Math.max(at.others, e.upstream.also_settles_other_writers);
    byKey.set(e.target_key, at);
  }
  let total = 0;
  let others = 0;
  for (const at of byKey.values()) {
    total += Math.max(at.listed.size, 1 + at.others);
    others += at.others;
  }
  return { rows: total, others };
}

// ===== The bulk runner =====

/** The `memory.link` call one settle sends for an edge of a row. */
export type LinkCall =
  | KeepCallArguments
  | { namespace: string; from_key: string; to_key: string; relation: string; tombstone: true };

/** The re-affirm of a change's edge from `fromKey`, in `namespace`: the change's own keep
 *  call when it has one. */
const keepCall = (c: UpstreamChange, fromKey: string, namespace: string): KeepCallArguments => ({
  namespace,
  from_key: fromKey,
  to_key: c.key,
  relation: c.relation,
  reaffirm: true,
  ...(c.keep_call?.arguments ?? {}),
});

/** The call `kind` sends for a change's edge from `fromKey`, in `namespace`. */
export function callFor(kind: LinkKind, c: UpstreamChange, fromKey: string, namespace: string): LinkCall {
  if (kind === "remove") return { namespace, from_key: fromKey, to_key: c.key, relation: c.relation, tombstone: true };
  const keep = keepCall(c, fromKey, namespace);
  if (kind === "repoint" && replacedElsewhere(c)) return { ...keep, successor_key: c.successor.key };
  const { successor_key: _dropped, ...plain } = keep;
  return plain;
}

/** The call that also rests the edge from `fromKey` on `other`, another row that replaced
 *  the upstream (`kept_old_edge.other_successors`): the same re-point, to `other`. The call
 *  that covers the last such row removes the edge to the upstream. */
export const alsoRestOnCall = (
  c: UpstreamChange,
  other: string,
  fromKey: string,
  namespace: string,
): KeepCallArguments => ({ ...keepCall(c, fromKey, namespace), successor_key: other });

/** The `memory.set_aside` call Set this aside too sends for `row`: reason `premise`, with the
 *  upstream's key `to_key` as its note, which the row's set-aside label quotes; with
 *  `restore`, the call Restore sends to bring the row back. */
export type AsideCall = { namespace: string; from_key: string; to_key: string; row: RowRef; restore: boolean };
export type SettleCall = LinkCall | AsideCall;

/** Set `row`, which rests on `c`, aside too, or with `restore` bring it back, in `namespace`. */
export const asideCall = (c: UpstreamChange, row: RowRef, namespace: string, restore = false): AsideCall => ({
  namespace,
  from_key: row.key,
  to_key: c.key,
  row,
  restore,
});

const callId = (c: SettleCall) =>
  JSON.stringify(
    "row" in c
      ? // A set-aside or a restore acts as the row's user and reaches that user's rows at
        // the key and the team's: one call per user.
        [c.namespace, c.from_key, c.to_key, c.row.user_id, c.restore]
      : [
          c.namespace,
          c.from_key,
          c.to_key,
          c.relation,
          "successor_key" in c ? (c.successor_key ?? null) : null,
          "tombstone" in c,
        ],
  );

/** What one call of a run answered. */
export type CallOutcome<C, R> = { call: C; result: R } | { call: C; error: unknown };

/** Send each distinct call once, 4 at a time (copies of one key share one edge, so they
 *  share one call), reporting each answer as it lands. Every answer's `notes_settled` goes
 *  into the settle memory. */
export async function runSettles<C extends SettleCall, R extends { notes_settled?: SettledNote[] }>(
  calls: C[],
  send: (call: C) => Promise<R>,
  onEach: (outcome: CallOutcome<C, R>) => void,
): Promise<CallOutcome<C, R>[]> {
  const distinct = [...new Map(calls.map((c) => [callId(c), c])).values()];
  return inTurn(distinct, AT_ONCE, async (call): Promise<CallOutcome<C, R>> => {
    let outcome: CallOutcome<C, R>;
    try {
      const result = await send(call);
      rememberSettled(result.notes_settled, { namespace: call.namespace, fromKey: call.from_key });
      outcome = { call, result };
    } catch (error) {
      outcome = { call, error };
    }
    onEach(outcome);
    return outcome;
  });
}
