// The decision plane's reads a question's panel makes: earlier decisions like it, and the
// decision an answer recorded, read as its memory.chain seed. Mirrors DecisionRow and
// DecisionPrecedentsInput in server/memory/api/models_decision.py; imported by path, so it
// rides in the Tasks chunk.
import { post, type DecisionOrigin } from "../api";
import { ApiError } from "../lib/errors";
import { readChain } from "./chain";
import type { Caller } from "./tasks";

export interface DecisionRow {
  memory_key: string;
  namespace?: string;
  scenario: string;
  outcome: string;
  reasoning: string;
  /** The rejected alternatives; absent from a server a release behind. */
  alternatives?: string[];
  decision_maker: string;
  /** When the decision was made: its valid_at (a meeting or chat decision's said time), else
   *  when it was recorded; a server a release behind serves the recorded time. */
  made_at: string;
  /** Where the decision came from; absent from a server a release behind. */
  origin?: DecisionOrigin;
  run_id?: string;
  /** Cosine similarity to the query, on a precedent. */
  similarity?: number;
  answered_via?: string;
  addressed_to?: string;
  /** The record version the row reads; absent from a server a release behind. */
  record_id?: string;
}

export type Precedent = DecisionRow & { similarity: number };

/** The decisions most like `query` in `namespaces` (each one the caller reads), the most
 *  similar first. A server a release behind searches `id.namespace` alone and names
 *  `namespaces` in `ignoredArgs`. */
export async function listPrecedents(
  id: Caller,
  q: { query: string; namespaces: readonly string[]; category: string; topK: number },
): Promise<{ precedents: Precedent[]; ignoredArgs: string[] }> {
  const others = q.namespaces.filter((ns) => ns !== id.namespace);
  const out = await post<{ precedents?: Precedent[]; ignored_args?: string[] }>("/v1/decision.precedents", {
    org: id.org,
    namespace: id.namespace,
    query: q.query,
    category: q.category,
    top_k: q.topK,
    // Sent only when it names another namespace: a server a release behind names it ignored.
    ...(others.length > 0 ? { namespaces: others } : {}),
  });
  return { precedents: out.precedents ?? [], ignoredArgs: out.ignored_args ?? [] };
}

/** memory.chain's answer for a key with no served row the caller can read. */
const missing = (e: unknown) => e instanceof ApiError && e.code === "NOT_FOUND";
/** A replica a release behind serves no memory.chain: its 404 carries no Loom code. */
const notServed = (e: unknown) => e instanceof ApiError && e.status === 404 && e.code === "";

/** The decision recorded under `memoryKey`, as it reads now: the seed of its chain one edge
 *  deep. Null when the key holds no served decision row the caller can read, or no record. */
export async function readDecision(id: Caller, memoryKey: string): Promise<DecisionRow | null> {
  const read = () => readChain(id, memoryKey, { direction: "why", depth: 1 });
  // Sent again, a read an older replica refused may reach one that serves the op. A key the
  // caller cannot read answers as a missing one.
  const out = await read()
    .catch((e: unknown) => (notServed(e) ? read() : Promise.reject(e)))
    .catch((e: unknown) => (missing(e) ? null : Promise.reject(e)));
  return out?.seed_decision ?? null;
}
