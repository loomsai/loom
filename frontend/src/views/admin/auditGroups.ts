// The Events tab's groups of an automatic pass's rows, and what a document check says about
// one document, from audit rows alone. Pure. `loom audit document` (sdk/python/loom/cli_audit.py)
// builds the same sentences; tests/fixtures/document_verdicts.json holds the cases for both.
import type { AuditEntry } from "../../api";
import { parseChTime } from "../../lib/chTime";
import { isRecord } from "../../lib/guards";
import { listTimeTitle, utcDate } from "../../lib/format";
import { typeNoun } from "../../lib/knowledgeSources";
import { causeBy, causeWords } from "../../lib/legalHolds";

export const REMOVED = "knowledge.document.removed";
export const DEFERRED = "knowledge.document.deferred";
export const PURGED = "knowledge.document.purged";
export const REWRITTEN = "knowledge.document.rewritten";
export const HOLD_WAIT_FINISHED = "erasure.hold_wait.finished";
const EXCLUDE = "knowledge.source.exclude";
const RESTORE = "knowledge.restore";
const MOVE = "knowledge.move";
const CASCADE = "decision.cascade";
// The actor of a source sync's own retirements (server.knowledge.domain.sources).
const SYNC_ACTOR = "worker:knowledge-source-sync";
// A restorable delete's window, from its time (server/knowledge/app/restore.py).
const RESTORE_WINDOW_MS = 89 * 24 * 3600_000;

/** Source name → kind, from the namespace's source list; a name it lacks reads "the source". */
export type SourceKinds = Readonly<Record<string, string>>;
/** The document's own address hashes: those `audit.list` answers it matched rows on
 *  (`document_sha256s`), or a day's transcript's. They tell which list of an exclusion row
 *  names it. */
export type KnownHashes = ReadonlySet<string>;
type Row = Pick<AuditEntry, "ts" | "event_type" | "actor" | "subject"> & { namespace?: string };

/** A row's `subject` is JSON text (an already-parsed object is taken as is). Anything that
 *  is not an object once parsed (garbage, "null", an array) reads as an empty subject. */
export function subjectRecord(raw: unknown): Record<string, unknown> {
  let v = raw;
  if (typeof raw === "string") {
    try {
      v = JSON.parse(raw);
    } catch {
      return {};
    }
  }
  return isRecord(v) ? v : {};
}

const text = (v: unknown): string => (typeof v === "string" ? v : "");
const hashes = (v: unknown): Set<string> =>
  new Set(Array.isArray(v) ? v.filter((h): h is string => typeof h === "string") : []);
const plural = (n: number, one: string, many = `${one}s`) => (n === 1 ? one : many);

/** The words an event type's group reads as, where the dashboard calls it something else. */
const GROUP_NOUN: Record<string, string> = {
  knowledge: "Document",
  grants: "Access",
  blacklist: "Guardrail",
  code: "Repository",
};
/** The document rows' labels, which the event chip reads too. */
const DOCUMENT_LABELS: Record<string, string> = {
  [REMOVED]: "Deleted for good",
  [DEFERRED]: "Deletion deferred by a legal hold",
  [PURGED]: "Purged",
  [REWRITTEN]: "Document rewritten",
  [HOLD_WAIT_FINISHED]: "Waiting erasure finished",
};
/** A document check's timeline labels; an exclusion and a refused restore read by row. */
const TIMELINE_LABELS: Record<string, string> = {
  ...DOCUMENT_LABELS,
  "knowledge.delete": "Deleted",
  "knowledge.bulk_delete": "Deleted",
  [MOVE]: "Moved",
  [RESTORE]: "Restored",
};
/** A rewrite's timeline label by its `cause` (server/knowledge/app/speaker_documents.py). */
const REWRITE_LABELS: Record<string, string> = {
  erasure: "Rewritten by a speaker erasure",
  retention: "Older messages removed for retention",
  attribution_opt_out: "Names removed for the attribution opt-out",
};
/** A retention row's label by its `action` (server/knowledge/app/source_controls.py). */
const RETENTION_LABELS: Record<string, string> = {
  set: "Retention changed",
  pending: "Retention changed",
  cancel: "Retention change cancelled",
  preview: "Retention previewed",
  unchanged: "Retention saved unchanged",
  store_check: "Store check started",
};
const RULES_LABELS: Record<string, string> = {
  add: "Exclusion rule added",
  remove: "Exclusion rule removed",
  change: "Exclusion rules changed",
  cancel: "Exclusion rule removed, its deletion stopped",
  preview: "Exclusion rules previewed",
};
const EXCLUDED = "Excluded from its source";
const LET_BACK_IN = "Let back in";

/** A plain label for an event type: a document row's own label, else "memory.restore"
 *  reads "Memory restore", "knowledge.restore" "Document restore"; a type with no group is
 *  "Other event". */
export function eventLabel(eventType: string): string {
  const own = DOCUMENT_LABELS[eventType];
  if (own) return own;
  const dot = eventType.indexOf(".");
  if (dot <= 0) return "Other event";
  const group = eventType.slice(0, dot);
  const noun = GROUP_NOUN[group] ?? group.charAt(0).toUpperCase() + group.slice(1).replace(/_/g, " ");
  // "code.repo.add" reads "Repository add", not "Repository repo add".
  const method = eventType.slice(dot + 1).replace(/^repo\./, "");
  return `${noun} ${method.replace(/[_.]/g, " ")}`;
}

/** A retention row's label by its action. */
export function retentionLabel(subject: Record<string, unknown>): string {
  return RETENTION_LABELS[text(subject["action"])] ?? RETENTION_LABELS.set;
}

/** An exclusion rules row's label by its action. */
export function rulesLabel(subject: Record<string, unknown>): string {
  return RULES_LABELS[text(subject["action"])] ?? RULES_LABELS.change;
}

/** Whether an exclusion row only lets documents back in. Read from the counts, which
 *  every build writes; a row an older build wrote has no hash lists. */
export function letsBackInOnly(subject: Record<string, unknown>): boolean {
  return Number(subject["add"] ?? 0) === 0 && Number(subject["remove"] ?? 0) > 0;
}

/** An exclusion row's label: "Excluded from its source", or "Let back in" for a row that
 *  only lets documents back in. */
export function exclusionLabel(subject: Record<string, unknown>): string {
  return letsBackInOnly(subject) ? LET_BACK_IN : EXCLUDED;
}

/** A row that deleted nothing: a dry run or a preview (set_retention's, a legal hold's). */
export function isPreview(row: Pick<AuditEntry, "subject">): boolean {
  const s = subjectRecord(row.subject);
  return s["dry_run"] === true || s["action"] === "preview";
}

/** A link to zoom.us or a subdomain of it, other than the address a recording source stores
 *  (`https://api.zoom.us/v2/meetings/<uuid>/recordings`): no such link names a transcript. */
export function isZoomLink(value: string): boolean {
  const typed = value.trim();
  let url: URL;
  try {
    url = new URL(typed.includes("://") ? typed : `https://${typed}`);
  } catch {
    return false;
  }
  const host = url.hostname.toLowerCase();
  if (host !== "zoom.us" && !host.endsWith(".zoom.us")) return false;
  return !(host === "api.zoom.us" && url.pathname.startsWith("/v2/meetings/"));
}

/** The subject that names the document's source, item type and time: a removal's or a
 *  deferral's own, a purge's from the same address's `.removed` row; {} otherwise. */
function removalOf(row: Row, rows: readonly Row[]): Record<string, unknown> {
  if (row.event_type === REMOVED || row.event_type === DEFERRED) return subjectRecord(row.subject);
  if (row.event_type !== PURGED) return {};
  const address = text(subjectRecord(row.subject)["address_sha256"]);
  for (const other of rows) {
    const s = subjectRecord(other.subject);
    if (other.event_type === REMOVED && address && s["address_sha256"] === address) return s;
  }
  return {};
}

/** Why a removal, deferral or purge happened: `purge_cause` on a purge, `cause` on the others. */
export function causeOf(row: Row): string {
  const s = subjectRecord(row.subject);
  if (row.event_type === PURGED) return text(s["purge_cause"]);
  if (row.event_type === REMOVED || row.event_type === DEFERRED) return text(s["cause"]);
  return "";
}

/** The kind of the row's source; "" for a name the map lacks (a removed source) or no source. */
export function kindOf(row: Row, rows: readonly Row[], kinds: SourceKinds): string {
  return kinds[text(removalOf(row, rows)["source"])] ?? "";
}

/** Whether a rewrite took a chat thread's messages past its source's retention, rather
 *  than a person's words for an erasure. */
export function retentionRewrite(row: Row): boolean {
  return row.event_type === REWRITTEN && subjectRecord(row.subject)["cause"] === "retention";
}

/** Whether a rewrite read people on the namespace's attribution opt-out list as
 *  `Participant`, keeping their words. */
export function optOutRewrite(row: Row): boolean {
  return row.event_type === REWRITTEN && subjectRecord(row.subject)["cause"] === "attribution_opt_out";
}

/** Whether a purge took only the versions below a document's head, which stays: its row
 *  says so (`older_versions`), or it is the attribution opt-out's, which never purges a whole
 *  meeting and whose rows written before the key existed lack it. */
export function olderVersionsPurge(row: Row): boolean {
  if (row.event_type !== PURGED) return false;
  return subjectRecord(row.subject)["older_versions"] === true || causeOf(row) === "attribution_opt_out";
}

/** (turns, participants) of a rewrite; a missing or non-integer value reads 0. */
export function rewriteCounts(row: Row): [number, number] {
  const s = subjectRecord(row.subject);
  const count = (v: unknown) => (typeof v === "number" && Number.isInteger(v) ? v : 0);
  return [count(s["turns"]), count(s["participants"])];
}

/** Whether an exclusion row lets the document back in rather than excludes it: its
 *  `released_sha256s` holds one of the document's hashes. One call may exclude one document
 *  and let another back in, and a check finds the row by one of its two lists. */
function letBackIn(row: Row, known: KnownHashes): boolean {
  const released = hashes(subjectRecord(row.subject)["released_sha256s"]);
  return [...known].some((h) => released.has(h));
}

/** A preview, or a restore that restored nothing. */
function changedNothing(row: Row): boolean {
  return isPreview(row) || (row.event_type === RESTORE && subjectRecord(row.subject)["restored"] === false);
}

/** How a check names an actor, as `loom audit document` does (`loom.cli_text.actor_text`):
 *  `human:<subject>` as the subject, `process:<subject>` as "<subject> (process)",
 *  `person:<hash>` (an erased person, stored hashed) as "the person (hashed)", anything else
 *  as is. */
export function actorText(actor: string): string {
  const colon = actor.indexOf(":");
  if (colon < 0) return actor;
  const [kind, rest] = [actor.slice(0, colon), actor.slice(colon + 1)];
  if (kind === "human") return rest;
  if (kind === "process") return `${rest} (process)`;
  if (kind === "person") return "the person (hashed)";
  return actor;
}

/** Whether a restorable delete at `ts` can still be undone: "; restorable until Mar 2,
 *  2027." inside its window, "; no longer restorable." after it, "." for a time that does
 *  not parse. */
function restorable(ts: string, now: number): string {
  const at = parseChTime(ts);
  if (!at) return ".";
  const until = at.getTime() + RESTORE_WINDOW_MS;
  return now <= until ? `; restorable until ${utcDate(new Date(until).toISOString())}.` : "; no longer restorable.";
}

function sentence(
  row: Row,
  rows: readonly Row[],
  kinds: SourceKinds,
  known: KnownHashes,
  when: (ts: string) => string,
  now: number,
): string {
  const s = subjectRecord(row.subject);
  const at = when(row.ts);
  const passed = text(s["pass_id"]) ? `, pass ${text(s["pass_id"])}` : "";
  const kind = kindOf(row, rows, kinds);
  const who = actorText(row.actor);
  switch (row.event_type) {
    case PURGED:
    case REMOVED:
      if (olderVersionsPurge(row))
        return `Older versions of it were deleted for good ${causeBy(causeOf(row), kind)} on ${at}${passed}.`;
      return `Deleted for good ${causeBy(causeOf(row), kind)} on ${at}${passed}.`;
    case DEFERRED: {
      const cause = causeOf(row);
      return `Deletion deferred by a legal hold on ${at}${cause ? ` (${causeWords(cause, kind)})` : ""}${passed}.`;
    }
    case REWRITTEN: {
      const [turns, participants] = rewriteCounts(row);
      if (retentionRewrite(row))
        return `Older messages were removed from it by its source's retention on ${at}${passed}.`;
      if (optOutRewrite(row))
        return turns === 0 && participants > 0
          ? `People on the attribution opt-out list were removed from its participant list on ${at}.`
          : `People on the attribution opt-out list were renamed Participant in it on ${at}; their words stay.`;
      return turns === 0 && participants > 0
        ? `A person was removed from its participant list by a speaker erasure on ${at}.`
        : `A person's words were removed from it by a speaker erasure on ${at}.`;
    }
    case HOLD_WAIT_FINISHED:
      return `An erasure that waited for a legal hold finished on ${at}.`;
    case MOVE:
      return `Moved to ${text(s["to_namespace"]) || row.namespace || ""} on ${at} by ${who}.`;
    case RESTORE:
      return `Restored on ${at} by ${who}.`;
    case EXCLUDE:
      return letBackIn(row, known)
        ? `Let back in on ${at} by ${who}.`
        : `Excluded from ${text(s["name"])} on ${at} by ${who}${restorable(row.ts, now)}`;
    default:
      return `${deleteSentence(row, s, at, passed, who)}${restorable(row.ts, now)}`;
  }
}

/** A `knowledge.delete` or `knowledge.bulk_delete` row, every one restorable: a retirement
 *  by its reason, else a person's delete. */
function deleteSentence(row: Row, s: Record<string, unknown>, at: string, passed: string, who: string): string {
  const reason = text(s["reason"]);
  if (reason === "excluded") return `Excluded from ${text(s["source_name"])} on ${at}`;
  if (reason === "removed") return `Retired with its source on ${at}`;
  if (reason === "legal_hold_released") return `Deleted after its legal hold was released on ${at}${passed}`;
  if (reason === "expired" || reason === "revoked") return `Retired on ${at} (${causeWords("copy_expired")})`;
  if (reason === "reported" || (!reason && row.actor === SYNC_ACTOR))
    return `Retired on ${at} because the store no longer has it`;
  if (reason) return `Retired on ${at}`;
  return `Deleted on ${at} by ${who}`;
}

/** The newest row that changed the document, and its sentence; null when no row did.
 *  `rows` are newest first, as `audit.list` answers; `now` (epoch ms) says whether a
 *  restorable delete can still be undone. */
export function documentVerdict<R extends Row>(
  rows: readonly R[],
  kinds: SourceKinds,
  known: KnownHashes,
  when: (ts: string) => string = listTimeTitle,
  now: number = Date.now(),
): { row: R; sentence: string } | null {
  const shown = rows.filter((r) => !isPreview(r));
  const row = shown.find((r) => !changedNothing(r));
  return row ? { row, sentence: sentence(row, shown, kinds, known, when, now) } : null;
}

export interface TimelineEntry {
  ts: string;
  label: string;
  /** As `actorText` words it. */
  actor: string;
  /** The cause's words ("retention passed"); "" for a row without a cause. */
  cause: string;
  item_type: string;
  item_time: string;
}

function timelineLabel(row: Row, known: KnownHashes): string {
  if (row.event_type === EXCLUDE) return letBackIn(row, known) ? LET_BACK_IN : EXCLUDED;
  if (row.event_type === RESTORE && subjectRecord(row.subject)["restored"] === false) return "Restore refused";
  if (row.event_type === REWRITTEN)
    return REWRITE_LABELS[retentionRewrite(row) ? "retention" : optOutRewrite(row) ? "attribution_opt_out" : "erasure"];
  return TIMELINE_LABELS[row.event_type] ?? row.event_type;
}

/** One entry per row that is not a preview, newest first: its time, label, actor, the
 *  cause's words, and the document's item type and time; never a title. */
export function timeline(rows: readonly Row[], kinds: SourceKinds, known: KnownHashes): TimelineEntry[] {
  const shown = rows.filter((r) => !isPreview(r));
  return shown.map((row) => {
    const cause = causeOf(row);
    const facts = removalOf(row, shown);
    return {
      ts: row.ts,
      label: timelineLabel(row, known),
      actor: actorText(row.actor),
      cause: cause ? causeWords(cause, kindOf(row, shown, kinds)) : "",
      item_type: text(facts["item_type"]),
      item_time: text(facts["item_time"]),
    };
  });
}

export interface DayGroup<R> {
  address: string;
  /** The meeting's start, as the removal row holds it; "" when it holds none. */
  itemTime: string;
  rows: R[];
}

/** One group per transcript of the day, in item-time order: the day's hashes are those of
 *  the `.removed` and `.deferred` rows; a row joins the group of its `address_sha256`, or
 *  of each of the day's hashes its lists name. */
export function dayGroups<R extends Row>(rows: readonly R[]): DayGroup<R>[] {
  const shown = rows.filter((r) => !isPreview(r));
  const started = new Map<string, string>();
  for (const row of shown) {
    const s = subjectRecord(row.subject);
    const address = text(s["address_sha256"]);
    if ((row.event_type === REMOVED || row.event_type === DEFERRED) && address)
      started.set(address, started.get(address) || text(s["item_time"]));
  }
  const groups = new Map<string, R[]>([...started.keys()].map((h) => [h, []]));
  for (const row of shown) {
    const s = subjectRecord(row.subject);
    const named = new Set([
      text(s["address_sha256"]),
      ...hashes(s["address_sha256s"]),
      ...hashes(s["released_sha256s"]),
    ]);
    for (const address of [...named].sort()) groups.get(address)?.push(row);
  }
  const order = [...started.keys()].sort((a, b) => {
    const [ta, tb] = [started.get(a) ?? "", started.get(b) ?? ""];
    if (!ta !== !tb) return ta ? -1 : 1;
    return ta < tb ? -1 : ta > tb ? 1 : a < b ? -1 : a > b ? 1 : 0;
  });
  return order.map((address) => ({ address, itemTime: started.get(address) ?? "", rows: groups.get(address) ?? [] }));
}

// ---- the Events tab's groups

export type AuditItem<R extends Row = AuditEntry> =
  | { kind: "row"; row: R }
  | {
      kind: "group";
      key: string;
      /** Newest first; every loaded row of the pass. */
      rows: R[];
      /** The group holds the last loaded row while older pages remain: its count reads "+". */
      more: boolean;
    };

/** The key that groups a row with the other rows of its pass: the namespace, the type and
 *  the pass id, and for a removal or a deferral its cause too (one pass id covers one
 *  `govern_source` call, whose retention, follow-the-store and rule legs each remove, and
 *  one label names one cause), and for a purge of older versions alone a mark of it (one
 *  erasure id names its purges of kept documents' older versions and of deleted documents
 *  whole); null for a row of no pass. */
export function groupKey(row: Row): string | null {
  const s = subjectRecord(row.subject);
  const pass = text(s["pass_id"]);
  if (!pass) return null;
  const parts = [row.namespace ?? "", row.event_type, pass];
  if (row.event_type === REMOVED || row.event_type === DEFERRED) parts.push(text(s["cause"]));
  if (olderVersionsPurge(row)) parts.push("older_versions");
  return parts.join("\n");
}

/** The rows, with the rows of one pass as one item at the place of its newest row. `more`:
 *  older pages remain, so the group that holds the last loaded row may hold more. */
export function groupRows<R extends Row>(rows: readonly R[], more: boolean): AuditItem<R>[] {
  const items: AuditItem<R>[] = [];
  const groups = new Map<string, Extract<AuditItem<R>, { kind: "group" }>>();
  for (const row of rows) {
    const key = groupKey(row);
    if (key === null) {
      items.push({ kind: "row", row });
      continue;
    }
    let group = groups.get(key);
    if (!group) {
      group = { kind: "group", key, rows: [], more: false };
      groups.set(key, group);
      items.push(group);
    }
    group.rows.push(row);
  }
  const last = rows.at(-1);
  if (more && last) for (const group of groups.values()) if (group.rows.at(-1) === last) group.more = true;
  return items;
}

/** Every row of both lists once, newest first. A row is known by its time, request id, type
 *  and subject: one pass writes its rows in one request, and each names its own document. */
export function mergeRows<R extends Row & { request_id?: string }>(a: readonly R[], b: readonly R[]): R[] {
  const byKey = new Map<string, R>();
  for (const row of [...a, ...b]) {
    const key = [row.ts, row.request_id ?? "", row.event_type, row.subject].join("\n");
    if (!byKey.has(key)) byKey.set(key, row);
  }
  return [...byKey.values()].sort((x, y) => (x.ts < y.ts ? 1 : x.ts > y.ts ? -1 : 0));
}

/** A group's label, with the source's name apart (drawn in mono: sources have no title):
 *  "214 meeting transcripts deleted for good from weekly-planning by the source's retention". */
export function groupLabel(
  item: Extract<AuditItem<Row>, { kind: "group" }>,
  kinds: SourceKinds,
): { lead: string; source: string; tail: string } {
  const [first] = item.rows;
  const n = item.rows.length;
  const count = `${n.toLocaleString()}${item.more ? "+" : ""}`;
  const s = subjectRecord(first.subject);
  // One pass id names a retention pass alone: an erasure's rewrite names its erasure.
  if (retentionRewrite(first))
    return { lead: `Older messages removed from ${count} ${plural(n, "thread")} for retention`, source: "", tail: "" };
  if (optOutRewrite(first))
    return {
      lead: `Names removed from ${count} ${plural(n, "meeting")} for the attribution opt-out`,
      source: "",
      tail: "",
    };
  if (olderVersionsPurge(first)) {
    // The opt-out rewrites meetings alone; an erasure rewrites any discussion.
    const cause = causeOf(first);
    const noun = cause === "attribution_opt_out" ? "meeting" : "document";
    return {
      lead: `Older versions purged from ${count} ${plural(n, noun)} ${causeBy(cause, "")}`,
      source: "",
      tail: "",
    };
  }
  switch (first.event_type) {
    case REMOVED: {
      const types = new Set(item.rows.map((r) => text(subjectRecord(r.subject)["item_type"])));
      const [only] = types;
      const noun = typeNoun(types.size === 1 && only ? only : "other_document", n);
      const source = text(s["source"]);
      return {
        lead: `${count} ${noun} deleted for good from `,
        source,
        tail: ` ${causeBy(causeOf(first), kinds[source] ?? "")}`,
      };
    }
    case DEFERRED:
      return { lead: `${count} ${plural(n, "deletion")} deferred by a legal hold`, source: "", tail: "" };
    case PURGED:
      return { lead: `Purged ${count} ${plural(n, "document")}`, source: "", tail: "" };
    case CASCADE: {
      const restored = item.rows.every((r) => subjectRecord(r.subject)["action"] === "restored");
      const what = restored ? "restored with their document" : "retired after their document was removed";
      return { lead: `${count} ${plural(n, "decision")} ${what}`, source: "", tail: "" };
    }
    default:
      return { lead: `${eventLabel(first.event_type)}: ${count} ${plural(n, "event")}`, source: "", tail: "" };
  }
}

/** One line of an expanded group, for one document: its item type, item time and cause;
 *  never a title. */
export function groupLine(row: Row, rows: readonly Row[], kinds: SourceKinds): string {
  if (retentionRewrite(row)) {
    const [turns] = rewriteCounts(row);
    return `${turns.toLocaleString()} older ${plural(turns, "message")} removed`;
  }
  if (optOutRewrite(row)) {
    const [turns, participants] = rewriteCounts(row);
    if (turns === 0 && participants > 0)
      return `${participants.toLocaleString()} ${plural(participants, "participant")} removed`;
    return `${turns.toLocaleString()} ${plural(turns, "turn")} renamed Participant`;
  }
  const facts = removalOf(row, rows);
  const type = text(facts["item_type"]);
  const started = text(facts["item_time"]);
  const cause = causeOf(row);
  const parts = [
    type ? typeNoun(type, 1) : "",
    started ? listTimeTitle(started) : "",
    cause ? causeWords(cause, kindOf(row, rows, kinds)) : "",
  ].filter(Boolean);
  return parts.length ? parts.join(" · ") : eventLabel(row.event_type);
}
