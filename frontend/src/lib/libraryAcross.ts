/** The Library's read of several places at once (All documents, a search everywhere): one
 *  `knowledge.list` naming them all, and which of them it could not read. */
import { type CheckStateOut, listKnowledge, type KnowledgeEntry, type KnowledgeListResponse } from "../api";
import type { Draft } from "../api/documentDrafts";
import { ApiError } from "./errors";

/** `namespace` and the 100 `namespaces` beside it: the most places one read names. */
export const MAX_PLACES_READ = 101;

/** Places read alone at once: while a failed read finds which of them failed, and for a
 *  page's other reads of each place. */
export const PLACES_AT_ONCE = 6;

/** A place the read left out, and why. */
export interface PlaceFailure {
  namespace: string;
  error: unknown;
}

export interface AcrossPage {
  rows: KnowledgeEntry[];
  next_cursor: string | null;
  /** The places the rows come from: those asked, without the ones that failed, or only the
   *  first when the server reads one place per call. The cursor holds for exactly these. */
  read: string[];
  /** Every place left out: those it was told to skip, then those this read found failing. */
  failed: PlaceFailure[];
  /** The places this read found refused itself (not those it was told to skip). */
  refused: PlaceFailure[];
  /** The server ignored `namespaces` (a build a release behind): only the first was read. */
  oneAtATime: boolean;
  /** The server ignored `order` (a build a release behind): the rows are by upload time. */
  orderIgnored: boolean;
  /** The server ignored `since` or `until` (a build a release behind): the rows are of any date. */
  rangeIgnored: boolean;
  /** Every input the server did not read. */
  ignored: string[];
  /** What was checked of the repositories the rows and, on the stale list, the places describe. */
  checked: CheckStateOut[];
  /** The server ignored `holds_hidden_text` (a build a release behind): the rows are every document. */
  hiddenIgnored: boolean;
  /** The server ignored `protected` (a build a release behind): the rows are every document. */
  protectedIgnored: boolean;
  /** The server ignored `has_open_draft` (a build a release behind): the rows are every document. */
  draftIgnored: boolean;
  /** With `has_open_draft`: the drafts of the places read, a new document's too. */
  drafts: Draft[];
}

type ListOpts = Omit<NonNullable<Parameters<typeof listKnowledge>[1]>, "namespaces" | "signal">;

/** Each row with its place: a server that predates several places sends none, and then
 *  every row is the first place's. */
function placed(page: KnowledgeListResponse, first: string): KnowledgeEntry[] {
  return (page.rows || []).map((r) => (r.namespace ? r : { ...r, namespace: first }));
}

/** Whether a read was refused for a place in it (403: each named place is read-checked): the
 *  one failure a place causes alone, so the only one worth finding the place for. */
export function isRefusal(e: unknown): boolean {
  return e instanceof ApiError && e.status === 403;
}

/** One page of `places`' documents, newest first, without the `skip` places (known to refuse,
 *  reported again). A refused read finds the places that fail alone and reads the rest; it
 *  throws when all or none of them fail alone. */
export async function listAcross(
  org: string,
  places: string[],
  opts: ListOpts,
  signal: AbortSignal,
  skip: readonly PlaceFailure[] = [],
): Promise<AcrossPage> {
  const known = skip.filter((f) => places.includes(f.namespace));
  const skipped = new Set(known.map((f) => f.namespace));
  const asked = places.filter((p) => !skipped.has(p));
  if (asked.length === 0) {
    return {
      rows: [],
      next_cursor: null,
      read: [],
      failed: known,
      refused: [],
      oneAtATime: false,
      orderIgnored: false,
      rangeIgnored: false,
      ignored: [],
      checked: [],
      hiddenIgnored: false,
      protectedIgnored: false,
      draftIgnored: false,
      drafts: [],
    };
  }
  const read = (names: string[]) =>
    listKnowledge(
      { org, namespace: names[0] },
      { ...opts, ...(names.length > 1 ? { namespaces: names.slice(1) } : {}), signal },
    );
  const done = (page: KnowledgeListResponse, names: string[], found: PlaceFailure[]): AcrossPage => {
    const ignored = page.ignored_args ?? [];
    const oneAtATime = names.length > 1 && ignored.includes("namespaces");
    return {
      rows: placed(page, names[0]),
      next_cursor: page.next_cursor ?? null,
      read: oneAtATime ? names.slice(0, 1) : names,
      failed: [...known, ...found],
      refused: found.filter((f) => isRefusal(f.error)),
      oneAtATime,
      orderIgnored: ignored.includes("order"),
      rangeIgnored: ignored.includes("since") || ignored.includes("until"),
      ignored,
      checked: page.checked ?? [],
      hiddenIgnored: ignored.includes("holds_hidden_text"),
      protectedIgnored: ignored.includes("protected"),
      draftIgnored: ignored.includes("has_open_draft"),
      drafts: page.drafts ?? [],
    };
  };
  try {
    return done(await read(asked), asked, []);
  } catch (e) {
    // Any other failure (a limit, a busy server) is the read's, not a place's: the page offers
    // Retry rather than a call per place.
    if (signal.aborted || asked.length < 2 || opts.cursor || !isRefusal(e)) throw e;
    const failed = await failingPlaces(org, asked, signal);
    if (failed.length === 0 || failed.length === asked.length) throw e;
    const gone = new Set(failed.map((f) => f.namespace));
    const rest = asked.filter((p) => !gone.has(p));
    return done(await read(rest), rest, failed);
  }
}

/** The places among `places` that a read of one document refuses or fails. */
async function failingPlaces(org: string, places: string[], signal: AbortSignal): Promise<PlaceFailure[]> {
  const failed: PlaceFailure[] = [];
  let next = 0;
  const worker = async () => {
    while (next < places.length && !signal.aborted) {
      const namespace = places[next++];
      try {
        await listKnowledge({ org, namespace }, { limit: 1, fields: ["source_uri"], signal });
      } catch (error) {
        failed.push({ namespace, error });
      }
    }
  };
  await Promise.all(Array.from({ length: Math.min(PLACES_AT_ONCE, places.length) }, worker));
  if (signal.aborted) throw new DOMException("aborted", "AbortError");
  // In the order the places were asked, whichever answered first.
  return places.flatMap((p) => failed.filter((f) => f.namespace === p));
}
