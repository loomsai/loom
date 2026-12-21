// A regression suite's unpublished changes: a list, applied to whichever revision is
// current when it is sent. A publish refused as stale applies the list to the newer
// revision, so neither side's work is lost and nothing is overwritten. Pure.
import type { SuiteCase, SuiteDocument, SuiteOrigin } from "../api/suites";
import { fmtInt } from "./format";
import { REPORT_ID_SHAPE, RUN_ID_NAMES_REPORT } from "./suiteWords";

/** One case's change: the case as it will be sent, or its removal. */
export type CaseChange =
  | { case_id: string; change: "add" | "edit"; next: SuiteCase }
  | { case_id: string; change: "remove" };

/** The names added to and removed from one of a suite's four selections. */
export interface NameChanges {
  added: string[];
  removed: string[];
}

export interface SuiteChanges {
  /** At most one per case id. */
  cases: CaseChange[];
  keys: NameChanges;
  prefixes: NameChanges;
  /** Document addresses, and prefixes of them. */
  documents: NameChanges;
  documentPrefixes: NameChanges;
  /** The requirement to publish, when it differs from the suite's. */
  required?: boolean;
  /** The published cases whose pins are sent with no revision and no digest, so the
   *  publish pins the current evidence of each. */
  repin?: string[];
}

export const NO_CHANGES: SuiteChanges = {
  cases: [],
  keys: { added: [], removed: [] },
  prefixes: { added: [], removed: [] },
  documents: { added: [], removed: [] },
  documentPrefixes: { added: [], removed: [] },
};

const nameCount = (c: NameChanges): number => c.added.length + c.removed.length;

export const changeCount = (c: SuiteChanges): number =>
  c.cases.length +
  nameCount(c.keys) +
  nameCount(c.prefixes) +
  nameCount(c.documents) +
  nameCount(c.documentPrefixes) +
  (c.required === undefined ? 0 : 1) +
  (c.repin?.length ?? 0);

/** The requirement as one of the changes, or nothing when `held`, the suite's own, is it. */
const requirement = (required: boolean | undefined, held: boolean | undefined) =>
  required === undefined || required === (held ?? false) ? {} : { required };

/** The changes with the requirement set to `required`: no change when `base`, the
 *  revision the page read, holds it. */
export const setRequired = (base: SuiteDocument, c: SuiteChanges, required: boolean): SuiteChanges => ({
  cases: c.cases,
  keys: c.keys,
  prefixes: c.prefixes,
  documents: c.documents,
  documentPrefixes: c.documentPrefixes,
  ...requirement(required, base.required),
  ...repinning(c.repin),
});

/** The re-pinned cases as one of the changes, or nothing when there are none. */
const repinning = (ids: readonly string[] | undefined) => (ids?.length ? { repin: [...ids] } : {});

/** The changes with the pins of `caseId`, a published case, to be pinned again at the
 *  current evidence. */
export const repin = (c: SuiteChanges, caseId: string): SuiteChanges => ({
  ...c,
  repin: [...new Set([...(c.repin ?? []), caseId])].sort(),
});

/** `pins` with no revision and no digest: a publish stores each at its item's current
 *  revision. */
const emptied = (pins: SuiteCase["pins"]) => pins?.map((p) => ({ ...p, revision: "", digest: "" }));

const byId = (a: SuiteCase, b: SuiteCase) => (a.case_id < b.case_id ? -1 : a.case_id > b.case_id ? 1 : 0);
const cased = (doc: SuiteDocument) => new Map(doc.cases.map((c) => [c.case_id, c]));

/** Whether two cases ask and expect the same. The origin is the server's: it is set when a
 *  case is first published and a publish cannot change it. The pins are not edited here:
 *  a case keeps the ones it was served with (`repin` pins them again). */
export function sameCase(a: SuiteCase | undefined, b: SuiteCase | undefined): boolean {
  if (!a || !b) return a === b;
  return a.kind === b.kind && a.prompt === b.prompt && a.expectation === b.expectation && a.withdrawn === b.withdrawn;
}

/** Whether two origins hold the same entries, whatever their order. */
export function sameOrigin(a: readonly SuiteOrigin[], b: readonly SuiteOrigin[]): boolean {
  const entries = (origin: readonly SuiteOrigin[]) =>
    origin.map((o) => JSON.stringify([o.namespace, o.run_id, o.report_id ?? ""])).sort();
  const [mine, theirs] = [entries(a), entries(b)];
  return mine.length === theirs.length && mine.every((entry, i) => entry === theirs[i]);
}

const applyNames = (head: string[], c: NameChanges): string[] =>
  [...new Set([...head, ...c.added])].filter((n) => !c.removed.includes(n)).sort();

/** The document to send: `head` with exactly the changes. A removal of a case the head no
 *  longer holds removes nothing, and a case the head holds keeps the origin and the pins
 *  the head was served with, which the server accepts back; a re-pinned one sends its pins
 *  with no revision and no digest. The two document lists are set only when one of them
 *  changed: left out, the server keeps the suite's selection, and the request is the one a
 *  server a release behind expects. */
export function applyChanges(head: SuiteDocument, changes: SuiteChanges): SuiteDocument {
  const cases = cased(head);
  for (const c of changes.cases) {
    const held = cases.get(c.case_id);
    if (c.change === "remove") cases.delete(c.case_id);
    else cases.set(c.case_id, held ? { ...c.next, origin: held.origin, pins: held.pins } : c.next);
  }
  for (const caseId of changes.repin ?? []) {
    const held = cases.get(caseId);
    if (held?.pins?.length) cases.set(caseId, { ...held, pins: emptied(held.pins) });
  }
  const stated = nameCount(changes.documents) + nameCount(changes.documentPrefixes) > 0;
  return {
    memory_keys: applyNames(head.memory_keys, changes.keys),
    memory_key_prefixes: applyNames(head.memory_key_prefixes, changes.prefixes),
    ...(stated
      ? {
          source_uris: applyNames(head.source_uris ?? [], changes.documents),
          source_uri_prefixes: applyNames(head.source_uri_prefixes ?? [], changes.documentPrefixes),
        }
      : {}),
    cases: [...cases.values()].sort(byId),
    ...requirement(changes.required, head.required),
  };
}

/** The ids of the cases changed here and, between `base` and `head`, by someone else,
 *  where the two changes differ: the ones a person has to look at before publishing over
 *  `head`. Two sides that made the same change have nothing to choose between. */
export function bothChanged(base: SuiteDocument, head: SuiteDocument, changes: SuiteChanges): string[] {
  const was = cased(base);
  const now = cased(head);
  return changes.cases
    .filter((c) => {
      const theirs = now.get(c.case_id);
      if (sameCase(was.get(c.case_id), theirs)) return false;
      return c.change === "remove" ? theirs !== undefined : !sameCase(theirs, c.next);
    })
    .map((c) => c.case_id)
    .sort();
}

const rebaseNames = (head: string[], c: NameChanges): NameChanges => ({
  added: c.added.filter((n) => !head.includes(n)),
  removed: c.removed.filter((n) => head.includes(n)),
});

/** The changes as they read on `head`: one the head already holds is dropped, an added
 *  case whose id the head holds is an edit of it, an edit of a case the head no longer
 *  holds adds it, and a re-pin of a case the head pins nothing for is dropped.
 *  `applyChanges(head, …)` gives the same document before and after. */
export function rebase(head: SuiteDocument, changes: SuiteChanges): SuiteChanges {
  const now = cased(head);
  const cases: CaseChange[] = [];
  for (const c of changes.cases) {
    const held = now.get(c.case_id);
    if (c.change === "remove") {
      if (held) cases.push(c);
    } else if (!sameCase(held, c.next)) {
      cases.push({
        case_id: c.case_id,
        change: held ? "edit" : "add",
        next: held ? { ...c.next, origin: held.origin, pins: held.pins } : c.next,
      });
    }
  }
  return {
    cases,
    keys: rebaseNames(head.memory_keys, changes.keys),
    prefixes: rebaseNames(head.memory_key_prefixes, changes.prefixes),
    documents: rebaseNames(head.source_uris ?? [], changes.documents),
    documentPrefixes: rebaseNames(head.source_uri_prefixes ?? [], changes.documentPrefixes),
    ...requirement(changes.required, head.required),
    // A re-pin of a case the head no longer pins has nothing to send.
    ...repinning(changes.repin?.filter((caseId) => now.get(caseId)?.pins?.length)),
  };
}

/** The changes with `next` saved. `was` is the id the case was opened under, or null for
 *  a case being added: a case not published yet may take another id. A case put back as
 *  `base` holds it is no change. */
export function saveCase(
  base: SuiteDocument,
  changes: SuiteChanges,
  next: SuiteCase,
  was: string | null,
): SuiteChanges {
  const rest = changes.cases.filter((c) => c.case_id !== next.case_id && c.case_id !== was);
  const published = cased(base).get(next.case_id);
  if (published && sameCase(published, next)) return { ...changes, cases: rest };
  const change: CaseChange = published
    ? { case_id: next.case_id, change: "edit", next: { ...next, origin: published.origin, pins: published.pins } }
    : { case_id: next.case_id, change: "add", next };
  return { ...changes, cases: [...rest, change] };
}

/** The changes with the case removed: a removal of a published case, or an added case
 *  taken back. A removed case is not re-pinned. */
export function removeCase(base: SuiteDocument, changes: SuiteChanges, caseId: string): SuiteChanges {
  const rest = changes.cases.filter((c) => c.case_id !== caseId);
  const published = base.cases.some((c) => c.case_id === caseId);
  const { repin: pinned, ...kept } = changes;
  return {
    ...kept,
    cases: published ? [...rest, { case_id: caseId, change: "remove" }] : rest,
    ...repinning(pinned?.filter((id) => id !== caseId)),
  };
}

/** One selection's changes with `name` covered, or with `covered` false, not covered. */
export function setName(base: string[], c: NameChanges, name: string, covered: boolean): NameChanges {
  const held = base.includes(name);
  return {
    added: [...c.added.filter((n) => n !== name), ...(covered && !held ? [name] : [])],
    removed: [...c.removed.filter((n) => n !== name), ...(!covered && held ? [name] : [])],
  };
}

/** The server's patterns for a suite's name and a case's id. */
export const SUITE_NAME = /^[a-z0-9][a-z0-9_.-]{0,63}$/;
const CASE_ID = /^[a-zA-Z0-9_.:-]{1,128}$/;

/** The server's bounds on a suite (`server/knowledge/api/models_suites.py`): the characters
 *  of a text, how many keys, prefixes, document addresses, address prefixes and cases one
 *  revision holds, how many runs and reports one case names and the characters of a run
 *  id. An address takes a key's length and an address prefix a prefix's. */
export const LIMITS = {
  prompt: 4000,
  expectation: 4000,
  withdrawn: 2000,
  key: 1024,
  prefix: 256,
  keys: 200,
  prefixes: 50,
  documents: 200,
  documentPrefixes: 50,
  cases: 200,
  origins: 8,
  runId: 128,
} as const;

/** A text's length as the server counts it, in characters: a string's own length counts
 *  some characters twice, and would refuse text the server takes. */
export const chars = (text: string): number => [...text].length;

/** What a text over `max` characters is told, or undefined. */
function tooLong(text: string, max: number): string | undefined {
  const length = chars(text);
  return length > max ? `At most ${fmtInt(max)} characters; this has ${fmtInt(length)}.` : undefined;
}

/** Whether `id` has the shape of a report's id: 32 characters of 0-9 and a-f. */
export const isReportId = (id: string): boolean => /^[0-9a-f]{32}$/.test(id);

/** What an origin entry's id is told, or undefined: a run id over its length or one that
 *  starts as a stored report does, and a report id of another shape. */
export function originIdError(kind: "run" | "report", id: string): string | undefined {
  if (kind === "report") return isReportId(id) ? undefined : REPORT_ID_SHAPE;
  return id.startsWith("report:") ? RUN_ID_NAMES_REPORT : tooLong(id, LIMITS.runId);
}

export type CaseErrors = Partial<Record<"case_id" | "prompt" | "expectation" | "withdrawn" | "origin", string>>;

/** What the page refuses in a case before it sends it: the id's pattern, an id one of
 *  `others` (the suite's other cases) has, the field its kind needs, a text over its
 *  length and an origin entry whose id the server would not take (`origin` is the first
 *  such entry's sentence). Each is a check the server makes too; every other refusal is
 *  the server's. `originTyped` is false for a case whose origin the form lists as served
 *  and cannot change (a published case, a draft): the server keeps that origin, and a
 *  refusal of it would have no row to show under. */
export function caseErrors(
  c: SuiteCase,
  others: readonly string[],
  { originTyped = true }: { originTyped?: boolean } = {},
): CaseErrors {
  const errors: CaseErrors = {};
  if (!CASE_ID.test(c.case_id)) errors.case_id = "Use letters, digits, _ . : and -, at most 128 characters.";
  else if (others.includes(c.case_id)) errors.case_id = "Another case of this suite has this id.";
  // The server takes a prompt of spaces, so the page does.
  const prompt = c.prompt ? tooLong(c.prompt, LIMITS.prompt) : "Enter the prompt.";
  const expectation =
    c.kind === "expect" && !c.expectation.trim()
      ? "An expected answer needs the expected behaviour or a rubric."
      : tooLong(c.expectation, LIMITS.expectation);
  const withdrawn =
    c.kind === "must_not_state" && !c.withdrawn.trim()
      ? "Enter the statement the answer must not make."
      : tooLong(c.withdrawn, LIMITS.withdrawn);
  if (prompt) errors.prompt = prompt;
  if (expectation) errors.expectation = expectation;
  if (withdrawn) errors.withdrawn = withdrawn;
  const origin = (originTyped ? c.origin : [])
    .map((o) => (o.report_id ? originIdError("report", o.report_id) : originIdError("run", o.run_id)))
    .find((error) => error !== undefined);
  if (origin) errors.origin = origin;
  return errors;
}

/** What a suite holds where a document to send leaves it out: its document selection. */
export type Held = Pick<SuiteDocument, "source_uris" | "source_uri_prefixes">;

/** Why a document cannot be published as it stands, or null. `held` is the suite the
 *  document is published on: it keeps the document lists `doc` leaves out. */
export function documentProblem(doc: SuiteDocument, held: Held = {}): string | null {
  const documents = doc.source_uris ?? held.source_uris ?? [];
  const documentPrefixes = doc.source_uri_prefixes ?? held.source_uri_prefixes ?? [];
  if (doc.memory_keys.length > LIMITS.keys) return `A suite covers at most ${fmtInt(LIMITS.keys)} memory keys.`;
  if (doc.memory_key_prefixes.length > LIMITS.prefixes)
    return `A suite covers at most ${fmtInt(LIMITS.prefixes)} key prefixes.`;
  if (documents.length > LIMITS.documents)
    return `A suite covers at most ${fmtInt(LIMITS.documents)} document addresses.`;
  if (documentPrefixes.length > LIMITS.documentPrefixes)
    return `A suite covers at most ${fmtInt(LIMITS.documentPrefixes)} document address prefixes.`;
  if (doc.cases.length > LIMITS.cases) return `A suite holds at most ${fmtInt(LIMITS.cases)} cases.`;
  const selected = documents.length + documentPrefixes.length > 0;
  const covers = selected || doc.memory_keys.length + doc.memory_key_prefixes.length > 0;
  return covers && doc.cases.length === 0 ? "A suite that covers a key or a document holds at least one case." : null;
}

/** Why `doc` cannot be published on `read`, the suite as the page read it, or null. A
 *  document that states the document lists needs a read that served both: a server a
 *  release behind serves neither, the lists built on its read hold the page's changes
 *  alone, and a server that stores a selection would replace the suite's with them. */
export function unreadDocuments(doc: SuiteDocument, read: Held): string | null {
  const stated = doc.source_uris !== undefined || doc.source_uri_prefixes !== undefined;
  const served = read.source_uris !== undefined && read.source_uri_prefixes !== undefined;
  return stated && !served
    ? "This server did not serve the suite's documents: it runs a release that does not hold a document selection. Remove the document changes, or reload the page once the server is upgraded."
    : null;
}
