// The memory drawer's lifecycle actions and its Evidence and Links reads. Imported by the
// lazy drawer directly, not through `api.ts`, so the boot chunk does not carry them.
import { LONG_CALL_MS, post } from "../api";
import type { Identity } from "../api";

export type LockMode = "read_only" | "no_delete";

/** POST /v1/memory.lock. `id` is the row's own identity (`rowIdentity`). */
export async function lockMemory(
  id: Identity,
  memoryKey: string,
  mode: LockMode,
  reason: string,
): Promise<{ locked: boolean; reason?: string }> {
  return post("/v1/memory.lock", { ...id, memory_key: memoryKey, mode, reason });
}

/** POST /v1/memory.unlock (ADMIN). */
export async function unlockMemory(id: Identity, memoryKey: string): Promise<{ unlocked: boolean; reason: string }> {
  return post("/v1/memory.unlock", { ...id, memory_key: memoryKey });
}

/** POST /v1/memory.reject: the fact is wrong; it is retired and not extracted again. */
export async function rejectMemory(id: Identity, memoryKey: string, reason: string): Promise<{ rejected: boolean }> {
  return post("/v1/memory.reject", { ...id, memory_key: memoryKey, rejection_reason: reason });
}

/** POST /v1/memory.promote (ADMIN): a copy in the namespace's shared layer, read by every agent.
 * `approvedSha256`, sent for a definition, is the hash of the text shown: its promotion
 * is refused without it, or when the text changed since. */
export async function shareMemory(
  id: Identity,
  memoryKey: string,
  approvedSha256?: string,
): Promise<{ shared_memory_key: string }> {
  return post("/v1/memory.promote", { ...id, memory_key: memoryKey, approved_sha256: approvedSha256 });
}

/** POST /v1/memory.demote (ADMIN): the shared copy goes; the agent's own row stays. */
export async function unshareMemory(
  id: Pick<Identity, "org" | "namespace">,
  memoryKey: string,
): Promise<{ demoted: boolean }> {
  return post("/v1/memory.demote", { org: id.org, namespace: id.namespace, memory_key: memoryKey });
}

/** One source turn a memory was extracted from: `server/memory/api/models_lifecycle.py`. */
export interface MemoryEvidenceItem {
  evidence_id: string;
  scope: "cited" | "lexical" | "window" | "derived" | "other";
  role: string;
  observed_at: string | null;
  content: string;
  span: string;
  /** The recorded conversation the turn is in, when the caller can open it; "" otherwise. */
  thread_id?: string;
  /** The turn in that conversation while it is live; "" otherwise. */
  msg_id?: string;
  /** Whether `thread_id` names a conversation the caller can open; null for a turn whose
   *  capture named no session, for a memory, and for an evidence row the caller cannot
   *  read. A server that predates turn links leaves it out. */
  recorded?: boolean | null;
}

/** `degraded` names `memory.evidence: turn_links_unread` when the conversation links could
 *  not be read: no item then carries one, whether or not its session is recorded. */
export async function memoryEvidence(
  id: Identity,
  memoryKey: string,
): Promise<{ found: boolean; items: MemoryEvidenceItem[]; truncated: boolean; degraded?: string[] }> {
  return post("/v1/memory.evidence", { ...id, memory_key: memoryKey, limit: 20 });
}

export interface MemoryBacklinkEdge {
  memory_key: string;
  relation: string;
  created_at: string;
}

/** One document resting on a decision, in a namespace the caller reads. */
export interface RestingDocument {
  namespace: string;
  source_uri: string;
  title: string;
}

/** POST /v1/memory.backlinks: the typed links into and out of a memory, the session
 *  digests that cite it and, for a decision, up to 20 documents resting on it with how many
 *  there are (counted up to 1,000). A server a release behind sends neither resting field. */
export async function memoryBacklinks(
  id: Identity,
  memoryKey: string,
): Promise<{
  found: boolean;
  links_in: MemoryBacklinkEdge[];
  links_out: MemoryBacklinkEdge[];
  digests: { session_id: string; date: string }[];
  resting_documents?: RestingDocument[];
  resting_documents_total?: number;
}> {
  return post("/v1/memory.backlinks", { ...id, memory_key: memoryKey, limit: 20 });
}

/** POST /v1/memory.outcome: a person's verdict on one memory. `positive` adds evidence;
 *  `negative` records that relying on it went badly. */
export async function recordMemoryOutcome(
  id: Identity,
  memoryId: string,
  outcome: "positive" | "negative",
): Promise<{ recorded: boolean; quarantined: boolean }> {
  return post("/v1/memory.outcome", { ...id, memory_id: memoryId, outcome, source: "dashboard" });
}

/** POST /v1/memory.update_by_id: `value` as a new version of the row whose live content
 *  hashes to `ifMatchSha256` (409 PRECONDITION_FAILED once it moved). The row keeps its
 *  tags, pin, files and expiry; `charLimit` is the row's cap, which a write that leaves it
 *  out drops. `updated: false` means the id reaches no one live row the caller can write:
 *  none carries it, or two namespaces the caller writes both do. */
export async function reviseMemoryById(
  org: string,
  memoryId: string,
  value: unknown,
  opts: { ifMatchSha256: string; charLimit?: number | null },
): Promise<{ updated: boolean; new_version: number; content_sha256: string }> {
  return post("/v1/memory.update_by_id", {
    org,
    memory_id: memoryId,
    value,
    if_match_sha256: opts.ifMatchSha256,
    ...(opts.charLimit != null ? { char_limit: opts.charLimit } : {}),
  });
}

/** The answer of memory.redact. The three counts are what was removed with the version:
 *  decision records, cached answers and precedents made from it. A server that does not
 *  count one leaves it out. */
export interface RedactAnswer {
  redacted: boolean;
  refused_head: boolean;
  redacted_at?: string | null;
  records_deleted?: number;
  cache_rows_deleted?: number;
  precedent_rows_deleted?: number;
}

/** POST /v1/memory.redact (ADMIN): scrub one past version's value, keeping its row and
 *  audit trail. The live version is refused (`refused_head`); `redacted: false` otherwise
 *  means the version is not recorded or the caller is not admin of its namespace. */
export async function redactMemoryVersion(
  org: string,
  memoryId: string,
  versionText: string,
  reason: string,
): Promise<RedactAnswer> {
  // Under the Postgres storage authority the redaction first waits until no server process can
  // still be copying the version into ClickHouse, which can outlast the 60 s default.
  return post(
    "/v1/memory.redact",
    { org, memory_id: memoryId, version: versionText, reason },
    AbortSignal.timeout(LONG_CALL_MS),
  );
}

/** The answer of memory.amend, without its two versions: they are int64 epoch ns, which a
 *  JavaScript number rounds, and the form reads neither. */
export interface AmendAnswer {
  amended: boolean;
  reason: string;
  memory_key: string;
  content_sha256: string;
  /** The current text's stated start after the call; null when it states none. */
  head_valid_from: string | null;
}

/** POST /v1/memory.amend: `value` as what the key held from `span.from` up to, not
 *  including, `span.to`. The current text is kept; `amended: false` means no live row
 *  carries the key. `id` is the row's own identity (`rowIdentity`). `ifMatchSha256` is the
 *  hash of the current value as the caller read it: the server refuses the amend with
 *  409 PRECONDITION_FAILED once that value moved. A caller that read no hash sends none. */
export async function amendMemory(
  id: Identity,
  memoryKey: string,
  span: { from: string; to: string },
  value: unknown,
  reason: string,
  ifMatchSha256?: string,
): Promise<AmendAnswer> {
  return post("/v1/memory.amend", {
    ...id,
    memory_key: memoryKey,
    value,
    valid_from: span.from,
    valid_to: span.to,
    ...(reason ? { reason } : {}),
    ...(ifMatchSha256 ? { if_match_sha256: ifMatchSha256 } : {}),
  });
}
