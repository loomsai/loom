// The memory rows' client behind the `api.ts` barrel: the list, the reads by key and by id,
// and the writes a card, the drawer or a bulk expire makes. Only lazily loaded views call
// these, so they load with those views; their wire shapes stay in `api.ts`.
import { LONG_CALL_MS, post } from "../api";
import type {
  ApplyEverywhereResult,
  CopyToResult,
  Identity,
  MemoryApplyBody,
  MemoryApplyKeys,
  MemoryApplyResult,
  MemoryApplyWrite,
  MemoryById,
  MemoryChangeKind,
  MemoryChangesResponse,
  MemoryDetail,
  MemoryListEntry,
  MemoryListResponse,
  MemoryMoveResult,
  MemoryProvenance,
  RequestOpts,
  VerifyResult,
} from "../api";

export async function listMemories(
  id: Identity,
  limit: number = 200,
  opts: {
    include_tombstoned?: boolean;
    include_profile?: boolean;
    source_trace?: string;
    offset?: number;
    known_version?: string;
    fields?: string[];
    previewChars?: number;
    prefix?: string;
    // Only rows whose value or key holds this text, any case.
    contains?: string;
    // Only rows carrying every one of these tags, in any case.
    tags?: string[];
    // Only rows this agent wrote; every agent's rows when unset.
    agent?: string;
    // Only pinned rows.
    pinnedOnly?: boolean;
    // Only rows whose status is `conflicted`.
    conflictedOnly?: boolean;
    // Only rows whose stage is `undecided`.
    undecidedOnly?: boolean;
    // Only memories a repository's instruction file carries (`present`) or whose line a
    // review declined (`declined`).
    instructionState?: "present" | "declined";
    // Only the memory a pasted instruction-file marker (`loom:<12 hex>.<8 hex>`) names.
    marker?: string;
    // Only memories kept for one session, one branch or one person, or those of them whose
    // session idled or whose branch merged (`ended`).
    applies?: "session" | "branch" | "person" | "ended";
    // A list at another time: the record time, the world time, and the cursor of the page
    // after the first. Such a list is in key order and takes no offset.
    knownAsOf?: string;
    asOf?: string;
    cursor?: string;
  } & RequestOpts = {},
): Promise<MemoryListResponse & { hiddenProfiles?: number }> {
  // Without an agent the Memories view shows every agent's rows, so it sends `agent=*` to
  // drop the server's per-agent filter.
  const out = await post<MemoryListResponse>(
    "/v1/memory.list",
    {
      ...id,
      agent: opts.agent || "*",
      limit,
      ...(opts.offset ? { offset: opts.offset } : {}),
      include_tombstoned: opts.include_tombstoned ?? false,
      ...(opts.source_trace ? { source_trace: opts.source_trace } : {}),
      // a poll sends the version it has; unchanged → no rows
      ...(opts.known_version ? { known_version: opts.known_version } : {}),
      // A page asks for the fields it renders and the preview length it shows; the answer
      // carries nothing else.
      ...(opts.fields ? { fields: opts.fields } : {}),
      ...(opts.previewChars ? { preview_chars: opts.previewChars } : {}),
      ...(opts.prefix ? { prefix: opts.prefix } : {}),
      ...(opts.contains ? { contains: opts.contains } : {}),
      ...(opts.pinnedOnly ? { pinned_only: true } : {}),
      ...(opts.conflictedOnly ? { conflicted_only: true } : {}),
      ...(opts.undecidedOnly ? { undecided_only: true } : {}),
      ...(opts.instructionState ? { instruction_state: opts.instructionState } : {}),
      ...(opts.marker ? { marker: opts.marker } : {}),
      ...(opts.applies ? { applies: opts.applies } : {}),
      ...(opts.knownAsOf ? { known_as_of: opts.knownAsOf } : {}),
      ...(opts.asOf ? { as_of: opts.asOf } : {}),
      ...(opts.cursor ? { cursor: opts.cursor } : {}),
      // Tags as typed; the server matches them in any case. Two or more must all match (a
      // build that predates `tags_every` matches any one, and the page then requires every tag
      // itself).
      ...(opts.tags?.length ? { tags: opts.tags, ...(opts.tags.length > 1 ? { tags_every: true } : {}) } : {}),
    },
    opts.signal,
  );
  // Profile sections have their own /profile view — exclude from the
  // generic Memories list by default. Pass include_profile=true to opt in.
  if (!opts.include_profile) {
    const rows = out.entries ?? [];
    const entries = rows.filter((e) => e.memory_type !== "profile");
    // The pager still advances over these rows and the server counts them.
    return { ...out, entries, hiddenProfiles: rows.length - entries.length };
  }
  return out;
}

/** The keys of the namespace that changed after `since` (a record time) and, with `until`,
 *  not after it: every user's and session's the caller may read, of every agent or with
 *  `agent` of that one. `until` and `agent` are sent only when set. A later page sends
 *  `since`, `until`, `agent` and `kinds` as the first page sent them, with the cursor: the
 *  server binds the cursor to them, and it holds the time of a read that sent no `until`. */
export async function memoryChanges(
  id: Identity,
  since: string,
  opts: {
    until?: string;
    agent?: string;
    cursor?: string;
    limit?: number;
    kinds?: MemoryChangeKind[];
  } & RequestOpts = {},
): Promise<MemoryChangesResponse> {
  return post<MemoryChangesResponse>(
    "/v1/memory.changes",
    {
      org: id.org,
      namespace: id.namespace,
      ...(id.user_id && id.user_id !== "*" ? { user_id: id.user_id } : {}),
      ...(id.session_id && id.session_id !== "*" ? { session_id: id.session_id } : {}),
      since,
      limit: opts.limit ?? 200,
      ...(opts.until ? { until: opts.until } : {}),
      ...(opts.agent ? { agent: opts.agent } : {}),
      // The kinds narrow the page, never the counts; a cursor reads back under the same kinds.
      ...(opts.kinds?.length ? { kinds: opts.kinds } : {}),
      ...(opts.cursor ? { cursor: opts.cursor } : {}),
    },
    opts.signal,
  );
}

/** Bring a row back live: undo a tombstone within the 14-day grace window, or undo a
 *  supersession (a row Loom retired on its own, or a later write replaced). Returns
 *  restored=true on success, expired=true if the delete window has closed, restored=false
 *  (no-op) if the row was already live or doesn't exist. `from_status` says what it was
 *  restored from ("tombstoned" or "superseded"; empty on a no-op). user_id / session_id
 *  complete the row's identity tuple. */
export async function restoreMemory(
  id: Identity,
  key: string,
  opts: {
    user_id?: string;
    session_id?: string;
    /** Restore only a row still retired behind this memory id; otherwise restored=false. */
    if_superseded_by?: string;
    /** Restore only a row still retired, whatever it retired behind; never undo a delete. */
    only_if_superseded?: boolean;
  } = {},
): Promise<{
  restored: boolean;
  memory_id?: string | null;
  version?: number | null;
  expired?: boolean;
  from_status?: "tombstoned" | "superseded" | "";
}> {
  return post("/v1/memory.restore", {
    ...id,
    user_id: opts.user_id ?? "-",
    session_id: opts.session_id ?? "-",
    memory_key: key,
    ...(opts.if_superseded_by ? { if_superseded_by: opts.if_superseded_by } : {}),
    ...(opts.only_if_superseded ? { only_if_superseded: true } : {}),
  });
}

export async function getMemory(
  id: Identity,
  key: string,
  opts: {
    include_recall_breakdown?: boolean;
    /** A decision's review records, oldest first, in `reviews`. */
    include_reviews?: boolean;
    /** Whether the namespace shares the key, in `shared`. */
    include_shared?: boolean;
    known_as_of?: string;
    as_of?: string;
    version?: string;
  } & RequestOpts = {},
): Promise<MemoryDetail> {
  const body: Record<string, unknown> = { ...id, memory_key: key };
  if (opts.include_recall_breakdown) body["include_recall_breakdown"] = true;
  if (opts.include_reviews) body["include_reviews"] = true;
  if (opts.include_shared) body["include_shared"] = true;
  // A read at another time: the answer carries `verdict` and `coverage`, and is today's
  // row from a server that does not read the fields, which answers without `coverage`.
  if (opts.known_as_of) body["known_as_of"] = opts.known_as_of;
  if (opts.as_of) body["as_of"] = opts.as_of;
  // That exact revision, by its version as a decimal string: the number is past 2^53.
  if (opts.version) body["version"] = opts.version;
  return post<MemoryDetail>("/v1/memory.get", body, opts.signal);
}

/** `omit_high_value`: a high row answers without its value, and no sensitive read is
 *  audited, for a view that only names the row. `include_reviews`: a decision's review
 *  records, oldest first, in `reviews`. */
export async function getMemoryById(
  org: string,
  memoryId: string,
  opts: { omit_high_value?: boolean; include_reviews?: boolean } & RequestOpts = {},
): Promise<MemoryById> {
  const body: Record<string, unknown> = { org, memory_id: memoryId };
  if (opts.omit_high_value) body["omit_high_value"] = true;
  if (opts.include_reviews) body["include_reviews"] = true;
  return post<MemoryById>("/v1/memory.get_by_id", body, opts.signal);
}

/** Read a page of keys in one call. With `agent: "*"`, an omitted user or session
 *  matches all values just like an explicit `"*"`. Named IDs still narrow the read.
 *  Only the newest matching row answers for each key, so check its writer before
 *  using the value as a preview. */
export async function bulkGetMemories(
  id: Identity,
  keys: string[],
  opts: RequestOpts = {},
): Promise<{ results: Record<string, MemoryDetail>; missing: string[] }> {
  if (keys.length === 0) return { results: {}, missing: [] };
  return post("/v1/memory.bulk_get", { ...id, memory_keys: keys }, opts.signal);
}

export async function setMemory(
  id: Identity,
  key: string,
  value: unknown,
  opts: {
    tags?: string[];
    memoryType?: MemoryListEntry["memory_type"];
    /** Seconds until the memory expires (auto-tombstone). Omit / pass
     *  null for "never expire". */
    ttlSeconds?: number | null;
    /** Force expires_at=NULL on the new row, overriding any per-tag
     *  retention default. Used by the "Never expire" affordance on a row
     *  that already has an inherited expiry. */
    clearExpiry?: boolean;
    /** Server-enforced cap on the stringified value. The write path is
     *  write-through, so callers editing a capped row must read the
     *  current char_limit and pass it back. 422 CHAR_LIMIT_EXCEEDED on
     *  overflow. */
    charLimit?: number | null;
  } = {},
): Promise<{ version: number; pinned: boolean }> {
  const body: Record<string, unknown> = {
    ...id,
    memory_key: key,
    value,
    tags: opts.tags || [],
    // Server defaults to "semantic" when omitted.
    ...(opts.memoryType ? { memory_type: opts.memoryType } : {}),
  };
  // Only send ttl_seconds when explicitly set: omitting it keeps the
  // previous expires_at on an update, or "never expire" on a fresh write.
  if (opts.ttlSeconds != null && opts.ttlSeconds > 0) {
    body.ttl_seconds = opts.ttlSeconds;
  }
  if (opts.clearExpiry) {
    body.clear_expiry = true;
  }
  if (opts.charLimit != null) {
    body.char_limit = opts.charLimit;
  }
  return post<{ version: number; pinned: boolean }>("/v1/memory.set", body);
}

/** The source classes a write may declare (`server.memory.domain.provenance`); the
 *  server derives the others from `source_trace`. */
const DECLARABLE_SOURCE_CLASSES = new Set(["derived", "external", "imported"]);

/** The identity of a row read with `getMemory`, for a write back to that row:
 *  memory.get may answer with another agent's or session's row, and a write under
 *  the caller's identity would land on a second row beside it. A list row that carries
 *  its writer gives the identity its read by key takes. */
export function rowIdentity(
  id: Identity,
  row: Pick<MemoryDetail, "agent" | "user_id" | "session_id">,
): Identity & { user_id: string; session_id: string } {
  return {
    ...id,
    agent: row.agent || id.agent,
    user_id: row.user_id || "-",
    session_id: row.session_id || "-",
  };
}

/** The `source_trace` prefixes the server writes itself and refuses from a caller
 *  (`server.memory.domain.delete_marks.caller_trace`). */
const RESERVED_TRACES = ["memory.delete_version:", "copy_rule:", "correction:", "decision_cascade:"];

/** The fields of a row read with `getMemory` that a write of a new version of it sends
 *  back. memory.set and memory.pin build the whole version from their input, so a field
 *  the body leaves out is reset on the new row; leaving ttl_seconds out keeps the row's
 *  expiry. A `source_trace` the server reserves stays out: the write would be refused. */
export function rowFields(row: MemoryDetail): Record<string, unknown> {
  const body: Record<string, unknown> = {
    memory_type: row.memory_type,
    tags: row.tags,
    entities: row.entities,
  };
  if (row.confidence != null) body.confidence = row.confidence;
  if (row.sensitivity) body.sensitivity = row.sensitivity;
  const trace = row.source_trace;
  if (trace && !RESERVED_TRACES.some((reserved) => trace.startsWith(reserved))) body.source_trace = trace;
  if (row.source_resource_id) body.source_resource_id = row.source_resource_id;
  if (row.source_class && DECLARABLE_SOURCE_CLASSES.has(row.source_class)) {
    body.source_class = row.source_class;
  }
  if (row.valid_at) body.valid_at = row.valid_at;
  if (row.valid_to) body.valid_to = row.valid_to;
  if (row.char_limit != null) body.char_limit = row.char_limit;
  return body;
}

/** Pin a row read with `getMemory`, at `rowIdentity`, with its value and `rowFields`. A row
 *  that reads undecided by its tags is written with its `kept_tags`, so it stays decided
 *  after a later unpin. */
export async function pinMemory(
  id: Identity,
  key: string,
  row: MemoryDetail,
): Promise<{ version: number; pinned: boolean }> {
  const body: Record<string, unknown> = {
    ...rowIdentity(id, row),
    memory_key: key,
    value: row.value,
    ...rowFields(row),
  };
  if (row.kept_tags?.length) body.tags = row.kept_tags;
  // A change to the value since the read answers 409 instead of being reverted.
  if (row.content_sha256) body.if_match_sha256 = row.content_sha256;
  return post<{ version: number; pinned: boolean }>("/v1/memory.pin", body);
}

/** Make a memory kept for one session, branch or person apply everywhere, as a new version,
 *  or with `undo` give it back the scope that removed. `ifMatchSha256` is the hash of the
 *  content the page shows: a memory changed since answers 409. A server a release behind
 *  answers 404. */
export async function applyEverywhere(
  org: string,
  memoryId: string,
  opts: { undo?: boolean; ifMatchSha256?: string } = {},
): Promise<ApplyEverywhereResult> {
  return post<ApplyEverywhereResult>("/v1/memory.apply_everywhere", {
    org,
    memory_id: memoryId,
    undo: !!opts.undo,
    if_match_sha256: opts.ifMatchSha256 || undefined,
  });
}

/** `id` may name the row's user and session (`rowIdentity`); they default to '-'. */
export async function unpinMemory(
  id: Identity,
  key: string,
): Promise<{ unpinned: boolean; reason: string; memory_id: string; version: number | null }> {
  return post("/v1/memory.unpin", { ...id, memory_key: key });
}

/** Attest to one memory as the signed-in person, or revoke the attestation.
 *  The server derives the actor from the token (`human:<subject>`), so the
 *  UI never chooses it. `id` may name the row's agent, user and session
 *  (`rowIdentity`); user and session default to '-'. `ifMatchSha256` is the hash of
 *  the content the page shows: a row that holds other content answers 409. */
export async function verifyMemory(
  id: Identity,
  key: string,
  opts: { revoke?: boolean; ifMatchSha256?: string } = {},
): Promise<VerifyResult> {
  return post<VerifyResult>("/v1/memory.verify", {
    ...id,
    memory_key: key,
    revoke: !!opts.revoke,
    // An undefined field is left out of the body: no hash, no precondition.
    if_match_sha256: opts.ifMatchSha256 || undefined,
  });
}

/** Tombstone one memory.
 *
 *  Returns the server's answer instead of discarding it. `memory.delete` is
 *  idempotent: deleting a row that does not match the full identity tuple is a
 *  200 with `tombstoned: false`, not an error: a caller that only catches
 *  exceptions reports "Deleted" for a delete that did nothing. Check `tombstoned`. */
export async function deleteMemory(id: Identity, key: string): Promise<{ tombstoned: boolean; version: number }> {
  return post<{ tombstoned: boolean; version: number }>("/v1/memory.delete", {
    ...id,
    memory_key: key,
  });
}

export async function moveMemory(
  id: Identity,
  fromKey: string,
  toKey: string,
  opts: { keepRedirect?: boolean; dryRun?: boolean; user_id?: string; session_id?: string } = {},
): Promise<MemoryMoveResult> {
  return post<MemoryMoveResult>("/v1/memory.move", {
    ...id,
    ...(opts.user_id ? { user_id: opts.user_id } : {}),
    ...(opts.session_id ? { session_id: opts.session_id } : {}),
    from_key: fromKey,
    to_key: toKey,
    keep_redirect: opts.keepRedirect ?? true,
    dry_run: opts.dryRun ?? false,
  });
}

// Resolve where a memory came from (source_trace + retained-transcript check).
export async function getProvenance(id: Identity, memoryKey: string): Promise<MemoryProvenance> {
  return post<MemoryProvenance>("/v1/memory.provenance", { ...id, memory_key: memoryKey });
}

// Self-service copy of a memory into another namespace (memory.copy_to).
// Non-destructive: the source stays put; the copy is embedded in the call, so a
// search finds it once the call answers. A 'high' or episodic copy is never searched;
// a profile copy is not embedded, and loom_search's profile leg finds it as it finds
// any profile section. Needs WRITER on the target namespace.
export async function copyMemoryTo(
  source: Identity,
  memoryKey: string,
  toNamespace: string,
  opts: { targetKey?: string; rationale?: string } = {},
): Promise<CopyToResult> {
  return post<CopyToResult>("/v1/memory.copy_to", {
    from_org: source.org,
    from_namespace: source.namespace,
    memory_key: memoryKey,
    // A row opened under its user and session is copied as that exact row; otherwise the
    // newest row of the key, whoever wrote it, as the Memories list shows it.
    ...(source.user_id || source.session_id
      ? { from_agent: source.agent, from_user_id: source.user_id ?? "-", from_session_id: source.session_id ?? "-" }
      : { from_agent: "*" }),
    to_namespace: toNamespace,
    target_key: opts.targetKey ?? null,
    rationale: opts.rationale ?? "",
  });
}

/** Propose a row of `fromNamespace` read with `getMemory` to another namespace (memory.set with
 *  `proposed`), under the same key: served there only once an administrator of it accepts it.
 *  The proposal is namespace-wide, as memory.copy_to files a copy, and carries the row's value
 *  and `rowFields`, declared `imported` as a copy is stored. Its source is the row itself,
 *  `memory:<namespace>/<key>`, which the review of the other namespace reads; none for a
 *  `fromNamespace` of null, whose name the proposal must not state. Never the row's own
 *  source, a conversation or a document of the row's namespace, which that review reads
 *  there and would call unreadable. `absent` refuses a key whose namespace-wide row there is
 *  not deleted (a proposal, a rejected or a retired row), rather than writing a new version
 *  over it; an accepted fact under the key is refused with `KEY_HOLDS_FACT`. `status` is
 *  `proposed`, or another status when the namespace already holds the fact. */
export async function proposeMemoryTo(
  org: string,
  fromNamespace: string | null,
  toNamespace: string,
  key: string,
  row: MemoryDetail,
): Promise<{ version: number; status: string }> {
  const { source_trace: _trace, source_resource_id: _resource, ...fields } = rowFields(row);
  return post("/v1/memory.set", {
    org,
    namespace: toNamespace,
    agent: "-",
    memory_key: key,
    value: row.value,
    ...fields,
    ...(fromNamespace ? { source_trace: `memory:${fromNamespace}/${key}` } : {}),
    source_class: "imported",
    proposed: true,
    if_match_sha256: "absent",
  });
}

/** The most tags one bulk label takes: the op's bound on `label.tags`. */
export const APPLY_MAX_TAGS = 50;

// Change memories in bulk (memory.apply): delete, expire, label or lock them, or lower
// their confidence. A preview lists what a filter or a list of keys selects and writes
// nothing, and the write names the previewed rows to change. The write changes its rows
// one at a time, so it gets the long-call bound. With `idempotencyKey` a write sent again
// with the same body answers what the first one did.
export async function applyMemories(
  id: Pick<Identity, "org" | "namespace">,
  body: MemoryApplyBody | MemoryApplyKeys | MemoryApplyWrite,
  opts: RequestOpts & { idempotencyKey?: string } = {},
): Promise<MemoryApplyResult> {
  return post<MemoryApplyResult>(
    "/v1/memory.apply",
    { org: id.org, namespace: id.namespace, ...body },
    opts.signal ?? (body.dry_run ? undefined : AbortSignal.timeout(LONG_CALL_MS)),
    { idempotencyKey: opts.idempotencyKey },
  );
}
