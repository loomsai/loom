// One read per question per page.
//
// Several components on one page ask the same org- or namespace-scoped
// question within milliseconds of each other — the bell, the token form
// and the Sharing page each asked `code.repos`; six components refetched
// `namespace.list_mine` the store already held; the memory inspector and
// the add-memory dialog each scanned 500 memories to build a tag list; a
// repository page asked `code.index_status` twice. This module memoises
// the promise per (question, key) for a short time so the second asker
// joins the first request instead of issuing another. A rejected read is
// forgotten at once so the next asker retries. Writers call
// `invalidateShared` after they change what a read returns.
import {
  listCodeRepos,
  listMine,
  type CodeRepoSummary,
  type Identity,
  type MineRows,
  getBudgetStatus,
  type BudgetStatus,
  boundedSignal,
  authHeader,
  ownsToken,
  storedToken,
} from "../api";
import { readReviewWork, type ReviewWork } from "../api/reviewWork";
import { readUpstreamProbe, type UpstreamProbe } from "../api/upstreamProbe";
import { isRecord } from "./guards";

const cache = new Map<string, { at: number; p: Promise<unknown> }>();

export function shared<T>(key: string, ttlMs: number, fetcher: () => Promise<T>): Promise<T> {
  const hit = cache.get(key);
  const now = Date.now();
  // Cast: one cache holds every caller's type; the key identifies the fetcher that stored it.
  if (hit && now - hit.at < ttlMs) return hit.p as Promise<T>;
  const p = fetcher();
  cache.set(key, { at: now, p });
  p.catch(() => {
    if (cache.get(key)?.p === p) cache.delete(key);
  });
  return p;
}

/** Forget cached reads whose key starts with `prefix` (all when omitted). */
export function invalidateShared(prefix = ""): void {
  for (const k of Array.from(cache.keys())) if (k.startsWith(prefix)) cache.delete(k);
}

/** Forgets the one answer held under `key`. */
export function forgetShared(key: string): void {
  cache.delete(key);
}

/** The caller's memberships: the store's copy when present, else one
 *  list_mine per org per 30 s shared by every asker. */
export function sharedMine(org: string): Promise<MineRows> {
  return shared(`mine:${org}`, 30_000, () => listMine(org));
}

/** The org's repositories (name, branch, classification, standing). */
export function sharedCodeRepos(org: string): Promise<CodeRepoSummary[]> {
  return shared(`repos:${org}`, 120_000, () => listCodeRepos(org));
}

/** `/v1/health` once per minute for every asker — the problems banner and
 *  the build watcher both read it on boot; the answer costs the server a
 *  ClickHouse round trip (590 ms on a cold replica in the live measurement). */
export function sharedHealth(): Promise<Record<string, unknown> | null> {
  return shared("health", 60_000, async () => {
    // A stalled server times out like any other request: the rejection is not
    // cached and every consumer catches it.
    // Send the page owner's token, if the stored one is theirs, so a platform admin's
    // answer names each failing code-index entry.
    const headers = ownsToken(storedToken()) ? authHeader() : {};
    const r = await fetch("/v1/health", { headers, signal: boundedSignal() });
    // `ok` is absent on some hand-rolled responses (tests); only an explicit
    // failure status is a miss. A 503 says only that ClickHouse does not answer: its body
    // carries every other field.
    if (typeof r.ok === "boolean" && !r.ok && r.status !== 503) return null;
    const body: unknown = await r.json();
    return isRecord(body) ? body : null;
  });
}

/** The namespace's budget status, once per 25 s for every asker: the sidebar's over-cap
 *  badge polls it every 30 s and the Usage page reads it on load — one answer to one
 *  question. */
export function sharedBudgetStatus(id: Pick<Identity, "org" | "namespace">): Promise<BudgetStatus> {
  return shared(`budget:${id.org}/${id.namespace}`, 25_000, () =>
    getBudgetStatus({ org: id.org, namespace: id.namespace }),
  );
}

// The Review queue counts read since the last decision, by name; null before any. The next
// read of any other asks `fresh`, so one that fails, or one of another namespace, leaves it
// asked.
let readSinceDecision: Set<string> | null = null;

/** Forgets the Review queue's counts after a decision (`reviewDecided`): the next asker
 *  counts again, with sequential consistency, and the others share that answer. */
export function invalidateReviewWork(): void {
  invalidateShared("review_work:");
  readSinceDecision = new Set();
}

/** Tests: forget the counts, and the decision that leaves the next read fresh. */
export function resetReviewWork(): void {
  invalidateShared("review_work:");
  readSinceDecision = null;
}

/** What waits in the namespace's Review queue, by kind (`readReviewWork`), once per 25 s
 *  for every asker: the sidebar's badge and the Review queue's tabs read the same answer.
 *  A static import: an on-demand chunk that 404s after a redeploy would reload the page
 *  from the sidebar's timer (staleChunk.ts), with nobody clicking. */
export function sharedReviewWork(id: Pick<Identity, "org" | "namespace">): Promise<ReviewWork> {
  const scope = `${id.org}/${id.namespace}`;
  return shared(`review_work:${scope}`, 25_000, () =>
    readAfterDecision(scope, (fresh) => readReviewWork({ org: id.org, namespace: id.namespace }, { fresh })),
  );
}

/** Reads the Review queue count `name` with `read`, asking `fresh` (sequential consistency)
 *  when it is the first read of `name` since the last decision. A decision made while it
 *  runs leaves the next read fresh. */
export async function readAfterDecision<T>(name: string, read: (fresh: boolean) => Promise<T>): Promise<T> {
  const since = readSinceDecision;
  const out = await read(!!since && !since.has(name));
  since?.add(name);
  return out;
}

// Whether each namespace may hold an edge that raises upstream notes, as the last probe
// answered: where it holds none, no surface reads what rests on a memory.
const upstreamEdges = new Map<string, boolean | null>();

/** The namespace's upstream counts (`readUpstreamProbe`), once per 25 s for every asker. The
 *  sidebar reads it for whether the namespace holds a watched edge (`knownUpstreamEdges`). */
export function sharedUpstreamProbe(id: Pick<Identity, "org" | "namespace">): Promise<UpstreamProbe> {
  const scope = `${id.org}/${id.namespace}`;
  return shared(`upstream_probe:${scope}`, 25_000, async () => {
    const probe = await readUpstreamProbe(id);
    upstreamEdges.set(scope, probe.edges);
    return probe;
  });
}

/** What the last probe of the namespace said of its watched edges: false when it holds
 *  none, null when that could not be read, undefined before any probe answered. */
export function knownUpstreamEdges(id: Pick<Identity, "org" | "namespace">): boolean | null | undefined {
  return upstreamEdges.get(`${id.org}/${id.namespace}`);
}
