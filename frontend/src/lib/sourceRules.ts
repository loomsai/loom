/**
 * The words of a source's Exclusion rules section in Privacy and retention…: the rules each
 * source kind takes, what a preview found, the confirm before a rule that deletes, what
 * removing a rule brings back, and a refused rules call. Pure: no I/O, no React.
 */
import { parseChTime } from "./chTime";
import { ApiError } from "./errors";
import { humanizeError } from "./errorWords";
import { momentAhead, utcDate } from "./format";
import {
  isRequesterInvalid,
  PRIVACY_WORDS,
  REMOVAL_WORDS,
  ruleAlreadySays,
  ruleLabel,
  storeStill,
  typedCounts,
  type PendingChange,
  type RemovalAsk,
  type RemovalReason,
  type RuleOut,
  type RulePreview,
  type WouldDelete,
} from "./knowledgeSources";
import { isOpAbsent } from "./opAbsent";

export type RuleKind =
  | "title_contains"
  | "participant"
  | "meeting"
  | "occurrence"
  | "thread"
  | "document"
  | "author"
  | "label"
  | "container"
  | "path_prefix"
  | "min_length";

/** One exclusion rule to add, as `knowledge.source.set_rules` takes it. */
export interface RuleInput {
  kind: RuleKind;
  value: Record<string, string>;
  note?: string;
  /** A document rule's reason and requester; the server's defaults (privacy, the caller)
   *  when absent. */
  reason?: RemovalReason;
  requester?: string;
}

/** What Add a rule offers on each source kind: the server's `source_rules.kinds_of` without
 *  `document`, since one document is excluded from the Library. A kind not listed takes no
 *  rule yet. */
export const RULE_CHOICES: Readonly<Record<string, readonly { kind: RuleKind; label: string }[]>> = {
  recording: [
    { kind: "title_contains", label: "Never read meetings whose title contains…" },
    { kind: "participant", label: "Never read meetings attended by…" },
    { kind: "meeting", label: "Never read this series…" },
    { kind: "occurrence", label: "Never read one occurrence…" },
    { kind: "min_length", label: "Never keep transcripts shorter than…" },
  ],
  gdrive: [
    { kind: "title_contains", label: "Never read documents whose title contains…" },
    { kind: "participant", label: "Never read meeting transcripts attended by…" },
    { kind: "min_length", label: "Never keep documents shorter than…" },
  ],
  notion: [
    { kind: "title_contains", label: "Never read documents whose title contains…" },
    { kind: "min_length", label: "Never keep documents shorter than…" },
  ],
  linear: [
    { kind: "title_contains", label: "Never read documents whose title contains…" },
    { kind: "min_length", label: "Never keep documents shorter than…" },
  ],
  slack: [
    { kind: "title_contains", label: "Never read threads whose first message contains…" },
    { kind: "participant", label: "Never read threads with a message from…" },
    { kind: "thread", label: "Never read this thread…" },
    { kind: "author", label: "Never read threads started by…" },
    { kind: "container", label: "Never read this channel…" },
    { kind: "min_length", label: "Never keep threads shorter than…" },
  ],
};

/** Who an author rule matches: one account by its id, or any bot or integration. */
export type AuthorBy = "account" | "non_human";

/** The choice an author rule's match is made by. */
export const AUTHOR_BY: readonly { value: AuthorBy; label: string }[] = [
  { value: "account", label: "One account, by its ID" },
  { value: "non_human", label: "Any bot or integration" },
];

/** How a Slack participant rule names the person: the server's identifier fields. */
export type MemberBy = "email" | "slack_user_id" | "speaker_name";

/** The choice a Slack participant rule's person is matched by. */
export const MEMBER_BY: readonly { value: MemberBy; label: string }[] = [
  { value: "email", label: "Email address" },
  { value: "slack_user_id", label: "Slack member ID" },
  { value: "speaker_name", label: "Name" },
];

/** The section's fixed words. */
export const RULE_WORDS = {
  heading: "Exclusion rules",
  addRule: "Add a rule",
  empty:
    "No exclusion rule on this source. A rule keeps meetings or threads out before Loom reads them. A document deleted for good with Exclude from its source… in Documents is listed here too.",
  meetingIdHelp:
    "The 9 to 12 digit meeting ID from the Zoom invite. From a transcript in Documents, Exclude from its source… offers its series with the ID filled in.",
  titleHelp: "3 to 64 characters, matched without regard to case or punctuation.",
  attendeeHelp: "An email matches one person; a name matches anyone shown with it.",
  firstMessage: "First message contains",
  firstMessageHelp: "3 to 64 characters of a thread's first message, matched without regard to case or punctuation.",
  member: "Person's email, Slack member ID or name",
  memberHelp:
    "An email or a member ID (U…) matches one person; a name matches anyone shown with it. Matching by email needs the users:read.email scope.",
  matchBy: "Match by",
  threadLink: "Thread link",
  threadHelp: "Copy link on the thread's first message, or on a reply, in Slack.",
  authorBy: "Started by",
  author: "Member ID",
  authorHelp:
    "The member ID (U…) of the person who started the thread. A rule on a person's messages matches any thread they wrote in; this matches only the threads they started.",
  channel: "Channel ID",
  channelHelp: "The channel's ID (C…) from its details in Slack, not its name, so a rename keeps the rule.",
  minLength: "Fewer characters than",
  minLengthHelp:
    "1 to 1,000,000. Loom reads each item, then keeps out one whose text is shorter, so a short item is checked again whenever it changes.",
  noteHelp: "Why the rule exists. Only namespace admins read it.",
  uncheckable:
    "This source cannot check attendees: its Zoom app lacks the participants read scope. Add the scope in Zoom, then rotate the credential.",
  limit: "This source has 100 exclusion rules, the most it takes. Remove one first.",
  adminOnly: "Only a namespace admin can change exclusion rules.",
  stale: "The stored items changed since this preview. Review the new counts and confirm again.",
  unreadable:
    "Loom couldn't read some of this source's exclusion rules, so it reads nothing from the source. Remove them to go on, and add them again if they are still needed.",
  rulesUnread: "Loom couldn't read this source's exclusion rules. Close this dialog and try again in a minute.",
  removeUnreadable: "Remove the rules Loom couldn't read",
  removeUnreadableConfirm: "Remove the rules Loom couldn't read? Add them again if they are still needed.",
  saveAgain: "Save the exclusion rules again",
  preview: "Preview",
  add: "Add rule",
  deleteAndAdd: "Delete and add rule",
  remove: "Remove…",
  removeRule: "Remove rule",
  removeTitle: "Remove this rule?",
  notSupported: "This server can't apply exclusion rules yet. Try again after the upgrade.",
} as const;

/** The server's bound on a rule's note (`source_rules.NOTE_CHARS`). */
export const NOTE_CHARS = 200;

/** The rule that deletes one stored document for good: its address, and its title as the
 *  note, which the source's Excluded list shows in its row. The note is cut by code point,
 *  as the server counts it, so a cut never splits a surrogate pair. */
export function documentRule(doc: { source_uri: string; title: string }, asked?: RemovalAsk): RuleInput {
  const note = Array.from(doc.title).slice(0, NOTE_CHARS).join("");
  const rule: RuleInput = { kind: "document", value: { address: doc.source_uri }, note };
  if (!asked) return rule;
  const requester = asked.requester.trim();
  return { ...rule, reason: asked.reason, ...(requester ? { requester } : {}) };
}

/** Whether a confirm was refused because the stored items moved since its dry run. */
export function isPreviewStale(e: unknown): boolean {
  return e instanceof ApiError && e.code === "PRECONDITION_FAILED" && e.detail.reason === "preview_stale";
}

/** A refused rules call in words, by its code and `detail.reason`; the server's own words
 *  for a value it refused, and for a Slack source's missing read scope, which names the
 *  scope; the usual sentence for anything else. */
export function rulesErrorLine(e: unknown, kind = ""): string {
  if (isOpAbsent(e) && !(e instanceof ApiError && e.code === "RESOURCE_NOT_FOUND")) return RULE_WORDS.notSupported;
  if (e instanceof ApiError) {
    const reason = e.detail.reason;
    if (e.code === "AUTH_INSUFFICIENT") return RULE_WORDS.adminOnly;
    if (e.code === "RULE_UNCHECKABLE") return (kind === "slack" && e.serverMessage) || RULE_WORDS.uncheckable;
    if (e.code === "BAD_CONFIG" && reason === "rule_limit") return RULE_WORDS.limit;
    if (isPreviewStale(e)) return RULE_WORDS.stale;
    if (e.code === "PRECONDITION_FAILED" && reason === "change_unreadable") return PRIVACY_WORDS.changeUnreadable;
    if (e.code === "CONFIRM_REQUIRED") return PRIVACY_WORDS.typeName;
    if (e.code === "HOLDS_UNREADABLE") return PRIVACY_WORDS.holds;
    if (isRequesterInvalid(e)) return REMOVAL_WORDS.requesterInvalid;
    if ((e.code === "BAD_CONFIG" || e.code === "RESOURCE_NOT_FOUND") && e.serverMessage) return e.serverMessage;
  }
  return humanizeError(e);
}

/** A rule's number: r_14 → 14. */
function ruleNumber(rule: Pick<RuleOut, "rule_id">): number {
  const n = Number(rule.rule_id.replace(/^r_/, ""));
  return Number.isFinite(n) ? n : Number.MAX_SAFE_INTEGER;
}

/** The rules by number, as the Exclusion rules section and Excluded list them. */
export function rulesInOrder<T extends Pick<RuleOut, "rule_id">>(rules: readonly T[]): T[] {
  return [...rules].sort((a, b) => ruleNumber(a) - ruleNumber(b));
}

/** A source's document rules, newest first: Excluded lists them after the other rules, each
 *  under its document's title. */
export function documentRulesNewestFirst(rules: readonly RuleOut[]): RuleOut[] {
  const at = (r: RuleOut) => parseChTime(r.created_at)?.getTime() ?? 0;
  return rules.filter((r) => r.kind === "document").sort((a, b) => at(b) - at(a));
}

/** What follows "Deleted for good" in a document rule's row in Excluded: "on Dec 3, 2026"
 *  once the rule deleted its document. A rule whose deletion a legal hold deferred reads
 *  "once no legal hold covers it · added on Dec 3, 2026", which stays true after the
 *  release: the release deletes the copy without adding to the rule's `removed`. */
export function documentRuleWhen(rule: Pick<RuleOut, "created_at" | "removed">): string {
  const when = utcDate(rule.created_at);
  if (rule.removed > 0) return when ? `on ${when}` : "";
  const held = "once no legal hold covers it";
  return when ? `${held} · added on ${when}` : held;
}

/** "2 stored transcripts", "1 stored document": a source's stored items by its kind, as the
 *  SDK's CLI counts them (`cli_source_rules.ITEM_NOUNS`). */
export function storedItems(sourceKind: string, n: number): string {
  const [one, many] =
    sourceKind === "recording"
      ? ["stored transcript", "stored transcripts"]
      : sourceKind === "slack"
        ? ["stored thread", "stored threads"]
        : ["stored document", "stored documents"];
  return `${n.toLocaleString("en-US")} ${n === 1 ? one : many}`;
}

/** What a stored item without the data a rule reads says, by the preview's reason. */
function uncheckedLine(n: number, reason: string, sourceKind: string): string {
  const one = n === 1;
  const has = one ? "1 has" : `${n} have`;
  const them = one ? "it" : "them";
  const stay = one ? "It stays in Loom." : "They stay in Loom.";
  const missing: Record<string, string> = {
    no_participant_data: "no attendee data",
    no_participant_emails: "no attendee emails",
    no_slack_ids: "no Slack user ids",
    no_author: "no author Loom can read",
    no_labels: "no labels Loom recorded",
    no_container: "no container Loom recorded",
    no_path: "no path Loom recorded",
  };
  if (missing[reason])
    return `${has} ${missing[reason]}, so this rule can't match ${them}. ${stay} Add a title rule or exclude ${them} one by one.`;
  if (reason === "no_topic") {
    const what = sourceKind === "recording" ? (one ? "1 transcript has" : `${n} transcripts have`) : has;
    return `${what} no meeting topic Loom can read, so this rule can't match ${them}. ${stay} Exclude ${them} one by one if needed.`;
  }
  if (reason === "text_not_read")
    return `${n} ${one ? "message is" : "messages are"} too far into ${one ? "its" : "their"} day for this preview to read; Loom checks ${them} at the next sync.`;
  return `${has} nothing this rule can read, so it can't match ${them}. ${stay}`;
}

/** What an added rule's preview found, a line for each count and warning. */
export function previewLines(preview: RulePreview, sourceKind: string, rule: RuleInput): string[] {
  const lines: string[] = [];
  if (preview.rule_id && preview.matches === 0) lines.push(ruleAlreadySays(preview.rule_id));
  else if (preview.matches > 0) lines.push(`Matches ${storedItems(sourceKind, preview.matches)}.`);
  else lines.push(`Matches no ${storedItems(sourceKind, 1).replace(/^1 /, "")}.`);
  if (preview.partial > 0)
    lines.push(
      `Also removes the matching messages from ${preview.partial} stored Slack ${preview.partial === 1 ? "day" : "days"}; the rest of each day stays.`,
    );
  const unchecked = preview.unchecked?.count ?? 0;
  if (unchecked > 0) lines.push(uncheckedLine(unchecked, preview.unchecked.reason, sourceKind));
  for (const warning of preview.warnings ?? []) {
    if (warning === "name_only")
      lines.push(`Matches anyone shown as '${rule.value.speaker_name ?? ""}'. Use an email to match one person.`);
    else if (warning === "over_half")
      lines.push(
        `This rule matches ${storedItems(sourceKind, preview.matches)}, more than half of those stored. Check that it is not too broad.`,
      );
  }
  return lines;
}

/** What adding a rule that deletes does, as its confirm says it: when, what, and what a
 *  person kept. */
export function ruleDeleteLines(would: WouldDelete, previews: readonly RulePreview[]): string[] {
  const lines: string[] = [];
  const atLeast = would.decisions_exact ? "" : "at least ";
  if (would.documents > 0) {
    const one = would.documents === 1;
    const decisions = would.decisions_deleted
      ? ` and ${atLeast}${would.decisions_deleted} ${would.decisions_deleted === 1 ? "decision" : "decisions"} mined only from ${one ? "it" : "them"}`
      : "";
    lines.push(
      `${typedCounts(would.by_type, would.documents)}${decisions} will be deleted 1 hour after you confirm, and cannot be restored. Until then, Cancel on the source's row stops it.`,
    );
  }
  const partial = previews.reduce((n, p) => n + (p.partial ?? 0), 0);
  if (partial > 0)
    lines.push(
      `The matching messages of ${partial} stored Slack ${partial === 1 ? "day" : "days"} will be removed 1 hour after you confirm.`,
    );
  if (would.decisions_kept > 0) {
    const one = would.decisions_kept === 1;
    lines.push(
      `${would.decisions_exact ? "" : "At least "}${would.decisions_kept} ${one ? "decision" : "decisions"} a person kept ${one ? "stays" : "stay"}, marked 'Source gone'.`,
    );
  }
  const held = would.documents_on_hold ?? 0;
  if (held > 0)
    lines.push(`${held} ${held === 1 ? "is" : "are"} on legal hold and will be deleted when the hold is released.`);
  return lines;
}

/** The toast after a rule was added: what it deletes and when, which the row's Cancel stops.
 *  A length rule is checked once Loom has read an item, so Loom never stores what it
 *  matches. */
export function ruleAddedToast(source: string, changes: readonly PendingChange[], ruleKind = ""): string {
  const added = `Added the exclusion rule to ${source}.`;
  const change = changes[0];
  if (!change) return `${added} Loom never ${ruleKind === "min_length" ? "stores" : "reads"} what it matches.`;
  return `${added} ${typedCounts(change.by_type, change.documents)} will be deleted ${momentAhead(change.deletes_at)}. Until then, Cancel on the source's row stops it.`;
}

/** What a rule matches, by its kind and the source's: "meetings", "meeting transcripts". */
function matchedNoun(ruleKind: string, sourceKind: string): string {
  if (sourceKind === "recording") return "meetings";
  if (sourceKind === "slack") return "threads";
  return ruleKind === "participant" ? "meeting transcripts" : "documents";
}

/** What a stored item a rule deleted is called: "transcripts", "threads", "documents". */
function deletedNoun(sourceKind: string, n: number): string {
  const [one, many] =
    sourceKind === "recording"
      ? ["transcript", "transcripts"]
      : sourceKind === "slack"
        ? ["thread", "threads"]
        : ["document", "documents"];
  return n === 1 ? one : many;
}

/** What follows a rule's words in its row, each part " · "-led: who added it and when, and
 *  what it deleted; a document rule's says whether its document was deleted for good. */
export function ruleRowTail(rule: RuleOut): string {
  const when = utcDate(rule.created_at);
  const on = when ? ` on ${when}` : "";
  const by = rule.created_by ? ` by ${rule.created_by}` : "";
  if (rule.kind === "document") return ` · ${rule.removed > 0 ? "deleted for good" : "added"}${on}${by}`;
  if (rule.kind === "unreadable") return "";
  const parts = [`added${by}${on}`];
  if (rule.removed > 0) parts.push(`removed ${rule.removed}`);
  if (rule.pending_change) parts.push("deletion pending");
  return parts.map((p) => ` · ${p}`).join("");
}

/** A rule's row: "Title contains '[privileged]' · added by ana@acme.com on Dec 3, 2026 ·
 *  removed 2"; "One document: Board prep · deleted for good on Dec 3, 2026 by ana@acme.com". */
export function ruleRowLine(rule: RuleOut): string {
  return `${rule.kind === "document" ? "One document: " : ""}${ruleLabel(rule)}${ruleRowTail(rule)}`;
}

/** Under a rule's row: what removing it reads again, and what it deleted for good. */
export function ruleRemovalLine(rule: RuleOut, sourceKind: string): string {
  const items = matchedNoun(rule.kind, sourceKind);
  const what: Record<string, string> = {
    title_contains: `new ${items} with this title`,
    participant: `new ${items} with this attendee`,
    meeting: "new meetings of this series",
    occurrence: "this occurrence",
    thread: "this thread",
    author: `new ${items} by this author`,
    label: `new ${items} with this label`,
    container: `new ${items} from here`,
    path_prefix: `new ${items} under this path`,
    min_length: `new ${items} shorter than ${rule.value?.chars ?? ""} characters`,
  };
  const lead = `Removing it: ${what[rule.kind] ?? "what it excluded"} will be read again.`;
  const n = rule.removed;
  if (n <= 0) return lead;
  const store = storeStill(sourceKind);
  return n === 1
    ? `${lead} The ${deletedNoun(sourceKind, 1)} it removed was deleted for good; it comes back only if ${store.it}.`
    : `${lead} The ${n} ${deletedNoun(sourceKind, n)} it removed were deleted for good; only those ${store.that} come back.`;
}

/** "2 that Zoom still lists (last 30 days) come back now.": a removal's `returns_now`; ""
 *  for none. */
export function returnsNowLine(n: number, exact: boolean, sourceKind: string): string {
  if (n <= 0) return "";
  return `${exact ? n : `At least ${n}`} ${storeStill(sourceKind).that} ${n === 1 ? "comes" : "come"} back now.`;
}

/** What a removal confirm says the rule's matches do from the next sync. */
export function removeRuleLine(rule: RuleOut, sourceKind: string): string {
  const v = rule.value ?? {};
  const items = matchedNoun(rule.kind, sourceKind);
  const Items = items.charAt(0).toUpperCase() + items.slice(1);
  const subject: Record<string, string> = {
    title_contains: `${Items} titled '${v.text ?? ""}'`,
    participant: `${Items} attended by ${v.email ?? v.slack_user_id ?? v.speaker_name ?? ""}`,
    meeting: `Meetings of series ${v.meeting_id ?? ""}`,
    occurrence: ruleLabel(rule),
    thread: "This thread",
    author: `${Items} ${v.non_human ? "a bot or integration wrote" : `${v.author_id ?? ""} wrote`}`,
    label: `${Items} labelled '${v.label ?? ""}'`,
    container: `${Items} in ${v.container_id ?? ""}`,
    path_prefix: `${Items} under ${v.path ?? ""}`,
    min_length: `${Items} shorter than ${v.chars ?? ""} characters`,
  };
  return `${subject[rule.kind] ?? "What this rule excluded"} will be read and mined again from the next sync.`;
}

/** "N items these rules excluded come back at the next sync.": the removal of the rules
 *  Loom couldn't read. */
export function returnsAtNextSync(n: number, exact: boolean): string {
  const count = exact ? `${n}` : `At least ${n}`;
  const one = n === 1;
  return `${count} ${one ? "item" : "items"} these rules excluded ${one ? "comes" : "come"} back at the next sync.`;
}

/** Milliseconds `zone` is ahead of UTC at `t`. */
function zoneOffset(zone: string, t: number): number {
  const parts = new Intl.DateTimeFormat("en-US", {
    timeZone: zone,
    hourCycle: "h23",
    year: "numeric",
    month: "2-digit",
    day: "2-digit",
    hour: "2-digit",
    minute: "2-digit",
    second: "2-digit",
  }).formatToParts(new Date(t));
  const at = (type: string) => Number(parts.find((p) => p.type === type)?.value ?? 0);
  return Date.UTC(at("year"), at("month") - 1, at("day"), at("hour"), at("minute"), at("second")) - t;
}

/** The UTC instant a local midnight of `day` falls on in `zone`. */
function midnight(day: Date, zone: string): number {
  const guess = day.getTime();
  return guess - zoneOffset(zone, guess - zoneOffset(zone, guess));
}

/** "2026-12-19 23:00 to 2026-12-20 23:00 UTC": an occurrence's day in its zone, in UTC, as
 *  the server's `source_rules.occurrence_window` reads it; "" while either does not read. */
export function occurrenceWindow(day: string, zone: string): string {
  if (!/^\d{4}-\d{2}-\d{2}$/.test(day) || !zone.trim()) return "";
  const start = new Date(`${day}T00:00:00Z`);
  if (isNaN(start.getTime()) || start.toISOString().slice(0, 10) !== day) return "";
  try {
    const from = midnight(start, zone);
    const to = midnight(new Date(start.getTime() + 86_400_000), zone);
    const text = (t: number) => new Date(t).toISOString().slice(0, 16).replace("T", " ");
    return `${text(from)} to ${text(to)} UTC`;
  } catch {
    // RangeError: a zone the browser does not know; the server answers its own words.
    return "";
  }
}
