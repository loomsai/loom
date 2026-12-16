// How the Memories list searches, which Recall Lab repeats to explain it row by row:
// the query text it sends, and the order it shows rows in — the memories whose text
// holds the query (memory.list `contains`, newest first), then the ranked hits they do
// not already hold.
import { useStore } from "./state";

import {
  listMemories,
  storedToken,
  type Identity,
  type MemoryListEntry,
  type MemoryListResponse,
  type SearchHit,
  type WhoAmI,
} from "../api";
import { memoryReadLimits } from "./readScope";
import { SENTINEL_AGENTS } from "./format";

/** Keyword matches a search shows ahead of the ranked hits (a viewer's list page is 100). */
export const KEYWORD_PAGE = 100;

/** Whether a row carries a stored writer tuple: a server that predates the fields, the `*`
 *  wildcard and a chunk without them do not. Even a namespace-wide or shared row
 *  and its search hit share one identity (`rowIdOf`). */
export function hasWriterTuple(r: { agent?: string; user_id?: string; session_id?: string }): boolean {
  return Boolean(r.agent && r.agent !== "*" && r.user_id && r.session_id);
}

/** A row under agent `-` may still belong to a particular user or session.
 *  Only namespace-wide and shared rows open by key without a writer. */
export function namesWriter(r: { agent?: string; user_id?: string; session_id?: string }): boolean {
  if (!hasWriterTuple(r) || r.agent === "_shared") return false;
  return r.agent !== "-" || r.user_id !== "-" || r.session_id !== "-";
}

/** The pages of one list read, until the list ends or `MAX_PAGES` are read. The server may
 *  cap a page below `limit` and drop rows it no longer serves, so the next offset is the rows
 *  it read, and a page that read none ends the read. A truncated page is never `done`, even at
 *  `total`, so the read goes on while rows come back. The last page yielded says whether
 *  the list was read to its end (`done`). Offsets only line up while the namespace holds still,
 *  so a page whose `namespace_version` differs from the first page's, or a page that lacks it, ends the
 *  read incomplete. */
const MAX_PAGES = 10;
export async function* listPages(
  id: Identity,
  limit: number,
  opts: Parameters<typeof listMemories>[2] & { signal: AbortSignal },
): AsyncGenerator<MemoryListResponse & { done: boolean }> {
  let version: string | undefined;
  for (let offset = 0, n = 0; n < MAX_PAGES && !opts.signal.aborted; n++) {
    const page = await listMemories(id, limit, { ...opts, offset });
    const read = page.rows_read || page.entries.length;
    offset += read;
    // A truncated page never completes the list (its total is cached apart from the page, so
    // it can lag): paging goes on while rows are read, and an empty truncated page ends it incomplete.
    if (n === 0) version = page.namespace_version;
    // A page without a version cannot show the namespace held still, the first one included.
    const stable = !!version && page.namespace_version === version;
    const done = stable && !page.truncated && (offset >= page.total || !read);
    yield { ...page, done };
    if (done || !read || !stable) return;
  }
}

/** memory.list treats a missing id as "-" unless the server fills in an end user's pin.
 *  A wildcard spans one axis. An empty string means the caller must name that id first. */
export function memoryListScope(
  token: string | null,
  known: Pick<Identity, "user_id" | "session_id">,
  whoami: WhoAmI | null,
) {
  const { readScope, readUserId, pinned } = memoryReadLimits(token, whoami);
  const named = (id?: string) => (id && id !== "*" && id !== "-" ? id : "");
  const user_id = pinned ? (readUserId ?? undefined) : readScope ? named(known.user_id) : "*";
  const session_id = readScope === "own_session" ? named(known.session_id) : "*";
  return { user_id, session_id };
}

/** Ranked search already spans unnamed users and sessions. */
export function searchReadIds({ user_id, session_id }: Identity) {
  return {
    ...(user_id && user_id !== "*" ? { user_id } : {}),
    ...(session_id && session_id !== "*" ? { session_id } : {}),
  };
}

export type SearchWriter = Pick<SearchHit, "namespace" | "agent" | "user_id" | "session_id">;

/** Older search responses name the agent but may omit its user or session. */
export async function resolveSearchWriter(
  identity: Identity,
  hit: SearchHit,
  signal: AbortSignal,
): Promise<SearchWriter | undefined> {
  const { agent, user_id, session_id } = hit;
  if (hit.memory_key.startsWith("chunk:")) return;
  if (namesWriter(hit)) return hit;
  if (!agent || SENTINEL_AGENTS.has(agent) || agent === "_shared") return;
  // A hit that names no writer is told from a namesake only by its revision: without one, or
  // against a row at another revision, it stays a preview.
  if (!hit.version_text) return;

  const scope = memoryListScope(storedToken(), identity, useStore.getState().whoami);
  const uid = user_id || scope.user_id;
  const sid = session_id || scope.session_id;
  if (uid === "" || !sid) return;

  const namespace = hit.namespace || identity.namespace;
  // The key is unique only when every row under its prefix has been read.
  const matches: MemoryListEntry[] = [];
  let done = false;
  try {
    for await (const page of listPages({ ...identity, namespace, user_id: uid, session_id: sid }, KEYWORD_PAGE, {
      agent,
      prefix: hit.memory_key,
      include_profile: true,
      fields: ["agent", "user_id", "session_id", "version_text"],
      signal,
    })) {
      matches.push(
        ...page.entries.filter(
          (row) =>
            row.memory_key === hit.memory_key &&
            row.version_text === hit.version_text &&
            (!row.agent || row.agent === agent) &&
            (!user_id || !row.user_id || row.user_id === user_id) &&
            (!session_id || !row.session_id || row.session_id === session_id),
        ),
      );
      done = page.done;
      if (matches.length > 1) return;
    }
  } catch {
    return;
  }
  const [row] = matches;
  if (done && !signal.aborted && matches.length === 1 && row && namesWriter(row)) {
    return { agent: row.agent, user_id: row.user_id, session_id: row.session_id, namespace };
  }
}

/** A row's own id: `(namespace, agent, user, session, key)`, which is what two rows of one
 *  key differ by; `[namespace, key]` when the row does not name its writer. The two shapes differ
 *  in length, so a key cannot make one pass for the other. */
export function rowIdOf(
  namespace: string,
  r: { memory_key: string; agent?: string; user_id?: string; session_id?: string; namespace?: string },
): string {
  const ns = r.namespace || namespace;
  return JSON.stringify(hasWriterTuple(r) ? [ns, r.agent, r.user_id, r.session_id, r.memory_key] : [ns, r.memory_key]);
}

/** A ranked hit's id. A hit that names its writer in full is its row's id; one that leaves
 *  a field out is any of several rows, so its id matches none (a loaded row never stands in
 *  for it) until its writer is resolved in its own namespace. */
export function hitIdentity(namespace: string, h: Parameters<typeof rowIdOf>[1]): string {
  if (hasWriterTuple(h)) return rowIdOf(namespace, h);
  return JSON.stringify([
    h.namespace || namespace,
    h.memory_key,
    "unresolved",
    h.agent ?? "",
    h.user_id ?? "",
    h.session_id ?? "",
  ]);
}

export function keywordThenRanked(keywordKeys: string[], rankedKeys: string[]): string[] {
  return [...new Set([...keywordKeys, ...rankedKeys])];
}

/** A parsed search: the text the server is asked, and the tag and agent filters. */
export type SearchQuery = { text: string; tags: string[]; agent: string | null };

/** A search box's text split into what the server is asked and the filters the list
 *  applies itself: `tag:work coffee` searches "coffee" among memories tagged `work`;
 *  `agent:foo bar` does the same for an agent. Whitespace runs count as one space. The
 *  prefixes read in any case ("TAG:work"); the values keep the case they were typed in,
 *  and a caller matching them ignores case. */
export function parseSearchQuery(query: string): SearchQuery {
  const tags: string[] = [];
  let agent: string | null = null;
  const rest: string[] = [];
  for (const tok of query.trim().split(/\s+/).filter(Boolean)) {
    const mTag = /^tag:(.+)$/i.exec(tok);
    const mAgent = /^agent:(.+)$/i.exec(tok);
    if (mTag) tags.push(mTag[1]);
    else if (mAgent) agent = mAgent[1];
    else rest.push(tok);
  }
  return { text: rest.join(" "), tags, agent };
}

/** The query with `token` taken out wherever it is (any case); without it, the query as it is. */
export function removeQueryToken(query: string, token: string): string {
  const tokens = query.trim().split(/\s+/).filter(Boolean);
  const kept = tokens.filter((t) => t.toLowerCase() !== token.toLowerCase());
  return kept.length < tokens.length ? kept.join(" ") : query;
}

/** The query with `token` added at the end, or taken out wherever it is (any case). */
export function toggleQueryToken(query: string, token: string): string {
  const tokens = query.trim().split(/\s+/).filter(Boolean);
  const kept = tokens.filter((t) => t.toLowerCase() !== token.toLowerCase());
  return (kept.length < tokens.length ? kept : [...tokens, token]).join(" ");
}

/** Open Memories searching for `query` (an assistant card's `agent:<name>`), in place of
 *  what its search held: the list takes the search from the store once it draws. It is set
 *  after the navigation, as the store's own open actions set theirs, so a page that asks
 *  before it is left puts it back when the answer is to stay. */
export function openMemoriesSearching(query: string, navigate: () => void): void {
  navigate();
  useStore.setState({ pendingMemoriesSearch: query });
}
